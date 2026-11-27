# # conftest.py
# import sys
# import os

# sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

"""
tests/conftest.py
──────────────────
Shared fixtures and helpers used across ALL test files.

IMPORTANT: env vars must be set before any app module is imported.
This file is loaded by pytest before any test module, so it is the
right place to do that.

Run the full suite:
    pytest tests/ -v

Run a single file:
    pytest tests/test_upload.py -v
"""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# ── 1. Project root on sys.path ───────────────────────────────────────────────
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ── 2. All env vars BEFORE any app import ─────────────────────────────────────
os.environ.setdefault("DATABASE_URL",          "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("DATABASE_URL_SYNC",     "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY",            "test-secret-key-at-least-32-characters!")
os.environ.setdefault("JWT_SECRET_KEY",        "test-jwt-secret-key-at-least-32-chars!")
os.environ.setdefault("ADMIN_SECRET_KEY",      "test-admin-secret-key-32-characters!!")
os.environ.setdefault("B2_APPLICATION_KEY_ID", "dummy_key_id")
os.environ.setdefault("B2_APPLICATION_KEY",    "dummy_key_secret")
os.environ.setdefault("B2_BUCKET_NAME",        "test-bucket")
os.environ.setdefault("B2_BUCKET_ID",          "dummy_bucket_id")
os.environ.setdefault("B2_ENDPOINT_URL",       "https://s3.us-west-004.backblazeb2.com")
# A developer's local .env may shorten the trial for manual testing (e.g.
# FREE_TRIAL_DAYS=1). Tests assume the real 30-day timeline, so pin it here —
# real environment variables take priority over .env in pydantic-settings.
os.environ.setdefault("FREE_TRIAL_DAYS", "30")
# Tests never talk to Redis: heartbeat recording is switched off unless a test
# injects an in-memory store (see tests/test_job_health.py).
os.environ.setdefault("JOB_HEALTH_ENABLED", "false")

# ── 3. App imports (after env vars) ──────────────────────────────────────────
from main import app
from app.auth import hash_password, create_access_token
from app.config import settings
from app.database import AsyncSessionLocal, create_all_tables
from app.models import Admin, Contact, DeviceToken, File, FileStatus, User, UserStatus, UserTier


# ═══════════════════════════════════════════════════════════════════════════════
# Shared constants
# ═══════════════════════════════════════════════════════════════════════════════
FAKE_FIREBASE_TOKEN = "fake-firebase-id-token-for-testing"
ONE_MB  = 1 * 1024 * 1024
ONE_GB  = 1 * 1024 ** 3
FIVE_GB = 5 * 1024 ** 3


# ═══════════════════════════════════════════════════════════════════════════════
# Firebase mock payload builder
# ═══════════════════════════════════════════════════════════════════════════════
def firebase_payload(
    uid: str = "uid-default",
    email: str = "user@gmail.com",
    name: str = "Test User",
) -> dict:
    return {"uid": uid, "email": email, "name": name}


# ═══════════════════════════════════════════════════════════════════════════════
# Core fixtures
# ═══════════════════════════════════════════════════════════════════════════════

@pytest_asyncio.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    """Fresh HTTP client + freshly-created DB tables for every test."""
    await create_all_tables()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac


@pytest_asyncio.fixture
async def db_session():
    """Raw async DB session for directly seeding / inspecting rows."""
    async with AsyncSessionLocal() as session:
        yield session


# ═══════════════════════════════════════════════════════════════════════════════
# User factory helpers
# ═══════════════════════════════════════════════════════════════════════════════

async def _create_user(
    db,
    *,
    uid: str | None = None,
    email: str | None = None,
    tier: UserTier = UserTier.FREE,
    status: UserStatus = UserStatus.ACTIVE,
    trial_expired: bool = False,
    trial_started_days_ago: int = 0,
    storage_used_bytes: int = 0,
    daily_upload_bytes: int = 0,
    notified_day25: bool = False,
    notified_day28: bool = False,
    notified_day30: bool = False,
    notified_day37: bool = False,
) -> User:
    uid   = uid   or f"uid-{uuid.uuid4()}"
    email = email or f"{uuid.uuid4()}@gmail.com"
    now   = datetime.now(timezone.utc)
    user  = User(
        email=email,
        google_uid=uid,
        full_name="Test User",
        hashed_password=None,
        tier=tier,
        status=status,
        trial_expired=trial_expired,
        trial_started_at=now - timedelta(days=trial_started_days_ago),
        trial_expires_at=now - timedelta(days=trial_started_days_ago) + timedelta(days=settings.FREE_TRIAL_DAYS),
        storage_used_bytes=storage_used_bytes,
        daily_upload_bytes=daily_upload_bytes,
        notified_day25=notified_day25,
        notified_day28=notified_day28,
        notified_day30=notified_day30,
        notified_day37=notified_day37,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _create_file(
    db,
    *,
    owner: User,
    status: FileStatus = FileStatus.ACTIVE,
    size_bytes: int = ONE_MB,
    original_filename: str = "photo.jpg",
    mime_type: str = "image/jpeg",
    trashed_at: datetime | None = None,
    trash_delete_at: datetime | None = None,
) -> File:
    # Derive extension from mime_type for stored filename
    _ext_map = {
        "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
        "video/mp4": ".mp4", "video/avi": ".avi",
        "audio/mpeg": ".mp3", "audio/wav": ".wav",
        "application/pdf": ".pdf",
        "application/zip": ".zip",
        "application/vnd.android.package-archive": ".apk",
    }
    ext    = _ext_map.get(mime_type, ".bin")
    stored = f"{uuid.uuid4()}{ext}"
    b2_key  = f"originals/{owner.id}/{stored}"
    if status == FileStatus.TRASH:
        b2_key = f"trash/{owner.id}/{stored}"

    f = File(
        owner_id=owner.id,
        original_filename=original_filename,
        stored_filename=stored,
        file_extension=ext,
        mime_type=mime_type,
        size_bytes=size_bytes,
        b2_key=b2_key,
        status=status,
        upload_confirmed=True,
        trashed_at=trashed_at,
        trash_delete_at=trash_delete_at,
    )
    db.add(f)
    await db.commit()
    await db.refresh(f)
    return f


async def _create_contact(
    db,
    *,
    owner: User,
    name: str = "Ali Khan",
    phone_number: str = "+923001234567",
) -> Contact:
    """Create a Contact row directly in the DB — for tests only."""
    contact = Contact(
        owner_id=owner.id,
        name=name,
        phone_number=phone_number,
    )
    db.add(contact)
    await db.commit()
    await db.refresh(contact)
    return contact


async def _create_admin(db, *, username: str = "admin", password: str = "AdminPass123!") -> Admin:
    admin = Admin(username=username, hashed_password=hash_password(password))
    db.add(admin)
    await db.commit()
    await db.refresh(admin)
    return admin


def _auth_headers(user: User) -> dict:
    """Return Bearer headers for a user — bypasses Firebase entirely."""
    token = create_access_token(user.id, {"tier": user.tier.value})
    return {"Authorization": f"Bearer {token}"}


def _admin_auth_headers(username: str = "admin") -> dict:
    from app.auth import create_admin_token
    return {"Authorization": f"Bearer {create_admin_token(username)}"}


# ── Expose helpers so test files can import from conftest ────────────────────
__all__ = [
    "FAKE_FIREBASE_TOKEN", "ONE_MB", "ONE_GB", "FIVE_GB",
    "firebase_payload",
    "client", "db_session",
    "_create_user", "_create_file", "_create_contact", "_create_admin",
    "_auth_headers", "_admin_auth_headers",
]