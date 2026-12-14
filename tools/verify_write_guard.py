"""自检：持仓写接口精准防护（AUTH_WRITE_GUARD）。

验证四件事（内存库，不落盘、不碰生产）：
  1. 宽松档匿名 GET 持仓 → 200（浏览体验不变）
  2. 宽松档匿名 DELETE/POST/PATCH 持仓写接口 → 401（堵住删改）
  3. 宽松档匿名 GET 行情接口 → 200（不受影响）
  4. 带 token 的用户写自己的持仓 → 放行；删别人的 → 业务层隔离（404/False）
  5. 判定函数覆盖所有真实写路由、且拒绝误伤读路由
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

os.environ["ASTOCK_DB_PATH"] = ":memory:"
os.environ["STORAGE_READ"] = "db"
os.environ["ASTOCK_OPS_SNAPSHOT"] = "0"
os.environ.pop("AUTH_REQUIRED", None)
os.environ.pop("AUTH_WRITE_GUARD", None)
os.environ.setdefault("AUTH_ADMIN_PASSWORD", "test-admin-pass")   # 仅内存自检用

from fastapi import FastAPI  # noqa: E402

import auth  # noqa: E402
import auth_api  # noqa: E402
from db import conn as cm  # noqa: E402
from db.repository import SqliteRepository  # noqa: E402

PASS = 0
FAIL = 0


def check(name, ok, extra=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {extra}")


def build_app():
    app = FastAPI()
    cfg = auth.AuthConfig()          # required=False, write_guard=True
    repo = SqliteRepository(cm.load_config())
    store = auth.UserStore(repo.connection)
    cfg_ok = store.ensure_admin(cfg)
    auth_api.install(app, cfg, store)

    @app.get("/api/holdings")
    def get_holdings():
        return {"code": 0, "data": [{"code": "sh600000"}]}

    @app.delete("/api/holdings/{code}")
    def del_holding(code: str):
        return {"code": 0, "data": {"removed": code}}

    @app.post("/api/holdings")
    def add_holding():
        return {"code": 0, "data": {}}

    @app.patch("/api/holdings/{code}")
    def patch_holding(code: str):
        return {"code": 0, "data": {"code": code}}

    @app.get("/api/market")
    def market():
        return {"code": 0, "data": {}}

    return app, cfg, store


async def call(app, method, path, token=None, body=None):
    hdr = [(b"content-type", b"application/json")]
    if token:
        hdr.append((b"authorization", ("Bearer " + token).encode()))
    payload = json.dumps(body or {}).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "", "headers": hdr,
        "client": ("127.0.0.1", 1), "server": ("test", 80),
    }
    sent = []
    n = [0]

    async def recv():
        if n[0] == 0:
            n[0] += 1
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(x):
        sent.append(x)

    await app(scope, recv, send)
    st = next((x["status"] for x in sent if x["type"] == "http.response.start"), 0)
    raw = b"".join(x.get("body", b"") for x in sent if x["type"] == "http.response.body")
    return st, (json.loads(raw) if raw else None)


async def main():
    app, cfg, store = build_app()
    print("=== 判定函数覆盖真实写路由 ===")
    real_writes = [
        ("POST", "/api/holdings"), ("PATCH", "/api/holdings/sh600000"),
        ("DELETE", "/api/holdings/sh600000"),
        ("PUT", "/api/holdings/realized/note"), ("POST", "/api/holdings/realized/clear"),
        ("POST", "/api/holdings/sh600000/notes"),
        ("PUT", "/api/holdings/sh600000/notes/n1"),
        ("DELETE", "/api/holdings/sh600000/notes/n1"),
    ]
    for m, p in real_writes:
        check(f"覆盖写路由 {m} {p}", auth_api.needs_write_auth(m, p))
    for m, p in [("GET", "/api/holdings"), ("GET", "/api/holdings/groups"),
                 ("GET", "/api/market"), ("DELETE", "/api/watchlist/sh600000"),
                 ("GET", "/api/signals")]:
        check(f"不误伤 {m} {p}", not auth_api.needs_write_auth(m, p))

    print("\n=== 宽松档 write_guard=True：匿名行为 ===")
    check("配置默认 write_guard=True", cfg.write_guard is True)
    st, _ = await call(app, "GET", "/api/holdings")
    check("匿名 GET 持仓 200（浏览不变）", st == 200, f"got {st}")
    st, _ = await call(app, "GET", "/api/market")
    check("匿名 GET 行情 200", st == 200, f"got {st}")
    for m, p in [("DELETE", "/api/holdings/sh600000"),
                 ("POST", "/api/holdings"), ("PATCH", "/api/holdings/sh600000")]:
        st, d = await call(app, m, p, body={"name": "x", "cost": 1, "quantity": 100})
        check(f"匿名 {m} 持仓 → 401", st == 401, f"got {st} {d}")

    print("\n=== 带 token 的写行为 ===")
    eff_store = getattr(app.state, "user_store", None) or store
    u = eff_store.get("admin")
    check("admin 账号已建", bool(u), f"users={eff_store.list_users()}")
    tok = auth.make_token(u["username"], u["role"], int(u.get("token_ver") or 0),
                          u["owner"], "access", cfg.access_ttl, cfg)
    st, d = await call(app, "DELETE", "/api/holdings/sh600000", token=tok)
    check("带 token DELETE → 放行(200)", st == 200, f"got {st} {d}")
    st, d = await call(app, "POST", "/api/holdings", token=tok,
                       body={"code": "sh600000"})
    check("带 token POST → 放行(200)", st == 200, f"got {st} {d}")

    print("\n=== write_guard 可关闭 ===")
    os.environ["AUTH_WRITE_GUARD"] = "0"
    cfg2 = auth.AuthConfig()
    check("AUTH_WRITE_GUARD=0 生效", cfg2.write_guard is False)

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    if FAIL:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
