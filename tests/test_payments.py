"""
tests/test_payments.py
───────────────────────
Tests for the Google Play subscription system — every scenario.

Covers:
  POST /api/v1/payments/verify-purchase
    ── Happy path: first-time purchase for each tier
    ── Happy path: plan switch overwrites old token unconditionally
    ── Happy path: upgrade during Day 30–37 trash window restores files
    ── Happy path: upgrade of non-expired free user (no trash to restore)
    ── Happy path: subscription_expires_at stored with full datetime precision
    ── Happy path: IN_GRACE_PERIOD state treated as active
    ── Error: unknown product ID returns 400
    ── Error: Play API call fails (network/auth) returns 400
    ── Error: Play returns non-active state returns 402
    ── Error: missing auth returns 401
    ── Error: missing fields returns 422

  Celery task: check_subscription_expiry (Task 6)
    ── Renewed subscription: expiry date updated, tier kept, no notification
    ── Expired subscription: user downgraded to FREE, token cleared, push sent
    ── Expired subscription: trial_expired set to True on downgrade
    ── Expired subscription: purchase_token and play_product_id cleared
    ── Play API failure for one user does not block other users
    ── Users with no purchase_token are skipped entirely
    ── Users whose subscription_expires_at is in the future are not queried
    ── FREE tier users are never queried regardless of token
    ── SUSPENDED users are skipped

  UserResponse schema
    ── subscription_expires_at and play_product_id appear in /users/me
    ── Both fields are None for free-tier users

KEY APPROACH:
  - HTTP endpoint tests use AsyncClient against the real FastAPI app
    with an in-memory SQLite database (same pattern as all other tests).
  - play.verify_subscription() is always mocked — we never make real
    HTTP calls to Google in tests.
  - Celery tasks are called via .run() directly, bypassing the broker.
  - The sync DB used by Celery tasks gets its own SQLite engine, exactly
    as in test_celery_tasks.py.
"""
from __future__ import annotations

import sys
import os
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch, call

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from conftest import (
    ONE_MB, ONE_GB,
    _auth_headers, _create_file, _create_user,
    client, db_session,
)
from app.models import FileStatus, UserStatus, UserTier
from app.play import PlaySubscriptionInfo
from test_celery_tasks import eager   # check_subscription_expiry is a planner; run its queued tasks inline


# ═══════════════════════════════════════════════════════════════════════════════
# Shared helpers
# ═══════════════════════════════════════════════════════════════════════════════

# A fixed future datetime used as the fake expiry returned by Google Play.
# It includes a specific time component so we can assert the full datetime
# is stored (not just the date), which is the core QA requirement.
FAKE_EXPIRY = datetime(2026, 8, 15, 14, 32, 17, tzinfo=timezone.utc)

# The token string Android would send after a real Play purchase.
FAKE_TOKEN = "AEuhp4Blk3_fake_purchase_token_from_google_play_12345"


def _play_active(expiry: datetime = FAKE_EXPIRY) -> PlaySubscriptionInfo:
    """Return a mock PlaySubscriptionInfo representing an active subscription."""
    return PlaySubscriptionInfo(is_active=True, expiry_time=expiry, state="ACTIVE")


def _play_grace(expiry: datetime = FAKE_EXPIRY) -> PlaySubscriptionInfo:
    """Return a mock PlaySubscriptionInfo in grace period (still treated as active)."""
    return PlaySubscriptionInfo(is_active=True, expiry_time=expiry, state="IN_GRACE_PERIOD")


def _play_expired() -> PlaySubscriptionInfo:
    """Return a mock PlaySubscriptionInfo representing a genuinely expired subscription."""
    past = datetime.now(timezone.utc) - timedelta(days=1)
    return PlaySubscriptionInfo(is_active=False, expiry_time=past, state="EXPIRED")


def _play_cancelled() -> PlaySubscriptionInfo:
    """Return a mock PlaySubscriptionInfo representing a cancelled subscription."""
    past = datetime.now(timezone.utc) - timedelta(days=3)
    return PlaySubscriptionInfo(is_active=False, expiry_time=past, state="CANCELED")


