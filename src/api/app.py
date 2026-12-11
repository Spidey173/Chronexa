"""FastAPI Application factory and lifespan configuration."""

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.actions.worker import ActionWorkerLoop
from src.core.config import (
    settings,
    ROOT_DIR,
    validate_production_security,
    validate_runtime_config,
)
from src.api.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from src.api.routes import router
from src.api.deps import EngineState
from src.db.session import engine, Base

logger = logging.getLogger(__name__)

MAX_REQUEST_BODY_BYTES = 64 * 1024

# Static/health paths that skip persistent DB rate-limit round trips
_SKIP_DB_RATE_LIMIT_PATHS = frozenset(
    {"/", "/health", "/api/health", "/styles.css", "/data.js", "/app.js"}
)

rate_limiter = SlidingWindowRateLimiter(
    max_requests=getattr(settings, "RATE_LIMIT_PER_MINUTE", 60),
    window_sec=60.0,
    max_tracked_ips=getattr(settings, "RATE_LIMIT_MAX_TRACKED_IPS", 10000),
    prune_interval_sec=getattr(settings, "RATE_LIMIT_PRUNE_INTERVAL_SEC", 60.0),
)


def reset_rate_limits() -> None:
    """Helper for testing to reset rate limit states."""
    rate_limiter.reset()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail fast if production secrets or runtime configuration (timezone/models) are misconfigured
    validate_production_security(settings)
    validate_runtime_config(settings)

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

    # Start durable background action worker unless disabled or on serverless
    action_worker: Optional[ActionWorkerLoop] = None
    if settings.ACTION_WORKER_ENABLED and not os.environ.get("VERCEL"):
        action_worker = ActionWorkerLoop()
        action_worker.start()
    try:
        yield
    finally:
        if action_worker is not None:
            action_worker.stop()


app = FastAPI(
    title="Chronexa API",
    description="Workplace Memory System & Safe Action Assistant API with Point-in-Time Retrieval and Human-in-the-Loop Dry-Runs",
    version="2.0.0",
    lifespan=lifespan,
)


class _RequestBodyTooLargeError(Exception):
    """Internal sentinel raised when streamed ASGI request body exceeds MAX_REQUEST_BODY_BYTES."""


class RequestBodyLimitMiddleware:
    """Pure ASGI middleware enforcing a strict request body byte limit without buffering unbounded payloads.

    Enforces limits on:
    - Explicit Content-Length headers (fast rejection with HTTP 413; malformed headers with HTTP 400)
    - Chunked transfer-encoding or requests omitting Content-Length while consuming ASGI receive()
    """

    def __init__(self, app_asgi, max_body_bytes: int = MAX_REQUEST_BODY_BYTES):
        self.app = app_asgi
        self.max_body_bytes = max_body_bytes

    async def _send_json_error(self, send, status_code: int, message: str) -> None:
        resp = JSONResponse(
            status_code=status_code,
            content={"error": message, "detail": message, "status": "error"},
        )
        await resp({"type": "http"}, None, send)  # type: ignore[arg-type]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # 1. Fast check on Content-Length header when provided
        for header_name, header_val in scope.get("headers", ()):
            if header_name.lower() == b"content-length":
                try:
                    declared = int(header_val.decode("latin-1").strip())
                except ValueError:
                    await self._send_json_error(
                        send, status.HTTP_400_BAD_REQUEST, "Invalid Content-Length header"
                    )
                    return
                if declared < 0:
                    await self._send_json_error(
                        send, status.HTTP_400_BAD_REQUEST, "Invalid Content-Length header"
                    )
                    return
                if declared > self.max_body_bytes:
                    await self._send_json_error(
                        send,
                        status.HTTP_413_CONTENT_TOO_LARGE,
                        f"Payload Too Large: Maximum allowed body is {self.max_body_bytes} bytes.",
                    )
                    return
                break

        # 2. Streaming enforcement while consuming ASGI body chunks
        bytes_received = 0
        body_too_large = False
        response_started = False
        sent_413 = False
        err_msg = f"Payload Too Large: Maximum allowed body is {self.max_body_bytes} bytes."

        async def limited_receive():
            nonlocal bytes_received, body_too_large
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                bytes_received += len(chunk)
                if bytes_received > self.max_body_bytes:
                    body_too_large = True
                    raise _RequestBodyTooLargeError()
            return message

        async def tracking_send(message):
            nonlocal response_started, sent_413
            if body_too_large:
                # An inner handler (e.g. FastAPI body parser) caught the exception and tried to send 400/500.
                # Suppress it and emit a single clean 413 response instead.
                if not sent_413 and not response_started:
                    sent_413 = True
                    response_started = True
                    await self._send_json_error(send, status.HTTP_413_CONTENT_TOO_LARGE, err_msg)
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _RequestBodyTooLargeError:
            if not response_started and not sent_413:
                sent_413 = True
                await self._send_json_error(send, status.HTTP_413_CONTENT_TOO_LARGE, err_msg)


# Custom Security & Rate-Limiting Middleware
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
                "status": "error",
            },
        )

    # 2. Per-IP Rate Limiting (60 requests/minute) with trusted-proxy IP resolution
    client_ip = extract_client_ip(request)
    skip_db = path in _SKIP_DB_RATE_LIMIT_PATHS or path.startswith("/js/")
    if await rate_limiter.is_rate_limited_async(client_ip, check_db=(not skip_db)):
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "error": "Too Many Requests: Rate limit exceeded (60 req/min). Please try again shortly.",
                "detail": "Rate limit exceeded",
                "status": "error",
            },
        )

    response = await call_next(request)

    # 3. Security headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"

    return response


# Enforce streaming 64 KB request body limit at the outermost ASGI layer
app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=MAX_REQUEST_BODY_BYTES)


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
if settings.CORS_ALLOWED_ORIGINS:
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
        content={"error": str(exc.detail), "detail": str(exc.detail), "status": "error"},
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
        content={"error": err_msg, "detail": safe_details, "status": "error"},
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
    return {"service": "Chronexa API", "version": "2.0.0", "status": "online", "docs": "/docs"}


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
