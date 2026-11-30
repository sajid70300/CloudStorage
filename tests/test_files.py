"""
tests/test_files.py
────────────────────
Tests for:
  GET    /api/v1/files                  — list active files
  GET    /api/v1/files/trash            — list trashed files
  GET    /api/v1/files/{id}/stream      — get signed streaming URL
  DELETE /api/v1/files/{id}             — delete file
  POST   /api/v1/files/{id}/restore     — restore from trash
  DELETE /api/v1/files/{id}/permanent   — permanently delete a trashed file

Covers:
  - List files pagination
  - List files: stream_url present and populated for active files
  - Trash list: stream_url present and populated for trashed files too
  - Trash list: free users with a running trial see their own trash; a free user
    whose trial has EXPIRED always gets an empty list
  - Trash list: category_counts breakdown (images/videos/audio/documents/other)
    is always present, correctly tallied with BOTH counts and byte-size totals,
    excludes ACTIVE files, isolated per user, and unaffected by the ?category=
    filter on files/total
  - Stream URL generation (with CDN domain rewrite)
  - Stream URL: wrong owner rejected
  - Delete: free user = moves to /trash/ for 7 days (no longer permanent), keeps
    counting toward storage until permanently deleted
  - Delete: paid user = moves to /trash/, sets trash_delete_at
  - Delete: already-trashed file returns 409
  - Restore: paid user can restore from trash
  - Restore: free user (trial running) can restore; trial-expired free user cannot (404)
  - Restore: file must be in trash to restore
  - Permanent delete: paid user can permanently delete a trashed file (calls B2 delete)
  - Permanent delete: decrements storage_used_bytes
  - Permanent delete: free user (trial running) can, and frees quota at once;
    trial-expired free user cannot (404)
  - Permanent delete: file must be in trash first (404 for active files)
  - Permanent delete: nonexistent file returns 404
  - Permanent delete: wrong owner returns 403
  - All endpoints require auth
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
import uuid

import pytest

from conftest import (
    ONE_MB,
    _auth_headers, _create_file, _create_user,
    client, db_session,
)
from app.models import FileStatus, UserTier

# Reusable signed URL that the mock B2 client returns
MOCK_STREAM_URL = "https://cdn.example.com/file?sig=abc"


def _b2_stream_mock():
    """Mock B2 client where generate_presigned_url always returns a signed URL."""
    m = MagicMock()
    m.generate_presigned_url.return_value = MOCK_STREAM_URL
    return m


# ═══════════════════════════════════════════════════════════════════════════════
# List Files
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_list_files_returns_only_active(client, db_session):
    """List endpoint only returns ACTIVE files, not PENDING/TRASH/DELETED."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    f_active  = await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)
    f_pending = await _create_file(db_session, owner=user, status=FileStatus.PENDING)
    f_trash   = await _create_file(db_session, owner=user, status=FileStatus.TRASH)

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    ids = [f["id"] for f in body["files"]]
    assert str(f_active.id)  in ids
    assert str(f_pending.id) not in ids
    assert str(f_trash.id)   not in ids


@pytest.mark.asyncio
async def test_list_files_only_returns_own_files(client, db_session):
    """User A cannot see User B's files."""
    user_a = await _create_user(db_session, uid=f"uid-la-{__import__('uuid').uuid4().hex[:6]}", email=f"la-{__import__('uuid').uuid4().hex[:6]}@gmail.com")
    user_b = await _create_user(db_session, uid=f"uid-lb-{__import__('uuid').uuid4().hex[:6]}", email=f"lb-{__import__('uuid').uuid4().hex[:6]}@gmail.com")
    await _create_file(db_session, owner=user_b)

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files", headers=_auth_headers(user_a))

    assert resp.status_code == 200
    assert resp.json()["total"] == 0


@pytest.mark.asyncio
async def test_list_files_pagination(client, db_session):
    """Pagination: page_size and total are correct."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    for _ in range(5):
        await _create_file(db_session, owner=user)

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?page=1&page_size=3", headers=_auth_headers(user))

    body = resp.json()
    assert body["total"]      == 5
    assert len(body["files"]) == 3
    assert body["page"]       == 1
    assert body["page_size"]  == 3


@pytest.mark.asyncio
async def test_list_files_stream_url_populated(client, db_session):
    """Every active file in the list must have stream_url populated."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)
    await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    for f in resp.json()["files"]:
        # Assert stream_url is present and is a non-empty string.
        # We do not assert the exact URL value because signed_stream_url()
        # may rewrite the host via CDN_BASE_URL depending on env config.
        assert f["stream_url"] is not None
        assert isinstance(f["stream_url"], str)
        assert len(f["stream_url"]) > 0


