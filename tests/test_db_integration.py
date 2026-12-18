"""Integration tests against a real Postgres + pgvector (opt-in: TEST_DB_DSN).

app.database.engine is bound to conftest's dummy DB_DSN, so these tests build
their own engine from TEST_DB_DSN. Schema comes from the real migration
(migrations/001_create_shopline_sync.sql), with create_all as a no-op top-up.

App modules that only exist after the token-refresh / per-page-commit work
(app.services.store_tokens, STORE_NEEDS_REAUTH) are imported inside the tests
that need them, so the product_sync tests can also be run against older code.
"""
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.database import Base
from app.models import ShoplineOrder, ShoplineStore

pytestmark = pytest.mark.db

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "001_create_shopline_sync.sql"
TABLES = ("shopline_webhooks", "shopline_documents", "shopline_orders", "shopline_products", "shopline_stores")
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def engine():
    dsn = os.environ.get("TEST_DB_DSN")
    if not dsn:
        pytest.skip("TEST_DB_DSN not set")
    eng = create_engine(dsn, pool_size=5, max_overflow=5)
    with eng.begin() as conn:
        # The migration grants to the chatbot's read-only role, which exists in
        # the shared prod DB but not in a vanilla pgvector container.
        conn.exec_driver_sql(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chekout_chatbot') "
            "THEN CREATE ROLE chekout_chatbot; END IF; END $$"
        )
        conn.exec_driver_sql(MIGRATION.read_text())
    Base.metadata.create_all(eng)  # IF NOT EXISTS semantics: should be a no-op
    yield eng
    eng.dispose()


@pytest.fixture
def clean(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "TRUNCATE " + ", ".join(f"shopline_sync.{t}" for t in TABLES) + " RESTART IDENTITY CASCADE"
        )
    return engine


@pytest.fixture
def db(clean):
    s = Session(clean)
    yield s
    s.rollback()
    s.close()


def _make_store(engine, *, expires_at, merchant="m1", handle="shop1") -> int:
    with Session(engine) as s:
        store = ShoplineStore(merchant_id=merchant, shop_handle=handle, is_active=1)
        store.access_token = "old-token"
        store.token_expires_at = expires_at
        s.add(store)
        s.commit()
        return store.id


def _product(pid, **over):
    p = {"id": pid, "title": f"Product {pid}", "vendor": "Acme", "product_type": "NORMAL",
         "handle": f"product-{pid}", "status": "active"}
    p.update(over)
    return p


