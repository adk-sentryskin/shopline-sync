"""Each invariant rule: snippets that must pass and snippets that must fail."""
import importlib.util
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("lint_invariants", ROOT / "scripts" / "lint_invariants.py")
li = importlib.util.module_from_spec(_spec)
sys.modules["lint_invariants"] = li
_spec.loader.exec_module(li)

V = "v20" + "240601"  # built at runtime so this file holds no literal

CASES = [
    # ---- ASYNC-SYNC-WORK -------------------------------------------------
    ("ASYNC-SYNC-WORK", "app/routers/x.py", True, """
        @router.post("/p")
        async def h(db: Session = Depends(get_db)):
            return full_sync(db, store)
    """),
    ("ASYNC-SYNC-WORK", "app/routers/x.py", True, """
        async def h(db=Depends(get_db)):
            db.query(Store).first()
    """),
    ("ASYNC-SYNC-WORK", "app/routers/x.py", True, """
        async def h(store):
            client = ShoplineClient(store.shop_handle, tok)
            return client.get("/products.json")
    """),
    ("ASYNC-SYNC-WORK", "app/routers/x.py", True, """
        import requests
        async def h():
            return requests.get("https://x")
    """),
    ("ASYNC-SYNC-WORK", "app/middleware/auth.py", True, """
        async def dep(x_merchant_id=Header(None), db=Depends(get_db)):
            return db.query(S).filter(S.m == x_merchant_id).first()
    """),
    ("ASYNC-SYNC-WORK", "app/routers/x.py", False, """
        @router.post("/p")
        def h(db: Session = Depends(get_db)):
            return full_sync(db, store)
    """),
    ("ASYNC-SYNC-WORK", "app/routers/x.py", False, """
        async def h(db=Depends(get_db)):
            return await asyncio.to_thread(full_sync, db, store)
    """),
    ("ASYNC-SYNC-WORK", "app/routers/x.py", False, """
        async def h(request: Request, background_tasks: BackgroundTasks):
            raw = await request.body()
            background_tasks.add_task(process_webhook, topic, raw)
            return {"ok": True}
    """),
    ("ASYNC-SYNC-WORK", "app/routers/x.py", False, """
        async def h():
            def inner(db):
                return db.query(S).all()
            return await run_in_threadpool(inner, None)
    """),
    ("ASYNC-SYNC-WORK", "app/services/x.py", False, """
        async def not_in_scope(db):
            db.query(S).all()
    """),
    # ---- API-VERSION-LITERAL ---------------------------------------------
    ("API-VERSION-LITERAL", "app/services/webhook_manager.py", True, f"""
        WEBHOOK_API_VERSION = "{V}"
    """),
    ("API-VERSION-LITERAL", "app/services/x.py", True, f"""
        url = f"https://h/admin/openapi/{V}/products.json"
    """),
    ("API-VERSION-LITERAL", "scripts/x.py", True, f"""
        def f():
            '''Uses {V}.'''
    """),
    ("API-VERSION-LITERAL", "app/config.py", False, f"""
        SHOPLINE_API_VERSION: str = "{V}"
    """),
    ("API-VERSION-LITERAL", "app/services/x.py", False, """
        version = settings.SHOPLINE_WEBHOOK_API_VERSION
    """),
    ("API-VERSION-LITERAL", "tests/test_x.py", False, f"""
        existing = {{"api_version": "{V}"}}
    """),
    # ---- WEBHOOK-HMAC-REQUIRED -------------------------------------------
    ("WEBHOOK-HMAC-REQUIRED", "app/routers/webhooks.py", True, """
        @router.post("/customers/redact")
        async def gdpr_customer_redact():
            return {"status": "ok"}
    """),
    ("WEBHOOK-HMAC-REQUIRED", "app/routers/webhooks.py", True, """
        @router.post("/shopline")
        async def receive(request: Request):
            valid = verify_webhook(await request.body(), request.headers.get("x"))
            return {"status": "ok"}
    """),
    ("WEBHOOK-HMAC-REQUIRED", "app/routers/webhooks.py", True, """
        @router.post("/shop/redact")
        async def h(raw: bytes = Depends(something_else)):
            return {}
    """),
    ("WEBHOOK-HMAC-REQUIRED", "app/routers/webhooks.py", False, """
        @router.post("/customers/redact")
        async def h(raw: bytes = Depends(verified_webhook_body)):
            return {}
    """),
    ("WEBHOOK-HMAC-REQUIRED", "app/routers/webhooks.py", False, """
        @router.post("/shop/redact", dependencies=[Depends(verified_webhook_body)])
        async def h():
            return {}
    """),
    ("WEBHOOK-HMAC-REQUIRED", "app/routers/webhooks.py", False, """
        router = APIRouter(prefix="/w", dependencies=[Depends(verified_webhook_body)])
        @router.post("/x")
        async def h():
            return {}
    """),
    # ---- TOKEN-VIA-GETTER --------------------------------------------------
    ("TOKEN-VIA-GETTER", "app/routers/sync.py", True, """
        client = ShoplineClient(store.shop_handle, store.access_token)
    """),
    ("TOKEN-VIA-GETTER", "app/middleware/auth.py", True, """
        if not store.access_token:
            raise HTTPException(403)
    """),
    ("TOKEN-VIA-GETTER", "app/services/x.py", True, """
        raw = store._access_token
    """),
    ("TOKEN-VIA-GETTER", "app/routers/oauth.py", False, """
        store.access_token = None
        client = open_store_client(db, store)
        ok = has_access_token(store)
        tok = tokens["access_token"]
    """),
    ("TOKEN-VIA-GETTER", "app/services/store_tokens.py", False, """
        token = store.access_token
    """),
    ("WEBHOOK-HMAC-REQUIRED", "app/routers/webhooks.py", False, """
        @router.get("/")
        async def info():
            return {}
    """),
]


