"""engines/ 核心算法回归测试（黄金样本 + 性质断言，零第三方依赖）。

运行方式（仓库根目录，任选其一）：
    python tests/test_engines_golden.py     # 直接跑，全过打印 OK
    python -m pytest tests/                 # 装了 pytest 也可以

设计说明：
  * 黄金样本 tests/golden/engines_golden.json 由 tests/make_golden.py 从**当前实现**
    生成并冻结。引擎改动后本测试失败 = 你先看到行为变化，diff 黄金文件确认后
    重跑 make_golden.py 刷新——这是回归网，不是对错裁判。
  * 性质断言（趋势→阶段方向、确定性、枚举合法性）才是「必须永远成立」的部分，
    它们不依赖黄金文件，引擎重构也不会误伤。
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

from engines import livermore_key as lk      # noqa: E402
from engines import stage as st              # noqa: E402

GOLDEN_PATH = os.path.join(HERE, "golden", "engines_golden.json")
N = 420


def _d(i: int) -> str:
    return (date(2024, 1, 1) + timedelta(days=i)).isoformat()


def _rows(close_fn):
    rows = []
    for i in range(N):
        c = close_fn(i)
        rows.append(dict(date=_d(i), open=c, high=c * 1.01, low=c * 0.99,
                         close=c, volume=1_000_000 + i * 1000, amount=c * 1_000_000))
    return rows


# 与 make_golden.py 完全一致的合成行情（改这里必须同步改 make_golden.py）
SERIES = {
    "up":   lambda i: 10 * (1.003 ** i) + 0.5 * math.sin(i / 10),
    "down": lambda i: 30 * (0.997 ** i) + 0.2 * math.sin(i / 10),
    "flat": lambda i: 20 + 0.3 * math.sin(i / 7),
    # 三角波锯齿：±15% 摆动（周期 50 日）叠加 +0.8%/日 缓慢上行
    "saw":  lambda i: 10 * (1.008 ** i) * (1 + 0.15 * (
        lambda x: -1 + 2 * x / 25 if x < 25 else 1 - 2 * (x - 25) / 25)(i % 50)),
}


def _golden():
    with open(GOLDEN_PATH, encoding="utf-8") as f:
        return json.load(f)


def _bench():
    bench_rows = _rows(SERIES["up"])
    return {r["date"]: r["close"] for r in bench_rows}


# ---------------------------------------------------------------- 黄金样本
def test_stage_golden():
    g = _golden()["stage"]
    bench = _bench()
    for name, expect in g.items():
        series = st.compute_series(_rows(SERIES[name]), bench)
        assert len(series) == expect["days"], f"{name}: 输出天数变化 {expect['days']} -> {len(series)}"
        assert series[-1] == expect["last"], f"{name}: 末日指标变化（见黄金文件 diff）"
        assert [d["sub"] for d in series[-10:]] == expect["last10_subs"], \
            f"{name}: 末 10 日状态序列变化"


def test_livermore_golden():
    g = _golden()["livermore"]
    saw = _rows(SERIES["saw"])
    swings = lk.zigzag(saw)
    records, state = lk.build_records(saw, swings, mode="pos")
    assert len(swings) == g["swing_count"], "ZigZag 摆动点数量变化"
    head = [{k: (round(v, 6) if k == "price" else v) for k, v in s.items()} for s in swings[:6]]
    assert head == g["swings_head"], "ZigZag 前 6 个摆动点变化"
    assert state["col"] == g["last_col_pos"], "当前列变化"
    assert len(records) == g["record_count"], "记录条数变化"
    for mode, expect in g["modes"].items():
        got = lk.summary(lk.analyze(saw, mode=mode)["state"])
        assert got == expect, f"mode={mode} summary 变化"


# ---------------------------------------------------------------- 性质断言
def test_stage_direction_properties():
    """趋势方向 → 阶段大类，必须永远成立（不依赖黄金文件）。"""
    bench = _bench()
    up = st.compute_series(_rows(SERIES["up"]), bench)
    down = st.compute_series(_rows(SERIES["down"]), bench)
    # 末 60 日多数交易日：强升在 S2、强降在 S4。
    # 横盘不设方向断言：±1.5% 的正弦摆动本身就会按判定树触发 S2突破/S3 分支，
    # 那是算法的正确行为而非缺陷，横盘的逐日结果由黄金样本冻结。
    tail = 60
    up_stage = [d["stage"] for d in up[-tail:]]
    down_stage = [d["stage"] for d in down[-tail:]]
    assert up_stage.count(2) / tail > 0.9, "强上升序列末段应绝大多数日子为 S2"
    assert down_stage.count(4) / tail > 0.9, "强下降序列末段应绝大多数日子为 S4"


def test_stage_determinism_and_shape():
    bench = _bench()
    rows = _rows(SERIES["up"])
    a = st.compute_series(rows, bench)
    b = st.compute_series(list(rows), dict(bench))  # 换副本，验证无隐藏状态
    assert a == b, "同一输入两次计算结果必须一致（无隐藏可变状态）"
    for d in a:
        assert d["sub"] in st.SUB_TO_STAGE, f"未知细分态 {d['sub']}"
        assert d["stage"] == st.SUB_TO_STAGE[d["sub"]]
        assert d["ma250"] > 0 and d["close"] > 0


def test_transitions_and_confirmed():
    bench = _bench()
    series = st.compute_series(_rows(SERIES["saw"]), bench)
    trans = st.extract_transitions(series)
    assert trans, "锯齿序列应产生阶段切换"
    for t in trans:
        assert t["frm"] is None or t["frm"] in st.SUB_TO_STAGE
        assert t["to"] in st.SUB_TO_STAGE
    # min_hold=3 的确认口径切换数不多于原始口径
    assert len(st.extract_transitions(series, min_hold=3)) <= len(trans)
    # confirmed_sub：末 n 日同状态则返回当前态
    assert st.confirmed_sub(series, n=3) in st.SUB_TO_STAGE
    assert st.confirmed_sub([], n=3) is None


def test_livermore_properties():
    saw = _rows(SERIES["saw"])
    swings = lk.zigzag(saw)
    assert len(swings) >= 4, "锯齿行情应提取出足够摆动点"
    kinds = [s["kind"] for s in swings]
    for i in range(1, len(kinds)):
        assert kinds[i] != kinds[i - 1], "摆动点 H/L 必须交替"
    for mode in lk.MODES:
        records, state = lk.build_records(saw, lk.zigzag(saw), mode=mode)
        assert state["col"] in lk.ALL_COLS, f"当前列必须是合法枚举: {state['col']}"
        assert state["trend"] in ("up", "down", None)
        assert sum(state["counts"].values()) == len(records)
    # 短序列（不足 ATR 窗口）安全返回空，不抛异常
    assert lk.zigzag(saw[:10]) == []


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())