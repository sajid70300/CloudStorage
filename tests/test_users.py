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
        UserTier.FREE:      25 * ONE_GB,
        UserTier.BASIC:     100 * ONE_GB,
        UserTier.CLASSIC:   250 * ONE_GB,
        UserTier.WEEKLY:    250 * ONE_GB,
        UserTier.ESSENTIAL: 500 * ONE_GB,
        UserTier.PREMIUM:   1000 * ONE_GB,
        UserTier.TB_1:      1024 * ONE_GB,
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
    quota = 25 * ONE_GB
    used  = 5  * ONE_GB    # 20%
    user  = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=used)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["storage_used_bytes"]   == used
    assert body["storage_quota_bytes"]  == quota
    assert body["storage_used_percent"] == 20.0


@pytest.mark.asyncio
async def test_storage_stats_free_user_over_quota_still_works(client, db_session):
    """
    Free users who stored more than the (reduced) 25 GB quota before the limit
    was lowered must still get a normal 200 response — percent simply exceeds 100.
    """
    used = 40 * ONE_GB
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=used)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["storage_used_bytes"]   == used
    assert body["storage_quota_bytes"]  == 25 * ONE_GB
    assert body["storage_used_percent"] == 160.0

    profile = await client.get("/api/v1/users/me", headers=_auth_headers(user))
    assert profile.status_code == 200, profile.text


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
    assert "other_bytes"     in breakdown
    assert "contacts_count"  in breakdown
    # "apps" was removed as a category — its field must NOT be present.
    assert "apps_bytes" not in breakdown
    assert "apps_count" not in breakdown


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
async def test_storage_stats_breakdown_zip_files_counted_as_other(client, db_session):
    """application/zip files must appear in other_bytes, not any named
    category — the 'apps' category was removed, so archive/package
    formats now fall through to 'other' like any other uncategorised file."""
    zip_size = 20 * ONE_MB
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=zip_size)
    await _create_file(db_session, owner=user,
                       mime_type="application/zip", size_bytes=zip_size)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["other_bytes"]     == zip_size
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
    assert breakdown["images_bytes"]    == 0
    assert breakdown["videos_bytes"]    == 0
    assert breakdown["audio_bytes"]     == 0
    assert breakdown["documents_bytes"] == 0


