"""
app/notifications.py
─────────────────────
Firebase Cloud Messaging push notifications.
Silently no-ops if firebase-service-account.json is missing —
so dev environment works without Firebase configured.
"""
from __future__ import annotations

import logging
import os
from typing import List, Optional

from app.config import settings

logger = logging.getLogger(__name__)

_initialized = False
_available   = False


def _init() -> bool:
    global _initialized, _available
    if _initialized:
        return _available

    _initialized = True
    path = settings.FIREBASE_CREDENTIALS_PATH

    if not os.path.exists(path):
        logger.warning(f"Firebase credentials not found at '{path}'. Push notifications disabled.")
        return False

    try:
        import firebase_admin
        from firebase_admin import credentials
        firebase_admin.initialize_app(credentials.Certificate(path))
        _available = True
        logger.info("Firebase initialized successfully.")
    except Exception as exc:
        logger.error(f"Firebase init failed: {exc}")

    return _available


def send_push(tokens: List[str], title: str, body: str, data: Optional[dict] = None) -> int:
    """Send to a list of FCM tokens. Returns success count."""
    if not tokens or not _init():
        return 0

    try:
        from firebase_admin import messaging
        messages = [
            messaging.Message(
                notification=messaging.Notification(title=title, body=body),
                data=data or {},
                token=token,
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(channel_id="cloud_storage_alerts"),
                ),
            )
            for token in tokens
        ]
        resp = messaging.send_each(messages)
        if resp.failure_count:
            for i, r in enumerate(resp.responses):
                if not r.success:
                    logger.warning(f"Push failed for token ...{tokens[i][-10:]}: {r.exception}")
        return resp.success_count
    except Exception as exc:
        logger.error(f"Push send error: {exc}")
        return 0


# ── Pre-built messages ────────────────────────────────────────────────────────
def push_trial_warning_5_days(tokens: List[str]) -> None:
    send_push(tokens, "Trial Expiring Soon",
              "Your free trial expires in 5 days. Upgrade to keep your data.",
              {"type": "trial_warning", "days_remaining": "5"})

def push_trial_warning_2_days(tokens: List[str]) -> None:
    send_push(tokens, "Trial Expiring in 2 Days",
              "Upgrade now to avoid losing all your files.",
              {"type": "trial_warning", "days_remaining": "2"})

def push_trial_expired(tokens: List[str]) -> None:
    send_push(tokens, "Trial Expired",
              "Your trial has expired. Upgrade within 7 days or your files will be deleted.",
              {"type": "trial_expired"})

def push_final_deletion_warning(tokens: List[str]) -> None:
    send_push(tokens, "Files Deleted Tomorrow",
              "Your files will be permanently deleted tomorrow. Upgrade now to recover them.",
              {"type": "final_deletion_warning"})

def push_files_permanently_deleted(tokens: List[str]) -> None:
    send_push(tokens, "Files Permanently Deleted",
              "Your free trial data has been permanently deleted.",
              {"type": "files_deleted"})

def push_subscription_expired(tokens: List[str]) -> None:
    send_push(tokens, "Subscription Expired",
              "Your paid plan has expired. Upgrade again to restore full access.",
              {"type": "subscription_expired"})


# ── TEMP-TEST: file-upload push (verifying the FCM pipeline only) ────────────
# Wired up from POST /upload/confirm in upload.py so notification delivery can
# be checked immediately, instead of waiting for a scheduled Celery job
# (trial expiry / trash cleanup / subscription expiry) to fire one naturally.
# Unlike the push_* helpers above (which return None), this returns the
# send_push() success count so the caller can log how many devices actually
# received it.
# REMOVE this function (and its call site in upload.py's confirm_upload)
# once testing is done.
def push_file_uploaded(tokens: List[str], filename: str) -> int:
    return send_push(tokens, "File Uploaded",
                     f"'{filename}' has been uploaded successfully.",
                     {"type": "file_uploaded", "filename": filename})