# ── Sync DB for Celery task tests (same pattern as test_celery_tasks.py) ──────
_sync_engine = create_engine(
    "sqlite:///:memory:", connect_args={"check_same_thread": False}
)
_SyncSession = sessionmaker(bind=_sync_engine, expire_on_commit=False)


@contextmanager
def _get_test_sync_db():
    session = _SyncSession()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _seed_paid_user(
    db,
    *,
    tier=UserTier.PREMIUM,
    purchase_token: str = FAKE_TOKEN,
    play_product_id: str = "plan_premium_monthly",
    subscription_expires_at: datetime | None = None,
    status=UserStatus.ACTIVE,
    trial_expired: bool = False,
):
    """Sync factory: create a paid user with subscription fields set."""
    from app.models import User
    now = datetime.now(timezone.utc)
    user = User(
        email=f"{uuid.uuid4()}@gmail.com",
        google_uid=f"uid-{uuid.uuid4()}",
        full_name="Paid User",
        tier=tier,
        status=status,
        trial_expired=trial_expired,
        trial_started_at=now - timedelta(days=60),
        trial_expires_at=now - timedelta(days=30),
        storage_used_bytes=0,
        daily_upload_bytes=0,
        purchase_token=purchase_token,
        play_product_id=play_product_id,
        # Default: expired 1 hour ago — triggers the Celery task to check Play
        subscription_expires_at=subscription_expires_at or (now - timedelta(hours=1)),
    )
    db.add(user)
    db.flush()
    db.refresh(user)
    return user


def _seed_free_user(db, *, trial_expired=False, trial_started_days_ago=0):
    from app.models import User
    now = datetime.now(timezone.utc)
    user = User(
        email=f"{uuid.uuid4()}@gmail.com",
        google_uid=f"uid-{uuid.uuid4()}",
        full_name="Free User",
        tier=UserTier.FREE,
        status=UserStatus.ACTIVE,
        trial_expired=trial_expired,
        trial_started_at=now - timedelta(days=trial_started_days_ago),
        trial_expires_at=now - timedelta(days=trial_started_days_ago) + timedelta(days=30),
        storage_used_bytes=0,
        daily_upload_bytes=0,
    )
    db.add(user)
    db.flush()
    db.refresh(user)
    return user


def _seed_file_sync(db, *, owner, status=FileStatus.ACTIVE,
                    size_bytes=ONE_MB, trashed_at=None, trash_delete_at=None):
    from app.models import File
    stored = f"{uuid.uuid4()}.jpg"
    f = File(
        owner_id=owner.id,
        original_filename="photo.jpg",
        stored_filename=stored,
        file_extension=".jpg",
        mime_type="image/jpeg",
        size_bytes=size_bytes,
        b2_key=f"originals/{owner.id}/{stored}" if status != FileStatus.TRASH
               else f"trash/{owner.id}/{stored}",
        status=status,
        upload_confirmed=True,
        trashed_at=trashed_at,
        trash_delete_at=trash_delete_at,
    )
    db.add(f)
    db.flush()
    return f


# ═══════════════════════════════════════════════════════════════════════════════
# POST /api/v1/payments/verify-purchase — Happy paths
# ═══════════════════════════════════════════════════════════════════════════════