@pytest.mark.asyncio
async def test_storage_stats_breakdown_count_fields_present(client, db_session):
    """Response must include a per-category file COUNT, not just bytes."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    assert resp.status_code == 200
    breakdown = resp.json()["breakdown"]
    for field in (
        "images_count", "videos_count", "audio_count",
        "documents_count", "other_count",
    ):
        assert field in breakdown, f"{field} missing from storage stats breakdown"
    assert "apps_count" not in breakdown


@pytest.mark.asyncio
async def test_storage_stats_breakdown_counts_match_uploaded_files(client, db_session):
    """Counts must reflect the actual number of ACTIVE files per category,
    independently of the byte totals."""
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=23 * ONE_MB)

    await _create_file(db_session, owner=user, mime_type="image/jpeg", size_bytes=5 * ONE_MB)
    await _create_file(db_session, owner=user, mime_type="image/png",  size_bytes=5 * ONE_MB)
    await _create_file(db_session, owner=user, mime_type="video/mp4",  size_bytes=10 * ONE_MB)
    await _create_file(db_session, owner=user, mime_type="application/pdf", size_bytes=2 * ONE_MB)
    await _create_file(db_session, owner=user, mime_type="application/zip", size_bytes=1 * ONE_MB)
    # A TRASHED file must NOT be counted, even though it would match a category.
    await _create_file(db_session, owner=user, mime_type="image/jpeg",
                        size_bytes=1 * ONE_MB, status=FileStatus.TRASH)

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["images_count"]    == 2
    assert breakdown["videos_count"]    == 1
    assert breakdown["audio_count"]     == 0
    assert breakdown["documents_count"] == 1
    # The zip file no longer has its own "apps" category — it now falls
    # through to "other", same as any other uncategorised file.
    assert breakdown["other_count"]     == 1


@pytest.mark.asyncio
async def test_storage_stats_breakdown_other_count_for_uncategorised_file(client, db_session):
    """A file with an unmatched mime_type increments other_count by 1."""
    from app.models import File
    import uuid

    custom_size = 4 * ONE_MB
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=custom_size)

    stored = f"{uuid.uuid4()}.bin"
    f = File(
        owner_id=user.id,
        original_filename="mystery.bin",
        stored_filename=stored,
        file_extension=".bin",
        mime_type="application/x-custom-unknown",
        size_bytes=custom_size,
        b2_key=f"originals/{user.id}/{stored}",
        status=FileStatus.ACTIVE,
        upload_confirmed=True,
    )
    db_session.add(f)
    await db_session.commit()

    resp = await client.get("/api/v1/users/me/storage", headers=_auth_headers(user))
    breakdown = resp.json()["breakdown"]
    assert breakdown["other_count"] == 1
    assert breakdown["images_count"] == 0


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
    assert body["daily_upload_limit_bytes"] == ONE_GB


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
    ("classic",   250),
    ("essential", 500),
    ("premium",   1000),
    ("1tb",       1024),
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
    """Tier must be one of classic/essential/premium/1tb exactly."""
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

# ═══════════════════════════════════════════════════════════════════════════════
# Profile Picture
#   POST   /api/v1/users/me/profile-picture/upload-url
#   POST   /api/v1/users/me/profile-picture/confirm
#   GET    /api/v1/users/me/profile-picture
#   DELETE /api/v1/users/me/profile-picture
# ═══════════════════════════════════════════════════════════════════════════════

PP_UPLOAD_URL  = "/api/v1/users/me/profile-picture/upload-url"
PP_CONFIRM_URL = "/api/v1/users/me/profile-picture/confirm"
PP_GET_URL     = "/api/v1/users/me/profile-picture"

MOCK_AVATAR_PRESIGNED_URL = "https://s3.backblaze.com/test-bucket/avatars/fake-presigned-url"
MOCK_AVATAR_SIGNED_GET_URL = "https://s3.backblaze.com/test-bucket/avatars/fake-signed-get-url"


def _b2_avatar_upload_mock():
    """Mock B2 client for presigned PUT URL generation."""
    m = MagicMock()
    m.generate_presigned_url.return_value = MOCK_AVATAR_PRESIGNED_URL
    return m


def _b2_avatar_verify_mock(size: int = 100_000, content_type: str = "image/jpeg"):
    """Mock B2 client whose HEAD check always succeeds (object exists)."""
    m = MagicMock()
    m.head_object.return_value = {
        "ContentLength": size,
        "ETag": '"avatar-etag"',
        "ContentType": content_type,
    }
    m.generate_presigned_url.return_value = MOCK_AVATAR_SIGNED_GET_URL
    return m


def _b2_avatar_missing_mock():
    """Mock B2 client whose HEAD check always fails (object NOT found)."""
    from botocore.exceptions import ClientError
    m = MagicMock()
    m.head_object.side_effect = ClientError(
        {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject"
    )
    return m


@pytest.mark.asyncio
async def test_request_profile_picture_upload_success(client, db_session):
    """Requesting an upload URL for a valid image returns a presigned URL
    and a b2_key scoped to the user's own avatars/ prefix."""
    user = await _create_user(db_session)
    with patch("app.storage.get_b2_client", return_value=_b2_avatar_upload_mock()):
        resp = await client.post(PP_UPLOAD_URL, json={
            "filename": "selfie.jpg",
            "file_size": 100_000,
            "mime_type": "image/jpeg",
        }, headers=_auth_headers(user))

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["upload_url"] == MOCK_AVATAR_PRESIGNED_URL
    assert body["b2_key"].startswith(f"avatars/{user.id}/")
    assert body["expires_in"] == 1800


