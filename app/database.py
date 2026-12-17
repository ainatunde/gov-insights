"""Database engine, SQLite WAL setup, and session lifecycle."""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from typing import Any

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from app.config import get_settings

log = logging.getLogger("gov_insights.database")


def _build_engine():
    settings = get_settings()
    is_sqlite = settings.database_url.startswith("sqlite")
    connect_args = {"check_same_thread": False, "timeout": 30} if is_sqlite else {}
    kwargs: dict[str, Any] = {
        "echo": False,
        "connect_args": connect_args,
        "pool_pre_ping": True,
    }
    if not is_sqlite:
        kwargs["pool_size"] = max(5, settings.db_pool_size)
        kwargs["max_overflow"] = max(5, settings.db_max_overflow)
    eng = create_engine(settings.database_url, **kwargs)

    @event.listens_for(eng, "connect")
    def _configure_sqlite(dbapi_connection, _record) -> None:
        if isinstance(dbapi_connection, sqlite3.Connection):
            dbapi_connection.execute("PRAGMA busy_timeout=30000")
            dbapi_connection.execute("PRAGMA journal_mode=WAL")
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

    return eng


engine = _build_engine()


def init_db(target_engine=None) -> None:
    """Create schema tables if auto_create_schema is enabled."""
    import app.models  # noqa: F401

    eng = target_engine or engine
    settings = get_settings()
    if settings.auto_create_schema or target_engine is not None:
        SQLModel.metadata.create_all(eng)


def get_session() -> Iterator[Session]:
    with Session(engine) as session:
        yield session