class TestVerifyPurchaseHappyPath:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("product_id,expected_tier", [
        ("plan_classic_monthly",   "classic"),
        ("plan_classic_yearly",    "classic"),
        ("plan_essential_monthly", "essential"),
        ("plan_essential_yearly",  "essential"),
        ("plan_premium_monthly",   "premium"),
        ("plan_premium_yearly",    "premium"),
        ("plan_1tb_monthly",       "1tb"),
        ("plan_1tb_yearly",        "1tb"),
        ("plan_basic_monthly",     "basic"),
        ("plan_basic_yearly",      "basic"),
        ("plan_weekly",            "weekly"),
    ])
    async def test_all_product_ids_map_to_correct_tier(
        self, client, db_session, product_id, expected_tier
    ):
        """Every product ID in PLAY_PRODUCT_TO_TIER must upgrade to the right tier."""
        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription", return_value=_play_active()):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN, "play_product_id": product_id},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["tier"]            == expected_tier
        assert body["play_product_id"] == product_id

    @pytest.mark.asyncio
    async def test_new_user_buying_weekly_plan_same_day_ends_free_plan(
        self, client, db_session
    ):
        """
        A brand-new user (signed up today, still inside the free trial) who buys
        the weekly plan immediately: the free plan is over — only the weekly plan
        (250 GB, no daily / per-file free caps) is in effect.
        """
        from datetime import timedelta as _td
        user = await _create_user(
            db_session, tier=UserTier.FREE, trial_started_days_ago=0
        )
        weekly_expiry = datetime.now(timezone.utc) + _td(days=7)

        with patch("app.play.verify_subscription",
                   return_value=_play_active(expiry=weekly_expiry)):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN, "play_product_id": "plan_weekly"},
                headers=_auth_headers(user),
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["tier"] == "weekly"

        me = await client.get("/api/v1/users/me", headers=_auth_headers(user))
        body = me.json()
        assert body["tier"]                     == "weekly"
        assert body["trial_expired"]            is False
        assert body["trial_expires_at"]         is None      # free trial no longer applies
        assert body["storage_quota_bytes"]      == 250 * ONE_GB
        assert body["daily_upload_limit_bytes"] is None      # free daily cap gone
        assert body["play_product_id"]          == "plan_weekly"
        assert body["subscription_expires_at"]  is not None

        # Free-tier per-file cap (1 GB) no longer applies: a 2 GB upload is accepted.
        with patch("app.storage.get_b2_client") as mock_b2:
            mock_b2.return_value.generate_presigned_url.return_value = (
                "https://s3.backblaze.com/test-bucket/fake"
            )
            up = await client.post(
                "/api/v1/upload/request",
                json={"filename": "movie.mp4", "file_size": 2 * ONE_GB,
                      "mime_type": "video/mp4"},
                headers=_auth_headers(user),
            )
        assert up.status_code == 201, up.text

    @pytest.mark.asyncio
    async def test_subscription_expires_at_stored_with_full_datetime(
        self, client, db_session
    ):
        """
        subscription_expires_at must be stored with full time precision —
        not just the date. This is the core QA requirement so testers can
        use the same date with a different time to trigger expiry checks.
        """
        from app.database import AsyncSessionLocal
        from app.models import User

        user = await _create_user(db_session, tier=UserTier.FREE)

        # Use a specific time (14:32:17) to prove time is preserved
        specific_expiry = datetime(2026, 9, 1, 14, 32, 17, tzinfo=timezone.utc)

        with patch("app.play.verify_subscription",
                   return_value=_play_active(expiry=specific_expiry)):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200

        # Check the response includes full datetime
        returned_expiry = datetime.fromisoformat(
            resp.json()["subscription_expires_at"].replace("Z", "+00:00")
        )
        assert returned_expiry.hour   == 14
        assert returned_expiry.minute == 32
        assert returned_expiry.second == 17

        # Check the database also has the exact datetime
        async with AsyncSessionLocal() as s:
            fresh = await s.get(User, user.id)
            assert fresh.subscription_expires_at is not None
            db_expiry = fresh.subscription_expires_at
            if db_expiry.tzinfo is None:
                db_expiry = db_expiry.replace(tzinfo=timezone.utc)
            assert db_expiry.hour   == 14
            assert db_expiry.minute == 32
            assert db_expiry.second == 17

    @pytest.mark.asyncio
    async def test_purchase_token_stored_in_database(self, client, db_session):
        """purchase_token must be persisted so the Celery task can verify renewals."""
        from app.database import AsyncSessionLocal
        from app.models import User

        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription", return_value=_play_active()):
            await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_classic_monthly"},
                headers=_auth_headers(user),
            )

        async with AsyncSessionLocal() as s:
            fresh = await s.get(User, user.id)
            assert fresh.purchase_token  == FAKE_TOKEN
            assert fresh.play_product_id == "plan_classic_monthly"

    @pytest.mark.asyncio
    async def test_trial_expired_cleared_after_purchase(self, client, db_session):
        """trial_expired must become False after a successful purchase."""
        user = await _create_user(
            db_session, tier=UserTier.FREE,
            trial_expired=True, trial_started_days_ago=31,
        )

        with patch("app.play.verify_subscription", return_value=_play_active()):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_classic_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200
        from app.database import AsyncSessionLocal
        from app.models import User
        async with AsyncSessionLocal() as s:
            fresh = await s.get(User, user.id)
            assert fresh.trial_expired     is False
            assert fresh.trial_expires_at  is None

    @pytest.mark.asyncio
    async def test_in_grace_period_treated_as_active(self, client, db_session):
        """
        IN_GRACE_PERIOD means Google is retrying a failed payment.
        User must NOT lose access during this window — treat as active.
        """
        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription", return_value=_play_grace()):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200
        assert resp.json()["tier"] == "premium"

    @pytest.mark.asyncio
    async def test_plan_switch_overwrites_token_unconditionally(
        self, client, db_session
    ):
        """
        Plan switch (e.g. Classic → Premium): Android sends the NEW token
        for the new product. We overwrite the stored token with no validation
        against the old one — this is correct because Google issues a brand-new
        token on plan switches.
        """
        from app.database import AsyncSessionLocal
        from app.models import User

        old_token = "old_token_from_classic_plan"
        new_token  = "new_token_from_premium_plan_after_switch"

        # User is already on Classic with an existing token
        user = await _create_user(db_session, tier=UserTier.CLASSIC)
        async with AsyncSessionLocal() as s:
            u = await s.get(User, user.id)
            u.purchase_token          = old_token
            u.play_product_id         = "plan_classic_monthly"
            u.subscription_expires_at = datetime.now(timezone.utc) + timedelta(days=20)
            await s.commit()

        # User switches to Premium — Android sends new token + new product ID
        with patch("app.play.verify_subscription", return_value=_play_active()):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": new_token,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200
        assert resp.json()["tier"] == "premium"

        async with AsyncSessionLocal() as s:
            fresh = await s.get(User, user.id)
            assert fresh.purchase_token  == new_token        # overwritten
            assert fresh.play_product_id == "plan_premium_monthly"

    @pytest.mark.asyncio
    async def test_upgrade_in_trash_window_restores_files(self, client, db_session):
        """
        Free trial expired (Day 30–37): user purchases plan.
        All trashed files must be immediately restored to /originals/.
        """
        from app.database import AsyncSessionLocal
        from app.models import File

        now  = datetime.now(timezone.utc)
        user = await _create_user(
            db_session, tier=UserTier.FREE,
            trial_expired=True, trial_started_days_ago=33,
        )

        # Create 2 trashed files
        files = []
        for _ in range(2):
            f = await _create_file(
                db_session, owner=user, status=FileStatus.TRASH,
                trashed_at=now - timedelta(days=3),
                trash_delete_at=now + timedelta(days=5),
            )
            files.append(f)

        def fake_restore(user_id, stored_filename):
            return f"originals/{user_id}/{stored_filename}"

        with patch("app.play.verify_subscription", return_value=_play_active()), \
             patch("app.storage.restore_from_trash", side_effect=fake_restore):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_essential_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200
        assert resp.json()["tier"] == "essential"

        async with AsyncSessionLocal() as s:
            for f in files:
                refreshed = await s.get(File, f.id)
                assert refreshed.status          == FileStatus.ACTIVE
                assert refreshed.trashed_at       is None
                assert refreshed.trash_delete_at  is None
                assert refreshed.b2_key.startswith("originals/")

    @pytest.mark.asyncio
    async def test_upgrade_outside_trash_window_does_not_restore_files(
        self, client, db_session
    ):
        """
        Non-expired free user purchasing a plan — no trash window,
        no file restore logic runs.
        """
        user = await _create_user(
            db_session, tier=UserTier.FREE, trial_expired=False
        )

        with patch("app.play.verify_subscription", return_value=_play_active()), \
             patch("app.storage.restore_from_trash") as mock_restore:
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200
        mock_restore.assert_not_called()

    @pytest.mark.asyncio
    async def test_response_contains_all_required_fields(self, client, db_session):
        """Response schema must have message, tier, play_product_id, subscription_expires_at."""
        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription", return_value=_play_active()):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 200
        body = resp.json()
        assert "message"                 in body
        assert "tier"                    in body
        assert "play_product_id"         in body
        assert "subscription_expires_at" in body
        assert body["subscription_expires_at"] is not None