@pytest.mark.asyncio
async def test_list_files_signing_failure_returns_null_stream_url(client, db_session):
    """If B2 signing fails for a file, stream_url is null — list still returns."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)

    broken_mock = MagicMock()
    broken_mock.generate_presigned_url.side_effect = Exception("B2 signing error")

    with patch("app.storage.get_b2_client", return_value=broken_mock):
        resp = await client.get("/api/v1/files", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    assert resp.json()["files"][0]["stream_url"] is None


@pytest.mark.asyncio
async def test_list_files_requires_auth(client):
    resp = await client.get("/api/v1/files")
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# Trash List
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_trash_list_returns_trashed_files_for_paid_user(client, db_session):
    """Paid users can see their trashed files."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    f    = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))
    assert resp.status_code == 200
    ids = [x["id"] for x in resp.json()["files"]]
    assert str(f.id) in ids


@pytest.mark.asyncio
async def test_trash_list_includes_category_counts_field(client, db_session):
    """Every trash response must include a category_counts object with all
    5 count fields AND 5 byte-size fields — this is what the Android Trash
    overview screen reads to render its 5 category cards (count + size)."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert "category_counts" in body
    for field in ("images_count", "videos_count", "audio_count",
                  "documents_count", "other_count",
                  "images_bytes", "videos_bytes", "audio_bytes",
                  "documents_bytes", "other_bytes"):
        assert field in body["category_counts"], f"{field} missing from category_counts"


@pytest.mark.asyncio
async def test_trash_list_category_counts_match_trashed_files(client, db_session):
    """category_counts must correctly tally trashed files by mime type —
    both the count AND the byte-size total for each category."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    for mime in ("image/jpeg", "image/png", "video/mp4", "application/pdf", "application/zip"):
        await _create_file(
            db_session, owner=user, status=FileStatus.TRASH, mime_type=mime,
            size_bytes=ONE_MB,
            trashed_at=now, trash_delete_at=now + timedelta(days=7),
        )

    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))
    assert resp.status_code == 200
    counts = resp.json()["category_counts"]
    assert counts["images_count"]    == 2
    assert counts["videos_count"]    == 1
    assert counts["audio_count"]     == 0
    assert counts["documents_count"] == 1
    # application/zip has no category of its own anymore ("apps" removed) —
    # it must roll into other_count.
    assert counts["other_count"]     == 1

    # Byte totals must match — 1 MB per file in this test.
    assert counts["images_bytes"]    == 2 * ONE_MB
    assert counts["videos_bytes"]    == 1 * ONE_MB
    assert counts["audio_bytes"]     == 0
    assert counts["documents_bytes"] == 1 * ONE_MB
    assert counts["other_bytes"]     == 1 * ONE_MB


@pytest.mark.asyncio
async def test_trash_list_category_bytes_sum_varying_sizes(client, db_session):
    """category_counts byte totals must correctly SUM sizes, not just count
    files — verified with different-sized files in the same category."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        size_bytes=3 * ONE_MB, trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/png",
        size_bytes=7 * ONE_MB, trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))
    assert resp.status_code == 200
    counts = resp.json()["category_counts"]
    assert counts["images_count"] == 2
    assert counts["images_bytes"] == 10 * ONE_MB


@pytest.mark.asyncio
async def test_trash_list_category_counts_ignore_category_query_param(client, db_session):
    """category_counts must ALWAYS reflect every trashed file, even when
    ?category= narrows down the `files`/`total` fields in the same response.
    This is what lets the app build the 5-card overview and a filtered
    list from the very same field, without 5 separate calls."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="video/mp4",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash?category=images", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    # `files`/`total` ARE filtered to images only...
    assert body["total"] == 1
    # ...but category_counts still reports BOTH categories.
    assert body["category_counts"]["images_count"] == 1
    assert body["category_counts"]["videos_count"] == 1


@pytest.mark.asyncio
async def test_trash_list_category_counts_exclude_active_files(client, db_session):
    """An ACTIVE file must never be counted in category_counts — only
    files with status=TRASH count towards the Trash screen."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    await _create_file(db_session, owner=user, mime_type="image/jpeg")  # ACTIVE by default
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))
    assert resp.status_code == 200
    assert resp.json()["category_counts"]["images_count"] == 1


@pytest.mark.asyncio
async def test_trash_list_category_counts_isolated_per_user(client, db_session):
    """User A's trashed files must never appear in User B's category_counts."""
    user_a = await _create_user(db_session, tier=UserTier.CLASSIC,
                                 uid=f"uid-ta-{uuid.uuid4().hex[:6]}",
                                 email=f"ta-{uuid.uuid4().hex[:6]}@gmail.com")
    user_b = await _create_user(db_session, tier=UserTier.CLASSIC,
                                 uid=f"uid-tb-{uuid.uuid4().hex[:6]}",
                                 email=f"tb-{uuid.uuid4().hex[:6]}@gmail.com")
    now = datetime.now(timezone.utc)
    await _create_file(
        db_session, owner=user_b, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user_a))
    assert resp.status_code == 200
    counts = resp.json()["category_counts"]
    assert counts["images_count"] == 0
    assert all(v == 0 for v in counts.values())


@pytest.mark.asyncio
async def test_trash_list_stream_url_populated(client, db_session):
    """Every trashed file in the list must have stream_url populated, so the
    Android Trash screen can render previews/thumbnails for trashed items."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    for f in resp.json()["files"]:
        # Exact URL value isn't asserted — signed_stream_url() may rewrite
        # the host via CDN_BASE_URL depending on env config.
        assert f["stream_url"] is not None
        assert isinstance(f["stream_url"], str)
        assert len(f["stream_url"]) > 0


