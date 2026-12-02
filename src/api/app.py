"""FastAPI Application factory and lifespan configuration."""
import logging
import time
from collections import defaultdict
from typing import Dict, List
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.core.config import settings, ROOT_DIR, validate_production_security
from src.api.routes import router
from src.api.deps import EngineState
from src.db.session import engine, Base

logger = logging.getLogger(__name__)

MAX_REQUEST_BODY_BYTES = 64 * 1024

# In-memory per-IP sliding window rate limiter
_RATE_LIMIT_PER_MINUTE = getattr(settings, "RATE_LIMIT_PER_MINUTE", 60)
_RATE_LIMIT_WINDOW_SEC = 60.0
_ip_request_timestamps: Dict[str, List[float]] = defaultdict(list)


def _is_rate_limited(client_ip: str, check_db: bool = True) -> bool:
    """Two-tier sliding window rate limiter:
    1. Tier 1: Fast in-memory per-instance sliding window cache (0ms overhead, protects container).
    2. Tier 2: Neon PostgreSQL persistent table for distributed multi-instance serverless.
    Fails open to Tier 1 if Neon is slow or unreachable; skips Tier 2 on health checks.
    """
    now = time.time()
    cutoff = now - _RATE_LIMIT_WINDOW_SEC

    # Tier 1: In-memory sliding window check
    timestamps = [t for t in _ip_request_timestamps[client_ip] if t > cutoff]
    if len(timestamps) >= _RATE_LIMIT_PER_MINUTE:
        _ip_request_timestamps[client_ip] = timestamps
        return True

    # Tier 2: Persistent database-backed check for distributed serverless functions
    if (
        check_db
        and getattr(settings, "DATABASE_URL", None)
        and "postgresql" in settings.DATABASE_URL
        and not getattr(settings, "DEMO_MODE", False)
    ):
        try:
            import random
            from src.db.session import SessionLocal
            from src.db.models import RateLimitRecord
            db = SessionLocal()
            try:
                # Query recent requests in sliding window
                db_count = db.query(RateLimitRecord).filter(
                    RateLimitRecord.client_ip == client_ip,
                    RateLimitRecord.timestamp > cutoff
                ).count()
                if db_count >= _RATE_LIMIT_PER_MINUTE:
                    return True
                # Record event in database
                db.add(RateLimitRecord(client_ip=client_ip, timestamp=now))
                # Probabilistic pruning (~10% of requests) cleans old records across instances
                if random.random() < 0.10:
                    db.query(RateLimitRecord).filter(
                        RateLimitRecord.timestamp < cutoff - 60
                    ).delete(synchronize_session=False)
                db.commit()
            finally:
                db.close()
        except Exception:
            # Intentionally fail open to Tier 1 in-memory limiter if the DB is slow or unreachable
            logger.warning(
                "Persistent rate-limit DB check failed for client %s; falling back to in-memory limiter.",
                client_ip,
                exc_info=True,
            )

    timestamps.append(now)
    _ip_request_timestamps[client_ip] = timestamps
    return False


def reset_rate_limits():
    """Helper for testing to reset rate limit states."""
    _ip_request_timestamps.clear()
    if (
        getattr(settings, "DATABASE_URL", None)
        and "postgresql" in settings.DATABASE_URL
        and not getattr(settings, "DEMO_MODE", False)
    ):
        try:
            from src.db.session import SessionLocal
            from src.db.models import RateLimitRecord
            db = SessionLocal()
            try:
                db.query(RateLimitRecord).delete()
                db.commit()
            finally:
                db.close()
        except Exception:
            logger.warning("Failed to reset persistent rate-limit records in database.", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail fast if production secrets or security settings are misconfigured
    validate_production_security(settings)

    # Alembic migrations are authoritative for schema management.
    # Only allow automatic create_all() in non-production when explicitly enabled.
    if settings.AUTO_CREATE_TABLES and settings.ENVIRONMENT.strip().lower() != "production":
        logger.warning(
            "AUTO_CREATE_TABLES=true in %s environment: calling Base.metadata.create_all(). "
            "Use 'alembic upgrade head' for authoritative schema management.",
            settings.ENVIRONMENT,
        )
        Base.metadata.create_all(bind=engine)

    # Pre-warm AI engines
    EngineState.get_instance(pre_warm=False)
    yield


app = FastAPI(
    title="Chronexa API",
    description="Workplace Memory System & Safe Action Assistant API with Point-in-Time Retrieval and Human-in-the-Loop Dry-Runs",
    version="2.0.0",
    lifespan=lifespan
)

# Custom CORS & Security Middleware
@app.middleware("http")
async def security_and_limits_middleware(request: Request, call_next):
    # 1. Block access to hidden files (.env, .git) and internal source/data directories
    path = request.url.path
    if (
        "/.env" in path
        or "/.git" in path
        or path.startswith(("/src/", "/tests/", "/eval/", "/data/"))
        or any(part.startswith(".") for part in Path(path).parts)
    ):
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                "error": "Forbidden: Access to hidden files, system configuration, and internal source code is forbidden.",
                "detail": "Forbidden: Access denied",
                "status": "error"
            }
        )

    # 2. Per-IP Rate Limiting (60 requests/minute)
    client_ip = request.client.host if request.client else "127.0.0.1"
    is_health = path in ("/health", "/api/health")
    if _is_rate_limited(client_ip, check_db=(not is_health)):
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "error": "Too Many Requests: Rate limit exceeded (60 req/min). Please try again shortly.",
                "detail": "Rate limit exceeded",
                "status": "error"
            }
        )

    # 3. Enforce maximum request body size (64 KB)
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_REQUEST_BODY_BYTES:
                return JSONResponse(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    content={
                        "error": f"Payload Too Large: Maximum allowed body is {MAX_REQUEST_BODY_BYTES} bytes.",
                        "detail": f"Payload Too Large: Maximum allowed body is {MAX_REQUEST_BODY_BYTES} bytes.",
                        "status": "error"
                    }
                )
        except ValueError:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": "Invalid Content-Length header", "status": "error"}
            )

    response = await call_next(request)

    # 3. Security headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"

    return response


