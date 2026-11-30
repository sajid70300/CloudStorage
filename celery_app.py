"""
celery_app.py
──────────────
Celery application + all background jobs.
Uses a synchronous DB session (psycopg2) — Celery workers are not async.

Design rule for every job that touches many users/files: a cheap *planner*
queues one small task per user, and each per-user task commits after every
unit of work and stops after a time budget (continuing in a fresh task). No job
may depend on finishing a whole table inside the 300 s Celery time limit.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from celery import Celery
from celery.schedules import crontab

from app.config import settings

logger = logging.getLogger(__name__)

# ── Celery app ────────────────────────────────────────────────────────────────
celery_app = Celery(
    "cloudstorage",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    task_time_limit=300,
    task_soft_time_limit=240,
    result_expires=86400,
    beat_schedule={
        # ── Trial expiry (rebuilt 2026-11-27; see "Task 1" below) ──────────────
        # The old single-task version exceeded the 300 s hard time limit, was
        # killed before it could commit, and left 3,877 files stranded in B2
        # trash/ (since repaired). It is now a planner plus one small task per
        # user, verified against a real PostgreSQL with thousands of users.
        # NOTE: the first real run expires EVERY user already past day 30.
        # To pause it again, comment this line out (and update the schedule test).
        "check-trial-expiry":           {"task": "celery_app.check_trial_expiry",           "schedule": crontab(hour=2,  minute=0)},
        "cleanup-paid-trash":           {"task": "celery_app.cleanup_paid_trash",           "schedule": crontab(hour=3,  minute=0)},
        "cleanup-free-user-trash":      {"task": "celery_app.cleanup_free_user_trash",      "schedule": crontab(hour=4,  minute=0)},
        "reset-daily-upload-counters":  {"task": "celery_app.reset_daily_upload_counters",  "schedule": crontab(hour=0,  minute=1)},
        "cleanup-stale-pending":        {"task": "celery_app.cleanup_stale_pending_uploads","schedule": crontab(minute=30)},
        "check-subscription-expiry":    {"task": "celery_app.check_subscription_expiry",    "schedule": crontab(hour=1,  minute=0)},
        # Heartbeat + invariant counts (see app/job_health.py). If this stops
        # succeeding, the worker or scheduler is down.
        "system-health-check":          {"task": "celery_app.system_health_check",          "schedule": crontab(minute="*/10")},
    },
)


# ── Error reporting (optional) ────────────────────────────────────────────────
# The API process initialises Sentry in main.py; the worker is a separate
# process, so without this a failing background task would never be reported.
# Does nothing unless SENTRY_DSN is set. Sentry's Celery integration switches on
# automatically and also captures logger.error(...) lines.
if settings.SENTRY_DSN:
    try:
        import sentry_sdk
        sentry_sdk.init(dsn=settings.SENTRY_DSN, environment=settings.APP_ENV, traces_sample_rate=0.0)
        logger.info("Sentry initialised for the Celery worker.")
    except Exception as _exc:                              # never stop the worker over monitoring
        logger.warning(f"Sentry init failed: {_exc}")


# ── Heartbeats: record every task's outcome (see app/job_health.py) ───────────
from celery.signals import task_failure, task_success


@task_success.connect(weak=False)
def _record_task_success(sender=None, **kwargs):
    from app import job_health
    job_health.record(getattr(sender, "name", ""), "success")


@task_failure.connect(weak=False)
def _record_task_failure(sender=None, exception=None, **kwargs):
    from app import job_health
    job_health.record(getattr(sender, "name", ""), "failure", f"{type(exception).__name__}: {exception}")


# ═══════════════════════════════════════════════════════════════════════════════
# Shared helper — keyset-paginated batch iteration
# ═══════════════════════════════════════════════════════════════════════════════
_BATCH_SIZE = 500  # rows processed per DB commit in the batch tasks below


def _iter_in_batches(db, base_stmt, id_column, batch_size: int = _BATCH_SIZE):
    """
    Yields successive lists of ORM rows matching `base_stmt`, in batches of
    `batch_size`, using keyset pagination ordered by `id_column`
    (`WHERE id_column > last_seen_id ... LIMIT batch_size`) instead of one
    `.all()` call that loads every matching row at once.

    Why: the tasks below used to load every matching row into memory in a
    single query, then process them one at a time inside ONE long-lived
    transaction. At a few thousand rows that's fine; at millions of rows
    (users or files) it means unbounded memory growth and a multi-hour
    transaction holding locks the whole time. Keyset pagination bounds
    memory to one batch, and — because each page is selected by
    `id > last_seen_id` rather than by re-running the same WHERE clause —
    every row is visited exactly once regardless of whether earlier rows
    changed state (e.g. trial_expired flipping to True) as a result of
    being processed.

    The caller is responsible for calling db.commit() after finishing work
    on each yielded batch — this function only reads, it never commits.
    """
    last_id = None
    while True:
        stmt = base_stmt if last_id is None else base_stmt.where(id_column > last_id)
        batch = db.scalars(stmt.order_by(id_column).limit(batch_size)).all()
        if not batch:
            return
        yield batch
        last_id = batch[-1].id
        if len(batch) < batch_size:
            return


# ═══════════════════════════════════════════════════════════════════════════════
# Task 1 — Trial expiry  (planner + one small task per user)
#
# WHY IT WAS REBUILT
#   The old version was ONE task that looped over every free user, sent pushes,
#   moved every file in Backblaze, and committed only after each 500-user batch.
#   With >1,000 users it exceeded the 300 s hard time limit, was killed before
#   its first commit, and rolled back its database changes — while the pushes
#   and the Backblaze file moves it had already made could not be rolled back.
#   Files were left in B2 trash/ while the DB still said they were active.
#
# HOW IT WORKS NOW
#   check_trial_expiry   — a cheap PLANNER. It only selects the ids of users
#                          that need something done and queues one small task
#                          per user. Bounded per run (_PLANNER_CAP); if there
#                          are more it re-queues itself from where it stopped.
#   process_trial_user   — does the work for ONE user:
#     * a warning flag is saved BEFORE its push is sent (never sent twice)
#     * stale warnings are skipped (a user already past day 28 is not told
#       "expires in 5 days"); a catch-up user only gets "Trial Expired"
#     * files are moved in two steps — copy to trash, save the DB row, only
#       then delete the original — and each file is committed immediately, so
#       a crash can never leave a DB row pointing at a missing file
#     * it stops after a time budget and continues in a fresh task, so no
#       user, however many files, can run into the time limit
#     * it re-checks the user before every file: if they upgraded meanwhile it
#       stops immediately
#   Everything is resumable and safe to run twice.
#
#   Lapsed SUBSCRIBERS (upgraded_at is set) are never touched by this job —
#   their files are left alone, exactly as before.
# ═══════════════════════════════════════════════════════════════════════════════
import time as _time
import uuid as _uuid

_PLANNER_CAP        = 5000   # max users the planner queues per run before re-queuing itself
_USER_TASK_BUDGET_S = 120    # seconds one per-user task spends on Backblaze work before continuing
_FILE_BATCH         = 50     # files read from the DB at a time inside a per-user task


def _aware(dt):
    """SQLite (tests) returns naive datetimes; Postgres returns aware ones."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _trial_candidate_stmt(now):
    """
    ids of free users that need *something* done tonight. Deliberately cheap
    (ids only, indexed columns) so the planner stays fast at any user count.
    """
    from sqlalchemy import and_, exists, or_, select
    from app.models import File, FileStatus, User, UserStatus, UserTier

    d25 = now - timedelta(days=settings.FREE_TRIAL_WARN_DAY_1)
    d30 = now - timedelta(days=settings.FREE_TRIAL_DAYS)

    active_file = exists().where(File.owner_id == User.id, File.status == FileStatus.ACTIVE)
    due_trash   = exists().where(File.owner_id == User.id, File.status == FileStatus.TRASH,
                                 File.trash_delete_at <= now + timedelta(days=1))

    # (a) still in trial and at/after day 25 and not yet fully handled
    in_trial = and_(
        User.trial_expired == False,                       # noqa: E712
        User.trial_started_at.is_not(None),
        User.trial_started_at <= d25,
        or_(User.trial_started_at <= d30,
            User.notified_day25 == False,                  # noqa: E712
            User.notified_day28 == False),                 # noqa: E712
    )
    # (b) trial already expired (never paid) but some files were never trashed
    #     (a run was interrupted) — finish the job
    expired_unfinished = and_(User.trial_expired == True, User.upgraded_at.is_(None), active_file)   # noqa: E712
    # (c) trial expired, files are within a day of permanent deletion, not yet warned
    final_warning = and_(User.trial_expired == True, User.upgraded_at.is_(None),                      # noqa: E712
                         User.notified_day37 == False, due_trash)                                     # noqa: E712

    return select(User.id).where(
        User.tier == UserTier.FREE,
        User.status == UserStatus.ACTIVE,
        or_(in_trial, expired_unfinished, final_warning),
    )


