"""
tests/test_plans.py
────────────────────
Guards the plan / tier configuration as a whole, so a plan can never be
half-added (e.g. a tier in the enum but no quota, a Play product ID mapped to
a tier the database enum does not have, or a quota change that silently
falls back to the free quota).

Pure configuration checks — no HTTP, no database.
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import re
from pathlib import Path

import pytest

from conftest import ONE_GB
from app.config import PLAY_PRODUCT_TO_TIER, settings
from app.models import UserTier

# The single source of truth for what each tier is supposed to grant.
EXPECTED_QUOTA_GB = {
    UserTier.FREE:      25,
    UserTier.BASIC:     100,
    UserTier.CLASSIC:   250,
    UserTier.WEEKLY:    250,
    UserTier.ESSENTIAL: 500,
    UserTier.PREMIUM:   1000,
    UserTier.TB_1:      1024,
}

EXPECTED_PRODUCTS = {
    "plan_basic_monthly":     UserTier.BASIC,
    "plan_basic_yearly":      UserTier.BASIC,
    "plan_classic_monthly":   UserTier.CLASSIC,
    "plan_classic_yearly":    UserTier.CLASSIC,
    "plan_essential_monthly": UserTier.ESSENTIAL,
    "plan_essential_yearly":  UserTier.ESSENTIAL,
    "plan_premium_monthly":   UserTier.PREMIUM,
    "plan_premium_yearly":    UserTier.PREMIUM,
    "plan_1tb_monthly":       UserTier.TB_1,
    "plan_1tb_yearly":        UserTier.TB_1,
    "plan_weekly":            UserTier.WEEKLY,
}


def test_every_tier_has_an_expected_quota_entry():
    """Adding a tier to the enum forces updating this table (and the quota map)."""
    assert set(EXPECTED_QUOTA_GB) == set(UserTier)


@pytest.mark.parametrize("tier,gb", list(EXPECTED_QUOTA_GB.items()))
def test_tier_quota(tier, gb):
    assert settings.storage_quota_bytes(tier.value) == gb * ONE_GB


def test_play_product_map_is_exactly_as_expected():
    """No product ID silently added, removed or re-pointed."""
    assert PLAY_PRODUCT_TO_TIER == EXPECTED_PRODUCTS


def test_every_paid_tier_is_purchasable_via_a_play_product():
    """Every non-free tier must be reachable from at least one product ID."""
    assert set(PLAY_PRODUCT_TO_TIER.values()) == set(UserTier) - {UserTier.FREE}


def test_every_tier_value_exists_in_an_alembic_migration():
    """
    Postgres rejects a tier value its enum type does not have. Every UserTier
    value must appear in the migrations (0001 creates the original ones,
    later migrations ADD VALUE the rest) — otherwise saving that tier would
    fail on the real database even though the SQLite test DB accepts it.
    """
    versions = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    sql_text = "\n".join(p.read_text(encoding="utf-8") for p in sorted(versions.glob("*.py")))
    for tier in UserTier:
        pattern = rf"""['"]{re.escape(tier.value)}['"]"""
        assert re.search(pattern, sql_text), (
            f"Tier '{tier.value}' is not present in any alembic migration"
        )


def test_new_tier_migration_adds_both_values_and_chains_from_0005():
    versions = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    text = (versions / "0006_add_basic_weekly_tiers.py").read_text(encoding="utf-8")
    assert 'down_revision: Union[str, None] = "0005_add_1tb_tier"' in text
    assert "ADD VALUE IF NOT EXISTS 'basic'" in text
    assert "ADD VALUE IF NOT EXISTS 'weekly'" in text
