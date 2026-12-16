"""The app imports and serves /health with hermetic settings (no DB, no network)."""
from fastapi.testclient import TestClient


def test_health():
    from app.main import app
    assert TestClient(app).get("/health").json()["status"] == "healthy"