@pytest.mark.asyncio
async def test_trash_list_signing_failure_returns_null_stream_url(client, db_session):
    """If B2 signing fails for a trashed file, stream_url is null for that
    file — one bad key must not break the whole trash list."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    broken_mock = MagicMock()
    broken_mock.generate_presigned_url.side_effect = Exception("B2 signing error")

    with patch("app.storage.get_b2_client", return_value=broken_mock):
        resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    assert resp.json()["files"][0]["stream_url"] is None


@pytest.mark.asyncio
async def test_trash_list_always_empty_for_trial_expired_free_user(client, db_session):
    """A free user whose trial has EXPIRED gets an empty trash list (their files
    are only recoverable by upgrading), including a fully-zeroed category_counts
    breakdown. A free user with a running trial sees their own trash instead."""
    user = await _create_user(db_session, tier=UserTier.FREE, trial_expired=True)
    now  = datetime.now(timezone.utc)
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 0
    assert all(v == 0 for v in body["category_counts"].values())


@pytest.mark.asyncio
async def test_trash_list_category_filter_images_returns_only_images(client, db_session):
    """?category= must work on the trash list the same way it works on the
    active files list — narrowing results to one mime category."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    img  = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    vid  = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="video/mp4",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash?category=images", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    ids  = [f["id"] for f in body["files"]]
    assert str(img.id) in ids
    assert str(vid.id) not in ids
    assert body["total"] == 1


@pytest.mark.asyncio
async def test_trash_list_no_category_returns_all_trashed_files(client, db_session):
    """Omitting ?category= on trash must return every trashed file, as before."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    img  = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    vid  = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="video/mp4",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    ids  = [f["id"] for f in body["files"]]
    assert str(img.id) in ids
    assert str(vid.id) in ids
    assert body["total"] == 2


@pytest.mark.asyncio
async def test_trash_list_category_apps_removed_falls_back_to_all(client, db_session):
    """The 'apps' category has been removed from _CATEGORY_FILTERS. It is
    now an unrecognised category string, so per the existing safe-fallback
    rule it must return ALL trashed files rather than erroring or filtering
    anything out."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    zip_f = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="application/zip",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    doc_f = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="application/pdf",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash?category=apps", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    ids  = [f["id"] for f in body["files"]]
    assert str(zip_f.id) in ids
    assert str(doc_f.id) in ids
    assert body["total"] == 2


@pytest.mark.asyncio
async def test_trash_list_category_filter_other_returns_only_uncategorised(client, db_session):
    """?category=other on the trash list must return only files that
    don't match images/videos/audio/documents — the same rule as GET
    /files — while excluding trashed files that DO belong to a named
    category."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    zip_f = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="application/zip",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    img_f = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash?category=other", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    ids  = [f["id"] for f in body["files"]]
    assert str(zip_f.id) in ids
    assert str(img_f.id) not in ids
    assert body["total"] == 1


@pytest.mark.asyncio
async def test_trash_list_category_other_filter_matches_other_count(client, db_session):
    """The number of files returned by ?category=other must exactly equal
    category_counts.other_count in that SAME response — the filtered list
    and the reported count can never disagree, since both are derived
    from the same mime_type patterns."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    for mime in ("application/zip", "application/vnd.android.package-archive",
                 "application/x-custom-unknown"):
        await _create_file(
            db_session, owner=user, status=FileStatus.TRASH, mime_type=mime,
            size_bytes=ONE_MB,
            trashed_at=now, trash_delete_at=now + timedelta(days=7),
        )
    # A couple of named-category files that must NOT be counted as other.
    await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash?category=other", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 3
    assert body["category_counts"]["other_count"] == 3
    assert body["total"] == body["category_counts"]["other_count"]
    # 3 "other" files at 1 MB each — the image file must NOT be included.
    assert body["category_counts"]["other_bytes"] == 3 * ONE_MB


