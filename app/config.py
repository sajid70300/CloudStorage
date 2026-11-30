"""
app/config.py
──────────────
Central configuration — reads from .env file.
All settings validated at startup; missing required values raise immediately.
"""
from __future__ import annotations

from functools import lru_cache
from typing import List, Optional

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── App ──────────────────────────────────────────────────────
    APP_ENV: str = "development"
    APP_NAME: str = "CloudStorage"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    SECRET_KEY: str

    ALLOWED_ORIGINS: List[str] = ["*"]

    # ── Database ─────────────────────────────────────────────────
    DATABASE_URL: str
    DATABASE_URL_SYNC: str
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 40
    DB_POOL_TIMEOUT: int = 30

    # ── Redis / Celery ───────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    # ── JWT ──────────────────────────────────────────────────────
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # ── Admin ────────────────────────────────────────────────────
    ADMIN_SECRET_KEY: str
    ADMIN_TOKEN_EXPIRE_MINUTES: int = 480

    # ── Backblaze B2 ─────────────────────────────────────────────
    B2_APPLICATION_KEY_ID: str
    B2_APPLICATION_KEY: str
    B2_BUCKET_NAME: str
    B2_BUCKET_ID: str
    B2_ENDPOINT_URL: str
    B2_REGION: str = "us-west-004"
    B2_PRESIGNED_UPLOAD_EXPIRY: int = 1800   # 30 min
    B2_SIGNED_STREAM_EXPIRY: int = 7200        # 2 hours

    # ── Cloudflare (optional — blank = use B2 direct) ────────────
    CDN_BASE_URL: Optional[str] = None
    CF_ACCOUNT_ID: Optional[str] = None
    CF_API_TOKEN: Optional[str] = None

    # ── Firebase ─────────────────────────────────────────────────
    FIREBASE_CREDENTIALS_PATH: str = "./firebase-service-account.json"

    # ── Google Play Billing ──────────────────────────────────────
    # Your Android app's package name, e.g. "com.yourcompany.cloudstorage".
    # Used by the Play Developer API to scope subscription verification.
    # The service account JSON that authenticates to the Play API is the
    # same firebase-service-account.json (if granted Play API access),
    # OR a separate file set via GOOGLE_SERVICE_ACCOUNT_PATH.
    GOOGLE_PLAY_PACKAGE_NAME: str = ""
    GOOGLE_SERVICE_ACCOUNT_PATH: str = "./google-service-account.json"

    # ── Sentry ───────────────────────────────────────────────────
    SENTRY_DSN: Optional[str] = None

    # ── Background-job health / alerts (see app/job_health.py) ───
    # JOB_HEALTH_ENABLED: record task heartbeats in Redis. Tests turn it off.
    # HEALTH_CHECK_TOKEN: if set, GET /health/jobs requires ?token=<value>.
    JOB_HEALTH_ENABLED: bool = True
    HEALTH_CHECK_TOKEN: Optional[str] = None

    # ── Rate Limiting ────────────────────────────────────────────
    RATE_LIMIT_PER_MINUTE: int = 60
    RATE_LIMIT_UPLOAD_PER_MINUTE: int = 20

    # ── Business rules — storage quotas (bytes) ──────────────────
    FREE_STORAGE_BYTES: int      = 25 * 1024 ** 3    # 25 GB
    CLASSIC_STORAGE_BYTES: int   = 250 * 1024 ** 3   # 250 GB
    ESSENTIAL_STORAGE_BYTES: int = 500 * 1024 ** 3   # 500 GB
    PREMIUM_STORAGE_BYTES: int   = 1000 * 1024 ** 3  # 1000 GB
    TB1_STORAGE_BYTES: int       = 1024 * 1024 ** 3  # 1024 GB (1 TiB)
    BASIC_STORAGE_BYTES: int     = 100 * 1024 ** 3   # 100 GB
    WEEKLY_STORAGE_BYTES: int    = 250 * 1024 ** 3   # 250 GB

    FREE_DAILY_UPLOAD_BYTES: int = 1 * 1024 ** 3     # 1 GB / day
    FREE_MAX_FILE_BYTES: int     = 1 * 1024 ** 3     # 1 GB / file

    # ── Trial timeline (days) ────────────────────────────────────
    FREE_TRIAL_DAYS: int            = 30
    FREE_TRIAL_WARN_DAY_1: int      = 25
    FREE_TRIAL_WARN_DAY_2: int      = 28
    FREE_TRASH_FINAL_WARN_DAY: int  = 37
    FREE_TRASH_DELETE_DAY: int      = 38
    PAID_TRASH_RETENTION_DAYS: int  = 7
    FREE_TRASH_RETENTION_DAYS: int  = 7    # a free user's own deleted files (not the trial-expiry trash)

    # ── Blocked file extensions ──────────────────────────────────
    BLOCKED_EXTENSIONS: List[str] = [
        ".exe", ".bat", ".cmd", ".com", ".pif", ".scr", ".msi",
        ".sh", ".ps1", ".vbs", ".js", ".jar", ".py", ".rb",
        ".dll", ".sys", ".drv",
        ".apk", ".dmg", ".ipa",
    ]

    # ── B2 path prefixes ─────────────────────────────────────────
    B2_ORIGINALS_PREFIX: str = "originals"
    B2_TRASH_PREFIX: str     = "trash"
    B2_AVATARS_PREFIX: str   = "avatars"

    # ── Profile picture ──────────────────────────────────────────
    PROFILE_PICTURE_MAX_BYTES: int = 5 * 1024 * 1024   # 5 MB
    PROFILE_PICTURE_ALLOWED_MIME_TYPES: List[str] = [
        "image/jpeg", "image/png", "image/webp",
    ]

    @field_validator("APP_ENV")
    @classmethod
    def validate_env(cls, v: str) -> str:
        allowed = {"development", "staging", "production"}
        if v not in allowed:
            raise ValueError(f"APP_ENV must be one of {allowed}")
        return v

    @model_validator(mode="after")
    def validate_secrets(self) -> "Settings":
        if len(self.SECRET_KEY) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters")
        if len(self.JWT_SECRET_KEY) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters")
        return self

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def cdn_base_url(self) -> str:
        """Returns CDN URL in production, direct B2 endpoint in dev."""
        if self.CDN_BASE_URL:
            return self.CDN_BASE_URL.rstrip("/")
        return self.B2_ENDPOINT_URL.rstrip("/")

    def storage_quota_bytes(self, tier: str) -> int:
        return {
            "free":      self.FREE_STORAGE_BYTES,
            "classic":   self.CLASSIC_STORAGE_BYTES,
            "essential": self.ESSENTIAL_STORAGE_BYTES,
            "premium":   self.PREMIUM_STORAGE_BYTES,
            "1tb":       self.TB1_STORAGE_BYTES,
            "basic":     self.BASIC_STORAGE_BYTES,
            "weekly":    self.WEEKLY_STORAGE_BYTES,
        }.get(tier.lower(), self.FREE_STORAGE_BYTES)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()