# ═══════════════════════════════════════════════════════════════════════════════
# POST /api/v1/payments/verify-purchase — Error paths
# ═══════════════════════════════════════════════════════════════════════════════

class TestVerifyPurchaseErrorPaths:

    @pytest.mark.asyncio
    async def test_unknown_product_id_returns_400(self, client, db_session):
        """
        Product ID not in PLAY_PRODUCT_TO_TIER must return 400.
        This prevents accepting tokens for products we didn't define.
        """
        user = await _create_user(db_session, tier=UserTier.FREE)

        resp = await client.post(
            "/api/v1/payments/verify-purchase",
            json={"purchase_token": FAKE_TOKEN,
                  "play_product_id": "plan_does_not_exist"},
            headers=_auth_headers(user),
        )

        assert resp.status_code == 400
        assert resp.json()["error_code"] == "INVALID_PURCHASE_TOKEN"

    @pytest.mark.asyncio
    async def test_play_api_failure_returns_400(self, client, db_session):
        """
        If the Google Play API call throws (network error, bad token, etc.)
        the endpoint must return 400 — never expose internal errors.
        """
        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription",
                   side_effect=Exception("Connection refused")):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 400
        assert resp.json()["error_code"] == "INVALID_PURCHASE_TOKEN"

    @pytest.mark.asyncio
    async def test_httpx_error_from_play_returns_400(self, client, db_session):
        """HTTP errors from the Play API (e.g. 401 Unauthorized) must return 400."""
        import httpx
        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription",
                   side_effect=httpx.HTTPStatusError(
                       "401", request=MagicMock(), response=MagicMock()
                   )):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_classic_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_expired_subscription_state_returns_402(self, client, db_session):
        """
        If Play returns EXPIRED state, the purchase should be rejected with 402.
        User should not be upgraded.
        """
        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription", return_value=_play_expired()):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 402
        assert resp.json()["error_code"] == "SUBSCRIPTION_NOT_ACTIVE"

        # User must still be FREE — no upgrade on non-active subscription
        from app.database import AsyncSessionLocal
        from app.models import User
        async with AsyncSessionLocal() as s:
            fresh = await s.get(User, user.id)
            assert fresh.tier == UserTier.FREE

    @pytest.mark.asyncio
    async def test_cancelled_subscription_state_returns_402(self, client, db_session):
        """CANCELED state from Play must also return 402."""
        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription", return_value=_play_cancelled()):
            resp = await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_essential_monthly"},
                headers=_auth_headers(user),
            )

        assert resp.status_code == 402

    @pytest.mark.asyncio
    async def test_missing_auth_returns_401(self, client):
        """No JWT = 401."""
        resp = await client.post(
            "/api/v1/payments/verify-purchase",
            json={"purchase_token": FAKE_TOKEN,
                  "play_product_id": "plan_premium_monthly"},
        )
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_missing_purchase_token_returns_422(self, client, db_session):
        """purchase_token is required — omitting it must return 422."""
        user = await _create_user(db_session, tier=UserTier.FREE)
        resp = await client.post(
            "/api/v1/payments/verify-purchase",
            json={"play_product_id": "plan_premium_monthly"},
            headers=_auth_headers(user),
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_missing_product_id_returns_422(self, client, db_session):
        """play_product_id is required — omitting it must return 422."""
        user = await _create_user(db_session, tier=UserTier.FREE)
        resp = await client.post(
            "/api/v1/payments/verify-purchase",
            json={"purchase_token": FAKE_TOKEN},
            headers=_auth_headers(user),
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_short_token_returns_422(self, client, db_session):
        """purchase_token has min_length=10 — shorter token must return 422."""
        user = await _create_user(db_session, tier=UserTier.FREE)
        resp = await client.post(
            "/api/v1/payments/verify-purchase",
            json={"purchase_token": "short", "play_product_id": "plan_premium_monthly"},
            headers=_auth_headers(user),
        )
        assert resp.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════════
# UserResponse schema — subscription fields
# ═══════════════════════════════════════════════════════════════════════════════

class TestUserResponseSubscriptionFields:

    @pytest.mark.asyncio
    async def test_profile_shows_subscription_fields_after_purchase(
        self, client, db_session
    ):
        """
        After a successful purchase, GET /users/me must include
        subscription_expires_at and play_product_id.
        """
        from app.database import AsyncSessionLocal
        from app.models import User

        user = await _create_user(db_session, tier=UserTier.FREE)

        with patch("app.play.verify_subscription",
                   return_value=_play_active(expiry=FAKE_EXPIRY)):
            await client.post(
                "/api/v1/payments/verify-purchase",
                json={"purchase_token": FAKE_TOKEN,
                      "play_product_id": "plan_premium_monthly"},
                headers=_auth_headers(user),
            )

        # Now reload user with updated tier in token
        async with AsyncSessionLocal() as s:
            fresh = await s.get(User, user.id)

        resp = await client.get("/api/v1/users/me", headers=_auth_headers(fresh))
        assert resp.status_code == 200
        body = resp.json()

        assert body["tier"]            == "premium"
        assert body["play_product_id"] == "plan_premium_monthly"
        assert body["subscription_expires_at"] is not None

        # Verify full datetime precision in response
        expiry = datetime.fromisoformat(
            body["subscription_expires_at"].replace("Z", "+00:00")
        )
        assert expiry.hour   == FAKE_EXPIRY.hour
        assert expiry.minute == FAKE_EXPIRY.minute
        assert expiry.second == FAKE_EXPIRY.second

    @pytest.mark.asyncio
    async def test_profile_shows_none_subscription_fields_for_free_user(
        self, client, db_session
    ):
        """Free-tier users must have null subscription_expires_at and play_product_id."""
        user = await _create_user(db_session, tier=UserTier.FREE)
        resp = await client.get("/api/v1/users/me", headers=_auth_headers(user))
        assert resp.status_code == 200
        body = resp.json()
        assert body["subscription_expires_at"] is None
        assert body["play_product_id"]         is None


# ═══════════════════════════════════════════════════════════════════════════════
# Task 6 — check_subscription_expiry  (Celery)
# ═══════════════════════════════════════════════════════════════════════════════

class TestCheckSubscriptionExpiry:

    @pytest.fixture(autouse=True)
    def setup(self, eager):
        """Fresh SQLite tables before every test, dropped after."""
        from app.models import Base
        Base.metadata.create_all(_sync_engine, checkfirst=True)
        yield
        Base.metadata.drop_all(_sync_engine)

    # ── Renewed subscription ─────────────────────────────────────────────────

    def test_renewed_subscription_updates_expiry_date(self):
        """
        If Google Play confirms the subscription is still active (auto-renewed),
        subscription_expires_at must be updated to the new expiry from Play.
        The user's tier must NOT change.
        """
        new_expiry = datetime.now(timezone.utc) + timedelta(days=30)

        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=UserTier.PREMIUM)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription",
                   return_value=PlaySubscriptionInfo(
                       is_active=True, expiry_time=new_expiry, state="ACTIVE"
                   )):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.tier == UserTier.PREMIUM         # tier unchanged

            stored = u.subscription_expires_at
            if stored.tzinfo is None:
                stored = stored.replace(tzinfo=timezone.utc)
            assert stored.date() == new_expiry.date() # expiry updated

    def test_renewed_subscription_does_not_send_notification(self):
        """No push notification must be sent when subscription successfully renews."""
        with _get_test_sync_db() as db:
            _seed_paid_user(db)

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_active()), \
             patch("app.notifications.push_subscription_expired") as mock_push:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_push.assert_not_called()

    def test_in_grace_period_renewal_updates_expiry_keeps_tier(self):
        """
        IN_GRACE_PERIOD is treated as active — expiry updated, tier kept,
        no downgrade even though payment temporarily failed.
        """
        new_expiry = datetime.now(timezone.utc) + timedelta(days=3)

        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=UserTier.ESSENTIAL)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription",
                   return_value=PlaySubscriptionInfo(
                       is_active=True, expiry_time=new_expiry, state="IN_GRACE_PERIOD"
                   )):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.tier == UserTier.ESSENTIAL      # not downgraded

    # ── Expired subscription ─────────────────────────────────────────────────

    def test_expired_subscription_downgrades_user_to_free(self):
        """
        If Play confirms the subscription is EXPIRED, user must be downgraded
        to the FREE tier.
        """
        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=UserTier.PREMIUM)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_expired()):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.tier == UserTier.FREE

    def test_expired_subscription_sets_trial_expired_true(self):
        """After downgrade, trial_expired must be True to block uploads."""
        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=UserTier.CLASSIC)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_expired()):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.trial_expired is True

    def test_expired_subscription_clears_purchase_token(self):
        """
        After downgrade, purchase_token and play_product_id must be cleared.
        This prevents the task from querying this user again unnecessarily.
        """
        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=UserTier.PREMIUM)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_expired()):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.purchase_token          is None
            assert u.play_product_id         is None
            assert u.subscription_expires_at is None

    def test_expired_subscription_sends_push_notification(self):
        """A push notification must be sent to the user when their plan expires."""
        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=UserTier.PREMIUM)
            # Add a device token so the notification has somewhere to go
            from app.models import DeviceToken
            dt = DeviceToken(
                user_id=user.id,
                token="fcm-device-token-abc123",
                device_name="Pixel 8",
            )
            db.add(dt)
            db.flush()

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_expired()), \
             patch("app.notifications.push_subscription_expired") as mock_push:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_push.assert_called_once()

    def test_cancelled_subscription_also_downgrades(self):
        """CANCELED state must trigger the same downgrade path as EXPIRED."""
        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=UserTier.ESSENTIAL)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_cancelled()):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.tier == UserTier.FREE

    # ── New tiers (basic / weekly) follow exactly the same expiry path ───────

    @pytest.mark.parametrize("tier,product_id", [
        (UserTier.BASIC,  "plan_basic_monthly"),
        (UserTier.BASIC,  "plan_basic_yearly"),
        (UserTier.WEEKLY, "plan_weekly"),
    ])
    def test_expired_new_tier_downgrades_like_every_other_plan(self, tier, product_id):
        """
        basic / weekly subscriptions that lapse behave identically to the older
        plans: downgrade to FREE, trial_expired=True (uploads blocked), purchase
        info cleared, one 'subscription expired' push — and files are NOT touched.
        """
        from app.models import DeviceToken, File, User

        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=tier, play_product_id=product_id)
            f = _seed_file_sync(db, owner=user, status=FileStatus.ACTIVE)
            db.add(DeviceToken(user_id=user.id, token=f"fcm-{uuid.uuid4()}", device_name="Pixel"))
            db.flush()
            user_id, file_id = user.id, f.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_expired()), \
             patch("app.notifications.push_subscription_expired") as mock_push:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_push.assert_called_once()
        with _get_test_sync_db() as db:
            u = db.get(User, user_id)
            assert u.tier                    == UserTier.FREE
            assert u.trial_expired           is True
            assert u.purchase_token          is None
            assert u.play_product_id         is None
            assert u.subscription_expires_at is None
            # Same as the older plans: expiry does not trash or delete any file.
            assert db.get(File, file_id).status == FileStatus.ACTIVE

    @pytest.mark.parametrize("tier,product_id", [
        (UserTier.BASIC,  "plan_basic_monthly"),
        (UserTier.WEEKLY, "plan_weekly"),
    ])
    def test_renewed_new_tier_keeps_tier_and_updates_expiry(self, tier, product_id):
        """An auto-renewed basic / weekly subscription keeps its tier."""
        from app.models import User
        new_expiry = datetime.now(timezone.utc) + timedelta(days=7)

        with _get_test_sync_db() as db:
            user = _seed_paid_user(db, tier=tier, play_product_id=product_id)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription",
                   return_value=PlaySubscriptionInfo(
                       is_active=True, expiry_time=new_expiry, state="ACTIVE")), \
             patch("app.notifications.push_subscription_expired") as mock_push:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_push.assert_not_called()
        with _get_test_sync_db() as db:
            u = db.get(User, user_id)
            assert u.tier == tier
            stored = u.subscription_expires_at
            if stored.tzinfo is None:
                stored = stored.replace(tzinfo=timezone.utc)
            assert stored.date() == new_expiry.date()

    # ── Isolation: one user's failure must not affect others ─────────────────

    def test_play_api_failure_for_one_user_does_not_block_others(self):
        """
        If the Play API call throws for user A, user B must still be processed.
        The task must never abort the entire batch because of one failure.
        """
        now = datetime.now(timezone.utc)
        new_expiry = now + timedelta(days=30)

        with _get_test_sync_db() as db:
            # user_a — Play API will throw for this one
            user_a = _seed_paid_user(
                db, tier=UserTier.PREMIUM,
                purchase_token="token_a",
                play_product_id="plan_premium_monthly",
            )
            # user_b — Play API returns active
            user_b = _seed_paid_user(
                db, tier=UserTier.CLASSIC,
                purchase_token="token_b",
                play_product_id="plan_classic_monthly",
            )
            user_b_id = user_b.id

        def play_side_effect(token, product_id):
            if token == "token_a":
                raise Exception("Play API timeout")
            return PlaySubscriptionInfo(
                is_active=True, expiry_time=new_expiry, state="ACTIVE"
            )

        # In production each user is its own task, so one task failing cannot touch
        # another. Eager mode runs them inline, so let a failed task be recorded
        # instead of re-raised into the planner (which is what a real worker does).
        from celery_app import celery_app as _app
        _app.conf.task_eager_propagates = False

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", side_effect=play_side_effect):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        # user_b must have been processed and renewed despite user_a failing
        with _get_test_sync_db() as db:
            from app.models import User
            b = db.get(User, user_b_id)
            assert b.tier == UserTier.CLASSIC  # not downgraded

            stored = b.subscription_expires_at
            if stored.tzinfo is None:
                stored = stored.replace(tzinfo=timezone.utc)
            assert stored.date() == new_expiry.date()

    # ── Users that should be skipped entirely ────────────────────────────────

    def test_free_tier_users_are_never_queried(self):
        """
        FREE tier users must never be checked — the task's WHERE clause
        filters them out. No Play API call must be made for a free user.
        """
        with _get_test_sync_db() as db:
            _seed_free_user(db, trial_expired=True)

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription") as mock_play:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_play.assert_not_called()

    def test_users_without_purchase_token_are_skipped(self):
        """
        Paid users with no purchase_token (e.g. manually set by admin)
        must be skipped — no Play API call, no downgrade.
        """
        with _get_test_sync_db() as db:
            # Paid user but purchase_token is None
            user = _seed_paid_user(
                db, tier=UserTier.PREMIUM,
                purchase_token=None,
                play_product_id=None,
            )
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription") as mock_play:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_play.assert_not_called()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.tier == UserTier.PREMIUM   # untouched

    def test_users_with_future_expiry_are_not_processed(self):
        """
        Users whose subscription_expires_at is still in the future
        must not trigger a Play API call — local cache is still valid.
        """
        future_expiry = datetime.now(timezone.utc) + timedelta(days=20)

        with _get_test_sync_db() as db:
            _seed_paid_user(
                db, tier=UserTier.CLASSIC,
                subscription_expires_at=future_expiry,
            )

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription") as mock_play:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_play.assert_not_called()

    def test_suspended_users_are_skipped(self):
        """
        SUSPENDED users must not be queried even if their subscription
        locally looks expired.
        """
        with _get_test_sync_db() as db:
            _seed_paid_user(
                db, tier=UserTier.PREMIUM,
                status=UserStatus.SUSPENDED,
            )

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription") as mock_play:
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        mock_play.assert_not_called()

    def test_multiple_expired_users_all_processed(self):
        """
        Multiple users with expired local cache must all be checked.
        This verifies the loop processes the full batch.
        """
        now = datetime.now(timezone.utc)

        with _get_test_sync_db() as db:
            ids = []
            for _ in range(3):
                u = _seed_paid_user(db, tier=UserTier.CLASSIC)
                ids.append(u.id)

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.play.verify_subscription", return_value=_play_expired()), \
             patch("app.notifications.push_subscription_expired"):
            from celery_app import check_subscription_expiry
            check_subscription_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            for uid in ids:
                u = db.get(User, uid)
                assert u.tier == UserTier.FREE, f"User {uid} was not downgraded"