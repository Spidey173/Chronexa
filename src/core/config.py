"""Global configuration and path management using Pydantic Settings."""

import logging
import os
import secrets
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic_settings import BaseSettings, SettingsConfigDict

_TRUTHY_BOOL_VALUES = {"1", "true", "t", "yes", "y", "on"}
_FALSY_BOOL_VALUES = {"0", "false", "f", "no", "n", "off", ""}


def parse_bool_env(value: Optional[str], default: bool = False) -> bool:
    """Parse common boolean environment strings safely."""
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in _TRUTHY_BOOL_VALUES:
        return True
    if normalized in _FALSY_BOOL_VALUES:
        return False
    return default


# Base paths
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT_DIR / "data"
EVALS_DIR = ROOT_DIR / "evals"
OUTPUTS_DIR = ROOT_DIR / "outputs"

# Ensure output directory exists (fallback to OS temp dir on read-only serverless filesystems)
_config_logger = logging.getLogger(__name__)
try:
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
except (OSError, PermissionError):
    OUTPUTS_DIR = Path(tempfile.gettempdir()) / "chronexa_outputs"
    try:
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _config_logger.warning(
            "Could not create fallback outputs directory %s: %s", OUTPUTS_DIR, exc
        )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"), env_file_encoding="utf-8", extra="ignore"
    )

    # Service & Database
    ENVIRONMENT: str = "development"
    DATABASE_URL: str = "sqlite:///./chronexa.db"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_RECYCLE: int = 1800
    DB_POOL_TIMEOUT: int = 30
    AUTO_CREATE_TABLES: bool = False
    DEMO_MODE: bool = False
    HOST: str = "127.0.0.1"
    PORT: int = 8000

    # Rate Limiting & Networking
    RATE_LIMIT_PER_MINUTE: int = 60
    RATE_LIMIT_MAX_TRACKED_IPS: int = 10000
    RATE_LIMIT_PRUNE_INTERVAL_SEC: float = 60.0
    TRUSTED_PROXIES: Optional[str] = None
    CORS_ALLOWED_ORIGINS: Optional[str] = None
    FASTEMBED_CACHE_DIR: Optional[str] = None
    EMBEDDINGS_CACHE_DIR: Optional[str] = None

    # Retrieval Source Routing (metadata-driven)
    ADJACENT_SEGMENT_SOURCE_TYPES: tuple[str, ...] = ("meeting",)
    CALENDAR_SOURCE_TYPES: tuple[str, ...] = ("calendar",)

    # Auth & Security
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 14
    OAUTH_ENCRYPTION_KEY: Optional[str] = None

    # Runtime Modes & Workspace Locale
    CHRONEXA_OFFLINE: bool = False
    INTEGRATION_MODE: str = "mock"  # "mock" or "live"
    WORKSPACE_TIMEZONE: str = "America/Los_Angeles"

    # Durable Action Execution Worker
    ACTION_EXECUTION_MAX_ATTEMPTS: int = 3
    ACTION_EXECUTION_BASE_BACKOFF_SEC: float = 2.0
    ACTION_EXECUTION_MAX_BACKOFF_SEC: float = 60.0
    ACTION_EXECUTION_LOCK_TIMEOUT_SEC: float = 300.0
    ACTION_WORKER_ENABLED: bool = True
    ACTION_WORKER_POLL_INTERVAL_SEC: float = 5.0

    # LLM Providers & Keys
    GROQ_API_KEY: Optional[str] = None
    GROQ_MODEL: str = "qwen/qwen3.8-27b"

    OPENAI_API_KEY: Optional[str] = None
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"

    ANTHROPIC_API_KEY: Optional[str] = None
    ANTHROPIC_MODEL: str = "claude-haiku-4-5-20251001"

    GEMINI_API_KEY: Optional[str] = None
    GEMINI_MODEL: str = "gemini-flash-latest"

    CLAUDE_MODEL: str = "haiku"

    # External Integrations (Fallback environment credentials)
    SLACK_BOT_TOKEN: Optional[str] = None
    GMAIL_CREDENTIALS: Optional[str] = None
    CALENDAR_CREDENTIALS: Optional[str] = None

    def model_post_init(self, __context: object) -> None:
        tz_name = (self.WORKSPACE_TIMEZONE or "").strip() or "America/Los_Angeles"
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(
                f"Invalid WORKSPACE_TIMEZONE '{tz_name}': must be a valid IANA timezone name."
            ) from exc
        self.WORKSPACE_TIMEZONE = tz_name

        if not (self.JWT_SECRET_KEY or "").strip():
            if (self.ENVIRONMENT or "").strip().lower() != "production":
                self.JWT_SECRET_KEY = secrets.token_urlsafe(48)
                _config_logger.warning(
                    "JWT_SECRET_KEY not configured for %s environment; generated an ephemeral "
                    "runtime secret (tokens will not persist across restarts).",
                    self.ENVIRONMENT,
                )


DEFAULT_DEV_JWT_SECRET = "chronexa-insecure-dev-secret-key-change-in-prod"
MIN_PRODUCTION_JWT_SECRET_LENGTH = 32
_INSECURE_SECRET_MARKERS = (
    "change",
    "insecure",
    "placeholder",
    "default",
    "replace_me",
    "your_",
)


