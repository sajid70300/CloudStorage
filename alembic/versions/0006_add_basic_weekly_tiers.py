"""Add 'basic' and 'weekly' tiers to user_tier enum

Revision ID: 0006_add_basic_weekly_tiers
Revises: 0005_add_1tb_tier
Create Date: 2026-11-27

Adds two new values to the existing Postgres `user_tier` enum type:

  'basic'  — new paid tier, 100 GB quota
  'weekly' — new paid tier, 250 GB quota, billed weekly

Google Play products (mapped in app/config.py, not here):
  plan_basic_monthly  → basic
  plan_basic_yearly   → basic
  plan_weekly         → weekly

IMPORTANT — Postgres enum semantics (same as 0005):
  - ALTER TYPE ... ADD VALUE cannot be combined with USE of that same
    value inside the same transaction. This migration ONLY adds the values —
    it does not read/write any rows using them — so it is safe to run as
    part of a normal `alembic upgrade head`.
  - IF NOT EXISTS makes each statement idempotent / safe to re-run.
  - Purely additive: no existing row, column or value is touched, so it is
    safe to apply while the current API is serving traffic. Old application
    code keeps working against the enlarged enum.

DEPLOY ORDER: this migration MUST be applied before the new application code
starts serving requests (docker-compose does this: `migrate` completes before
`api` / `celery_*` start). If the new code ran against a database without these
values, a purchase of the 'basic' or 'weekly' plan would fail with a database
error when saving the user's tier.

Downgrade is intentionally a hard failure: Postgres has no
`ALTER TYPE ... DROP VALUE`. Removing a value safely requires recreating the
type AND first proving no row still uses it — a manual, verified operation
on a production DB, never something to run unattended.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0006_add_basic_weekly_tiers"
down_revision: Union[str, None] = "0005_add_1tb_tier"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE user_tier ADD VALUE IF NOT EXISTS 'basic'")
    op.execute("ALTER TYPE user_tier ADD VALUE IF NOT EXISTS 'weekly'")


def downgrade() -> None:
    raise RuntimeError(
        "Cannot automatically downgrade: Postgres does not support "
        "ALTER TYPE ... DROP VALUE. If you need to remove the 'basic' or "
        "'weekly' value, first confirm no users.tier rows use it, then "
        "perform a manual type-recreation migration by hand."
    )
