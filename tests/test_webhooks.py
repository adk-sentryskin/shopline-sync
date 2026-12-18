"""SHOPLINE webhook HMAC enforcement.

Every POST route must reject a missing/invalid X-Shopline-Hmac-Sha256 with 401
and never process it; a valid signature gets 200. WEBHOOK_VERIFY_STRICT=false is
an escape hatch that acks invalid signatures: /shopline still processes them,
the destructive GDPR routes do not.

TestClient is used without ``with`` so the lifespan (DB init) never runs;
process_webhook and the gdpr.* handlers are replaced by recorders and get_db is
overridden, so nothing touches the DB. A rejected request must record nothing.
"""
import hashlib
import hmac
import json
import logging

import pytest
from fastapi.testclient import TestClient

import app.routers.webhooks as webhooks
from app.config import Settings, settings
from app.database import get_db
from app.main import app

ROUTES = [
    "/api/webhooks/shopline",
    "/api/webhooks/customers/data_request",
    "/api/webhooks/customers/redact",
    "/api/webhooks/merchants/redact",
    "/api/webhooks/shop/redact",
]
FAKE_DB = object()
BODY = json.dumps({"id": 123, "email": "pii-marker@example.com"}).encode()
TOPIC = "products/update"


def _sign(body: bytes) -> str:
    return hmac.new(settings.SHOPLINE_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _headers(sig: str | None) -> dict:
    h = {
        "Content-Type": "application/json",
        "X-Shopline-Topic": TOPIC,
        "X-Shopline-Shop-Domain": "demo-store.myshopline.com",
    }
    if sig is not None:
        h["X-Shopline-Hmac-Sha256"] = sig
    return h


@pytest.fixture
def calls(monkeypatch):
    recorded: list[tuple] = []

    async def _recorder(*args):
        recorded.append(args)

    def _gdpr(name):
        def _rec(*args):
            recorded.append((name, *args))
        return _rec

    monkeypatch.setattr(webhooks, "process_webhook", _recorder)
    for name in ("process_data_request", "redact_customer", "redact_shop"):
        monkeypatch.setattr(webhooks.gdpr, name, _gdpr(name))
    app.dependency_overrides[get_db] = lambda: FAKE_DB
    yield recorded
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_VERIFY_STRICT", True)


@pytest.fixture
def client():
    return TestClient(app)


def test_strict_is_the_default():
    assert Settings.model_fields["WEBHOOK_VERIFY_STRICT"].default is True


@pytest.mark.parametrize("path", ROUTES)
def test_valid_signature_is_acked(client, calls, strict, path):
    r = client.post(path, content=BODY, headers=_headers(_sign(BODY)))
    assert r.status_code == 200


@pytest.mark.parametrize("path", ROUTES)
def test_invalid_signature_is_rejected(client, calls, strict, path):
    r = client.post(path, content=BODY, headers=_headers("0" * 64))
    assert r.status_code == 401
    assert calls == []


@pytest.mark.parametrize("path", ROUTES)
def test_missing_signature_is_rejected(client, calls, strict, path):
    r = client.post(path, content=BODY, headers=_headers(None))
    assert r.status_code == 401
    assert calls == []


@pytest.mark.parametrize("path", ROUTES)
def test_signature_of_other_body_is_rejected(client, calls, strict, path):
    r = client.post(path, content=BODY, headers=_headers(_sign(b'{"id": 999}')))
    assert r.status_code == 401


def test_non_ascii_signature_is_rejected_not_500(client, calls, strict):
    h = _headers(None)
    h["X-Shopline-Hmac-Sha256"] = "é" * 64
    r = client.post(ROUTES[0], content=BODY, headers={k: v.encode("latin-1") for k, v in h.items()})
    assert r.status_code == 401
    assert calls == []


def test_rejection_detail_is_generic(client, calls, strict):
    r = client.post(ROUTES[0], content=BODY, headers=_headers("0" * 64))
    assert r.json() == {"detail": "Unauthorized"}


def test_valid_shopline_schedules_processing(client, calls, strict):
    r = client.post(ROUTES[0], content=BODY, headers=_headers(_sign(BODY)))
    assert r.status_code == 200
    assert calls == [(TOPIC, "demo-store", json.loads(BODY))]


@pytest.mark.parametrize("path", ROUTES)
def test_escape_hatch_accepts_invalid_signature(client, calls, monkeypatch, caplog, path):
    monkeypatch.setattr(settings, "WEBHOOK_VERIFY_STRICT", False)
    caplog.set_level(logging.WARNING, logger="app.routers.webhooks")
    r = client.post(path, content=BODY, headers=_headers("0" * 64))
    assert r.status_code == 200
    if path == ROUTES[0]:
        assert calls == [(TOPIC, "demo-store", json.loads(BODY))]
    else:
        # GDPR handlers delete data irreversibly: never on an unverified body.
        assert calls == []
        assert any("compliance webhook NOT processed" in m for m in caplog.messages)
    assert any("HMAC invalid but accepted" in m for m in caplog.messages)


def test_rejection_logs_warning_without_payload(client, calls, strict, caplog):
    caplog.set_level(logging.INFO, logger="app.routers.webhooks")
    client.post(ROUTES[0], content=BODY, headers=_headers("0" * 64))
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("SHOPLINE webhook rejected: invalid HMAC" in r.getMessage() for r in warnings)
    assert all("pii-marker" not in r.getMessage() for r in caplog.records)


def test_info_log_omits_body_and_headers(client, calls, strict, caplog):
    caplog.set_level(logging.INFO, logger="app.routers.webhooks")
    sig = _sign(BODY)
    client.post(ROUTES[0], content=BODY, headers=_headers(sig))
    received = [r.getMessage() for r in caplog.records if "webhook received" in r.getMessage()]
    assert received == [f"SHOPLINE webhook received topic={TOPIC} hmac_valid=True"]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "pii-marker" not in text
    assert sig not in text


GDPR_BODY = json.dumps({"customer": {"id": 7}, "orders_to_redact": [1001, 1002]}).encode()


@pytest.mark.parametrize(("path", "expected"), [
    ("/api/webhooks/customers/data_request",
     ("process_data_request", FAKE_DB, "demo-store", json.loads(GDPR_BODY))),
    ("/api/webhooks/customers/redact", ("redact_customer", FAKE_DB, "demo-store", [1001, 1002], 7)),
    ("/api/webhooks/merchants/redact", ("redact_shop", FAKE_DB, "demo-store")),
    ("/api/webhooks/shop/redact", ("redact_shop", FAKE_DB, "demo-store")),
])
def test_valid_gdpr_webhook_runs_its_handler(client, calls, strict, path, expected):
    r = client.post(path, content=GDPR_BODY, headers=_headers(_sign(GDPR_BODY)))
    assert r.status_code == 200
    assert calls == [expected]
