"""
tests/test_auth.py
───────────────────
Tests for POST /api/v1/auth/google and POST /api/v1/auth/refresh.
Run with: pytest tests/test_auth.py -v
"""
from __future__ import annotations

import os
import sys
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

# ── Add project root to path ──────────────────────────────────────────────────
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ── Set ALL env vars before any app module is imported ───────────────────────
os.environ["DATABASE_URL"]          = "sqlite+aiosqlite:///:memory:"
os.environ["DATABASE_URL_SYNC"]     = "sqlite:///:memory:"
os.environ["SECRET_KEY"]            = "test-secret-key-at-least-32-characters!"
os.environ["JWT_SECRET_KEY"]        = "test-jwt-secret-key-at-least-32-chars!"
os.environ["ADMIN_SECRET_KEY"]      = "test-admin-secret-key-32-characters!!"
os.environ["B2_APPLICATION_KEY_ID"] = "dummy"
os.environ["B2_APPLICATION_KEY"]    = "dummy"
os.environ["B2_BUCKET_NAME"]        = "dummy"
os.environ["B2_BUCKET_ID"]          = "dummy"
os.environ["B2_ENDPOINT_URL"]       = "https://dummy.backblaze.com"

# ── App imports (after env vars are set) ─────────────────────────────────────
from main import app
from app.database import create_all_tables
from app.database import AsyncSessionLocal


# ── Helpers ───────────────────────────────────────────────────────────────────
def make_firebase_payload(
    uid: str = "google-uid-123",
    email: str = "test@gmail.com",
    name: str = "Test User",
) -> dict:
    """Mimics exactly what firebase_auth.verify_id_token() returns."""
    return {"uid": uid, "email": email, "name": name}


# Real Firebase ID tokens are several hundred characters long.
# min_length=10 on GoogleAuthRequest means we need at least 10 chars.
FAKE_TOKEN = "fake-firebase-id-token-for-testing"


# ── Shared fixture: one HTTP client per test ──────────────────────────────────
@pytest_asyncio.fixture
async def client():
    await create_all_tables()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac


# ═══════════════════════════════════════════════════════════════════════════════
# Test 1 — New user: account created, trial starts, tokens returned
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_google_auth_new_user(client):
    payload = make_firebase_payload(uid="uid-test-1", email="newuser@gmail.com")
    with patch("app.api.auth._verify_firebase_token", return_value=payload):
        resp = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "access_token"  in body
    assert "refresh_token" in body
    assert body["token_type"] == "bearer"
    assert body["expires_in"] > 0


# ═══════════════════════════════════════════════════════════════════════════════
# Test 2 — Returning user: same google_uid logs in again, no duplicate created
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_google_auth_returning_user(client):
    payload = make_firebase_payload(uid="uid-test-2", email="returning@gmail.com")

    with patch("app.api.auth._verify_firebase_token", return_value=payload):
        resp1 = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})
        resp2 = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    assert resp1.status_code == 200, resp1.text
    assert resp2.status_code == 200, resp2.text
    assert "access_token" in resp2.json()


# ═══════════════════════════════════════════════════════════════════════════════
# Test 3 — /auth/me returns correct profile after login
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_me_returns_correct_profile(client):
    # Use a unique UID so this test is isolated from test 1
    payload = make_firebase_payload(uid="uid-test-3", email="jane@gmail.com", name="Jane Doe")

    with patch("app.api.auth._verify_firebase_token", return_value=payload):
        login = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    assert login.status_code == 200, login.text
    token = login.json()["access_token"]

    resp = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200, resp.text

    body = resp.json()
    assert body["email"]          == "jane@gmail.com"
    assert body["full_name"]      == "Jane Doe"
    assert body["tier"]           == "free"
    assert body["trial_expired"]  is False
    assert body["storage_quota_bytes"] > 0


# ═══════════════════════════════════════════════════════════════════════════════
# Test 4 — Token refresh returns a new access token
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_token_refresh(client):
    payload = make_firebase_payload(uid="uid-test-4", email="refresh@gmail.com")
    with patch("app.api.auth._verify_firebase_token", return_value=payload):
        login = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    assert login.status_code == 200, login.text
    refresh_token = login.json()["refresh_token"]

    resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})
    assert resp.status_code == 200, resp.text
    assert "access_token" in resp.json()


