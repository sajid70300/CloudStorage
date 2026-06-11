"""Initial migration — create all tables

Revision ID: 0001_initial
Revises:
Create Date: 2026-06-09

This is the baseline migration. It creates all tables that currently
exist in models.py:
  - users
  - files
  - admins
  - device_tokens
  - platform_stats

If your database already has these tables (you ran create_all_tables()
before setting up Alembic), run:

    alembic stamp head

That marks the DB as already at this revision WITHOUT running the SQL,
so Alembic knows where to start tracking from.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:

    # ── ENUM types (PostgreSQL requires explicit creation) ────────────────────
    user_tier = postgresql.ENUM(
        "free", "classic", "essential", "premium",
        name="user_tier", create_type=False
    )
    user_status = postgresql.ENUM(
        "active", "suspended", "deleted",
        name="user_status", create_type=False
    )
    file_status = postgresql.ENUM(
        "pending", "active", "trash", "deleted",
        name="file_status", create_type=False
    )

    op.execute("CREATE TYPE IF NOT EXISTS user_tier   AS ENUM ('free','classic','essential','premium')")
    op.execute("CREATE TYPE IF NOT EXISTS user_status AS ENUM ('active','suspended','deleted')")
    op.execute("CREATE TYPE IF NOT EXISTS file_status AS ENUM ('pending','active','trash','deleted')")

    # ── users ─────────────────────────────────────────────────────────────────
    op.create_table(
        "users",
        sa.Column("id",                    postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("email",                 sa.String(320),  nullable=False),
        sa.Column("hashed_password",       sa.String(128),  nullable=True),
        sa.Column("google_uid",            sa.String(128),  nullable=True),
        sa.Column("full_name",             sa.String(200),  nullable=False),
        sa.Column("tier",                  sa.Enum("free","classic","essential","premium", name="user_tier"),   nullable=False),
        sa.Column("status",                sa.Enum("active","suspended","deleted",          name="user_status"), nullable=False),
        sa.Column("storage_used_bytes",    sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("daily_upload_bytes",    sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("daily_upload_reset_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trial_started_at",      sa.DateTime(timezone=True), nullable=True),
        sa.Column("trial_expires_at",      sa.DateTime(timezone=True), nullable=True),
        sa.Column("trial_expired",         sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("notified_day25",        sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("notified_day28",        sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("notified_day30",        sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("notified_day37",        sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("upgraded_at",           sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at",            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at",            sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_users_email",        "users", ["email"],        unique=True)
    op.create_index("ix_users_google_uid",   "users", ["google_uid"],   unique=True)
    op.create_index("ix_users_tier_status",  "users", ["tier", "status"])
    op.create_index("ix_users_trial_expires","users", ["trial_expires_at"])

    # ── files ─────────────────────────────────────────────────────────────────
    op.create_table(
        "files",
        sa.Column("id",                   postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("owner_id",             postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("original_filename",    sa.String(512),  nullable=False),
        sa.Column("stored_filename",      sa.String(512),  nullable=False),
        sa.Column("file_extension",       sa.String(32),   nullable=False),
        sa.Column("mime_type",            sa.String(128),  nullable=False),
        sa.Column("size_bytes",           sa.BigInteger(), nullable=False),
        sa.Column("b2_key",               sa.String(1024), nullable=False),
        sa.Column("b2_file_id",           sa.String(256),  nullable=True),
        sa.Column("status",               sa.Enum("pending","active","trash","deleted", name="file_status"), nullable=False),
        sa.Column("upload_confirmed",     sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("presigned_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trashed_at",           sa.DateTime(timezone=True), nullable=True),
        sa.Column("trash_delete_at",      sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at",           sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at",           sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_files_owner_id",     "files", ["owner_id"])
    op.create_index("ix_files_status",       "files", ["status"])
    op.create_index("ix_files_owner_status", "files", ["owner_id", "status"])
    op.create_index("ix_files_trash_delete", "files", ["trash_delete_at"])
    op.create_index("ix_files_b2_key",       "files", ["b2_key"])

    # ── admins ────────────────────────────────────────────────────────────────
    op.create_table(
        "admins",
        sa.Column("id",              postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("username",        sa.String(64),  nullable=False),
        sa.Column("hashed_password", sa.String(128), nullable=False),
        sa.Column("is_active",       sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at",      sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_login_at",   sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_admins_username", "admins", ["username"], unique=True)

    # ── device_tokens ─────────────────────────────────────────────────────────
    op.create_table(
        "device_tokens",
        sa.Column("id",          postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id",     postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token",       sa.String(512), nullable=False),
        sa.Column("device_name", sa.String(200), nullable=True),
        sa.Column("created_at",  sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at",  sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_device_tokens_user_id", "device_tokens", ["user_id"])
    op.create_index("ix_device_tokens_token",   "device_tokens", ["token"], unique=True)

    # ── platform_stats ────────────────────────────────────────────────────────
    op.create_table(
        "platform_stats",
        sa.Column("id",                      sa.Integer(), primary_key=True),
        sa.Column("blocked_upload_attempts", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at",              sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # Seed the single row — id=1 must always exist
    op.execute("INSERT INTO platform_stats (id, blocked_upload_attempts) VALUES (1, 0)")


def downgrade() -> None:
    op.drop_table("platform_stats")
    op.drop_table("device_tokens")
    op.drop_table("admins")
    op.drop_table("files")
    op.drop_table("users")
    op.execute("DROP TYPE IF EXISTS file_status")
    op.execute("DROP TYPE IF EXISTS user_status")
    op.execute("DROP TYPE IF EXISTS user_tier")