"""
app/api/payments.py
────────────────────
POST /payments/verify-purchase

Called by Android immediately after a successful Google Play purchase.

Flow:
  1. Android completes purchase via Google Play Billing.
  2. Android calls this endpoint with the purchase_token + play_product_id.
  3. We call the Play Developer API to verify the token is genuine.
  4. We check the subscription is in an ACTIVE or IN_GRACE_PERIOD state.
  5. We derive the correct tier from PLAY_PRODUCT_TO_TIER in config.py.
  6. We upgrade the user, store the token + expiry, restore any trashed
     files (if the user was in the Day 30–37 window).
  7. We return the new tier + exact subscription_expires_at datetime.

When to call this endpoint:
  - First-time purchase: Android calls immediately after Play confirms.
  - Plan switch (e.g. Classic → Premium): Android calls with the NEW token
    and NEW product ID. We overwrite the stored token unconditionally —
    no validation against the old token is needed or wanted.
  - Renewals: NOT called by Android. The Celery task handles renewals
    automatically by calling the Play API with the stored token.

The exact datetime in the response is intentional — QA can test
expiry scenarios with the same calendar date but a different time.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import PLAY_PRODUCT_TO_TIER
from app.database import get_db
from app.exceptions import InvalidPurchaseTokenError, SubscriptionNotActiveError
from app.models import File, FileStatus, User, UserTier
from app.schemas import VerifyPurchaseRequest, VerifyPurchaseResponse
from app import play, storage as b2

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["Payments"])


@router.post("/verify-purchase", response_model=VerifyPurchaseResponse, status_code=200)
async def verify_purchase(
    data: VerifyPurchaseRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Verify a Google Play purchase token and upgrade the user's tier.

    Android must call this after every NEW purchase or plan switch.
    The purchase_token is always overwritten unconditionally — this
    correctly handles plan switches where Google issues a new token.
    """
    # 1. Resolve tier from product ID (map lives in config.py)
    new_tier = PLAY_PRODUCT_TO_TIER.get(data.play_product_id)
    if new_tier is None:
        logger.warning(
            f"[payments] Unknown play_product_id='{data.play_product_id}' "
            f"from user={current_user.id}"
        )
        raise InvalidPurchaseTokenError()

    # 2. Verify token with Google Play Developer API
    #
    # play.verify_subscription() makes real, synchronous network calls
    # (httpx.get/post — including the OAuth2 token fetch inside
    # _get_access_token when the cached token has expired). Run it in a
    # worker thread via asyncio.to_thread so a slow/hanging call to Google
    # doesn't block the event loop for every other request on this worker.
    try:
        info = await asyncio.to_thread(
            play.verify_subscription, data.purchase_token, data.play_product_id
        )
    except Exception as exc:
        logger.error(
            f"[payments] Play API verification failed "
            f"for user={current_user.id} product={data.play_product_id}: {exc}"
        )
        raise InvalidPurchaseTokenError()

    # 3. Check the subscription is actually active
    if not info.is_active:
        logger.warning(
            f"[payments] Subscription not active: state={info.state} "
            f"user={current_user.id} product={data.play_product_id}"
        )
        raise SubscriptionNotActiveError()

    # 4. Capture whether the user was in the Day 30–37 trash window BEFORE
    #    changing the tier — once the tier changes this check would be wrong.
    was_in_trash_window = (
        current_user.tier == UserTier.FREE and current_user.trial_expired
    )

    # 5. Upgrade the user.
    #    purchase_token is overwritten unconditionally — this is correct
    #    for plan switches where Google issues a brand-new token.
    now = datetime.now(timezone.utc)
    current_user.tier                    = new_tier
    current_user.trial_expired           = False
    current_user.trial_expires_at        = None
    current_user.upgraded_at             = now
    current_user.purchase_token          = data.purchase_token          # always overwrite
    current_user.play_product_id         = data.play_product_id         # always overwrite
    current_user.subscription_expires_at = info.expiry_time             # full datetime with time
    db.add(current_user)

    # 6. If the user was in the Day 30–37 trash window, restore all trashed files.
    if was_in_trash_window:
        trashed_files = list(await db.scalars(
            select(File).where(
                File.owner_id == current_user.id,
                File.status   == FileStatus.TRASH,
            )
        ))
        restored = 0
        for f in trashed_files:
            try:
                orig_key          = await asyncio.to_thread(
                    b2.restore_from_trash, current_user.id, f.stored_filename
                )
                f.status          = FileStatus.ACTIVE
                f.b2_key          = orig_key
                f.trashed_at      = None
                f.trash_delete_at = None
                db.add(f)
                restored += 1
            except Exception as exc:
                # Log but never fail the upgrade because of a single file.
                logger.error(
                    f"[payments] Failed to restore file {f.id} "
                    f"for user={current_user.id}: {exc}"
                )

        if trashed_files:
            logger.info(
                f"[payments] Restored {restored}/{len(trashed_files)} trashed files "
                f"for user={current_user.id} after upgrade"
            )

    await db.flush()

    logger.info(
        f"[payments] User {current_user.id} upgraded to {new_tier.value} "
        f"product={data.play_product_id} "
        f"expires={info.expiry_time.isoformat()}"
    )

    return VerifyPurchaseResponse(
        message=f"Subscription verified. You are now on the {new_tier.value.capitalize()} plan.",
        tier=new_tier.value,
        play_product_id=data.play_product_id,
        subscription_expires_at=info.expiry_time,
    )