"""SHOPLINE webhook receiver.

⚠️ SHOPLINE requires a 200 ACK within 5 seconds → we verify + ack immediately
and process in a BackgroundTask. HMAC is base16 hex (X-Shopline-Hmac-Sha256).

Every state-changing route depends on ``verified_webhook_body``: a missing or
invalid signature gets 401 and is never processed. WEBHOOK_VERIFY_STRICT=false
is an escape hatch only (log a WARNING and accept) — never in production.
Logs carry topic + validity only; never headers or body (customer PII).
"""
import json
import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request

from app.config import settings
from app.services.webhook_processor import process_webhook
from app.utils.webhook_verification import extract_webhook_topic, verify_webhook

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


async def verified_webhook_body(request: Request) -> bytes:
    """Return the raw body iff X-Shopline-Hmac-Sha256 is a valid signature of it.

    Invalid/missing signature → 401 (generic detail), unless the
    WEBHOOK_VERIFY_STRICT=false escape hatch is set, in which case it is logged
    at WARNING and accepted.
    """
    raw = await request.body()
    topic = extract_webhook_topic({k.lower(): v for k, v in request.headers.items()})
    valid = verify_webhook(raw, request.headers.get("x-shopline-hmac-sha256"))

    logger.info("SHOPLINE webhook received topic=%s hmac_valid=%s", topic, valid)

    if valid:
        return raw
    if settings.WEBHOOK_VERIFY_STRICT:
        logger.warning("SHOPLINE webhook rejected: invalid HMAC topic=%s", topic)
        raise HTTPException(status_code=401, detail="Unauthorized")
    logger.warning(
        "SHOPLINE webhook HMAC invalid but accepted (WEBHOOK_VERIFY_STRICT=false) topic=%s",
        topic,
    )
    return raw


def _extract_handle(headers: dict, payload: dict) -> Optional[str]:
    """Resolve the store handle from headers (preferred) or payload."""
    dom = headers.get("x-shopline-shop-domain") or headers.get("x-shopline-handle")
    if dom:
        return dom.split(".myshopline.com")[0].strip().lower()
    h = payload.get("handle") or payload.get("shop_handle")
    return h.strip().lower() if isinstance(h, str) else None


@router.get("/")
async def webhooks_info():
    return {"router": "webhooks", "verify_strict": settings.WEBHOOK_VERIFY_STRICT}


@router.post("/shopline")
async def receive_shopline_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    raw: bytes = Depends(verified_webhook_body),
):
    """HMAC verified by the dependency; ACK 200 within 5s, process in background."""
    headers = {k.lower(): v for k, v in request.headers.items()}
    topic = extract_webhook_topic(headers)

    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        logger.warning("Webhook body not JSON (topic=%s)", topic)
        return {"status": "ok"}
    if not isinstance(payload, dict):
        logger.warning("Webhook body not a JSON object (topic=%s)", topic)
        return {"status": "ok"}

    handle = _extract_handle(headers, payload)
    background_tasks.add_task(process_webhook, topic, handle, payload)
    return {"status": "ok"}


# --- GDPR mandatory compliance webhooks (required to publish the app) ---
@router.post("/customers/redact")
async def gdpr_customer_redact(raw: bytes = Depends(verified_webhook_body)):
    """GDPR: customer data deletion. HMAC-verified ACK 200.

    TODO: process the redaction (delete the customer's data) in a background task.
    """
    return {"status": "ok"}


@router.post("/shop/redact")
async def gdpr_shop_redact(raw: bytes = Depends(verified_webhook_body)):
    """GDPR: store data deletion. HMAC-verified ACK 200.

    TODO: process the redaction (delete the store's data) in a background task.
    """
    return {"status": "ok"}
