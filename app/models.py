"""
app/models.py
──────────────
All database models in one file.
Tables: users, files, admins, device_tokens, contacts
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, DateTime, Enum, ForeignKey,
    Index, String, func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


# ═══════════════════════════════════════════════════════
# Enums
# ═══════════════════════════════════════════════════════
class UserTier(str, enum.Enum):
    FREE      = "free"
    CLASSIC   = "classic"
    ESSENTIAL = "essential"
    PREMIUM   = "premium"
    TB_1      = "1tb"
    BASIC     = "basic"
    WEEKLY    = "weekly"


class UserStatus(str, enum.Enum):
    ACTIVE    = "active"
    SUSPENDED = "suspended"
    DELETED   = "deleted"


class FileStatus(str, enum.Enum):
    PENDING = "pending"   # presigned URL issued, not yet confirmed
    ACTIVE  = "active"    # live in /originals/
    TRASH   = "trash"     # moved to /trash/, pending deletion
    DELETED = "deleted"   # permanently gone (soft record kept)


# ═══════════════════════════════════════════════════════
# User
# ═══════════════════════════════════════════════════════
class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str]    = mapped_column(String(320), unique=True, nullable=False, index=True)

    # Nullable — Google Sign-In users have no password.
    # Admin accounts (created via create_admin.py) still use hashed_password.
    hashed_password: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Stable Google identity — never changes even if user updates their email.
    # Null for any legacy rows created before Google auth was introduced.
    google_uid: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)

    full_name: Mapped[str] = mapped_column(String(200), nullable=False)

    # B2 object key for the user's profile picture (e.g. "avatars/<user_id>/<uuid>.jpg").
    # NULL when no profile picture has been set. We store the key, not a URL,
    # so signed URLs can be regenerated on demand (same approach as File.b2_key) —
    # this keeps it safe even if CDN_BASE_URL or the bucket changes later.
    # Profile pictures do NOT count against storage_used_bytes / quota.
    profile_picture_key: Mapped[str | None] = mapped_column(String(512), nullable=True)

    tier:   Mapped[UserTier]   = mapped_column(Enum(UserTier,   name="user_tier",   values_callable=lambda x: [e.value for e in x]), nullable=False, default=UserTier.FREE)
    status: Mapped[UserStatus] = mapped_column(Enum(UserStatus, name="user_status", values_callable=lambda x: [e.value for e in x]), nullable=False, default=UserStatus.ACTIVE)

    # Storage tracking
    storage_used_bytes:  Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    daily_upload_bytes:  Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    daily_upload_reset_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # Trial timeline
    trial_started_at:  Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_expires_at:  Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_expired:     Mapped[bool]             = mapped_column(Boolean, nullable=False, default=False)

    # Notification flags (prevent duplicate pushes per milestone)
    notified_day25: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notified_day28: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notified_day30: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notified_day37: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Upgrade tracking
    upgraded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Google Play subscription — only set for paid (classic/essential/premium) users.
    # purchase_token  : the token Google Play gives on first purchase. Stays the same across
    #                   all auto-renewals for the same subscription. Changes only if the user
    #                   cancels and re-subscribes (treated as a brand-new subscription).
    # play_product_id : the Play product/subscription ID, e.g. "plan_premium_monthly".
    #                   Stored so we know which product to query when verifying.
    # subscription_expires_at : local cache of the expiry timestamp returned by the Play API.
    #                   Updated each time we verify. The Celery task checks this first and
    #                   only calls the Play API when this datetime has passed — avoids
    #                   hitting Google on every request.
    purchase_token:           Mapped[str | None]      = mapped_column(String(1024), nullable=True)
    play_product_id:          Mapped[str | None]      = mapped_column(String(256),  nullable=True)
    subscription_expires_at:  Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    files:         Mapped[list["File"]]        = relationship("File",        back_populates="owner",  lazy="select")
    device_tokens: Mapped[list["DeviceToken"]] = relationship("DeviceToken", back_populates="user",   lazy="select")
    contacts:      Mapped[list["Contact"]]     = relationship("Contact",     back_populates="owner",  lazy="select")

    __table_args__ = (
        Index("ix_users_tier_status",        "tier", "status"),
        Index("ix_users_trial_expires",      "trial_expires_at"),
        Index("ix_users_google_uid",         "google_uid"),
        Index("ix_users_sub_expires",        "subscription_expires_at"),
    )


# ═══════════════════════════════════════════════════════
# File
# ═══════════════════════════════════════════════════════
class File(Base):
    __tablename__ = "files"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # Metadata
    original_filename: Mapped[str] = mapped_column(String(512), nullable=False)
    stored_filename:   Mapped[str] = mapped_column(String(512), nullable=False)  # UUID-based safe name
    file_extension:    Mapped[str] = mapped_column(String(32),  nullable=False)
    mime_type:         Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes:        Mapped[int] = mapped_column(BigInteger,  nullable=False)

    # B2 storage
    b2_key:     Mapped[str]        = mapped_column(String(1024), nullable=False)
    b2_file_id: Mapped[str | None] = mapped_column(String(256),  nullable=True)

    # Status & lifecycle
    status:               Mapped[FileStatus]     = mapped_column(Enum(FileStatus, name="file_status", values_callable=lambda x: [e.value for e in x]), nullable=False, default=FileStatus.PENDING, index=True)
    upload_confirmed:     Mapped[bool]            = mapped_column(Boolean,               nullable=False, default=False)
    presigned_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Trash tracking
    trashed_at:      Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trash_delete_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    owner: Mapped["User"] = relationship("User", back_populates="files")

    __table_args__ = (
        Index("ix_files_owner_status",   "owner_id", "status"),
        Index("ix_files_trash_delete",   "trash_delete_at"),
        Index("ix_files_b2_key",         "b2_key"),
    )


# ═══════════════════════════════════════════════════════
# Admin
# ═══════════════════════════════════════════════════════
class Admin(Base):
    __tablename__ = "admins"

    id:              Mapped[uuid.UUID]    = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username:        Mapped[str]          = mapped_column(String(64),  unique=True, nullable=False, index=True)
    hashed_password: Mapped[str]          = mapped_column(String(128), nullable=False)
    is_active:       Mapped[bool]         = mapped_column(Boolean, nullable=False, default=True)
    created_at:      Mapped[datetime]     = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_login_at:   Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ═══════════════════════════════════════════════════════
# Device Token (FCM push notifications)
# ═══════════════════════════════════════════════════════
class DeviceToken(Base):
    __tablename__ = "device_tokens"

    id:          Mapped[uuid.UUID]    = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id:     Mapped[uuid.UUID]    = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token:       Mapped[str]          = mapped_column(String(512), nullable=False, unique=True)
    device_name: Mapped[str | None]   = mapped_column(String(200), nullable=True)
    created_at:  Mapped[datetime]     = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at:  Mapped[datetime]     = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    user: Mapped["User"] = relationship("User", back_populates="device_tokens")


# ═══════════════════════════════════════════════════════
# Contact
# ═══════════════════════════════════════════════════════
class Contact(Base):
    """
    A contact saved by a user — name + phone number only.
    Stored in PostgreSQL (not B2) because contacts are structured
    relational data, not binary files.
    Cascade delete: when a user account is deleted, all their contacts
    are automatically removed by the database (ON DELETE CASCADE).
    """
    __tablename__ = "contacts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    name:         Mapped[str]           = mapped_column(String(200),  nullable=False)
    phone_number: Mapped[str]           = mapped_column(String(32),   nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    owner: Mapped["User"] = relationship("User", back_populates="contacts")
    # index=True on owner_id column above auto-creates ix_contacts_owner_id


# ═══════════════════════════════════════════════════════
class PlatformStats(Base):
    """
    Single-row table (id=1 always) holding platform-wide counters
    that cannot be derived cheaply from other tables.

    Currently tracks:
      - blocked_upload_attempts: total count of upload requests rejected
        due to a blocked file extension, across all users and all time.

    Usage:
      Read:      SELECT * FROM platform_stats WHERE id = 1
      Increment: UPDATE platform_stats SET blocked_upload_attempts =
                   blocked_upload_attempts + 1 WHERE id = 1
    """
    __tablename__ = "platform_stats"

    id: Mapped[int] = mapped_column(primary_key=True, default=1)

    # Total blocked extension upload attempts across entire platform
    blocked_upload_attempts: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        server_default=func.now(), onupdate=func.now()
    )