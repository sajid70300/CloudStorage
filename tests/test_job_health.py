"""
tests/test_job_health.py
─────────────────────────
Tests for the background-job alerting (app/job_health.py, the system_health_check
task, GET /health/jobs and the admin health endpoint).

The key test is test_replay_of_the_trial_expiry_incident: with the exact state
production was in (874+ free users far past their trial, still active), the
health verdict must be "degraded". That state went unnoticed for weeks.

An in-memory store replaces Redis; nothing real is contacted.
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import logging
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from conftest import _admin_auth_headers, client  # noqa: F401  (client is a fixture)
from app import job_health
from app.config import settings
from app.models import Base, File, FileStatus, User, UserStatus, UserTier
from test_celery_tasks import _seed_user, _seed_file, _get_test_sync_db, _sync_engine

NOW = lambda: datetime.now(timezone.utc)
H = lambda hours: timedelta(hours=hours)


class FakeStore:
    """The few Redis commands job_health uses, in memory."""
    def __init__(self):
        self.h, self.s = {}, {}
        self.fail = False

    def _check(self):
        if self.fail:
            raise ConnectionError("redis down")

    def hget(self, k, f):          self._check(); return self.h.get(k, {}).get(f)
    def hset(self, k, f, v):       self._check(); self.h.setdefault(k, {})[f] = v
    def hgetall(self, k):          self._check(); return dict(self.h.get(k, {}))
    def hsetnx(self, k, f, v):     self._check(); self.h.setdefault(k, {}).setdefault(f, v)
    def get(self, k):              self._check(); return self.s.get(k)
    def set(self, k, v):           self._check(); self.s[k] = v


@pytest.fixture
def store():
    s = FakeStore()
    job_health.set_store(s)
    with patch.object(settings, "JOB_HEALTH_ENABLED", True):
        yield s
    job_health.set_store(None)


@pytest.fixture
def tables():
    Base.metadata.create_all(_sync_engine, checkfirst=True)
    yield
    Base.metadata.drop_all(_sync_engine)


def _all_fresh(store, now):
    """Mark every scheduled job as having just succeeded, with clean invariants."""
    for name in job_health.EXPECTED_MAX_AGE_HOURS:
        job_health.record(name, "success", now=now)
    job_health.save_invariants(
        {n: {"count": 0, "capped": False, "limit": lim, "description": d}
         for n, (lim, d) in job_health.INVARIANTS.items()}, now)


# ═══════════════════════════════════════════════════════════════════════════════
# Recording
# ═══════════════════════════════════════════════════════════════════════════════
def test_record_success_and_failure(store):
    job_health.record("celery_app.x", "success")
    job_health.record("celery_app.x", "failure", "boom " * 200)
    rec = json.loads(store.hget(job_health.JOBS_KEY, "celery_app.x"))
    assert rec["last_success"] and rec["last_failure"]
    assert len(rec["last_failure_detail"]) <= 300                   # bounded


def test_record_does_nothing_when_disabled(store):
    with patch.object(settings, "JOB_HEALTH_ENABLED", False):
        job_health.record("celery_app.x", "success")
    assert store.h == {}


def test_record_never_raises_even_if_redis_is_down(store):
    store.fail = True
    job_health.record("celery_app.x", "success")                    # must not raise


def test_celery_signal_handlers_record_outcomes(store):
    import celery_app as ca
    task = SimpleNamespace(name="celery_app.check_trial_expiry")
    ca._record_task_success(sender=task)
    ca._record_task_failure(sender=task, exception=TimeoutError("Google down"))
    rec = json.loads(store.hget(job_health.JOBS_KEY, "celery_app.check_trial_expiry"))
    assert rec["last_success"] and "TimeoutError: Google down" in rec["last_failure_detail"]
    ca._record_task_success(sender=None)                            # a nameless sender is ignored safely


# ═══════════════════════════════════════════════════════════════════════════════
# Evaluation
# ═══════════════════════════════════════════════════════════════════════════════
def _eval(store, now=None):
    now = now or NOW()
    jobs, first, inv = job_health.load_state(store)
    return job_health.evaluate(jobs, first, inv, now, store.get(job_health.ACTIVITY_KEY))


def test_everything_fresh_is_ok(store):
    now = NOW(); _all_fresh(store, now)
    assert _eval(store, now)["status"] == "ok"


def test_a_job_that_stopped_running_is_reported(store):
    now = NOW(); _all_fresh(store, now)
    result = _eval(store, now + H(30))                               # a day and a half later, nothing ran
    codes = {p["code"] for p in result["problems"]}
    assert "job_stale:check_trial_expiry" in codes
    assert "job_stale:system_health_check" in codes                  # the heartbeat itself: worker/beat down
    assert result["status"] == "degraded"


def test_busy_worker_is_not_mistaken_for_a_dead_one(store):
    """
    Overnight, 1,000+ per-user tasks can keep every worker slot busy for hours, so
    the 10-minute heartbeat waits in the queue. Per-user tasks succeeding is proof
    the worker is alive — no false alarm.
    """
    now = NOW(); _all_fresh(store, now)
    later = now + H(3)                                              # heartbeat starved for 3 hours
    job_health.record("celery_app.process_trial_user", "success", now=later - H(0.05))
    r = _eval(store, later)
    assert "job_stale:system_health_check" not in {p["code"] for p in r["problems"]}


def test_truly_silent_worker_is_still_reported(store):
    now = NOW(); _all_fresh(store, now)
    job_health.record("celery_app.process_trial_user", "success", now=now + H(1))
    # ... and then nothing at all for 3 hours: now it IS a problem
    assert "job_stale:system_health_check" in {p["code"] for p in _eval(store, now + H(4))["problems"]}


def test_a_job_that_never_ran_is_reported_once_overdue(store):
    now = NOW()
    job_health.ensure_baselines(store, now)                          # expected from `now`, never succeeded
    # after 1 hour only the 30-minute heartbeat is overdue — a fresh deploy must not cry wolf
    assert {p["code"] for p in _eval(store, now + H(1))["problems"]} == {"job_stale:system_health_check"}
    late = _eval(store, now + H(27))
    assert any(p["code"] == "job_stale:check_trial_expiry" and "never succeeded" in p["message"]
               for p in late["problems"])


def test_a_failed_latest_run_is_reported_and_cleared_by_a_later_success(store):
    now = NOW(); _all_fresh(store, now)
    job_health.record("celery_app.check_subscription_expiry", "failure", "DB error", now=now + H(1))
    r = _eval(store, now + H(2))
    assert {"job_failing:check_subscription_expiry"} <= {p["code"] for p in r["problems"]}
    job_health.record("celery_app.check_subscription_expiry", "success", now=now + H(3))
    assert "job_failing:check_subscription_expiry" not in {p["code"] for p in _eval(store, now + H(3.5))["problems"]}


class TestPerUserTaskFailures:
    """Per-user tasks run thousands of times: alert on a frequent AND sizeable failure share only."""
    TASK = "celery_app.process_subscription_user"

    def _run(self, store, ok, fail):
        now = NOW(); _all_fresh(store, now)
        for _ in range(ok):
            job_health.record(self.TASK, "success", now=now)
        for _ in range(fail):
            job_health.record(self.TASK, "failure", "Google down", now=now)
        return {p["code"] for p in _eval(store, now)["problems"]}

    def test_a_google_outage_is_reported(self, store):
        assert "task_failing:process_subscription_user" in self._run(store, ok=0, fail=5)

    def test_a_single_failure_is_not_an_alarm(self, store):
        assert self._run(store, ok=0, fail=1) == set()
        assert self._run(FakeStore(), ok=3, fail=4) == set()          # fewer than 5 failures

    def test_a_few_failures_among_many_successes_is_not_an_alarm(self, store):
        assert self._run(store, ok=100, fail=5) == set()               # 4.8 % of runs

    def test_a_sizeable_share_failing_is_reported(self, store):
        assert "task_failing:process_subscription_user" in self._run(store, ok=20, fail=6)

    def test_result_does_not_depend_on_which_run_finished_last(self, store):
        now = NOW(); _all_fresh(store, now)
        for i in range(30):                                            # 10 % failures, in any order
            job_health.record(self.TASK, "failure" if i % 10 == 0 else "success", now=now)
        job_health.record(self.TASK, "failure", "x", now=now)         # latest run happens to be a failure
        assert _eval(store, now)["status"] == "ok"

    def test_old_failures_age_out_of_the_window(self, store):
        now = NOW(); _all_fresh(store, now)
        for _ in range(8):
            job_health.record(self.TASK, "failure", "old", now=now - H(30))
        assert _eval(store, now)["status"] == "ok"


def test_invariant_over_its_allowance_is_reported_with_a_plain_message(store):
    now = NOW(); _all_fresh(store, now)
    job_health.save_invariants({"overdue_trial_users": {
        "count": 874, "capped": False, "limit": 5,
        "description": job_health.INVARIANTS["overdue_trial_users"][1]}}, now)
    r = _eval(store, now)
    assert r["status"] == "degraded"
    assert "invariant:overdue_trial_users" in {p["code"] for p in r["problems"]}
    assert "874" in " ".join(p["message"] for p in r["problems"])


def test_invariant_counts_at_or_under_the_allowance_are_fine(store):
    now = NOW(); _all_fresh(store, now)
    job_health.save_invariants({"overdue_trial_users": {
        "count": 5, "capped": False, "limit": 5, "description": "x"}}, now)
    assert _eval(store, now)["status"] == "ok"


def test_stale_invariants_are_reported(store):
    now = NOW(); _all_fresh(store, now)
    r = _eval(store, now + H(1.5))
    assert "invariants_stale" in {p["code"] for p in r["problems"]}


def test_scheduled_jobs_and_expected_list_stay_in_sync():
    """A job added to the schedule without health coverage (or vice versa) fails here."""
    from celery_app import celery_app
    scheduled = {e["task"] for e in celery_app.conf.beat_schedule.values()}
    assert scheduled == set(job_health.EXPECTED_MAX_AGE_HOURS)


# ═══════════════════════════════════════════════════════════════════════════════
# Invariant counting against the database
# ═══════════════════════════════════════════════════════════════════════════════
class TestInvariants:
    def test_replay_of_the_trial_expiry_incident(self, tables, store):
        """The exact production state: many free users far past day 30, never expired."""
        with _get_test_sync_db() as db:
            for _ in range(40):
                _seed_user(db, trial_started_days_ago=60)                # overdue, still 'active'
            for _ in range(10):
                _seed_user(db, trial_started_days_ago=10)                # genuinely in trial

        with _get_test_sync_db() as db:
            items = job_health.compute_invariants(db)
        now = NOW(); _all_fresh(store, now)
        job_health.save_invariants(items, now)

        result = _eval(store, now)
        assert items["overdue_trial_users"]["count"] == 40
        assert result["status"] == "degraded"
        assert "invariant:overdue_trial_users" in {p["code"] for p in result["problems"]}

    def test_counts_only_what_they_should(self, tables):
        now = NOW()
        with _get_test_sync_db() as db:
            # overdue_trial_users — counted: free, active, not expired, started 40 days ago
            _seed_user(db, trial_started_days_ago=40)
            # not counted: inside the 2-day slack, paid, suspended, already expired, young
            _seed_user(db, trial_started_days_ago=31)
            _seed_user(db, tier=UserTier.CLASSIC, trial_started_days_ago=40)
            _seed_user(db, status=UserStatus.SUSPENDED, trial_started_days_ago=40)
            _seed_user(db, trial_started_days_ago=40, trial_expired=True)
            _seed_user(db, trial_started_days_ago=5)

            # unfinished_expired_users — counted: expired, never paid, active files, past slack
            u = _seed_user(db, trial_started_days_ago=45, trial_expired=True)
            _seed_file(db, owner=u)
            # not counted: past subscriber (upgraded_at set) with files; expired user with no files
            sub = _seed_user(db, trial_started_days_ago=45, trial_expired=True)
            sub.upgraded_at = now - timedelta(days=20)
            _seed_file(db, owner=sub)
            _seed_user(db, trial_started_days_ago=45, trial_expired=True)

            # overdue_subscriptions — counted: paid, active, token, expired 5 days ago
            from test_payments import _seed_paid_user
            _seed_paid_user(db, subscription_expires_at=now - timedelta(days=5))
            _seed_paid_user(db, subscription_expires_at=now - timedelta(hours=5))     # within slack
            _seed_paid_user(db, subscription_expires_at=now - timedelta(days=5), status=UserStatus.SUSPENDED)

            # overdue_trash_files / stale_pending_uploads
            owner = _seed_user(db, tier=UserTier.CLASSIC)
            _seed_file(db, owner=owner, status=FileStatus.TRASH, trash_delete_at=now - timedelta(days=4))
            _seed_file(db, owner=owner, status=FileStatus.TRASH, trash_delete_at=now - timedelta(hours=6))
            _seed_file(db, owner=owner, status=FileStatus.TRASH, trash_delete_at=now + timedelta(days=2))
            pend = _seed_file(db, owner=owner, status=FileStatus.PENDING)
            pend.presigned_expires_at = now - timedelta(days=4)

        with _get_test_sync_db() as db:
            items = job_health.compute_invariants(db, now)

        assert {k: v["count"] for k, v in items.items()} == {
            "overdue_trial_users": 1,
            "unfinished_expired_users": 1,
            "overdue_subscriptions": 1,
            "overdue_trash_files": 1,
            "stale_pending_uploads": 1,
        }
        assert set(items) == set(job_health.INVARIANTS)            # no invariant forgotten

    def test_counting_is_capped_so_it_stays_cheap(self, tables):
        with _get_test_sync_db() as db:
            for _ in range(6):
                _seed_user(db, trial_started_days_ago=60)
        with patch.object(job_health, "_COUNT_CAP", 4), _get_test_sync_db() as db:
            items = job_health.compute_invariants(db)
        assert items["overdue_trial_users"]["count"] == 4 and items["overdue_trial_users"]["capped"] is True

    def test_system_health_check_task_stores_counts_and_logs_violations(self, tables, store, caplog):
        from celery_app import system_health_check
        with _get_test_sync_db() as db:
            for _ in range(8):
                _seed_user(db, trial_started_days_ago=60)

        with patch("app.database.get_sync_db", _get_test_sync_db), caplog.at_level(logging.ERROR):
            counts = system_health_check.run()

        assert counts["overdue_trial_users"] == 8
        saved = json.loads(store.get(job_health.INVARIANTS_KEY))
        assert saved["items"]["overdue_trial_users"]["count"] == 8
        assert any("INVARIANT VIOLATED overdue_trial_users" in r.message for r in caplog.records)


# ═══════════════════════════════════════════════════════════════════════════════
# HTTP endpoints
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_health_jobs_is_200_when_everything_is_fine(client, store):
    _all_fresh(store, NOW())
    resp = await client.get("/health/jobs")
    assert resp.status_code == 200 and resp.json() == {"status": "ok", "problems": []}


@pytest.mark.asyncio
async def test_health_jobs_is_503_with_codes_only_when_degraded(client, store):
    now = NOW(); _all_fresh(store, now)
    job_health.save_invariants({"overdue_trial_users": {
        "count": 874, "capped": False, "limit": 5, "description": "secret-ish detail"}}, now)
    resp = await client.get("/health/jobs")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded" and "invariant:overdue_trial_users" in body["problems"]
    assert "874" not in resp.text and "secret-ish" not in resp.text      # no counts / details leak


@pytest.mark.asyncio
async def test_health_jobs_reports_degraded_when_redis_is_down(client, store):
    store.fail = True
    resp = await client.get("/health/jobs")
    assert resp.status_code == 503 and resp.json()["problems"] == ["health_store_unavailable"]


@pytest.mark.asyncio
async def test_health_jobs_token_is_enforced_when_configured(client, store):
    _all_fresh(store, NOW())
    with patch.object(settings, "HEALTH_CHECK_TOKEN", "s3cret-token"):
        assert (await client.get("/health/jobs")).status_code == 404
        assert (await client.get("/health/jobs?token=wrong")).status_code == 404
        assert (await client.get("/health/jobs?token=s3cret-token")).status_code == 200


@pytest.mark.asyncio
async def test_health_jobs_odd_token_values_are_a_clean_404_not_a_crash(client, store):
    _all_fresh(store, NOW())
    with patch.object(settings, "HEALTH_CHECK_TOKEN", "s3cret-token"):
        for bad in ("%C3%A9%C3%A9", "%FF", "", "s3cret-token%20", "a" * 5000):
            resp = await client.get(f"/health/jobs?token={bad}")
            assert resp.status_code == 404, (bad, resp.status_code)


@pytest.mark.asyncio
async def test_health_jobs_when_tracking_is_switched_off(client):
    with patch.object(settings, "JOB_HEALTH_ENABLED", False):
        resp = await client.get("/health/jobs")
    assert resp.status_code == 200 and resp.json()["status"] == "disabled"


@pytest.mark.asyncio
async def test_existing_health_endpoint_is_unchanged(client):
    resp = await client.get("/health")
    assert resp.status_code == 200 and resp.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_admin_system_health_requires_admin_login(client, store):
    assert (await client.get("/api/v1/admin/system-health")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_admin_system_health_returns_the_detail(client, store):
    now = NOW(); _all_fresh(store, now)
    job_health.save_invariants({"overdue_trial_users": {
        "count": 874, "capped": False, "limit": 5,
        "description": job_health.INVARIANTS["overdue_trial_users"][1]}}, now)

    resp = await client.get("/api/v1/admin/system-health", headers=_admin_auth_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "degraded"
    assert {j["name"] for j in body["jobs"]} == set(job_health.EXPECTED_MAX_AGE_HOURS)
    inv = {i["name"]: i for i in body["invariants"]}
    assert inv["overdue_trial_users"]["count"] == 874 and inv["overdue_trial_users"]["ok"] is False
    assert any("874" in p for p in body["problems"])                       # detail IS shown to admins


@pytest.mark.asyncio
async def test_admin_system_health_degrades_instead_of_erroring_when_redis_is_down(client, store):
    store.fail = True
    resp = await client.get("/api/v1/admin/system-health", headers=_admin_auth_headers())
    assert resp.status_code == 200
    assert resp.json()["status"] == "degraded" and resp.json()["jobs"] == []
