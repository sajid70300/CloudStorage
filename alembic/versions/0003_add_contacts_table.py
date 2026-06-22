"""Add contacts table

Revision ID: 0003_add_contacts_table
Revises: 0002_add_subscription_fields
Create Date: 2026-06-22

Creates the `contacts` table so users can save name + phone number entries.
Contacts are stored in PostgreSQL (not Backblaze B2) because they are
structured relational data, not binary files.

Table structure:
  id           UUID          PK
  owner_id     UUID          FK → users.id  ON DELETE CASCADE
  name         VARCHAR(200)  NOT NULL
  phone_number VARCHAR(32)   NOT NULL
  created_at   TIMESTAMPTZ   NOT NULL  server default now()
  updated_at   TIMESTAMPTZ   NOT NULL  server default now()

Index:
  ix_contacts_owner_id — fast lookup of all contacts for a given user.

No data migration needed — this is a brand-new table.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from alembic import op

revision: str = "0003_add_contacts_table"
down_revision: Union[str, None] = "0002_add_subscription_fields"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "contacts",
        sa.Column("id",           UUID(as_uuid=True), primary_key=True,  nullable=False),
        sa.Column("owner_id",     UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name",         sa.String(200),     nullable=False),
        sa.Column("phone_number", sa.String(32),      nullable=False),
        sa.Column("created_at",   sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at",   sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    # Index for the most common query: all contacts belonging to a user
    op.create_index(
        "ix_contacts_owner_id",
        "contacts",
        ["owner_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_contacts_owner_id", table_name="contacts")
    op.drop_table("contacts")