@pytest.mark.asyncio
async def test_request_profile_picture_upload_rejects_non_image_mime(client, db_session):
    """A non-image mime_type (e.g. a PDF) must be rejected with 422."""
    user = await _create_user(db_session)
    resp = await client.post(PP_UPLOAD_URL, json={
        "filename": "doc.pdf",
        "file_size": 100_000,
        "mime_type": "application/pdf",
    }, headers=_auth_headers(user))
    assert resp.status_code == 422
    assert resp.json()["error_code"] == "INVALID_PROFILE_PICTURE_TYPE"


@pytest.mark.asyncio
async def test_request_profile_picture_upload_rejects_oversized_file(client, db_session):
    """A file larger than PROFILE_PICTURE_MAX_BYTES (5 MB) must be rejected."""
    user = await _create_user(db_session)
    resp = await client.post(PP_UPLOAD_URL, json={
        "filename": "huge.jpg",
        "file_size": 6 * ONE_MB,
        "mime_type": "image/jpeg",
    }, headers=_auth_headers(user))
    assert resp.status_code == 413
    assert resp.json()["error_code"] == "PROFILE_PICTURE_TOO_LARGE"


@pytest.mark.asyncio
async def test_request_profile_picture_upload_requires_auth(client):
    resp = await client.post(PP_UPLOAD_URL, json={
        "filename": "selfie.jpg", "file_size": 100_000, "mime_type": "image/jpeg",
    })
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_confirm_profile_picture_success(client, db_session):
    """Confirming a valid b2_key sets it as the active picture and returns
    a signed URL for it."""
    user = await _create_user(db_session)
    b2_key = f"avatars/{user.id}/new-avatar.jpg"

    with patch("app.storage.get_b2_client", return_value=_b2_avatar_verify_mock()):
        resp = await client.post(PP_CONFIRM_URL, json={"b2_key": b2_key},
                                  headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    assert resp.json()["profile_picture_url"] == MOCK_AVATAR_SIGNED_GET_URL

    await db_session.refresh(user)
    assert user.profile_picture_key == b2_key


@pytest.mark.asyncio
async def test_confirm_profile_picture_rejects_key_belonging_to_another_user(client, db_session):
    """A b2_key under a different user's avatars/ prefix must be rejected —
    this stops one user from confirming someone else's uploaded object."""
    user = await _create_user(db_session)
    other_user_id = (await _create_user(db_session)).id
    forged_key = f"avatars/{other_user_id}/not-yours.jpg"

    resp = await client.post(PP_CONFIRM_URL, json={"b2_key": forged_key},
                              headers=_auth_headers(user))
    assert resp.status_code == 403
    assert resp.json()["error_code"] == "INVALID_PROFILE_PICTURE_KEY"


@pytest.mark.asyncio
async def test_confirm_profile_picture_missing_on_b2_returns_502(client, db_session):
    """If the object never actually landed on B2, confirm must fail rather
    than silently accept an unverified key."""
    user = await _create_user(db_session)
    b2_key = f"avatars/{user.id}/never-uploaded.jpg"

    with patch("app.storage.get_b2_client", return_value=_b2_avatar_missing_mock()):
        resp = await client.post(PP_CONFIRM_URL, json={"b2_key": b2_key},
                                  headers=_auth_headers(user))

    assert resp.status_code == 502
    assert resp.json()["error_code"] == "UPLOAD_VERIFICATION_FAILED"


@pytest.mark.asyncio
async def test_confirm_profile_picture_deletes_old_avatar(client, db_session):
    """Confirming a NEW picture must delete the previous one from B2 so
    orphaned avatar objects don't accumulate."""
    user = await _create_user(db_session)
    old_key = f"avatars/{user.id}/old-avatar.jpg"
    new_key = f"avatars/{user.id}/new-avatar.jpg"
    user.profile_picture_key = old_key
    db_session.add(user)
    await db_session.commit()

    mock_client = _b2_avatar_verify_mock()
    with patch("app.storage.get_b2_client", return_value=mock_client):
        resp = await client.post(PP_CONFIRM_URL, json={"b2_key": new_key},
                                  headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    mock_client.delete_object.assert_called_once()
    _, kwargs = mock_client.delete_object.call_args
    assert kwargs["Key"] == old_key

    await db_session.refresh(user)
    assert user.profile_picture_key == new_key


@pytest.mark.asyncio
async def test_get_profile_picture_returns_null_when_unset(client, db_session):
    """A user with no profile picture must get profile_picture_url: null."""
    user = await _create_user(db_session)
    resp = await client.get(PP_GET_URL, headers=_auth_headers(user))
    assert resp.status_code == 200
    assert resp.json()["profile_picture_url"] is None


@pytest.mark.asyncio
async def test_get_profile_picture_returns_signed_url_when_set(client, db_session):
    """A user with a profile picture must get a freshly signed URL."""
    user = await _create_user(db_session)
    user.profile_picture_key = f"avatars/{user.id}/avatar.jpg"
    db_session.add(user)
    await db_session.commit()

    with patch("app.storage.get_b2_client", return_value=_b2_avatar_verify_mock()):
        resp = await client.get(PP_GET_URL, headers=_auth_headers(user))

    assert resp.status_code == 200
    assert resp.json()["profile_picture_url"] == MOCK_AVATAR_SIGNED_GET_URL


@pytest.mark.asyncio
async def test_get_profile_picture_requires_auth(client):
    resp = await client.get(PP_GET_URL)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_user_profile_includes_profile_picture_url(client, db_session):
    """GET /users/me itself must also surface profile_picture_url, not just
    the dedicated profile-picture endpoint."""
    user = await _create_user(db_session)
    user.profile_picture_key = f"avatars/{user.id}/avatar.jpg"
    db_session.add(user)
    await db_session.commit()

    with patch("app.storage.get_b2_client", return_value=_b2_avatar_verify_mock()):
        resp = await client.get("/api/v1/users/me", headers=_auth_headers(user))

    assert resp.status_code == 200
    assert resp.json()["profile_picture_url"] == MOCK_AVATAR_SIGNED_GET_URL


@pytest.mark.asyncio
async def test_delete_profile_picture_success(client, db_session):
    """Deleting an existing profile picture removes it from B2 and clears
    the field on the user record."""
    user = await _create_user(db_session)
    key = f"avatars/{user.id}/avatar.jpg"
    user.profile_picture_key = key
    db_session.add(user)
    await db_session.commit()

    mock_client = MagicMock()
    with patch("app.storage.get_b2_client", return_value=mock_client):
        resp = await client.delete(PP_GET_URL, headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    mock_client.delete_object.assert_called_once()
    _, kwargs = mock_client.delete_object.call_args
    assert kwargs["Key"] == key

    await db_session.refresh(user)
    assert user.profile_picture_key is None


@pytest.mark.asyncio
async def test_delete_profile_picture_returns_404_when_none_set(client, db_session):
    """Deleting when no profile picture is set must return 404, not a
    silent no-op."""
    user = await _create_user(db_session)
    resp = await client.delete(PP_GET_URL, headers=_auth_headers(user))
    assert resp.status_code == 404
    assert resp.json()["error_code"] == "PROFILE_PICTURE_NOT_FOUND"


@pytest.mark.asyncio
async def test_delete_profile_picture_requires_auth(client):
    resp = await client.delete(PP_GET_URL)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_delete_account_also_deletes_profile_picture_from_b2(client, db_session):
    """Account deletion must clean up the avatar object on B2 too, so it
    doesn't end up orphaned after the user row is gone."""
    user = await _create_user(db_session)
    avatar_key = f"avatars/{user.id}/avatar.jpg"
    user.profile_picture_key = avatar_key
    db_session.add(user)
    await db_session.commit()

    mock_client = MagicMock()
    with patch("app.storage.get_b2_client", return_value=mock_client):
        resp = await client.delete("/api/v1/users/me", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    mock_client.delete_objects.assert_called_once()
    _, kwargs = mock_client.delete_objects.call_args
    deleted_keys = [obj["Key"] for obj in kwargs["Delete"]["Objects"]]
    assert avatar_key in deleted_keys