def trial_expiry_report(db, now=None) -> dict:
    """
    Read-only preview of what check_trial_expiry would do right now.
    Sends nothing, moves nothing. Used by check_trial_expiry(dry_run=True).
    """
    from sqlalchemy import and_, exists, func, select
    from app.models import File, FileStatus, User, UserStatus, UserTier

    now = now or datetime.now(timezone.utc)
    d25 = now - timedelta(days=settings.FREE_TRIAL_WARN_DAY_1)
    d28 = now - timedelta(days=settings.FREE_TRIAL_WARN_DAY_2)
    d30 = now - timedelta(days=settings.FREE_TRIAL_DAYS)

    free_active = and_(User.tier == UserTier.FREE, User.status == UserStatus.ACTIVE)
    in_trial    = and_(free_active, User.trial_expired == False, User.trial_started_at.is_not(None))   # noqa: E712
    to_expire   = and_(in_trial, User.trial_started_at <= d30)

    def n(cond):
        return db.scalar(select(func.count(User.id)).where(cond)) or 0

    files_n, files_bytes = db.execute(
        select(func.count(File.id), func.coalesce(func.sum(File.size_bytes), 0))
        .join(User, File.owner_id == User.id)
        .where(to_expire, File.status == FileStatus.ACTIVE)
    ).one()

    return {
        "now": now.isoformat(),
        "would_expire_users": n(to_expire),
        "would_trash_files": files_n or 0,
        "would_trash_gb": round((files_bytes or 0) / 1024 ** 3, 2),
        "would_send_5_day_warning": n(and_(in_trial, User.trial_started_at <= d25,
                                           User.trial_started_at > d28, User.notified_day25 == False)),   # noqa: E712
        "would_send_2_day_warning": n(and_(in_trial, User.trial_started_at <= d28,
                                           User.trial_started_at > d30, User.notified_day28 == False)),   # noqa: E712
        "expired_users_with_unfinished_files": n(and_(
            free_active, User.trial_expired == True, User.upgraded_at.is_(None),                           # noqa: E712
            exists().where(File.owner_id == User.id, File.status == FileStatus.ACTIVE))),
        "total_candidates": db.scalar(select(func.count()).select_from(_trial_candidate_stmt(now).subquery())) or 0,
    }


