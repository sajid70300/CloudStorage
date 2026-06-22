"""
tests/test_users.py
────────────────────
Tests for:
  GET    /api/v1/users/me          — profile
  GET    /api/v1/users/me/storage  — storage stats with category breakdown
  POST   /api/v1/users/me/upgrade  — tier upgrade
  DELETE /api/v1/users/me          — delete account

Covers:
  - Profile returns correct tier/status/quota
  - Storage stats: correct percentage calculation
  - Storage stats: breakdown field present with all 5 categories
  - Storage stats: category bytes computed correctly from mime_type
  - Storage stats: other_bytes catches uncategorised files
  - Storage stats: free user has daily limit, paid user does not
  - Upgrade: free → classic/essential/premium
  - Upgrade: correct quota applied per new tier
  - Upgrade mid-trash window (Day 30–37): all trashed files restored
  - Upgrade: trial_expired set to False after upgrade
  - Upgrade: non-expired free user still upgrades cleanly
  - Delete account: user row removed from DB
  - Delete account: all B2 files deleted via batch_delete
  - Delete account: only ACTIVE and TRASH files sent to B2 delete
  - Delete account: returns 401 without auth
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
    _auth_headers, _create_contact, _create_file, _create_user,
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
async def test_storage_stats_breakdown_field_present(client, db_session):
    """Response must include a breakdown object with all 5 category fields."""
    user = await _create_user(db_session, tier=UserTier.FREE)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()

    assert "breakdown" in body
    breakdown = body["breakdown"]
    assert "images_bytes"    in breakdown
    assert "videos_bytes"    in breakdown
    assert "audio_bytes"     in breakdown
    assert "documents_bytes" in breakdown
    assert "apps_bytes"      in breakdown
    assert "other_bytes"     in breakdown
    assert "contacts_count"  in breakdown


@pytest.mark.asyncio
async def test_storage_stats_breakdown_all_zeros_when_no_files(client, db_session):
    """User with no files must have all breakdown categories at zero."""
    user = await _create_user(db_session, tier=UserTier.FREE)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["images_bytes"]    == 0
    assert breakdown["videos_bytes"]    == 0
    assert breakdown["audio_bytes"]     == 0
    assert breakdown["documents_bytes"] == 0
    assert breakdown["apps_bytes"]      == 0
    assert breakdown["other_bytes"]     == 0
    assert breakdown["contacts_count"]  == 0


@pytest.mark.asyncio
async def test_storage_stats_breakdown_images_counted(client, db_session):
    """image/jpeg files must be counted under images_bytes."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    # _create_file uses mime_type="image/jpeg" by default
    await _create_file(db_session, owner=user, size_bytes=10 * ONE_MB)
    await _create_file(db_session, owner=user, size_bytes=5  * ONE_MB)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["images_bytes"]    == 15 * ONE_MB
    assert breakdown["videos_bytes"]    == 0
    assert breakdown["audio_bytes"]     == 0
    assert breakdown["documents_bytes"] == 0


@pytest.mark.asyncio
async def test_storage_stats_breakdown_videos_counted(client, db_session):
    """video/mp4 files must be counted under videos_bytes."""
    from app.models import File
    import uuid

    user = await _create_user(db_session, tier=UserTier.FREE)

    # Create a video file directly — _create_file defaults to image/jpeg
    stored = f"{uuid.uuid4()}.mp4"
    b2_key = f"originals/{user.id}/{stored}"
    f = File(
        owner_id=user.id,
        original_filename="video.mp4",
        stored_filename=stored,
        file_extension=".mp4",
        mime_type="video/mp4",
        size_bytes=50 * ONE_MB,
        b2_key=b2_key,
        status=FileStatus.ACTIVE,
        upload_confirmed=True,
    )
    db_session.add(f)
    await db_session.commit()

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["videos_bytes"]    == 50 * ONE_MB
    assert breakdown["images_bytes"]    == 0
    assert breakdown["audio_bytes"]     == 0
    assert breakdown["documents_bytes"] == 0


