"""
app/api/users.py
─────────────────
User profile, storage stats, tier upgrade, account deletion.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models import Contact, File, FileStatus, User, UserTier
from app.schemas import (
    DeleteAccountResponse, StorageCategoryBreakdown,
    StorageStatsResponse, UpgradeTierRequest, UserResponse,
)
from app import storage as b2

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/users", tags=["Users"])

_TIER_MAP = {"classic": UserTier.CLASSIC, "essential": UserTier.ESSENTIAL, "premium": UserTier.PREMIUM}


@router.get("/me", response_model=UserResponse)
async def get_profile(current_user: User = Depends(get_current_user)):
    return _user_response(current_user)


@router.get("/me/storage", response_model=StorageStatsResponse)
async def storage_stats(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns overall storage usage plus a breakdown by category.

    File categories are determined from the mime_type stored on each file:
      images    — mime_type starting with 'image/'
      videos    — mime_type starting with 'video/'
      audio     — mime_type starting with 'audio/'
      documents — PDF, Word, Excel, PowerPoint, text files
      apps      — ZIP, APK, RAR, TAR, GZip, and other archive/package formats
      other     — anything not matching the above five categories

    Contacts are counted separately (contacts_count) — they consume no storage
    quota because they are plain database rows with no file on Backblaze B2.

    Only ACTIVE files are counted in the file breakdown.
    Two queries total: one for file byte sums, one for contact count.
    """
    quota     = settings.storage_quota_bytes(current_user.tier.value)
    used_pct  = round((current_user.storage_used_bytes / quota) * 100, 2) if quota else 0.0
    daily_lim = settings.FREE_DAILY_UPLOAD_BYTES if current_user.tier == UserTier.FREE else None

    # ── Query 1: file category byte sums (single DB round-trip) ──────────────
    # mime_type is stored as lowercase (enforced by the upload validator).
    result = await db.execute(
        select(
            # images
            func.coalesce(func.sum(
                case((File.mime_type.like("image/%"), File.size_bytes), else_=0)
            ), 0).label("images_bytes"),

            # videos
            func.coalesce(func.sum(
                case((File.mime_type.like("video/%"), File.size_bytes), else_=0)
            ), 0).label("videos_bytes"),

            # audio
            func.coalesce(func.sum(
                case((File.mime_type.like("audio/%"), File.size_bytes), else_=0)
            ), 0).label("audio_bytes"),

            # documents — PDF, Office formats, plain text
            func.coalesce(func.sum(
                case(
                    (
                        File.mime_type.like("text/%")
                        | File.mime_type.like("application/pdf")
                        | File.mime_type.like("application/msword")
                        | File.mime_type.like("application/vnd.openxmlformats-officedocument%")
                        | File.mime_type.like("application/vnd.ms-%"),
                        File.size_bytes,
                    ),
                    else_=0,
                )
            ), 0).label("documents_bytes"),

            # apps — archives and package formats
            func.coalesce(func.sum(
                case(
                    (
                        File.mime_type.like("application/zip")
                        | File.mime_type.like("application/x-zip-compressed")
                        | File.mime_type.like("application/vnd.android.package-archive")
                        | File.mime_type.like("application/octet-stream")
                        | File.mime_type.like("application/x-rar-compressed")
                        | File.mime_type.like("application/x-tar")
                        | File.mime_type.like("application/gzip"),
                        File.size_bytes,
                    ),
                    else_=0,
                )
            ), 0).label("apps_bytes"),
        )
        .where(
            File.owner_id == current_user.id,
            File.status   == FileStatus.ACTIVE,
        )
    )

    row = result.one()

    # "other" is whatever is left after all five named categories.
    named_total = (
        row.images_bytes + row.videos_bytes + row.audio_bytes
        + row.documents_bytes + row.apps_bytes
    )
    other_bytes = max(0, current_user.storage_used_bytes - named_total)

    # ── Query 2: contact count ────────────────────────────────────────────────
    # Contacts consume no storage quota — we return a count, not bytes.
    contacts_count = await db.scalar(
        select(func.count(Contact.id)).where(Contact.owner_id == current_user.id)
    ) or 0

    return StorageStatsResponse(
        storage_used_bytes=current_user.storage_used_bytes,
        storage_quota_bytes=quota,
        storage_used_percent=used_pct,
        daily_upload_bytes=current_user.daily_upload_bytes,
        daily_upload_limit_bytes=daily_lim,
        breakdown=StorageCategoryBreakdown(
            images_bytes=row.images_bytes,
            videos_bytes=row.videos_bytes,
            audio_bytes=row.audio_bytes,
            documents_bytes=row.documents_bytes,
            apps_bytes=row.apps_bytes,
            other_bytes=other_bytes,
            contacts_count=contacts_count,
        ),
    )