@celery_app.task(name="celery_app.check_trial_expiry", bind=True, max_retries=3)
def check_trial_expiry(self, after_id: str | None = None, dry_run: bool = False):
    """PLANNER — queues one process_trial_user task per user that needs work."""
    from app.database import get_sync_db
    from app.models import User

    now = datetime.now(timezone.utc)
    try:
        with get_sync_db() as db:
            if dry_run:
                report = trial_expiry_report(db, now)
                logger.info(f"[trial_expiry] DRY RUN {report}")
                return report

            stmt = _trial_candidate_stmt(now)
            if after_id:
                stmt = stmt.where(User.id > _uuid.UUID(after_id))
            ids = list(db.scalars(stmt.order_by(User.id).limit(_PLANNER_CAP)))

        for uid in ids:                                   # outside the DB session
            process_trial_user.delay(str(uid))

        if len(ids) >= _PLANNER_CAP:                      # more left → continue from the last id
            check_trial_expiry.apply_async(kwargs={"after_id": str(ids[-1])}, countdown=1)

        logger.info(f"[trial_expiry] queued {len(ids)} user task(s)")
        return len(ids)

    except Exception as exc:
        logger.error(f"[trial_expiry] planner failed: {exc}")
        raise self.retry(exc=exc, countdown=300)


@celery_app.task(name="celery_app.process_trial_user", bind=True, max_retries=3,
                 soft_time_limit=240, time_limit=300)
def process_trial_user(self, user_id: str):
    """WORKER — does everything for ONE user. Safe to run again at any time."""
    return _process_trial_user(
        _uuid.UUID(user_id),
        continue_cb=lambda: process_trial_user.apply_async(args=[user_id], countdown=2),
    )


