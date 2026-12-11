"""Shared pytest fixtures for Chronexa API tests."""

import pytest
from fastapi.testclient import TestClient

from src.api.app import app, reset_rate_limits
from src.api.deps import EngineState
from src.db.session import Base, engine


@pytest.fixture(scope="session", autouse=True)
def _init_test_db_schema():
    """Ensure SQLAlchemy tables exist in the test database."""
    Base.metadata.create_all(bind=engine)


@pytest.fixture(autouse=True)
def _reset_rate_limits_per_test():
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture(scope="module")
def client():
    """FastAPI TestClient with engines initialized in deterministic offline mode."""
    state = EngineState.get_instance(pre_warm=False)
    if state.action_parser is not None:
        state.action_parser.provider = "none"
    if state.generator is not None:
        state.generator.provider = "none"
    with TestClient(app) as c:
        yield c
