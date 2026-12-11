# Deployment & Configuration Guide

## Database Migrations (Alembic)

Alembic is the authoritative schema-management mechanism for Chronexa across SQLite and PostgreSQL. Application startup does **not** automatically create tables in production (`AUTO_CREATE_TABLES=false`).

Run migrations before starting the server or deploying a new release:

```bash
alembic upgrade head   # Apply all pending migrations to the configured DATABASE_URL
alembic current        # Show the currently applied revision
alembic history        # Inspect the full migration revision chain
```

For local development convenience only (non-production), you may opt into automatic table creation with `AUTO_CREATE_TABLES=true`, though running `alembic upgrade head` is recommended so local and production schemas stay identical.

## Production Security Checklist

When `ENVIRONMENT=production`, startup fails fast with a `RuntimeError` unless:

- `JWT_SECRET_KEY` is explicitly set to a unique, cryptographically random secret of at least 32 characters (no default or placeholder substrings such as `change`, `insecure`, or `placeholder`).
- `OAUTH_ENCRYPTION_KEY` is set to a valid Fernet key before users link OAuth credentials via `PUT /auth/me/oauth-tokens`.

Generate strong secrets with:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Docker Compose (FastAPI + PostgreSQL 16)

1. Copy `.env.example` to `.env` and set `POSTGRES_PASSWORD` and `JWT_SECRET_KEY` (required by `docker-compose.yml`).
2. Start the stack:

```bash
docker compose up --build
```

3. Run migrations against the container database if initializing a fresh PostgreSQL volume:

```bash
docker compose exec api alembic upgrade head
```

The API listens on `http://localhost:8001` by default (`API_PORT` in `docker-compose.yml`), and PostgreSQL 16 listens on `5433` (`POSTGRES_PORT`).

## Standalone Docker Container

```bash
docker build -t chronexa:latest .
docker run -p 8000:8000 --env-file .env chronexa:latest
```

## Vercel Serverless Deployment

`scripts/deploy_backend.sh` stages `src/`, `api/index.py`, `eval_harness/`, `data/`, and `fastembed_cache/` for deployment to `chronexa-api` on Vercel with `CHRONEXA_OFFLINE=1`, `INTEGRATION_MODE=mock`, and `DEMO_MODE=1`.

## All Environment Variables (`src/core/config.py`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `ENVIRONMENT` | `development` | `development` or `production` (enforces secret validation in `production`) |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | Server bind address and port |
| `DATABASE_URL` | `sqlite:///./chronexa.db` | SQLite or PostgreSQL connection URI |
| `AUTO_CREATE_TABLES` | `False` | Non-production dev convenience only; ignored in `production` |
| `DEMO_MODE` | `False` | Enables public demo access and sandbox capping behavior |
| `RATE_LIMIT_PER_MINUTE` | `60` | Per-IP sliding window limit |
| `CORS_ALLOWED_ORIGINS` | `None` | Comma-separated extra CORS origins |
| `FASTEMBED_CACHE_DIR` | `None` | Override FastEmbed ONNX model cache path |
| `JWT_SECRET_KEY` | Dev fallback | Signing secret for JWT Bearer tokens (must be >= 32 random chars in production) |
| `JWT_ALGORITHM` / `JWT_EXPIRE_MINUTES` | `HS256` / `1440` | JWT algorithm and expiry |
| `OAUTH_ENCRYPTION_KEY` | `None` | Fernet key for encrypting stored user OAuth tokens at rest (required in production) |
| `CHRONEXA_OFFLINE` | `False` | Boolean (`0`/`1`/`true`/`false`/`yes`/`no`); disables external LLM API calls when true |
| `INTEGRATION_MODE` | `mock` | `mock` or `live` |
| `WORKSPACE_TIMEZONE` | `America/Los_Angeles` | Valid IANA timezone for naive timestamps and action prompts |
| `GROQ_API_KEY` / `GROQ_MODEL` | `None` / `qwen/qwen3.8-27b` | Groq credentials and model |
| `OPENAI_API_KEY` / `OPENAI_MODEL` / `OPENAI_BASE_URL` | `None` / `gpt-4o-mini` / OpenAI URL | OpenAI-compatible config |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_MODEL` | `None` / `claude-haiku-4-5-20251001` | Anthropic config |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | `None` / `gemini-flash-latest` | Google Gemini config |
| `CLAUDE_MODEL` | `haiku` | Claude CLI fallback model |
| `SLACK_BOT_TOKEN` / `GMAIL_CREDENTIALS` / `CALENDAR_CREDENTIALS` | `None` | Fallback integration credentials |

## Developer Commands (`Makefile` & `run.sh`)

```bash
make run      # Start local FastAPI server (uvicorn src.api.app:app --reload)
make test     # Run pytest suite
make lint     # Run ruff lint, ruff format --check, and mypy
make format   # Format code with ruff
./run.sh eval # Run offline retrieval & action benchmarks
```
