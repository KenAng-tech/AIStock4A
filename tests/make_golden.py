"""生成/刷新引擎黄金样本（开发工具，不在测试链路里自动跑）。

用法（仓库根目录）：
    python tests/make_golden.py            # 重新生成 tests/golden/engines_golden.json
生成后人工 diff 再提交——黄金样本的意义就是「改动引擎时先看这里变了什么」。

合成行情全部由确定性公式生成（无随机数），保证任何机器上结果一致：
    up    强上升（斜率 +0.3%/日 + 小幅正弦摆动）
    down  强下降（-0.3%/日）
    flat  横盘（正弦震荡，无趋势）
    saw   锯齿（涨 30 日 +20% / 跌 20 日 -12% 循环），供 ZigZag/六档记录用
"""
from __future__ import annotations

import json
import math
import os
import sys
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.join(os.path.dirname(HERE), "backend")
sys.path.insert(0, BACKEND)

from engines import stage as stage_engine          # noqa: E402
from engines import livermore_key as lk            # noqa: E402

N = 420  # > 250(MA250) + 60(回看窗口)，保证判定树各分支都有足够样本


def _d(i: int) -> str:
    return (date(2024, 1, 1) + timedelta(days=i)).isoformat()


def _rows(close_fn):
    rows = []
    for i in range(N):
        c = close_fn(i)
        rows.append(dict(date=_d(i), open=c, high=c * 1.01, low=c * 0.99,
                         close=c, volume=1_000_000 + i * 1000, amount=c * 1_000_000))
    return rows


SERIES = {
    # 收盘价 = 基准 × 增长因子 + 摆动项（让 MA 之间产生真实间距）
    "up":   lambda i: 10 * (1.003 ** i) + 0.5 * math.sin(i / 10),
    "down": lambda i: 30 * (0.997 ** i) + 0.2 * math.sin(i / 10),
    "flat": lambda i: 20 + 0.3 * math.sin(i / 7),
    # 三角波锯齿：±15% 摆动（周期 50 日）叠加 +0.8%/日 缓慢上行
    "saw":  lambda i: 10 * (1.008 ** i) * (1 + 0.15 * (
        lambda x: -1 + 2 * x / 25 if x < 25 else 1 - 2 * (x - 25) / 25)(i % 50)),
}


def main() -> None:
    golden = {"meta": {"n": N, "note": "由 tests/make_golden.py 生成，勿手改"}}
    bench_rows = _rows(SERIES["up"])
    bench = {r["date"]: r["close"] for r in bench_rows}

    stage_part = {}
    for name, fn in SERIES.items():
        rows = _rows(fn)
        series = stage_engine.compute_series(rows, bench)
        stage_part[name] = {
            "days": len(series),
            "last": series[-1],
            "last10_subs": [d["sub"] for d in series[-10:]],
        }
    golden["stage"] = stage_part

    saw_rows = _rows(SERIES["saw"])
    swings = lk.zigzag(saw_rows)
    records_pos, state_pos = lk.build_records(saw_rows, swings, mode="pos")
    golden["livermore"] = {
        "swing_count": len(swings),
        "swings_head": [{k: (round(v, 6) if k == "price" else v) for k, v in s.items()}
                        for s in swings[:6]],
        "last_col_pos": state_pos["col"],
        "record_count": len(records_pos),
        "modes": {},
    }
    for mode in lk.MODES:
        analysis = lk.analyze(saw_rows, mode=mode)
        golden["livermore"]["modes"][mode] = lk.summary(analysis["state"])

    out = os.path.join(HERE, "golden", "engines_golden.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(golden, f, ensure_ascii=False, indent=2)
    print(f"written: {out}")


if __name__ == "__main__":
    main()