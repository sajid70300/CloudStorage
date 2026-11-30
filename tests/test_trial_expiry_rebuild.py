"""
tests/test_trial_expiry_rebuild.py
───────────────────────────────────
Tests for the rebuilt trial-expiry and free-trash jobs (planner + one small
task per user). They target the failure modes of the old single-task design,
which exceeded the 300 s hard limit, was killed before committing, and left
files moved in Backblaze but not recorded in the database:

  • a crash halfway through must leave the DB consistent and be resumable
  • a push is never sent twice, even if the work is interrupted and re-run
  • a failed copy / failed delete of one file never blocks the others
  • a task that runs out of time continues in a fresh task
  • a user who upgrades mid-run is left alone
  • lapsed SUBSCRIBERS are never touched (same as before)
  • the planner is cheap, selective and bounded

Everything is mocked: no real Backblaze, Firebase or Redis is contacted.
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from conftest import ONE_MB
from app.models import Base, File, FileStatus, User, UserStatus, UserTier
from test_celery_tasks import (          # shared sync-DB helpers (same in-memory engine)
    _seed_user, _seed_file, _get_test_sync_db, _sync_engine, eager,
)

NOW = lambda: datetime.now(timezone.utc)


class Boom(BaseException):
    """Simulates the worker process being killed (not an ordinary Exception)."""


@pytest.fixture(autouse=True)
def tables(eager):
    Base.metadata.create_all(_sync_engine, checkfirst=True)
    yield
    Base.metadata.drop_all(_sync_engine)


@contextmanager
def env(copy=None, delete_original=None, permanent_delete=None):
    """Patch the DB, pushes and Backblaze for one scenario; yields the mocks."""
    with ExitStack() as st:
        st.enter_context(patch("app.database.get_sync_db", _get_test_sync_db))
        yield SimpleNamespace(
            w5=st.enter_context(patch("app.notifications.push_trial_warning_5_days")),
            w2=st.enter_context(patch("app.notifications.push_trial_warning_2_days")),
            expired=st.enter_context(patch("app.notifications.push_trial_expired")),
            final=st.enter_context(patch("app.notifications.push_final_deletion_warning")),
            deleted=st.enter_context(patch("app.notifications.push_files_permanently_deleted")),
            copy=st.enter_context(patch(
                "app.storage.copy_to_trash",
                side_effect=copy or (lambda uid, name: f"trash/{uid}/{name}"))),
            delete_orig=st.enter_context(patch("app.storage.delete_original", side_effect=delete_original)),
            perm_delete=st.enter_context(patch("app.storage.permanent_delete", side_effect=permanent_delete)),
        )


def _statuses(user_id):
    with _get_test_sync_db() as db:
        from sqlalchemy import select
        return [f.status for f in db.scalars(select(File).where(File.owner_id == user_id))]


def _user(user_id):
    with _get_test_sync_db() as db:
        return db.get(User, user_id)


# ═══════════════════════════════════════════════════════════════════════════════
# Trial expiry — behaviour of the per-user task
# ═══════════════════════════════════════════════════════════════════════════════
class TestCatchUpUsers:
    """Users already far past day 30 (the 1,054 users the old job never reached)."""

    def test_catch_up_user_gets_only_the_expired_notice(self):
        from celery_app import _aware, check_trial_expiry
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=60)           # no flags set at all
            for _ in range(3):
                _seed_file(db, owner=user)
            uid = user.id

        before = NOW()
        with env() as m:
            check_trial_expiry.run()

        # one clear message — not four contradictory ones
        m.expired.assert_called_once()
        m.w5.assert_not_called(); m.w2.assert_not_called(); m.final.assert_not_called()

        u = _user(uid)
        assert u.trial_expired and u.notified_day25 and u.notified_day28 and u.notified_day30
        assert _statuses(uid) == [FileStatus.TRASH] * 3

        with _get_test_sync_db() as db:
            from sqlalchemy import select
            for f in db.scalars(select(File).where(File.owner_id == uid)):
                assert f.b2_key.startswith("trash/")
                # deletion is 8 days from NOW (when it was trashed), not from signup
                delta = _aware(f.trash_delete_at) - (before + timedelta(days=8))
                assert abs(delta.total_seconds()) < 120

    def test_running_again_changes_nothing(self):
        from celery_app import check_trial_expiry
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=45)
            _seed_file(db, owner=user); _seed_file(db, owner=user)

        with env() as m:
            check_trial_expiry.run()
            check_trial_expiry.run()
            check_trial_expiry.run()

        assert m.expired.call_count == 1                  # never twice
        assert m.copy.call_count == 2                     # each file moved once
        assert m.final.call_count == 0

    def test_stale_5_day_warning_is_not_sent_on_day_29(self):
        from celery_app import check_trial_expiry
        with _get_test_sync_db() as db:
            _seed_user(db, trial_started_days_ago=29)     # missed day 25 and 28

        with env() as m:
            check_trial_expiry.run()

        m.w5.assert_not_called()                          # "expires in 5 days" would be wrong
        m.w2.assert_called_once()                         # "expires in 2 days" is still right


class TestCrashSafety:
    def test_crash_midway_leaves_db_consistent_and_resumes_without_repeating(self):
        from celery_app import _process_trial_user
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=40)
            for _ in range(3):
                _seed_file(db, owner=user)
            uid = user.id

        calls = {"n": 0}
        def copy_then_die(user_id, name):
            calls["n"] += 1
            if calls["n"] == 2:
                raise Boom()                              # worker killed on the 2nd file
            return f"trash/{user_id}/{name}"

        with env(copy=copy_then_die) as m:
            with pytest.raises(Boom):
                _process_trial_user(uid)

            # exactly the finished file is recorded; the rest are untouched and still valid
            assert sorted(s.value for s in _statuses(uid)) == ["active", "active", "trash"]
            assert _user(uid).trial_expired is True       # saved before the file work
            assert m.expired.call_count == 1
            assert m.delete_orig.call_count == 1          # only the finished file lost its original

        with env() as m2:                                 # the job runs again later
            _process_trial_user(uid)
            assert _statuses(uid) == [FileStatus.TRASH] * 3
            m2.expired.assert_not_called()                # no second "Trial Expired" push
            assert m2.copy.call_count == 2                # only the 2 remaining files are moved

    def test_one_failed_copy_does_not_block_other_files(self):
        from celery_app import _process_trial_user
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=40)
            bad = _seed_file(db, owner=user); _seed_file(db, owner=user); _seed_file(db, owner=user)
            uid, bad_id, bad_name = user.id, bad.id, bad.stored_filename

        def copy(user_id, name):
            if name == bad_name:
                raise RuntimeError("B2 unavailable")
            return f"trash/{user_id}/{name}"

        with env(copy=copy):
            _process_trial_user(uid)

        with _get_test_sync_db() as db:
            assert db.get(File, bad_id).status == FileStatus.ACTIVE      # untouched, still openable
        assert sorted(s.value for s in _statuses(uid)) == ["active", "trash", "trash"]

    def test_failed_original_delete_never_breaks_the_file(self):
        """The DB is committed before the original is deleted: worst case is a duplicate."""
        from celery_app import _process_trial_user
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=40)
            f = _seed_file(db, owner=user)
            uid, fid = user.id, f.id

        with env(delete_original=RuntimeError("delete failed")):
            _process_trial_user(uid)

        with _get_test_sync_db() as db:
            f = db.get(File, fid)
            assert f.status == FileStatus.TRASH and f.b2_key.startswith("trash/")

    def test_push_failure_does_not_stop_the_file_work(self):
        from celery_app import _process_trial_user
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=40)
            _seed_file(db, owner=user)
            uid = user.id

        with env() as m:
            m.expired.side_effect = RuntimeError("FCM down")
            _process_trial_user(uid)

        assert _statuses(uid) == [FileStatus.TRASH]
        assert _user(uid).trial_expired is True


class TestTimeBudgetAndUpgrade:
    def test_out_of_time_continues_in_a_fresh_task(self):
        from celery_app import _process_trial_user
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=40)
            for _ in range(3):
                _seed_file(db, owner=user)
            uid = user.id

        spy = MagicMock()
        with env():
            first = _process_trial_user(uid, budget_s=-1, continue_cb=spy)   # budget already spent
            assert first["state"] == "out_of_time"
            spy.assert_called_once()                       # a continuation was queued
            assert _statuses(uid) == [FileStatus.ACTIVE] * 3

            second = _process_trial_user(uid)              # the continuation, with a fresh budget
            assert second["state"] == "done"
            assert _statuses(uid) == [FileStatus.TRASH] * 3

    def test_user_who_upgrades_midway_is_left_alone(self):
        from celery_app import _process_trial_user
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=40)
            for _ in range(3):
                _seed_file(db, owner=user)
            uid = user.id

        def copy_then_upgrade(user_id, name):
            with _get_test_sync_db() as s:                 # the user buys a plan in the meantime
                s.get(User, user_id).tier = UserTier.CLASSIC
            return f"trash/{user_id}/{name}"

        with env(copy=copy_then_upgrade) as m:
            result = _process_trial_user(uid)

        assert result["state"] == "aborted"
        assert m.copy.call_count == 1                      # stopped after the first file
        assert sorted(s.value for s in _statuses(uid)) == ["active", "active", "trash"]

    def test_lapsed_subscriber_is_never_touched(self):
        """A past subscriber (upgraded_at set) keeps their files, as before."""
        from celery_app import check_trial_expiry
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=90, trial_expired=True)
            user.upgraded_at = NOW() - timedelta(days=40)
            _seed_file(db, owner=user); _seed_file(db, owner=user)
            uid = user.id

        with env() as m:
            check_trial_expiry.run()

        m.copy.assert_not_called(); m.expired.assert_not_called()
        assert _statuses(uid) == [FileStatus.ACTIVE] * 2

    def test_interrupted_expiry_is_finished_by_the_next_run(self):
        """Expired, never paid, but files still ACTIVE (an earlier run was cut short)."""
        from celery_app import check_trial_expiry
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=40, trial_expired=True,
                              notified_day25=True, notified_day28=True, notified_day30=True)
            _seed_file(db, owner=user); _seed_file(db, owner=user)
            uid = user.id

        with env() as m:
            check_trial_expiry.run()

        assert _statuses(uid) == [FileStatus.TRASH] * 2
        m.expired.assert_not_called()                     # already told once


class TestFinalWarning:
    def test_a_file_the_user_deleted_earlier_does_not_trigger_the_warning_early(self):
        """
        A free user deleted a file themselves a few days before expiry (7-day trash),
        so it is due much sooner than the files the expiry job trashes (8 days).
        'Your files will be deleted tomorrow' must wait for the BULK, not fire on the
        same night as 'Trial Expired'.
        """
        from celery_app import check_trial_expiry
        now = NOW()
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=60, trial_expired=True,
                              notified_day25=True, notified_day28=True, notified_day30=True)
            _seed_file(db, owner=user, status=FileStatus.TRASH, trashed_at=now - timedelta(days=6),
                       trash_delete_at=now + timedelta(hours=10))       # their own, due tomorrow
            _seed_file(db, owner=user, status=FileStatus.TRASH, trashed_at=now,
                       trash_delete_at=now + timedelta(days=8))          # expiry trash, due in 8 days
            uid = user.id

        with env() as m:
            check_trial_expiry.run()

        m.final.assert_not_called()
        assert _user(uid).notified_day37 is False

    def test_sent_once_a_day_before_deletion_not_earlier(self):
        from celery_app import check_trial_expiry
        now = NOW()
        with _get_test_sync_db() as db:
            soon  = _seed_user(db, trial_started_days_ago=60, trial_expired=True,
                               notified_day25=True, notified_day28=True, notified_day30=True)
            _seed_file(db, owner=soon, status=FileStatus.TRASH, trashed_at=now,
                       trash_delete_at=now + timedelta(hours=10))
            later = _seed_user(db, trial_started_days_ago=60, trial_expired=True,
                               notified_day25=True, notified_day28=True, notified_day30=True)
            _seed_file(db, owner=later, status=FileStatus.TRASH, trashed_at=now,
                       trash_delete_at=now + timedelta(days=5))
            soon_id, later_id = soon.id, later.id

        with env() as m:
            check_trial_expiry.run()
            check_trial_expiry.run()                      # a second run must not repeat it

        assert m.final.call_count == 1
        assert _user(soon_id).notified_day37 is True
        assert _user(later_id).notified_day37 is False


# ═══════════════════════════════════════════════════════════════════════════════
# Trial expiry — the planner
# ═══════════════════════════════════════════════════════════════════════════════
class TestPlanner:
    def _seed_mixed(self):
        with _get_test_sync_db() as db:
            ids = {
                "in_trial_day10":   _seed_user(db, trial_started_days_ago=10).id,
                "warn_day26":       _seed_user(db, trial_started_days_ago=26).id,
                "day27_half_done":  _seed_user(db, trial_started_days_ago=27, notified_day25=True).id,
                "day29_all_done":   _seed_user(db, trial_started_days_ago=29, notified_day25=True,
                                               notified_day28=True).id,
                "overdue_day31":    _seed_user(db, trial_started_days_ago=31).id,
                "paid_day40":       _seed_user(db, tier=UserTier.CLASSIC, trial_started_days_ago=40).id,
                "suspended_day40":  _seed_user(db, status=UserStatus.SUSPENDED, trial_started_days_ago=40).id,
            }
        return ids

    def test_queues_only_users_that_need_work(self):
        from celery_app import check_trial_expiry
        ids = self._seed_mixed()
        with env(), patch("celery_app.process_trial_user.delay") as delay:
            n = check_trial_expiry.run()

        queued = {c.args[0] for c in delay.call_args_list}
        assert queued == {str(ids[k]) for k in ("warn_day26", "day27_half_done", "overdue_day31")}
        assert n == 3

    def test_is_bounded_and_continues_from_where_it_stopped(self):
        from celery_app import check_trial_expiry
        with _get_test_sync_db() as db:
            for _ in range(5):
                _seed_user(db, trial_started_days_ago=40)

        queued: list[str] = []
        with env(), patch("celery_app._PLANNER_CAP", 2), \
             patch("celery_app.process_trial_user.delay", side_effect=lambda uid: queued.append(uid)), \
             patch("celery_app.check_trial_expiry.apply_async") as cont:
            check_trial_expiry.run()
            assert len(queued) == 2
            cont.assert_called_once()
            after = cont.call_args.kwargs["kwargs"]["after_id"]
            assert after == queued[-1]

            check_trial_expiry.run(after_id=after)
            after2 = cont.call_args.kwargs["kwargs"]["after_id"]
            check_trial_expiry.run(after_id=after2)

        assert len(queued) == 5 and len(set(queued)) == 5          # all covered, none twice

    def test_dry_run_reports_and_changes_nothing(self):
        from celery_app import check_trial_expiry
        with _get_test_sync_db() as db:
            a = _seed_user(db, trial_started_days_ago=60)
            b = _seed_user(db, trial_started_days_ago=35)
            for _ in range(3):
                _seed_file(db, owner=a, size_bytes=ONE_MB)
            _seed_file(db, owner=b, size_bytes=2 * ONE_MB)
            _seed_user(db, trial_started_days_ago=26)                # a 5-day warning
            _seed_user(db, trial_started_days_ago=29)                # a 2-day warning
            _seed_user(db, trial_started_days_ago=5)                 # nothing

        with env() as m:
            report = check_trial_expiry.run(dry_run=True)

        assert report["would_expire_users"] == 2
        assert report["would_trash_files"] == 4
        assert report["would_send_5_day_warning"] == 1
        assert report["would_send_2_day_warning"] == 1
        assert report["total_candidates"] == 4
        m.copy.assert_not_called(); m.expired.assert_not_called(); m.w5.assert_not_called()

        with _get_test_sync_db() as db:
            from sqlalchemy import select
            assert all(f.status == FileStatus.ACTIVE for f in db.scalars(select(File)))


# ═══════════════════════════════════════════════════════════════════════════════
# Free-user trash deletion (Task 3)
# ═══════════════════════════════════════════════════════════════════════════════
def _expired_user_with_due_trash(db, n_files=3, size=ONE_MB):
    now = NOW()
    user = _seed_user(db, trial_started_days_ago=60, trial_expired=True,
                      storage_used_bytes=n_files * size)
    files = [_seed_file(db, owner=user, status=FileStatus.TRASH, size_bytes=size,
                        trashed_at=now - timedelta(days=9), trash_delete_at=now - timedelta(hours=1))
             for _ in range(n_files)]
    return user, files


def _normal_free_user_with_due_trash(db, n_files=2, size=ONE_MB):
    """A free user whose trial is still running and who deleted files themselves
    (7-day trash) — NOT the trial-expiry trash."""
    now = NOW()
    user = _seed_user(db, trial_started_days_ago=10, storage_used_bytes=n_files * size)
    files = [_seed_file(db, owner=user, status=FileStatus.TRASH, size_bytes=size,
                        trashed_at=now - timedelta(days=8), trash_delete_at=now - timedelta(hours=1))
             for _ in range(n_files)]
    return user, files


class TestFreeTrashDeletion:
    def test_planner_picks_free_users_with_due_files_whether_or_not_trial_expired(self):
        from celery_app import cleanup_free_user_trash
        now = NOW()
        with _get_test_sync_db() as db:
            expired, _ = _expired_user_with_due_trash(db, 1)
            normal, _ = _normal_free_user_with_due_trash(db, 1)
            not_due = _seed_user(db, trial_started_days_ago=60, trial_expired=True)
            _seed_file(db, owner=not_due, status=FileStatus.TRASH, trash_delete_at=now + timedelta(days=3))
            not_due2 = _seed_user(db, trial_started_days_ago=5)
            _seed_file(db, owner=not_due2, status=FileStatus.TRASH, trash_delete_at=now + timedelta(days=3))
            paid = _seed_user(db, tier=UserTier.CLASSIC, trial_expired=True)
            _seed_file(db, owner=paid, status=FileStatus.TRASH, trash_delete_at=now - timedelta(days=1))
            wanted = {str(expired.id), str(normal.id)}

        with env(), patch("celery_app.delete_free_user_trash.delay") as delay:
            cleanup_free_user_trash.run()

        assert {c.args[0] for c in delay.call_args_list} == wanted

    def test_a_normal_free_users_deleted_files_are_removed_after_7_days_without_the_trial_message(self):
        """
        A free user who deleted files themselves (trial still running) has them
        permanently removed when due, and is NOT sent 'your free trial data has been
        permanently deleted' — that message is only true for the trial-expiry trash.
        """
        from celery_app import cleanup_free_user_trash
        with _get_test_sync_db() as db:
            user, files = _normal_free_user_with_due_trash(db, 2)
            uid = user.id

        with env() as m:
            cleanup_free_user_trash.run()

        assert _statuses(uid) == [FileStatus.DELETED] * 2
        assert _user(uid).storage_used_bytes == 0           # quota freed only now
        assert m.perm_delete.call_count == 2
        m.deleted.assert_not_called()                       # no misleading trial message

    def test_expired_trial_users_are_still_told_once(self):
        from celery_app import cleanup_free_user_trash
        with _get_test_sync_db() as db:
            user, _ = _expired_user_with_due_trash(db, 2)

        with env() as m:
            cleanup_free_user_trash.run()
        assert m.deleted.call_count == 1

    def test_files_not_yet_due_are_kept_for_a_normal_free_user(self):
        from celery_app import cleanup_free_user_trash
        now = NOW()
        with _get_test_sync_db() as db:
            user = _seed_user(db, trial_started_days_ago=5)
            _seed_file(db, owner=user, status=FileStatus.TRASH, trashed_at=now,
                       trash_delete_at=now + timedelta(days=3))
            uid = user.id

        with env() as m:
            cleanup_free_user_trash.run()
        m.perm_delete.assert_not_called()
        assert _statuses(uid) == [FileStatus.TRASH]

    def test_deletes_everything_due_updates_storage_and_notifies_once(self):
        from celery_app import cleanup_free_user_trash
        with _get_test_sync_db() as db:
            user, files = _expired_user_with_due_trash(db, 3)
            uid = user.id

        with env() as m:
            cleanup_free_user_trash.run()

        assert m.perm_delete.call_count == 3
        assert _statuses(uid) == [FileStatus.DELETED] * 3
        assert _user(uid).storage_used_bytes == 0
        assert m.deleted.call_count == 1                   # one message per user, not per file

    def test_crash_between_files_is_resumable_and_pushes_only_at_the_end(self):
        from celery_app import _delete_free_user_trash
        with _get_test_sync_db() as db:
            user, _ = _expired_user_with_due_trash(db, 3)
            uid = user.id

        calls = {"n": 0}
        def delete_then_die(key):
            calls["n"] += 1
            if calls["n"] == 2:
                raise Boom()

        with env(permanent_delete=delete_then_die) as m:
            with pytest.raises(Boom):
                _delete_free_user_trash(uid)
            assert sorted(s.value for s in _statuses(uid)) == ["deleted", "trash", "trash"]
            assert _user(uid).storage_used_bytes == 2 * ONE_MB      # only the finished file counted
            m.deleted.assert_not_called()                           # not told yet

        with env() as m2:
            _delete_free_user_trash(uid)
            assert _statuses(uid) == [FileStatus.DELETED] * 3
            assert _user(uid).storage_used_bytes == 0
            assert m2.deleted.call_count == 1

    def test_one_failed_delete_does_not_block_the_others(self):
        from celery_app import _delete_free_user_trash
        with _get_test_sync_db() as db:
            user, files = _expired_user_with_due_trash(db, 3)
            uid, bad_key = user.id, files[0].b2_key

        def delete(key):
            if key == bad_key:
                raise RuntimeError("B2 unavailable")

        with env(permanent_delete=delete):
            _delete_free_user_trash(uid)

        assert sorted(s.value for s in _statuses(uid)) == ["deleted", "deleted", "trash"]

    def test_out_of_time_continues_in_a_fresh_task(self):
        from celery_app import _delete_free_user_trash
        with _get_test_sync_db() as db:
            user, _ = _expired_user_with_due_trash(db, 2)
            uid = user.id

        spy = MagicMock()
        with env():
            first = _delete_free_user_trash(uid, budget_s=-1, continue_cb=spy)
            assert first["state"] == "out_of_time"
            spy.assert_called_once()
            second = _delete_free_user_trash(uid)
            assert second["state"] == "done"
        assert _statuses(uid) == [FileStatus.DELETED] * 2


# ═══════════════════════════════════════════════════════════════════════════════
# Storage helpers
# ═══════════════════════════════════════════════════════════════════════════════
def test_two_phase_storage_helpers_use_the_right_keys():
    from app import storage
    uid = uuid.uuid4()
    client = MagicMock()
    with patch("app.storage.get_b2_client", return_value=client):
        key = storage.copy_to_trash(uid, "f.jpg")
        storage.delete_original(uid, "f.jpg")

    assert key == f"trash/{uid}/f.jpg"
    client.copy_object.assert_called_once()
    assert client.copy_object.call_args.kwargs["CopySource"]["Key"] == f"originals/{uid}/f.jpg"
    assert client.copy_object.call_args.kwargs["Key"] == f"trash/{uid}/f.jpg"
    client.delete_object.assert_called_once()
    assert client.delete_object.call_args.kwargs["Key"] == f"originals/{uid}/f.jpg"   # original only
    # the copy happens first, the delete second
    assert [c[0] for c in client.method_calls] == ["copy_object", "delete_object"]


def test_new_per_user_tasks_are_registered_but_not_scheduled():
    from celery_app import celery_app
    assert "celery_app.process_trial_user" in celery_app.tasks
    assert "celery_app.delete_free_user_trash" in celery_app.tasks
    scheduled = {e["task"] for e in celery_app.conf.beat_schedule.values()}
    assert "celery_app.process_trial_user" not in scheduled      # only ever queued by a planner
    assert "celery_app.delete_free_user_trash" not in scheduled
