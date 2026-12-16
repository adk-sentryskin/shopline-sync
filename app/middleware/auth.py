"""Request auth dependencies.

The store lookups are plain ``def`` (sync DB session -> FastAPI threadpool).
"""
import secrets
from typing import Optional

from fastapi import Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import STORE_ACTIVE, STORE_NEEDS_REAUTH, ShoplineStore
from app.services.store_tokens import has_access_token


async def verify_api_key(x_api_key: Optional[str] = Header(None)) -> bool:
    """Verify the API key for service-to-service authentication."""
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header")

    if not secrets.compare_digest(x_api_key, settings.API_KEY):
        raise HTTPException(status_code=403, detail="Invalid API Key")

    return True


def get_merchant_from_header(
    x_merchant_id: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> ShoplineStore:
    """Resolve an active, authenticated SHOPLINE store from the X-Merchant-Id header."""
    if not x_merchant_id:
        raise HTTPException(
            status_code=400,
            detail="Missing X-Merchant-Id header. Required for merchant-specific operations.",
        )

    store = (
        db.query(ShoplineStore)
        .filter(ShoplineStore.merchant_id == x_merchant_id,
                ShoplineStore.is_active.in_((STORE_ACTIVE, STORE_NEEDS_REAUTH)))
        .first()
    )

    if not store:
        raise HTTPException(status_code=404, detail="SHOPLINE store not found or inactive")

    if store.is_active == STORE_NEEDS_REAUTH:
        raise HTTPException(
            status_code=409,
            detail=(
                "SHOPLINE store needs re-authorization: the access token could not be "
                "refreshed. Reconnect via OAuth."
            ),
        )

    if not has_access_token(store):
        raise HTTPException(
            status_code=403,
            detail="SHOPLINE store has not completed OAuth. Please authenticate first.",
        )

    return store


def get_optional_merchant(
    x_merchant_id: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> Optional[ShoplineStore]:
    """Optional store lookup (used during OAuth initiation, before a token exists)."""
    if not x_merchant_id:
        return None
    return (
        db.query(ShoplineStore)
        .filter(ShoplineStore.merchant_id == x_merchant_id)
        .first()
    )