def _process_trial_user(user_id, *, now=None, budget_s: float = _USER_TASK_BUDGET_S, continue_cb=None) -> dict:
    from sqlalchemy import select
    from app.database import get_sync_db
    from app.models import DeviceToken, User, UserStatus, UserTier
    from app import notifications

    now = now or datetime.now(timezone.utc)
    deadline = _time.monotonic() + budget_s
    result = {"pushes": [], "state": "done"}

    with get_sync_db() as db:
        # skip_locked: if another worker is already on this user, leave them to it
        user = db.scalar(select(User).where(User.id == user_id).with_for_update(skip_locked=True))
        if (user is None or user.tier != UserTier.FREE or user.status != UserStatus.ACTIVE
                or user.trial_started_at is None):
            return {"skipped": True}

        days = (now - _aware(user.trial_started_at)).days
        warn1, warn2, trial = (settings.FREE_TRIAL_WARN_DAY_1, settings.FREE_TRIAL_WARN_DAY_2,
                               settings.FREE_TRIAL_DAYS)

        # ── 1. decide what to tell the user, and record it BEFORE sending ─────
        pushes = []
        if not user.trial_expired:
            if days >= warn1 and not user.notified_day25:
                user.notified_day25 = True
                if days < warn2:                           # stale warnings are marked, not sent
                    pushes.append(("trial_warning_5_days", notifications.push_trial_warning_5_days))
            if days >= warn2 and not user.notified_day28:
                user.notified_day28 = True
                if days < trial:
                    pushes.append(("trial_warning_2_days", notifications.push_trial_warning_2_days))
            if days >= trial:
                user.trial_expired  = True                 # blocks new uploads immediately
                user.notified_day30 = True
                pushes.append(("trial_expired", notifications.push_trial_expired))
                logger.info(f"[trial_expiry] expiring user={user.id} (day {days})")
        db.add(user)
        db.commit()                                        # flags are saved → at most one push, ever

        tokens = list(db.scalars(select(DeviceToken.token).where(DeviceToken.user_id == user_id)))
        for name, push in pushes:
            try:
                push(tokens)
                result["pushes"].append(name)
            except Exception as exc:                       # a push failure must never stop the work
                logger.warning(f"[trial_expiry] push {name} failed for user={user.id}: {exc}")

        # ── 2. expired, never-paid users: move their files to trash ───────────
        if user.trial_expired and user.upgraded_at is None:
            result["state"] = _trash_active_files(db, user, now, deadline)

            # ── 3. warn once, a day before permanent deletion ─────────────────
            if result["state"] == "done" and not user.notified_day37:
                from sqlalchemy import func
                from app.models import File, FileStatus
                # MAX, not MIN: a free user may also have a file they deleted themselves
                # a few days before expiry (7-day trash), due much sooner than the rest.
                # Warning "your files will be deleted tomorrow" must wait for the bulk.
                earliest = db.scalar(select(func.max(File.trash_delete_at)).where(
                    File.owner_id == user.id, File.status == FileStatus.TRASH))
                if earliest is not None and now >= _aware(earliest) - timedelta(days=1):
                    user.notified_day37 = True
                    db.add(user)
                    db.commit()
                    try:
                        notifications.push_final_deletion_warning(tokens)
                        result["pushes"].append("final_deletion_warning")
                    except Exception as exc:
                        logger.warning(f"[trial_expiry] final warning failed for user={user.id}: {exc}")

    if result["state"] == "out_of_time" and continue_cb is not None:
        continue_cb()                                      # carry on in a fresh task
    return result


def _trash_active_files(db, user, now, deadline) -> str:
    """
    Move the user's ACTIVE files to trash, one at a time, committing each.
    Returns 'done', 'out_of_time' or 'aborted' (user upgraded meanwhile).
    """
    from sqlalchemy import select
    from app.models import File, FileStatus, UserTier
    from app import storage

    delete_at = now + timedelta(days=settings.FREE_TRASH_DELETE_DAY - settings.FREE_TRIAL_DAYS)
    last_id = None
    while True:
        stmt = select(File).where(File.owner_id == user.id, File.status == FileStatus.ACTIVE)
        if last_id is not None:
            stmt = stmt.where(File.id > last_id)
        batch = list(db.scalars(stmt.order_by(File.id).limit(_FILE_BATCH)))
        if not batch:
            return "done"

        for f in batch:
            if _time.monotonic() > deadline:
                return "out_of_time"
            last_id = f.id

            db.refresh(user)                               # did they upgrade while we were working?
            if user.tier != UserTier.FREE or not user.trial_expired:
                logger.info(f"[trial_expiry] user={user.id} upgraded mid-run — stopping")
                return "aborted"

            try:
                trash_key = storage.copy_to_trash(user.id, f.stored_filename)   # original untouched
            except Exception as exc:
                logger.error(f"[trial_expiry] could not copy file {f.id} to trash: {exc}")
                continue

            f.status          = FileStatus.TRASH
            f.b2_key          = trash_key
            f.trashed_at      = now
            f.trash_delete_at = delete_at
            db.add(f)
            db.commit()                                    # DB now matches B2 for this file

            try:
                storage.delete_original(user.id, f.stored_filename)
            except Exception as exc:                       # leaves a harmless duplicate, never a broken file
                logger.warning(f"[trial_expiry] original of file {f.id} not removed: {exc}")


