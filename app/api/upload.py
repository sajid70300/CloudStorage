"""
app/api/upload.py
──────────────────
Upload flow:
  POST /upload/request  → validate everything, return presigned B2 URL
  POST /upload/confirm  → Android confirms after uploading to B2
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db, AsyncSessionLocal
from app.exceptions import (
    BlockedExtensionError, DailyUploadLimitError, FileSizeLimitError,
    FileNotFoundError, StorageQuotaExceededError, TrialExpiredError,
)
from app.models import File, FileStatus, User, UserTier
from app.schemas import (
    ConfirmUploadRequest, ConfirmUploadResponse,
    UploadPermissionResponse, UploadRequestSchema,
)
from app import storage

router = APIRouter(prefix="/upload", tags=["Upload"])
logger = logging.getLogger(__name__)


@router.post("/request", response_model=UploadPermissionResponse, status_code=201)
async def request_upload(
    data: UploadRequestSchema,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Step 1 — Android sends filename, file_size, mime_type.
    FastAPI validates everything then returns a 30-min presigned PUT URL.
    File bytes never touch FastAPI.
    """
    # 1. Extension check (all tiers)
    ext = ("." + data.filename.rsplit(".", 1)[-1].lower()) if "." in data.filename else ""
    if ext in settings.BLOCKED_EXTENSIONS:
        # Increment platform-wide blocked upload counter.
        # Must use its OWN session and commit immediately — the main request
        # session will be rolled back when BlockedExtensionError is raised,
        # which would undo any writes made on that session.
        from sqlalchemy import update
        from app.models import PlatformStats
        async with AsyncSessionLocal() as counter_session:
            await counter_session.execute(
                update(PlatformStats)
                .where(PlatformStats.id == 1)
                .values(blocked_upload_attempts=PlatformStats.blocked_upload_attempts + 1)
            )
            await counter_session.commit()
        raise BlockedExtensionError(ext)

    # 2. Free-tier limits
    if current_user.tier == UserTier.FREE:
        if current_user.trial_expired:
            raise TrialExpiredError()
        if data.file_size > settings.FREE_MAX_FILE_BYTES:
            raise FileSizeLimitError()
        if current_user.daily_upload_bytes + data.file_size > settings.FREE_DAILY_UPLOAD_BYTES:
            raise DailyUploadLimitError()

    # 3. Storage quota (all tiers)
    quota = settings.storage_quota_bytes(current_user.tier.value)
    if current_user.storage_used_bytes + data.file_size > quota:
        raise StorageQuotaExceededError()

    # 4. Build B2 key and generate presigned URL
    stored_filename = storage.make_stored_filename(data.filename)
    b2_key          = storage.build_originals_key(current_user.id, stored_filename)
    upload_url      = storage.presigned_upload_url(b2_key, data.mime_type, data.file_size)

    # 5. Create PENDING file record
    now = datetime.now(timezone.utc)
    file_record = File(
        owner_id=current_user.id,
        original_filename=data.filename,
        stored_filename=stored_filename,
        file_extension=os.path.splitext(data.filename)[-1].lower() or "",
        mime_type=data.mime_type,
        size_bytes=data.file_size,
        b2_key=b2_key,
        status=FileStatus.PENDING,
        upload_confirmed=False,
        presigned_expires_at=now + timedelta(seconds=settings.B2_PRESIGNED_UPLOAD_EXPIRY),
    )
    db.add(file_record)
    await db.flush()

    return UploadPermissionResponse(
        file_id=file_record.id,
        upload_url=upload_url,
        b2_key=b2_key,
        expires_in=settings.B2_PRESIGNED_UPLOAD_EXPIRY,
    )


