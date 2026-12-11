"""Tests for Phase 2: Docker and FastEmbed model-cache reliability."""

from unittest.mock import patch

import pytest

from src.core.config import ROOT_DIR, resolve_fastembed_cache_dir
from src.retrieval.dense import DenseRetriever
from src.retrieval.reranker import CrossEncoderReranker


def test_resolve_fastembed_cache_dir_precedence(monkeypatch, tmp_path):
    custom_override = str(tmp_path / "override")
    native_path = str(tmp_path / "native")
    legacy_dir = str(tmp_path / "legacy")

    monkeypatch.setenv("FASTEMBED_CACHE_PATH", native_path)
    monkeypatch.setenv("FASTEMBED_CACHE_DIR", legacy_dir)

    assert resolve_fastembed_cache_dir(custom_override) == custom_override
    assert resolve_fastembed_cache_dir() == native_path

    monkeypatch.delenv("FASTEMBED_CACHE_PATH")
    assert resolve_fastembed_cache_dir() == legacy_dir

    monkeypatch.delenv("FASTEMBED_CACHE_DIR")
    with patch("src.core.config.settings.FASTEMBED_CACHE_DIR", None):
        resolved = resolve_fastembed_cache_dir()
        bundled = ROOT_DIR / "fastembed_cache"
        if bundled.exists():
            assert resolved == str(bundled)
        else:
            assert resolved is None


def test_dense_and_reranker_load_offline_from_explicit_cache_dir(monkeypatch, tmp_path):
    bundled = ROOT_DIR / "fastembed_cache"
    if not bundled.exists():
        pytest.skip("Local fastembed_cache directory not present")

    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(bundled))
    monkeypatch.setenv("CHRONEXA_OFFLINE", "1")

    dense = DenseRetriever(cache_dir=tmp_path)
    assert dense.fastembed_cache_dir == str(bundled)
    assert dense.model is not None

    reranker = CrossEncoderReranker()
    assert reranker.cache_dir == str(bundled)
    assert reranker.is_available()


def test_dockerfile_fastembed_cache_and_non_root_invariants():
    dockerfile = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")

    assert "FASTEMBED_CACHE_PATH=/opt/fastembed_cache" in dockerfile
    assert "chown -R chronexa:chronexa /app /opt/fastembed_cache /home/chronexa" in dockerfile

    user_idx = dockerfile.index("USER chronexa")
    predownload_idx = dockerfile.index(
        "TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir=cache_dir)"
    )
    copy_app_idx = dockerfile.index("COPY --chown=chronexa:chronexa . .")
    cmd_idx = dockerfile.index("CMD [")

    # Non-root user must be active before model download, app copy, and runtime CMD
    assert user_idx < predownload_idx < copy_app_idx < cmd_idx
    assert "local_files_only=True" in dockerfile
    assert "/app/eval_harness" not in dockerfile


def test_dockerignore_excludes_secrets_and_local_caches():
    lines = {
        line.strip()
        for line in (ROOT_DIR / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert ".env" in lines
    assert "fastembed_cache" in lines
    assert ".cache" in lines
