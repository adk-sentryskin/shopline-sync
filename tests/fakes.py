"""Shared fakes: an in-memory store/session good enough for the token getter,
and a scripted SHOPLINE client."""
from datetime import UTC, datetime, timedelta

from app.models import STORE_ACTIVE, ShoplineStore

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def make_store(token="tok-old", expires_in=timedelta(hours=5), is_active=STORE_ACTIVE):
    s = ShoplineStore(id=1, merchant_id="m1", shop_handle="shop", is_active=is_active)
    s.access_token = token  # encrypted by the hybrid setter
    s.token_expires_at = NOW + expires_in if expires_in is not None else None
    return s


class FakeQuery:
    def __init__(self, session):
        self.session = session

    def filter(self, *a, **k):
        return self

    def populate_existing(self):
        return self

    def with_for_update(self):
        self.session.locked += 1
        return self

    def one(self):
        return self.session.store


class FakeSession:
    """Records commits/rollbacks and row-lock acquisitions."""

    def __init__(self, store):
        self.store = store
        self.commits = 0
        self.rollbacks = 0
        self.locked = 0

    def query(self, *a):
        return FakeQuery(self)

    def execute(self, stmt):
        self.statements = getattr(self, "statements", []) + [str(stmt)]

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class FakeShoplineClient:
    """Scripted stand-in for ShoplineClient: get() answers from a dict of
    path -> response (or list of responses, consumed in order)."""

    def __init__(self, get_responses=None, post_response=None):
        self.get_responses = dict(get_responses or {})
        self.post_response = post_response or {"webhook": {"id": "new"}}
        self.calls = []
        self.closed = False

    def get(self, path, params=None):
        self.calls.append(("GET", path, params))
        r = self.get_responses[path]
        return r.pop(0) if isinstance(r, list) else r

    def post(self, path, json_body=None):
        self.calls.append(("POST", path, json_body))
        return self.post_response

    def delete(self, path):
        self.calls.append(("DELETE", path, None))

    def list_products(self, **params):
        return self.get("/products/products.json", params)

    def close(self):
        self.closed = True