@pytest.mark.asyncio
async def test_trash_list_category_filter_other_is_case_insensitive(client, db_session):
    """?category=OTHER on the trash list must behave identically to
    ?category=other."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    zip_f = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="application/zip",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash?category=OTHER", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    ids  = [f["id"] for f in body["files"]]
    assert str(zip_f.id) in ids
    assert body["total"] == 1


@pytest.mark.asyncio
async def test_trash_list_category_filter_does_not_leak_active_files(client, db_session):
    """An ACTIVE file matching the category must never appear in the
    trash list, regardless of ?category= filtering."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    now  = datetime.now(timezone.utc)
    active_img = await _create_file(db_session, owner=user, mime_type="image/jpeg")  # status defaults to ACTIVE
    trashed_img = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, mime_type="image/jpeg",
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.get("/api/v1/files/trash?category=images", headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    ids  = [f["id"] for f in body["files"]]
    assert str(trashed_img.id) in ids
    assert str(active_img.id) not in ids
    assert body["total"] == 1


# ═══════════════════════════════════════════════════════════════════════════════
# Streaming URL
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_stream_url_returns_signed_url(client, db_session):
    """Stream endpoint returns a signed URL with correct metadata."""
    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(db_session, owner=user, size_bytes=5 * ONE_MB)

    mock_client = MagicMock()
    mock_client.generate_presigned_url.return_value = "https://cdn.example.com/file?sig=abc"

    with patch("app.storage.get_b2_client", return_value=mock_client):
        resp = await client.get(f"/api/v1/files/{file.id}/stream",
                                headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "stream_url"            in body
    assert body["expires_in"]      > 0     # signed URL has an expiry
    assert body["content_type"]    == "image/jpeg"
    assert body["file_size_bytes"] == 5 * ONE_MB


@pytest.mark.asyncio
async def test_stream_url_wrong_owner_rejected(client, db_session):
    """User B cannot get a streaming URL for User A's file."""
    user_a = await _create_user(db_session, uid="uid-sa", email="sa@gmail.com")
    user_b = await _create_user(db_session, uid="uid-sb", email="sb@gmail.com")
    file   = await _create_file(db_session, owner=user_a)

    resp = await client.get(f"/api/v1/files/{file.id}/stream",
                            headers=_auth_headers(user_b))
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_stream_url_nonexistent_file_returns_404(client, db_session):
    user = await _create_user(db_session)
    resp = await client.get(f"/api/v1/files/{__import__('uuid').uuid4()}/stream",
                            headers=_auth_headers(user))
    assert resp.status_code == 404


# ═══════════════════════════════════════════════════════════════════════════════
# Delete File
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_free_user_delete_moves_to_trash_for_7_days(client, db_session):
    """
    Free users no longer lose a file instantly: it moves to /trash/ and is
    deleted automatically after FREE_TRASH_RETENTION_DAYS (7).
    """
    from datetime import timedelta
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models import File

    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=ONE_MB)
    file = await _create_file(db_session, owner=user, size_bytes=ONE_MB)

    mock_b2 = MagicMock()
    before = datetime.now(timezone.utc)
    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "trashed"
    assert "7 days" in body["message"]

    # moved (copy then delete of the ORIGINAL key), not permanently removed
    mock_b2.copy_object.assert_called_once()
    assert mock_b2.copy_object.call_args.kwargs["Key"].startswith("trash/")
    deleted_key = mock_b2.delete_object.call_args.kwargs["Key"]
    assert deleted_key.startswith("originals/")

    async with AsyncSessionLocal() as s:
        f = await s.get(File, file.id)
        assert f.status == FileStatus.TRASH
        assert f.b2_key.startswith("trash/")
        due = f.trash_delete_at if f.trash_delete_at.tzinfo else f.trash_delete_at.replace(tzinfo=timezone.utc)
        assert abs((due - (before + timedelta(days=settings.FREE_TRASH_RETENTION_DAYS))).total_seconds()) < 60


@pytest.mark.asyncio
async def test_free_user_trashed_file_still_counts_toward_storage(client, db_session):
    """
    A trashed file keeps counting toward the 25 GB until it is permanently deleted
    (same as paid users) — so delete-and-reupload cannot be used to hold more than
    the quota in Backblaze.
    """
    from app.database import AsyncSessionLocal
    from app.models import User

    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=ONE_MB)
    file = await _create_file(db_session, owner=user, size_bytes=ONE_MB)

    with patch("app.storage.get_b2_client", return_value=MagicMock()):
        await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user))

    async with AsyncSessionLocal() as s:
        assert (await s.get(User, user.id)).storage_used_bytes == ONE_MB       # unchanged


@pytest.mark.asyncio
async def test_free_user_sees_their_trash_and_it_leaves_the_active_list(client, db_session):
    user = await _create_user(db_session, tier=UserTier.FREE)
    keep = await _create_file(db_session, owner=user)
    gone = await _create_file(db_session, owner=user)

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        await client.delete(f"/api/v1/files/{gone.id}", headers=_auth_headers(user))
        trash  = (await client.get("/api/v1/files/trash", headers=_auth_headers(user))).json()
        active = (await client.get("/api/v1/files", headers=_auth_headers(user))).json()

    assert [f["id"] for f in trash["files"]] == [str(gone.id)] and trash["total"] == 1
    assert [f["id"] for f in active["files"]] == [str(keep.id)]