def validate_production_security(cfg: Optional[Settings] = None) -> None:
    """Fail fast on startup if production configuration uses insecure secrets or demo mode."""
    active = cfg or settings
    if (active.ENVIRONMENT or "").strip().lower() != "production":
        return

    if active.DEMO_MODE:
        raise RuntimeError(
            "Production startup blocked: DEMO_MODE must be false when ENVIRONMENT=production."
        )

    secret = (active.JWT_SECRET_KEY or "").strip()
    if not secret:
        raise RuntimeError(
            "Production startup blocked: JWT_SECRET_KEY must be set to a strong random secret "
            f"(at least {MIN_PRODUCTION_JWT_SECRET_LENGTH} characters). "
            'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )

    if secret == DEFAULT_DEV_JWT_SECRET or any(
        marker in secret.lower() for marker in _INSECURE_SECRET_MARKERS
    ):
        raise RuntimeError(
            "Production startup blocked: JWT_SECRET_KEY uses an insecure default or placeholder value. "
            "Provide a unique cryptographically random secret via the JWT_SECRET_KEY environment variable."
        )

    if len(secret) < MIN_PRODUCTION_JWT_SECRET_LENGTH:
        raise RuntimeError(
            "Production startup blocked: JWT_SECRET_KEY is too short "
            f"(minimum {MIN_PRODUCTION_JWT_SECRET_LENGTH} characters required)."
        )

    if active.OAUTH_ENCRYPTION_KEY:
        from cryptography.fernet import Fernet

        try:
            Fernet(active.OAUTH_ENCRYPTION_KEY.strip().encode("ascii"))
        except Exception as exc:
            raise RuntimeError(
                "Production startup blocked: OAUTH_ENCRYPTION_KEY is not a valid Fernet key."
            ) from exc


# Known retired upstream LLM models mapped to their official replacements.
RETIRED_LLM_MODELS: Dict[str, str] = {
    "claude-3-5-haiku-20241022": "claude-haiku-4-5-20251001",
}


def validate_runtime_config(cfg: Optional[Settings] = None) -> None:
    """Validate runtime timezone and LLM model configuration on startup."""
    active = cfg or settings

    tz_name = (os.environ.get("WORKSPACE_TIMEZONE") or active.WORKSPACE_TIMEZONE or "").strip()
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise RuntimeError(
            f"Startup blocked: invalid WORKSPACE_TIMEZONE '{tz_name}'. "
            "Set WORKSPACE_TIMEZONE to a valid IANA timezone (e.g., 'UTC', 'America/Los_Angeles')."
        ) from exc

    model_fields = (
        ("GROQ_MODEL", active.GROQ_MODEL),
        ("OPENAI_MODEL", active.OPENAI_MODEL),
        ("ANTHROPIC_MODEL", active.ANTHROPIC_MODEL),
        ("GEMINI_MODEL", active.GEMINI_MODEL),
        ("CLAUDE_MODEL", active.CLAUDE_MODEL),
    )
    for env_name, model_value in model_fields:
        resolved = (os.environ.get(env_name) or model_value or "").strip()
        if not resolved:
            raise RuntimeError(f"Startup blocked: {env_name} must not be empty.")
        replacement = RETIRED_LLM_MODELS.get(resolved)
        if replacement:
            _config_logger.warning(
                "%s is set to retired model '%s'; migrate to '%s'.",
                env_name,
                resolved,
                replacement,
            )


def get_workspace_timezone(override: Optional[str] = None) -> ZoneInfo:
    """Resolve and validate the active workspace IANA ZoneInfo."""
    raw = (
        override
        if override is not None
        else (os.environ.get("WORKSPACE_TIMEZONE") or settings.WORKSPACE_TIMEZONE)
    )
    name = (raw or "America/Los_Angeles").strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(
            f"Invalid WORKSPACE_TIMEZONE '{name}': must be a valid IANA timezone name."
        ) from exc


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()


def is_offline_mode() -> bool:
    """Return True when offline mode is enabled via settings or runtime env override."""
    env_val = os.environ.get("CHRONEXA_OFFLINE")
    if env_val is not None:
        return parse_bool_env(env_val, default=settings.CHRONEXA_OFFLINE)
    return settings.CHRONEXA_OFFLINE


def resolve_fastembed_cache_dir(override: Optional[str] = None) -> Optional[str]:
    """Resolve the FastEmbed ONNX model cache directory consistently across build and runtime.

    Precedence:
    1. Explicit `override` argument
    2. `FASTEMBED_CACHE_PATH` (native FastEmbed environment variable)
    3. `FASTEMBED_CACHE_DIR` env var or `settings.FASTEMBED_CACHE_DIR` (legacy Chronexa override)
    4. Repository-bundled `fastembed_cache/` directory if present
    5. `None` (delegates to FastEmbed's default cache resolution)
    """
    candidates = (
        override,
        os.environ.get("FASTEMBED_CACHE_PATH"),
        os.environ.get("FASTEMBED_CACHE_DIR"),
        settings.FASTEMBED_CACHE_DIR,
    )
    for candidate in candidates:
        if candidate and candidate.strip():
            return candidate.strip()

    bundled = ROOT_DIR / "fastembed_cache"
    if bundled.exists():
        return str(bundled)
    return None


def resolve_embeddings_cache_dir(override: Optional[str] = None) -> Path:
    """Resolve the directory used for persisted FAISS/NPZ embedding caches."""
    candidates = (
        override,
        os.environ.get("EMBEDDINGS_CACHE_DIR"),
        settings.EMBEDDINGS_CACHE_DIR,
    )
    for candidate in candidates:
        if candidate and candidate.strip():
            return Path(candidate.strip())

    legacy = ROOT_DIR / "data" / "embeddings"
    if legacy.exists():
        return legacy
    return ROOT_DIR / ".cache" / "embeddings"
