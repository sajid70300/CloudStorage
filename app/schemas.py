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
    # Subscription fields — None for free-tier users
    subscription_expires_at: Optional[datetime]
    play_product_id: Optional[str]
    profile_picture_url: Optional[str] = None
    created_at: datetime


class StorageCategoryBreakdown(BaseModel):
    images_bytes:    int
    images_count:    int
    videos_bytes:    int
    videos_count:    int
    audio_bytes:     int
    audio_count:     int
    documents_bytes: int
    documents_count: int
    other_bytes:     int   # anything not matching the above categories (incl. archives/packages)
    other_count:     int
    contacts_count:  int   # contacts have no file size — count is shown instead


class StorageStatsResponse(BaseModel):
    storage_used_bytes: int
    storage_quota_bytes: int
    storage_used_percent: float
    daily_upload_bytes: int
    daily_upload_limit_bytes: Optional[int]
    breakdown: StorageCategoryBreakdown


class UpgradeTierRequest(BaseModel):
    tier: str = Field(..., pattern="^(classic|essential|premium|1tb)$")


# ── Profile Picture ───────────────────────────────────────────────────────────
class ProfilePictureUploadRequest(BaseModel):
    """
    Step 1 of the profile picture upload flow — same shape as the general
    UploadRequestSchema. Type/size limits are enforced in the route handler
    (not here) so violations map to dedicated error codes the client can
    branch on, consistent with how the general upload flow validates.
    """
    filename:  str = Field(..., min_length=1, max_length=512)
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


class ProfilePictureUploadResponse(BaseModel):
    upload_url: str
    b2_key:     str
    expires_in: int


class ConfirmProfilePictureRequest(BaseModel):
    b2_key: str = Field(..., min_length=1, max_length=512)


class ProfilePictureResponse(BaseModel):
    profile_picture_url: Optional[str] = None


class DeleteProfilePictureResponse(BaseModel):
    message: str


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
    stream_url: Optional[str] = None   # populated in list_files and list_trash; null only if signing fails for that file
    trashed_at: Optional[datetime]
    trash_delete_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime


class FileListResponse(BaseModel):
    files: List[FileResponse]
    total: int
    page: int
    page_size: int


class TrashCategoryBreakdown(BaseModel):
    """
    Per-category file counts AND byte totals for the Trash screen
    (images/videos/audio/documents/other cards).

    Mirrors StorageCategoryBreakdown's shape (bytes + count together per
    category) so the Android Trash overview screen can render both the
    count and the size for each of its 5 cards from one field, exactly
    like the active-storage breakdown does.

    These always reflect ALL of the user's trashed files, regardless of
    any ?category= filter applied to the file list in the same response
    — so the Trash overview screen can render all 5 cards from one call.
    """
    images_bytes:    int
    images_count:    int
    videos_bytes:    int
    videos_count:    int
    audio_bytes:     int
    audio_count:     int
    documents_bytes: int
    documents_count: int
    other_bytes:     int   # anything not matching the above four categories
    other_count:     int


class TrashListResponse(BaseModel):
    files:           List[FileResponse]
    total:            int
    page:             int
    page_size:        int
    category_counts:  TrashCategoryBreakdown


class DeleteFileResponse(BaseModel):
    file_id: UUID
    status: str
    message: str


class RestoreFileResponse(BaseModel):
    file_id: UUID
    message: str


class DeleteAccountResponse(BaseModel):
    message: str


# ── Contacts ──────────────────────────────────────────────────────────────────
class ContactCreateRequest(BaseModel):
    """Create a new contact. name and phone_number are both required."""
    name:         str = Field(..., min_length=1, max_length=200)
    phone_number: str = Field(..., min_length=1, max_length=32)

    @field_validator("name")
    @classmethod
    def strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Name must not be blank.")
        return v

    @field_validator("phone_number")
    @classmethod
    def validate_phone(cls, v: str) -> str:
        import re
        v = v.strip()
        if not re.match(r"^\+?[\d\s\-().]{1,32}$", v):
            raise ValueError("Invalid phone number format.")
        return v


