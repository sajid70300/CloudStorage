"""
app/job_health.py
──────────────────
Makes a silently broken background job visible within minutes instead of months.

Two independent signals:

  1. JOB HEARTBEATS — every Celery task records its success / failure in Redis
     (signal handlers in celery_app.py call record()). A scheduled job whose last
     success is too old, or whose latest run failed, is reported.

  2. INVARIANTS — every 10 minutes the `system_health_check` task counts things
     that must never pile up: free users past their trial still marked active,
     subscriptions long past their expiry, files overdue for deletion, ... These
     catch a problem whatever its cause (a crashed worker, a bug, a time limit).
     The trial-expiry failure would have shown up as
     `overdue_trial_users = 874` within the first day.

evaluate() turns both into one verdict. It is read by:
  • GET /health/jobs            — for an external uptime monitor (503 when degraded)
  • GET /api/v1/admin/system-health — the detailed view shown in the admin dashboard

Storage is Redis, which is already part of the stack. Nothing here may ever
break a real job: record() swallows its own errors, and an unreachable Redis is
reported by the endpoints as "degraded".
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.config import settings

logger = logging.getLogger(__name__)

JOBS_KEY       = "jobhealth:jobs"          # hash: task name -> json {last_success, last_failure, ...}
FIRST_SEEN_KEY = "jobhealth:first_seen"    # hash: task name -> iso time we first expected it
INVARIANTS_KEY = "jobhealth:invariants"    # string: json {computed_at, items}
ACTIVITY_KEY   = "jobhealth:last_activity" # string: when ANY task last succeeded (worker is alive)

HEARTBEAT_TASK = "celery_app.system_health_check"   # runs every 10 minutes; proves worker + scheduler

# Hours without a success after which a SCHEDULED job is reported as stale:
# its schedule period plus slack. The per-user tasks (process_trial_user, ...)
# are not listed here — they only run when a planner queues them.
EXPECTED_MAX_AGE_HOURS: dict[str, float] = {
    "celery_app.system_health_check":            0.5,    # every 10 minutes
    "celery_app.cleanup_stale_pending_uploads":  6,      # hourly (generous: a big overnight batch can delay it)
    "celery_app.reset_daily_upload_counters":    26,     # daily
    "celery_app.check_subscription_expiry":      26,
    "celery_app.check_trial_expiry":             26,
    "celery_app.cleanup_paid_trash":             26,
    "celery_app.cleanup_free_user_trash":        26,
}

SLACK_DAYS   = 2        # how overdue something must be before it counts as a problem
_COUNT_CAP   = 1001     # counting stops here, so a check stays cheap at any table size
_FAILURE_WINDOW_HOURS = 48          # a scheduled job's latest failure counts for this long

# Per-user tasks (process_subscription_user, ...) run thousands of times, so "did
# the latest run fail" would flap at random. Instead each task keeps a rolling
# 24 h tally and is flagged only when failures are both frequent and a real share.
_WINDOW          = timedelta(hours=24)
_TASK_FAIL_MIN   = 5            # at least this many failures in the window ...
_TASK_FAIL_RATIO = 0.2          # ... and at least this share of all runs

# name -> (allowed count, plain-English meaning). A count above the allowance is a problem.
INVARIANTS: dict[str, tuple[int, str]] = {
    "overdue_trial_users":      (5,   "Free users past their trial (+2 days) still marked active"),
    "unfinished_expired_users": (5,   "Expired free users who still have active files that were never moved to trash"),
    "overdue_subscriptions":    (5,   "Paid users whose subscription expired more than 2 days ago but were not re-checked"),
    "overdue_trash_files":      (25,  "Trashed files more than 2 days past their deletion date"),
    "stale_pending_uploads":    (100, "Pending uploads more than 2 days past their expiry"),
}


# ═══════════════════════════════════════════════════════════════════════════════
# Storage (Redis) — replaceable in tests
# ═══════════════════════════════════════════════════════════════════════════════
_store_override = None
_client = None


def set_store(store) -> None:
    """Tests: use an in-memory store instead of Redis. Pass None to restore."""
    global _store_override
    _store_override = store


def get_store():
    global _client
    if _store_override is not None:
        return _store_override
    if _client is None:
        import redis
        _client = redis.Redis.from_url(
            settings.REDIS_URL, decode_responses=True,
            socket_connect_timeout=2, socket_timeout=2,
        )
    return _client


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# ═══════════════════════════════════════════════════════════════════════════════
# Writing (called from the worker)
# ═══════════════════════════════════════════════════════════════════════════════
def record(task_name: str, outcome: str, detail: str = "", *, now: Optional[datetime] = None) -> None:
    """Record that `task_name` finished ('success') or failed ('failure').
    Never raises — a monitoring problem must not break a real job."""
    if not settings.JOB_HEALTH_ENABLED or not task_name:
        return
    try:
        store = get_store()
        raw = store.hget(JOBS_KEY, task_name)
        rec = json.loads(raw) if raw else {}
        when = now or _utcnow()
        ts = when.isoformat()

        # rolling 24 h tally (used for per-user tasks)
        started = _parse(rec.get("win_start"))
        if started is None or when - started > _WINDOW:
            rec["win_start"], rec["win_ok"], rec["win_fail"] = ts, 0, 0

        if outcome == "success":
            rec["last_success"] = ts
            rec["win_ok"] = rec.get("win_ok", 0) + 1
            store.set(ACTIVITY_KEY, ts)         # proof the worker is alive, even while busy
        else:
            rec["last_failure"] = ts
            rec["last_failure_detail"] = (detail or "")[:300]
            rec["win_fail"] = rec.get("win_fail", 0) + 1
        store.hset(JOBS_KEY, task_name, json.dumps(rec))
    except Exception as exc:
        logger.warning(f"[health] could not record {outcome} for {task_name}: {exc}")


def ensure_baselines(store, now: datetime) -> None:
    """Remember when we first expected each scheduled job, so a job that has
    NEVER succeeded is still reported once it is overdue (set only once)."""
    for name in EXPECTED_MAX_AGE_HOURS:
        store.hsetnx(FIRST_SEEN_KEY, name, now.isoformat())


def save_invariants(items: dict, now: datetime) -> None:
    if not settings.JOB_HEALTH_ENABLED:
        return
    store = get_store()
    ensure_baselines(store, now)
    store.set(INVARIANTS_KEY, json.dumps({"computed_at": now.isoformat(), "items": items}))


# ═══════════════════════════════════════════════════════════════════════════════
# Invariants (counts, bounded)
# ═══════════════════════════════════════════════════════════════════════════════
def _capped_count(db, id_stmt) -> int:
    from sqlalchemy import func, select
    return db.scalar(select(func.count()).select_from(id_stmt.limit(_COUNT_CAP).subquery())) or 0


def compute_invariants(db, now: Optional[datetime] = None) -> dict:
    """Count each invariant (read-only, each count capped at 1,001 rows)."""
    from sqlalchemy import exists, select
    from app.models import File, FileStatus, User, UserStatus, UserTier

    now = now or _utcnow()
    overdue = now - timedelta(days=SLACK_DAYS)
    overdue_trial = now - timedelta(days=settings.FREE_TRIAL_DAYS + SLACK_DAYS)
    free_active = (User.tier == UserTier.FREE, User.status == UserStatus.ACTIVE)

    stmts = {
        "overdue_trial_users": select(User.id).where(
            *free_active, User.trial_expired == False,                       # noqa: E712
            User.trial_started_at.is_not(None), User.trial_started_at < overdue_trial),
        "unfinished_expired_users": select(User.id).where(
            *free_active, User.trial_expired == True, User.upgraded_at.is_(None),   # noqa: E712
            User.trial_started_at < overdue_trial,
            exists().where(File.owner_id == User.id, File.status == FileStatus.ACTIVE)),
        "overdue_subscriptions": select(User.id).where(
            User.tier != UserTier.FREE, User.status == UserStatus.ACTIVE,
            User.purchase_token.is_not(None), User.subscription_expires_at < overdue),
        "overdue_trash_files": select(File.id).where(
            File.status == FileStatus.TRASH, File.trash_delete_at < overdue),
        "stale_pending_uploads": select(File.id).where(
            File.status == FileStatus.PENDING, File.presigned_expires_at < overdue),
    }

    out = {}
    for name, stmt in stmts.items():
        limit, description = INVARIANTS[name]
        count = _capped_count(db, stmt)
        out[name] = {"count": count, "capped": count >= _COUNT_CAP, "limit": limit,
                     "description": description}
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# Evaluation (pure function — easy to test)
# ═══════════════════════════════════════════════════════════════════════════════
def _short(task_name: str) -> str:
    return task_name.split(".")[-1]


def evaluate(jobs: dict, first_seen: dict, invariants: Optional[dict], now: datetime,
             last_activity: Optional[str] = None) -> dict:
    problems: list[dict] = []
    job_rows: list[dict] = []
    activity = _parse(last_activity)

    for name, max_h in EXPECTED_MAX_AGE_HOURS.items():
        rec = jobs.get(name) or {}
        last_ok  = _parse(rec.get("last_success"))
        last_bad = _parse(rec.get("last_failure"))
        if name == HEARTBEAT_TASK and activity and (last_ok is None or activity > last_ok):
            # The heartbeat shares one queue with everything else, so during a big
            # overnight batch it can wait in line. Any task succeeding recently is
            # just as good proof that the worker and scheduler are alive.
            last_ok = activity
        basis    = last_ok or _parse(first_seen.get(name))
        age_h    = round((now - basis).total_seconds() / 3600, 2) if basis else None

        state = "unknown" if basis is None else "ok"
        if age_h is not None and age_h > max_h:
            state = "stale"
            problems.append({"code": f"job_stale:{_short(name)}", "message": (
                f"{_short(name)} has not succeeded for {age_h:.1f} h (allowed {max_h:g} h)"
                if last_ok else
                f"{_short(name)} has never succeeded (expected within {max_h:g} h)")})
        if (last_bad and (last_ok is None or last_bad > last_ok)
                and (now - last_bad) < timedelta(hours=_FAILURE_WINDOW_HOURS)):
            state = "failing"
            problems.append({"code": f"job_failing:{_short(name)}", "message": (
                f"{_short(name)} failed on its latest run: {rec.get('last_failure_detail') or 'no detail'}")})

        job_rows.append({
            "name": name, "state": state, "max_age_hours": max_h, "age_hours": age_h,
            "last_success": rec.get("last_success"), "last_failure": rec.get("last_failure"),
            "last_failure_detail": rec.get("last_failure_detail"),
        })

    # Per-user / other tasks: flag when failures are frequent AND a real share of runs
    # in the last 24 h (one user's permanent error must not raise the alarm — the
    # overdue_* invariants catch that if it piles up).
    for name, rec in sorted(jobs.items()):
        if name in EXPECTED_MAX_AGE_HOURS:
            continue
        last_bad = _parse(rec.get("last_failure"))
        fails, oks = rec.get("win_fail", 0), rec.get("win_ok", 0)
        total = fails + oks
        if (last_bad and (now - last_bad) < _WINDOW
                and fails >= _TASK_FAIL_MIN and fails >= _TASK_FAIL_RATIO * total):
            problems.append({"code": f"task_failing:{_short(name)}", "message": (
                f"{_short(name)}: {fails} of {total} runs failed in the last 24 h "
                f"(latest: {rec.get('last_failure_detail') or 'no detail'})")})

    inv_rows, computed_at = [], None
    if invariants:
        computed_at = invariants.get("computed_at")
        done = _parse(computed_at)
        if done and (now - done) > timedelta(hours=1):
            problems.append({"code": "invariants_stale",
                             "message": "Health counts have not been refreshed for over an hour"})
        for name, item in (invariants.get("items") or {}).items():
            ok = item["count"] <= item["limit"]
            if not ok:
                shown = f"{item['count']}+" if item.get("capped") else str(item["count"])
                problems.append({"code": f"invariant:{name}", "message": (
                    f"{item['description']}: {shown} (allowed {item['limit']})")})
            inv_rows.append({"name": name, "description": item["description"], "count": item["count"],
                             "limit": item["limit"], "capped": bool(item.get("capped")), "ok": ok})

    return {
        "status": "degraded" if problems else "ok",
        "checked_at": now.isoformat(),
        "problems": problems,
        "jobs": job_rows,
        "invariants": inv_rows,
        "invariants_computed_at": computed_at,
    }


def load_state(store) -> tuple[dict, dict, Optional[dict]]:
    def _json(v):
        try:
            return json.loads(v)
        except (TypeError, ValueError):
            return {}
    jobs = {k: _json(v) for k, v in (store.hgetall(JOBS_KEY) or {}).items()}
    first_seen = dict(store.hgetall(FIRST_SEEN_KEY) or {})
    raw = store.get(INVARIANTS_KEY)
    return jobs, first_seen, (_json(raw) if raw else None)


def snapshot(now: Optional[datetime] = None) -> dict:
    """Current verdict. Raises if Redis is unreachable (callers report 'degraded')."""
    now = now or _utcnow()
    store = get_store()
    ensure_baselines(store, now)
    jobs, first_seen, invariants = load_state(store)
    return evaluate(jobs, first_seen, invariants, now, store.get(ACTIVITY_KEY))
