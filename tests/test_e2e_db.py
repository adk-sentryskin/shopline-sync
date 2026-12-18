"""End-to-end release checks: the real FastAPI app + real Postgres, SHOPLINE faked.

Opt-in (TEST_DB_DSN). Requests go through the app (middleware, HMAC dependency,
routers, background tasks) into a disposable Postgres built from the real
migration. SHOPLINE is faked at the httpx transport layer
(``httpx.HTTPTransport.handle_request``), so the production ShoplineClient,
shopline_oauth signing/parsing and store_tokens locking all run unmodified;
only the bytes on the wire are scripted. Nothing ever leaves the machine.

``public.merchants`` belongs to another service; a minimal copy is created here
so the shop-identity backfill has something to update.
"""
import hashlib
import hmac
import json
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

import app.database as app_database
import app.services.webhook_processor as webhook_processor
from app.config import settings
from app.database import get_db
from app.main import app
from app.models import (
    STORE_ACTIVE,
    STORE_DISCONNECTED,
    STORE_NEEDS_REAUTH,
    ShoplineDocument,
    ShoplineOrder,
    ShoplineProduct,
    ShoplineStore,
    ShoplineWebhook,
)
from app.services import shopline_oauth
from tests.test_db_integration import TABLES, engine  # noqa: F401  (module-scoped fixture)

pytestmark = pytest.mark.db

API = {"X-API-Key": settings.API_KEY}
VER = settings.SHOPLINE_API_VERSION
MERCHANTS_DDL = """
CREATE TABLE IF NOT EXISTS public.merchants (
    merchant_id VARCHAR(255) PRIMARY KEY,
    shop_name   VARCHAR(255),
    shop_url    VARCHAR(500),
    platform    VARCHAR(50),
    updated_at  TIMESTAMPTZ
)"""


# ---------------------------------------------------------------------------
# Fixtures: DB wiring + fake SHOPLINE
# ---------------------------------------------------------------------------
@pytest.fixture
def pg(engine):  # noqa: F811
    with engine.begin() as conn:
        conn.exec_driver_sql(MERCHANTS_DDL)
        conn.exec_driver_sql(
            "TRUNCATE " + ", ".join(f"shopline_sync.{t}" for t in TABLES) + ", public.merchants"
            " RESTART IDENTITY CASCADE"
        )
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    def _get_db():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _get_db
    # Background tasks open their own sessions via SessionLocal.
    saved = (app_database.SessionLocal, webhook_processor.SessionLocal)
    app_database.SessionLocal = factory
    webhook_processor.SessionLocal = factory
    yield engine
    app_database.SessionLocal, webhook_processor.SessionLocal = saved
    app.dependency_overrides.pop(get_db, None)


class FakeShopline:
    """Scripted SHOPLINE. Routes are (METHOD, path-suffix) -> callable(request)
    returning an httpx.Response, or a list of them consumed in order (the last
    one repeats). Every request is recorded."""

    def __init__(self):
        self.routes = {}
        self.requests: list[httpx.Request] = []
        self.lock = threading.Lock()

    def on(self, method, suffix, *responses):
        self.routes[(method, suffix)] = list(responses)

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
        path = request.url.path
        for (method, suffix), responses in self.routes.items():
            if request.method == method and path.endswith(suffix):
                with self.lock:
                    r = responses.pop(0) if len(responses) > 1 else responses[0]
                return r(request) if callable(r) else r
        return httpx.Response(404, json={"message": f"unscripted {request.method} {path}"})

    def calls(self, method, suffix):
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]


@pytest.fixture
def shopline(monkeypatch):
    fake = FakeShopline()
    # Overrides conftest's network block for httpx only; raw sockets stay blocked.
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: fake.handle(req))
    return fake


@pytest.fixture
def client(pg, shopline):
    return TestClient(app, raise_server_exceptions=False)


