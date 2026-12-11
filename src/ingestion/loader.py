"""High-performance caching data loader with optional passage enrichment and temporal boundary filtering.

Loads records into memory, then filters strictly by `as_of` timestamp:
- Filters out future records strictly where delivery_time > as_of
- Masks deleted records
- Applies in-place message edits up to as_of
- Supports enriched contextual windowing (speaker turns, surrounding dialog, rich metadata)
"""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from src.domain import records
from src.domain.records import Unit
from src.core.config import DATA_DIR
from src.ingestion.chunker import load_enriched_records
from src.retrieval.temporal import parse_iso_datetime

_CACHE: Dict[str, Any] = {}
_ENRICHED_CACHE: Dict[str, Any] = {}


def _apply_edits(text: str, newer_text: str) -> str:
    """Safely replaces edited message text while preserving multi-line enriched headers."""
    if "\n" in text:
        lines = text.split("\n")
        # Identify header/context lines vs message lines
        body_idx = -1
        for i, line in enumerate(lines):
            # Check if this line introduces the message author (e.g. "Name: ...")
            if not line.startswith(("[", "Context:")) and ": " in line:
                body_idx = i
                break
        if body_idx != -1:
            header_lines = lines[:body_idx]
            prefix, _, _ = lines[body_idx].partition(": ")
            return "\n".join(header_lines + [f"{prefix}: {newer_text} (edited)"])
        else:
            prefix, sep, _ = lines[-1].partition(": ")
            if sep:
                lines[-1] = f"{prefix}: {newer_text} (edited)"
            else:
                lines[-1] = f"{newer_text} (edited)"
            return "\n".join(lines)
    else:
        prefix, sep, _ = text.partition(": ")
        if sep:
            return f"{prefix}: {newer_text} (edited)"
        return f"{newer_text} (edited)"


def _get_raw_records(data_dir: Path = DATA_DIR, enriched: bool = False):
    path_key = str(data_dir.resolve())
    if enriched:
        if path_key not in _ENRICHED_CACHE:
            enriched_units, deleted, edits = load_enriched_records(data_dir)
            _ENRICHED_CACHE[path_key] = (enriched_units, deleted, edits)
        return _ENRICHED_CACHE[path_key]
    else:
        if path_key not in _CACHE:
            raw_units, deleted, edits = records.load(data_dir)
            _CACHE[path_key] = (raw_units, deleted, edits)
        return _CACHE[path_key]


def get_visible_units(as_of: Any, data_dir: Path = DATA_DIR, enriched: bool = True) -> List[Unit]:
    """Returns all units visible at `as_of` without re-reading files from disk.

    Follows the strict temporal boundary logic of src/domain/records.py:visible.
    Safely parses timezone-aware and naive datetimes.
    """
    as_of_dt = parse_iso_datetime(as_of)
    units, deleted, edits = _get_raw_records(data_dir, enriched=enriched)
    out = []
    for u in units:
        # u.time is aware (America/Los_Angeles or UTC offset)
        u_time = parse_iso_datetime(u.time) if isinstance(u.time, (str, datetime)) else u.time
        if u_time > as_of_dt or (u.id in deleted and parse_iso_datetime(deleted[u.id]) <= as_of_dt):
            continue
        newer = [txt for t, txt in edits.get(u.id, []) if parse_iso_datetime(t) <= as_of_dt]
        text = u.text if not newer else _apply_edits(u.text, newer[-1])
        out.append(
            Unit(
                id=u.id,
                record=u.record,
                time=u_time,
                text=text,
                source_type=getattr(u, "source_type", "unknown"),
                speaker=getattr(u, "speaker", ""),
                meeting_id=getattr(u, "meeting_id", ""),
                timestamp_iso=getattr(u, "timestamp_iso", ""),
                tenant_id=getattr(u, "tenant_id", "default"),
            )
        )
    return out


def get_tenant_visible_units(
    as_of: Any,
    db: Optional[Session] = None,
    tenant_id: str = "default",
    data_dir: Path = DATA_DIR,
    enriched: bool = True,
) -> List[Unit]:
    """Returns tenant-isolated units visible at `as_of`.

    - For tenant_id == 'default', includes the base seed corpus in `data_dir`.
    - For non-default tenants, only returns MemoryUnit rows belonging to that tenant.
    - Applies strict temporal filtering (event_time <= as_of, not deleted_at <= as_of).
    """
    as_of_dt = parse_iso_datetime(as_of)
    out: List[Unit] = []
    seen_ids: set[str] = set()

    if db is not None:
        from src.db.models import MemoryUnit

        rows = db.query(MemoryUnit).filter(MemoryUnit.tenant_id == tenant_id).all()
        for row in rows:
            # Record DB override ID before soft-delete filtering so deleted default-tenant overrides
            # mask the underlying filesystem seed unit rather than letting it reappear.
            seen_ids.add(row.unit_id)
            ev_time = parse_iso_datetime(row.event_time)
            if ev_time > as_of_dt:
                continue
            if row.deleted_at is not None:
                del_time = parse_iso_datetime(row.deleted_at)
                if del_time <= as_of_dt:
                    continue
            meta = row.metadata_json or {}
            out.append(
                Unit(
                    id=row.unit_id,
                    record=row.record_id,
                    time=ev_time,
                    text=row.text,
                    source_type=row.source_type,
                    speaker=row.speaker,
                    meeting_id=str(meta.get("meeting_id", "")),
                    timestamp_iso=ev_time.isoformat(),
                    tenant_id=row.tenant_id,
                )
            )

    if tenant_id == "default":
        seed_units = get_visible_units(as_of_dt, data_dir=data_dir, enriched=enriched)
        for u in seed_units:
            if u.id not in seen_ids:
                out.append(u)

    out.sort(
        key=lambda u: parse_iso_datetime(u.time) if isinstance(u.time, (str, datetime)) else u.time
    )
    return out