# ═══════════════════════════════════════════════════════════════════════════════
# Task 2 — Paid trash cleanup  (daily 03:00 UTC)
# Permanently delete paid users' trashed files once they are due (7 days).
#
# Same design as Tasks 1 and 3: a cheap planner queues one small task per
# user; each per-user task commits after EVERY file and stops after a time
# budget (continuing in a fresh task). See _delete_user_trash() below.
# ═══════════════════════════════════════════════════════════════════════════════
def _paid_trash_candidate_stmt(now):
    from sqlalchemy import exists, select
    from app.models import File, FileStatus, User, UserTier

    due = exists().where(File.owner_id == User.id, File.status == FileStatus.TRASH,
                         File.trash_delete_at <= now)
    return select(User.id).where(User.tier != UserTier.FREE, due)


@celery_app.task(name="celery_app.cleanup_paid_trash", bind=True, max_retries=3)
def cleanup_paid_trash(self, after_id: str | None = None):
    """PLANNER — queues one delete_paid_user_trash task per paid user with due files."""
    from app.database import get_sync_db
    from app.models import User

    now = datetime.now(timezone.utc)
    try:
        with get_sync_db() as db:
            stmt = _paid_trash_candidate_stmt(now)
            if after_id:
                stmt = stmt.where(User.id > _uuid.UUID(after_id))
            ids = list(db.scalars(stmt.order_by(User.id).limit(_PLANNER_CAP)))

        for uid in ids:
            delete_paid_user_trash.delay(str(uid))

        if len(ids) >= _PLANNER_CAP:
            cleanup_paid_trash.apply_async(kwargs={"after_id": str(ids[-1])}, countdown=1)

        logger.info(f"[paid_trash] queued {len(ids)} user task(s)")
        return len(ids)

    except Exception as exc:
        logger.error(f"[paid_trash] planner failed: {exc}")
        raise self.retry(exc=exc, countdown=300)


@celery_app.task(name="celery_app.delete_paid_user_trash", bind=True, max_retries=3,
                 soft_time_limit=240, time_limit=300)
def delete_paid_user_trash(self, user_id: str):
    """WORKER — permanently deletes one paid user's due trash. Safe to run again."""
    return _delete_paid_user_trash(
        _uuid.UUID(user_id),
        continue_cb=lambda: delete_paid_user_trash.apply_async(args=[user_id], countdown=2),
    )


def _delete_paid_user_trash(user_id, *, now=None, budget_s: float = _USER_TASK_BUDGET_S, continue_cb=None) -> dict:
    return _delete_user_trash(user_id, free=False, now=now, budget_s=budget_s,
                              continue_cb=continue_cb, tag="paid_trash")


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3 — Free user trash cleanup  (daily 04:00 UTC)
# Permanently delete FREE users' trashed files once they are due. That covers
#   • files a free user deleted themselves (7-day trash), and
#   • the files the trial-expiry job moved to trash (Day 38).
# Only the second group (trial_expired) is sent the "trial data deleted" push.
#
# Same design as Task 1: a cheap planner queues one small task per user, and
# each per-user task commits after EVERY file and stops after a time budget
# (continuing in a fresh task), so it can never hit the time limit however many
# files there are. Deleting an object in B2 is idempotent, so if a task dies
# between the delete and the commit, the next run simply repeats that one file.
# ═══════════════════════════════════════════════════════════════════════════════
def _free_trash_candidate_stmt(now):
    from sqlalchemy import exists, select
    from app.models import File, FileStatus, User, UserTier

    due = exists().where(File.owner_id == User.id, File.status == FileStatus.TRASH,
                         File.trash_delete_at <= now)
    return select(User.id).where(User.tier == UserTier.FREE, due)


