"""Tests for Phase 1: domain layer decoupling from eval_harness."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.core.config import DATA_DIR, ROOT_DIR
from src.domain.records import Unit, context, load, visible
from src.retrieval.bm25 import BM25Index
from src.retrieval.decomposition import _call_repo_llm


def test_domain_unit_defaults_and_fields():
    from datetime import datetime, timezone

    now = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)
    u = Unit(id="u1", record="r1", time=now, text="hello")
    assert u.id == "u1"
    assert u.record == "r1"
    assert u.time == now
    assert u.text == "hello"
    assert u.source_type == "unknown"
    assert u.speaker == ""
    assert u.meeting_id == ""
    assert u.timestamp_iso == ""


def test_eval_harness_records_reexports_domain_primitives():
    from eval_harness import records as eh_records

    assert eh_records.Unit is Unit
    assert eh_records.load is load
    assert eh_records.context is context
    assert eh_records.visible is visible


def test_domain_loader_and_visible_temporal_boundary():
    units, deleted, edits = load(DATA_DIR)
    assert len(units) > 0
    assert all(isinstance(u, Unit) for u in units)

    vis = visible(DATA_DIR, "2026-09-18T18:00:00-07:00")
    assert len(vis) > 0
    assert len(vis) <= len(units)

    ctx = context(DATA_DIR)
    assert "avail" in ctx and "record_of" in ctx and "words" in ctx and "deleted" in ctx

    idx = BM25Index(vis[:50])
    hits = idx.search("meeting", top_k=5)
    assert isinstance(hits, list)


def test_production_modules_import_without_eval_harness():
    """Verify all production modules import and run without eval_harness on sys.path or in sys.modules."""
    script = """
import sys
# Block any import of eval_harness
class BlockEvalHarness:
    def find_spec(self, fullname, path, target=None):
        if fullname == "eval_harness" or fullname.startswith("eval_harness."):
            raise ImportError(f"Blocked import of {fullname}")
        return None

sys.meta_path.insert(0, BlockEvalHarness())

import src.domain.records
import src.ingestion.chunker
import src.ingestion.loader
import src.retrieval.bm25
import src.retrieval.temporal
import src.retrieval.dense
import src.retrieval.reranker
import src.retrieval.decomposition
import src.retrieval.hybrid
import src.generation.generator
import src.pipeline
import src.api.app

assert "eval_harness" not in sys.modules
print("OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT_DIR),
        env={"PATH": "", "PYTHONPATH": str(ROOT_DIR), "CHRONEXA_OFFLINE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    assert proc.stdout.strip().endswith("OK")


def test_decomposition_claude_cli_uses_llm_client_not_eval_harness():
    mock_client = MagicMock()
    mock_client.provider = "claude-cli"
    mock_client.call.return_value = '{"sub_queries": ["q1"], "entities": [], "time_references": []}'

    with (
        patch("src.retrieval.decomposition.is_offline_mode", return_value=False),
        patch("src.core.llm_client.LLMClient", return_value=mock_client),
    ):
        result = _call_repo_llm("decompose this")

    assert result == '{"sub_queries": ["q1"], "entities": [], "time_references": []}'
    mock_client.call.assert_called_once()
    assert not Path(ROOT_DIR / "src/retrieval/decomposition.py").read_text().count("eval_harness")
