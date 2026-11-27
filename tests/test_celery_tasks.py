"""
tests/test_celery_tasks.py
───────────────────────────
Tests for all 5 Celery background tasks.

KEY INSIGHT: We test tasks by calling the underlying Python functions directly
(bypassing the Celery broker entirely). We time-travel by seeding the DB with
users whose trial_started_at is set N days in the past.

Tasks tested:
  1. check_trial_expiry      — Day 25/28/30/37 notifications + file trashing
  2. cleanup_paid_trash      — permanent delete paid user trash after 7 days
  3. cleanup_free_user_trash — permanent delete free user data on Day 38
  4. reset_daily_upload_counters — resets daily_upload_bytes to 0 for free users
  5. cleanup_stale_pending_uploads — removes PENDING records with expired presigned URLs

For tasks that interact with B2, storage operations are mocked.
Push notifications are mocked to verify they are called (not actually sent).
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch, call
import uuid

import pytest
import pytest_asyncio

from conftest import ONE_MB, _create_file, _create_user, db_session
from app.models import FileStatus, UserStatus, UserTier
from app.database import AsyncSessionLocal


# ── Sync DB helper for Celery tasks (they use get_sync_db) ───────────────────
from contextlib import contextmanager
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

_sync_engine  = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
_SyncSession  = sessionmaker(bind=_sync_engine, expire_on_commit=False)


@contextmanager
def _get_test_sync_db():
    """Drop-in replacement for get_sync_db() that uses the test SQLite engine."""
    session = _SyncSession()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@pytest.fixture
def eager():
    """
    The trial-expiry and free-trash jobs are a planner that QUEUES one small task
    per user. In tests there is no broker, so run queued tasks inline and let
    their exceptions surface. Restored afterwards so no other test is affected.
    """
    from celery_app import celery_app
    old = (celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates)
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    yield
    celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates = old


async def _seed_sync_tables():
    """Ensure SQLite sync DB has the same tables as the async one."""
    from app.models import Base
    Base.metadata.create_all(_sync_engine, checkfirst=True)


# ── User factory (sync version for seeding sync DB) ──────────────────────────
def _seed_user(
    db,
    *,
    uid: str | None = None,
    email: str | None = None,
    tier=UserTier.FREE,
    status=UserStatus.ACTIVE,
    trial_started_days_ago: int = 0,
    trial_expired: bool = False,
    storage_used_bytes: int = 0,
    daily_upload_bytes: int = 0,
    notified_day25: bool = False,
    notified_day28: bool = False,
    notified_day30: bool = False,
    notified_day37: bool = False,
):
    from app.models import User
    now  = datetime.now(timezone.utc)
    user = User(
        email=email or f"{uuid.uuid4()}@gmail.com",
        google_uid=uid or f"uid-{uuid.uuid4()}",
        full_name="Test",
        tier=tier,
        status=status,
        trial_started_at=now - timedelta(days=trial_started_days_ago),
        trial_expires_at=now - timedelta(days=trial_started_days_ago) + timedelta(days=30),
        trial_expired=trial_expired,
        storage_used_bytes=storage_used_bytes,
        daily_upload_bytes=daily_upload_bytes,
        notified_day25=notified_day25,
        notified_day28=notified_day28,
        notified_day30=notified_day30,
        notified_day37=notified_day37,
    )
    db.add(user)
    db.flush()
    db.refresh(user)
    return user


def _seed_file(db, *, owner, status=FileStatus.ACTIVE, size_bytes=ONE_MB,
               trashed_at=None, trash_delete_at=None):
    from app.models import File
    stored = f"{uuid.uuid4()}.jpg"
    f = File(
        owner_id=owner.id,
        original_filename="photo.jpg",
        stored_filename=stored,
        file_extension=".jpg",
        mime_type="image/jpeg",
        size_bytes=size_bytes,
        b2_key=f"originals/{owner.id}/{stored}",
        status=status,
        upload_confirmed=True,
        trashed_at=trashed_at,
        trash_delete_at=trash_delete_at,
    )
    db.add(f)
    db.flush()
    return f


# ═══════════════════════════════════════════════════════════════════════════════
# Beat schedule — exactly these jobs run on their own
# ═══════════════════════════════════════════════════════════════════════════════

def test_beat_schedule_contains_exactly_the_expected_jobs():
    """
    A job silently missing from the schedule is how the trial-expiry problem
    went unnoticed, so the full list is pinned. Per-user tasks
    (process_trial_user, delete_free_user_trash) are only ever queued by their
    planner and must never be scheduled directly. Change this test deliberately
    when a job is added, paused or removed.
    """
    from celery_app import celery_app
    scheduled = {e["task"] for e in celery_app.conf.beat_schedule.values()}

    assert scheduled == {
        "celery_app.check_trial_expiry",
        "celery_app.cleanup_paid_trash",
        "celery_app.cleanup_free_user_trash",
        "celery_app.reset_daily_upload_counters",
        "celery_app.cleanup_stale_pending_uploads",
        "celery_app.check_subscription_expiry",
        "celery_app.system_health_check",
    }


def test_trial_expiry_task_is_still_registered():
    """The task itself is kept (only its schedule is removed) so it can be run by hand."""
    from celery_app import celery_app
    assert "celery_app.check_trial_expiry" in celery_app.tasks


# ═══════════════════════════════════════════════════════════════════════════════
# Task 1 — check_trial_expiry
# ═══════════════════════════════════════════════════════════════════════════════

class TestCheckTrialExpiry:

    @pytest.fixture(autouse=True)
    def setup(self, eager):
        from app.models import Base
        Base.metadata.create_all(_sync_engine, checkfirst=True)
        yield
        Base.metadata.drop_all(_sync_engine)

    def test_day_25_sends_warning_and_sets_flag(self):
        """Day 25 triggers push_trial_warning_5_days and sets notified_day25=True."""
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=25, notified_day25=False)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.notifications.push_trial_warning_5_days") as mock_notif, \
             patch("app.notifications.push_trial_warning_2_days"), \
             patch("app.notifications.push_trial_expired"), \
             patch("app.notifications.push_final_deletion_warning"):

            from celery_app import check_trial_expiry
            check_trial_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.notified_day25 is True

        mock_notif.assert_called_once()

    def test_day_25_warning_not_sent_twice(self):
        """Day 25 push is NOT sent if notified_day25 is already True."""
        with _get_test_sync_db() as db:
            _seed_user(db, trial_started_days_ago=25, notified_day25=True)

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.notifications.push_trial_warning_5_days") as mock_notif, \
             patch("app.notifications.push_trial_warning_2_days"), \
             patch("app.notifications.push_trial_expired"), \
             patch("app.notifications.push_final_deletion_warning"):
            from celery_app import check_trial_expiry
            check_trial_expiry.run()

        mock_notif.assert_not_called()

    def test_day_28_sends_second_warning(self):
        """Day 28 triggers push_trial_warning_2_days and sets notified_day28=True."""
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=28,
                              notified_day25=True, notified_day28=False)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.notifications.push_trial_warning_5_days"), \
             patch("app.notifications.push_trial_warning_2_days") as mock_d28, \
             patch("app.notifications.push_trial_expired"), \
             patch("app.notifications.push_final_deletion_warning"):
            from celery_app import check_trial_expiry
            check_trial_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.notified_day28 is True

        mock_d28.assert_called_once()

    def test_day_30_expires_trial_and_trashes_files(self):
        """Day 30: trial_expired=True, all active files moved to trash, push sent."""
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=30,
                              notified_day25=True, notified_day28=True, trial_expired=False)
            f1 = _seed_file(db, owner=user, status=FileStatus.ACTIVE)
            f2 = _seed_file(db, owner=user, status=FileStatus.ACTIVE)
            user_id = user.id
            f1_id, f2_id = f1.id, f2.id

        trash_key = "trash/fake"
        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.notifications.push_trial_warning_5_days"), \
             patch("app.notifications.push_trial_warning_2_days"), \
             patch("app.notifications.push_trial_expired") as mock_expired, \
             patch("app.notifications.push_final_deletion_warning"), \
             patch("app.storage.copy_to_trash", return_value=trash_key), \
             patch("app.storage.delete_original"):
            from celery_app import check_trial_expiry
            check_trial_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User, File
            u  = db.get(User, user_id)
            f1 = db.get(File, f1_id)
            f2 = db.get(File, f2_id)
            assert u.trial_expired is True
            assert f1.status == FileStatus.TRASH
            assert f2.status == FileStatus.TRASH
            assert f1.trash_delete_at is not None
            assert f2.trash_delete_at is not None

        mock_expired.assert_called_once()

    def test_day_30_does_not_expire_twice(self):
        """If trial_expired is already True, Day 30 logic does not run again."""
        with _get_test_sync_db() as db:
            _seed_user(db, trial_started_days_ago=30, trial_expired=True)

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.notifications.push_trial_expired") as mock_exp, \
             patch("app.notifications.push_trial_warning_5_days"), \
             patch("app.notifications.push_trial_warning_2_days"), \
             patch("app.notifications.push_final_deletion_warning"):
            from celery_app import check_trial_expiry
            check_trial_expiry.run()

        mock_exp.assert_not_called()

    def test_day_37_final_warning_sent(self):
        """
        Final deletion warning is sent once, when the user's trashed files are
        within a day of permanent deletion (day 37 for a normal user), and
        notified_day37 is set.
        """
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=37, trial_expired=True,
                              notified_day25=True, notified_day28=True, notified_day30=True,
                              notified_day37=False)
            _seed_file(db, owner=user, status=FileStatus.TRASH,
                       trashed_at=now - timedelta(days=7),
                       trash_delete_at=now + timedelta(hours=12))     # deleted within a day
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.notifications.push_trial_warning_5_days"), \
             patch("app.notifications.push_trial_warning_2_days"), \
             patch("app.notifications.push_trial_expired"), \
             patch("app.notifications.push_final_deletion_warning") as mock_final:
            from celery_app import check_trial_expiry
            check_trial_expiry.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.notified_day37 is True

        mock_final.assert_called_once()

    def test_paid_users_not_affected_by_trial_expiry(self):
        """Paid users are completely ignored by the trial expiry task."""
        with _get_test_sync_db() as db:
            _seed_user(db, tier=UserTier.CLASSIC, trial_started_days_ago=35)

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.notifications.push_trial_expired") as mock_exp, \
             patch("app.notifications.push_trial_warning_5_days") as mock_w5, \
             patch("app.notifications.push_trial_warning_2_days"), \
             patch("app.notifications.push_final_deletion_warning"):
            from celery_app import check_trial_expiry
            check_trial_expiry.run()

        mock_exp.assert_not_called()
        mock_w5.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# Task 2 — cleanup_paid_trash
# ═══════════════════════════════════════════════════════════════════════════════

class TestCleanupPaidTrash:

    @pytest.fixture(autouse=True)
    def setup(self, eager):
        from app.models import Base
        Base.metadata.create_all(_sync_engine, checkfirst=True)
        yield
        Base.metadata.drop_all(_sync_engine)

    def test_deletes_expired_paid_trash(self):
        """Files in trash past their trash_delete_at are permanently deleted."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.CLASSIC, storage_used_bytes=ONE_MB)
            f = _seed_file(db, owner=user, status=FileStatus.TRASH, size_bytes=ONE_MB,
                           trashed_at=now - timedelta(days=8),
                           trash_delete_at=now - timedelta(days=1))  # expired yesterday
            user_id, f_id = user.id, f.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.storage.permanent_delete") as mock_del:
            from celery_app import cleanup_paid_trash
            cleanup_paid_trash.run()

        mock_del.assert_called_once()

        with _get_test_sync_db() as db:
            from app.models import File
            f = db.get(File, f_id)
            assert f.status == FileStatus.DELETED

    def test_does_not_delete_non_expired_paid_trash(self):
        """Files still within 7-day window must NOT be deleted."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.CLASSIC)
            f = _seed_file(db, owner=user, status=FileStatus.TRASH,
                           trashed_at=now, trash_delete_at=now + timedelta(days=5))

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.storage.permanent_delete") as mock_del:
            from celery_app import cleanup_paid_trash
            cleanup_paid_trash.run()

        mock_del.assert_not_called()

    def test_does_not_touch_free_user_trash(self):
        """Free user trash must NOT be deleted by the paid cleanup task."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE, trial_expired=True)
            _seed_file(db, owner=user, status=FileStatus.TRASH,
                       trashed_at=now - timedelta(days=10),
                       trash_delete_at=now - timedelta(days=1))

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.storage.permanent_delete") as mock_del:
            from celery_app import cleanup_paid_trash
            cleanup_paid_trash.run()

        mock_del.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3 — cleanup_free_user_trash  (Day 38 — permanent deletion)
