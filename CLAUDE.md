# shopline-sync — working rules

FastAPI service that syncs SHOPLINE stores into Postgres+pgvector and receives
SHOPLINE webhooks. Production: Cloud Run `shopline-sync` (concurrency 80).

## The gate

`make verify` must pass before every commit (CI runs it on PRs via
`.github/workflows/verify.yml`):

1. `scripts/lint_ratchet.py` — ruff + `scripts/lint_invariants.py`, counted per
   (file, rule) against `lint-baseline.json`. New violations fail. After fixing
   old ones, `make baseline` locks the improvement in. Never raise the baseline
   to admit a new violation.
2. `pytest -m "not db"` — unit tests. Network is blocked in `tests/conftest.py`;
   use `httpx.MockTransport` or fake clients.
3. `pytest -m db` — only when `TEST_DB_DSN` points at a disposable
   Postgres+pgvector (e.g. `docker run -p 55433:5432 pgvector/pgvector:pg16`).

Setup: `uv venv --python 3.11 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt`
(Python 3.11 matches the Dockerfile).

Invariants are enforced by checks, not by comments. A comment may explain
*why*; if a rule matters, add a checker (see `scripts/lint_invariants.py`
docstring) with valid/invalid snippets in `tests/test_lint_invariants.py` and
a row below.

## Rules

| Rule | Enforcer | Error text |
|---|---|---|
| ASYNC-SYNC-WORK — no blocking DB/HTTP/sync-service work inside `async def` in `app/routers/**`, `app/middleware/**` | `scripts/lint_invariants.py` (ratcheted) | blocking sync work inside `async def`; make the handler/dependency a plain `def` (FastAPI runs it in the threadpool) or wrap the call in `await asyncio.to_thread(...)`. |
| API-VERSION-LITERAL — no `v20\d{6}` string outside `app/config.py` (tests exempt) | `scripts/lint_invariants.py` (ratcheted) | SHOPLINE API version literal; read `settings.SHOPLINE_API_VERSION` or `settings.SHOPLINE_WEBHOOK_API_VERSION` (defined only in app/config.py). |
| WEBHOOK-HMAC-REQUIRED — every write route in `app/routers/webhooks.py` (incl. GDPR) depends on `verified_webhook_body` | `scripts/lint_invariants.py` + `tests/test_webhooks.py` (401 on bad/missing HMAC) | webhook route does not verify the SHOPLINE HMAC; add a parameter `raw: bytes = Depends(verified_webhook_body)` so bad signatures get 401. |
| TOKEN-VIA-GETTER — no `.access_token` reads outside `app/services/store_tokens.py` (and the model) | `scripts/lint_invariants.py` (ratcheted) + `tests/test_store_tokens.py`, `tests/test_db_integration.py` | direct access-token read; use `open_store_client(db, store)` / `get_valid_access_token(db, store)` / `has_access_token(store)` from app.services.store_tokens. |
| NO-BLOCKING-SLEEP — no `time.sleep` in `async def` | ruff `ASYNC251` | Async functions should not call `time.sleep` |
| No blocking HTTP in `async def` | ruff `ASYNC210` | Async functions should not call blocking HTTP methods |
| No `requests` (use httpx via `ShoplineClient`) | ruff `TID251` banned-api | `requests` is banned: Use httpx via app.services.shopline_client ... |
| Security lint (bandit subset) | ruff `S` | per rule |

## Known unverifiable-offline behaviour

- **Pagination.** Product and order full syncs use page-number pagination
  (`limit` + `page`, `limit` capped at 100) and stop on an empty page, a short
  page, or `max_pages` (tested in `tests/test_product_sync.py`). Whether
  SHOPLINE's page numbers stay stable while the catalogue changes, or whether a
  cursor (`since_id` / link header) is required at scale, cannot be checked
  offline; verify against a large live store before relying on full syncs
  for >10k items.
- **Token refresh request body** (`shopline_oauth.refresh_access_token`) and the
  webhook **DELETE** path (`/webhooks/{id}.json`) are documented assumptions,
  not confirmed live.