# ── Google Play product ID → internal tier mapping ────────────────────────────
# Defined here (not inside Settings) because it is code, not an env var.
# Both payments.py (verify endpoint) and celery_app.py (expiry task) import
# this — keeping it here prevents duplication and circular imports.
#
# Keys must match exactly the subscription product IDs you define in
# Google Play Console → Monetize → Subscriptions.
# Add or remove entries as you create products in the console.
#
# Format:  "play_product_id"  →  tier string matching UserTier enum values
from app.models import UserTier   # imported here, after models are defined

PLAY_PRODUCT_TO_TIER: dict[str, UserTier] = {
    "plan_classic_monthly":   UserTier.CLASSIC,
    "plan_classic_yearly":    UserTier.CLASSIC,
    "plan_essential_monthly": UserTier.ESSENTIAL,
    "plan_essential_yearly":  UserTier.ESSENTIAL,
    "plan_premium_monthly":   UserTier.PREMIUM,
    "plan_premium_yearly":    UserTier.PREMIUM,
    "plan_1tb_monthly":       UserTier.TB_1,
    "plan_1tb_yearly":        UserTier.TB_1,
    "plan_basic_monthly":     UserTier.BASIC,
    "plan_basic_yearly":      UserTier.BASIC,
    "plan_weekly":            UserTier.WEEKLY,
}