@router.post("/confirm", response_model=ConfirmUploadResponse)
async def confirm_upload(
    data: ConfirmUploadRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Step 2 — Android calls this after successfully uploading to B2.
    FastAPI verifies the file exists on B2, marks it ACTIVE, updates counters.
    """
    file_record = await db.get(File, data.file_id)
    if not file_record or file_record.owner_id != current_user.id:
        raise FileNotFoundError()

    # Idempotent — already confirmed
    if file_record.status == FileStatus.ACTIVE:
        return ConfirmUploadResponse(file_id=file_record.id)

    # Verify file actually landed on B2.
    #
    # storage.verify_file_exists() already raises the correct, SPECIFIC error:
    #   - UploadVerificationError (502, "UPLOAD_VERIFICATION_FAILED") only when
    #     B2 confirms the object genuinely isn't there — retrying the upload
    #     is the right fix.
    #   - StorageServiceError (502, "STORAGE_SERVICE_ERROR") for anything else —
    #     auth/permission failures, an expired or rotated B2 application key,
    #     a wrong bucket, a timeout, or a B2-side outage. None of those mean
    #     the file is missing, and retrying the upload won't fix them.
    #
    # Previously this was wrapped in `except Exception: raise
    # UploadVerificationError()`, which discarded that distinction and
    # reported every failure to the client as "verification failed, please
    # retry the upload" — even when the real cause had nothing to do with
    # the file being missing. Letting the specific exception propagate keeps
    # the correct error_code and makes the real cause visible in logs.
    #
    # storage.verify_file_exists() makes a real network call (HEAD) to B2
    # and is synchronous (boto3). Run it in a worker thread via
    # asyncio.to_thread so it doesn't block the event loop — otherwise a
    # single slow/hanging B2 call would stall every other request being
    # served by this worker process. Exceptions raised inside (including
    # UploadVerificationError / StorageServiceError) propagate through
    # normally once awaited.
    meta = await asyncio.to_thread(storage.verify_file_exists, file_record.b2_key)

    # Update file record
    file_record.status           = FileStatus.ACTIVE
    file_record.upload_confirmed = True
    if data.b2_file_id:
        file_record.b2_file_id   = data.b2_file_id
    if meta.get("size"):
        file_record.size_bytes   = meta["size"]
    db.add(file_record)

    # Update user storage counters
    from sqlalchemy import update
    from app.models import User as UserModel
    await db.execute(
        update(UserModel)
        .where(UserModel.id == current_user.id)
        .values(storage_used_bytes=UserModel.storage_used_bytes + file_record.size_bytes)
    )
    if current_user.tier == UserTier.FREE:
        await db.execute(
            update(UserModel)
            .where(UserModel.id == current_user.id)
            .values(daily_upload_bytes=UserModel.daily_upload_bytes + file_record.size_bytes)
        )

    await db.flush()

    # ── TEMP-TEST: notification smoke test — REMOVE AFTER TESTING ──────────
    # Fires a push the moment an upload is confirmed, purely so the FCM
    # pipeline can be verified right now instead of waiting for a scheduled
    # Celery job. Wrapped in try/except so a notification failure can NEVER
    # break the actual upload-confirm response — same "never fail the real
    # action over a notification" pattern used elsewhere in this codebase
    # (e.g. payments.py's trashed-file restore, users.py's avatar cleanup).
    #
    # notifications.push_file_uploaded() makes a real, synchronous, blocking
    # call to Firebase (firebase_admin's messaging.send_each — same shape as
    # storage.verify_file_exists()'s boto3 HEAD call below it in this same
    # file). Run it via asyncio.to_thread so a slow/hanging Firebase call
    # doesn't stall the event loop for every other request on this worker —
    # otherwise every confirm on this worker queues up behind it.
    try:
        from sqlalchemy import select as _select
        from app.models import DeviceToken
        from app import notifications
        tokens = list(await db.scalars(
            _select(DeviceToken.token).where(DeviceToken.user_id == current_user.id)
        ))
        sent = await asyncio.to_thread(
            notifications.push_file_uploaded, tokens, file_record.original_filename
        )
        logger.info(f"[TEMP-TEST] Upload push sent={sent}/{len(tokens)} user={current_user.id}")
    except Exception as exc:
        logger.warning(f"[TEMP-TEST] Failed to send upload notification: {exc}")
    # ── END TEMP-TEST ────────────────────────────────────────────────────────

    return ConfirmUploadResponse(file_id=file_record.id)