"""
app/api/files.py
─────────────────
File management: list, stream, delete, restore, trash.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.exceptions import (
    FileAlreadyInTrashError, FileNotFoundError, FileOwnershipError,
)
from app.models import File, FileStatus, User, UserTier
from app.schemas import (
    DeleteFileResponse, FileListResponse, FileResponse,
    RestoreFileResponse, StreamUrlResponse,
)
from app import storage

router = APIRouter(prefix="/files", tags=["Files"])

# ── Category → mime_type filter mapping ───────────────────────────────────────
# These map the Android UI category names to SQL LIKE patterns on mime_type.
# "apps" covers APKs and common archive/package formats.
# None means no mime_type filter — return all file types.
_CATEGORY_FILTERS: dict[str, list[str]] = {
    "images":    ["image/%"],
    "videos":    ["video/%"],
    "audio":     ["audio/%"],
    "documents": [
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument%",
        "application/vnd.ms-%",
        "text/%",
    ],
    "apps": [
        "application/zip",
        "application/x-zip-compressed",
        "application/vnd.android.package-archive",
        "application/octet-stream",
        "application/x-rar-compressed",
        "application/x-tar",
        "application/gzip",
    ],
}


def _apply_category_filter(query, category: Optional[str]):
    """
    Apply a mime_type WHERE clause to the query based on the category string.
    Returns the query unchanged if category is None or unrecognised.
    """
    if not category:
        return query

    key = category.lower()
    patterns = _CATEGORY_FILTERS.get(key)
    if not patterns:
        return query  # unknown category → return all (safe fallback)

    # Build OR conditions: mime_type LIKE 'image/%' OR mime_type LIKE 'video/%' ...
    from sqlalchemy import or_
    conditions = [File.mime_type.like(p) for p in patterns]
    return query.where(or_(*conditions))


@router.get("", response_model=FileListResponse)
async def list_files(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    category: Optional[str] = Query(
        default=None,
        description=(
            "Filter by file category. "
            "Accepted values: images, videos, audio, documents, apps. "
            "Omit to return all files."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Paginated list of active files for the authenticated user.

    Optional ?category= filter narrows results to a specific type:
      - images    → image/* mime types
      - videos    → video/* mime types
      - audio     → audio/* mime types
      - documents → PDF, Word, Excel, PowerPoint, text files
      - apps      → ZIP, APK, RAR, TAR, and other archive/package formats

    Each file includes a stream_url — a 15-min signed URL the Android app
    can pass directly to Glide/Coil (images) or ExoPlayer (videos).
    URL signing is pure local HMAC — no network call to B2.
    If a URL expires (403), re-fetch this endpoint to get fresh URLs.
    """
    base_query = select(File).where(
        File.owner_id == current_user.id,
        File.status   == FileStatus.ACTIVE,
    )
    base_query = _apply_category_filter(base_query, category)

    total     = await db.scalar(select(func.count()).select_from(base_query.subquery()))
    file_rows = list(await db.scalars(
        base_query.order_by(File.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ))

    file_responses = []
    for f in file_rows:
        response = FileResponse.model_validate(f)
        try:
            response.stream_url = storage.signed_stream_url(f.b2_key)
        except Exception:
            # Never let a signing failure break the entire list.
            # The client can call GET /files/{id}/stream individually as fallback.
            response.stream_url = None
        file_responses.append(response)

    return FileListResponse(
        files=file_responses,
        total=total or 0, page=page, page_size=page_size,
    )


@router.get("/trash", response_model=FileListResponse)
async def list_trash(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    category: Optional[str] = Query(
        default=None,
        description=(
            "Filter by file category. "
            "Accepted values: images, videos, audio, documents, apps. "
            "Omit to return all trashed files."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Trashed files (paid users only — free users get permanent delete).

    Optional ?category= filter narrows results to a specific type, using the
    same mime_type rules as GET /files:
      - images    → image/* mime types
      - videos    → video/* mime types
      - audio     → audio/* mime types
      - documents → PDF, Word, Excel, PowerPoint, text files
      - apps      → ZIP, APK, RAR, TAR, and other archive/package formats

    stream_url is intentionally not generated here — trash files are not
    displayed in the main app UI and do not need signed URLs.
    """
    if current_user.tier == UserTier.FREE:
        return FileListResponse(files=[], total=0, page=page, page_size=page_size)

    query = select(File).where(File.owner_id == current_user.id, File.status == FileStatus.TRASH)
    query = _apply_category_filter(query, category)

    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    files = await db.scalars(
        query.order_by(File.trashed_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )
    return FileListResponse(
        files=[FileResponse.model_validate(f) for f in files],
        total=total or 0, page=page, page_size=page_size,
    )


@router.get("/{file_id}/stream", response_model=StreamUrlResponse)
async def get_stream_url(
    file_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Generate a 15-min signed streaming URL.
    Android uses this URL directly — FastAPI not involved in the actual stream.
    If the URL expires (403 from B2), just call this endpoint again.
    """
    file_record = await _get_owned_file(db, current_user.id, file_id)

    if file_record.status == FileStatus.ACTIVE:
        b2_key = file_record.b2_key
    elif file_record.status == FileStatus.TRASH:
        b2_key = storage.build_trash_key(current_user.id, file_record.stored_filename)
    else:
        raise FileNotFoundError()

    return StreamUrlResponse(
        file_id=file_record.id,
        stream_url=storage.signed_stream_url(b2_key),
        expires_in=settings.B2_SIGNED_STREAM_EXPIRY,
        content_type=file_record.mime_type,
        file_size_bytes=file_record.size_bytes,
    )


@router.delete("/{file_id}", response_model=DeleteFileResponse)
async def delete_file(
    file_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Delete a file.
    - Free users → permanent delete immediately, cannot be undone.
    - Paid users → moves to trash for 7 days, then auto-deleted by Celery.
    """
    file_record = await _get_owned_file(db, current_user.id, file_id)

    if file_record.status == FileStatus.TRASH:
        raise FileAlreadyInTrashError()
    if file_record.status != FileStatus.ACTIVE:
        raise FileNotFoundError()

    if current_user.tier == UserTier.FREE:
        storage.permanent_delete(file_record.b2_key)
        file_record.status = FileStatus.DELETED
        await _decrement_storage(db, current_user.id, file_record.size_bytes)
        db.add(file_record)
        await db.flush()
        return DeleteFileResponse(file_id=file_id, status="deleted",
                                  message="File permanently deleted.")
    else:
        trash_key = storage.move_to_trash(current_user.id, file_record.stored_filename)
        now = datetime.now(timezone.utc)
        file_record.status         = FileStatus.TRASH
        file_record.b2_key         = trash_key
        file_record.trashed_at     = now
        file_record.trash_delete_at = now + timedelta(days=settings.PAID_TRASH_RETENTION_DAYS)
        db.add(file_record)
        await db.flush()
        return DeleteFileResponse(file_id=file_id, status="trashed",
                                  message="File moved to trash. Will be permanently deleted in 7 days.")


@router.post("/{file_id}/restore", response_model=RestoreFileResponse)
async def restore_file(
    file_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Restore a trashed file (paid users only)."""
    if current_user.tier == UserTier.FREE:
        raise FileNotFoundError()

    file_record = await _get_owned_file(db, current_user.id, file_id)
    if file_record.status != FileStatus.TRASH:
        raise FileNotFoundError()

    originals_key             = storage.restore_from_trash(current_user.id, file_record.stored_filename)
    file_record.status        = FileStatus.ACTIVE
    file_record.b2_key        = originals_key
    file_record.trashed_at    = None
    file_record.trash_delete_at = None
    db.add(file_record)
    await db.flush()
    return RestoreFileResponse(file_id=file_record.id, message="File restored successfully.")


# ── Helpers ───────────────────────────────────────────────────────────────────
async def _get_owned_file(db, user_id: UUID, file_id: UUID) -> File:
    f = await db.get(File, file_id)
    if not f:
        raise FileNotFoundError()
    if f.owner_id != user_id:
        raise FileOwnershipError()
    return f


async def _decrement_storage(db, user_id: UUID, bytes_removed: int) -> None:
    from sqlalchemy import update
    from app.models import User as UserModel
    await db.execute(
        update(UserModel)
        .where(UserModel.id == user_id)
        .values(storage_used_bytes=UserModel.storage_used_bytes - bytes_removed)
    )