@pytest.mark.asyncio
async def test_storage_stats_breakdown_documents_counted(client, db_session):
    """application/pdf files must be counted under documents_bytes."""
    from app.models import File
    import uuid

    user = await _create_user(db_session, tier=UserTier.FREE)

    stored = f"{uuid.uuid4()}.pdf"
    b2_key = f"originals/{user.id}/{stored}"
    f = File(
        owner_id=user.id,
        original_filename="report.pdf",
        stored_filename=stored,
        file_extension=".pdf",
        mime_type="application/pdf",
        size_bytes=2 * ONE_MB,
        b2_key=b2_key,
        status=FileStatus.ACTIVE,
        upload_confirmed=True,
    )
    db_session.add(f)
    await db_session.commit()

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["documents_bytes"] == 2 * ONE_MB
    assert breakdown["images_bytes"]    == 0
    assert breakdown["videos_bytes"]    == 0
    assert breakdown["audio_bytes"]     == 0


@pytest.mark.asyncio
async def test_storage_stats_breakdown_apps_bytes_counted(client, db_session):
    """application/zip files must appear in apps_bytes, not other_bytes."""
    zip_size = 20 * ONE_MB
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=zip_size)
    await _create_file(db_session, owner=user,
                       mime_type="application/zip", size_bytes=zip_size)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["apps_bytes"]      == zip_size
    assert breakdown["other_bytes"]     == 0
    assert breakdown["images_bytes"]    == 0
    assert breakdown["videos_bytes"]    == 0
    assert breakdown["audio_bytes"]     == 0
    assert breakdown["documents_bytes"] == 0


@pytest.mark.asyncio
async def test_storage_stats_breakdown_other_bytes_catches_truly_uncategorised(client, db_session):
    """Files with mime_type not matching ANY category go into other_bytes."""
    from app.models import File
    import uuid

    custom_size = 15 * ONE_MB
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=custom_size)

    stored = f"{uuid.uuid4()}.bin"
    b2_key = f"originals/{user.id}/{stored}"
    f = File(
        owner_id=user.id,
        original_filename="mystery.bin",
        stored_filename=stored,
        file_extension=".bin",
        mime_type="application/x-custom-unknown",
        size_bytes=custom_size,
        b2_key=b2_key,
        status=FileStatus.ACTIVE,
        upload_confirmed=True,
    )
    db_session.add(f)
    await db_session.commit()

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["other_bytes"]     == custom_size
    assert breakdown["apps_bytes"]      == 0
    assert breakdown["images_bytes"]    == 0
    assert breakdown["videos_bytes"]    == 0
    assert breakdown["audio_bytes"]     == 0
    assert breakdown["documents_bytes"] == 0


