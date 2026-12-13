"""认证底座自检：内存库、不落盘、不碰真实数据。

跑法：cd backend && python ../tools/verify_auth.py
验证：JWT 编解码 / 篡改与过期 / 密码哈希 / 超管初始化 / token 吊销 /
      多用户 owner 隔离（repository 请求级注入）/ 中间件 contextvar 传递。
"""
from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

# 全程内存库 + 固定测试密钥；不让脚本碰到 .env 里的真实配置
os.environ["ASTOCK_DB_PATH"] = ":memory:"
os.environ["JWT_SECRET"] = "verify-auth-secret-do-not-use-in-prod-0123456789"
os.environ["AUTH_REQUIRED"] = "0"
os.environ["ASTOCK_OPS_SNAPSHOT"] = "0"

import auth  # noqa: E402
from auth import (AuthConfig, AuthError, UserStore, decode_token,
                  hash_password, make_token, verify_password)  # noqa: E402
from db import conn as conn_mod  # noqa: E402
from db.repository import SqliteRepository  # noqa: E402

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((PASS if cond else FAIL, name, detail))
    print(f"[{PASS if cond else FAIL}] {name}" + (f"  {detail}" if detail else ""))


def main() -> int:
    cfg = AuthConfig()
    check("配置源=env", cfg.describe()["secret_source"] == "env")

    # 密码哈希
    enc = hash_password("correct-horse-battery")
    check("密码哈希正确校验", verify_password("correct-horse-battery", enc))
    check("密码哈希拒绝错密", not verify_password("wrong-password", enc))
    check("密码哈希带盐（两次不同）", enc != hash_password("correct-horse-battery"))

    # JWT
    tok = make_token("alice", "user", 0, "alice", "access", 3600, cfg)
    claims = decode_token(tok, cfg, "access")
    check("JWT 负载正确", claims["sub"] == "alice" and claims["owner"] == "alice")
    check("JWT 三段式", tok.count(".") == 2)
    try:
        decode_token(tok[:-2] + "xx", cfg, "access")
        check("JWT 篡改被拒", False)
    except AuthError:
        check("JWT 篡改被拒", True)
    try:
        decode_token(tok, cfg, "refresh")
        check("JWT 类型隔离", False)
    except AuthError:
        check("JWT 类型隔离", True)

    # 用户与超管（用 repository 的同一内存库连接，保证 owner 隔离验证的是同一份数据）
    repo = SqliteRepository(conn_mod.load_config())
    conn = repo.connection
    store = UserStore(conn)
    cfg.admin_user = "admin"
    cfg.admin_password = "admin-init-pass"
    check("首次建超管", store.ensure_admin(cfg))
    check("超管不重复建", not store.ensure_admin(cfg))
    admin = store.get("admin")
    check("超管 owner=default", admin["owner"] == "default" and admin["role"] == "admin")
    check("超管首登需改密", bool(admin["must_change_pw"]))

    check("普通用户建号", bool(store.create("alice", "alice-pass-123", owner="alice")))
    check("同名拒绝", not _no_raise(lambda: store.create("alice", "another-pass")))
    check("登录校验", store.authenticate("alice", "alice-pass-123") is not None)
    check("错密拒绝", store.authenticate("alice", "nope") is None)

    # token 吊销：改密后 ver+1，旧 token 失效
    old = store.get("alice")
    old_tok = make_token("alice", "user", int(old["token_ver"]), "alice", "access", 3600, cfg)
    store.set_password("alice", "new-alice-pass")
    new = store.get("alice")
    check("改密后 ver+1", int(new["token_ver"]) == int(old["token_ver"]) + 1)
    try:
        claims = decode_token(old_tok, cfg, "access")
        revoked = int(claims["ver"]) != int(new["token_ver"])
    except AuthError:
        revoked = True
    check("旧 token 被吊销", revoked)

    # owner 隔离：同一 repository，不同请求 owner 看到不同数据
    from auth import current_owner
    _seed(repo, "alice")
    _seed(repo, "bob")
    t = current_owner.set("alice")
    try:
        a = repo.list_rows("holdings")
        check("alice 只见自己数据", len(a) == 1 and a[0]["code"] == "600519")
    finally:
        current_owner.reset(t)
    t = current_owner.set("bob")
    try:
        b = repo.list_rows("holdings")
        check("bob 只见自己数据", len(b) == 1 and b[0]["code"] == "000001")
    finally:
        current_owner.reset(t)
    check("无上下文回落 default",
          repo.list_rows("holdings") == [])

    # 中间件 contextvar 端到端：手写极简 ASGI 客户端，不引入 httpx/TestClient。
    # 直接 await app(scope, receive, send) 能真实还原 BaseHTTPMiddleware 的 task
    # 切换，正是验证「中间件里 set 的 owner 能否传到路由」的关键场景。
    try:
        import asyncio
        import json as _json
        from fastapi import FastAPI

        async def asgi_call(app_obj, method: str, path: str, body: dict | None,
                            token: str | None):
            headers = [(b"content-type", b"application/json")]
            if token:
                headers.append((b"authorization", f"Bearer {token}".encode()))
            payload = _json.dumps(body or {}).encode()
            scope = {
                "type": "http", "asgi": {"version": "3.0"},
                "http_version": "1.1", "method": method, "scheme": "http",
                "path": path, "raw_path": path.encode(), "query_string": b"",
                "root_path": "", "headers": headers,
                "client": ("127.0.0.1", 12345), "server": ("test", 80),
            }
            sent: list[dict] = []
            got = {"n": 0}

            async def receive():
                if got["n"] == 0:
                    got["n"] += 1
                    return {"type": "http.request", "body": payload, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            await app_obj(scope, receive, send)
            status = next((m["status"] for m in sent if m["type"] == "http.response.start"), 0)
            raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            try:
                parsed = _json.loads(raw)
            except Exception:
                parsed = raw.decode(errors="replace")
            return status, parsed

        app = FastAPI()
        cfg2 = AuthConfig()
        cfg2.enabled = True
        cfg2.required = False
        import auth_api
        auth_api.install(app, cfg2, store)

        @app.get("/api/_probe/owner")
        def probe():
            return {"owner": auth.current_owner.get(),
                    "rows": repo.list_rows("holdings")}

        loop = asyncio.new_event_loop()
        login = loop.run_until_complete(asgi_call(
            app, "POST", "/api/auth/login",
            {"username": "alice", "password": "new-alice-pass"}, None))
        check("登录接口 200", login[0] == 200, str(login[1])[:120])
        if login[0] == 200:
            token = login[1]["access_token"]
            check("登录返回 token", bool(token))
            me = loop.run_until_complete(asgi_call(app, "GET", "/api/auth/me", None, token))
            check("/me 返回本人", me[0] == 200 and
                  me[1].get("owner") == "alice", str(me[1])[:120])
            # 关键：BaseHTTPMiddleware 里 set 的 contextvar 是否传到路由
            p = loop.run_until_complete(asgi_call(app, "GET", "/api/_probe/owner", None, token))
            check("中间件注入 owner 到路由", p[0] == 200 and
                  p[1].get("owner") == "alice" and
                  len(p[1].get("rows", [])) == 1, str(p[1])[:200])
            anon = loop.run_until_complete(asgi_call(app, "GET", "/api/_probe/owner", None, None))
            check("无 token 落 default", anon[0] == 200 and
                  anon[1].get("owner") == "default" and
                  anon[1].get("rows") == [], str(anon[1])[:200])
        loop.close()
    except ImportError as e:
        check("中间件端到端", False, f"缺少 fastapi: {e}")

    failed = [r for r in results if r[0] == FAIL]
    print(f"\n合计 {len(results)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


def _no_raise(fn) -> bool:
    try:
        fn()
        return True
    except Exception:
        return False


def _seed(repo: SqliteRepository, owner: str) -> None:
    import auth as _auth
    tok = _auth.current_owner.set(owner)
    try:
        code = "600519" if owner == "alice" else "000001"
        repo.put_row("holdings", {"code": code},
                     {"code": code, "name": owner, "cost": 1.0, "quantity": 1})
    finally:
        _auth.current_owner.reset(tok)


if __name__ == "__main__":
    raise SystemExit(main())
