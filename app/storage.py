"""
app/storage.py
───────────────
All Backblaze B2 operations via the S3-compatible API (boto3).
FastAPI never touches file bytes — only URL generation and metadata operations.
"""
from __future__ import annotations

import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import settings
from app.exceptions import StorageServiceError, UploadVerificationError

import logging
logger = logging.getLogger(__name__)

_client = None


def get_b2_client():
    global _client
    if _client is None:
        _client = boto3.client(
            service_name="s3",
            endpoint_url=settings.B2_ENDPOINT_URL,
            aws_access_key_id=settings.B2_APPLICATION_KEY_ID,
            aws_secret_access_key=settings.B2_APPLICATION_KEY,
            region_name=settings.B2_REGION,
            config=Config(
                signature_version="s3v4",
                retries={"max_attempts": 3, "mode": "adaptive"},
                connect_timeout=10,
                read_timeout=30,
            ),
        )
    return _client


# ── Key builders ──────────────────────────────────────────────────────────────
def build_originals_key(user_id: uuid.UUID, stored_filename: str) -> str:
    return f"{settings.B2_ORIGINALS_PREFIX}/{user_id}/{stored_filename}"


def build_trash_key(user_id: uuid.UUID, stored_filename: str) -> str:
    return f"{settings.B2_TRASH_PREFIX}/{user_id}/{stored_filename}"


def build_avatar_key(user_id: uuid.UUID, stored_filename: str) -> str:
    return f"{settings.B2_AVATARS_PREFIX}/{user_id}/{stored_filename}"


def make_stored_filename(original_filename: str) -> str:
    """UUID-based safe filename that preserves the extension."""
    ext = ""
    if "." in original_filename:
        ext = "." + original_filename.rsplit(".", 1)[-1].lower()[:16]
    return f"{uuid.uuid4()}{ext}"


# ── Presigned upload URL (PUT) ────────────────────────────────────────────────
def presigned_upload_url(b2_key: str, content_type: str, file_size: int) -> str:
    try:
        url = get_b2_client().generate_presigned_url(
            ClientMethod="put_object",
            Params={"Bucket": settings.B2_BUCKET_NAME, "Key": b2_key,
                    "ContentType": content_type, "ContentLength": file_size},
            ExpiresIn=settings.B2_PRESIGNED_UPLOAD_EXPIRY,
            HttpMethod="PUT",
        )
        logger.info(f"Presigned upload URL generated: {b2_key}")
        return url
    except ClientError as exc:
        logger.error(f"B2 presigned upload error: {exc}")
        raise StorageServiceError("Failed to generate upload URL.") from exc


# ── Signed streaming URL (GET) ────────────────────────────────────────────────
# def signed_stream_url(b2_key: str) -> str:
#     try:
#         url = get_b2_client().generate_presigned_url(
#             ClientMethod="get_object",
#             Params={"Bucket": settings.B2_BUCKET_NAME, "Key": b2_key},
#             ExpiresIn=settings.B2_SIGNED_STREAM_EXPIRY,
#             HttpMethod="GET",
#         )
#         return url
#     except ClientError as exc:
#         logger.error(f"B2 signed stream error: {exc}")
#         raise StorageServiceError("Failed to generate streaming URL.") from exc

def signed_stream_url(b2_key: str) -> str:
    try:
        url = get_b2_client().generate_presigned_url(
            ClientMethod="get_object",
            Params={"Bucket": settings.B2_BUCKET_NAME, "Key": b2_key},
            ExpiresIn=settings.B2_SIGNED_STREAM_EXPIRY,
            HttpMethod="GET",
        )
        # Replace B2 host with Cloudflare/CDN domain if configured
        if settings.CDN_BASE_URL:
            from urllib.parse import urlparse, urlunparse
            parsed = urlparse(url)
            cdn    = urlparse(settings.CDN_BASE_URL)
            url    = urlunparse(parsed._replace(
                netloc=cdn.netloc,
                scheme=cdn.scheme,
            ))
        return url
    except ClientError as exc:
        logger.error(f"B2 signed stream error: {exc}")
        raise StorageServiceError("Failed to generate streaming URL.") from exc

# ── Verify file exists (HEAD) ─────────────────────────────────────────────────
def verify_file_exists(b2_key: str) -> dict:
    try:
        resp = get_b2_client().head_object(Bucket=settings.B2_BUCKET_NAME, Key=b2_key)
        return {
            "size":         resp.get("ContentLength", 0),
            "etag":         resp.get("ETag", "").strip('"'),
            "content_type": resp.get("ContentType", ""),
        }
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey"):
            raise UploadVerificationError() from exc
        raise StorageServiceError("Storage verification failed.") from exc


# ── Move to trash (copy + delete) ─────────────────────────────────────────────
def move_to_trash(user_id: uuid.UUID, stored_filename: str) -> str:
    src  = build_originals_key(user_id, stored_filename)
    dest = build_trash_key(user_id, stored_filename)
    try:
        c = get_b2_client()
        c.copy_object(Bucket=settings.B2_BUCKET_NAME,
                      CopySource={"Bucket": settings.B2_BUCKET_NAME, "Key": src}, Key=dest)
        c.delete_object(Bucket=settings.B2_BUCKET_NAME, Key=src)
        return dest
    except ClientError as exc:
        raise StorageServiceError("Failed to move file to trash.") from exc


# ── Restore from trash (copy + delete) ───────────────────────────────────────
def restore_from_trash(user_id: uuid.UUID, stored_filename: str) -> str:
    src  = build_trash_key(user_id, stored_filename)
    dest = build_originals_key(user_id, stored_filename)
    try:
        c = get_b2_client()
        c.copy_object(Bucket=settings.B2_BUCKET_NAME,
                      CopySource={"Bucket": settings.B2_BUCKET_NAME, "Key": src}, Key=dest)
        c.delete_object(Bucket=settings.B2_BUCKET_NAME, Key=src)
        return dest
    except ClientError as exc:
        raise StorageServiceError("Failed to restore file.") from exc


# ── Permanent delete ──────────────────────────────────────────────────────────
def permanent_delete(b2_key: str) -> None:
    try:
        get_b2_client().delete_object(Bucket=settings.B2_BUCKET_NAME, Key=b2_key)
        logger.info(f"Permanently deleted: {b2_key}")
    except ClientError as exc:
        raise StorageServiceError("Failed to delete file.") from exc


# ── Batch delete (used when purging all user data) ────────────────────────────
def batch_delete(keys: list[str]) -> None:
    if not keys:
        return
    c = get_b2_client()
    for i in range(0, len(keys), 1000):
        chunk = [{"Key": k} for k in keys[i:i + 1000]]
        try:
            c.delete_objects(Bucket=settings.B2_BUCKET_NAME,
                             Delete={"Objects": chunk, "Quiet": True})
        except ClientError as exc:
            raise StorageServiceError("Batch delete failed.") from exc