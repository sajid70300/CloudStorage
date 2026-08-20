"""Add 1TB tier to user_tier enum

Revision ID: 0005_add_1tb_tier
Revises: 0004_add_profile_picture
Create Date: 2026-08-19

Adds a new value '1tb' to the existing Postgres `user_tier` enum type,
supporting a new paid storage tier (1024 GB / 1 TiB quota).

Google Play products (mapped in app/config.py, not here):
  plan_1tb_monthly → 1tb
  plan_1tb_yearly  → 1tb

IMPORTANT — Postgres enum semantics:
  - ALTER TYPE ... ADD VALUE cannot be combined with USE of that same
    value inside the same transaction (a hard Postgres restriction,
    still true on PG 16). This migration ONLY adds the value — it does
    not read/write any rows using it — so it is safe to run as part of
    a normal `alembic upgrade head`, even bundled with other pending
    migrations in one run (this env.py wraps all pending migrations in
    a single transaction).
  - IF NOT EXISTS makes this safe to re-run / idempotent.

Downgrade is intentionally a hard failure, not a silent no-op or an
automatic rollback: Postgres has no `ALTER TYPE ... DROP VALUE`.
Removing an enum value safely requires recreating the type (rename old
type -> create new type without the value -> alter every dependent
column -> drop old type) AND first proving no row anywhere still uses
'1tb'. That is a manual, verified operation on a production DB — never
something to run unattended on downgrade.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0005_add_1tb_tier"
down_revision: Union[str, None] = "0004_add_profile_picture"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE user_tier ADD VALUE IF NOT EXISTS '1tb'")


def downgrade() -> None:
    raise RuntimeError(
        "Cannot automatically downgrade: Postgres does not support "
        "ALTER TYPE ... DROP VALUE. If you need to remove the '1tb' "
        "value, first confirm no users.tier = '1tb' rows exist, then "
        "perform a manual type-recreation migration by hand."
    )