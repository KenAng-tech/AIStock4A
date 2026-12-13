"""阶段2 自检：owner 隔离对小台账 + 资产表生效（内存库，不落盘）。

跑法：cd backend && python ../tools/verify_owner_isolation.py
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))

os.environ["ASTOCK_DB_PATH"] = ":memory:"
os.environ["STORAGE_READ"] = "db"
os.environ["ASTOCK_OPS_SNAPSHOT"] = "0"

import auth  # noqa: E402
import owner_kv  # noqa: E402
import autotrade_config  # noqa: E402
import autotrade  # noqa: E402
from db import conn as conn_mod  # noqa: E402
from db.repository import SqliteRepository  # noqa: E402

results: list[tuple[str, str]] = []


def check(name: str, cond: bool) -> None:
    results.append(("PASS" if cond else "FAIL", name))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}")


def main() -> int:
    repo = SqliteRepository(conn_mod.load_config())
    from db import repository as repo_mod
    repo_mod._singleton = repo  # owner_kv 通过 get_repository 拿单例
    cur = auth.current_owner

    # 三处台账按 owner 隔离
    for owner, amount in (("alice", 111.0), ("bob", 222.0)):
        t = cur.set(owner)
        try:
            autotrade_config.save({"amount_per_stock": amount})
            autotrade.save_peaks({"600519": amount})
            autotrade.save_swap({"date": "2026-12-13", "owner": owner})
        finally:
            cur.reset(t)

    t = cur.set("alice")
    try:
        check("配置按 owner 隔离", autotrade_config.load()["amount_per_stock"] == 111.0)
        check("峰值按 owner 隔离", autotrade.load_peaks()["600519"] == 111.0)
        check("换仓按 owner 隔离", autotrade.load_swap()["owner"] == "alice")
    finally:
        cur.reset(t)

    t = cur.set("bob")
    try:
        check("bob 配置独立", autotrade_config.load()["amount_per_stock"] == 222.0)
        check("bob 峰值独立", autotrade.load_peaks()["600519"] == 222.0)
        check("bob 换仓独立", autotrade.load_swap()["owner"] == "bob")
    finally:
        cur.reset(t)

    # 删除只影响自己
    t = cur.set("alice")
    try:
        autotrade.clear_swap()
    finally:
        cur.reset(t)
    t = cur.set("bob")
    try:
        check("清理不串用户", autotrade.load_swap().get("owner") == "bob")
    finally:
        cur.reset(t)

    # 资产表隔离（阶段1 已验证，这里回归）
    for owner, code in (("alice", "600519"), ("bob", "000001")):
        t = cur.set(owner)
        try:
            repo.put_row("holdings", {"code": code},
                         {"code": code, "name": owner, "cost": 1.0, "quantity": 1})
        finally:
            cur.reset(t)
    t = cur.set("alice")
    try:
        rows = repo.list_rows("holdings")
        check("持仓按 owner 隔离", len(rows) == 1 and rows[0]["code"] == "600519")
    finally:
        cur.reset(t)

    failed = [n for s, n in results if s == "FAIL"]
    print(f"\n合计 {len(results)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
