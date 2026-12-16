"""Router behaviour that the lint rules can't see: needs-reauth surfaces as 409,
and sync endpoints run off the event loop."""
import inspect

from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models import STORE_NEEDS_REAUTH
from app.routers import diagnostics, oauth, orders, sync
from app.services.store_tokens import StoreNeedsReauth
from tests.fakes import make_store

HEADERS = {"X-API-Key": "test-api-key", "X-Merchant-Id": "m1"}


class OneStoreDB:
    def __init__(self, store):
        self.store = store

    def query(self, *a):
        return self

    def filter(self, *a):
        return self

    def first(self):
        return self.store


def _client(store):
    app.dependency_overrides[get_db] = lambda: OneStoreDB(store)
    return TestClient(app)


def teardown_function():
    app.dependency_overrides.clear()


def test_needs_reauth_store_gets_409_from_merchant_dependency():
    r = _client(make_store(is_active=STORE_NEEDS_REAUTH)).get("/api/sync/products/preview", headers=HEADERS)
    assert r.status_code == 409 and "re-authorization" in r.json()["detail"]


def test_refresh_failure_during_request_maps_to_409(monkeypatch):
    def boom(db, store):
        raise StoreNeedsReauth("m1")

    monkeypatch.setattr(sync, "open_store_client", boom)
    r = _client(make_store()).get("/api/sync/products/preview", headers=HEADERS)
    assert r.status_code == 409 and r.json()["needs_reauth"] is True


def test_oauth_status_reports_needs_reauth():
    r = _client(make_store(is_active=STORE_NEEDS_REAUTH)).get("/api/oauth/status", headers=HEADERS)
    assert r.json() == {"connected": False, "needs_reauth": True, "shop_handle": "shop"}


def test_blocking_endpoints_are_sync_defs():
    """FastAPI runs `def` endpoints in the threadpool; `async def` ones on the loop."""
    for fn in (sync.sync_products, sync.sync_orders, sync.sync_content, sync.register_store_webhooks,
               sync.preview_products, sync.preview_orders, diagnostics.probe, diagnostics.post_probe,
               oauth.oauth_callback, orders.attribution_summary, orders.get_attributed_orders):
        assert not inspect.iscoroutinefunction(fn), fn.__name__


def test_needs_reauth_raised_mid_request_is_409_not_502(monkeypatch):
    class DeadClient:
        def list_products(self, **k):
            raise StoreNeedsReauth("m1")

        def close(self):
            pass

    monkeypatch.setattr(sync, "open_store_client", lambda db, store: DeadClient())
    r = _client(make_store()).get("/api/sync/products/preview", headers=HEADERS)
    assert r.status_code == 409
