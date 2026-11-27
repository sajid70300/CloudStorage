"""
app/api/admin.py
─────────────────
Admin login and read-only dashboard.
Completely separate auth from regular users (different secret key).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import (
    create_admin_token, decode_admin_token,
    get_current_admin, hash_password, verify_password,
)
from app.config import settings
from app.database import get_db
from app.exceptions import AdminAccessDeniedError, InvalidCredentialsError
from app.models import Admin, File, FileStatus, PlatformStats, User, UserStatus, UserTier
from app import job_health
from app.schemas import (
    AdminLoginRequest, AdminTokenResponse, DashboardStatsResponse, SystemHealthResponse,
)

router = APIRouter(prefix="/admin", tags=["Admin"])


@router.post("/login", response_model=AdminTokenResponse)
async def admin_login(data: AdminLoginRequest, db: AsyncSession = Depends(get_db)):
    """Admin login — uses a separate secret key from regular user JWTs."""
    admin = await db.scalar(select(Admin).where(Admin.username == data.username))
    if not admin or not verify_password(data.password, admin.hashed_password):
        raise InvalidCredentialsError()
    if not admin.is_active:
        raise AdminAccessDeniedError()

    admin.last_login_at = datetime.now(timezone.utc)
    db.add(admin)

    return AdminTokenResponse(
        access_token=create_admin_token(admin.username),
        expires_in=settings.ADMIN_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.get("/system-health", response_model=SystemHealthResponse)
async def system_health(_: dict = Depends(get_current_admin)):
    """
    Detailed background-job health for the admin dashboard: when each scheduled
    job last succeeded, whether the latest run failed, and the invariant counts
    (e.g. users past their trial still marked active). See app/job_health.py.
    """
    now = datetime.now(timezone.utc)
    try:
        snap = await asyncio.to_thread(job_health.snapshot, now)
    except Exception as exc:
        return SystemHealthResponse(
            status="degraded", checked_at=now.isoformat(), jobs=[], invariants=[],
            problems=[f"Health store (Redis) unavailable: {type(exc).__name__}"])
    return SystemHealthResponse(
        status=snap["status"], checked_at=snap["checked_at"],
        problems=[p["message"] for p in snap["problems"]],
        jobs=snap["jobs"], invariants=snap["invariants"],
        invariants_computed_at=snap["invariants_computed_at"])


@router.get("/dashboard", response_model=DashboardStatsResponse)
async def dashboard(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(get_current_admin),
):
    """
    Read-only platform dashboard.
    All data comes directly from PostgreSQL — no file access possible.
    """
    now = datetime.now(timezone.utc)

    # User counts in a single query
    u = (await db.execute(
        select(
            func.count(User.id).label("total"),
            func.sum(case((
                (User.tier == UserTier.FREE) &
                (User.status == UserStatus.ACTIVE) &
                (User.trial_expired == False), 1), else_=0)).label("active_free"),
            func.sum(case(((User.tier == UserTier.FREE) & (User.trial_expired == True), 1), else_=0)).label("expired_free"),
            func.sum(case((User.tier == UserTier.CLASSIC,   1), else_=0)).label("classic"),
            func.sum(case((User.tier == UserTier.ESSENTIAL, 1), else_=0)).label("essential"),
            func.sum(case((User.tier == UserTier.PREMIUM,   1), else_=0)).label("premium"),
            func.sum(case((User.tier == UserTier.TB_1,      1), else_=0)).label("tb1"),
            func.sum(case((User.tier == UserTier.BASIC,     1), else_=0)).label("basic"),
            func.sum(case((User.tier == UserTier.WEEKLY,    1), else_=0)).label("weekly"),
        ).where(User.status != UserStatus.DELETED)
    )).one()

    # Storage by tier in a single query
    s = (await db.execute(
        select(
            func.coalesce(func.sum(User.storage_used_bytes), 0).label("total"),
            func.coalesce(func.sum(case((User.tier == UserTier.FREE,      User.storage_used_bytes), else_=0)), 0).label("free"),
            func.coalesce(func.sum(case((User.tier == UserTier.CLASSIC,   User.storage_used_bytes), else_=0)), 0).label("classic"),
            func.coalesce(func.sum(case((User.tier == UserTier.ESSENTIAL, User.storage_used_bytes), else_=0)), 0).label("essential"),
            func.coalesce(func.sum(case((User.tier == UserTier.PREMIUM,   User.storage_used_bytes), else_=0)), 0).label("premium"),
            func.coalesce(func.sum(case((User.tier == UserTier.TB_1,      User.storage_used_bytes), else_=0)), 0).label("tb1"),
            func.coalesce(func.sum(case((User.tier == UserTier.BASIC,     User.storage_used_bytes), else_=0)), 0).label("basic"),
            func.coalesce(func.sum(case((User.tier == UserTier.WEEKLY,    User.storage_used_bytes), else_=0)), 0).label("weekly"),
        ).where(User.status != UserStatus.DELETED)
    )).one()

    # File counts
    f = (await db.execute(
        select(
            func.count(File.id).label("total"),
            func.sum(case((File.status == FileStatus.TRASH, 1), else_=0)).label("in_trash"),
            func.sum(case(((File.status == FileStatus.TRASH) & (File.trash_delete_at <= now), 1), else_=0)).label("pending"),
        ).where(File.status != FileStatus.DELETED)
    )).one()

    # Blocked upload attempts — read from platform_stats row id=1
    p = await db.get(PlatformStats, 1)
    blocked = p.blocked_upload_attempts if p else 0

    return DashboardStatsResponse(
        total_registered_users=u.total or 0,
        active_free_users=u.active_free or 0,
        expired_free_users=u.expired_free or 0,
        classic_users=u.classic or 0,
        essential_users=u.essential or 0,
        premium_users=u.premium or 0,
        tb1_users=u.tb1 or 0,
        basic_users=u.basic or 0,
        weekly_users=u.weekly or 0,
        total_storage_used_bytes=s.total or 0,
        storage_used_by_free_bytes=s.free or 0,
        storage_used_by_classic_bytes=s.classic or 0,
        storage_used_by_essential_bytes=s.essential or 0,
        storage_used_by_premium_bytes=s.premium or 0,
        storage_used_by_1tb_bytes=s.tb1 or 0,
        storage_used_by_basic_bytes=s.basic or 0,
        storage_used_by_weekly_bytes=s.weekly or 0,
        total_files=f.total or 0,
        files_in_trash=f.in_trash or 0,
        files_pending_deletion=f.pending or 0,
        blocked_upload_attempts=blocked,
        generated_at=now,
    )