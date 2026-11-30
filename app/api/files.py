"""
app/api/files.py
─────────────────
File management: list, stream, delete, restore, trash.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, not_, or_, select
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
    TrashCategoryBreakdown, TrashListResponse,
)
from app import storage

router = APIRouter(prefix="/files", tags=["Files"])

# ── Category → mime_type filter mapping ───────────────────────────────────────
# These map the Android UI category names to SQL LIKE patterns on mime_type.
# NOTE: the "apps" category (APKs and archive/package formats) was removed
# per product decision — those files now simply fall outside all named
# categories and are returned only when no ?category= filter is applied.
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
}


def _apply_category_filter(query, category: Optional[str]):
    """
    Apply a mime_type WHERE clause to the query based on the category string.
    Returns the query unchanged if category is None or unrecognised.

    "other" is handled separately from the rest: every other category is a
    POSITIVE match ("mime_type IS LIKE this pattern"), but "other" means
    "doesn't match ANY named category" — a NOT(...) over the exact same
    patterns used by the four named categories below. Reusing the same
    patterns (rather than hand-maintaining a second list) guarantees the
    filtered list here always agrees with other_count/other_bytes in the
    storage and trash breakdowns — a file can never be missing from every
    count, or be double-counted in two of them.
    """
    if not category:
        return query

    key = category.lower()

    if key == "other":
        all_patterns = [p for patterns in _CATEGORY_FILTERS.values() for p in patterns]
        conditions = [File.mime_type.like(p) for p in all_patterns]
        return query.where(not_(or_(*conditions)))

    patterns = _CATEGORY_FILTERS.get(key)
    if not patterns:
        return query  # unknown category → return all (safe fallback)

    # Build OR conditions: mime_type LIKE 'image/%' OR mime_type LIKE 'video/%' ...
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
            "Accepted values: images, videos, audio, documents, other. "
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
      - other     → anything not matching the above four categories
                    (ZIP, APK, RAR, TAR, and any other unrecognised type)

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


@router.get("/trash", response_model=TrashListResponse)
async def list_trash(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    category: Optional[str] = Query(
        default=None,
        description=(
            "Filter by file category. "
            "Accepted values: images, videos, audio, documents, other. "
            "Omit to return all trashed files."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Trashed files (paid users, and free users whose trial is still running).

    A free user whose trial has EXPIRED always gets an empty list: their files
    were moved to trash by the trial-expiry job and are only recoverable by
    upgrading, not browsable here.

    Optional ?category= filter narrows results to a specific type, using the
    same mime_type rules as GET /files:
      - images    → image/* mime types
      - videos    → video/* mime types
      - audio     → audio/* mime types
      - documents → PDF, Word, Excel, PowerPoint, text files
      - other     → anything not matching the above four categories
                    (ZIP, APK, RAR, TAR, and any other unrecognised type) —
                    filtering by ?category=other returns exactly the files
                    counted in category_counts.other_count below

    Each file includes a stream_url — a signed URL the Android Trash screen
    can use to render previews/thumbnails for trashed items, same as GET
    /files. file_record.b2_key already points at the trash location for
    TRASH-status files (delete_file() rewrites it when moving to trash), so
    signing works exactly the same way as for active files. If signing fails
    for a given file, stream_url is simply null for that file — one bad key
    never breaks the whole list; the client can retry via GET
    /files/{id}/stream for that item.

    The response also includes `category_counts` — a per-category count AND
    byte-size total for trashed files (images/videos/audio/documents/other).
    This breakdown is ALWAYS computed across every trashed file, regardless
    of the ?category= filter applied to `files`/`total` above, so the
    Android Trash overview screen (5 category cards, each showing a count
    and a size) can be rendered from a single call. Drilling into one
    category is a second call with ?category= set, using `files` and
    `total` from that response as usual.
    """
    if not _can_use_trash(current_user):
        empty_counts = TrashCategoryBreakdown(
            images_bytes=0, images_count=0, videos_bytes=0, videos_count=0,
            audio_bytes=0, audio_count=0, documents_bytes=0, documents_count=0,
            other_bytes=0, other_count=0,
        )
        return TrashListResponse(
            files=[], total=0, page=page, page_size=page_size,
            category_counts=empty_counts,
        )

    query = select(File).where(File.owner_id == current_user.id, File.status == FileStatus.TRASH)
    query = _apply_category_filter(query, category)

    total     = await db.scalar(select(func.count()).select_from(query.subquery()))
    file_rows = list(await db.scalars(
        query.order_by(File.trashed_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ))

    file_responses = []
    for f in file_rows:
        response = FileResponse.model_validate(f)
        try:
            # f.b2_key already points at the trash-prefixed key — delete_file()
            # rewrites it to the trash location at the moment a file is trashed.
            response.stream_url = storage.signed_stream_url(f.b2_key)
        except Exception:
            # Never let a signing failure break the entire trash list.
            # The client can call GET /files/{id}/stream individually as fallback.
            response.stream_url = None
        file_responses.append(response)

    category_counts = await _trash_category_counts(db, current_user.id)

    return TrashListResponse(
        files=file_responses,
        total=total or 0, page=page, page_size=page_size,
        category_counts=category_counts,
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
    Delete a file — every tier moves it to trash first.
    - Free users → trash for FREE_TRASH_RETENTION_DAYS (7), then auto-deleted by Celery.
    - Paid users → trash for PAID_TRASH_RETENTION_DAYS (7), then auto-deleted by Celery.

    (Free users used to be deleted immediately and irreversibly.)

    A trashed file keeps counting toward storage_used_bytes until it is
    permanently deleted — by the nightly cleanup, or at once via
    DELETE /files/{id}/permanent — so deleting-and-reuploading cannot be used
    to hold more than the plan's quota in Backblaze.
    """
    file_record = await _get_owned_file(db, current_user.id, file_id)

    if file_record.status == FileStatus.TRASH:
        raise FileAlreadyInTrashError()
    if file_record.status != FileStatus.ACTIVE:
        raise FileNotFoundError()

    retention_days = (settings.FREE_TRASH_RETENTION_DAYS if current_user.tier == UserTier.FREE
                      else settings.PAID_TRASH_RETENTION_DAYS)
    trash_key = await asyncio.to_thread(
        storage.move_to_trash, current_user.id, file_record.stored_filename
    )
    now = datetime.now(timezone.utc)
    file_record.status         = FileStatus.TRASH
    file_record.b2_key         = trash_key
    file_record.trashed_at     = now
    file_record.trash_delete_at = now + timedelta(days=retention_days)
    db.add(file_record)
    await db.flush()
    return DeleteFileResponse(file_id=file_id, status="trashed",
                              message=f"File moved to trash. Will be permanently deleted in {retention_days} days.")


@router.post("/{file_id}/restore", response_model=RestoreFileResponse)
async def restore_file(
    file_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Restore a trashed file.

    Paid users and free users whose trial is still running can restore their own
    deleted files. A free user whose TRIAL HAS EXPIRED cannot — their files were
    moved to trash by the trial-expiry job and the only way back is to upgrade
    (which restores them all); letting them restore one by one would bypass that.
    """
    if not _can_use_trash(current_user):
        raise FileNotFoundError()

    file_record = await _get_owned_file(db, current_user.id, file_id)
    if file_record.status != FileStatus.TRASH:
        raise FileNotFoundError()

    originals_key             = await asyncio.to_thread(
        storage.restore_from_trash, current_user.id, file_record.stored_filename
    )
    file_record.status        = FileStatus.ACTIVE
    file_record.b2_key        = originals_key
    file_record.trashed_at    = None
    file_record.trash_delete_at = None
    db.add(file_record)
    await db.flush()
    return RestoreFileResponse(file_id=file_record.id, message="File restored successfully.")


@router.delete("/{file_id}/permanent", response_model=DeleteFileResponse)
async def permanent_delete_trashed_file(
    file_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Permanently delete a single trashed file right now — cannot be undone.

    - Paid users and free users whose trial is still running. A free user whose
      trial has EXPIRED gets 404 (same rule as POST /files/{id}/restore).
    - The target file must currently have status TRASH. Active files are
      untouched by this endpoint — call DELETE /files/{id} first to move a
      file to trash.
    - Has the exact same effect as the scheduled Celery trash-cleanup job
      (removes the object from B2's /trash/ location, marks the DB record
      DELETED, decrements storage_used_bytes) — this just triggers it
      immediately for one specific file instead of waiting up to 7 days.
      This is also how a user frees quota straight away, since trashed files
      keep counting toward storage_used_bytes.
    """
    if not _can_use_trash(current_user):
        raise FileNotFoundError()

    file_record = await _get_owned_file(db, current_user.id, file_id)
    if file_record.status != FileStatus.TRASH:
        raise FileNotFoundError()

    await asyncio.to_thread(storage.permanent_delete, file_record.b2_key)
    file_record.status = FileStatus.DELETED
    await _decrement_storage(db, current_user.id, file_record.size_bytes)
    db.add(file_record)
    await db.flush()

    return DeleteFileResponse(
        file_id=file_id, status="deleted",
        message="File permanently deleted.",
    )


# ── Helpers ───────────────────────────────────────────────────────────────────
def _can_use_trash(user: User) -> bool:
    """Everyone may browse / restore / permanently delete their own trash, EXCEPT a
    free user whose trial has expired (their only way back is upgrading)."""
    return not (user.tier == UserTier.FREE and user.trial_expired)


async def _get_owned_file(db, user_id: UUID, file_id: UUID) -> File:
    f = await db.get(File, file_id)
    if not f:
        raise FileNotFoundError()
    if f.owner_id != user_id:
        raise FileOwnershipError()
    return f


async def _trash_category_counts(db: AsyncSession, user_id: UUID) -> TrashCategoryBreakdown:
    """
    Count AND sum bytes of trashed files per category for one user, in a
    single query — used by GET /files/trash to populate the Android Trash
    overview screen (5 category cards, each with a count and a size) without
    requiring 5 separate API calls.

    Mirrors the mime_type rules AND the bytes+count query shape used by
    GET /users/me/storage's StorageCategoryBreakdown — the only difference
    is the WHERE clause (status == TRASH here vs ACTIVE there), and that
    other_bytes is derived from a fresh SUM(size_bytes) total rather than
    the user's storage_used_bytes counter, since trashed files don't count
    against that counter.
    """
    is_image    = File.mime_type.like("image/%")
    is_video    = File.mime_type.like("video/%")
    is_audio    = File.mime_type.like("audio/%")
    is_document = (
        File.mime_type.like("text/%")
        | File.mime_type.like("application/pdf")
        | File.mime_type.like("application/msword")
        | File.mime_type.like("application/vnd.openxmlformats-officedocument%")
        | File.mime_type.like("application/vnd.ms-%")
    )

    result = await db.execute(
        select(
            func.coalesce(func.sum(case((is_image, File.size_bytes), else_=0)), 0).label("images_bytes"),
            func.count(case((is_image, File.id))).label("images_count"),

            func.coalesce(func.sum(case((is_video, File.size_bytes), else_=0)), 0).label("videos_bytes"),
            func.count(case((is_video, File.id))).label("videos_count"),

            func.coalesce(func.sum(case((is_audio, File.size_bytes), else_=0)), 0).label("audio_bytes"),
            func.count(case((is_audio, File.id))).label("audio_count"),

            func.coalesce(func.sum(case((is_document, File.size_bytes), else_=0)), 0).label("documents_bytes"),
            func.count(case((is_document, File.id))).label("documents_count"),

            func.coalesce(func.sum(File.size_bytes), 0).label("total_bytes"),
            func.count(File.id).label("total_count"),
        )
        .where(File.owner_id == user_id, File.status == FileStatus.TRASH)
    )
    row = result.one()

    named_bytes = row.images_bytes + row.videos_bytes + row.audio_bytes + row.documents_bytes
    other_bytes = max(0, row.total_bytes - named_bytes)

    named_count = row.images_count + row.videos_count + row.audio_count + row.documents_count
    other_count = max(0, row.total_count - named_count)

    return TrashCategoryBreakdown(
        images_bytes=row.images_bytes,
        images_count=row.images_count,
        videos_bytes=row.videos_bytes,
        videos_count=row.videos_count,
        audio_bytes=row.audio_bytes,
        audio_count=row.audio_count,
        documents_bytes=row.documents_bytes,
        documents_count=row.documents_count,
        other_bytes=other_bytes,
        other_count=other_count,
    )


async def _decrement_storage(db, user_id: UUID, bytes_removed: int) -> None:
    from sqlalchemy import update
    from app.models import User as UserModel
    await db.execute(
        update(UserModel)
        .where(UserModel.id == user_id)
        .values(storage_used_bytes=UserModel.storage_used_bytes - bytes_removed)
    )