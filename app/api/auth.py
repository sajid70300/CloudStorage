"""
app/api/auth.py
────────────────
Authentication via Google Sign-In (Firebase ID Token).

Flow:
  1. Android authenticates the user with Google via Firebase.
  2. Android receives a Firebase ID Token (short-lived JWT signed by Google).
  3. Android sends that token to POST /auth/google.
  4. Backend verifies the token with Firebase Admin SDK.
  5. Backend creates the user account (first login) or fetches the existing one.
  6. Backend issues its own access + refresh JWT pair and returns them.

All other protected endpoints use the backend JWT — they never see
the Firebase token again.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from jose import JWTError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import (
    create_access_token, create_refresh_token, decode_token,
    get_current_user,
)
from app.config import settings
from app.database import get_db
from app.exceptions import (
    AccountSuspendedError, InvalidTokenError, TokenExpiredError,
)
from app.models import DeviceToken, User, UserStatus, UserTier
from app.schemas import (
    DeviceTokenRequest, GoogleAuthRequest, MessageResponse,
    RefreshRequest, TokenResponse, UserResponse,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])
logger = logging.getLogger(__name__)


# ── Google Sign-In ────────────────────────────────────────────────────────────
@router.post("/google", response_model=TokenResponse, status_code=200)
async def google_auth(data: GoogleAuthRequest, db: AsyncSession = Depends(get_db)):
    """
    Single endpoint for both first-time registration and returning login.

    Android sends the Firebase ID Token from Google Sign-In.
    If the Google UID is new → account is created automatically.
    If the Google UID already exists → user is logged in.
    Either way the response is the same: access + refresh tokens.
    """
    # ── Step 1: Verify the Firebase ID Token ─────────────────────────────────
    decoded = _verify_firebase_token(data.id_token)

    google_uid: str       = decoded["uid"]
    email:      str       = decoded.get("email", "").lower().strip()
    full_name:  str       = decoded.get("name", "").strip() or email.split("@")[0]

    if not email:
        # Google tokens always carry an email — if missing, something is wrong.
        logger.warning(f"Firebase token for uid={google_uid} has no email claim.")
        raise InvalidTokenError()

    # ── Step 2: Find or create the user ──────────────────────────────────────
    # Look up by google_uid first (the stable identity).
    # Fall back to email in case the account existed before Google auth was added.
    user = await db.scalar(select(User).where(User.google_uid == google_uid))

    if user is None:
        # Check if an account with this email already exists (e.g. legacy row)
        user = await db.scalar(select(User).where(User.email == email))

    if user is None:
        # ── New user: create account and start trial ──────────────────────
        now = datetime.now(timezone.utc)
        user = User(
            email=email,
            google_uid=google_uid,
            full_name=full_name,
            hashed_password=None,           # Google users have no password
            tier=UserStatus.ACTIVE and UserTier.FREE,
            status=UserStatus.ACTIVE,
            trial_started_at=now,
            trial_expires_at=now + timedelta(days=settings.FREE_TRIAL_DAYS),
        )
        db.add(user)
        await db.flush()
        logger.info(f"New user created via Google Sign-In: uid={google_uid} email={email}")
    else:
        # ── Returning user ────────────────────────────────────────────────
        if user.status == UserStatus.SUSPENDED:
            raise AccountSuspendedError()
        if user.status == UserStatus.DELETED:
            raise InvalidTokenError()

        # Attach google_uid if this was a legacy row that didn't have it yet
        if user.google_uid is None:
            user.google_uid = google_uid
            db.add(user)
            await db.flush()

        # Keep full_name up to date if Google profile name changed
        if full_name and user.full_name != full_name:
            user.full_name = full_name
            db.add(user)
            await db.flush()

    # ── Step 3: Issue backend JWT pair ────────────────────────────────────────
    return TokenResponse(
        access_token=create_access_token(user.id, {"tier": user.tier.value}),
        refresh_token=create_refresh_token(user.id),
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


# ── Token refresh ─────────────────────────────────────────────────────────────
@router.post("/refresh", response_model=TokenResponse)
async def refresh(data: RefreshRequest, db: AsyncSession = Depends(get_db)):
    """Exchange a valid refresh token for a new access + refresh token pair."""
    try:
        payload = decode_token(data.refresh_token, expected_type="refresh")
    except JWTError as exc:
        raise TokenExpiredError() if "expired" in str(exc).lower() else InvalidTokenError()

    from uuid import UUID
    user = await db.get(User, UUID(payload["sub"]))
    if not user:
        raise InvalidTokenError()
    if user.status == UserStatus.SUSPENDED:
        raise AccountSuspendedError()
    if user.status == UserStatus.DELETED:
        raise InvalidTokenError()

    return TokenResponse(
        access_token=create_access_token(user.id, {"tier": user.tier.value}),
        refresh_token=create_refresh_token(user.id),
        expires_in=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


# ── FCM device token ──────────────────────────────────────────────────────────
@router.post("/device-token", response_model=MessageResponse)
async def register_device_token(
    data: DeviceTokenRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Register or update an FCM device token for push notifications."""
    stmt = pg_insert(DeviceToken).values(
        user_id=current_user.id,
        token=data.token,
        device_name=data.device_name,
    ).on_conflict_do_update(
        index_elements=["token"],
        set_={"user_id": current_user.id, "device_name": data.device_name},
    )
    await db.execute(stmt)
    return MessageResponse(message="Device token registered.")


