"""
tests/test_subscription_and_paid_trash_rebuild.py
──────────────────────────────────────────────────
Tests for the rebuilt subscription-expiry and paid-trash jobs (planner + one
small task per user — same design as the trial jobs).

The most important rule, because this job touches paying customers:
    A Google Play error or outage must NEVER downgrade anyone.
A user is only downgraded when Google explicitly says the subscription is not
active, and never if they changed plan while we were waiting for Google.
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from conftest import ONE_MB
from app.models import Base, File, FileStatus, User, UserStatus, UserTier
from test_celery_tasks import _seed_user, _seed_file, _get_test_sync_db, _sync_engine, eager
from test_payments import _seed_paid_user, _play_active, _play_expired, FAKE_TOKEN

NOW = lambda: datetime.now(timezone.utc)


class Boom(BaseException):
    """Simulates the worker process being killed (not an ordinary Exception)."""


@pytest.fixture(autouse=True)
def tables(eager):
    Base.metadata.create_all(_sync_engine, checkfirst=True)
    yield
    Base.metadata.drop_all(_sync_engine)


@contextmanager
def env(play=None, perm=None):
    with ExitStack() as st:
        st.enter_context(patch("app.database.get_sync_db", _get_test_sync_db))
        yield SimpleNamespace(
            play=st.enter_context(patch("app.play.verify_subscription",
                                        side_effect=play or (lambda token, product: _play_active()))),
            sub_push=st.enter_context(patch("app.notifications.push_subscription_expired")),
            deleted_push=st.enter_context(patch("app.notifications.push_files_permanently_deleted")),
            perm=st.enter_context(patch("app.storage.permanent_delete", side_effect=perm)),
        )


def _user(uid):
    with _get_test_sync_db() as db:
        return db.get(User, uid)


def _statuses(uid):
    with _get_test_sync_db() as db:
        from sqlalchemy import select
        return sorted(f.status.value for f in db.scalars(select(File).where(File.owner_id == uid)))


# ═══════════════════════════════════════════════════════════════════════════════
# Subscription expiry — the planner
# ═══════════════════════════════════════════════════════════════════════════════
class TestSubscriptionPlanner:
    def test_queues_only_users_whose_cached_expiry_has_passed(self):
        from celery_app import check_subscription_expiry
        with _get_test_sync_db() as db:
            due_a   = _seed_paid_user(db, tier=UserTier.PREMIUM).id
            due_b   = _seed_paid_user(db, tier=UserTier.WEEKLY, play_product_id="plan_weekly").id
            _seed_paid_user(db, subscription_expires_at=NOW() + timedelta(days=10))     # still valid
            _seed_paid_user(db, purchase_token=None, play_product_id=None)              # no token
            _seed_paid_user(db, status=UserStatus.SUSPENDED)                            # suspended
            _seed_free = _seed_user(db, trial_expired=True)                              # free tier

        with env(), patch("celery_app.process_subscription_user.delay") as delay:
            n = check_subscription_expiry.run()

        assert {c.args[0] for c in delay.call_args_list} == {str(due_a), str(due_b)}
        assert n == 2

    def test_is_bounded_and_continues_from_where_it_stopped(self):
        from celery_app import check_subscription_expiry
        with _get_test_sync_db() as db:
            for _ in range(5):
                _seed_paid_user(db)

        queued: list[str] = []
        with env(), patch("celery_app._PLANNER_CAP", 2), \
             patch("celery_app.process_subscription_user.delay", side_effect=lambda u: queued.append(u)), \
             patch("celery_app.check_subscription_expiry.apply_async") as cont:
            check_subscription_expiry.run()
            assert len(queued) == 2
            after = cont.call_args.kwargs["kwargs"]["after_id"]
            assert after == queued[-1]
            check_subscription_expiry.run(after_id=after)
            check_subscription_expiry.run(after_id=cont.call_args.kwargs["kwargs"]["after_id"])

        assert len(queued) == 5 and len(set(queued)) == 5


# ═══════════════════════════════════════════════════════════════════════════════
# Subscription expiry — the per-user task (money safety)
# ═══════════════════════════════════════════════════════════════════════════════
class TestSubscriptionUserTask:
    def test_google_error_never_downgrades_anyone(self):
        from celery_app import _process_subscription_user
        with _get_test_sync_db() as db:
            uid = _seed_paid_user(db, tier=UserTier.PREMIUM, purchase_token="tok-1").id

        def outage(token, product):
            raise TimeoutError("Google Play API timeout")

        with env(play=outage) as m:
            with pytest.raises(TimeoutError):               # visible as a failure, not swallowed
                _process_subscription_user(uid)

        u = _user(uid)
        assert u.tier == UserTier.PREMIUM                    # still a paying customer
        assert u.purchase_token == "tok-1" and u.play_product_id is not None
        assert u.trial_expired is False
        m.sub_push.assert_not_called()

    def test_google_outage_for_everyone_downgrades_nobody(self):
        from celery_app import celery_app as app, check_subscription_expiry
        with _get_test_sync_db() as db:
            ids = [_seed_paid_user(db, tier=UserTier.CLASSIC).id for _ in range(4)]

        app.conf.task_eager_propagates = False              # like a real worker: failures are recorded
        def outage(token, product):
            raise ConnectionError("Google down")

        with env(play=outage) as m:
            check_subscription_expiry.run()

        assert all(_user(i).tier == UserTier.CLASSIC for i in ids)
        m.sub_push.assert_not_called()

    def test_user_who_bought_a_new_plan_while_we_waited_is_not_downgraded(self):
        from celery_app import _process_subscription_user
        with _get_test_sync_db() as db:
            uid = _seed_paid_user(db, tier=UserTier.CLASSIC, purchase_token="old-token",
                                  play_product_id="plan_classic_monthly").id
        new_expiry = NOW() + timedelta(days=30)

        def google_says_old_plan_ended_but_user_just_repurchased(token, product):
            with _get_test_sync_db() as s:                   # verify-purchase ran meanwhile
                u = s.get(User, uid)
                u.tier, u.purchase_token = UserTier.PREMIUM, "new-token"
                u.play_product_id, u.subscription_expires_at = "plan_premium_monthly", new_expiry
            return _play_expired()                           # the OLD token really has expired

        with env(play=google_says_old_plan_ended_but_user_just_repurchased) as m:
            result = _process_subscription_user(uid)

        assert result.get("skipped")
        u = _user(uid)
        assert u.tier == UserTier.PREMIUM and u.purchase_token == "new-token"   # new plan intact
        m.sub_push.assert_not_called()

    def test_expired_downgrades_once_and_pushes_once(self):
        from celery_app import check_subscription_expiry
        with _get_test_sync_db() as db:
            uid = _seed_paid_user(db, tier=UserTier.WEEKLY, play_product_id="plan_weekly").id

        with env(play=lambda t, p: _play_expired()) as m:
            check_subscription_expiry.run()
            check_subscription_expiry.run()                 # next night: nothing left to do
            check_subscription_expiry.run()

        u = _user(uid)
        assert u.tier == UserTier.FREE and u.trial_expired is True
        assert u.purchase_token is None and u.subscription_expires_at is None
        assert m.play.call_count == 1                        # Google asked once
        assert m.sub_push.call_count == 1                    # user told once

    def test_downgrade_survives_a_failed_push(self):
        from celery_app import _process_subscription_user
        with _get_test_sync_db() as db:
            uid = _seed_paid_user(db).id

        with env(play=lambda t, p: _play_expired()) as m:
            m.sub_push.side_effect = RuntimeError("FCM down")
            _process_subscription_user(uid)

        assert _user(uid).tier == UserTier.FREE               # saved before the push was attempted

    def test_renewal_updates_expiry_without_a_push(self):
        from celery_app import _process_subscription_user
        new_expiry = NOW() + timedelta(days=7)
        with _get_test_sync_db() as db:
            uid = _seed_paid_user(db, tier=UserTier.WEEKLY, play_product_id="plan_weekly").id

        with env(play=lambda t, p: _play_active(expiry=new_expiry)) as m:
            result = _process_subscription_user(uid)

        assert result.get("renewed")
        u = _user(uid)
        assert u.tier == UserTier.WEEKLY
        m.sub_push.assert_not_called()

    def test_skips_without_calling_google_when_nothing_to_do(self):
        from celery_app import _process_subscription_user
        with _get_test_sync_db() as db:
            free_id  = _seed_user(db, trial_expired=True).id
            valid_id = _seed_paid_user(db, subscription_expires_at=NOW() + timedelta(days=5)).id

        with env() as m:
            assert _process_subscription_user(free_id).get("skipped")
            assert _process_subscription_user(valid_id).get("skipped")      # renewed meanwhile
            assert _process_subscription_user(__import__("uuid").uuid4()).get("skipped")   # gone
        m.play.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# Paid-user trash cleanup (Task 2)
# ═══════════════════════════════════════════════════════════════════════════════
def _paid_user_with_due_trash(db, n_files=3, size=ONE_MB, tier=UserTier.CLASSIC):
    now = NOW()
    user = _seed_user(db, tier=tier, storage_used_bytes=n_files * size)
    files = [_seed_file(db, owner=user, status=FileStatus.TRASH, size_bytes=size,
                        trashed_at=now - timedelta(days=8), trash_delete_at=now - timedelta(hours=1))
             for _ in range(n_files)]
    return user, files


class TestPaidTrashCleanup:
    def test_planner_picks_only_paid_users_with_due_files(self):
        from celery_app import cleanup_paid_trash
        now = NOW()
        with _get_test_sync_db() as db:
            due, _ = _paid_user_with_due_trash(db, 1)
            not_due = _seed_user(db, tier=UserTier.PREMIUM)
            _seed_file(db, owner=not_due, status=FileStatus.TRASH, trash_delete_at=now + timedelta(days=3))
            free = _seed_user(db, tier=UserTier.FREE, trial_expired=True)
            _seed_file(db, owner=free, status=FileStatus.TRASH, trash_delete_at=now - timedelta(days=2))
            due_id = due.id

        with env(), patch("celery_app.delete_paid_user_trash.delay") as delay:
            cleanup_paid_trash.run()

        assert [c.args[0] for c in delay.call_args_list] == [str(due_id)]

    def test_deletes_due_files_updates_storage_and_sends_no_push(self):
        from celery_app import cleanup_paid_trash
        now = NOW()
        with _get_test_sync_db() as db:
            user, files = _paid_user_with_due_trash(db, 3)
            keep = _seed_file(db, owner=user, status=FileStatus.TRASH, size_bytes=ONE_MB,
                              trash_delete_at=now + timedelta(days=4))
            uid, keep_id = user.id, keep.id

        with env() as m:
            cleanup_paid_trash.run()

        assert m.perm.call_count == 3
        assert _statuses(uid) == ["deleted", "deleted", "deleted", "trash"]      # the not-yet-due one stays
        with _get_test_sync_db() as db:
            assert db.get(File, keep_id).status == FileStatus.TRASH
        m.deleted_push.assert_not_called()                  # paid users were never sent this push

    def test_crash_between_files_is_resumable(self):
        from celery_app import _delete_paid_user_trash
        with _get_test_sync_db() as db:
            user, _ = _paid_user_with_due_trash(db, 3)
            uid = user.id

        calls = {"n": 0}
        def delete_then_die(key):
            calls["n"] += 1
            if calls["n"] == 2:
                raise Boom()

        with env(perm=delete_then_die):
            with pytest.raises(Boom):
                _delete_paid_user_trash(uid)
            assert _statuses(uid) == ["deleted", "trash", "trash"]
            assert _user(uid).storage_used_bytes == 2 * ONE_MB       # only the finished file counted

        with env():
            _delete_paid_user_trash(uid)
        assert _statuses(uid) == ["deleted"] * 3
        assert _user(uid).storage_used_bytes == 0

    def test_one_failed_delete_does_not_block_the_others(self):
        from celery_app import _delete_paid_user_trash
        with _get_test_sync_db() as db:
            user, files = _paid_user_with_due_trash(db, 3)
            uid, bad = user.id, files[0].b2_key

        def delete(key):
            if key == bad:
                raise RuntimeError("B2 unavailable")

        with env(perm=delete):
            _delete_paid_user_trash(uid)
        assert _statuses(uid) == ["deleted", "deleted", "trash"]

    def test_out_of_time_continues_in_a_fresh_task(self):
        from celery_app import _delete_paid_user_trash
        with _get_test_sync_db() as db:
            user, _ = _paid_user_with_due_trash(db, 2)
            uid = user.id

        spy = MagicMock()
        with env():
            first = _delete_paid_user_trash(uid, budget_s=-1, continue_cb=spy)
            assert first["state"] == "out_of_time"
            spy.assert_called_once()
            assert _delete_paid_user_trash(uid)["state"] == "done"
        assert _statuses(uid) == ["deleted"] * 2

    def test_never_deletes_a_free_users_files_and_free_job_never_a_paid_users(self):
        from celery_app import _delete_free_user_trash, _delete_paid_user_trash
        with _get_test_sync_db() as db:
            paid, _ = _paid_user_with_due_trash(db, 2)
            free = _seed_user(db, tier=UserTier.FREE, trial_expired=True)
            now = NOW()
            for _ in range(2):
                _seed_file(db, owner=free, status=FileStatus.TRASH, trash_delete_at=now - timedelta(hours=1))
            paid_id, free_id = paid.id, free.id

        with env() as m:
            assert _delete_paid_user_trash(free_id).get("skipped")       # wrong job for a free user
            assert _delete_free_user_trash(paid_id).get("skipped")       # wrong job for a paid user
        m.perm.assert_not_called()
        assert _statuses(paid_id) == ["trash", "trash"] and _statuses(free_id) == ["trash", "trash"]


def test_new_per_user_tasks_are_registered_but_not_scheduled():
    from celery_app import celery_app
    scheduled = {e["task"] for e in celery_app.conf.beat_schedule.values()}
    for name in ("process_subscription_user", "delete_paid_user_trash"):
        assert f"celery_app.{name}" in celery_app.tasks
        assert f"celery_app.{name}" not in scheduled
