"""Tests for Phase 7: LLM model validation & configurable workspace timezone / DST handling."""

from datetime import timedelta

import pytest

from src.actions.parser import ActionParser
from src.actions.schema import _validate_iso_datetime
from src.core.config import (
    RETIRED_LLM_MODELS,
    Settings,
    get_workspace_timezone,
    settings,
    validate_runtime_config,
)
from src.core.llm_client import LLMClient
from src.domain.records import _dt as domain_dt, get_workspace_tz
from src.ingestion.chunker import _dt as chunker_dt
from src.retrieval.temporal import parse_iso_datetime


def test_default_llm_models_are_active_and_not_retired():
    assert settings.ANTHROPIC_MODEL == "claude-haiku-4-5-20251001"
    assert settings.GROQ_MODEL == "qwen/qwen3.8-27b"
    assert settings.ANTHROPIC_MODEL not in RETIRED_LLM_MODELS
    assert settings.GROQ_MODEL not in RETIRED_LLM_MODELS


def test_llm_client_uses_active_anthropic_default_and_warns_on_retired(monkeypatch, caplog):
    monkeypatch.setenv("CHRONEXA_OFFLINE", "0")
    for var in ("GROQ_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_MODEL"):
        monkeypatch.setenv(var, "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")

    client = LLMClient()
    assert client.provider == "anthropic"
    assert client.model == "claude-haiku-4-5-20251001"

    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-3-5-haiku-20241022")
    with caplog.at_level("WARNING"):
        retired_client = LLMClient()
    assert retired_client.model == "claude-3-5-haiku-20241022"
    assert any("retired" in rec.message.lower() for rec in caplog.records)


def test_validate_runtime_config_checks_timezone_and_models(monkeypatch, caplog):
    # Valid default config succeeds cleanly
    monkeypatch.delenv("WORKSPACE_TIMEZONE", raising=False)
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    validate_runtime_config(Settings(WORKSPACE_TIMEZONE="UTC"))

    # Invalid timezone blocks startup
    monkeypatch.setenv("WORKSPACE_TIMEZONE", "Mars/Olympus_Mons")
    with pytest.raises(RuntimeError, match="WORKSPACE_TIMEZONE"):
        validate_runtime_config(settings)

    # Retired model logs migration warning
    monkeypatch.setenv("WORKSPACE_TIMEZONE", "UTC")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-3-5-haiku-20241022")
    with caplog.at_level("WARNING"):
        validate_runtime_config(settings)
    assert any("claude-haiku-4-5-20251001" in rec.message for rec in caplog.records)


def test_settings_rejects_invalid_workspace_timezone():
    with pytest.raises(ValueError, match="Invalid WORKSPACE_TIMEZONE"):
        Settings(WORKSPACE_TIMEZONE="Invalid/Zone_Name")

    with pytest.raises(ValueError, match="Invalid WORKSPACE_TIMEZONE"):
        get_workspace_tz("Not/A_Timezone")

    with pytest.raises(ValueError, match="Invalid WORKSPACE_TIMEZONE"):
        get_workspace_timezone("Not/A_Timezone")


def test_multi_timezone_and_dst_handling_across_modules(monkeypatch):
    # 1. America/Los_Angeles: Summer PDT (-07:00) vs Winter PST (-08:00)
    monkeypatch.setenv("WORKSPACE_TIMEZONE", "America/Los_Angeles")
    summer_la = parse_iso_datetime("2026-07-15T10:00:00")
    winter_la = parse_iso_datetime("2026-01-15T10:00:00")
    assert summer_la.utcoffset() == timedelta(hours=-7)
    assert winter_la.utcoffset() == timedelta(hours=-8)
    assert domain_dt("2026-01-15T10:00:00").utcoffset() == timedelta(hours=-8)
    assert chunker_dt("2026-07-15T10:00:00").utcoffset() == timedelta(hours=-7)
    assert _validate_iso_datetime("2026-01-15T10:00:00", "start").utcoffset() == timedelta(hours=-8)

    # 2. Asia/Kolkata: fixed +05:30 offset (no DST)
    monkeypatch.setenv("WORKSPACE_TIMEZONE", "Asia/Kolkata")
    ist_summer = parse_iso_datetime("2026-07-15T10:00:00")
    ist_winter = parse_iso_datetime("2026-01-15T10:00:00")
    assert ist_summer.utcoffset() == timedelta(hours=5, minutes=30)
    assert ist_winter.utcoffset() == timedelta(hours=5, minutes=30)
    assert domain_dt("2026-07-15T10:00:00").utcoffset() == timedelta(hours=5, minutes=30)
    assert chunker_dt("2026-07-15T10:00:00").utcoffset() == timedelta(hours=5, minutes=30)
    assert _validate_iso_datetime("2026-07-15T10:00:00", "due").utcoffset() == timedelta(
        hours=5, minutes=30
    )

    # 3. Europe/London: Winter GMT (+00:00) vs Summer BST (+01:00)
    monkeypatch.setenv("WORKSPACE_TIMEZONE", "Europe/London")
    assert parse_iso_datetime("2026-01-15T12:00:00").utcoffset() == timedelta(hours=0)
    assert parse_iso_datetime("2026-07-15T12:00:00").utcoffset() == timedelta(hours=1)

    # 4. Explicit offset in timestamp is always preserved regardless of WORKSPACE_TIMEZONE
    explicit = parse_iso_datetime("2026-07-15T10:00:00+09:00")
    assert explicit.utcoffset() == timedelta(hours=9)


def test_action_parser_uses_configured_workspace_timezone(monkeypatch):
    monkeypatch.setenv("WORKSPACE_TIMEZONE", "Asia/Kolkata")
    parser = ActionParser()
    parser.provider = "none"

    # Naive as_of picks up +05:30 from WORKSPACE_TIMEZONE
    actions = parser.parse(
        command="Remind me tomorrow at 9am to review metrics",
        as_of="2026-09-18T18:00:00",
    )
    assert len(actions) == 1
    assert actions[0]["type"] == "reminder.create"
    assert actions[0]["args"]["due"].endswith("+05:30")
