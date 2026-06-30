"""Add profile picture field to users table

Revision ID: 0004_add_profile_picture
Revises: 0003_add_contacts_table
Create Date: 2026-06-30

Adds one column to the `users` table to support profile pictures:

  profile_picture_key  VARCHAR(512)  — the Backblaze B2 object key for the
                                        user's profile picture, e.g.
                                        "avatars/<user_id>/<uuid>.jpg".
                                        NULL when no profile picture is set.

We store the B2 *key*, not a URL, so a signed GET URL can be regenerated
on demand (same approach already used for File.b2_key) — this stays valid
even if CDN_BASE_URL or the bucket changes later.

Profile pictures live under their own "avatars/" prefix in B2 and do NOT
count against storage_used_bytes / the user's storage quota.

The column is nullable — existing users are unaffected. No data migration
needed.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_add_profile_picture"
down_revision: Union[str, None] = "0003_add_contacts_table"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column(
        "profile_picture_key",
        sa.String(512),
        nullable=True,
    ))


def downgrade() -> None:
    op.drop_column("users", "profile_picture_key")