"""Shared pytest fixtures with xdist-safe per-test SQLite isolation."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine

import app.database as app_db
import app.models
from app.config import get_settings
from app.database import get_session
from app.main import app
from app.seed import seed


@pytest.fixture
def db_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create an isolated SQLite engine per test (safe under pytest-xdist)."""
    db_file = tmp_path / "test_gov_insights.db"
    test_engine = create_engine(
        f"sqlite:///{db_file}",
        echo=False,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    SQLModel.metadata.create_all(test_engine)
    monkeypatch.setattr(app_db, "engine", test_engine)
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def session(db_engine) -> Iterator[Session]:
    """Provide a clean SQLModel Session backed by the isolated test engine."""
    with Session(db_engine) as s:
        yield s


@pytest.fixture
def seeded_session(session: Session) -> Session:
    """Provide a Session pre-seeded with Nigeria zones, states, 774 LGAs, courts, and sources."""
    seed(session)
    return session


@pytest.fixture
def client(db_engine) -> Iterator[TestClient]:
    """Provide a FastAPI TestClient wired to the isolated per-test SQLite engine."""

    def _override_get_session() -> Iterator[Session]:
        with Session(db_engine) as s:
            yield s

    app.dependency_overrides[get_session] = _override_get_session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    """Ensure cached Settings do not leak across tests in the same xdist worker."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
