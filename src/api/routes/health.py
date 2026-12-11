"""System health check endpoints."""

import logging
import os

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.api.deps import EngineState, get_engine
from src.api.schemas import HealthResponse
from src.core.config import settings
from src.db.session import get_db

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/health", response_model=HealthResponse, tags=["System"])
@router.get("/api/health", response_model=HealthResponse, include_in_schema=False)
def health_check(
    response: Response,
    engine: EngineState = Depends(get_engine),
    db: Session = Depends(get_db),
):
    db_status = "connected"
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        logger.warning("Database health check failed.", exc_info=True)
        db_status = "disconnected"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    vec_count = 0
    if hasattr(engine.retriever, "dense") and engine.retriever.dense is not None:
        if (
            hasattr(engine.retriever.dense, "vector_store")
            and engine.retriever.dense.vector_store is not None
        ):
            vec_count = engine.retriever.dense.vector_store.count()
        elif hasattr(engine.retriever.dense, "embedding_cache"):
            vec_count = len(engine.retriever.dense.embedding_cache)

    is_cloud = bool(
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("RENDER")
        or os.environ.get("FLY_ALLOC_ID")
        or os.environ.get("K_SERVICE")
    )
    # loopback_only was originally for local-only binding (127.0.0.1); on cloud/serverless it is False
    is_loopback = False if is_cloud else bool(getattr(settings, "LOOPBACK_ONLY", True))
    mode_str = "cloud_serverless" if is_cloud else "live_local_engine"
    is_offline = settings.CHRONEXA_OFFLINE

    rate_limiter_mode = (
        "hybrid_postgres_memory"
        if (getattr(settings, "DATABASE_URL", None) and "postgresql" in settings.DATABASE_URL)
        else "in_memory_per_instance"
    )

    return HealthResponse(
        status="ok" if db_status == "connected" else "degraded",
        mode=mode_str,
        database=db_status,
        vector_store_count=vec_count,
        corpus_size=engine.corpus_size,
        offline=is_offline,
        loopback_only=is_loopback,
        version="2.0.0",
        rate_limiter=rate_limiter_mode,
    )