# ═══════════════════════════════════════════════════════════════════════════════
# Test 5 — Invalid Firebase token returns 401
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_invalid_firebase_token_returns_401(client):
    from app.exceptions import InvalidTokenError

    # FAKE_TOKEN is long enough to pass schema validation (min_length=10)
    # so the mock side_effect is actually reached
    with patch("app.api.auth._verify_firebase_token", side_effect=InvalidTokenError()):
        resp = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    assert resp.status_code == 401, resp.text
    assert resp.json()["error_code"] == "INVALID_TOKEN"


# ═══════════════════════════════════════════════════════════════════════════════
# Test 6 — Expired Firebase token returns 401
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_expired_firebase_token_returns_401(client):
    from app.exceptions import TokenExpiredError

    with patch("app.api.auth._verify_firebase_token", side_effect=TokenExpiredError()):
        resp = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    assert resp.status_code == 401, resp.text
    assert resp.json()["error_code"] == "TOKEN_EXPIRED"


# ═══════════════════════════════════════════════════════════════════════════════
# Test 7 — Suspended user cannot log in
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_suspended_user_blocked(client):
    from app.models import User, UserStatus
    from sqlalchemy import select

    payload = make_firebase_payload(uid="uid-test-7", email="suspended@gmail.com")

    # First login — creates the account
    with patch("app.api.auth._verify_firebase_token", return_value=payload):
        r = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})
    assert r.status_code == 200, r.text

    # Manually suspend in DB
    async with AsyncSessionLocal() as db:
        user = await db.scalar(select(User).where(User.email == "suspended@gmail.com"))
        user.status = UserStatus.SUSPENDED
        await db.commit()

    # Try logging in again — must be blocked
    with patch("app.api.auth._verify_firebase_token", return_value=payload):
        resp = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    assert resp.status_code == 403, resp.text
    assert resp.json()["error_code"] == "ACCOUNT_SUSPENDED"


# ═══════════════════════════════════════════════════════════════════════════════
# Test 8 — /auth/me rejects request with no token
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_me_requires_auth(client):
    resp = await client.get("/api/v1/auth/me")
    assert resp.status_code == 401, resp.text


# ═══════════════════════════════════════════════════════════════════════════════
# Test 9 — /auth/me rejects a garbage token
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_me_rejects_garbage_token(client):
    resp = await client.get(
        "/api/v1/auth/me", headers={"Authorization": "Bearer this.is.garbage.token"}
    )
    assert resp.status_code == 401, resp.text


# ═══════════════════════════════════════════════════════════════════════════════
# Test 10 — Two different Google accounts create two separate users
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_two_different_accounts(client):
    payload_a = make_firebase_payload(uid="uid-test-10a", email="user_a@gmail.com", name="User A")
    payload_b = make_firebase_payload(uid="uid-test-10b", email="user_b@gmail.com", name="User B")

    with patch("app.api.auth._verify_firebase_token", return_value=payload_a):
        r_a = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})
    assert r_a.status_code == 200, r_a.text

    with patch("app.api.auth._verify_firebase_token", return_value=payload_b):
        r_b = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})
    assert r_b.status_code == 200, r_b.text

    token_a = r_a.json()["access_token"]
    token_b = r_b.json()["access_token"]

    me_a = (await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token_a}"})).json()
    me_b = (await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token_b}"})).json()

    assert me_a["email"] == "user_a@gmail.com"
    assert me_b["email"] == "user_b@gmail.com"
    assert me_a["id"]    != me_b["id"]


# ═══════════════════════════════════════════════════════════════════════════════
# Test 11 — New user trial fields are correctly set
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_new_user_trial_fields(client):
    payload = make_firebase_payload(uid="uid-test-11", email="trialuser@gmail.com")

    with patch("app.api.auth._verify_firebase_token", return_value=payload):
        login = await client.post("/api/v1/auth/google", json={"id_token": FAKE_TOKEN})

    token = login.json()["access_token"]
    me = (await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )).json()

    assert me["trial_expired"]     is False
    assert me["tier"]              == "free"
    assert me["trial_expires_at"]  is not None
    assert me["storage_used_bytes"] == 0


# ═══════════════════════════════════════════════════════════════════════════════
# Test 12 — Refresh with invalid token returns 401
# ═══════════════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_refresh_with_invalid_token(client):
    resp = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": "not.a.real.token.value"}
    )
    assert resp.status_code == 401, resp.text