"""
app/schemas.py
───────────────
All Pydantic v2 request/response schemas.
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ── Shared ────────────────────────────────────────────────────────────────────
class MessageResponse(BaseModel):
    message: str


class ErrorResponse(BaseModel):
    error_code: str
    detail: str


# ── Auth ──────────────────────────────────────────────────────────────────────
class GoogleAuthRequest(BaseModel):
    """
    Android sends the Firebase ID Token it received from Google Sign-In.
    Backend verifies it with Firebase Admin SDK, then issues its own JWTs.
    """
    id_token: str = Field(..., min_length=10, description="Firebase ID Token from Google Sign-In")


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class RefreshRequest(BaseModel):
    refresh_token: str


class DeviceTokenRequest(BaseModel):
    token: str = Field(..., min_length=10, max_length=512)
    device_name: Optional[str] = Field(None, max_length=200)


# ── User ──────────────────────────────────────────────────────────────────────
class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    full_name: str
    tier: str
    status: str
    storage_used_bytes: int
    storage_quota_bytes: int
    daily_upload_bytes: int
    daily_upload_limit_bytes: Optional[int]
    trial_expires_at: Optional[datetime]
    trial_expired: bool
    created_at: datetime


class StorageStatsResponse(BaseModel):
    storage_used_bytes: int
    storage_quota_bytes: int
    storage_used_percent: float
    daily_upload_bytes: int
    daily_upload_limit_bytes: Optional[int]


class UpgradeTierRequest(BaseModel):
    tier: str = Field(..., pattern="^(classic|essential|premium)$")


# ── Upload ────────────────────────────────────────────────────────────────────
class UploadRequestSchema(BaseModel):
    filename: str = Field(..., min_length=1, max_length=512)
    file_size: int = Field(..., gt=0)
    mime_type: str = Field(..., min_length=3, max_length=128)

    @field_validator("filename")
    @classmethod
    def sanitize_filename(cls, v: str) -> str:
        v = v.strip().replace("..", "").replace("/", "").replace("\\", "")
        if not v:
            raise ValueError("Invalid filename.")
        return v

    @field_validator("mime_type")
    @classmethod
    def validate_mime(cls, v: str) -> str:
        if "/" not in v:
            raise ValueError("Invalid MIME type.")
        return v.lower().strip()


class UploadPermissionResponse(BaseModel):
    file_id: UUID
    upload_url: str
    b2_key: str
    expires_in: int


class ConfirmUploadRequest(BaseModel):
    file_id: UUID
    b2_file_id: Optional[str] = Field(None, max_length=256)


class ConfirmUploadResponse(BaseModel):
    file_id: UUID
    message: str = "Upload confirmed successfully."


# ── Streaming ─────────────────────────────────────────────────────────────────
class StreamUrlResponse(BaseModel):
    file_id: UUID
    stream_url: str
    expires_in: int
    content_type: str
    file_size_bytes: int


# ── Files ─────────────────────────────────────────────────────────────────────
class FileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    original_filename: str
    file_extension: str
    mime_type: str
    size_bytes: int
    status: str
    trashed_at: Optional[datetime]
    trash_delete_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime


class FileListResponse(BaseModel):
    files: List[FileResponse]
    total: int
    page: int
    page_size: int


class DeleteFileResponse(BaseModel):
    file_id: UUID
    status: str
    message: str


class RestoreFileResponse(BaseModel):
    file_id: UUID
    message: str


# ── Admin ─────────────────────────────────────────────────────────────────────
class AdminLoginRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str


class AdminTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class DashboardStatsResponse(BaseModel):
    # Users
    total_registered_users: int
    active_free_users: int
    expired_free_users: int
    classic_users: int
    essential_users: int
    premium_users: int
    # Storage
    total_storage_used_bytes: int
    storage_used_by_free_bytes: int
    storage_used_by_classic_bytes: int
    storage_used_by_essential_bytes: int
    storage_used_by_premium_bytes: int
    # Files
    total_files: int
    files_in_trash: int
    files_pending_deletion: int
    blocked_upload_attempts: int
    generated_at: datetime