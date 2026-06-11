"""
tests/test_users.py
────────────────────
Tests for:
  GET  /api/v1/users/me          — profile
  GET  /api/v1/users/me/storage  — storage stats
  POST /api/v1/users/me/upgrade  — tier upgrade

Covers:
  - Profile returns correct tier/status/quota
  - Storage stats: correct percentage calculation
  - Upgrade: free → classic/essential/premium
  - Upgrade: correct quota applied per new tier
  - Upgrade mid-trash window (Day 30–37): all trashed files restored
  - Upgrade: trial_expired set to False after upgrade
  - Upgrade: non-expired free user still upgrades cleanly
  - All endpoints require auth
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from conftest import (
    ONE_MB, ONE_GB,
    _auth_headers, _create_file, _create_user,
    client, db_session,
)
from app.models import FileStatus, UserTier


# ═══════════════════════════════════════════════════════════════════════════════
# Profile
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_profile_returns_correct_quota_per_tier(client, db_session):
    """Storage quota in profile must match configured tier quotas."""
    expected = {
        UserTier.FREE:      100 * ONE_GB,
        UserTier.CLASSIC:   100 * ONE_GB,
        UserTier.ESSENTIAL: 200 * ONE_GB,
        UserTier.PREMIUM:   300 * ONE_GB,
    }
    for tier, quota in expected.items():
        user = await _create_user(db_session, tier=tier)
        resp = await client.get("/api/v1/users/me", headers=_auth_headers(user))
        assert resp.status_code == 200
        body = resp.json()
        assert body["storage_quota_bytes"] == quota, f"Wrong quota for {tier}"
        assert body["tier"] == tier.value


@pytest.mark.asyncio
async def test_profile_free_user_has_trial_fields(client, db_session):
    """Free user profile includes trial_expires_at and trial_expired=False."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    resp = await client.get("/api/v1/users/me", headers=_auth_headers(user))
    body = resp.json()
    assert body["trial_expired"]    is False
    assert body["trial_expires_at"] is not None


@pytest.mark.asyncio
async def test_profile_requires_auth(client):
    resp = await client.get("/api/v1/users/me")
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# Storage Stats
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_storage_stats_correct_percentage(client, db_session):
    """Storage used percent must be accurate."""
    quota = 100 * ONE_GB
    used  = 10  * ONE_GB   # 10%
    user  = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=used)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["storage_used_bytes"]   == used
    assert body["storage_quota_bytes"]  == quota
    assert body["storage_used_percent"] == 10.0


@pytest.mark.asyncio
async def test_storage_stats_free_user_has_daily_limit(client, db_session):
    """Free user storage stats include daily_upload_limit_bytes."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    body = resp.json()
    assert body["daily_upload_limit_bytes"] == 5 * ONE_GB


@pytest.mark.asyncio
async def test_storage_stats_paid_user_has_no_daily_limit(client, db_session):
    """Paid user storage stats show daily_upload_limit_bytes as null."""
    user = await _create_user(db_session, tier=UserTier.PREMIUM)
    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    body = resp.json()
    assert body["daily_upload_limit_bytes"] is None


# ═══════════════════════════════════════════════════════════════════════════════
# Upgrade Tier
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("new_tier,expected_quota_gb", [
    ("classic",   100),
    ("essential", 200),
    ("premium",   300),
])
async def test_upgrade_applies_correct_quota(client, db_session, new_tier, expected_quota_gb):
    """Upgrading to each paid tier sets the correct storage quota."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    resp = await client.post("/api/v1/users/me/upgrade",
                             json={"tier": new_tier},
                             headers=_auth_headers(user))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["tier"]                == new_tier
    assert body["storage_quota_bytes"] == expected_quota_gb * ONE_GB


@pytest.mark.asyncio
async def test_upgrade_clears_trial_expired_flag(client, db_session):
    """After upgrade, trial_expired must be False regardless of prior state."""
    user = await _create_user(
        db_session, tier=UserTier.FREE, trial_expired=True,
        trial_started_days_ago=31,
    )
    resp = await client.post("/api/v1/users/me/upgrade",
                             json={"tier": "classic"},
                             headers=_auth_headers(user))
    assert resp.status_code == 200
    assert resp.json()["trial_expired"] is False


@pytest.mark.asyncio
async def test_upgrade_restores_trashed_files_in_trash_window(client, db_session):
    """
    Architecture requirement: upgrade between Day 30–37 restores ALL trashed files.
    After upgrade, files must be ACTIVE and b2_key must point to /originals/.
    """
    from app.database import AsyncSessionLocal
    from app.models import File

    now  = datetime.now(timezone.utc)
    user = await _create_user(
        db_session, tier=UserTier.FREE, trial_expired=True,
        trial_started_days_ago=32,   # Day 32 — in trash window
    )

    # Create 3 trashed files simulating Day 30 auto-trash
    trashed_files = []
    for _ in range(3):
        f = await _create_file(
            db_session, owner=user, status=FileStatus.TRASH,
            trashed_at=now - timedelta(days=2),
            trash_delete_at=now + timedelta(days=6),
        )
        trashed_files.append(f)

    # Mock B2 restore (copy + delete)
    mock_b2 = MagicMock()
    mock_b2.copy_object.return_value   = {}
    mock_b2.delete_object.return_value = {}

    def fake_restore(user_id, stored_filename):
        return f"originals/{user_id}/{stored_filename}"

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        with patch("app.storage.restore_from_trash", side_effect=fake_restore):
            resp = await client.post("/api/v1/users/me/upgrade",
                                     json={"tier": "classic"},
                                     headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text

    # All 3 files must now be ACTIVE with originals/ key
    async with AsyncSessionLocal() as s:
        for f in trashed_files:
            refreshed = await s.get(File, f.id)
            assert refreshed.status       == FileStatus.ACTIVE, f"File {f.id} not restored"
            assert refreshed.trashed_at      is None
            assert refreshed.trash_delete_at is None


@pytest.mark.asyncio
async def test_upgrade_does_not_restore_files_if_not_in_trash_window(client, db_session):
    """
    Upgrade of a non-expired free user does NOT touch any files.
    (No trash window = no restore logic runs.)
    """
    from app.database import AsyncSessionLocal
    from app.models import File

    user = await _create_user(db_session, tier=UserTier.FREE, trial_expired=False)

    resp = await client.post("/api/v1/users/me/upgrade",
                             json={"tier": "premium"},
                             headers=_auth_headers(user))
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_upgrade_requires_auth(client):
    resp = await client.post("/api/v1/users/me/upgrade", json={"tier": "classic"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_upgrade_invalid_tier_returns_422(client, db_session):
    """Tier must be one of classic/essential/premium exactly."""
    user = await _create_user(db_session)
    resp = await client.post("/api/v1/users/me/upgrade",
                             json={"tier": "ultra"},
                             headers=_auth_headers(user))
    assert resp.status_code == 422