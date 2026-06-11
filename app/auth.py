"""
app/auth.py
────────────
JWT creation/validation and FastAPI auth dependencies.

Password hashing helpers have been removed — authentication is handled
entirely via Google Sign-In on the Android side. The only passwords in
the system are admin accounts (created via create_admin.py), which use
their own separate secret key and are not affected here.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db

# Kept for admin password hashing only (create_admin.py / admin login).
_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer_scheme = HTTPBearer(auto_error=False)


# ── Admin password helpers (admin use only) ───────────────────────────────────
def hash_password(plain: str) -> str:
    """Used only by create_admin.py to hash the admin account password."""
    return _pwd_context.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    """Used only by the admin login endpoint."""
    return _pwd_context.verify(plain, hashed)


# ── Token helpers ─────────────────────────────────────────────────────────────
def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def create_access_token(subject: str | UUID, extra: Optional[Dict[str, Any]] = None) -> str:
    expire = _utcnow() + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    payload: Dict[str, Any] = {
        "sub": str(subject),
        "type": "access",
        "iat": _utcnow(),
        "exp": expire,
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_refresh_token(subject: str | UUID) -> str:
    expire = _utcnow() + timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS)
    payload: Dict[str, Any] = {
        "sub": str(subject),
        "type": "refresh",
        "iat": _utcnow(),
        "exp": expire,
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_token(token: str, expected_type: str = "access") -> Dict[str, Any]:
    payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    if payload.get("type") != expected_type:
        raise JWTError(f"Expected token type '{expected_type}'")
    return payload


def create_admin_token(username: str) -> str:
    expire = _utcnow() + timedelta(minutes=settings.ADMIN_TOKEN_EXPIRE_MINUTES)
    payload: Dict[str, Any] = {
        "sub": username,
        "type": "admin",
        "iat": _utcnow(),
        "exp": expire,
    }
    return jwt.encode(payload, settings.ADMIN_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_admin_token(token: str) -> Dict[str, Any]:
    payload = jwt.decode(token, settings.ADMIN_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    if payload.get("type") != "admin":
        raise JWTError("Not an admin token")
    return payload


# ── FastAPI dependencies ──────────────────────────────────────────────────────
async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
):
    """
    Validates the Bearer JWT issued by this backend (not the Firebase ID Token).
    All protected endpoints use this dependency — nothing changes here.
    """
    from app.exceptions import InvalidTokenError, TokenExpiredError
    from app.models import User, UserStatus

    if not credentials:
        raise InvalidTokenError()

    try:
        payload = decode_token(credentials.credentials, expected_type="access")
    except JWTError as exc:
        if "expired" in str(exc).lower():
            raise TokenExpiredError()
        raise InvalidTokenError()

    try:
        user_id = UUID(payload.get("sub", ""))
    except ValueError:
        raise InvalidTokenError()

    user = await db.get(User, user_id)
    if not user or user.status in (UserStatus.DELETED, UserStatus.SUSPENDED):
        raise InvalidTokenError()

    return user


async def get_current_admin(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> Dict[str, Any]:
    from app.exceptions import AdminAccessDeniedError

    if not credentials:
        raise AdminAccessDeniedError()
    try:
        return decode_admin_token(credentials.credentials)
    except JWTError:
        raise AdminAccessDeniedError()