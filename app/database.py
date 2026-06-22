"""
app/database.py
────────────────
SQLAlchemy setup — async engine (FastAPI), sync engine (Celery tasks),
session factories, declarative base, and the create_all() startup call.
"""
from __future__ import annotations

from typing import AsyncGenerator

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


# ── Declarative base ──────────────────────────────────────────────────────────
class Base(DeclarativeBase):
    pass


# ── Detect SQLite (used in tests) vs Postgres (production) ───────────────────
# SQLite does not support pool_size / max_overflow / pool_timeout.
# When running under pytest with sqlite+aiosqlite:///:memory: we skip them.
_is_sqlite = settings.DATABASE_URL.startswith("sqlite")

# ── Async engine (used by FastAPI endpoints) ──────────────────────────────────
if _is_sqlite:
    # SQLite — minimal config for in-memory test database.
    # foreign_keys=ON is required so ON DELETE CASCADE works in tests.
    from sqlalchemy import event

    async_engine = create_async_engine(
        settings.DATABASE_URL,
        echo=settings.DEBUG,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(async_engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
else:
    # PostgreSQL — full production config
    async_engine = create_async_engine(
        settings.DATABASE_URL,
        echo=settings.DEBUG,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_timeout=settings.DB_POOL_TIMEOUT,
        pool_pre_ping=True,
        pool_recycle=3600,
    )

AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


# ── Sync engine (used by Celery workers — cannot use async) ───────────────────
_is_sqlite_sync = settings.DATABASE_URL_SYNC.startswith("sqlite")

if _is_sqlite_sync:
    sync_engine = create_engine(
        settings.DATABASE_URL_SYNC,
        connect_args={"check_same_thread": False},
    )
else:
    sync_engine = create_engine(
        settings.DATABASE_URL_SYNC,
        pool_size=5,
        max_overflow=10,
        pool_pre_ping=True,
        pool_recycle=3600,
    )

SyncSessionLocal = sessionmaker(
    bind=sync_engine,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


# ── FastAPI dependency ────────────────────────────────────────────────────────
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# ── Celery context manager ────────────────────────────────────────────────────
from contextlib import contextmanager

@contextmanager
def get_sync_db():
    session: Session = SyncSessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ── Called once at FastAPI startup ────────────────────────────────────────────
async def create_all_tables() -> None:
    """
    Creates tables only when running under pytest (SQLite in-memory DB).
    In production, schema is managed entirely by Alembic migrations.
    Never call this in production — run: alembic upgrade head
    """
    import app.models  # noqa: F401 — registers models with Base.metadata

    # Only auto-create tables for SQLite (tests).
    # Production uses PostgreSQL — Alembic handles all schema changes.
    if not _is_sqlite:
        return

    async with async_engine.begin() as conn:
        await conn.run_sync(lambda conn: Base.metadata.create_all(conn, checkfirst=True))

    # Seed PlatformStats row for tests
    from app.models import PlatformStats
    async with AsyncSessionLocal() as session:
        existing = await session.get(PlatformStats, 1)
        if existing is None:
            session.add(PlatformStats(id=1, blocked_upload_attempts=0))
            await session.commit()