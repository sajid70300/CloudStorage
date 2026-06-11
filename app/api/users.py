"""
app/api/users.py
─────────────────
User profile, storage stats, tier upgrade.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models import File, FileStatus, User, UserTier
from app.schemas import StorageStatsResponse, UpgradeTierRequest, UserResponse
from app import storage as b2

router = APIRouter(prefix="/users", tags=["Users"])

_TIER_MAP = {"classic": UserTier.CLASSIC, "essential": UserTier.ESSENTIAL, "premium": UserTier.PREMIUM}


@router.get("/me", response_model=UserResponse)
async def get_profile(current_user: User = Depends(get_current_user)):
    return _user_response(current_user)


@router.get("/me/storage", response_model=StorageStatsResponse)
async def storage_stats(current_user: User = Depends(get_current_user)):
    quota      = settings.storage_quota_bytes(current_user.tier.value)
    used_pct   = round((current_user.storage_used_bytes / quota) * 100, 2) if quota else 0.0
    daily_lim  = settings.FREE_DAILY_UPLOAD_BYTES if current_user.tier == UserTier.FREE else None
    return StorageStatsResponse(
        storage_used_bytes=current_user.storage_used_bytes,
        storage_quota_bytes=quota,
        storage_used_percent=used_pct,
        daily_upload_bytes=current_user.daily_upload_bytes,
        daily_upload_limit_bytes=daily_lim,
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
    from sqlalchemy import select

    was_in_trash_window = current_user.trial_expired and current_user.tier == UserTier.FREE

    current_user.tier          = _TIER_MAP[data.tier]
    current_user.trial_expired = False
    current_user.upgraded_at   = datetime.now(timezone.utc)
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
        created_at=user.created_at,
    )