# CORS configuration: Restricted to official frontend and localhost for development
allowed_origins = [
    "https://chronexa17.vercel.app",
    "http://localhost:3000",
    "http://localhost:8000",
    "http://localhost:8001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8001",
]
if getattr(settings, "CORS_ALLOWED_ORIGINS", None):
    extra = [o.strip() for o in settings.CORS_ALLOWED_ORIGINS.split(",") if o.strip()]
    allowed_origins.extend(extra)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


# Standardized error response handlers with both "error" and "detail"
@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": str(exc.detail),
            "detail": str(exc.detail),
            "status": "error"
        }
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    first_err = errors[0] if errors else {"msg": "Validation error"}
    err_msg = f"{first_err.get('loc', ['parameter'])[-1]}: {first_err.get('msg', 'invalid')}"
    safe_details = []
    for err in errors:
        loc = list(err.get("loc", []))
        item = {
            "type": err.get("type", "value_error"),
            "loc": loc,
            "msg": str(err.get("msg", "Validation error")),
        }
        # Never echo sensitive fields (passwords, tokens, secrets) back in validation errors
        loc_lower = ".".join(str(p).lower() for p in loc)
        if not any(s in loc_lower for s in ("password", "token", "secret", "credential")):
            if "input" in err and isinstance(err["input"], (str, int, float, bool, type(None))):
                item["input"] = err["input"]
        safe_details.append(item)
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={
            "error": err_msg,
            "detail": safe_details,
            "status": "error"
        }
    )


# Include API routes
app.include_router(router)


FRONTEND_DIR = ROOT_DIR / "frontend"


# Root route: serve frontend/index.html if it exists, or API info
@app.get("/", include_in_schema=False)
def serve_root():
    index_path = FRONTEND_DIR / "index.html"
    if index_path.exists():
        return FileResponse(str(index_path))
    return {
        "service": "Chronexa API",
        "version": "2.0.0",
        "status": "online",
        "docs": "/docs"
    }


@app.get("/styles.css", include_in_schema=False)
def serve_styles():
    p = FRONTEND_DIR / "styles.css"
    if p.exists():
        return FileResponse(str(p), media_type="text/css")
    raise StarletteHTTPException(status_code=404, detail="styles.css not found")


@app.get("/data.js", include_in_schema=False)
def serve_data():
    p = FRONTEND_DIR / "data.js"
    if p.exists():
        return FileResponse(str(p), media_type="application/javascript")
    raise StarletteHTTPException(status_code=404, detail="data.js not found")


@app.get("/app.js", include_in_schema=False)
def serve_app_js():
    p = FRONTEND_DIR / "app.js"
    if p.exists():
        return FileResponse(str(p), media_type="application/javascript")
    raise StarletteHTTPException(status_code=404, detail="app.js not found")


@app.get("/js/{filename}", include_in_schema=False)
def serve_frontend_module(filename: str):
    if not filename.endswith(".js") or "/" in filename or "\\" in filename or ".." in filename:
        raise StarletteHTTPException(status_code=404, detail="Module not found")
    js_dir = (FRONTEND_DIR / "js").resolve()
    target = (js_dir / filename).resolve()
    if target.parent != js_dir or not target.exists():
        raise StarletteHTTPException(status_code=404, detail=f"js/{filename} not found")
    return FileResponse(str(target), media_type="application/javascript")
