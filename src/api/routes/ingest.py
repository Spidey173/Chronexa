"""Authenticated, tenant-scoped incremental ingestion endpoints."""

import hashlib
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from src.api.deps import EngineState, get_current_user, get_engine, require_role
from src.db.models import AuditLog, IngestionJob, MemoryUnit, User, utcnow
from src.db.session import get_db
from src.domain.records import Unit
from src.retrieval.temporal import parse_iso_datetime

router = APIRouter()


class IngestUnitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    unit_id: str = Field(..., min_length=1, max_length=128)
    record_id: Optional[str] = Field(default=None, max_length=128)
    text: str = Field(..., min_length=1, max_length=20000)
    event_time: str = Field(..., min_length=1, max_length=64)
    source_type: str = Field(default="custom", max_length=64)
    speaker: str = Field(default="", max_length=255)
    metadata_json: Optional[Dict[str, Any]] = None


class IngestUnitsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    units: List[IngestUnitInput] = Field(..., min_length=1, max_length=100)


class IngestUnitPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(..., min_length=1, max_length=20000)
    edited_at: Optional[str] = Field(default=None, max_length=64)


class IngestJobResponse(BaseModel):
    job_id: str
    tenant_id: str
    status: str
    inserted_count: int
    updated_count: int
    deleted_count: int


class IngestUnitResponse(BaseModel):
    unit_id: str
    tenant_id: str
    record_id: str
    source_type: str
    speaker: str
    status: str


def _unit_content_hash(tenant_id: str, text: str) -> str:
    if tenant_id == "default":
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    return hashlib.sha256(f"{tenant_id}\0{text}".encode("utf-8")).hexdigest()


def _warm_dense_units(engine: EngineState, units: List[Unit]) -> None:
    if not units:
        return
    if hasattr(engine.retriever, "dense") and engine.retriever.dense is not None:
        engine.retriever.dense.warm_cache(units)


@router.post(
    "/ingest/units",
    response_model=IngestJobResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Ingestion"],
)
def ingest_units(
    req: IngestUnitsRequest,
    db: Session = Depends(get_db),
    engine: EngineState = Depends(get_engine),
    current_user: User = Depends(require_role("operator")),
):
    """Upsert memory units for the authenticated operator's tenant and warm embeddings."""
    tenant_id = current_user.tenant_id
    inserted_count = 0
    updated_count = 0
    domain_units_by_id: Dict[str, Unit] = {}
    batch_rows: Dict[str, MemoryUnit] = {}

    for item in req.units:
        try:
            ev_dt = parse_iso_datetime(item.event_time)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid event_time for unit '{item.unit_id}': {exc}",
            ) from exc

        record_id = item.record_id or item.unit_id
        c_hash = _unit_content_hash(tenant_id, item.text)

        existing = batch_rows.get(item.unit_id)
        if existing is None:
            existing = (
                db.query(MemoryUnit)
                .filter(MemoryUnit.tenant_id == tenant_id, MemoryUnit.unit_id == item.unit_id)
                .first()
            )
        if existing is not None:
            existing.record_id = record_id
            existing.source_type = item.source_type
            existing.speaker = item.speaker
            existing.text = item.text
            existing.content_hash = c_hash
            existing.event_time = ev_dt
            existing.edited_at = utcnow()
            existing.deleted_at = None
            existing.metadata_json = item.metadata_json
            batch_rows[item.unit_id] = existing
            updated_count += 1
        else:
            row = MemoryUnit(
                id=str(uuid.uuid4()),
                tenant_id=tenant_id,
                unit_id=item.unit_id,
                record_id=record_id,
                source_type=item.source_type,
                speaker=item.speaker,
                text=item.text,
                content_hash=c_hash,
                event_time=ev_dt,
                metadata_json=item.metadata_json,
            )
            db.add(row)
            batch_rows[item.unit_id] = row
            inserted_count += 1

        meta = item.metadata_json or {}
        domain_units_by_id[item.unit_id] = Unit(
            id=item.unit_id,
            record=record_id,
            time=ev_dt,
            text=item.text,
            source_type=item.source_type,
            speaker=item.speaker,
            meeting_id=str(meta.get("meeting_id", "")),
            timestamp_iso=ev_dt.isoformat(),
            tenant_id=tenant_id,
        )

    domain_units = list(domain_units_by_id.values())

    job = IngestionJob(
        id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        created_by=current_user.id,
        status="completed",
        inserted_count=inserted_count,
        updated_count=updated_count,
        deleted_count=0,
        completed_at=utcnow(),
    )
    db.add(job)
    db.add(
        AuditLog(
            tenant_id=tenant_id,
            user_id=current_user.id,
            action="ingest_units",
            resource_type="ingestion_job",
            resource_id=job.id,
            details={"inserted": inserted_count, "updated": updated_count},
        )
    )
    db.commit()

    _warm_dense_units(engine, domain_units)

    return IngestJobResponse(
        job_id=job.id,
        tenant_id=tenant_id,
        status=job.status,
        inserted_count=job.inserted_count,
        updated_count=job.updated_count,
        deleted_count=job.deleted_count,
    )


