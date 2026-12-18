"""register_webhooks: configured api_version; stale subscriptions migrated."""
import pytest

from app.config import Settings, settings
from app.services import webhook_manager as wm
from tests.fakes import FakeShoplineClient, make_store

OLD = "v2024" + "0601"  # pre-v20250301: retired 2026-09-30


class TrackingDB:
    def __init__(self):
        self.tracked = []
        self.inactive = []


@pytest.fixture
def setup(monkeypatch):
    address = wm._callback_address()

    def run(existing):
        fake = FakeShoplineClient({"/webhooks.json": {"webhooks": existing}})
        monkeypatch.setattr(wm, "open_store_client", lambda db, store: fake)
        db = TrackingDB()
        monkeypatch.setattr(wm, "_track", lambda db_, store, topic, sid: db.tracked.append((topic, sid)))
        monkeypatch.setattr(wm, "_mark_inactive", lambda db_, store, topic: db.inactive.append(topic))
        return wm.register_webhooks(db, make_store()), fake, db

    return run, address


def test_webhook_version_comes_from_config_and_is_supported():
    default = Settings.model_fields["SHOPLINE_WEBHOOK_API_VERSION"].default
    assert default >= "v20250301"
    assert not hasattr(wm, "WEBHOOK_API_VERSION")


def test_new_subscriptions_use_configured_version(setup):
    run, _ = setup
    result, fake, _ = run([])
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert len(posts) == len(wm.WEBHOOK_TOPICS)
    assert {p[2]["webhook"]["api_version"] for p in posts} == {settings.SHOPLINE_WEBHOOK_API_VERSION}
    assert result["registered"] == wm.WEBHOOK_TOPICS


def test_current_version_subscription_is_adopted(setup):
    run, address = setup
    existing = [{"id": f"id-{t}", "topic": t, "address": address,
                 "api_version": settings.SHOPLINE_WEBHOOK_API_VERSION} for t in wm.WEBHOOK_TOPICS]
    result, fake, db = run(existing)
    assert result["adopted"] == wm.WEBHOOK_TOPICS
    assert [c for c in fake.calls if c[0] != "GET"] == []
    assert db.tracked[0] == ("products/create", "id-products/create")


def test_stale_version_subscription_is_deleted_and_recreated(setup):
    run, address = setup
    existing = [{"id": "old-1", "topic": "products/update", "address": address, "api_version": OLD}]
    result, fake, _ = run(existing)
    assert ("DELETE", "/webhooks/old-1.json", None) in fake.calls
    i_del = fake.calls.index(("DELETE", "/webhooks/old-1.json", None))
    recreate = [c for c in fake.calls[i_del:] if c[0] == "POST"][0]
    assert recreate[2]["webhook"] == {"topic": "products/update", "address": address,
                                      "api_version": settings.SHOPLINE_WEBHOOK_API_VERSION}
    assert result["migrated"] == ["products/update"]
    assert "products/update" not in result["adopted"]


def test_failed_delete_keeps_old_subscription_and_reports_failure(setup, monkeypatch):
    run, address = setup

    def boom(self, path):
        raise RuntimeError("delete not supported")

    monkeypatch.setattr(FakeShoplineClient, "delete", boom)
    existing = [{"id": "old-1", "topic": "orders/create", "address": address, "api_version": OLD}]
    result, fake, _ = run(existing)
    assert "orders/create" in result["failed"]
    assert not any(c[0] == "POST" and c[2]["webhook"]["topic"] == "orders/create" for c in fake.calls)


def test_other_address_subscriptions_are_left_alone(setup):
    run, _ = setup
    existing = [{"id": "x", "topic": "products/update", "address": "https://other/app", "api_version": OLD}]
    _, fake, _ = run(existing)
    assert not any(c[0] == "DELETE" for c in fake.calls)


def test_subscription_without_reported_version_is_adopted_not_churned(setup):
    run, address = setup
    result, fake, _ = run([{"id": "u1", "topic": "orders/create", "address": address}])
    assert "orders/create" in result["adopted"]
    assert not any(c[0] in ("DELETE", "POST") and "orders/create" in str(c) for c in fake.calls)


def test_duplicate_topic_keeps_current_and_deletes_stale(setup):
    run, address = setup
    existing = [
        {"id": "new", "topic": "products/delete", "address": address,
         "api_version": settings.SHOPLINE_WEBHOOK_API_VERSION},
        {"id": "old", "topic": "products/delete", "address": address, "api_version": OLD},
    ]
    result, fake, db = run(existing)
    assert ("DELETE", "/webhooks/old.json", None) in fake.calls
    assert ("products/delete", "new") in db.tracked and "products/delete" in result["adopted"]


def test_create_failure_after_delete_marks_tracked_row_inactive(setup, monkeypatch):
    run, address = setup

    def fail_post(self, path, json_body=None):
        raise RuntimeError("create rejected")

    monkeypatch.setattr(FakeShoplineClient, "post", fail_post)
    existing = [{"id": "old-1", "topic": "orders/cancelled", "address": address, "api_version": OLD}]
    result, _, db = run(existing)
    assert "orders/cancelled" in result["failed"] and "orders/cancelled" in db.inactive
