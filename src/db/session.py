"""Database session and connection management."""

from typing import Any, Dict, Generator
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool
from src.core.config import settings

db_url = settings.DATABASE_URL or "sqlite:///./chronexa.db"
connect_args: Dict[str, Any] = {}

if db_url.startswith("postgresql"):
    # PostgreSQL connection (e.g. Neon serverless / Render / Docker Compose)
    try:
        import psycopg2  # noqa: F401

        if not db_url.startswith("postgresql+psycopg2://"):
            db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)
    except ImportError:
        pass

    engine = create_engine(
        db_url,
        pool_pre_ping=True,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_recycle=settings.DB_POOL_RECYCLE,
        pool_timeout=settings.DB_POOL_TIMEOUT,
    )
elif settings.DEMO_MODE or db_url == "sqlite:///:memory:":
    # Read-only serverless DEMO_MODE fallback: in-memory state shared across warm instance
    connect_args = {"check_same_thread": False}
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args=connect_args,
        poolclass=StaticPool,
    )
else:
    if db_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False

    engine = create_engine(
        db_url,
        connect_args=connect_args,
        pool_pre_ping=False,
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency for obtaining a database session with explicit rollback on error."""
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