@pytest.mark.parametrize(
    "rule,path,should_flag,src", CASES,
    ids=[f"{r}-{'invalid' if bad else 'valid'}-{i}" for i, (r, _, bad, _) in enumerate(CASES)],
)
def test_rule(rule, path, should_flag, src):
    hits = li.check_source(textwrap.dedent(src), path, rules=[rule])
    assert bool(hits) is should_flag, [h.render() for h in hits]
    for h in hits:
        assert h.rule == rule
        assert h.render().startswith(f"{path}:{h.line}:{h.col} {rule} ")


def test_every_registered_rule_has_valid_and_invalid_cases():
    for rule in li.RULES:
        kinds = {bad for r, _, bad, _ in CASES if r == rule}
        assert kinds == {True, False}, f"{rule} needs both valid and invalid snippets"


def test_every_checker_documents_invariant_and_incident():
    for rule, (checker, _, message) in li.RULES.items():
        doc = (checker.__doc__ or "").lower()
        assert "invariant" in doc and "incident" in doc, rule
        assert message, rule


def test_cli_json_and_exit_code(tmp_path):
    bad = tmp_path / "app" / "services"
    bad.mkdir(parents=True)
    (bad / "x.py").write_text(f'V = "{V}"\n')
    cmd = [sys.executable, str(ROOT / "scripts" / "lint_invariants.py"), "--root", str(tmp_path)]
    text = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert text.returncode == 1
    assert text.stdout.startswith("app/services/x.py:1:5 API-VERSION-LITERAL ")
    js = subprocess.run(cmd + ["--format", "json"], capture_output=True, text=True, check=False)
    assert json.loads(js.stdout)[0]["rule"] == "API-VERSION-LITERAL"
    (bad / "x.py").write_text("V = settings.SHOPLINE_API_VERSION\n")
    assert subprocess.run(cmd, capture_output=True, check=False).returncode == 0
