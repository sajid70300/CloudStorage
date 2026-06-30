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
from app.exceptions import (
    InvalidProfilePictureKeyError, InvalidProfilePictureTypeError,
    ProfilePictureNotFoundError, ProfilePictureTooLargeError,
    UploadVerificationError,
)
from app.models import Contact, File, FileStatus, User, UserTier
from app.schemas import (
    ConfirmProfilePictureRequest, DeleteAccountResponse,
    DeleteProfilePictureResponse, ProfilePictureResponse,
    ProfilePictureUploadRequest, ProfilePictureUploadResponse,
    StorageCategoryBreakdown, StorageStatsResponse,
    UpgradeTierRequest, UserResponse,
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
    Returns overall storage usage plus a breakdown by category — both the
    bytes used AND the file count for each category.

    File categories are determined from the mime_type stored on each file:
      images    — mime_type starting with 'image/'
      videos    — mime_type starting with 'video/'
      audio     — mime_type starting with 'audio/'
      documents — PDF, Word, Excel, PowerPoint, text files
      apps      — ZIP, APK, RAR, TAR, GZip, and other archive/package formats
      other     — anything not matching the above five categories

    Contacts are counted separately (contacts_count) — they consume no storage
    quota because they are plain database rows with no file on Backblaze B2,
    so contacts have no corresponding "bytes" figure.

    Only ACTIVE files are counted in the file breakdown.
    Two queries total: one for file byte sums + counts, one for contact count.
    """
    quota     = settings.storage_quota_bytes(current_user.tier.value)
    used_pct  = round((current_user.storage_used_bytes / quota) * 100, 2) if quota else 0.0
    daily_lim = settings.FREE_DAILY_UPLOAD_BYTES if current_user.tier == UserTier.FREE else None

    # ── Query 1: file category byte sums + counts (single DB round-trip) ────
    # mime_type is stored as lowercase (enforced by the upload validator).
    is_image     = File.mime_type.like("image/%")
    is_video     = File.mime_type.like("video/%")
    is_audio     = File.mime_type.like("audio/%")
    is_document  = (
        File.mime_type.like("text/%")
        | File.mime_type.like("application/pdf")
        | File.mime_type.like("application/msword")
        | File.mime_type.like("application/vnd.openxmlformats-officedocument%")
        | File.mime_type.like("application/vnd.ms-%")
    )
    is_app = (
        File.mime_type.like("application/zip")
        | File.mime_type.like("application/x-zip-compressed")
        | File.mime_type.like("application/vnd.android.package-archive")
        | File.mime_type.like("application/octet-stream")
        | File.mime_type.like("application/x-rar-compressed")
        | File.mime_type.like("application/x-tar")
        | File.mime_type.like("application/gzip")
    )

    result = await db.execute(
        select(
            # images
            func.coalesce(func.sum(case((is_image, File.size_bytes), else_=0)), 0).label("images_bytes"),
            func.count(case((is_image, File.id))).label("images_count"),

            # videos
            func.coalesce(func.sum(case((is_video, File.size_bytes), else_=0)), 0).label("videos_bytes"),
            func.count(case((is_video, File.id))).label("videos_count"),

            # audio
            func.coalesce(func.sum(case((is_audio, File.size_bytes), else_=0)), 0).label("audio_bytes"),
            func.count(case((is_audio, File.id))).label("audio_count"),

            # documents — PDF, Office formats, plain text
            func.coalesce(func.sum(case((is_document, File.size_bytes), else_=0)), 0).label("documents_bytes"),
            func.count(case((is_document, File.id))).label("documents_count"),

            # apps — archives and package formats
            func.coalesce(func.sum(case((is_app, File.size_bytes), else_=0)), 0).label("apps_bytes"),
            func.count(case((is_app, File.id))).label("apps_count"),

            # total ACTIVE files for this user — used to derive "other_count" below
            func.count(File.id).label("total_count"),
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

    named_count = (
        row.images_count + row.videos_count + row.audio_count
        + row.documents_count + row.apps_count
    )
    other_count = max(0, row.total_count - named_count)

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
            images_count=row.images_count,
            videos_bytes=row.videos_bytes,
            videos_count=row.videos_count,
            audio_bytes=row.audio_bytes,
            audio_count=row.audio_count,
            documents_bytes=row.documents_bytes,
            documents_count=row.documents_count,
            apps_bytes=row.apps_bytes,
            apps_count=row.apps_count,
            other_bytes=other_bytes,
            other_count=other_count,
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
         on B2 (status ACTIVE or TRASH — both have a real B2 object), plus
         the profile picture object on B2 (if one is set).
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
    if current_user.profile_picture_key:
        b2_keys.append(current_user.profile_picture_key)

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


# ── POST /users/me/profile-picture/upload-url ──────────────────────────────────
@router.post(
    "/me/profile-picture/upload-url",
    response_model=ProfilePictureUploadResponse,
    status_code=201,
)
async def request_profile_picture_upload(
    data: ProfilePictureUploadRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Step 1 of 2 — request a presigned PUT URL for a new profile picture.

    Same direct-to-B2 pattern as the general upload flow: the image bytes
    are PUT straight to Backblaze B2 from the client and never pass through
    FastAPI. After a successful PUT, call /me/profile-picture/confirm with
    the returned b2_key to make it the active picture.

    Profile pictures do not consume storage quota and are capped at
    PROFILE_PICTURE_MAX_BYTES (5 MB) — no PENDING DB row is created since,
    unlike regular files, there is nothing to track until it's confirmed.
    """
    if data.mime_type not in settings.PROFILE_PICTURE_ALLOWED_MIME_TYPES:
        raise InvalidProfilePictureTypeError()
    if data.file_size > settings.PROFILE_PICTURE_MAX_BYTES:
        raise ProfilePictureTooLargeError(settings.PROFILE_PICTURE_MAX_BYTES)

    stored_filename = b2.make_stored_filename(data.filename)
    b2_key          = b2.build_avatar_key(current_user.id, stored_filename)
    upload_url      = b2.presigned_upload_url(b2_key, data.mime_type, data.file_size)

    return ProfilePictureUploadResponse(
        upload_url=upload_url,
        b2_key=b2_key,
        expires_in=settings.B2_PRESIGNED_UPLOAD_EXPIRY,
    )


# ── POST /users/me/profile-picture/confirm ─────────────────────────────────────
@router.post("/me/profile-picture/confirm", response_model=ProfilePictureResponse)
async def confirm_profile_picture(
    data: ConfirmProfilePictureRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Step 2 of 2 — confirm the upload after the client has PUT the image to B2.

    Verifies the object actually landed on B2, then swaps it in as the
    active profile picture. If a previous picture existed, it is deleted
    from B2 afterwards so old avatars don't pile up as orphaned objects.
    """
    expected_prefix = f"{settings.B2_AVATARS_PREFIX}/{current_user.id}/"
    if not data.b2_key.startswith(expected_prefix):
        raise InvalidProfilePictureKeyError()

    try:
        b2.verify_file_exists(data.b2_key)
    except Exception:
        raise UploadVerificationError()

    old_key = current_user.profile_picture_key
    current_user.profile_picture_key = data.b2_key
    db.add(current_user)
    await db.flush()

    if old_key and old_key != data.b2_key:
        try:
            b2.permanent_delete(old_key)
        except Exception:
            # Don't fail the request over cleanup of the OLD picture —
            # the new one is already confirmed and active.
            logger.warning(
                f"[profile_picture] Failed to delete old avatar key={old_key} "
                f"for user={current_user.id}"
            )

    return ProfilePictureResponse(
        profile_picture_url=_signed_avatar_url(current_user.profile_picture_key)
    )


# ── GET /users/me/profile-picture ──────────────────────────────────────────────
@router.get("/me/profile-picture", response_model=ProfilePictureResponse)
async def get_profile_picture(current_user: User = Depends(get_current_user)):
    """Returns a freshly signed URL for the current profile picture, or
    null if none is set."""
    return ProfilePictureResponse(
        profile_picture_url=_signed_avatar_url(current_user.profile_picture_key)
    )


# ── DELETE /users/me/profile-picture ───────────────────────────────────────────
@router.delete("/me/profile-picture", response_model=DeleteProfilePictureResponse)
async def delete_profile_picture(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Removes the current profile picture from B2 and clears it on the
    user record. Returns 404 if no profile picture is set."""
    if not current_user.profile_picture_key:
        raise ProfilePictureNotFoundError()

    b2.permanent_delete(current_user.profile_picture_key)

    current_user.profile_picture_key = None
    db.add(current_user)
    await db.flush()

    logger.info(f"[profile_picture] Removed profile picture for user={current_user.id}")
    return DeleteProfilePictureResponse(message="Profile picture removed successfully.")


def _signed_avatar_url(profile_picture_key: str | None) -> str | None:
    """Generate a signed GET URL for a profile picture key, or None if unset.
    Never raises — a signing failure just means no picture is shown this
    request, mirroring how list_files() handles stream_url failures."""
    if not profile_picture_key:
        return None
    try:
        return b2.signed_stream_url(profile_picture_key)
    except Exception:
        logger.warning(f"[profile_picture] Failed to sign URL for key={profile_picture_key}")
        return None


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
        profile_picture_url=_signed_avatar_url(user.profile_picture_key),
        created_at=user.created_at,
    )