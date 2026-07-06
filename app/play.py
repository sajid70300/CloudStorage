"""
app/play.py
────────────
Google Play Developer API — subscription verification using direct HTTP.

Why direct HTTP instead of google-api-python-client?
──────────────────────────────────────────────────────
The project already has httpx. google-api-python-client adds 30+ transitive
packages for what amounts to one HTTP call. We authenticate with a short-lived
OAuth2 access token obtained from a Google service account JWT — this is the
same mechanism the SDK uses internally, just without the weight.

How authentication works (step by step)
─────────────────────────────────────────
1. We read the service account JSON file (one-time at startup).
2. To call the Play API we need a short-lived OAuth2 access token.
3. We get one by:
     a. Building a JWT signed with the service account private key.
     b. POSTing that JWT to https://oauth2.googleapis.com/token.
     c. Google responds with an access_token valid for 3600 seconds.
4. We cache that token and reuse it until it expires, then fetch a new one.
5. We call the Play API with  Authorization: Bearer <access_token>.

The Play API call
──────────────────
GET https://androidpublisher.googleapis.com/androidpublisher/v3/
        applications/{packageName}/purchases/subscriptionsv2/tokens/{token}

subscriptionsv2 is the current (non-deprecated) API. It returns:
  subscriptionState   — "ACTIVE", "IN_GRACE_PERIOD", "EXPIRED", etc.
  lineItems[0].expiryTime — RFC 3339 full datetime, e.g. "2026-07-16T14:32:17Z"

The full datetime (not just date) is what allows QA to test expiry with the
same calendar date but a different time.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# ── Active states ─────────────────────────────────────────────────────────────
# ACTIVE          — subscription is paid and current.
# IN_GRACE_PERIOD — payment failed but Google is still retrying (typically 3
#                   days). We treat this as active — the user should not lose
#                   access during Google's own retry window.
_ACTIVE_STATES = {"SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD"}

# ── Google OAuth2 token endpoint ──────────────────────────────────────────────
_TOKEN_URL  = "https://oauth2.googleapis.com/token"
_PLAY_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
_PLAY_BASE  = "https://androidpublisher.googleapis.com/androidpublisher/v3"

# ── Simple in-process token cache ────────────────────────────────────────────
# Avoids fetching a new token on every API call.
# Access tokens are valid for 3600 s; we refresh 60 s early to be safe.
@dataclass
class _TokenCache:
    access_token: str = ""
    expires_at:   float = 0.0          # Unix timestamp

_cache = _TokenCache()


# ── Result dataclass ──────────────────────────────────────────────────────────
@dataclass
class PlaySubscriptionInfo:
    """Parsed result from the Play Developer API."""
    is_active:   bool      # True if ACTIVE or IN_GRACE_PERIOD
    expiry_time: datetime  # Exact datetime the current period ends (UTC, aware)
    state:       str       # Raw state string for logging


# ── Internal helpers ──────────────────────────────────────────────────────────
def _load_service_account() -> dict:
    """Load and parse the service account JSON file."""
    path = settings.GOOGLE_SERVICE_ACCOUNT_PATH
    if not os.path.exists(path):
        raise RuntimeError(
            f"Google service account file not found at '{path}'. "
            f"Set GOOGLE_SERVICE_ACCOUNT_PATH in your .env file."
        )
    with open(path, "r") as f:
        return json.load(f)


def _build_jwt(sa: dict) -> str:
    """
    Build a signed JWT asserting we are this service account and want
    the androidpublisher scope. Google exchanges this for an access token.

    The JWT format is defined by Google's service-account auth flow:
    https://developers.google.com/identity/protocols/oauth2/service-account
    """
    import base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now    = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss":   sa["client_email"],
        "scope": _PLAY_SCOPE,
        "aud":   _TOKEN_URL,
        "iat":   now,
        "exp":   now + 3600,
    }

    def b64(data: dict) -> str:
        return base64.urlsafe_b64encode(
            json.dumps(data, separators=(",", ":")).encode()
        ).rstrip(b"=").decode()

    header_b64 = b64(header)
    claims_b64 = b64(claims)
    signing_input = f"{header_b64}.{claims_b64}".encode()

    private_key = serialization.load_pem_private_key(
        sa["private_key"].encode(), password=None
    )
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    sig_b64 = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()

    return f"{header_b64}.{claims_b64}.{sig_b64}"


def _get_access_token() -> str:
    """
    Return a valid OAuth2 access token, fetching a new one if the cached
    token has expired (or is about to expire within 60 seconds).
    """
    global _cache

    if time.time() < _cache.expires_at - 60 and _cache.access_token:
        return _cache.access_token

    sa  = _load_service_account()
    jwt = _build_jwt(sa)

    resp = httpx.post(
        _TOKEN_URL,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion":  jwt,
        },
        timeout=15,
    )
    resp.raise_for_status()
    body = resp.json()

    _cache.access_token = body["access_token"]
    _cache.expires_at   = time.time() + body.get("expires_in", 3600)

    logger.debug("[play] Fetched new Google OAuth2 access token")
    return _cache.access_token


# ── Public API ────────────────────────────────────────────────────────────────
def verify_subscription(purchase_token: str, play_product_id: str) -> PlaySubscriptionInfo:
    """
    Verify a Google Play subscription purchase token via the REST API.

    Args:
        purchase_token:  The token Google Play gave Android on purchase.
                         The same token is reused across all auto-renewals.
                         Only changes if the user cancels and re-subscribes.
        play_product_id: The subscription product ID from Play Console,
                         e.g. "plan_premium_monthly".

    Returns:
        PlaySubscriptionInfo — is_active, expiry_time (full datetime, UTC),
        and raw state string.

    Raises:
        RuntimeError:     Service account file missing or package name not set.
        httpx.HTTPError:  Network failure or non-2xx response from Google.
        Any exception propagates to the caller (payments.py / Celery task)
        which catches it and handles it appropriately.

    Note on expiry_time precision:
        Google returns expiryTime as RFC 3339, e.g. "2026-07-16T14:32:17Z".
        We store the full datetime including time-of-day. This means QA can
        test expiry with the same calendar date but a different time — the
        Celery task fires at the exact second subscription_expires_at <= now.
    """
    package_name = settings.GOOGLE_PLAY_PACKAGE_NAME
    if not package_name:
        raise RuntimeError(
            "GOOGLE_PLAY_PACKAGE_NAME is not set in .env. "
            "Set it to your Android app's package name, "
            "e.g. 'com.yourcompany.cloudstorage'."
        )

    access_token = _get_access_token()

    url = (
        f"{_PLAY_BASE}/applications/{package_name}"
        f"/purchases/subscriptionsv2/tokens/{purchase_token}"
    )

    resp = httpx.get(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    resp.raise_for_status()
    body = resp.json()

    state     = body.get("subscriptionState", "UNKNOWN")
    is_active = state in _ACTIVE_STATES

    logger.info(
        f"[play] subscriptionsv2 product={play_product_id} "
        f"state={state} token=...{purchase_token[-10:]}"
    )

    # Parse expiry time from the first line item.
    # subscriptionsv2 groups purchase items under lineItems[].
    # For a single-product subscription there is always exactly one item.
    expiry_time: Optional[datetime] = None
    line_items = body.get("lineItems", [])
    if line_items:
        raw_expiry = line_items[0].get("expiryTime")
        if raw_expiry:
            # Replace trailing Z with +00:00 for Python 3.10 compatibility.
            # (Python 3.11+ fromisoformat handles Z natively, but 3.10 does not.)
            expiry_time = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))

    if expiry_time is None:
        logger.warning(
            f"[play] No expiryTime in response for token ...{purchase_token[-10:]}. "
            f"Treating subscription as expired."
        )
        expiry_time = datetime.now(timezone.utc)

    # Guarantee timezone-aware UTC regardless of what Google returned
    if expiry_time.tzinfo is None:
        expiry_time = expiry_time.replace(tzinfo=timezone.utc)

    return PlaySubscriptionInfo(
        is_active=is_active,
        expiry_time=expiry_time,
        state=state,
    )