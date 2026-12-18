"""ShoplineClient: bounded 429 backoff (POST included) and 401 refresh-once."""
import httpx
import pytest

from app.services import shopline_client as sc


def _client(responses, **kw):
    calls = []
    seq = iter(responses)

    def handler(request):
        calls.append((request.method, request.url.path, request.headers.get("authorization")))
        status, headers = next(seq)
        return httpx.Response(status, headers=headers, json={"ok": status})

    sleeps = []
    c = sc.ShoplineClient("shop", "tok-1", client=httpx.Client(transport=httpx.MockTransport(handler)),
                          sleep=sleeps.append, **kw)
    return c, calls, sleeps


def test_429_then_success_honours_retry_after():
    c, calls, sleeps = _client([(429, {"Retry-After": "2"}), (200, {})])
    assert c.get("/products/products.json") == {"ok": 200}
    assert len(calls) == 2 and sleeps == [2.0]


def test_429_post_is_retried_because_it_was_not_processed():
    c, calls, sleeps = _client([(429, {}), (201, {})])
    assert c.post("/webhooks.json", {"webhook": {}}) == {"ok": 201}
    assert [m for m, _, _ in calls] == ["POST", "POST"]
    assert len(sleeps) == 1 and 0 < sleeps[0] <= sc.MAX_BACKOFF_SECONDS


def test_429_retries_are_bounded_and_waits_capped():
    n = sc.MAX_RATE_LIMIT_RETRIES + 1
    c, calls, sleeps = _client([(429, {"Retry-After": "3600"})] * n)
    with pytest.raises(httpx.HTTPStatusError) as ei:
        c.get("/x")
    assert ei.value.response.status_code == 429
    assert len(calls) == n
    assert sleeps == [sc.MAX_BACKOFF_SECONDS] * sc.MAX_RATE_LIMIT_RETRIES


def test_500_post_is_not_retried():
    c, calls, sleeps = _client([(500, {}), (200, {})])
    with pytest.raises(httpx.HTTPStatusError):
        c.post("/webhooks.json", {})
    assert len(calls) == 1 and sleeps == []


def test_401_refreshes_once_and_replays_with_new_token():
    seen = []

    def on_401(rejected):
        seen.append(rejected)
        return "tok-2"

    c, calls, _ = _client([(401, {}), (200, {})], on_unauthorized=on_401)
    assert c.get("/x") == {"ok": 200}
    assert seen == ["tok-1"]
    assert [a for _, _, a in calls] == ["Bearer tok-1", "Bearer tok-2"]


def test_second_401_is_not_retried_again():
    c, calls, _ = _client([(401, {}), (401, {}), (200, {})], on_unauthorized=lambda t: "tok-2")
    with pytest.raises(httpx.HTTPStatusError):
        c.get("/x")
    assert len(calls) == 2


def test_401_without_refresher_raises():
    c, calls, _ = _client([(401, {})])
    with pytest.raises(httpx.HTTPStatusError):
        c.get("/x")
    assert len(calls) == 1
