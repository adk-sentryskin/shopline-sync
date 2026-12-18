"""SHOPLINE webhook receiver.

⚠️ SHOPLINE requires a 200 ACK within 5 seconds → we verify + ack immediately
and process in a BackgroundTask. HMAC is base16 hex (X-Shopline-Hmac-Sha256).

Every state-changing route depends on ``verified_webhook_body``: a missing or
invalid signature gets 401 and is never processed. WEBHOOK_VERIFY_STRICT=false
is a rollout escape hatch: the failure is logged at WARNING and acked 200.
Product/order webhooks are then still processed (an upsert from SHOPLINE's own
data is recoverable); the GDPR routes are NOT — an unsigned
``merchants/redact`` would otherwise let anyone wipe a store by its handle.
Logs carry topic + validity only; never headers or body (customer PII).
"""
import json
import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.services import gdpr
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
    request.state.webhook_hmac_valid = valid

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
# HMAC is verified by ``verified_webhook_body`` (401 on a bad signature, same as
# every other webhook route). Handlers are plain ``def``: the GDPR work is
# blocking DB I/O, so FastAPI runs it in the threadpool.
def _unverified_compliance(request: Request) -> bool:
    """True when the escape hatch let an unsigned compliance webhook through.

    Deleting a store's data/tokens is irreversible, so these are acked 200 but
    never acted on. Genuine deliveries are signed; this only drops forgeries,
    or real requests when the secret is misconfigured, which the WARNING flags
    (rerun them by hand once the secret is fixed).
    """
    if getattr(request.state, "webhook_hmac_valid", False):
        return False
    logger.warning("SHOPLINE compliance webhook NOT processed: HMAC invalid (escape hatch) path=%s",
                   request.url.path)
    return True


def _compliance_handle_and_payload(request: Request, raw: bytes) -> tuple[Optional[str], dict]:
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return _extract_handle(headers, payload), payload


@router.post("/customers/data_request")
def gdpr_customer_data_request(
    request: Request,
    raw: bytes = Depends(verified_webhook_body),
    db: Session = Depends(get_db),
):
    """GDPR: merchant requests a customer's stored data. ACK 200."""
    if _unverified_compliance(request):
        return {"status": "ok"}
    handle, payload = _compliance_handle_and_payload(request, raw)
    gdpr.process_data_request(db, handle, payload)
    return {"status": "ok"}


@router.post("/customers/redact")
def gdpr_customer_redact(
    request: Request,
    raw: bytes = Depends(verified_webhook_body),
    db: Session = Depends(get_db),
):
    """GDPR: delete a customer's personal data (order rows carrying PII). ACK 200."""
    if _unverified_compliance(request):
        return {"status": "ok"}
    handle, payload = _compliance_handle_and_payload(request, raw)
    order_ids = payload.get("orders_to_redact") or payload.get("orders") or []
    customer = payload.get("customer")
    customer_id = customer.get("id") if isinstance(customer, dict) else None
    gdpr.redact_customer(db, handle, order_ids, customer_id)
    return {"status": "ok"}


@router.post("/merchants/redact")
def gdpr_merchants_redact(
    request: Request,
    raw: bytes = Depends(verified_webhook_body),
    db: Session = Depends(get_db),
):
    """SHOPLINE app-uninstall + store data deletion.

    SHOPLINE has no immediate ``app/uninstalled`` topic; it sends ``merchants/redact``
    ~48h after uninstall (with store_id/store_domain). This is the canonical uninstall
    signal: delete all of the store's data + deactivate + clear tokens. ACK 200.
    """
    if _unverified_compliance(request):
        return {"status": "ok"}
    handle, _payload = _compliance_handle_and_payload(request, raw)
    gdpr.redact_shop(db, handle)
    return {"status": "ok"}


@router.post("/shop/redact")
def gdpr_shop_redact(
    request: Request,
    raw: bytes = Depends(verified_webhook_body),
    db: Session = Depends(get_db),
):
    """Alias of ``merchants/redact`` (Shopify topic name), kept for compatibility. ACK 200."""
    if _unverified_compliance(request):
        return {"status": "ok"}
    handle, _payload = _compliance_handle_and_payload(request, raw)
    gdpr.redact_shop(db, handle)
    return {"status": "ok"}
