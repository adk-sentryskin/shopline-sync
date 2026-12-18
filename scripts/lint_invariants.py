#!/usr/bin/env python3
"""Project-specific invariant checks that fail the build.

Each rule is an ``ast.NodeVisitor`` whose docstring states the invariant and
the incident that motivated it. Comments in app code may explain *why*; these
checks *enforce*. Output format (one per violation)::

    path:line:col RULE-ID message

where the message is the fix instruction. ``--format json`` emits a list of
objects instead. Exit status is 1 when any violation is found.

Add a rule: write a Checker subclass, register it in RULES, add valid/invalid
snippets to tests/test_lint_invariants.py, and add a row to CLAUDE.md.
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    col: int
    rule: str
    message: str

    def render(self) -> str:
        return f"{self.path}:{self.line}:{self.col} {self.rule} {self.message}"


class Checker(ast.NodeVisitor):
    """Base class. Subclasses call ``self.flag(node)``; EXCLUDE holds globs
    (relative posix paths) that the rule does not apply to."""

    EXCLUDE: tuple[str, ...] = ()

    def __init__(self, path: str) -> None:
        self.path = path
        self.hits: list[tuple[int, int]] = []

    def flag(self, node: ast.AST) -> None:
        self.hits.append((getattr(node, "lineno", 1), getattr(node, "col_offset", 0) + 1))


def _call_name(func: ast.AST) -> str | None:
    """Rightmost name of a call target: ``a.b.c()`` -> ``c``; ``f()`` -> ``f``."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


