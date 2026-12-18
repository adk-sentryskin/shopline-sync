# `make verify` is the single gate: CI runs it, run it before committing.
# Order: ruff + invariants (through the ratchet) -> unit tests -> DB tests (opt-in).
PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

.PHONY: verify lint invariants test test-db baseline venv

verify: lint test test-db

# ruff + scripts/lint_invariants.py, compared per (file, rule) with lint-baseline.json.
lint:
	$(PY) scripts/lint_ratchet.py

# Full invariant listing (not ratcheted) for local inspection.
invariants:
	$(PY) scripts/lint_invariants.py

# Unit tests: no network (blocked in tests/conftest.py), no DB.
test:
	$(PY) -m pytest -q -m "not db"

# DB integration tests only when TEST_DB_DSN points at a disposable Postgres+pgvector.
test-db:
ifdef TEST_DB_DSN
	$(PY) -m pytest -q -m db
else
	@echo "test-db: skipped (TEST_DB_DSN not set)"
endif

# Lock in improvements after fixing violations. Never use it to admit new ones.
baseline:
	$(PY) scripts/lint_ratchet.py --update

venv:
	python3.11 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
