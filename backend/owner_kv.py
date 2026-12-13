"""用户私有小台账的统一存取：DB 模式走 repository（自动带请求 owner），files 模式走文件。

为什么要有这一层：autotrade_config / autotrade_peaks / autotrade_swap / holding_notes
原本是 portfolio/ 下的独立 JSON，多用户会互相覆盖。统一成 namespace → payload 的 KV，
DB 档下 owner 由 repository 的请求级注入提供，天然隔离；文件档保持原路径不变，
影子期/未切 db 的部署行为完全不受影响。

用法：
    from owner_kv import kv_get, kv_set, kv_delete
    cfg = kv_get("autotrade_config", default_dict)   # 无记录返回 default 的浅拷贝
    kv_set("autotrade_config", cfg)
    kv_delete("autotrade_swap")

python 侧不缓存：每次读都落存储，避免多用户/多进程下读到过期值。
"""
from __future__ import annotations

import copy
import os
from typing import Any

from data_paths import DATA_DIR

DIR = os.path.join(DATA_DIR, "portfolio")


def _db_mode() -> bool:
    return (os.environ.get("STORAGE_READ") or "files").strip().lower() == "db"


def _path(namespace: str) -> str:
    # 文件名沿用旧台账名，files 档零迁移；新 namespace 直接按名生成。
    legacy = {
        "autotrade_config": "autotrade.json",
        "autotrade_peaks": "autotrade_peaks.json",
        "autotrade_swap": "autotrade_swap.json",
        "holding_notes": "holding_notes.json",
    }
    return os.path.join(DIR, legacy.get(namespace, namespace + ".json"))


def _repo():
    from db.repository import get_repository
    return get_repository()


def kv_get(namespace: str, default: Any) -> Any:
    if _db_mode():
        row = _repo().get_row("owner_kv", {"namespace": namespace})
        return copy.deepcopy(row) if isinstance(row, dict) else copy.deepcopy(default)
    p = _path(namespace)
    if not os.path.exists(p):
        return copy.deepcopy(default)
    try:
        import json
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else copy.deepcopy(default)
    except Exception:
        return copy.deepcopy(default)


def kv_set(namespace: str, payload: Any) -> None:
    if not isinstance(payload, dict):
        raise TypeError("owner_kv 的 payload 必须是 dict")
    if _db_mode():
        _repo().put_row("owner_kv", {"namespace": namespace}, payload)
        return
    import json
    os.makedirs(DIR, exist_ok=True)
    tmp = _path(namespace) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _path(namespace))


def kv_delete(namespace: str) -> bool:
    if _db_mode():
        return bool(_repo().delete_row("owner_kv", {"namespace": namespace}))
    p = _path(namespace)
    if os.path.exists(p):
        os.remove(p)
        return True
    return False


__all__ = ["kv_get", "kv_set", "kv_delete"]
