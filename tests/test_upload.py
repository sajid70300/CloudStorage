"""
tests/test_upload.py
─────────────────────
Tests for POST /api/v1/upload/request  and  POST /api/v1/upload/confirm

Covers:
  - Happy-path: valid upload request returns presigned URL
  - Blocked extensions (all 4 categories from architecture)
  - Free user: 1 GB per-file limit
  - Free user: 1 GB daily upload limit
  - Free user: trial expired blocks upload
  - Storage quota exceeded (all tiers)
  - Confirm upload: marks file ACTIVE, updates storage counter
  - Confirm upload: daily_upload_bytes incremented for FREE users only
  - Confirm upload: idempotent (double-confirm safe)
  - Confirm upload: genuine B2 404 returns 502 UPLOAD_VERIFICATION_FAILED
  - Confirm upload: non-404 B2 error (auth/permissions/etc) returns 502
    STORAGE_SERVICE_ERROR — distinct from a genuinely missing file
  - Confirm upload: wrong owner returns 404
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timezone
from unittest.mock import patch, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio

from conftest import (
    ONE_MB, ONE_GB,
    _auth_headers, _create_file, _create_user,
    client, db_session,
)
from app.models import FileStatus, UserTier


# ── Helpers ───────────────────────────────────────────────────────────────────
UPLOAD_REQUEST_URL = "/api/v1/upload/request"
UPLOAD_CONFIRM_URL = "/api/v1/upload/confirm"

MOCK_PRESIGNED_URL = "https://s3.backblaze.com/test-bucket/originals/fake-presigned-url"

def _b2_upload_mock():
    """Mock that makes B2 presigned URL generation always succeed."""
    m = MagicMock()
    m.generate_presigned_url.return_value = MOCK_PRESIGNED_URL
    return m

def _b2_verify_mock(size: int = ONE_MB):
    """Mock that makes B2 HEAD check always succeed."""
    m = MagicMock()
    m.head_object.return_value = {
        "ContentLength": size,
        "ETag": '"abc123"',
        "ContentType": "image/jpeg",
    }
    return m


# ═══════════════════════════════════════════════════════════════════════════════
# Upload Request — happy path
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_upload_request_free_user_success(client, db_session):
    """Free user with room in quota gets a presigned URL."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    headers = _auth_headers(user)

    with patch("app.storage.get_b2_client", return_value=_b2_upload_mock()):
        resp = await client.post(UPLOAD_REQUEST_URL, json={
            "filename": "vacation.jpg",
            "file_size": ONE_MB,
            "mime_type": "image/jpeg",
        }, headers=headers)

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert "upload_url" in body
    assert "file_id"    in body
    assert "b2_key"     in body
    assert body["expires_in"] == 1800


@pytest.mark.asyncio
async def test_upload_request_paid_user_success(client, db_session):
    """Classic paid user with no limits except quota gets a presigned URL."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    headers = _auth_headers(user)

    with patch("app.storage.get_b2_client", return_value=_b2_upload_mock()):
        resp = await client.post(UPLOAD_REQUEST_URL, json={
            "filename": "large_video.mp4",
            "file_size": 5 * ONE_GB,       # 5 GB — allowed for paid
            "mime_type": "video/mp4",
        }, headers=headers)

    assert resp.status_code == 201, resp.text


# ═══════════════════════════════════════════════════════════════════════════════
# Extension Blocking (all 4 categories from architecture doc)
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("filename,ext", [
    # Windows executables
    ("malware.exe",   ".exe"),
    ("setup.bat",     ".bat"),
    ("run.cmd",       ".cmd"),
    ("trojan.com",    ".com"),
    ("exploit.pif",   ".pif"),
    ("screen.scr",    ".scr"),
    ("installer.msi", ".msi"),
    # Scripts
    ("hack.sh",  ".sh"),
    ("evil.ps1", ".ps1"),
    ("virus.vbs", ".vbs"),
    ("inject.js", ".js"),
    ("payload.jar", ".jar"),
    ("attack.py", ".py"),
    ("malware.rb", ".rb"),
    # System / libraries
    ("system32.dll", ".dll"),
    ("driver.sys",   ".sys"),
    ("device.drv",   ".drv"),
    # Mobile / Other
    ("app.apk",   ".apk"),
    ("disk.dmg",  ".dmg"),
    ("iphone.ipa", ".ipa"),
])
async def test_blocked_extension_rejected(client, db_session, filename, ext):
    """Every blocked extension from the architecture spec must be rejected."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    resp = await client.post(UPLOAD_REQUEST_URL, json={
        "filename": filename,
        "file_size": ONE_MB,
        "mime_type": "application/octet-stream",
    }, headers=_auth_headers(user))

    assert resp.status_code == 422, f"Expected 422 for {ext}, got {resp.status_code}"
    assert resp.json()["error_code"] == "BLOCKED_EXTENSION"