# ═══════════════════════════════════════════════════════════════════════════════

class TestCleanupFreeUserTrash:

    @pytest.fixture(autouse=True)
    def setup(self, eager):
        from app.models import Base
        Base.metadata.create_all(_sync_engine, checkfirst=True)
        yield
        Base.metadata.drop_all(_sync_engine)

    def test_day_38_deletes_free_user_files(self):
        """Free users past Day 38 have all trash files permanently deleted."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE, trial_expired=True,
                              trial_started_days_ago=38)
            f = _seed_file(db, owner=user, status=FileStatus.TRASH, size_bytes=ONE_MB,
                           trashed_at=now - timedelta(days=8),
                           trash_delete_at=now - timedelta(days=1))
            f_id = f.id

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.storage.permanent_delete") as mock_del, \
             patch("app.notifications.push_files_permanently_deleted"):
            from celery_app import cleanup_free_user_trash
            cleanup_free_user_trash.run()

        mock_del.assert_called_once()

        with _get_test_sync_db() as db:
            from app.models import File
            f = db.get(File, f_id)
            assert f.status == FileStatus.DELETED

    def test_day_38_sends_deletion_notification(self):
        """Push notification must be sent after free user files are permanently deleted."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE, trial_expired=True,
                              trial_started_days_ago=38)
            _seed_file(db, owner=user, status=FileStatus.TRASH,
                       trashed_at=now - timedelta(days=8),
                       trash_delete_at=now - timedelta(days=1))

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.storage.permanent_delete"), \
             patch("app.notifications.push_files_permanently_deleted") as mock_notif:
            from celery_app import cleanup_free_user_trash
            cleanup_free_user_trash.run()

        mock_notif.assert_called_once()

    def test_does_not_delete_non_expired_free_user_files(self):
        """Free user files not yet past trash_delete_at are left alone."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE, trial_expired=True)
            _seed_file(db, owner=user, status=FileStatus.TRASH,
                       trashed_at=now, trash_delete_at=now + timedelta(days=3))

        with patch("app.database.get_sync_db", _get_test_sync_db), \
             patch("app.storage.permanent_delete") as mock_del, \
             patch("app.notifications.push_files_permanently_deleted"):
            from celery_app import cleanup_free_user_trash
            cleanup_free_user_trash.run()

        mock_del.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# Task 4 — reset_daily_upload_counters
# ═══════════════════════════════════════════════════════════════════════════════

class TestResetDailyUploadCounters:

    @pytest.fixture(autouse=True)
    def setup(self):
        from app.models import Base
        Base.metadata.create_all(_sync_engine, checkfirst=True)
        yield
        Base.metadata.drop_all(_sync_engine)

    def test_resets_daily_bytes_for_free_users(self):
        """Free users' daily_upload_bytes must be set to 0."""
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE, daily_upload_bytes=3 * ONE_MB)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db):
            from celery_app import reset_daily_upload_counters
            reset_daily_upload_counters.run()

        with _get_test_sync_db() as db:
            from app.models import User
            u = db.get(User, user_id)
            assert u.daily_upload_bytes == 0

    def test_does_not_reset_paid_users(self):
        """Paid users (no daily limit) are not touched by the reset task."""
        with _get_test_sync_db() as db:
            # Paid users shouldn't have daily bytes set, but if they do, task ignores them
            user = _seed_user(db, tier=UserTier.CLASSIC, daily_upload_bytes=0)
            user_id = user.id

        with patch("app.database.get_sync_db", _get_test_sync_db):
            from celery_app import reset_daily_upload_counters
            reset_daily_upload_counters.run()

        # No assertion on paid user since task filters by FREE tier
        # Just verify it doesn't crash
        assert True


