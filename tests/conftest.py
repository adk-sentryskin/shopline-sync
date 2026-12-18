"""Test bootstrap: hermetic settings, no network, DB tests opt-in.

Settings are read at import time (app/config.py), so the env must be set
before anything under ``app`` is imported. DB_DSN points at a closed local
port: unit tests never touch a database; anything that tries fails fast.
"""
import os
import socket

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("DB_DSN", "postgresql://test:test@127.0.0.1:9/none")
os.environ.setdefault("API_KEY", "test-api-key")
os.environ.setdefault("SHOPLINE_API_KEY", "test-app-key")
os.environ.setdefault("SHOPLINE_API_SECRET", "test-app-secret")
os.environ.setdefault("SHOPLINE_WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("SHOPLINE_OAUTH_REDIRECT_URL", "https://sync.test/api/oauth/callback")
os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("ENABLE_EMBEDDINGS", "false")
os.environ.setdefault("ENABLE_SCHEDULER", "false")
os.environ.setdefault("LOG_LEVEL", "WARNING")

TEST_DB_DSN = os.environ.get("TEST_DB_DSN")


def pytest_configure(config):
    config.addinivalue_line("markers", "db: needs a real Postgres+pgvector at TEST_DB_DSN")


def pytest_collection_modifyitems(config, items):
    if TEST_DB_DSN:
        return
    skip = pytest.mark.skip(reason="TEST_DB_DSN not set")
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip)


_real_connect = socket.socket.connect
_LOCAL = {"127.0.0.1", "::1", "localhost"}


def _guarded_connect(self, address):
    host = address[0] if isinstance(address, tuple) else None
    if host is not None and host not in _LOCAL:
        raise RuntimeError(f"network access is disabled in tests (tried {address!r})")
    return _real_connect(self, address)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Any real outbound socket or real httpx transport is a test bug: use fakes
    (httpx.MockTransport / FakeShoplineClient)."""
    import httpx

    def _refuse(self, request):
        raise RuntimeError(f"real HTTP is disabled in tests: {request.method} {request.url}")

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse)
    yield