def _product_count(engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM shopline_sync.shopline_products")).scalar_one()


# ---------------------------------------------------------------------------
# store_tokens.get_valid_access_token
# ---------------------------------------------------------------------------
def test_concurrent_refresh_is_serialized_by_row_lock(clean):
    from app.services.store_tokens import get_valid_access_token

    # Inside the 10-min early-refresh window: both workers decide to refresh.
    store_id = _make_store(clean, expires_at=NOW + timedelta(minutes=5))
    new_expiry = NOW + timedelta(hours=10)

    calls = []
    calls_lock = threading.Lock()

    def fake_refresh(shop_handle):
        with calls_lock:
            calls.append(shop_handle)
            n = len(calls)
        time.sleep(0.3)  # hold the row lock long enough for the other worker to queue on it
        return {"access_token": f"new-token-{n}", "token_expires_at": new_expiry}

    barrier = threading.Barrier(2, timeout=10)
    results, errors = {}, []

    def worker(name):
        try:
            with Session(clean) as s:
                store = s.get(ShoplineStore, store_id)
                assert store.token_expires_at == NOW + timedelta(minutes=5)  # both saw the stale token
                barrier.wait()
                results[name] = get_valid_access_token(s, store, refresh=fake_refresh, now=lambda: NOW)
        except Exception as e:  # surfaced below
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not any(t.is_alive() for t in threads), "worker deadlocked"
    assert not errors, errors

    assert calls == ["shop1"], f"refresh must run exactly once, ran {len(calls)}x"
    assert results == {"a": "new-token-1", "b": "new-token-1"}

    with clean.connect() as conn:
        raw, expires = conn.execute(
            text("SELECT access_token, token_expires_at FROM shopline_sync.shopline_stores WHERE id = :i"),
            {"i": store_id},
        ).one()
    assert raw and raw != "new-token-1" and "new-token-1" not in raw  # stored encrypted
    assert expires == new_expiry
    with Session(clean) as s:
        assert s.get(ShoplineStore, store_id).access_token == "new-token-1"  # decrypts via the model


def test_permanent_refresh_failure_marks_store_needs_reauth(clean):
    from app.models import STORE_NEEDS_REAUTH
    from app.services.store_tokens import StoreNeedsReauth, get_valid_access_token

    store_id = _make_store(clean, expires_at=NOW - timedelta(minutes=1))  # already expired

    def fake_refresh(shop_handle):
        req = httpx.Request("POST", "https://shop1.myshopline.com/admin/oauth/token/refresh")
        resp = httpx.Response(401, request=req, json={"message": "invalid"})
        raise httpx.HTTPStatusError("401", request=req, response=resp)

    with Session(clean) as s:
        store = s.get(ShoplineStore, store_id)
        with pytest.raises(StoreNeedsReauth):
            get_valid_access_token(s, store, refresh=fake_refresh, now=lambda: NOW)

    with Session(clean) as fresh:  # committed, visible to another connection
        assert fresh.get(ShoplineStore, store_id).is_active == STORE_NEEDS_REAUTH == 2


# ---------------------------------------------------------------------------
# product_sync.sync_products
# ---------------------------------------------------------------------------
def test_sync_products_creates_then_updates(db, clean):
    from app.services.product_sync import sync_products

    store = db.get(ShoplineStore, _make_store(clean, expires_at=None))
    page = [_product("p1"), _product("p2"), _product("p3")]

    first = sync_products(db, store, page)
    assert (first["synced_count"], first["created_count"], first["updated_count"], first["failed_count"]) == (3, 3, 0, 0)
    assert _product_count(clean) == 3

    page[0]["title"] = "Renamed"
    second = sync_products(db, store, page)
    assert (second["synced_count"], second["created_count"], second["updated_count"], second["failed_count"]) == (3, 0, 3, 0)
    assert _product_count(clean) == 3
    with clean.connect() as conn:
        title = conn.execute(text(
            "SELECT title FROM shopline_sync.shopline_products WHERE shopline_product_id = 'p1'")).scalar_one()
    assert title == "Renamed"


def test_sync_products_bad_row_does_not_block_page(db, clean):
    from app.services.product_sync import sync_products

    store = db.get(ShoplineStore, _make_store(clean, expires_at=None))
    page = [_product("p1"), _product("p2", vendor="v" * 300), _product("p3")]  # vendor is String(255)

    stats = sync_products(db, store, page)

    assert stats["failed_count"] == 1
    assert stats["synced_count"] == len(page) - 1 == 2
    assert stats["created_count"] == 2
    with clean.connect() as conn:
        ids = sorted(conn.execute(text("SELECT shopline_product_id FROM shopline_sync.shopline_products")).scalars())
    assert ids == ["p1", "p3"]


def test_sync_products_commits_once_per_page(db, clean, monkeypatch):
    from app.services.product_sync import sync_products

    store = db.get(ShoplineStore, _make_store(clean, expires_at=None))
    commits = []
    real_commit = db.commit

    def spy_commit():
        commits.append(1)
        real_commit()

    monkeypatch.setattr(db, "commit", spy_commit)

    stats = sync_products(db, store, [_product("p1"), _product("p2"), _product("p3")])

    assert stats["synced_count"] == 3
    assert _product_count(clean) == 3
    assert len(commits) == 1, f"expected one commit per page, got {len(commits)}"


# ---------------------------------------------------------------------------
# order_sync.upsert_order
# ---------------------------------------------------------------------------
def test_upsert_order_keys_on_name_over_order_number(db, clean):
    from app.services.order_sync import upsert_order

    store = db.get(ShoplineStore, _make_store(clean, expires_at=None))
    raw = {"id": "ord-abc", "name": "#1001", "order_number": "1001",
           "current_total_price": "19.90", "currency": "USD", "financial_status": "paid"}

    upsert_order(db, store, raw)
    upsert_order(db, store, {**raw, "current_total_price": "25.00"})  # idempotent on the same key

    rows = db.query(ShoplineOrder.order_number, ShoplineOrder.total_price).all()
    assert [r.order_number for r in rows] == ["#1001"]
    assert str(rows[0].total_price) == "25.00"