@router.patch("/ingest/units/{unit_id}", response_model=IngestUnitResponse, tags=["Ingestion"])
def patch_ingested_unit(
    unit_id: str,
    req: IngestUnitPatchRequest,
    db: Session = Depends(get_db),
    engine: EngineState = Depends(get_engine),
    current_user: User = Depends(require_role("operator")),
):
    """Edit an ingested unit within the operator's tenant."""
    tenant_id = current_user.tenant_id
    row = (
        db.query(MemoryUnit)
        .filter(MemoryUnit.tenant_id == tenant_id, MemoryUnit.unit_id == unit_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail=f"Memory unit '{unit_id}' not found")

    if req.edited_at:
        try:
            edited_dt = parse_iso_datetime(req.edited_at)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid edited_at: {exc}") from exc
    else:
        edited_dt = utcnow()

    row.text = req.text
    row.content_hash = _unit_content_hash(tenant_id, req.text)
    row.edited_at = edited_dt

    db.add(
        AuditLog(
            tenant_id=tenant_id,
            user_id=current_user.id,
            action="edit_unit",
            resource_type="memory_unit",
            resource_id=unit_id,
        )
    )
    db.commit()
    db.refresh(row)

    ev_dt = parse_iso_datetime(row.event_time)
    meta = row.metadata_json or {}
    _warm_dense_units(
        engine,
        [
            Unit(
                id=row.unit_id,
                record=row.record_id,
                time=ev_dt,
                text=row.text,
                source_type=row.source_type,
                speaker=row.speaker,
                meeting_id=str(meta.get("meeting_id", "")),
                timestamp_iso=ev_dt.isoformat(),
                tenant_id=tenant_id,
            )
        ],
    )

    return IngestUnitResponse(
        unit_id=row.unit_id,
        tenant_id=tenant_id,
        record_id=row.record_id,
        source_type=row.source_type,
        speaker=row.speaker,
        status="updated",
    )


@router.delete("/ingest/units/{unit_id}", response_model=IngestUnitResponse, tags=["Ingestion"])
def delete_ingested_unit(
    unit_id: str,
    deleted_at: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("operator")),
):
    """Soft-delete an ingested unit within the operator's tenant at `deleted_at` (default now)."""
    tenant_id = current_user.tenant_id
    row = (
        db.query(MemoryUnit)
        .filter(MemoryUnit.tenant_id == tenant_id, MemoryUnit.unit_id == unit_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail=f"Memory unit '{unit_id}' not found")

    if deleted_at:
        try:
            del_dt = parse_iso_datetime(deleted_at)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid deleted_at: {exc}") from exc
    else:
        del_dt = utcnow()

    row.deleted_at = del_dt
    db.add(
        AuditLog(
            tenant_id=tenant_id,
            user_id=current_user.id,
            action="delete_unit",
            resource_type="memory_unit",
            resource_id=unit_id,
        )
    )
    db.commit()

    return IngestUnitResponse(
        unit_id=row.unit_id,
        tenant_id=tenant_id,
        record_id=row.record_id,
        source_type=row.source_type,
        speaker=row.speaker,
        status="deleted",
    )


@router.get("/ingest/jobs/{job_id}", response_model=IngestJobResponse, tags=["Ingestion"])
def get_ingestion_job(
    job_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch an ingestion job status scoped to the authenticated user's tenant."""
    job = (
        db.query(IngestionJob)
        .filter(IngestionJob.id == job_id, IngestionJob.tenant_id == current_user.tenant_id)
        .first()
    )
    if job is None:
        raise HTTPException(status_code=404, detail=f"Ingestion job '{job_id}' not found")

    return IngestJobResponse(
        job_id=job.id,
        tenant_id=job.tenant_id,
        status=job.status,
        inserted_count=job.inserted_count,
        updated_count=job.updated_count,
        deleted_count=job.deleted_count,
    )
