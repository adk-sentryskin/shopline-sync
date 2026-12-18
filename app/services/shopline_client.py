"""SHOPLINE Admin OpenAPI client.

Confirmed against developer.shopline.com (2026-06-11):
  Base:   https://{handle}.myshopline.com/admin/openapi/{version}
  Auth:   Authorization: Bearer {access_token}   (NO appkey/timestamp/sign —
          request signing is only for the OAuth token create/refresh calls)
  Products: GET /products/products.json   (requires read_products scope)
  Rate limit: 20 req/s (HTTP 429 when exceeded).

Retry policy (bounded):
  * 429 — retried for every method, POST included: a 429 means SHOPLINE refused
    the request before processing it, so replaying cannot duplicate a write.
    Waits Retry-After (seconds, capped) or exponential backoff with jitter.
  * 401 — if the caller supplied ``on_unauthorized`` (see
    app.services.store_tokens.open_store_client), the token is force-refreshed
    once and the request replayed. A 401 is also a pre-processing rejection.
  * Anything else (5xx, timeouts) is NOT retried here: for POST we can't prove
    the request wasn't processed.

Build clients for a stored store via ``store_tokens.open_store_client`` — never
read the store's token directly (lint rule TOKEN-VIA-GETTER).
"""
import logging
import random
import time
from typing import Callable, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

MAX_RATE_LIMIT_RETRIES = 4
BACKOFF_BASE_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 10.0


def _retry_after_seconds(resp: httpx.Response, attempt: int) -> float:
    """Seconds to wait before retrying a 429, bounded by MAX_BACKOFF_SECONDS."""
    header = resp.headers.get("Retry-After")
    if header is not None:
        try:
            return min(max(float(header), 0.0), MAX_BACKOFF_SECONDS)
        except ValueError:
            pass  # HTTP-date form: fall back to exponential backoff
    backoff = BACKOFF_BASE_SECONDS * (2 ** attempt)
    return min(backoff + random.uniform(0, BACKOFF_BASE_SECONDS), MAX_BACKOFF_SECONDS)  # noqa: S311 (jitter)


class ShoplineClient:
    def __init__(
        self,
        handle: str,
        token: str,
        version: Optional[str] = None,
        client: Optional[httpx.Client] = None,
        on_unauthorized: Optional[Callable[[str], Optional[str]]] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.handle = handle
        self._token = token
        self.version = version or settings.SHOPLINE_API_VERSION
        self.base_url = f"https://{handle}.myshopline.com/admin/openapi/{self.version}"
        self._client = client or httpx.Client(timeout=30.0)
        self._owns_client = client is None
        # Called with the rejected token; returns a fresh one (or None to give up).
        self._on_unauthorized = on_unauthorized
        self._sleep = sleep

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json; charset=utf-8",
            "accept": "application/json",
        }

    def request(self, method: str, path: str, *, params: Optional[dict] = None,
                json_body: Optional[dict] = None) -> httpx.Response:
        url = f"{self.base_url}{path}"
        refreshed = False
        rate_limited = 0
        while True:
            resp = self._client.request(method, url, headers=self._headers(), params=params, json=json_body)
            if resp.status_code == 429 and rate_limited < MAX_RATE_LIMIT_RETRIES:
                wait = _retry_after_seconds(resp, rate_limited)
                rate_limited += 1
                logger.warning("SHOPLINE 429 on %s %s (handle=%s); retry %d/%d in %.1fs",
                               method, path, self.handle, rate_limited, MAX_RATE_LIMIT_RETRIES, wait)
                self._sleep(wait)
                continue
            if resp.status_code == 401 and self._on_unauthorized and not refreshed:
                refreshed = True
                new_token = self._on_unauthorized(self._token)
                if new_token:
                    self._token = new_token
                    continue
            resp.raise_for_status()
            return resp

    def get(self, path: str, params: Optional[dict] = None) -> dict:
        return self.request("GET", path, params=params).json()

    def post(self, path: str, json_body: Optional[dict] = None) -> dict:
        return self.request("POST", path, json_body=json_body).json()

    def delete(self, path: str) -> None:
        self.request("DELETE", path)

    def list_products(self, **params) -> dict:
        """GET the product list. params may include limit / page / since_id etc."""
        return self.get("/products/products.json", params=params or None)

    def get_shop_info(self) -> dict:
        """GET store identity (name, primary domain, currency, id, email).

        Endpoint: GET /merchants/shop.json  (requires read_store_information scope).
        SHOPLINE wraps the payload in a top-level ``data`` object; return that
        inner dict (falling back to the raw body if the wrapper is absent).
        """
        body = self.get("/merchants/shop.json")
        return body.get("data", body) if isinstance(body, dict) else body

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
