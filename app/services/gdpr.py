"""GDPR / data-compliance handlers for SHOPLINE (mandatory to publish the app).

SHOPLINE (like Shopify) sends three compliance webhooks:
  - customers/data_request : merchant asks for a customer's stored data
  - customers/redact       : delete a customer's personal data
  - shop/redact            : delete all of a store's data (sent after uninstall)

This app stores product/order/content data keyed by merchant. Customer PII lives
inside ``shopline_orders.raw_data``; deleting the order rows removes it.
"""
import logging

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import (
    STORE_DISCONNECTED,
    ShoplineDocument,
    ShoplineOrder,
    ShoplineProduct,
    ShoplineStore,
    ShoplineWebhook,
)

logger = logging.getLogger(__name__)


def _resolve_store(db: Session, handle: str):
    if not handle:
        return None
    return (
        db.query(ShoplineStore)
        .filter(ShoplineStore.shop_handle == handle)
        .first()
    )


def redact_shop(db: Session, handle: str) -> dict:
    """Delete every record we hold for a store and clear its tokens.

    Triggered by ``shop/redact`` (Shopline sends it after uninstall). Idempotent:
    a missing store is a safe no-op.
    """
    store = _resolve_store(db, handle)
    if store is None:
        logger.info("GDPR shop/redact: no store for handle=%s (noop)", handle)
        return {"status": "ok", "store_found": False}

    mid = store.merchant_id
    deleted = {
        "products": db.query(ShoplineProduct)
        .filter(ShoplineProduct.merchant_id == mid)
        .delete(synchronize_session=False),
        "orders": db.query(ShoplineOrder)
        .filter(ShoplineOrder.merchant_id == mid)
        .delete(synchronize_session=False),
        "documents": db.query(ShoplineDocument)
        .filter(ShoplineDocument.merchant_id == mid)
        .delete(synchronize_session=False),
        "webhooks": db.query(ShoplineWebhook)
        .filter(ShoplineWebhook.store_id == store.id)
        .delete(synchronize_session=False),
    }

    # Deactivate the store and clear sensitive tokens (mirror /disconnect).
    # STORE_DISCONNECTED makes store_tokens refuse to refresh it, including a
    # refresh already waiting on the row lock (it re-reads is_active).
    store.is_active = STORE_DISCONNECTED
    store.access_token = None
    store.refresh_token = None
    db.commit()

    logger.info("GDPR shop/redact complete: merchant=%s deleted=%s", mid, deleted)
    return {"status": "ok", "store_found": True, "deleted": deleted}


def redact_customer(db: Session, handle: str, order_ids, customer_id=None) -> dict:
    """Delete the customer's order rows (which carry PII in raw_data).

    Triggered by ``customers/redact``. ``order_ids`` is SHOPLINE's
    ``orders_to_redact`` list: SHOPLINE order *ids*, whereas rows are keyed on
    the order *name* (``#1001``, see order_sync.parse_shopline_order), so both
    ``raw_data->>'id'`` and ``order_number`` are matched. Every order whose
    ``raw_data.customer.id`` is ``customer_id`` is deleted too: the customer's
    PII is in each of their orders, named or not. Always scoped to the store.
    """
    store = _resolve_store(db, handle)
    if store is None:
        logger.info("GDPR customers/redact: no store for handle=%s (noop)", handle)
        return {"status": "ok", "store_found": False, "orders_redacted": 0}

    ids = [str(o) for o in (order_ids or []) if o is not None and str(o)]
    match = []
    if ids:
        match += [ShoplineOrder.order_number.in_(ids), ShoplineOrder.raw_data["id"].astext.in_(ids)]
    if customer_id is not None and str(customer_id):
        match.append(ShoplineOrder.raw_data["customer"]["id"].astext == str(customer_id))

    redacted = 0
    if match:
        redacted = (
            db.query(ShoplineOrder)
            .filter(ShoplineOrder.merchant_id == store.merchant_id, or_(*match))
            .delete(synchronize_session=False)
        )
        db.commit()

    logger.info(
        "GDPR customers/redact: merchant=%s orders_redacted=%d",
        store.merchant_id, redacted,
    )
    return {"status": "ok", "store_found": True, "orders_redacted": redacted}


def process_data_request(db: Session, handle: str, payload: dict) -> dict:
    """Acknowledge a ``customers/data_request``.

    We hold no standalone customer profile — any customer data lives in order
    ``raw_data``. Record the request so the store owner can fulfil the export
    within the compliance window; no data is mutated here.
    """
    store = _resolve_store(db, handle)
    customer = (payload or {}).get("customer") or {}
    logger.info(
        "GDPR customers/data_request: handle=%s store_found=%s customer_id=%s orders=%s",
        handle, store is not None,
        customer.get("id"),
        (payload or {}).get("orders_requested"),
    )
    return {"status": "ok", "store_found": store is not None}
