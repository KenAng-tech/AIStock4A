"""存量数据归属迁移：把 owner='default' 的资产与小台账整体归到 admin。

背景：阶段 1/2 前所有数据都在 owner='default' 下（DB 档）或 portfolio/*.json（文件档）。
多用户上线后超管 admin 的数据 owner 就是 'default'（见 users 表），所以**不需要搬迁
数据本身**，只需保证：
  1) 小台账（autotrade 配置/峰值/换仓/持仓备注）从文件 Import 进 owner_kv；
  2) 资产表（holdings/pnl/...）的 default owner 行保持不动，天然归 admin；
  3) 打印清点与潜在冲突，不做破坏性操作。

跑法（DB 档、幂等）：
    cd backend && python ../tools/migrate_owner_data.py            # 预演
    cd backend && python ../tools/migrate_owner_data.py --apply     # 落库
    cd backend && python ../tools/migrate_owner_data.py --apply --owner admin
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

import data_paths  # noqa: E402
from data_paths import DATA_DIR  # noqa: E402

DIR = os.path.join(DATA_DIR, "portfolio")
LEGACY = {
    "autotrade_config": "autotrade.json",
    "autotrade_peaks": "autotrade_peaks.json",
    "autotrade_swap": "autotrade_swap.json",
    "holding_notes": "holding_notes.json",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="不指定则只预演")
    ap.add_argument("--owner", default="default", help="目标 owner（默认 default=admin 的数据归属）")
    args = ap.parse_args()

    from db import conn as conn_mod
    from db.repository import SqliteRepository, get_repository
    from auth import current_owner

    cfg = conn_mod.load_config()
    if cfg.backend != "sqlite":
        print("仅支持 SQLite 档")
        return 2
    repo = SqliteRepository(cfg) if args.apply else get_repository(cfg)
    print(f"[migrate] owner={args.owner} apply={args.apply} db={cfg.path}")

    tok = current_owner.set(args.owner)
    try:
        total, moved = 0, 0
        for ns, filename in LEGACY.items():
            p = os.path.join(DIR, filename)
            total += 1
            if not os.path.isfile(p):
                print(f"  - {ns}: 无文件，跳过")
                continue
            try:
                with open(p, encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception as e:
                print(f"  - {ns}: 读取失败 {type(e).__name__}，跳过")
                continue
            if not isinstance(payload, dict):
                print(f"  - {ns}: 非 dict，跳过")
                continue
            exists = repo.get_row("owner_kv", {"namespace": ns})
            if exists is not None:
                print(f"  - {ns}: 库中已有记录，保留库内版本（不覆盖）")
                continue
            print(f"  + {ns}: {len(payload)} 键 → owner_kv")
            if args.apply:
                repo.put_row("owner_kv", {"namespace": ns}, payload)
                moved += 1

        print(f"[migrate] 完成：扫描 {total}，迁入 {moved}"
              + ("（预演，未落库）" if not args.apply else ""))
        return 0
    finally:
        current_owner.reset(tok)


if __name__ == "__main__":
    raise SystemExit(main())