@pytest.mark.asyncio
async def test_free_user_delete_restore_roundtrip_keeps_the_file(client, db_session):
    from app.database import AsyncSessionLocal
    from app.models import File

    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=ONE_MB)
    file = await _create_file(db_session, owner=user, size_bytes=ONE_MB)

    with patch("app.storage.get_b2_client", return_value=MagicMock()):
        d = await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user))
        r = await client.post(f"/api/v1/files/{file.id}/restore", headers=_auth_headers(user))

    assert d.json()["status"] == "trashed" and r.status_code == 200, r.text
    async with AsyncSessionLocal() as s:
        f = await s.get(File, file.id)
        assert f.status == FileStatus.ACTIVE and f.b2_key.startswith("originals/")
        assert f.trashed_at is None and f.trash_delete_at is None


@pytest.mark.asyncio
async def test_deleting_an_already_trashed_free_file_returns_409(client, db_session):
    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(db_session, owner=user)
    with patch("app.storage.get_b2_client", return_value=MagicMock()):
        await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user))
        again = await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user))
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_paid_user_delete_moves_to_trash(client, db_session):
    """Paid user delete moves file to /trash/ and sets trash_delete_at = now + 7 days."""
    from app.database import AsyncSessionLocal
    from app.models import File

    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    file = await _create_file(db_session, owner=user)

    mock_b2 = MagicMock()
    mock_b2.copy_object.return_value   = {}
    mock_b2.delete_object.return_value = {}

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete(f"/api/v1/files/{file.id}",
                                   headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "trashed"

    async with AsyncSessionLocal() as s:
        f = await s.get(File, file.id)
        assert f.status             == FileStatus.TRASH
        assert f.trashed_at         is not None
        assert f.trash_delete_at    is not None
        delta = f.trash_delete_at - f.trashed_at
        assert 6 <= delta.days <= 7


@pytest.mark.asyncio
async def test_paid_user_delete_b2_key_updated_to_trash_path(client, db_session):
    """After trash, the stored b2_key must point to /trash/ not /originals/."""
    from app.database import AsyncSessionLocal
    from app.models import File

    user = await _create_user(db_session, tier=UserTier.PREMIUM)
    file = await _create_file(db_session, owner=user)
    assert file.b2_key.startswith("originals/")

    trash_key = f"trash/{user.id}/{file.stored_filename}"
    mock_b2 = MagicMock()
    mock_b2.copy_object.return_value   = {}
    mock_b2.delete_object.return_value = {}

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        with patch("app.storage.build_trash_key", return_value=trash_key):
            await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user))

    async with AsyncSessionLocal() as s:
        f = await s.get(File, file.id)
        assert f.b2_key.startswith("trash/")


@pytest.mark.asyncio
async def test_delete_already_trashed_file_returns_409(client, db_session):
    """Deleting a file that is already in trash must return 409."""
    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )

    resp = await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user))
    assert resp.status_code == 409, resp.text
    assert resp.json()["error_code"] == "FILE_IN_TRASH"


@pytest.mark.asyncio
async def test_delete_nonexistent_file_returns_404(client, db_session):
    user = await _create_user(db_session)
    resp = await client.delete(f"/api/v1/files/{__import__('uuid').uuid4()}",
                               headers=_auth_headers(user))
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_wrong_owner_returns_403(client, db_session):
    """User B cannot delete User A's file."""
    user_a = await _create_user(db_session, uid=f"uid-da-{__import__('uuid').uuid4().hex[:6]}", email=f"da-{__import__('uuid').uuid4().hex[:6]}@gmail.com")
    user_b = await _create_user(db_session, uid=f"uid-db-{__import__('uuid').uuid4().hex[:6]}", email=f"db-{__import__('uuid').uuid4().hex[:6]}@gmail.com")
    file   = await _create_file(db_session, owner=user_a)

    resp = await client.delete(f"/api/v1/files/{file.id}", headers=_auth_headers(user_b))
    assert resp.status_code == 403