@celery_app.task(name="celery_app.cleanup_free_user_trash", bind=True, max_retries=3)
def cleanup_free_user_trash(self, after_id: str | None = None):
    """PLANNER — queues one delete_free_user_trash task per user with due files."""
    from app.database import get_sync_db
    from app.models import User

    now = datetime.now(timezone.utc)
    try:
        with get_sync_db() as db:
            stmt = _free_trash_candidate_stmt(now)
            if after_id:
                stmt = stmt.where(User.id > _uuid.UUID(after_id))
            ids = list(db.scalars(stmt.order_by(User.id).limit(_PLANNER_CAP)))

        for uid in ids:
            delete_free_user_trash.delay(str(uid))

        if len(ids) >= _PLANNER_CAP:
            cleanup_free_user_trash.apply_async(kwargs={"after_id": str(ids[-1])}, countdown=1)

        logger.info(f"[free_trash] queued {len(ids)} user task(s)")
        return len(ids)

    except Exception as exc:
        logger.error(f"[free_trash] planner failed: {exc}")
        raise self.retry(exc=exc, countdown=300)


@celery_app.task(name="celery_app.delete_free_user_trash", bind=True, max_retries=3,
                 soft_time_limit=240, time_limit=300)
def delete_free_user_trash(self, user_id: str):
    """WORKER — permanently deletes one user's due trash. Safe to run again."""
    return _delete_free_user_trash(
        _uuid.UUID(user_id),
        continue_cb=lambda: delete_free_user_trash.apply_async(args=[user_id], countdown=2),
    )


def _delete_free_user_trash(user_id, *, now=None, budget_s: float = _USER_TASK_BUDGET_S, continue_cb=None) -> dict:
    return _delete_user_trash(user_id, free=True, now=now, budget_s=budget_s,
                              continue_cb=continue_cb, tag="free_trash")


def _delete_user_trash(user_id, *, free: bool, now=None, budget_s: float = _USER_TASK_BUDGET_S,
                       continue_cb=None, tag: str = "trash") -> dict:
    """
    Permanently delete one user's trashed files that are due. Shared by the free
    (own 7-day trash + Day-38 expiry trash) and paid (7-day) cleanups.
    One file = one commit; a Backblaze delete
    is idempotent, so if a task dies between the delete and the commit the next
    run just repeats that single file. Stops after `budget_s` and continues in a
    fresh task. Free users are told once, after their whole backlog is done.
    """
    from sqlalchemy import select, update
    from app.database import get_sync_db
    from app.models import DeviceToken, File, FileStatus, User, UserTier
    from app import notifications, storage

    now = now or datetime.now(timezone.utc)
    deadline = _time.monotonic() + budget_s
    deleted, state = 0, "done"

    with get_sync_db() as db:
        user = db.get(User, user_id)
        if user is None:
            return {"skipped": True}
        if free and user.tier != UserTier.FREE:
            return {"skipped": True}
        if not free and user.tier == UserTier.FREE:
            return {"skipped": True}

        last_id = None
        while state == "done":
            stmt = select(File).where(File.owner_id == user_id, File.status == FileStatus.TRASH,
                                      File.trash_delete_at <= now)
            if last_id is not None:
                stmt = stmt.where(File.id > last_id)
            batch = list(db.scalars(stmt.order_by(File.id).limit(_FILE_BATCH)))
            if not batch:
                break

            for f in batch:
                if _time.monotonic() > deadline:
                    state = "out_of_time"
                    break
                last_id = f.id
                try:
                    storage.permanent_delete(f.b2_key)
                except Exception as exc:
                    logger.error(f"[{tag}] failed deleting file {f.id}: {exc}")
                    continue
                db.execute(update(User).where(User.id == f.owner_id)
                           .values(storage_used_bytes=User.storage_used_bytes - f.size_bytes))
                f.status = FileStatus.DELETED
                db.add(f)
                db.commit()                                # one file = one commit
                deleted += 1

        # Expired-trial users are told once, after their whole backlog is done. A free
        # user who simply deleted a file themselves is NOT sent "your trial data has
        # been deleted" — that message is only true for the trial-expiry trash.
        if free and user.trial_expired and state == "done" and deleted:
            tokens = list(db.scalars(select(DeviceToken.token).where(DeviceToken.user_id == user_id)))
            try:
                notifications.push_files_permanently_deleted(tokens)
            except Exception as exc:
                logger.warning(f"[{tag}] push failed for user={user_id}: {exc}")

    if state == "out_of_time" and continue_cb is not None:
        continue_cb()
    logger.info(f"[{tag}] user={user_id} deleted={deleted} state={state}")
    return {"deleted": deleted, "state": state}


