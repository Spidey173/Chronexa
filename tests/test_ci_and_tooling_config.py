"""Regression tests for Phase 9 CI, Ruff, Mypy, and Makefile configuration."""

import tomllib

from src.core.config import ROOT_DIR


def test_pyproject_strict_ruff_and_mypy_settings():
    data = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))

    ruff_select = set(data["tool"]["ruff"]["lint"]["select"])
    for rule in ("E", "F", "W", "B", "S"):
        assert rule in ruff_select

    mypy_cfg = data["tool"]["mypy"]
    assert mypy_cfg["check_untyped_defs"] is True
    assert mypy_cfg["warn_unused_ignores"] is True


def test_ci_workflow_includes_postgres_service_and_container_verification():
    ci_text = (ROOT_DIR / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    # Removed Vercel entrypoint directory must not appear in lint commands
    assert "eval_harness api" not in ci_text

    # PostgreSQL service container + Alembic cycle + integration suite
    assert "postgres-integration:" in ci_text
    assert "image: postgres:16-alpine" in ci_text
    assert "alembic upgrade head" in ci_text
    assert "alembic downgrade base" in ci_text
    assert "tests/test_durable_action_worker.py" in ci_text
    assert "tests/test_multi_tenant_and_ingestion.py" in ci_text

    # Non-root container verification
    assert "getpass.getuser() == 'chronexa'" in ci_text
    assert "EMBEDDINGS_CACHE_DIR" in ci_text


def test_makefile_lint_paths_match_repository():
    makefile = (ROOT_DIR / "Makefile").read_text(encoding="utf-8")
    assert "eval_harness api" not in makefile
    assert "PYTHONPATH := ." in makefile