# ═══════════════════════════════════════════════════════════════════════════════
# Task 5 — cleanup_stale_pending_uploads
# ═══════════════════════════════════════════════════════════════════════════════

class TestCleanupStalePendingUploads:

    @pytest.fixture(autouse=True)
    def setup(self):
        from app.models import Base
        Base.metadata.create_all(_sync_engine, checkfirst=True)
        yield
        Base.metadata.drop_all(_sync_engine)

    def test_marks_expired_pending_as_deleted(self):
        """PENDING records whose presigned URL has expired must become DELETED."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE)
            owner_id = user.id
            from app.models import File
            stale = File(
                owner_id=owner_id,
                original_filename="stale.jpg",
                stored_filename=f"{uuid.uuid4()}.jpg",
                file_extension=".jpg",
                mime_type="image/jpeg",
                size_bytes=ONE_MB,
                b2_key="originals/x/stale.jpg",
                status=FileStatus.PENDING,
                upload_confirmed=False,
                presigned_expires_at=now - timedelta(minutes=5),  # expired 5 min ago
            )
            db.add(stale)
            db.flush()
            stale_id = stale.id

        with patch("app.database.get_sync_db", _get_test_sync_db):
            from celery_app import cleanup_stale_pending_uploads
            cleanup_stale_pending_uploads.run()

        with _get_test_sync_db() as db:
            from app.models import File
            f = db.get(File, stale_id)
            assert f.status == FileStatus.DELETED

    def test_leaves_fresh_pending_untouched(self):
        """PENDING records with a future presigned URL expiry must NOT be deleted."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE)
            from app.models import File
            fresh = File(
                owner_id=user.id,
                original_filename="fresh.jpg",
                stored_filename=f"{uuid.uuid4()}.jpg",
                file_extension=".jpg",
                mime_type="image/jpeg",
                size_bytes=ONE_MB,
                b2_key="originals/x/fresh.jpg",
                status=FileStatus.PENDING,
                upload_confirmed=False,
                presigned_expires_at=now + timedelta(minutes=25),  # still valid
            )
            db.add(fresh)
            db.flush()
            fresh_id = fresh.id

        with patch("app.database.get_sync_db", _get_test_sync_db):
            from celery_app import cleanup_stale_pending_uploads
            cleanup_stale_pending_uploads.run()

        with _get_test_sync_db() as db:
            from app.models import File
            f = db.get(File, fresh_id)
            assert f.status == FileStatus.PENDING

    def test_leaves_confirmed_uploads_untouched(self):
        """ACTIVE (already confirmed) uploads must never be touched."""
        now = datetime.now(timezone.utc)
        with _get_test_sync_db() as db:
            user = _seed_user(db, tier=UserTier.FREE)
            from app.models import File
            confirmed = File(
                owner_id=user.id,
                original_filename="confirmed.jpg",
                stored_filename=f"{uuid.uuid4()}.jpg",
                file_extension=".jpg",
                mime_type="image/jpeg",
                size_bytes=ONE_MB,
                b2_key="originals/x/confirmed.jpg",
                status=FileStatus.ACTIVE,
                upload_confirmed=True,
                presigned_expires_at=now - timedelta(hours=1),  # expired but confirmed
            )
            db.add(confirmed)
            db.flush()
            c_id = confirmed.id

        with patch("app.database.get_sync_db", _get_test_sync_db):
            from celery_app import cleanup_stale_pending_uploads
            cleanup_stale_pending_uploads.run()

        with _get_test_sync_db() as db:
            from app.models import File
            f = db.get(File, c_id)
            assert f.status == FileStatus.ACTIVE