@router.post("/me/upgrade", response_model=UserResponse)
async def upgrade_tier(
    data: UpgradeTierRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Upgrade to a paid tier.
    If the user is in the Day 30–37 trash window, ALL their trashed files
    are immediately restored back to /originals/ and made accessible again.
    Call this endpoint AFTER successful payment processing.
    """
    was_in_trash_window = current_user.trial_expired and current_user.tier == UserTier.FREE

    current_user.tier             = _TIER_MAP[data.tier]
    current_user.trial_expired    = False
    current_user.upgraded_at      = datetime.now(timezone.utc)
    current_user.trial_expires_at = None
    db.add(current_user)

    if was_in_trash_window:
        trashed = list(await db.scalars(
            select(File).where(File.owner_id == current_user.id, File.status == FileStatus.TRASH)
        ))
        for f in trashed:
            try:
                orig_key          = b2.restore_from_trash(current_user.id, f.stored_filename)
                f.status          = FileStatus.ACTIVE
                f.b2_key          = orig_key
                f.trashed_at      = None
                f.trash_delete_at = None
                db.add(f)
            except Exception:
                pass  # Log and continue — don't fail the upgrade

    await db.flush()
    return _user_response(current_user)


@router.delete("/me", response_model=DeleteAccountResponse)
async def delete_account(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Permanently delete the authenticated user's account and ALL their data.

    What this does:
      1. Fetches every file record belonging to the user that still exists
         on B2 (status ACTIVE or TRASH — both have a real B2 object).
      2. Batch-deletes all those B2 objects in one call (up to 1000 per
         batch — storage.batch_delete handles chunking automatically).
      3. Hard-deletes the User row from the database. Because all related
         tables (files, device_tokens) have ON DELETE CASCADE, they are
         removed automatically by PostgreSQL in the same transaction.

    Confirmation is handled on the Android side before calling this endpoint.
    This action is irreversible — there is no soft-delete or recovery path.
    """
    user_id = current_user.id

    # ── Step 1: Collect all B2 keys that need to be deleted ──────────────────
    # Only ACTIVE and TRASH files have real objects on B2.
    # PENDING files never completed upload so nothing to delete on B2.
    # DELETED files were already removed from B2 previously.
    file_rows = list(await db.scalars(
        select(File).where(
            File.owner_id == user_id,
            File.status.in_([FileStatus.ACTIVE, FileStatus.TRASH]),
        )
    ))

    b2_keys = [f.b2_key for f in file_rows]

    # ── Step 2: Delete all files from B2 ─────────────────────────────────────
    # batch_delete handles chunking into groups of 1000 (B2/S3 API limit).
    # We do this BEFORE deleting the DB row so that if B2 fails we can
    # surface the error and the account is NOT deleted — user can retry.
    if b2_keys:
        try:
            b2.batch_delete(b2_keys)
            logger.info(f"[delete_account] Deleted {len(b2_keys)} B2 objects for user={user_id}")
        except Exception as exc:
            logger.error(f"[delete_account] B2 batch delete failed for user={user_id}: {exc}")
            raise

    # ── Step 3: Hard-delete the user row ─────────────────────────────────────
    # Use a raw DELETE statement rather than db.delete(current_user).
    #
    # Why: SQLAlchemy ORM delete() loads all related objects via the
    # relationship and tries to SET their FK to NULL before deleting.
    # In SQLite (tests) this hits the NOT NULL constraint on files.owner_id.
    # In PostgreSQL (production) ON DELETE CASCADE fires correctly but the
    # ORM approach still issues unnecessary UPDATE statements first.
    #
    # A raw DELETE bypasses ORM cascade logic entirely — the database
    # handles it directly via the ON DELETE CASCADE defined on the FK.
    # This works correctly in both SQLite and PostgreSQL.
    from sqlalchemy import delete as sql_delete
    await db.execute(sql_delete(type(current_user)).where(
        type(current_user).id == user_id
    ))
    await db.flush()

    logger.info(f"[delete_account] Account permanently deleted: user={user_id}")

    return DeleteAccountResponse(
        message="Your account and all associated data have been permanently deleted."
    )


def _user_response(user: User) -> UserResponse:
    quota = settings.storage_quota_bytes(user.tier.value)
    return UserResponse(
        id=user.id, email=user.email, full_name=user.full_name,
        tier=user.tier.value, status=user.status.value,
        storage_used_bytes=user.storage_used_bytes,
        storage_quota_bytes=quota,
        daily_upload_bytes=user.daily_upload_bytes,
        daily_upload_limit_bytes=settings.FREE_DAILY_UPLOAD_BYTES if user.tier == UserTier.FREE else None,
        trial_expires_at=user.trial_expires_at,
        trial_expired=user.trial_expired,
        subscription_expires_at=user.subscription_expires_at,
        play_product_id=user.play_product_id,
        created_at=user.created_at,
    )