def _sign(body: bytes) -> str:
    return hmac.new(settings.SHOPLINE_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _wh_headers(body: bytes, handle: str, topic: str = "", sig: str | None = "valid") -> dict:
    h = {"Content-Type": "application/json", "X-Shopline-Shop-Domain": f"{handle}.myshopline.com"}
    if topic:
        h["X-Shopline-Topic"] = topic
    if sig == "valid":
        h["X-Shopline-Hmac-Sha256"] = _sign(body)
    elif sig is not None:
        h["X-Shopline-Hmac-Sha256"] = sig
    return h


def _store(eng, merchant, handle, *, token="tok-live", expires_in=timedelta(hours=5)) -> int:
    with Session(eng) as s:
        st = ShoplineStore(merchant_id=merchant, shop_handle=handle, is_active=STORE_ACTIVE)
        st.access_token = token
        st.token_expires_at = datetime.now(UTC) + expires_in
        s.add(st)
        s.commit()
        return st.id


def _seed_store_data(eng, store_id, merchant, n_orders=3):
    """Products, orders (SHOPLINE id != name, like the real API), documents, webhooks."""
    with Session(eng) as s:
        for i in range(2):
            s.add(ShoplineProduct(store_id=store_id, merchant_id=merchant,
                                  shopline_product_id=f"{merchant}-p{i}", title="t"))
            s.add(ShoplineDocument(store_id=store_id, merchant_id=merchant, doc_type="page",
                                   source_id=f"{merchant}-d{i}", title="d"))
            s.add(ShoplineWebhook(store_id=store_id, merchant_id=merchant, topic=f"t{i}"))
        for i in range(n_orders):
            oid = f"{merchant}-ord-{i}"
            s.add(ShoplineOrder(store_id=store_id, merchant_id=merchant, order_number=f"#{1001 + i}",
                                raw_data={"id": oid, "name": f"#{1001 + i}",
                                          "customer": {"id": f"{merchant}-cust-{i % 2}",
                                                       "email": f"c{i}@example.com"}}))
        s.commit()


def _counts(eng, merchant) -> dict:
    out = {}
    with eng.connect() as conn:
        for t in ("shopline_products", "shopline_orders", "shopline_documents", "shopline_webhooks"):
            out[t] = conn.execute(text(f"SELECT count(*) FROM shopline_sync.{t} WHERE merchant_id = :m"),  # noqa: S608
                                  {"m": merchant}).scalar_one()
    return out


def _store_row(eng, store_id) -> ShoplineStore:
    with Session(eng) as s:
        st = s.get(ShoplineStore, store_id)
        s.expunge(st)
        return st


def _products_page(start, n):
    return {"products": [{"id": f"p{start + i}", "title": f"P{start + i}", "status": "active"}
                         for i in range(n)]}


def _http_error(status, body=None):
    return httpx.Response(status, json=body or {"message": "err"})


# ---------------------------------------------------------------------------
# Webhooks: product + HMAC
# ---------------------------------------------------------------------------
def test_signed_product_webhook_is_processed_into_postgres(client, pg):
    _store(pg, "m1", "shop1")
    body = json.dumps({"id": "p-77", "title": "Webhook product", "status": "active"}).encode()
    r = client.post("/api/webhooks/shopline", content=body,
                    headers=_wh_headers(body, "shop1", "products/update"))
    assert r.status_code == 200
    with pg.connect() as conn:
        row = conn.execute(text("SELECT merchant_id, title FROM shopline_sync.shopline_products "
                                "WHERE shopline_product_id = 'p-77'")).one()
    assert tuple(row) == ("m1", "Webhook product")


def test_unsigned_product_webhook_is_401_and_writes_nothing(client, pg):
    _store(pg, "m1", "shop1")
    body = json.dumps({"id": "p-77", "title": "Forged"}).encode()
    r = client.post("/api/webhooks/shopline", content=body,
                    headers=_wh_headers(body, "shop1", "products/update", sig="0" * 64))
    assert r.status_code == 401
    assert _counts(pg, "m1")["shopline_products"] == 0


def test_escape_hatch_processes_unsigned_product_webhook(client, pg, monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_VERIFY_STRICT", False)
    _store(pg, "m1", "shop1")
    body = json.dumps({"id": "p-78", "title": "Unsigned"}).encode()
    r = client.post("/api/webhooks/shopline", content=body,
                    headers=_wh_headers(body, "shop1", "products/update", sig=None))
    assert r.status_code == 200
    assert _counts(pg, "m1")["shopline_products"] == 1


# ---------------------------------------------------------------------------
# GDPR routes against Postgres
# ---------------------------------------------------------------------------
@pytest.fixture
def two_stores(pg):
    a = _store(pg, "m1", "shop1")
    b = _store(pg, "m2", "shop2")
    _seed_store_data(pg, a, "m1")
    _seed_store_data(pg, b, "m2")
    return a, b


@pytest.mark.parametrize("path", ["/api/webhooks/merchants/redact", "/api/webhooks/shop/redact"])
def test_shop_redact_deletes_only_that_store_and_clears_tokens(client, pg, two_stores, path):
    a, b = two_stores
    before_b = _counts(pg, "m2")
    body = json.dumps({"store_id": 1, "store_domain": "shop1.myshopline.com"}).encode()
    r = client.post(path, content=body, headers=_wh_headers(body, "shop1"))
    assert r.status_code == 200
    assert _counts(pg, "m1") == dict.fromkeys(before_b, 0)
    assert _counts(pg, "m2") == before_b
    gone, kept = _store_row(pg, a), _store_row(pg, b)
    assert gone.is_active == STORE_DISCONNECTED
    assert gone.access_token is None and gone._access_token is None and gone._refresh_token is None
    assert kept.is_active == STORE_ACTIVE and kept.access_token == "tok-live"


def test_customer_redact_deletes_named_orders_by_shopline_order_id(client, pg, two_stores):
    """SHOPLINE's orders_to_redact carries order *ids*; we key rows on the
    order *name* (#1001). Both must resolve to the same rows, and only for the
    signing store."""
    body = json.dumps({"customer": {"id": "someone-else"},
                       "orders_to_redact": ["m1-ord-0", "m1-ord-2", "m2-ord-0"]}).encode()
    r = client.post("/api/webhooks/customers/redact", content=body, headers=_wh_headers(body, "shop1"))
    assert r.status_code == 200
    with pg.connect() as conn:
        left = sorted(conn.execute(text(
            "SELECT merchant_id || ':' || (raw_data->>'id') FROM shopline_sync.shopline_orders")).scalars())
    assert left == ["m1:m1-ord-1", "m2:m2-ord-0", "m2:m2-ord-1", "m2:m2-ord-2"]
    assert _counts(pg, "m1")["shopline_products"] == 2  # only orders are touched


def test_customer_redact_by_order_name_still_works(client, pg, two_stores):
    body = json.dumps({"orders_to_redact": ["#1002"]}).encode()
    r = client.post("/api/webhooks/customers/redact", content=body, headers=_wh_headers(body, "shop1"))
    assert r.status_code == 200
    assert _counts(pg, "m1")["shopline_orders"] == 2
    assert _counts(pg, "m2")["shopline_orders"] == 3


def test_customer_redact_removes_all_orders_of_that_customer(client, pg, two_stores):
    """A customer's PII lives in every order they placed, named or not."""
    body = json.dumps({"customer": {"id": "m1-cust-0", "email": "c0@example.com"},
                       "orders_to_redact": []}).encode()
    r = client.post("/api/webhooks/customers/redact", content=body, headers=_wh_headers(body, "shop1"))
    assert r.status_code == 200
    with pg.connect() as conn:
        left = sorted(conn.execute(text(
            "SELECT raw_data->>'id' FROM shopline_sync.shopline_orders WHERE merchant_id = 'm1'")).scalars())
    assert left == ["m1-ord-1"]  # ord-0 and ord-2 belong to cust-0
    assert _counts(pg, "m2")["shopline_orders"] == 3


def test_data_request_mutates_nothing(client, pg, two_stores):
    before = (_counts(pg, "m1"), _counts(pg, "m2"))
    body = json.dumps({"customer": {"id": "m1-cust-0"}, "orders_requested": ["m1-ord-0"]}).encode()
    r = client.post("/api/webhooks/customers/data_request", content=body, headers=_wh_headers(body, "shop1"))
    assert r.status_code == 200
    assert (_counts(pg, "m1"), _counts(pg, "m2")) == before


GDPR_ROUTES = ["/api/webhooks/customers/data_request", "/api/webhooks/customers/redact",
               "/api/webhooks/merchants/redact", "/api/webhooks/shop/redact"]


@pytest.mark.parametrize("path", GDPR_ROUTES)
@pytest.mark.parametrize("sig", [None, "0" * 64])
def test_gdpr_bad_hmac_is_401_and_deletes_nothing(client, pg, two_stores, path, sig):
    a, _ = two_stores
    before = _counts(pg, "m1")
    body = json.dumps({"orders_to_redact": ["m1-ord-0"], "customer": {"id": "m1-cust-0"}}).encode()
    r = client.post(path, content=body, headers=_wh_headers(body, "shop1", sig=sig))
    assert r.status_code == 401
    assert _counts(pg, "m1") == before
    assert _store_row(pg, a).access_token == "tok-live"


@pytest.mark.parametrize("path", GDPR_ROUTES)
def test_escape_hatch_acks_but_never_runs_destructive_gdpr_on_unsigned_body(client, pg, two_stores,
                                                                            monkeypatch, path):
    """With WEBHOOK_VERIFY_STRICT=false (the planned first deploy), an unsigned
    merchants/redact from anyone on the internet must not wipe a store."""
    monkeypatch.setattr(settings, "WEBHOOK_VERIFY_STRICT", False)
    a, _ = two_stores
    before = _counts(pg, "m1")
    body = json.dumps({"orders_to_redact": ["m1-ord-0"], "customer": {"id": "m1-cust-0"}}).encode()
    r = client.post(path, content=body, headers=_wh_headers(body, "shop1", sig="0" * 64))
    assert r.status_code == 200
    assert _counts(pg, "m1") == before
    st = _store_row(pg, a)
    assert st.is_active == STORE_ACTIVE and st.access_token == "tok-live"


# ---------------------------------------------------------------------------
# Product sync over HTTP: pagination, 429, identity backfill
# ---------------------------------------------------------------------------
def test_full_product_sync_three_pages_with_429(client, pg, shopline):
    _store(pg, "m1", "shop1")
    with pg.begin() as conn:
        conn.execute(text("INSERT INTO public.merchants (merchant_id, shop_name) VALUES ('m1', 'Old')"))
    shopline.on("GET", "/merchants/shop.json",
                httpx.Response(200, json={"data": {"name": "Shop One", "domain": "shop.one"}}))
    pages = {1: _products_page(0, 100), 2: _products_page(100, 100), 3: _products_page(200, 37)}
    rate_limited = []

    def products(req):
        page = int(req.url.params["page"])
        assert int(req.url.params["limit"]) == 100
        assert req.headers["Authorization"] == "Bearer tok-live"
        if page == 2 and not rate_limited:
            rate_limited.append(1)
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json=pages.get(page, {"products": []}))

    shopline.on("GET", "/products/products.json", products)

    r = client.post("/api/sync/products", headers={**API, "X-Merchant-Id": "m1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "completed"
    assert (body["pages_fetched"], body["synced_count"], body["created_count"]) == (3, 237, 237)
    assert [int(q.url.params["page"]) for q in shopline.calls("GET", "/products.json")] == [1, 2, 2, 3]
    assert _counts(pg, "m1")["shopline_products"] == 237
    with pg.connect() as conn:
        m = conn.execute(text("SELECT shop_name, shop_url, platform FROM public.merchants")).one()
    assert tuple(m) == ("Shop One", "https://shop.one", "Shopline")


def test_product_sync_survives_identity_backfill_db_error(client, pg, shopline):
    """public.merchants belongs to another service; if the UPDATE fails (missing
    table/privilege) the product pages must still commit."""
    _store(pg, "m1", "shop1")
    with pg.begin() as conn:
        conn.exec_driver_sql("DROP TABLE public.merchants")
    try:
        shopline.on("GET", "/merchants/shop.json", httpx.Response(200, json={"data": {"name": "S"}}))
        shopline.on("GET", "/products/products.json", httpx.Response(200, json=_products_page(0, 3)))
        r = client.post("/api/sync/products", headers={**API, "X-Merchant-Id": "m1"})
        assert r.status_code == 200, r.text
        assert r.json()["synced_count"] == 3
        assert _counts(pg, "m1")["shopline_products"] == 3
    finally:
        with pg.begin() as conn:
            conn.exec_driver_sql(MERCHANTS_DDL)


# ---------------------------------------------------------------------------
# Token refresh through the real refresh endpoint
# ---------------------------------------------------------------------------
def _refresh_ok(token="tok-new", delay=0.0):
    def _r(req):
        if delay:
            threading.Event().wait(delay)
        exp = int((datetime.now(UTC) + timedelta(hours=10)).timestamp() * 1000)
        return httpx.Response(200, json={"code": 200, "data": {"accessToken": token, "expireTime": exp,
                                                               "scope": "read_products"}})
    return _r


def test_expired_token_refreshed_exactly_once_under_concurrency(client, pg, shopline):
    sid = _store(pg, "m1", "shop1", token="tok-old", expires_in=timedelta(minutes=-1))
    shopline.on("POST", "/admin/oauth/token/refresh", _refresh_ok(delay=0.4))
    shopline.on("GET", "/products/products.json", httpx.Response(200, json=_products_page(0, 1)))

    results, barrier = [], threading.Barrier(4, timeout=10)

    def worker():
        c = TestClient(app, raise_server_exceptions=False)
        barrier.wait()
        results.append(c.get("/api/sync/products/preview", headers={**API, "X-Merchant-Id": "m1"}).status_code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert results == [200] * 4
    assert len(shopline.calls("POST", "/admin/oauth/token/refresh")) == 1
    auths = Counter(r.headers["Authorization"] for r in shopline.calls("GET", "/products.json"))
    assert auths == {"Bearer tok-new": 4}
    st = _store_row(pg, sid)
    assert st.access_token == "tok-new" and st.token_expires_at > datetime.now(UTC) + timedelta(hours=9)


def test_admin_401_forces_one_refresh_and_replays(client, pg, shopline):
    _store(pg, "m1", "shop1", token="tok-revoked")
    shopline.on("POST", "/admin/oauth/token/refresh", _refresh_ok())

    def products(req):
        if req.headers["Authorization"] == "Bearer tok-revoked":
            return _http_error(401)
        return httpx.Response(200, json=_products_page(0, 2))

    shopline.on("GET", "/products/products.json", products)
    r = client.get("/api/sync/products/preview", headers={**API, "X-Merchant-Id": "m1"})
    assert r.status_code == 200 and r.json()["count_in_page"] == 2
    assert len(shopline.calls("POST", "/admin/oauth/token/refresh")) == 1


def test_refresh_401_marks_needs_reauth_and_returns_409(client, pg, shopline):
    sid = _store(pg, "m1", "shop1", expires_in=timedelta(minutes=-1))
    shopline.on("POST", "/admin/oauth/token/refresh", _http_error(401))
    r = client.get("/api/sync/products/preview", headers={**API, "X-Merchant-Id": "m1"})
    assert r.status_code == 409 and r.json()["needs_reauth"] is True
    assert _store_row(pg, sid).is_active == STORE_NEEDS_REAUTH
    # And the status endpoint tells the frontend to reconnect.
    s = client.get("/api/oauth/status", headers={**API, "X-Merchant-Id": "m1"})
    assert s.json() == {"connected": False, "needs_reauth": True, "shop_handle": "shop1"}
    assert not shopline.calls("GET", "/products.json")


@pytest.mark.parametrize("refresh_response", [
    _http_error(500),
    _http_error(400),
    httpx.Response(200, json={"code": 5001, "message": "system busy"}),
    httpx.Response(200, json={"code": 200, "data": {}}),  # no accessToken
    httpx.Response(200, text="<html>gateway</html>"),
], ids=["500", "400", "error-code", "no-token", "not-json"])
def test_ambiguous_refresh_error_does_not_lock_store_out(client, pg, shopline, refresh_response):
    sid = _store(pg, "m1", "shop1", expires_in=timedelta(minutes=-1))
    shopline.on("POST", "/admin/oauth/token/refresh", refresh_response)
    r = client.get("/api/sync/products/preview", headers={**API, "X-Merchant-Id": "m1"})
    assert r.status_code >= 500
    assert _store_row(pg, sid).is_active == STORE_ACTIVE
    # The next call, once SHOPLINE recovers, just works.
    shopline.on("POST", "/admin/oauth/token/refresh", _refresh_ok())
    shopline.on("GET", "/products/products.json", httpx.Response(200, json=_products_page(0, 1)))
    assert client.get("/api/sync/products/preview", headers={**API, "X-Merchant-Id": "m1"}).status_code == 200


# ---------------------------------------------------------------------------
# Webhook subscription migration
# ---------------------------------------------------------------------------
def test_register_webhooks_migrates_stale_v20240601_subscription(client, pg, shopline):
    _store(pg, "m1", "shop1")
    address = f"{settings.app_url}/api/webhooks/shopline"
    current = settings.SHOPLINE_WEBHOOK_API_VERSION
    shopline.on("GET", "/webhooks.json", httpx.Response(200, json={"webhooks": [
        {"id": "old-1", "topic": "products/update", "address": address, "api_version": "v20240601"},
        {"id": "cur-1", "topic": "products/create", "address": address, "api_version": current},
        {"id": "other", "topic": "products/delete", "address": "https://elsewhere/x", "api_version": "v20240601"},
    ]}))
    shopline.on("DELETE", "/webhooks/old-1.json", httpx.Response(200, json={}))
    created = []

    def create(req):
        w = json.loads(req.content)["webhook"]
        created.append((w["topic"], w["api_version"], w["address"]))
        return httpx.Response(200, json={"webhook": {"id": f"new-{len(created)}"}})

    shopline.on("POST", "/webhooks.json", create)
    r = client.post("/api/sync/webhooks/register", headers={**API, "X-Merchant-Id": "m1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["migrated"] == ["products/update"] and body["adopted"] == ["products/create"]
    assert body["failed"] == []
    assert [q.url.path for q in shopline.requests if q.method == "DELETE"] == \
        [f"/admin/openapi/{VER}/webhooks/old-1.json"]
    assert {c[1] for c in created} == {current} and {c[2] for c in created} == {address}
    assert sorted(c[0] for c in created) == sorted(
        ["products/update", "products/delete", "orders/create", "orders/cancelled", "orders/fulfilled"])
    with pg.connect() as conn:
        rows = dict(conn.execute(text("SELECT topic, subscription_id FROM shopline_sync.shopline_webhooks "
                                      "WHERE status = 'active'")).all())
    assert rows["products/create"] == "cur-1" and rows["products/update"].startswith("new-")
    assert len(rows) == 6


# ---------------------------------------------------------------------------
# OAuth connect
# ---------------------------------------------------------------------------
def _script_connect(shopline, *, n_products=3):
    exp = int((datetime.now(UTC) + timedelta(hours=10)).timestamp() * 1000)
    shopline.on("POST", "/admin/oauth/token/create", httpx.Response(200, json={
        "code": 200, "data": {"accessToken": "tok-connect", "expireTime": exp, "scope": "read_products"}}))
    shopline.on("GET", "/merchants/shop.json",
                httpx.Response(200, json={"data": {"name": "Connected Shop", "domain": "www.connected.shop"}}))
    shopline.on("GET", "/webhooks.json", httpx.Response(200, json={"webhooks": []}))
    shopline.on("POST", "/webhooks.json", httpx.Response(200, json={"webhook": {"id": "w"}}))
    shopline.on("GET", "/products/products.json", httpx.Response(200, json=_products_page(0, n_products)))


def test_oauth_callback_happy_path(client, pg, shopline):
    with pg.begin() as conn:
        conn.execute(text("INSERT INTO public.merchants (merchant_id) VALUES ('m9')"))
    _script_connect(shopline)
    state = shopline_oauth.create_oauth_state("m9", "newshop")
    r = client.get("/api/oauth/callback", params={"code": "abc", "customField": state},
                   follow_redirects=False)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "connected", "merchant_id": "m9", "shop_handle": "newshop"}
    create = shopline.calls("POST", "/admin/oauth/token/create")
    assert len(create) == 1 and json.loads(create[0].content) == {"code": "abc"}
    assert create[0].url.host == "newshop.myshopline.com"

    with Session(pg) as s:
        st = s.query(ShoplineStore).filter_by(merchant_id="m9").one()
        assert (st.access_token, st.is_active, st.site_url) == ("tok-connect", STORE_ACTIVE,
                                                                "https://www.connected.shop")
    with pg.connect() as conn:
        m = conn.execute(text("SELECT shop_name, shop_url, platform FROM public.merchants")).one()
    assert tuple(m) == ("Connected Shop", "https://www.connected.shop", "Shopline")
    # Background tasks: webhooks registered + initial catalogue imported.
    assert _counts(pg, "m9")["shopline_webhooks"] == 6
    assert _counts(pg, "m9")["shopline_products"] == 3


def test_oauth_reconnect_reactivates_needs_reauth_store(client, pg, shopline):
    sid = _store(pg, "m9", "newshop", token="tok-dead")
    with pg.begin() as conn:
        conn.execute(text("UPDATE shopline_sync.shopline_stores SET is_active = 2 WHERE id = :i"), {"i": sid})
    _script_connect(shopline)
    state = shopline_oauth.create_oauth_state("m9", "newshop")
    r = client.get("/api/oauth/callback", params={"code": "abc", "customField": state})
    assert r.status_code == 200
    st = _store_row(pg, sid)
    assert (st.is_active, st.access_token) == (STORE_ACTIVE, "tok-connect")


def test_oauth_connect_survives_identity_backfill_db_error(client, pg, shopline):
    """If public.merchants can't be updated, the merchant must still end up
    connected (the identity backfill is documented as best-effort)."""
    with pg.begin() as conn:
        conn.exec_driver_sql("DROP TABLE public.merchants")
    try:
        _script_connect(shopline)
        state = shopline_oauth.create_oauth_state("m9", "newshop")
        r = client.get("/api/oauth/callback", params={"code": "abc", "customField": state})
        assert r.status_code == 200, r.text
        with Session(pg) as s:
            st = s.query(ShoplineStore).filter_by(merchant_id="m9").one()
            assert st.access_token == "tok-connect" and st.is_active == STORE_ACTIVE
        assert _counts(pg, "m9")["shopline_products"] == 3
    finally:
        with pg.begin() as conn:
            conn.exec_driver_sql(MERCHANTS_DDL)


def test_oauth_callback_rejects_forged_state(client, pg, shopline):
    r = client.get("/api/oauth/callback", params={"code": "abc", "customField": "e30.deadbeef"})
    assert r.status_code == 400
    assert not shopline.requests
    with Session(pg) as s:
        assert s.query(ShoplineStore).count() == 0
