"""
alembic/env.py
───────────────
Alembic migration environment.

Key design decisions:
  - DB URL is loaded from .env via app.config — never hardcoded here.
  - Uses the SYNC database URL (DATABASE_URL_SYNC) because Alembic
    runs synchronously. The async URL uses asyncpg which Alembic cannot use.
  - All models are imported via app.models so Alembic sees every table
    and can auto-generate accurate migrations.
  - compare_type=True means Alembic detects column type changes too,
    not just new/removed columns.
"""
from __future__ import annotations

import os
import sys
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool
from alembic import context

# ── Add project root to path so app.* imports work ───────────────────────────
# alembic/ is one level inside the project root, so we go up one level.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ── Load .env before importing app modules ────────────────────────────────────
from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))

# ── Import app config and models ──────────────────────────────────────────────
# Importing settings reads DATABASE_URL_SYNC from .env
from app.config import settings

# Importing models registers all tables with Base.metadata.
# If you add a new model, just make sure it is imported somewhere in
# app/models.py — Alembic will pick it up automatically.
import app.models  # noqa: F401
from app.database import Base

# ── Alembic config object ─────────────────────────────────────────────────────
config = context.config

# Set up logging from alembic.ini
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Point Alembic at our metadata — this is what autogenerate compares against
target_metadata = Base.metadata

# Override the sqlalchemy.url from alembic.ini with the value from .env.
# DATABASE_URL_SYNC is the psycopg2 (synchronous) URL — required for Alembic.
# Example: postgresql+psycopg2://postgres:password@localhost:5432/cloudstorage
config.set_main_option("sqlalchemy.url", settings.DATABASE_URL_SYNC)


# ── Offline mode (generates SQL script without connecting to DB) ──────────────
def run_migrations_offline() -> None:
    """
    Run migrations without a live DB connection.
    Outputs SQL to stdout — useful for reviewing before applying.

    Usage: alembic upgrade head --sql
    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,          # detect column type changes
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


# ── Online mode (connects to DB and applies migrations directly) ──────────────
def run_migrations_online() -> None:
    """
    Run migrations with a live DB connection.
    This is the normal mode used in production.

    Usage: alembic upgrade head
    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,   # NullPool — don't keep connections open
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,          # detect column type changes
            compare_server_default=True,
        )
        with context.begin_transaction():
            context.run_migrations()


# ── Entry point ───────────────────────────────────────────────────────────────
if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()