"""The only place that reads a store's SHOPLINE access token.

SHOPLINE access tokens live ~10h and are rotated by an app-signed refresh call
(app.services.shopline_oauth.refresh_access_token). Every Admin API call goes
through ``open_store_client`` / ``get_valid_access_token`` so that:

* a token within REFRESH_WINDOW of ``token_expires_at`` is refreshed first;
* refreshes are serialized per store with ``SELECT ... FOR UPDATE`` on the
  store row — a refresh may rotate the token, so two Cloud Run instances
  refreshing concurrently could otherwise each invalidate the other's token;
* a 401 from the Admin API force-refreshes once and the request is replayed;
* a permanent refresh failure marks the store STORE_NEEDS_REAUTH so the
  merchant is asked to reconnect instead of every call failing silently.

Lint rule TOKEN-VIA-GETTER rejects ``.access_token`` reads anywhere else.
"""
import logging
from datetime import UTC, datetime, timedelta
from typing import Callable, Optional

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import STORE_ACTIVE, STORE_DISCONNECTED, STORE_NEEDS_REAUTH, ShoplineStore
from app.services import shopline_oauth
from app.services.shopline_client import ShoplineClient

logger = logging.getLogger(__name__)

REFRESH_WINDOW = timedelta(minutes=10)
# Bound the wait for another worker's refresh. Longer than the refresh HTTP
# timeout (15s, shopline_oauth._post_signed) so a normal concurrent refresh
# completes, short enough that a stuck one can't pin threads/connections forever.
LOCK_TIMEOUT = "20s"


class StoreNeedsReauth(Exception):
    """The store's token can't be refreshed; the merchant must reconnect."""


def has_access_token(store: ShoplineStore) -> bool:
    """Whether the store holds a (decryptable) token. Does not check expiry."""
    return bool(store.access_token)


def save_tokens(store: ShoplineStore, tokens: dict) -> None:
    """Persist a token-create/refresh result on the store (encrypted by the
    model's hybrid setter, exactly like the OAuth callback always did)."""
    store.access_token = tokens["access_token"]
    store.token_expires_at = tokens.get("token_expires_at")
    if tokens.get("scope"):
        store.scopes = tokens["scope"]


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _needs_refresh(store: ShoplineStore, now: datetime) -> bool:
    expires = _aware(store.token_expires_at)
    # Unknown expiry: use the token; a 401 will force a refresh.
    return expires is not None and now >= expires - REFRESH_WINDOW


def _still_usable(store: ShoplineStore, now: datetime) -> bool:
    expires = _aware(store.token_expires_at)
    return expires is None or now < expires


def _is_permanent(exc: Exception) -> bool:
    """Only an explicit auth rejection (HTTP 401/403) of the refresh call means
    the merchant must reconnect. Everything else — other 4xx, SHOPLINE error
    codes, unparsable bodies, a missing token — may be transient or our own bug
    (the refresh body is unconfirmed), and must not lock merchants out."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403)


def get_valid_access_token(
    db: Session,
    store: ShoplineStore,
    *,
    force: bool = False,
    rejected_token: Optional[str] = None,
    refresh: Optional[Callable[[str], dict]] = None,
    now: Optional[Callable[[], datetime]] = None,
) -> str:
    """Return a usable access token for ``store``, refreshing if needed.

    ``force`` (after a 401) refreshes even if the clock says the token is fine,
    unless another worker already rotated it away from ``rejected_token``.
    Raises StoreNeedsReauth when the merchant must reconnect.

    Session contract: when a refresh is needed this locks the store row in the
    caller's session and then commits (or rolls back) that session — that is
    what releases the lock. Call it with no unflushed/uncommitted work pending.
    """
    refresh = refresh or shopline_oauth.refresh_access_token
    now = now or (lambda: datetime.now(UTC))

    if store.is_active == STORE_NEEDS_REAUTH:
        raise StoreNeedsReauth(store.merchant_id)
    if store.is_active == STORE_DISCONNECTED:
        raise StoreNeedsReauth(store.merchant_id)
    token = store.access_token
    if token and not force and not _needs_refresh(store, now()):
        return token

    # Serialize refreshes for this store across workers/instances.
    db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    locked = (
        db.query(ShoplineStore)
        .filter(ShoplineStore.id == store.id)
        .populate_existing()
        .with_for_update()
        .one()
    )
    token = locked.access_token
    if locked.is_active in (STORE_NEEDS_REAUTH, STORE_DISCONNECTED):
        # Disconnected while we waited: never resurrect it with a fresh token.
        db.commit()
        raise StoreNeedsReauth(locked.merchant_id)
    if token and (token != rejected_token if force else not _needs_refresh(locked, now())):
        db.commit()  # someone else refreshed while we waited for the lock
        return token

    try:
        tokens = refresh(locked.shop_handle)
        if not tokens.get("access_token"):
            raise ValueError("SHOPLINE refresh returned no accessToken")
    except Exception as e:
        if token and not force and _still_usable(locked, now()):
            # Inside the early-refresh window: keep using the current token and
            # try again on the next call rather than failing this one.
            logger.error("SHOPLINE token refresh failed for %s; current token still valid: %s",
                         locked.merchant_id, e)
            db.commit()
            return token
        if _is_permanent(e):
            locked.is_active = STORE_NEEDS_REAUTH
            db.commit()
            logger.error("SHOPLINE token refresh failed permanently for %s; store marked needs-reauth: %s",
                         locked.merchant_id, e)
            raise StoreNeedsReauth(locked.merchant_id) from e
        db.rollback()
        raise

    save_tokens(locked, tokens)
    db.commit()
    logger.info("SHOPLINE token refreshed for %s (expires %s)", locked.merchant_id, locked.token_expires_at)
    return tokens["access_token"]


def open_store_client(db: Session, store: ShoplineStore, **client_kwargs) -> ShoplineClient:
    """A ShoplineClient for ``store`` with a fresh token and 401 -> refresh-once.

    If that forced refresh fails permanently, StoreNeedsReauth propagates out of
    the client call (-> 409 via app.main) rather than a bare 401.
    """
    token = get_valid_access_token(db, store)

    def _on_unauthorized(rejected: str) -> Optional[str]:
        return get_valid_access_token(db, store, force=True, rejected_token=rejected)

    return ShoplineClient(store.shop_handle, token, on_unauthorized=_on_unauthorized, **client_kwargs)


def reactivate(store: ShoplineStore) -> None:
    """OAuth (re)connect succeeded: clear needs-reauth/disconnected."""
    store.is_active = STORE_ACTIVE