# ── Current user profile ──────────────────────────────────────────────────────
@router.get("/me", response_model=UserResponse)
async def me(current_user: User = Depends(get_current_user)):
    """Returns the profile of the currently authenticated user."""
    return _user_response(current_user)


# ── Helpers ───────────────────────────────────────────────────────────────────
def _verify_firebase_token(id_token: str) -> dict:
    """
    Verifies the Firebase ID Token using Firebase Admin SDK.
    Raises InvalidTokenError on any failure so the caller always gets a
    clean 401 rather than an unhandled exception.
    """
    try:
        import firebase_admin
        from firebase_admin import auth as firebase_auth, credentials
        import os

        # Initialise the Firebase app once.  notifications.py may have already
        # done this — firebase_admin.get_app() avoids a double-init error.
        try:
            firebase_admin.get_app()
        except ValueError:
            cred_path = settings.FIREBASE_CREDENTIALS_PATH
            if not os.path.exists(cred_path):
                logger.error("Firebase credentials file not found — cannot verify ID token.")
                raise InvalidTokenError()
            firebase_admin.initialize_app(credentials.Certificate(cred_path))

        decoded = firebase_auth.verify_id_token(id_token, clock_skew_seconds=10)
        return decoded

    except InvalidTokenError:
        raise
    except firebase_auth.ExpiredIdTokenError:
        logger.warning("Firebase ID Token expired.")
        raise TokenExpiredError()
    except firebase_auth.InvalidIdTokenError as exc:
        logger.warning(f"Invalid Firebase ID Token: {exc}")
        raise InvalidTokenError()
    except Exception as exc:
        logger.error(f"Firebase token verification error: {exc}")
        raise InvalidTokenError()


def _user_response(user: User) -> UserResponse:
    quota = settings.storage_quota_bytes(user.tier.value)
    return UserResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        tier=user.tier.value,
        status=user.status.value,
        storage_used_bytes=user.storage_used_bytes,
        storage_quota_bytes=quota,
        daily_upload_bytes=user.daily_upload_bytes,
        daily_upload_limit_bytes=settings.FREE_DAILY_UPLOAD_BYTES if user.tier == UserTier.FREE else None,
        trial_expires_at=user.trial_expires_at,
        trial_expired=user.trial_expired,
        subscription_expires_at=user.subscription_expires_at,
        play_product_id=user.play_product_id,
        created_at=user.created_at,
    )