"""get_valid_access_token / open_store_client: refresh near expiry under a row
lock, force-refresh on 401, needs-reauth on permanent failure.

Concurrency against a real Postgres row lock is in test_db_integration.py.
"""
from datetime import timedelta

import httpx
import pytest

from app.models import STORE_ACTIVE, STORE_DISCONNECTED, STORE_NEEDS_REAUTH
from app.services import store_tokens as st
from tests.fakes import NOW, FakeSession, make_store


def _refresher(token="tok-new", expires=NOW + timedelta(hours=10), exc=None):
    calls = []

    def refresh(handle):
        calls.append(handle)
        if exc:
            raise exc
        return {"access_token": token, "token_expires_at": expires, "scope": None}

    return refresh, calls


def _http_error(status):
    req = httpx.Request("POST", "https://shop.myshopline.com/admin/oauth/token/refresh")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(status, request=req))


def test_fresh_token_is_returned_without_lock_or_refresh():
    store = make_store(expires_in=timedelta(hours=5))
    db = FakeSession(store)
    refresh, calls = _refresher()
    assert st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW) == "tok-old"
    assert calls == [] and db.locked == 0


def test_token_inside_refresh_window_is_refreshed_under_lock_and_persisted_encrypted():
    store = make_store(expires_in=timedelta(minutes=5))
    db = FakeSession(store)
    refresh, calls = _refresher()
    assert st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW) == "tok-new"
    assert calls == ["shop"] and db.locked == 1 and db.commits == 1
    assert store.access_token == "tok-new"
    assert store._access_token != "tok-new"  # stored encrypted
    assert store.token_expires_at == NOW + timedelta(hours=10)


def test_waiter_that_finds_token_already_rotated_does_not_refresh_again():
    store = make_store(expires_in=timedelta(minutes=5))
    db = FakeSession(store)

    # Simulate another worker refreshing while we waited for the row lock.
    class RotatingQuery:
        def __init__(self, s):
            self.s = s

        def filter(self, *a):
            return self

        def populate_existing(self):
            store.access_token = "tok-by-other-worker"
            store.token_expires_at = NOW + timedelta(hours=10)
            return self

        def with_for_update(self):
            return self

        def one(self):
            return store

    db.query = lambda *a: RotatingQuery(db)
    refresh, calls = _refresher()
    assert st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW) == "tok-by-other-worker"
    assert calls == []


def test_force_after_401_refreshes_even_if_clock_says_fresh():
    store = make_store(expires_in=timedelta(hours=5))
    db = FakeSession(store)
    refresh, calls = _refresher()
    tok = st.get_valid_access_token(db, store, force=True, rejected_token="tok-old", refresh=refresh, now=lambda: NOW)
    assert tok == "tok-new" and calls == ["shop"]


def test_force_skips_refresh_when_token_already_differs_from_rejected():
    store = make_store(token="tok-rotated")
    db = FakeSession(store)
    refresh, calls = _refresher()
    tok = st.get_valid_access_token(db, store, force=True, rejected_token="tok-old", refresh=refresh, now=lambda: NOW)
    assert tok == "tok-rotated" and calls == []


def test_refresh_failure_inside_window_keeps_current_token():
    store = make_store(expires_in=timedelta(minutes=5))
    db = FakeSession(store)
    refresh, _ = _refresher(exc=_http_error(400))
    assert st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW) == "tok-old"
    assert store.is_active == STORE_ACTIVE


def test_permanent_refresh_failure_on_expired_token_marks_needs_reauth():
    store = make_store(expires_in=timedelta(minutes=-1))
    db = FakeSession(store)
    refresh, _ = _refresher(exc=_http_error(401))
    with pytest.raises(st.StoreNeedsReauth):
        st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW)
    assert store.is_active == STORE_NEEDS_REAUTH and db.commits == 1


@pytest.mark.parametrize("exc", [
    ValueError("SHOPLINE error: 500 system busy"),  # non-200 body code
    ValueError("Expecting value"),                  # unparsable body (JSONDecodeError)
    _http_error(400),                               # e.g. our unconfirmed request shape
    _http_error(429),
])
def test_non_auth_refresh_failures_never_mark_needs_reauth(exc):
    store = make_store(expires_in=timedelta(minutes=-1))
    db = FakeSession(store)
    refresh, _ = _refresher(exc=exc)
    with pytest.raises(type(exc)):
        st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW)
    assert store.is_active == STORE_ACTIVE and db.rollbacks == 1


def test_refresh_returning_no_token_is_not_permanent():
    store = make_store(expires_in=timedelta(minutes=-1))
    db = FakeSession(store)
    with pytest.raises(ValueError):
        st.get_valid_access_token(db, store, refresh=lambda h: {"access_token": None}, now=lambda: NOW)
    assert store.is_active == STORE_ACTIVE


def test_store_disconnected_while_waiting_for_lock_is_not_resurrected():
    store = make_store(expires_in=timedelta(minutes=5))
    db = FakeSession(store)

    class DisconnectingQuery:
        def filter(self, *a):
            return self

        def populate_existing(self):
            store.is_active = STORE_DISCONNECTED
            store.access_token = None
            return self

        def with_for_update(self):
            return self

        def one(self):
            return store

    db.query = lambda *a: DisconnectingQuery()
    refresh, calls = _refresher()
    with pytest.raises(st.StoreNeedsReauth):
        st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW)
    assert calls == [] and store.is_active == STORE_DISCONNECTED and store.access_token is None


def test_lock_wait_is_bounded():
    store = make_store(expires_in=timedelta(minutes=5))
    db = FakeSession(store)
    st.get_valid_access_token(db, store, refresh=_refresher()[0], now=lambda: NOW)
    assert any("lock_timeout" in q for q in db.statements)


def test_transient_refresh_failure_on_expired_token_raises_without_marking():
    store = make_store(expires_in=timedelta(minutes=-1))
    db = FakeSession(store)
    refresh, _ = _refresher(exc=httpx.ConnectError("boom"))
    with pytest.raises(httpx.ConnectError):
        st.get_valid_access_token(db, store, refresh=refresh, now=lambda: NOW)
    assert store.is_active == STORE_ACTIVE and db.rollbacks == 1


def test_needs_reauth_store_fails_fast():
    store = make_store(is_active=STORE_NEEDS_REAUTH)
    with pytest.raises(st.StoreNeedsReauth):
        st.get_valid_access_token(FakeSession(store), store, now=lambda: NOW)


def test_open_store_client_refreshes_once_on_401(monkeypatch):
    store = make_store(expires_in=timedelta(days=3650))  # uses the real clock
    db = FakeSession(store)
    refresh, calls = _refresher(token="tok-2")
    monkeypatch.setattr(st.shopline_oauth, "refresh_access_token", refresh)
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(401 if len(seen) == 1 else 200, json={"products": []})

    client = st.open_store_client(db, store, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert client.list_products(limit=1) == {"products": []}
    assert seen == ["Bearer tok-old", "Bearer tok-2"] and calls == ["shop"]


def test_open_store_client_401_with_dead_refresh_raises_needs_reauth(monkeypatch):
    store = make_store(expires_in=timedelta(days=3650))
    db = FakeSession(store)
    refresh, _ = _refresher(exc=_http_error(401))
    monkeypatch.setattr(st.shopline_oauth, "refresh_access_token", refresh)
    client = st.open_store_client(
        db, store, client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401))))
    with pytest.raises(st.StoreNeedsReauth):
        client.list_products(limit=1)
    assert store.is_active == STORE_NEEDS_REAUTH
