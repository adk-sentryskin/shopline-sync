"""product full_sync pagination: page size cap and termination conditions.

DB-level batch-commit behaviour is covered in test_db_integration.py.
"""
import pytest

from app.services import product_sync as ps
from tests.fakes import FakeShoplineClient, make_store


def _pages(*sizes):
    out, n = [], 0
    for size in sizes:
        out.append({"products": [{"id": str(n + i)} for i in range(size)]})
        n += size
    return out


@pytest.fixture
def run(monkeypatch):
    synced = []

    def _run(pages, **kw):
        fake = FakeShoplineClient({"/products/products.json": list(pages)})
        monkeypatch.setattr(ps, "open_store_client", lambda db, store: fake)
        monkeypatch.setattr(ps, "sync_products", lambda db, store, products: (
            synced.append(len(products)) or
            {"synced_count": len(products), "created_count": len(products), "updated_count": 0,
             "failed_count": 0, "embedding_failed_count": 0}))
        result = ps.full_sync(None, make_store(), **kw)
        return result, [c[2] for c in fake.calls], synced

    return _run


def test_requests_at_most_100_per_page(run):
    _, params, _ = run(_pages(3))
    assert params[0]["limit"] == 100


def test_requested_limit_above_cap_is_clamped(run):
    _, params, _ = run(_pages(3), page_limit=250)
    assert params[0]["limit"] == 100


def test_stops_after_short_page(run):
    result, params, synced = run(_pages(100, 100, 37))
    assert [p["page"] for p in params] == [1, 2, 3]
    assert synced == [100, 100, 37] and result["total_products"] == 237
    assert result["status"] == "completed"


def test_stops_on_empty_page_after_exact_multiple(run):
    result, params, _ = run(_pages(100, 100, 0))
    assert [p["page"] for p in params] == [1, 2, 3]
    assert result["total_products"] == 200 and result["pages_fetched"] == 3


def test_max_pages_bounds_a_server_that_never_ends(run):
    result, params, _ = run(_pages(*([100] * 10)), max_pages=4)
    assert len(params) == 4 and result["total_products"] == 400