class ContactBulkCreateRequest(BaseModel):
    """
    Create one or more contacts in a single request.

    `contacts` must contain at least 1 and at most 500 items. Each item is
    validated with the same rules as a single ContactCreateRequest (name
    required/non-blank, phone_number required/valid format). If ANY item
    in the list fails validation, the whole request is rejected with 422
    and no contacts are created — this is an all-or-nothing operation.
    """
    contacts: List[ContactCreateRequest] = Field(..., min_length=1, max_length=500)


class ContactUpdateRequest(BaseModel):
    """Both fields are optional — send only what you want to change."""
    name:         Optional[str] = Field(None, min_length=1, max_length=200)
    phone_number: Optional[str] = Field(None, min_length=1, max_length=32)

    @field_validator("name")
    @classmethod
    def strip_name(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("Name must not be blank.")
        return v

    @field_validator("phone_number")
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        if v is not None:
            import re
            v = v.strip()
            if not re.match(r"^\+?[\d\s\-().]{1,32}$", v):
                raise ValueError("Invalid phone number format.")
        return v


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id:           UUID
    name:         str
    phone_number: str
    created_at:   datetime
    updated_at:   datetime


class ContactBulkCreateResponse(BaseModel):
    """Returned after POST /contacts. Always a list, even for a single contact."""
    contacts:      List[ContactResponse]
    created_count: int


class ContactListResponse(BaseModel):
    contacts:  List[ContactResponse]
    total:     int
    page:      int
    page_size: int


class DeleteContactResponse(BaseModel):
    contact_id: UUID
    message:    str


# ── Payments ──────────────────────────────────────────────────────────────────
class VerifyPurchaseRequest(BaseModel):
    """
    Android sends this immediately after a successful Google Play purchase.

    Fields:
      purchase_token  — the token from Google Play's BillingClient.
                        Stays the same for the entire lifetime of the
                        subscription (all renewals). Changes only when the
                        user cancels and re-subscribes.
      play_product_id — the subscription product ID defined in Google Play
                        Console, e.g. "plan_classic_monthly",
                        "plan_premium_yearly".
    """
    purchase_token:  str = Field(..., min_length=10, max_length=1024)
    play_product_id: str = Field(..., min_length=3,  max_length=256)


class VerifyPurchaseResponse(BaseModel):
    """
    Returned after the backend successfully verifies the purchase with
    Google Play and upgrades the user's tier.
    """
    message:                 str
    tier:                    str
    play_product_id:         str
    subscription_expires_at: datetime   # full datetime so QA can test with same date, different time


# ── Admin ─────────────────────────────────────────────────────────────────────
class AdminLoginRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str


class AdminTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class JobHealthItem(BaseModel):
    name: str
    state: str                                 # ok | stale | failing | unknown
    max_age_hours: float
    age_hours: Optional[float] = None
    last_success: Optional[str] = None
    last_failure: Optional[str] = None
    last_failure_detail: Optional[str] = None


class InvariantItem(BaseModel):
    name: str
    description: str
    count: int
    limit: int
    capped: bool
    ok: bool


class SystemHealthResponse(BaseModel):
    status: str                                # ok | degraded
    checked_at: str
    problems: List[str]
    jobs: List[JobHealthItem]
    invariants: List[InvariantItem]
    invariants_computed_at: Optional[str] = None


class DashboardStatsResponse(BaseModel):
    # Users
    total_registered_users: int
    active_free_users: int
    expired_free_users: int
    classic_users: int
    essential_users: int
    premium_users: int
    tb1_users: int
    basic_users: int
    weekly_users: int
    # Storage
    total_storage_used_bytes: int
    storage_used_by_free_bytes: int
    storage_used_by_classic_bytes: int
    storage_used_by_essential_bytes: int
    storage_used_by_premium_bytes: int
    storage_used_by_1tb_bytes: int
    storage_used_by_basic_bytes: int
    storage_used_by_weekly_bytes: int
    # Files
    total_files: int
    files_in_trash: int
    files_pending_deletion: int
    blocked_upload_attempts: int
    generated_at: datetime