# ═══════════════════════════════════════════════════════════════════════════════
# Task 4 — Reset daily upload counters  (daily 00:01 UTC)
# ═══════════════════════════════════════════════════════════════════════════════
@celery_app.task(name="celery_app.reset_daily_upload_counters", bind=True, max_retries=3)
def reset_daily_upload_counters(self):
    from sqlalchemy import update
    from app.database import get_sync_db
    from app.models import User, UserTier

    now = datetime.now(timezone.utc)

    try:
        with get_sync_db() as db:
            result = db.execute(
                update(User)
                .where(User.tier == UserTier.FREE)
                .values(daily_upload_bytes=0, daily_upload_reset_at=now)
            )
            logger.info(f"[daily_reset] Reset upload counters for {result.rowcount} free users")
    except Exception as exc:
        logger.error(f"[daily_reset] Task failed: {exc}")
        raise self.retry(exc=exc, countdown=60)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 5 — Cleanup stale PENDING uploads  (every hour at :30)
# Remove PENDING records where presigned URL expired and upload never happened
# ═══════════════════════════════════════════════════════════════════════════════
@celery_app.task(name="celery_app.cleanup_stale_pending_uploads", bind=True, max_retries=3)
def cleanup_stale_pending_uploads(self):
    from sqlalchemy import select
    from app.database import get_sync_db
    from app.models import File, FileStatus

    now = datetime.now(timezone.utc)

    try:
        with get_sync_db() as db:
            stale = db.scalars(
                select(File).where(
                    File.status == FileStatus.PENDING,
                    File.presigned_expires_at <= now,
                    File.upload_confirmed == False,
                )
            ).all()

            for f in stale:
                f.status = FileStatus.DELETED
                db.add(f)

            logger.info(f"[stale_pending] Cleaned up {len(stale)} stale pending uploads")
    except Exception as exc:
        logger.error(f"[stale_pending] Task failed: {exc}")
        raise self.retry(exc=exc, countdown=120)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 6 — Subscription expiry checker  (daily 01:00 UTC)  — planner + per-user
#
# Logic (unchanged from before):
#   1. Find paid users whose locally-cached subscription_expires_at has passed.
#   2. For each, ask the Google Play Developer API for the real current state.
#   3. Renewed (active / in grace period) → just update subscription_expires_at.
#   4. Genuinely expired / cancelled → downgrade to FREE, clear the purchase
#      token, and send a push.
#
# Why the app is never relied on: the app may be uninstalled, so the backend
# checks Play directly. subscription_expires_at is a local cache so we only call
# Google once it has passed.
#
# HOW IT SCALES (rebuilt 2026-11-27, same design as the trial jobs)
#   The old version was ONE task that called Google once per user in a loop and
#   committed per 500 users. With a few hundred expiries in a day it would exceed
#   the 300 s hard time limit and lose its progress. Now:
#     check_subscription_expiry    — cheap PLANNER: queues one task per due user.
#     process_subscription_user    — handles ONE user:
#         a. short DB read (no lock held while we wait on the network)
#         b. ask Google Play
#         c. new short transaction: re-check the user did not change meanwhile
#            (e.g. bought a new plan while we were waiting), then apply + commit
#         d. push AFTER the commit, so a user is told at most once
#
#   MONEY SAFETY: if Google Play errors or times out the exception is NOT
#   swallowed into a downgrade — the user is left exactly as they were and the
#   next night's run tries again. A user is only ever downgraded when Google
#   explicitly says the subscription is not active.
# ═══════════════════════════════════════════════════════════════════════════════
def _subscription_candidate_stmt(now):
    from sqlalchemy import select
    from app.models import User, UserStatus, UserTier

    return select(User.id).where(
        User.tier != UserTier.FREE,
        User.status == UserStatus.ACTIVE,
        User.purchase_token.is_not(None),
        User.subscription_expires_at <= now,
    )