# ---------------------------------------------------------------------------
# ASYNC-SYNC-WORK
# ---------------------------------------------------------------------------
class AsyncSyncWorkChecker(Checker):
    """Invariant: an ``async def`` request handler or dependency never performs
    blocking work inline — no sync SQLAlchemy session calls, no sync HTTP
    (``requests``, ``httpx.Client``, ``ShoplineClient``), no sync services that
    take a DB session (product/order/content sync, webhook registration,
    embedding). Make the handler a plain ``def`` (FastAPI runs it in the
    threadpool) or wrap the work in ``asyncio.to_thread`` / ``run_in_threadpool``.

    Incident: every /api/sync/* endpoint was ``async def`` calling ``full_sync``
    directly (app/routers/sync.py). A full product sync (minutes of HTTP + DB +
    embeddings) ran on the event loop and froze the whole worker, so SHOPLINE
    webhook deliveries sharing that instance (concurrency 80) could miss the 5s
    ack window and be retried/disabled.
    """

    DB_NAMES = {"db", "session", "conn", "connection"}
    BLOCKING_FUNCS = {
        "full_sync", "sync_products", "sync_documents", "upsert_product", "upsert_order",
        "upsert_document", "register_webhooks", "exchange_code", "refresh_access_token",
        "get_valid_access_token", "open_store_client", "generate_embedding",
        "generate_embeddings_batch", "ShoplineClient",
    }
    BLOCKING_MODULES = {"requests", "httpx", "psycopg2", "urllib.request"}
    OFFLOAD_FUNCS = {"to_thread", "run_in_threadpool", "run_in_executor", "add_task"}

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self._async_depth = 0
        self._client_vars: list[set[str]] = []

    def _visit_scope(self, node: ast.AST, is_async: bool) -> None:
        saved = self._async_depth
        self._async_depth = 1 if is_async else 0
        self._client_vars.append(set())
        self.generic_visit(node)
        self._client_vars.pop()
        self._async_depth = saved

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node, True)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node, False)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_scope(node, False)

    def _note_client(self, target: ast.AST, value: ast.AST) -> None:
        if (self._client_vars and isinstance(target, ast.Name) and isinstance(value, ast.Call)
                and _call_name(value.func) in {"ShoplineClient", "open_store_client", "Client"}):
            self._client_vars[-1].add(target.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        for t in node.targets:
            self._note_client(t, node.value)
        self.generic_visit(node)

    def visit_withitem(self, node: ast.withitem) -> None:
        if node.optional_vars is not None:
            self._note_client(node.optional_vars, node.context_expr)
        self.generic_visit(node)

    def _is_blocking(self, node: ast.Call) -> bool:
        name = _call_name(node.func)
        if name in self.OFFLOAD_FUNCS:
            return False
        if name in self.BLOCKING_FUNCS:
            return True
        dotted = _dotted(node.func) or ""
        if any(dotted == m or dotted.startswith(m + ".") for m in self.BLOCKING_MODULES):
            # httpx.AsyncClient is the async-safe exception.
            return "AsyncClient" not in dotted
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            owner = node.func.value.id
            if owner in self.DB_NAMES:
                return True
            if self._client_vars and owner in self._client_vars[-1]:
                return True
        # Passing a sync session into any call means that call does DB I/O.
        return any(isinstance(a, ast.Name) and a.id in self.DB_NAMES for a in node.args)

    def visit_Await(self, node: ast.Await) -> None:
        # `await x.y()` is by definition not a blocking sync call; skip the
        # outer call but still inspect its arguments.
        if isinstance(node.value, ast.Call):
            for child in ast.iter_child_nodes(node.value):
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if self._async_depth and self._is_blocking(node):
            self.flag(node)
        self.generic_visit(node)


# ---------------------------------------------------------------------------
# API-VERSION-LITERAL
# ---------------------------------------------------------------------------
VERSION_RE = re.compile(r"v20\d{6}")


class ApiVersionLiteralChecker(Checker):
    """Invariant: SHOPLINE API version strings (``v20YYMMDD``) appear only in
    app/config.py, where they are env-overridable settings. Everything else
    reads ``settings.SHOPLINE_API_VERSION`` / ``settings.SHOPLINE_WEBHOOK_API_VERSION``.

    Incident: app/services/webhook_manager.py hard-coded
    ``WEBHOOK_API_VERSION`` to the 2024-06-01 version; SHOPLINE retired every
    version before 2025-03-01 on 2026-09-30, and the pin was invisible to the
    config/deploy review that had already moved the Admin API to 2026-06-01.
    The shopline-app scaffold likewise pinned the long-retired 2023-09-01.
    """

    EXCLUDE = ("app/config.py", "tests/*", "tests/**")

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and VERSION_RE.search(node.value):
            self.flag(node)


# ---------------------------------------------------------------------------
# WEBHOOK-HMAC-REQUIRED
# ---------------------------------------------------------------------------
HMAC_DEPENDENCIES = {"verified_webhook_body"}
ROUTE_METHODS = {"post", "put", "patch", "delete", "api_route"}


def _depends_on_hmac(expr: ast.AST | None) -> bool:
    return (
        isinstance(expr, ast.Call)
        and _call_name(expr.func) == "Depends"
        and bool(expr.args)
        and _call_name(expr.args[0]) in HMAC_DEPENDENCIES
    )


class WebhookHmacRequiredChecker(Checker):
    """Invariant: every state-changing route in app/routers/webhooks.py —
    including the GDPR/compliance routes — takes ``Depends(verified_webhook_body)``
    (as a parameter default, in the decorator's ``dependencies=``, or on the
    APIRouter). That dependency rejects a bad/missing X-Shopline-Hmac-Sha256
    with 401, so an unsigned request can never get a 200.

    Incident: the HMAC check lived inline in one handler and, with
    WEBHOOK_VERIFY_STRICT unset (default False), invalid signatures were
    acknowledged with 200 and processed; /customers/redact and /shop/redact
    never verified at all, so anyone could hit them.
    """

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.router_protected = False

    def visit_Module(self, node: ast.Module) -> None:
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call) \
                    and _call_name(stmt.value.func) == "APIRouter":
                for kw in stmt.value.keywords:
                    if kw.arg == "dependencies" and isinstance(kw.value, ast.List) \
                            and any(_depends_on_hmac(e) for e in kw.value.elts):
                        self.router_protected = True
        self.generic_visit(node)

    def _check(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        route_decorators = [
            d for d in node.decorator_list
            if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
            and d.func.attr in ROUTE_METHODS
        ]
        if not route_decorators or self.router_protected:
            return
        defaults = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
        if any(_depends_on_hmac(d) for d in defaults):
            return
        for dec in route_decorators:
            for kw in dec.keywords:
                if kw.arg == "dependencies" and isinstance(kw.value, ast.List) \
                        and any(_depends_on_hmac(e) for e in kw.value.elts):
                    return
        self.flag(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check(node)
        self.generic_visit(node)


# ---------------------------------------------------------------------------
# TOKEN-VIA-GETTER
# ---------------------------------------------------------------------------
class TokenViaGetterChecker(Checker):
    """Invariant: a store's access token is read only in
    app/services/store_tokens.py. Everything else calls
    ``open_store_client(db, store)`` / ``get_valid_access_token(db, store)`` (or
    ``has_access_token(store)`` for a presence check), which refresh near expiry
    under a row lock and force-refresh once on 401. Assigning a token (OAuth
    callback, disconnect) is allowed; reading ``.access_token`` is not.

    Incident: ``refresh_access_token`` had no callers. Every Admin API call
    read ``store.access_token`` directly, so ~10h after connect every sync,
    preview and webhook registration for that store failed with 401 until the
    merchant manually reconnected.
    """

    EXCLUDE = ("app/services/store_tokens.py", "app/models.py")
    ATTRS = {"access_token", "_access_token"}

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in self.ATTRS and isinstance(node.ctx, ast.Load):
            self.flag(node)
        self.generic_visit(node)


# ---------------------------------------------------------------------------
# Registry: rule_id -> (Checker, path glob, message)
# ---------------------------------------------------------------------------
RULES: dict[str, tuple[type[Checker], str, str]] = {
    "ASYNC-SYNC-WORK": (
        AsyncSyncWorkChecker,
        "app/{routers,middleware}/**",
        "blocking sync work inside `async def`; make the handler/dependency a plain `def` "
        "(FastAPI runs it in the threadpool) or wrap the call in `await asyncio.to_thread(...)`.",
    ),
    "API-VERSION-LITERAL": (
        ApiVersionLiteralChecker,
        "**",
        "SHOPLINE API version literal; read `settings.SHOPLINE_API_VERSION` or "
        "`settings.SHOPLINE_WEBHOOK_API_VERSION` (defined only in app/config.py).",
    ),
    "WEBHOOK-HMAC-REQUIRED": (
        WebhookHmacRequiredChecker,
        "app/routers/webhooks.py",
        "webhook route does not verify the SHOPLINE HMAC; add a parameter "
        "`raw: bytes = Depends(verified_webhook_body)` so bad signatures get 401.",
    ),
    "TOKEN-VIA-GETTER": (
        TokenViaGetterChecker,
        "app/**",
        "direct access-token read; use `open_store_client(db, store)` / "
        "`get_valid_access_token(db, store)` / `has_access_token(store)` from app.services.store_tokens.",
    ),
}


def _expand_braces(pattern: str) -> list[str]:
    m = re.search(r"\{([^}]*)\}", pattern)
    if not m:
        return [pattern]
    out: list[str] = []
    for alt in m.group(1).split(","):
        out += _expand_braces(pattern[: m.start()] + alt + pattern[m.end():])
    return out


def path_matches(rel: str, pattern: str) -> bool:
    """fnmatch with ``{a,b}`` expansion; ``dir/**`` matches anything below dir."""
    for p in _expand_braces(pattern):
        if p == "**" or fnmatch.fnmatch(rel, p):
            return True
        if p.endswith("/**") and rel.startswith(p[:-2]):
            return True
    return False


def check_source(source: str, rel_path: str, rules: list[str] | None = None) -> list[Violation]:
    """Run the applicable rules over one source string (used by tests too)."""
    tree = ast.parse(source, filename=rel_path)
    out: list[Violation] = []
    for rule_id, (checker_cls, glob, message) in RULES.items():
        if rules is not None and rule_id not in rules:
            continue
        if not path_matches(rel_path, glob):
            continue
        if any(path_matches(rel_path, ex) for ex in checker_cls.EXCLUDE):
            continue
        checker = checker_cls(rel_path)
        checker.visit(tree)
        out += [Violation(rel_path, ln, col, rule_id, message) for ln, col in checker.hits]
    return out


def iter_python_files(root: Path):
    for p in sorted(root.rglob("*.py")):
        if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        yield p


def run(root: Path, paths: list[str] | None = None) -> list[Violation]:
    files = [root / p for p in paths] if paths else list(iter_python_files(root))
    violations: list[Violation] = []
    for f in files:
        rel = f.resolve().relative_to(root.resolve()).as_posix()
        violations += check_source(f.read_text(encoding="utf-8"), rel)
    return sorted(violations, key=lambda v: (v.path, v.line, v.col, v.rule))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="*", help="files to check (default: whole repo)")
    ap.add_argument("--format", choices=("text", "json"), default="text")
    ap.add_argument("--root", default=str(REPO_ROOT))
    args = ap.parse_args(argv)

    violations = run(Path(args.root), args.paths or None)
    if args.format == "json":
        print(json.dumps([asdict(v) for v in violations], indent=2))
    else:
        for v in violations:
            print(v.render())
        if violations:
            print(f"\n{len(violations)} invariant violation(s).", file=sys.stderr)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