# ═══════════════════════════════════════════════════════════════════════════════
# Restore File
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_paid_user_can_restore_from_trash(client, db_session):
    """Paid user restore moves file from /trash/ back to /originals/."""
    from app.database import AsyncSessionLocal
    from app.models import File

    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=5),
    )

    orig_key = f"originals/{user.id}/{file.stored_filename}"
    mock_b2  = MagicMock()
    mock_b2.copy_object.return_value   = {}
    mock_b2.delete_object.return_value = {}

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        with patch("app.storage.restore_from_trash", return_value=orig_key):
            resp = await client.post(f"/api/v1/files/{file.id}/restore",
                                     headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text

    async with AsyncSessionLocal() as s:
        f = await s.get(File, file.id)
        assert f.status          == FileStatus.ACTIVE
        assert f.trashed_at      is None
        assert f.trash_delete_at is None


@pytest.mark.asyncio
async def test_free_user_with_running_trial_can_restore(client, db_session):
    """A free user can restore a file THEY deleted (trial still running)."""
    from app.database import AsyncSessionLocal
    from app.models import File

    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.FREE)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    orig_key = f"originals/{user.id}/{file.stored_filename}"
    with patch("app.storage.restore_from_trash", return_value=orig_key):
        resp = await client.post(f"/api/v1/files/{file.id}/restore", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    async with AsyncSessionLocal() as s:
        assert (await s.get(File, file.id)).status == FileStatus.ACTIVE


@pytest.mark.asyncio
async def test_trial_expired_free_user_cannot_restore_one_by_one(client, db_session):
    """
    After the trial expires the trial-expiry job moves ALL files to trash and the
    only way back is upgrading (which restores them all). Restoring one by one
    would bypass that — and the nightly job would just trash them again.
    """
    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.FREE, trial_expired=True)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=7),
    )
    with patch("app.storage.restore_from_trash") as restore:
        resp = await client.post(f"/api/v1/files/{file.id}/restore", headers=_auth_headers(user))
    assert resp.status_code == 404
    restore.assert_not_called()


@pytest.mark.asyncio
async def test_restore_active_file_returns_404(client, db_session):
    """Cannot restore a file that isn't in trash."""
    user = await _create_user(db_session, tier=UserTier.PREMIUM)
    file = await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)
    resp = await client.post(f"/api/v1/files/{file.id}/restore",
                             headers=_auth_headers(user))
    assert resp.status_code == 404

# ═══════════════════════════════════════════════════════════════════════════════
# Permanent Delete From Trash
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_paid_user_can_permanently_delete_trashed_file(client, db_session):
    """Paid user can permanently delete a single trashed file immediately —
    B2 delete_object must be called and the DB record marked DELETED."""
    from app.database import AsyncSessionLocal
    from app.models import File

    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.CLASSIC, storage_used_bytes=ONE_MB)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, size_bytes=ONE_MB,
        trashed_at=now, trash_delete_at=now + timedelta(days=5),
    )

    mock_b2 = MagicMock()
    mock_b2.delete_object.return_value = {}

    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete(f"/api/v1/files/{file.id}/permanent",
                                   headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["file_id"] == str(file.id)
    assert body["status"]  == "deleted"

    mock_b2.delete_object.assert_called_once()

    async with AsyncSessionLocal() as s:
        f = await s.get(File, file.id)
        assert f.status == FileStatus.DELETED


@pytest.mark.asyncio
async def test_permanent_delete_decrements_storage(client, db_session):
    """Permanently deleting a trashed file must decrement storage_used_bytes."""
    from app.database import AsyncSessionLocal
    from app.models import User

    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.PREMIUM, storage_used_bytes=ONE_MB)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, size_bytes=ONE_MB,
        trashed_at=now, trash_delete_at=now + timedelta(days=5),
    )

    with patch("app.storage.get_b2_client", return_value=MagicMock()):
        await client.delete(f"/api/v1/files/{file.id}/permanent",
                            headers=_auth_headers(user))

    async with AsyncSessionLocal() as s:
        u = await s.get(User, user.id)
        assert u.storage_used_bytes == 0


@pytest.mark.asyncio
async def test_free_user_can_permanently_delete_to_free_quota_at_once(client, db_session):
    """Trashed files keep counting toward 25 GB, so a free user near the limit
    frees space immediately via this endpoint instead of waiting 7 days."""
    from app.database import AsyncSessionLocal
    from app.models import File, User

    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.FREE, storage_used_bytes=ONE_MB)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH, size_bytes=ONE_MB,
        trashed_at=now, trash_delete_at=now + timedelta(days=5),
    )
    mock_b2 = MagicMock()
    with patch("app.storage.get_b2_client", return_value=mock_b2):
        resp = await client.delete(f"/api/v1/files/{file.id}/permanent", headers=_auth_headers(user))

    assert resp.status_code == 200, resp.text
    mock_b2.delete_object.assert_called_once()
    async with AsyncSessionLocal() as s:
        assert (await s.get(File, file.id)).status == FileStatus.DELETED
        assert (await s.get(User, user.id)).storage_used_bytes == 0


@pytest.mark.asyncio
async def test_permanent_delete_trial_expired_free_user_returns_404(client, db_session):
    """Same rule as restore: a free user whose trial has expired must upgrade."""
    now  = datetime.now(timezone.utc)
    user = await _create_user(db_session, tier=UserTier.FREE, trial_expired=True)
    file = await _create_file(
        db_session, owner=user, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=5),
    )
    with patch("app.storage.permanent_delete") as perm:
        resp = await client.delete(f"/api/v1/files/{file.id}/permanent", headers=_auth_headers(user))
    assert resp.status_code == 404
    perm.assert_not_called()


