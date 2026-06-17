"""
celery_app.py
──────────────
Celery application + all 5 background jobs.
Uses a synchronous DB session (psycopg2) — Celery workers are not async.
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
        "check-trial-expiry":           {"task": "celery_app.check_trial_expiry",           "schedule": crontab(hour=2,  minute=0)},
        "cleanup-paid-trash":           {"task": "celery_app.cleanup_paid_trash",           "schedule": crontab(hour=3,  minute=0)},
        "cleanup-free-user-trash":      {"task": "celery_app.cleanup_free_user_trash",      "schedule": crontab(hour=4,  minute=0)},
        "reset-daily-upload-counters":  {"task": "celery_app.reset_daily_upload_counters",  "schedule": crontab(hour=0,  minute=1)},
        "cleanup-stale-pending":        {"task": "celery_app.cleanup_stale_pending_uploads","schedule": crontab(minute=30)},
        "check-subscription-expiry":    {"task": "celery_app.check_subscription_expiry",    "schedule": crontab(hour=1,  minute=0)},
    },
)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 1 — Trial expiry checker  (daily 02:00 UTC)
# Day 25 → warn, Day 28 → warn, Day 30 → expire + trash, Day 37 → final warn
# ═══════════════════════════════════════════════════════════════════════════════
@celery_app.task(name="celery_app.check_trial_expiry", bind=True, max_retries=3)
def check_trial_expiry(self):
    from sqlalchemy import select, update
    from app.database import get_sync_db
    from app.models import DeviceToken, File, FileStatus, User, UserStatus, UserTier
    from app import notifications, storage

    now = datetime.now(timezone.utc)

    try:
        with get_sync_db() as db:
            free_users = db.scalars(
                select(User).where(
                    User.tier == UserTier.FREE,
                    User.status == UserStatus.ACTIVE,
                    User.trial_started_at.is_not(None),
                )
            ).all()

            logger.info(f"[trial_expiry] Checking {len(free_users)} free users")

            for user in free_users:
                days = (now - user.trial_started_at.replace(tzinfo=timezone.utc)).days
                tokens = db.scalars(select(DeviceToken.token).where(DeviceToken.user_id == user.id)).all()

                # Day 25 — first warning
                if days >= settings.FREE_TRIAL_WARN_DAY_1 and not user.notified_day25:
                    notifications.push_trial_warning_5_days(list(tokens))
                    user.notified_day25 = True
                    db.add(user)

                # Day 28 — second warning
                if days >= settings.FREE_TRIAL_WARN_DAY_2 and not user.notified_day28:
                    notifications.push_trial_warning_2_days(list(tokens))
                    user.notified_day28 = True
                    db.add(user)

                # Day 30 — expire trial, block uploads, move files to trash
                if days >= settings.FREE_TRIAL_DAYS and not user.trial_expired:
                    user.trial_expired  = True
                    user.notified_day30 = True
                    db.add(user)

                    active_files = db.scalars(
                        select(File).where(File.owner_id == user.id, File.status == FileStatus.ACTIVE)
                    ).all()

                    for f in active_files:
                        try:
                            trash_key        = storage.move_to_trash(user.id, f.stored_filename)
                            f.status         = FileStatus.TRASH
                            f.b2_key         = trash_key
                            f.trashed_at     = now
                            # Free user data permanently deleted on Day 38
                            f.trash_delete_at = now + timedelta(
                                days=settings.FREE_TRASH_DELETE_DAY - settings.FREE_TRIAL_DAYS
                            )
                            db.add(f)
                        except Exception as exc:
                            logger.error(f"[trial_expiry] Failed trashing file {f.id}: {exc}")

                    notifications.push_trial_expired(list(tokens))
                    logger.info(f"[trial_expiry] Day-30 expired user={user.id} trashed={len(active_files)} files")

                # Day 37 — final deletion warning
                if days >= settings.FREE_TRASH_FINAL_WARN_DAY and user.trial_expired and not user.notified_day37:
                    notifications.push_final_deletion_warning(list(tokens))
                    user.notified_day37 = True
                    db.add(user)
                    logger.info(f"[trial_expiry] Day-37 final warning user={user.id}")

    except Exception as exc:
        logger.error(f"[trial_expiry] Task failed: {exc}")
        raise self.retry(exc=exc, countdown=300)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 2 — Paid trash cleanup  (daily 03:00 UTC)
# Permanently delete paid user trash items older than 7 days
# ═══════════════════════════════════════════════════════════════════════════════
@celery_app.task(name="celery_app.cleanup_paid_trash", bind=True, max_retries=3)
def cleanup_paid_trash(self):
    from sqlalchemy import select, update
    from app.database import get_sync_db
    from app.models import File, FileStatus, User, UserTier
    from app import storage

    now = datetime.now(timezone.utc)

    try:
        with get_sync_db() as db:
            expired = db.scalars(
                select(File)
                .join(User, File.owner_id == User.id)
                .where(
                    File.status == FileStatus.TRASH,
                    File.trash_delete_at <= now,
                    User.tier != UserTier.FREE,
                )
            ).all()

            logger.info(f"[paid_trash] {len(expired)} files to permanently delete")

            for f in expired:
                try:
                    storage.permanent_delete(f.b2_key)
                    db.execute(
                        update(User).where(User.id == f.owner_id)
                        .values(storage_used_bytes=User.storage_used_bytes - f.size_bytes)
                    )
                    f.status = FileStatus.DELETED
                    db.add(f)
                except Exception as exc:
                    logger.error(f"[paid_trash] Failed deleting file {f.id}: {exc}")

    except Exception as exc:
        logger.error(f"[paid_trash] Task failed: {exc}")
        raise self.retry(exc=exc, countdown=300)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3 — Free user trash cleanup  (daily 04:00 UTC)
# Permanently delete free user data on Day 38
# ═══════════════════════════════════════════════════════════════════════════════
@celery_app.task(name="celery_app.cleanup_free_user_trash", bind=True, max_retries=3)
def cleanup_free_user_trash(self):
    from sqlalchemy import select, update
    from app.database import get_sync_db
    from app.models import DeviceToken, File, FileStatus, User, UserTier
    from app import notifications, storage

    now = datetime.now(timezone.utc)

    try:
        with get_sync_db() as db:
            expired = db.scalars(
                select(File)
                .join(User, File.owner_id == User.id)
                .where(
                    File.status == FileStatus.TRASH,
                    File.trash_delete_at <= now,
                    User.tier == UserTier.FREE,
                    User.trial_expired == True,
                )
            ).all()

            logger.info(f"[free_trash] {len(expired)} free user files to permanently delete")

            notified_users: set = set()

            for f in expired:
                try:
                    storage.permanent_delete(f.b2_key)
                    db.execute(
                        update(User).where(User.id == f.owner_id)
                        .values(storage_used_bytes=User.storage_used_bytes - f.size_bytes)
                    )
                    f.status = FileStatus.DELETED
                    db.add(f)
                    notified_users.add(f.owner_id)
                except Exception as exc:
                    logger.error(f"[free_trash] Failed deleting file {f.id}: {exc}")

            for user_id in notified_users:
                tokens = list(db.scalars(
                    select(DeviceToken.token).where(DeviceToken.user_id == user_id)
                ).all())
                notifications.push_files_permanently_deleted(tokens)

    except Exception as exc:
        logger.error(f"[free_trash] Task failed: {exc}")
        raise self.retry(exc=exc, countdown=300)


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
# Task 6 — Subscription expiry checker  (daily 01:00 UTC)
#
# Logic:
#   1. Find all paid users whose subscription_expires_at < now.
#      These are users whose locally-cached expiry has passed.
#   2. For each user, call the Google Play Developer API with their
#      stored purchase_token to check the real current state.
#   3. If the subscription renewed (is_active = True):
#        → Update subscription_expires_at with the new expiry from Play.
#        → User keeps their tier. No disruption.
#   4. If the subscription is genuinely expired or cancelled:
#        → Downgrade user to FREE tier.
#        → Send a push notification.
#        → Clear purchase_token and play_product_id.
#
# Why this design:
#   - The app may be uninstalled. We never rely on the app to notify us
#     about renewals. The backend checks Play directly.
#   - subscription_expires_at is a local cache. We only hit the Play API
#     when this date has actually passed — not on every request.
#   - Full datetime precision (not just date) means QA can test expiry
#     with the same calendar date but a different time.
# ═══════════════════════════════════════════════════════════════════════════════
@celery_app.task(name="celery_app.check_subscription_expiry", bind=True, max_retries=3)
def check_subscription_expiry(self):
    from sqlalchemy import select, update
    from app.database import get_sync_db
    from app.models import DeviceToken, User, UserStatus, UserTier
    from app import notifications
    from app.play import verify_subscription

    now = datetime.now(timezone.utc)

    try:
        with get_sync_db() as db:

            # Find paid users whose locally-cached expiry has passed.
            # We only query users who:
            #   - Are on a paid tier (not FREE)
            #   - Have a purchase_token stored (meaning they went through
            #     the Play verification flow)
            #   - Have subscription_expires_at <= now (local cache expired)
            expired_users = db.scalars(
                select(User).where(
                    User.tier      != UserTier.FREE,
                    User.status    == UserStatus.ACTIVE,
                    User.purchase_token.is_not(None),
                    User.subscription_expires_at <= now,
                )
            ).all()

            logger.info(
                f"[sub_expiry] {len(expired_users)} paid users with "
                f"locally-expired subscription to verify"
            )

            for user in expired_users:
                try:
                    # Call Google Play to get the real current state
                    info = verify_subscription(user.purchase_token, user.play_product_id)

                    if info.is_active:
                        # Subscription auto-renewed — update the local cache
                        # with the new expiry time from Play and move on.
                        user.subscription_expires_at = info.expiry_time
                        db.add(user)
                        logger.info(
                            f"[sub_expiry] Renewed: user={user.id} "
                            f"new_expiry={info.expiry_time.isoformat()}"
                        )

                    else:
                        # Subscription genuinely expired or was cancelled.
                        # Downgrade to FREE.
                        old_tier = user.tier.value
                        user.tier                    = UserTier.FREE
                        user.trial_expired           = True
                        user.purchase_token          = None
                        user.play_product_id         = None
                        user.subscription_expires_at = None
                        db.add(user)

                        # Send push notification
                        tokens = db.scalars(
                            select(DeviceToken.token).where(DeviceToken.user_id == user.id)
                        ).all()
                        notifications.push_subscription_expired(list(tokens))

                        logger.info(
                            f"[sub_expiry] Downgraded: user={user.id} "
                            f"was={old_tier} play_state={info.state}"
                        )

                except Exception as exc:
                    # Never let one user's Play API failure block others.
                    # Log and continue — the task will retry this user
                    # on the next daily run.
                    logger.error(
                        f"[sub_expiry] Play API error for user={user.id}: {exc}"
                    )
                    continue

    except Exception as exc:
        logger.error(f"[sub_expiry] Task failed: {exc}")
        raise self.retry(exc=exc, countdown=300)