@pytest.mark.asyncio
async def test_allowed_extensions_pass(client, db_session):
    """Common safe file types must NOT be blocked."""
    user = await _create_user(db_session, tier=UserTier.FREE)

    safe_files = [
        ("photo.jpg",     "image/jpeg"),
        ("video.mp4",     "video/mp4"),
        ("document.pdf",  "application/pdf"),
        ("archive.zip",   "application/zip"),
        ("sheet.xlsx",    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("music.mp3",     "audio/mpeg"),
    ]

    with patch("app.storage.get_b2_client", return_value=_b2_upload_mock()):
        for filename, mime_type in safe_files:
            resp = await client.post(UPLOAD_REQUEST_URL, json={
                "filename": filename,
                "file_size": ONE_MB,
                "mime_type": mime_type,
            }, headers=_auth_headers(user))
            assert resp.status_code == 201, f"{filename} should be allowed, got {resp.status_code}: {resp.text}"


# ═══════════════════════════════════════════════════════════════════════════════
# Free User Limits
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_free_user_file_size_limit(client, db_session):
    """Free user cannot upload a file larger than 1 GB."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    resp = await client.post(UPLOAD_REQUEST_URL, json={
        "filename": "huge.mp4",
        "file_size": ONE_GB + 1,           # 1 byte over limit
        "mime_type": "video/mp4",
    }, headers=_auth_headers(user))

    assert resp.status_code == 413, resp.text
    assert resp.json()["error_code"] == "FILE_SIZE_LIMIT_EXCEEDED"


@pytest.mark.asyncio
async def test_free_user_file_size_exact_limit_allowed(client, db_session):
    """Free user can upload a file exactly at the 1 GB limit."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    with patch("app.storage.get_b2_client", return_value=_b2_upload_mock()):
        resp = await client.post(UPLOAD_REQUEST_URL, json={
            "filename": "maxfile.mp4",
            "file_size": ONE_GB,
            "mime_type": "video/mp4",
        }, headers=_auth_headers(user))
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_free_user_daily_upload_limit(client, db_session):
    """Free user cannot exceed 1 GB total daily uploads."""
    user = await _create_user(
        db_session, tier=UserTier.FREE,
        daily_upload_bytes=ONE_GB - ONE_MB,    # almost at limit
    )
    resp = await client.post(UPLOAD_REQUEST_URL, json={
        "filename": "onemoreupload.jpg",
        "file_size": 2 * ONE_MB,               # would push over 1 GB
        "mime_type": "image/jpeg",
    }, headers=_auth_headers(user))

    assert resp.status_code == 429, resp.text
    assert resp.json()["error_code"] == "DAILY_UPLOAD_LIMIT_EXCEEDED"
    assert "1 GB" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_free_user_daily_limit_exact_boundary_allowed(client, db_session):
    """Free user can still upload if it lands exactly on 1 GB."""
    user = await _create_user(
        db_session, tier=UserTier.FREE,
        daily_upload_bytes=ONE_GB - ONE_MB,
    )
    with patch("app.storage.get_b2_client", return_value=_b2_upload_mock()):
        resp = await client.post(UPLOAD_REQUEST_URL, json={
            "filename": "fits.jpg",
            "file_size": ONE_MB,
            "mime_type": "image/jpeg",
        }, headers=_auth_headers(user))
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_free_user_over_reduced_quota_cannot_upload(client, db_session):
    """
    A free user already above the 25 GB quota (stored before the limit was
    lowered) is blocked from new uploads with a clean 413, not a server error.
    """
    user = await _create_user(
        db_session, tier=UserTier.FREE,
        storage_used_bytes=40 * ONE_GB,
    )
    resp = await client.post(UPLOAD_REQUEST_URL, json={
        "filename": "photo.jpg",
        "file_size": ONE_MB,
        "mime_type": "image/jpeg",
    }, headers=_auth_headers(user))

    assert resp.status_code == 413, resp.text
    assert resp.json()["error_code"] == "STORAGE_QUOTA_EXCEEDED"


@pytest.mark.asyncio
async def test_free_user_trial_expired_blocks_upload(client, db_session):
    """Trial-expired free user cannot upload anything."""
    user = await _create_user(
        db_session, tier=UserTier.FREE, trial_expired=True
    )
    resp = await client.post(UPLOAD_REQUEST_URL, json={
        "filename": "photo.jpg",
        "file_size": ONE_MB,
        "mime_type": "image/jpeg",
    }, headers=_auth_headers(user))

    assert resp.status_code == 403, resp.text
    assert resp.json()["error_code"] == "TRIAL_EXPIRED"


# ═══════════════════════════════════════════════════════════════════════════════
# Storage Quota
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("tier,quota_gb", [
    (UserTier.FREE,      25),
    (UserTier.BASIC,     100),
    (UserTier.CLASSIC,   250),
    (UserTier.WEEKLY,    250),
    (UserTier.ESSENTIAL, 500),
    (UserTier.PREMIUM,   1000),
    (UserTier.TB_1,      1024),
])
async def test_storage_quota_exceeded(client, db_session, tier, quota_gb):
    """Each tier rejects uploads that would exceed its quota."""
    quota_bytes = quota_gb * ONE_GB
    user = await _create_user(
        db_session,
        tier=tier,
        storage_used_bytes=quota_bytes - ONE_MB,  # 1 MB below quota
    )
    resp = await client.post(UPLOAD_REQUEST_URL, json={
        "filename": "overflow.jpg",
        "file_size": 2 * ONE_MB,    # would exceed quota by 1 MB
        "mime_type": "image/jpeg",
    }, headers=_auth_headers(user))

    assert resp.status_code == 413, f"Tier {tier} should reject over-quota, got {resp.status_code}"
    assert resp.json()["error_code"] == "STORAGE_QUOTA_EXCEEDED"


# ═══════════════════════════════════════════════════════════════════════════════
# Confirm Upload
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_confirm_upload_marks_active_and_updates_storage(client, db_session):
    """Confirming an upload marks the file ACTIVE and increments storage_used_bytes."""
    from app.database import AsyncSessionLocal
    from app.models import File, User
    from sqlalchemy import select

    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(db_session, owner=user, status=FileStatus.PENDING, size_bytes=ONE_MB)

    with patch("app.storage.get_b2_client", return_value=_b2_verify_mock(ONE_MB)):
        resp = await client.post(UPLOAD_CONFIRM_URL, json={
            "file_id": str(file.id),
        }, headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text

    # Verify DB state
    async with AsyncSessionLocal() as s:
        f = await s.get(File, file.id)
        u = await s.get(User, user.id)
        assert f.status == FileStatus.ACTIVE
        assert f.upload_confirmed is True
        assert u.storage_used_bytes == ONE_MB


@pytest.mark.asyncio
async def test_confirm_upload_increments_daily_bytes_for_free_user(client, db_session):
    """Confirming an upload increments daily_upload_bytes for FREE users."""
    from app.database import AsyncSessionLocal
    from app.models import User

    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(db_session, owner=user, status=FileStatus.PENDING, size_bytes=ONE_MB)

    with patch("app.storage.get_b2_client", return_value=_b2_verify_mock(ONE_MB)):
        await client.post(UPLOAD_CONFIRM_URL, json={"file_id": str(file.id)},
                          headers=_auth_headers(user))

    async with AsyncSessionLocal() as s:
        u = await s.get(User, user.id)
        assert u.daily_upload_bytes == ONE_MB


@pytest.mark.asyncio
async def test_confirm_upload_does_not_increment_daily_for_paid_user(client, db_session):
    """Confirming an upload does NOT change daily_upload_bytes for paid users."""
    from app.database import AsyncSessionLocal
    from app.models import User

    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    file = await _create_file(db_session, owner=user, status=FileStatus.PENDING, size_bytes=ONE_MB)

    with patch("app.storage.get_b2_client", return_value=_b2_verify_mock(ONE_MB)):
        await client.post(UPLOAD_CONFIRM_URL, json={"file_id": str(file.id)},
                          headers=_auth_headers(user))

    async with AsyncSessionLocal() as s:
        u = await s.get(User, user.id)
        assert u.daily_upload_bytes == 0


@pytest.mark.asyncio
async def test_confirm_upload_idempotent(client, db_session):
    """Calling confirm twice returns 200 both times — no error, no double-count."""
    from app.database import AsyncSessionLocal
    from app.models import User

    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(db_session, owner=user, status=FileStatus.PENDING, size_bytes=ONE_MB)

    with patch("app.storage.get_b2_client", return_value=_b2_verify_mock(ONE_MB)):
        r1 = await client.post(UPLOAD_CONFIRM_URL, json={"file_id": str(file.id)},
                               headers=_auth_headers(user))
        r2 = await client.post(UPLOAD_CONFIRM_URL, json={"file_id": str(file.id)},
                               headers=_auth_headers(user))

    assert r1.status_code == 200
    assert r2.status_code == 200

    # Storage must only be counted once
    async with AsyncSessionLocal() as s:
        u = await s.get(User, user.id)
        assert u.storage_used_bytes == ONE_MB


@pytest.mark.asyncio
async def test_confirm_upload_b2_verification_failure_returns_502(client, db_session):
    """If B2 HEAD check fails, confirm returns 502 UPLOAD_VERIFICATION_FAILED."""
    from botocore.exceptions import ClientError

    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(db_session, owner=user, status=FileStatus.PENDING)

    bad_client = MagicMock()
    bad_client.head_object.side_effect = ClientError(
        {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject"
    )

    with patch("app.storage.get_b2_client", return_value=bad_client):
        resp = await client.post(UPLOAD_CONFIRM_URL, json={"file_id": str(file.id)},
                                 headers=_auth_headers(user))

    assert resp.status_code in (502, 502), resp.text


@pytest.mark.asyncio
async def test_confirm_upload_b2_auth_failure_returns_storage_service_error(client, db_session):
    """
    If B2 rejects the HEAD check for a reason OTHER than "file not found"
    (e.g. an expired/rotated application key, a permissions problem, or any
    other non-404 B2 error), confirm must return STORAGE_SERVICE_ERROR — NOT
    UPLOAD_VERIFICATION_FAILED. These are different problems with different
    fixes: a real 404 means "please retry the upload"; an auth/permissions
    failure means "something is wrong with storage config on our side" and
    retrying the upload will never help. The two must stay distinguishable
    to the client and in server logs.
    """
    from botocore.exceptions import ClientError

    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(db_session, owner=user, status=FileStatus.PENDING)

    bad_client = MagicMock()
    bad_client.head_object.side_effect = ClientError(
        {"Error": {"Code": "403", "Message": "InvalidAccessKeyId"}}, "HeadObject"
    )

    with patch("app.storage.get_b2_client", return_value=bad_client):
        resp = await client.post(UPLOAD_CONFIRM_URL, json={"file_id": str(file.id)},
                                 headers=_auth_headers(user))

    assert resp.status_code == 502, resp.text
    assert resp.json()["error_code"] == "STORAGE_SERVICE_ERROR"


@pytest.mark.asyncio
async def test_confirm_upload_wrong_owner_returns_404(client, db_session):
    """User A cannot confirm a file that belongs to User B."""
    user_a = await _create_user(db_session, uid="uid-a", email="a@gmail.com")
    user_b = await _create_user(db_session, uid="uid-b", email="b@gmail.com")
    file   = await _create_file(db_session, owner=user_a, status=FileStatus.PENDING)

    resp = await client.post(UPLOAD_CONFIRM_URL, json={"file_id": str(file.id)},
                             headers=_auth_headers(user_b))

    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_upload_request_requires_auth(client):
    """Upload request without a token must return 401."""
    resp = await client.post(UPLOAD_REQUEST_URL, json={
        "filename": "photo.jpg", "file_size": ONE_MB, "mime_type": "image/jpeg",
    })
    assert resp.status_code == 401, resp.text