@pytest.mark.asyncio
async def test_permanent_delete_active_file_returns_404(client, db_session):
    """A file that is not yet in trash cannot be permanently deleted via
    this endpoint — move it to trash first via DELETE /files/{id}."""
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    file = await _create_file(db_session, owner=user, status=FileStatus.ACTIVE)
    resp = await client.delete(f"/api/v1/files/{file.id}/permanent",
                               headers=_auth_headers(user))
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_permanent_delete_nonexistent_file_returns_404(client, db_session):
    user = await _create_user(db_session, tier=UserTier.CLASSIC)
    resp = await client.delete(f"/api/v1/files/{uuid.uuid4()}/permanent",
                               headers=_auth_headers(user))
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_permanent_delete_wrong_owner_returns_403(client, db_session):
    """User B cannot permanently delete User A's trashed file."""
    now    = datetime.now(timezone.utc)
    user_a = await _create_user(db_session, tier=UserTier.CLASSIC,
                                 uid=f"uid-pda-{uuid.uuid4().hex[:6]}",
                                 email=f"pda-{uuid.uuid4().hex[:6]}@gmail.com")
    user_b = await _create_user(db_session, tier=UserTier.CLASSIC,
                                 uid=f"uid-pdb-{uuid.uuid4().hex[:6]}",
                                 email=f"pdb-{uuid.uuid4().hex[:6]}@gmail.com")
    file   = await _create_file(
        db_session, owner=user_a, status=FileStatus.TRASH,
        trashed_at=now, trash_delete_at=now + timedelta(days=5),
    )

    resp = await client.delete(f"/api/v1/files/{file.id}/permanent",
                               headers=_auth_headers(user_b))
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_permanent_delete_requires_auth(client):
    resp = await client.delete(f"/api/v1/files/{uuid.uuid4()}/permanent")
    assert resp.status_code == 401

# ═══════════════════════════════════════════════════════════════════════════════
# Category Filter  (?category=images|videos|audio|documents|other)
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_category_filter_images_returns_only_images(client, db_session):
    """?category=images must return image/* files only."""
    user = await _create_user(db_session)
    img  = await _create_file(db_session, owner=user, mime_type="image/jpeg")
    vid  = await _create_file(db_session, owner=user, mime_type="video/mp4")
    _    = await _create_file(db_session, owner=user, mime_type="audio/mpeg")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=images",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["files"]]
    assert str(img.id) in ids
    assert str(vid.id) not in ids
    assert resp.json()["total"] == 1


@pytest.mark.asyncio
async def test_category_filter_videos_returns_only_videos(client, db_session):
    """?category=videos must return video/* files only."""
    user = await _create_user(db_session)
    img  = await _create_file(db_session, owner=user, mime_type="image/jpeg")
    vid  = await _create_file(db_session, owner=user, mime_type="video/mp4")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=videos",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["files"]]
    assert str(vid.id) in ids
    assert str(img.id) not in ids
    assert resp.json()["total"] == 1


@pytest.mark.asyncio
async def test_category_filter_audio_returns_only_audio(client, db_session):
    """?category=audio must return audio/* files only."""
    user  = await _create_user(db_session)
    audio = await _create_file(db_session, owner=user, mime_type="audio/mpeg")
    img   = await _create_file(db_session, owner=user, mime_type="image/jpeg")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=audio",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["files"]]
    assert str(audio.id) in ids
    assert str(img.id)   not in ids
    assert resp.json()["total"] == 1


@pytest.mark.asyncio
async def test_category_filter_documents_returns_only_documents(client, db_session):
    """?category=documents must return PDF and Office files only."""
    user = await _create_user(db_session)
    pdf  = await _create_file(db_session, owner=user, mime_type="application/pdf")
    img  = await _create_file(db_session, owner=user, mime_type="image/jpeg")
    vid  = await _create_file(db_session, owner=user, mime_type="video/mp4")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=documents",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["files"]]
    assert str(pdf.id) in ids
    assert str(img.id) not in ids
    assert str(vid.id) not in ids
    assert resp.json()["total"] == 1