@celery_app.task(name="celery_app.check_subscription_expiry", bind=True, max_retries=3)
def check_subscription_expiry(self, after_id: str | None = None):
    """PLANNER — queues one process_subscription_user task per user whose cache expired."""
    from app.database import get_sync_db
    from app.models import User

    now = datetime.now(timezone.utc)
    try:
        with get_sync_db() as db:
            stmt = _subscription_candidate_stmt(now)
            if after_id:
                stmt = stmt.where(User.id > _uuid.UUID(after_id))
            ids = list(db.scalars(stmt.order_by(User.id).limit(_PLANNER_CAP)))

        for uid in ids:
            process_subscription_user.delay(str(uid))

        if len(ids) >= _PLANNER_CAP:
            check_subscription_expiry.apply_async(kwargs={"after_id": str(ids[-1])}, countdown=1)

        logger.info(f"[sub_expiry] queued {len(ids)} user task(s)")
        return len(ids)

    except Exception as exc:
        logger.error(f"[sub_expiry] planner failed: {exc}")
        raise self.retry(exc=exc, countdown=300)


@celery_app.task(name="celery_app.process_subscription_user", bind=True,
                 soft_time_limit=120, time_limit=180)
def process_subscription_user(self, user_id: str):
    """WORKER — verifies ONE user with Google Play. Errors propagate (never a downgrade)."""
    return _process_subscription_user(_uuid.UUID(user_id))


def _process_subscription_user(user_id, *, now=None) -> dict:
    from sqlalchemy import select
    from app.database import get_sync_db
    from app.models import DeviceToken, User, UserStatus, UserTier
    from app import notifications, play

    now = now or datetime.now(timezone.utc)

    # a. short read — no DB lock is held while we wait on Google
    with get_sync_db() as db:
        u = db.get(User, user_id)
        if (u is None or u.tier == UserTier.FREE or u.status != UserStatus.ACTIVE
                or not u.purchase_token or u.subscription_expires_at is None
                or _aware(u.subscription_expires_at) > now):
            return {"skipped": True}
        token, product = u.purchase_token, u.play_product_id

    # b. ask Google Play. An exception here propagates: the user is left untouched
    #    and tomorrow's run tries again — an outage must never downgrade anyone.
    info = play.verify_subscription(token, product)

    # c. apply, but only if nothing changed while we were waiting
    with get_sync_db() as db:
        user = db.scalar(select(User).where(User.id == user_id).with_for_update(skip_locked=True))
        if user is None or user.tier == UserTier.FREE or user.purchase_token != token:
            return {"skipped": True, "reason": "changed while waiting for Google"}

        if info.is_active:
            user.subscription_expires_at = info.expiry_time        # renewed
            db.add(user)
            db.commit()
            logger.info(f"[sub_expiry] renewed user={user.id} new_expiry={info.expiry_time.isoformat()}")
            return {"renewed": True}

        old_tier = user.tier.value                                  # genuinely not active
        user.tier                    = UserTier.FREE
        user.trial_expired           = True
        user.purchase_token          = None
        user.play_product_id         = None
        user.subscription_expires_at = None
        db.add(user)
        db.commit()                                                 # saved BEFORE the push
        tokens = list(db.scalars(select(DeviceToken.token).where(DeviceToken.user_id == user_id)))
        logger.info(f"[sub_expiry] downgraded user={user_id} was={old_tier} play_state={info.state}")

    try:
        notifications.push_subscription_expired(tokens)
    except Exception as exc:
        logger.warning(f"[sub_expiry] push failed for user={user_id}: {exc}")
    return {"downgraded": True}


# ═══════════════════════════════════════════════════════════════════════════════
# Task 7 — System health check  (every 10 minutes)
#
# Counts the things that must never pile up (see app/job_health.py INVARIANTS)
# and stores the result in Redis for GET /health/jobs and the admin dashboard.
# The task succeeding every 10 minutes is also the heartbeat that proves the
# worker AND the scheduler are alive. Read-only on the database; each count is
# capped, so it stays cheap however large the tables get.
# ═══════════════════════════════════════════════════════════════════════════════
@celery_app.task(name="celery_app.system_health_check", bind=True, max_retries=0)
def system_health_check(self):
    from app.database import get_sync_db
    from app import job_health

    now = datetime.now(timezone.utc)
    with get_sync_db() as db:
        items = job_health.compute_invariants(db, now)
    job_health.save_invariants(items, now)

    for name, item in items.items():
        if item["count"] > item["limit"]:
            # logged at ERROR so it also reaches Sentry when that is configured
            logger.error(f"[health] INVARIANT VIOLATED {name}: {item['count']} "
                         f"(allowed {item['limit']}) — {item['description']}")
    return {name: item["count"] for name, item in items.items()}