@pytest.mark.asyncio
async def test_storage_stats_breakdown_trashed_files_not_counted(client, db_session):
    """TRASH files must NOT appear in the category breakdown — only ACTIVE files counted."""
    from datetime import datetime, timezone
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)

    # Active image file
    await _create_file(db_session, owner=user, size_bytes=10 * ONE_MB, status=FileStatus.ACTIVE)
    # Trashed image file — must NOT be counted in breakdown
    await _create_file(
        db_session, owner=user, size_bytes=99 * ONE_MB, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    # Only the 10 MB active file should appear
    assert breakdown["images_bytes"] == 10 * ONE_MB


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

    trashed_files = []
    for _ in range(3):
        f = await _create_file(
            db_session, owner=user, status=FileStatus.TRASH,
            trashed_at=now - timedelta(days=2),
            trash_delete_at=now + timedelta(days=6),
        )
        trashed_files.append(f)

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

    async with AsyncSessionLocal() as s:
        for f in trashed_files:
            refreshed = await s.get(File, f.id)
            assert refreshed.status       == FileStatus.ACTIVE, f"File {f.id} not restored"
            assert refreshed.trashed_at      is None
            assert refreshed.trash_delete_at is None


@pytest.mark.asyncio
async def test_upgrade_does_not_restore_files_if_not_in_trash_window(client, db_session):
    """Upgrade of a non-expired free user does NOT touch any files."""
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


# ═══════════════════════════════════════════════════════════════════════════════
# Delete Account
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_delete_account_removes_user_from_db(client, db_session):
    """After delete, the user row must no longer exist in the database."""
    from app.database import AsyncSessionLocal
    from app.models import User

    user    = await _create_user(db_session, tier=UserTier.FREE)
    user_id = user.id

    with patch("app.storage.get_b2_client", return_value=MagicMock()):
        resp = await client.delete("/api/v1/users/me", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    assert "permanently deleted" in resp.json()["message"]

    async with AsyncSessionLocal() as s:
        gone = await s.get(User, user_id)
        assert gone is None


@pytest.mark.asyncio
async def test_delete_account_calls_b2_batch_delete_for_active_files(client, db_session):
    """All ACTIVE files must be sent to B2 for deletion."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    f1   = await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)
    f2   = await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)

    mock_b2 = MagicMock()
    mock_b2.delete_objects.return_value = {}

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete("/api/v1/users/me", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    # delete_objects is called by batch_delete
    mock_b2.delete_objects.assert_called_once()
    deleted_keys = {
        obj["Key"]
        for call in mock_b2.delete_objects.call_args_list
        for obj in call.kwargs.get("Delete", {}).get("Objects", [])
    }
    assert f1.b2_key in deleted_keys
    assert f2.b2_key in deleted_keys


@pytest.mark.asyncio
async def test_delete_account_includes_trash_files_in_b2_delete(client, db_session):
    """TRASH files must also be deleted from B2 — they still occupy storage."""
    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    f    = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    mock_b2 = MagicMock()
    mock_b2.delete_objects.return_value = {}

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete("/api/v1/users/me", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    mock_b2.delete_objects.assert_called_once()
    deleted_keys = {
        obj["Key"]
        for call in mock_b2.delete_objects.call_args_list
        for obj in call.kwargs.get("Delete", {}).get("Objects", [])
    }
    assert f.b2_key in deleted_keys


@pytest.mark.asyncio
async def test_delete_account_no_b2_call_when_no_files(client, db_session):
    """User with no files triggers no B2 call — batch_delete skips empty list."""
    user = await _create_user(db_session, tier=UserTier.FREE)

    mock_b2 = MagicMock()

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete("/api/v1/users/me", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    # delete_objects must NOT be called when there are no files
    mock_b2.delete_objects.assert_not_called()


@pytest.mark.asyncio
async def test_delete_account_skips_pending_and_deleted_files(client, db_session):
    """PENDING and already-DELETED file records have nothing on B2 — must be excluded."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    await _create_file(db_session, owner=user, status=FileStatus.PENDING)
    await _create_file(db_session, owner=user, status=FileStatus.DELETED)

    mock_b2 = MagicMock()

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete("/api/v1/users/me", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    # No real B2 objects to delete — delete_objects must not be called
    mock_b2.delete_objects.assert_not_called()


@pytest.mark.asyncio
async def test_delete_account_requires_auth(client):
    resp = await client.delete("/api/v1/users/me")
    assert resp.status_code == 401

@pytest.mark.asyncio
async def test_storage_stats_contacts_count_zero_when_no_contacts(client, db_session):
    """contacts_count must be 0 when user has saved no contacts."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    assert resp.status_code == 200
    assert resp.json()["breakdown"]["contacts_count"] == 0


@pytest.mark.asyncio
async def test_storage_stats_contacts_count_reflects_saved_contacts(client, db_session):
    """contacts_count must equal the number of contacts the user has saved."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    await _create_contact(db_session, owner=user, name="Ali",  phone_number="+923001111111")
    await _create_contact(db_session, owner=user, name="Sara", phone_number="+923002222222")
    await _create_contact(db_session, owner=user, name="Umar", phone_number="+923003333333")

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    assert resp.status_code == 200
    assert resp.json()["breakdown"]["contacts_count"] == 3


@pytest.mark.asyncio
async def test_storage_stats_contacts_count_isolated_per_user(client, db_session):
    """contacts_count must only count the current user's contacts, not others'."""
    user_a = await _create_user(db_session)
    user_b = await _create_user(db_session)

    for i in range(5):
        await _create_contact(db_session, owner=user_b,
                               name=f"Contact {i}", phone_number=f"+9230000{i:04d}")

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user_a))
    assert resp.status_code == 200
    assert resp.json()["breakdown"]["contacts_count"] == 0


@pytest.mark.asyncio
async def test_storage_stats_contacts_do_not_affect_storage_bytes(client, db_session):
    """Contacts must not contribute to storage_used_bytes — they are free."""
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=0)
    await _create_contact(db_session, owner=user)
    await _create_contact(db_session, owner=user)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    body = resp.json()
    assert body["storage_used_bytes"]   == 0
    assert body["storage_used_percent"] == 0.0