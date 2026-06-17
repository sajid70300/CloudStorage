"""Add subscription fields to users table

Revision ID: 0002_add_subscription_fields
Revises: 0001_initial
Create Date: 2026-06-16

Adds three columns to the `users` table to support Google Play subscription
tracking:

  purchase_token          VARCHAR(1024)  — the token from Google Play.
                                           Same across all auto-renewals.
                                           NULL for free-tier users.

  play_product_id         VARCHAR(256)   — the Play product ID,
                                           e.g. "plan_premium_monthly".
                                           NULL for free-tier users.

  subscription_expires_at TIMESTAMPTZ    — exact datetime the current
                                           subscription period ends.
                                           Stored with full time-of-day
                                           precision so QA can test expiry
                                           with the same date but different
                                           times. NULL for free-tier users.

All three columns are nullable — existing free-tier users are unaffected.
No data migration needed.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_add_subscription_fields"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add the three new columns — all nullable so existing rows are unaffected.
    op.add_column("users", sa.Column(
        "purchase_token",
        sa.String(1024),
        nullable=True,
    ))
    op.add_column("users", sa.Column(
        "play_product_id",
        sa.String(256),
        nullable=True,
    ))
    op.add_column("users", sa.Column(
        "subscription_expires_at",
        sa.DateTime(timezone=True),
        nullable=True,
    ))

    # Index on subscription_expires_at — the Celery task queries:
    #   WHERE tier != 'free'
    #     AND purchase_token IS NOT NULL
    #     AND subscription_expires_at <= now
    # This index makes that query fast even with millions of users.
    op.create_index(
        "ix_users_sub_expires",
        "users",
        ["subscription_expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_users_sub_expires", table_name="users")
    op.drop_column("users", "subscription_expires_at")
    op.drop_column("users", "play_product_id")
    op.drop_column("users", "purchase_token")