"""Register/track SHOPLINE webhook subscriptions for a store.

Confirmed live (2026-06-16):
  POST /admin/openapi/{ver}/webhooks.json
    body {"webhook": {"topic": "...", "address": "...", "api_version": "<ver>"}}
  GET  /admin/openapi/{ver}/webhooks.json -> {"webhooks": [{id, topic, address, ...}]}
  ⚠️ Topics are PLURAL (products/update, orders/create), not singular.
  ⚠️ orders/update + products/inventory_update are NOT subscribable.
Assumed (Shopify-compatible REST, NOT yet confirmed live):
  DELETE /admin/openapi/{ver}/webhooks/{id}.json
No update endpoint is known, so a subscription on the wrong api_version is
deleted and recreated.

The subscription api_version is settings.SHOPLINE_WEBHOOK_API_VERSION (separate
from the Admin API path version). SHOPLINE retired every version before
2025-03-01 on 2026-09-30, so existing subscriptions pinned to an older version
must be migrated: re-run registration for each store (POST /api/sync/webhooks/register).
"""
import logging
from collections import defaultdict
from typing import Dict, List

from sqlalchemy.orm import Session

from app.config import settings
from app.models import ShoplineStore, ShoplineWebhook
from app.services.shopline_client import ShoplineClient
from app.services.store_tokens import open_store_client

logger = logging.getLogger(__name__)

# Subscribable topics we want (PLURAL, confirmed valid).
WEBHOOK_TOPICS = [
    "products/create",
    "products/update",
    "products/delete",
    "orders/create",
    "orders/cancelled",
    "orders/fulfilled",
]


def _callback_address() -> str:
    return f"{settings.app_url}/api/webhooks/shopline"


def _list_existing(client: ShoplineClient) -> List[dict]:
    try:
        resp = client.get("/webhooks.json")
        return resp.get("webhooks") or []
    except Exception as e:
        logger.warning("Could not list existing SHOPLINE webhooks: %s", e)
        return []


def _create(client: ShoplineClient, topic: str, address: str, version: str):
    resp = client.post("/webhooks.json", {
        "webhook": {"topic": topic, "address": address, "api_version": version}
    })
    sub = resp.get("webhook") or resp
    return sub.get("id")


def register_webhooks(db: Session, store: ShoplineStore) -> Dict:
    """Subscribe the store to WEBHOOK_TOPICS at the configured api_version.

    Per topic (subscriptions for our address only):
      * one on the configured version (or, failing that, one whose version the
        list doesn't report) is adopted; any on another version are deleted;
      * if only other-version ones exist, they are deleted and a new one is
        created (delete first: SHOPLINE, like Shopify, is expected to reject a
        second subscription for the same topic+address).
    A failed delete leaves the old subscription and reports the topic "failed".
    A create that fails after a delete marks the tracked row inactive and
    reports "failed" — re-run registration to recover.
    """
    address = _callback_address()
    version = settings.SHOPLINE_WEBHOOK_API_VERSION
    result = {"registered": [], "adopted": [], "migrated": [], "failed": [],
              "address": address, "api_version": version}
    client = open_store_client(db, store)
    try:
        by_topic: Dict[str, List[dict]] = defaultdict(list)
        for w in _list_existing(client):
            if w.get("address") == address:
                by_topic[w.get("topic")].append(w)

        for topic in WEBHOOK_TOPICS:
            subs = by_topic.get(topic, [])
            current = [w for w in subs if w.get("api_version") == version]
            unknown = [w for w in subs if not w.get("api_version")]
            stale = [w for w in subs if w.get("api_version") and w.get("api_version") != version]
            keep = (current or unknown or [None])[0]
            deleted = False
            try:
                for w in stale:
                    logger.info("Migrating SHOPLINE webhook %s for %s: api_version %s -> %s",
                                topic, store.merchant_id, w.get("api_version"), version)
                    client.delete(f"/webhooks/{w.get('id')}.json")
                    deleted = True
                if keep is not None:
                    if keep.get("api_version") != version:
                        logger.warning("SHOPLINE webhook %s for %s reports no api_version; adopted as-is",
                                       topic, store.merchant_id)
                    _track(db, store, topic, keep.get("id"))
                    result["adopted"].append(topic)
                    continue
                sub_id = _create(client, topic, address, version)
                _track(db, store, topic, sub_id)
                result["migrated" if deleted else "registered"].append(topic)
            except Exception as e:
                logger.warning("Failed to register SHOPLINE webhook %s for %s: %s",
                               topic, store.merchant_id, e)
                result["failed"].append(topic)
                if deleted and keep is None:
                    _mark_inactive(db, store, topic)
    finally:
        client.close()
    logger.info("SHOPLINE webhook registration for %s: %d new, %d migrated, %d adopted, %d failed",
                store.merchant_id, len(result["registered"]), len(result["migrated"]),
                len(result["adopted"]), len(result["failed"]))
    return result


def _mark_inactive(db: Session, store: ShoplineStore, topic: str) -> None:
    """The subscription was deleted but not recreated: don't claim it's active."""
    try:
        (db.query(ShoplineWebhook)
         .filter(ShoplineWebhook.merchant_id == store.merchant_id, ShoplineWebhook.topic == topic)
         .update({"status": "inactive"}))
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning("Could not mark SHOPLINE webhook %s inactive for %s: %s", topic, store.merchant_id, e)


def _track(db: Session, store: ShoplineStore, topic: str, subscription_id) -> None:
    existing = (
        db.query(ShoplineWebhook)
        .filter(ShoplineWebhook.merchant_id == store.merchant_id, ShoplineWebhook.topic == topic)
        .first()
    )
    sub_id = str(subscription_id) if subscription_id is not None else None
    if existing:
        if sub_id:
            existing.subscription_id = sub_id
        existing.status = "active"
    else:
        db.add(ShoplineWebhook(
            store_id=store.id, merchant_id=store.merchant_id,
            topic=topic, subscription_id=sub_id, status="active",
        ))
    db.commit()