@pytest.mark.asyncio
async def test_category_filter_other_returns_only_uncategorised_files(client, db_session):
    """?category=other must return files that don't match images, videos,
    audio, or documents — e.g. ZIP/APK/archive files and any unrecognised
    mime type — while excluding files that DO belong to a named category."""
    user  = await _create_user(db_session)
    zip_  = await _create_file(db_session, owner=user, mime_type="application/zip")
    apk   = await _create_file(db_session, owner=user,
                                mime_type="application/vnd.android.package-archive")
    mystery = await _create_file(db_session, owner=user, mime_type="application/x-custom-unknown")
    img   = await _create_file(db_session, owner=user, mime_type="image/jpeg")
    vid   = await _create_file(db_session, owner=user, mime_type="video/mp4")
    audio = await _create_file(db_session, owner=user, mime_type="audio/mpeg")
    pdf   = await _create_file(db_session, owner=user, mime_type="application/pdf")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=other",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["files"]]
    assert str(zip_.id)    in ids
    assert str(apk.id)     in ids
    assert str(mystery.id) in ids
    assert str(img.id)     not in ids
    assert str(vid.id)     not in ids
    assert str(audio.id)   not in ids
    assert str(pdf.id)     not in ids
    assert resp.json()["total"] == 3


@pytest.mark.asyncio
async def test_category_filter_other_is_case_insensitive(client, db_session):
    """?category=OTHER must behave identically to ?category=other."""
    user = await _create_user(db_session)
    zip_ = await _create_file(db_session, owner=user, mime_type="application/zip")
    img  = await _create_file(db_session, owner=user, mime_type="image/jpeg")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=OTHER",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["files"]]
    assert str(zip_.id) in ids
    assert str(img.id)  not in ids
    assert resp.json()["total"] == 1


@pytest.mark.asyncio
async def test_category_filter_other_returns_empty_when_all_files_categorised(client, db_session):
    """?category=other must return an empty list when every file belongs
    to a named category — it should never fall back to "return everything"
    the way an unrecognised category string does."""
    user = await _create_user(db_session)
    await _create_file(db_session, owner=user, mime_type="image/jpeg")
    await _create_file(db_session, owner=user, mime_type="video/mp4")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=other",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    assert resp.json()["total"] == 0
    assert resp.json()["files"] == []


@pytest.mark.asyncio
async def test_category_apps_removed_falls_back_to_all_files(client, db_session):
    """The 'apps' category has been removed from _CATEGORY_FILTERS. It is
    now an unrecognised category string, so per the existing safe-fallback
    rule ?category=apps must return ALL active files rather than erroring
    or filtering anything out."""
    user = await _create_user(db_session)
    apk  = await _create_file(db_session, owner=user,
                               mime_type="application/vnd.android.package-archive")
    zip_ = await _create_file(db_session, owner=user, mime_type="application/zip")
    img  = await _create_file(db_session, owner=user, mime_type="image/jpeg")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=apps",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    ids = [f["id"] for f in resp.json()["files"]]
    assert str(apk.id)  in ids
    assert str(zip_.id) in ids
    assert str(img.id)  in ids
    assert resp.json()["total"] == 3


@pytest.mark.asyncio
async def test_category_filter_no_category_returns_all_files(client, db_session):
    """Omitting ?category= must return ALL active files regardless of type."""
    user = await _create_user(db_session)
    await _create_file(db_session, owner=user, mime_type="image/jpeg")
    await _create_file(db_session, owner=user, mime_type="video/mp4")
    await _create_file(db_session, owner=user, mime_type="audio/mpeg")
    await _create_file(db_session, owner=user, mime_type="application/pdf")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files", headers=_auth_headers(user))

    assert resp.status_code == 200
    assert resp.json()["total"] == 4


@pytest.mark.asyncio
async def test_category_filter_unknown_value_returns_all_files(client, db_session):
    """An unrecognised category value is treated as no filter — returns all files."""
    user = await _create_user(db_session)
    await _create_file(db_session, owner=user, mime_type="image/jpeg")
    await _create_file(db_session, owner=user, mime_type="video/mp4")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=foobar",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    assert resp.json()["total"] == 2


@pytest.mark.asyncio
async def test_category_filter_case_insensitive(client, db_session):
    """Category filter must work regardless of case (Images vs images)."""
    user = await _create_user(db_session)
    await _create_file(db_session, owner=user, mime_type="image/jpeg")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=Images",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    assert resp.json()["total"] == 1


@pytest.mark.asyncio
async def test_category_filter_returns_empty_when_no_match(client, db_session):
    """Filtering by a category with no matching files returns empty list, not error."""
    user = await _create_user(db_session)
    await _create_file(db_session, owner=user, mime_type="image/jpeg")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=audio",
                                headers=_auth_headers(user))

    assert resp.status_code == 200
    assert resp.json()["total"] == 0
    assert resp.json()["files"] == []


@pytest.mark.asyncio
async def test_category_filter_isolates_per_user(client, db_session):
    """Category filter must only return the current user's files, not other users'."""
    user_a = await _create_user(db_session)
    user_b = await _create_user(db_session)

    await _create_file(db_session, owner=user_b, mime_type="image/jpeg")

    with patch("app.storage.get_b2_client", return_value=_b2_stream_mock()):
        resp = await client.get("/api/v1/files?category=images",
                                headers=_auth_headers(user_a))

    assert resp.status_code == 200
    assert resp.json()["total"] == 0