"""跨域共享的快照路径常量与底层计算工具（本模块不含任何路由）。

main.py 拆分出来的公共层，只放各业务域端点真正依赖的东西：
  · 快照目录常量（SNAP / CHARTS / MEMBERS）与 _load() / _meta() 这类读快照工具
  · 自选 / 持仓 / K 线现场计算链（_chart_data / _holding_row / _holdings_view /
    _build_chart / 换手率自愈 …）以及成分股下钻用到的 _load_members 等

之所以集中在 _common 而不是让各域模块回头 import main：main 在文件末尾才挂
router，api 模块在导入期 import main 会直接构成循环导入。
"""
from __future__ import annotations

import json
import os
import time as _time
from datetime import datetime
from typing import Any

import ops_config
import store
import tracking

from data_paths import DATA_DIR, safe_slug

from datasource.tencent import TencentSource          # noqa: E402
from engines.stage import compute_series, STAGE_NAME    # noqa: E402
from engines.pivot import scan                         # noqa: E402
from engines.chart import chart_payload, fq_break_date  # noqa: E402

# 本文件在 backend/api/ 下，所以 backend/ 目录要多退一层
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SNAP = os.path.join(DATA_DIR, "snapshot")
CHARTS = os.path.join(SNAP, "charts")
MEMBERS = os.path.join(SNAP, "members")


# 进程启动时刻。用来和磁盘上 .py 的 mtime 对比，判断「改了代码但没重启」。
# 只算后端 .py：前端 index.html 每次请求都从磁盘读，改完刷页面就生效，不必重启。
BOOT_TS = _time.time()
CODE_FILES = ("main.py", "data_paths.py", "pnl.py", "stops.py", "store.py",
              "datasource/sectorflow.py", "jobs/eod.py",
              "storage_runtime.py", "db/bridge.py", "db/repository.py")


def _code_state() -> dict:
    """磁盘代码相对当前进程的新鲜度。

    这个检查的价值在于：「修复没生效」在接口层面看不出来——老进程照样返回
    200，只是行为和改之前一样。把 boot_at / code_at 一起暴露，就能一眼分辨
    是代码写错了还是进程没换。
    """
    newest, newest_name = 0.0, ""
    for rel in CODE_FILES:
        p = os.path.join(HERE, *rel.split("/"))
        try:
            m = os.path.getmtime(p)
        except OSError:
            continue
        if m > newest:
            newest, newest_name = m, rel

    def _fmt(t: float) -> str:
        return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S") if t else ""

    return {
        # 与 ops_config 的快照共用同一个进程级时间戳，前端来源校验才不会误报
        "boot_at": ops_config.BOOT_STAMP,
        "code_at": _fmt(newest),
        "code_file": newest_name,
        # 留 2 秒余量，避开启动瞬间写文件造成的误判
        "stale": bool(newest > BOOT_TS + 2),
    }


def _load(name: str) -> Any:
    p = os.path.join(SNAP, name)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _meta() -> dict:
    m = _load("market.json") or {}
    return {
        "data_date": m.get("date"),
        "generated_at": m.get("generated_at"),
        "coverage": m.get("coverage", {}),
        "engine": {
            "stage": "温斯坦日线 9 细分态判定树（MA250 / 年线5周斜率±0.3% / RS60 / 均线排列）",
            "pivot": "利弗莫尔 前60日最高收盘关键点，量≥1.3×50日均量，止损=关键点−1.5×ATR20，100分质量分",
            "confirm": "徽标口径=连续3个交易日同态确认；底层 stage_states 保留逐日原值",
        },
    }


def _focus_pool() -> dict:
    """全市场关注池（jobs/build_focus_pool.py 每日盘后产出）。

    旧版关注页读 signals.json —— 那是 data/raw/klines.json 里 62 只历史股票
    跑出来的事件流，池子自指闭环、不会新增股票。现在统一走 focus_pool.json
    （东财 BK 全量成分股去重 5109 只 → 按阶段/档位/质量分筛出几十只）。
    新文件缺失时才回退旧文件，保证汇总任务失败时页面不会白屏。
    """
    d = _load("focus_pool.json")
    if isinstance(d, dict) and d.get("items"):
        return d
    return {"meta": {"source": "legacy_signals", "picked": None},
            "items": _load("signals.json") or []}


from datasource.tencent import TencentSource          # noqa: E402
from engines.stage import compute_series, STAGE_NAME    # noqa: E402
from engines.pivot import scan                         # noqa: E402
from engines.chart import chart_payload, fq_break_date  # noqa: E402

_SRC: TencentSource | None = None
_BENCH: dict[str, float] | None = None
_BENCH_DATE: str | None = None
_MEMBER_NAMES: dict[str, str] | None = None
_STOCK_NAMES: dict[str, str] | None = None


def _src() -> TencentSource:
    global _SRC
    if _SRC is None:
        _SRC = TencentSource()
    return _SRC


def _bench() -> dict[str, float]:
    """沪深300 收盘序列（按日期缓存，避免每次请求都去抓）"""
    global _BENCH, _BENCH_DATE
    today = __import__("time").strftime("%Y-%m-%d")
    if _BENCH is not None and _BENCH_DATE == today:
        return _BENCH
    rows = _src().fetch_kline(["sh000300"], limit=420).get("sh000300") or []
    _BENCH = {r["date"]: r["close"] for r in rows}
    _BENCH_DATE = today
    return _BENCH


def _all_stock_names() -> dict[str, str]:
    """全 A 股「代码→名称」表（tools/build_stock_names.py 生成），首次加载后常驻内存。"""
    global _STOCK_NAMES
    if _STOCK_NAMES is None:
        d = _load("stock_names.json") or {}
        _STOCK_NAMES = {r["code"]: r.get("name") or r["code"]
                        for r in (d.get("items") or []) if r.get("code")}
    return _STOCK_NAMES


def _name_of(code: str) -> str:
    for fn in ("watchlist.json", "holdings.json"):
        for r in (_load(fn) or []):
            if r.get("code") == code:
                return r.get("name") or code
    # 异动页下钻 / 全局搜索点进来的成分股往往不在自选与持仓快照里，
    # 以前会退化成代码显示；这里用全市场名称表兜底。
    return _all_stock_names().get(code) or code


def _resolve_name(code: str) -> str | None:
    """代码 → 中文名：先查自选/持仓快照，再查成分股索引，最后问行情接口"""
    n = _name_of(code)
    if n and n != code:
        return n
    n = _find_member_name(code)
    if n:
        return n
    try:
        q = _src().quotes([code])
        if q and q.get(code, {}).get("name"):
            return q[code]["name"]
    except Exception:
        pass
    return None


def _chart_data(code: str, refresh: bool = False) -> dict | None:
    """读图表缓存；缓存落后于最新交易日或缺失时现场重算"""
    try:
        safe_slug(code, "股票代码")     # 拒绝 ..、斜杠等路径穿越输入
    except ValueError:
        return None
    p = os.path.join(CHARTS, f"{safe_slug(code)}.json")
    if os.path.exists(p) and not refresh:
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = None
        if d:
            market_date = (_load("market.json") or {}).get("date")
            fresh = not market_date or (d.get("dates") and d["dates"][-1] >= market_date)
            if fresh:
                # 复权基准校验：除权后上游 qfq 会整体重算历史价，
                # 若缓存只在尾部追加新 bar，就会留下「断崖式割裂」。
                # 断层的缓存即使日期最新也不可用，强制现场全量重建。
                if not str(code).lower().startswith("pt") and fq_break_date(
                        d.get("dates"), d.get("bars"), code=code):
                    d = None
                else:
                    # 老缓存没有 turnover 字段时补一次（补到即写回，下次不再请求）
                    if not str(code).lower().startswith("pt"):
                        _ensure_turnover(code, d)
                    return d
    return _build_chart(code)


def _holding_row(item: dict, track_idx: dict | None = None) -> dict:
    """清单条目 + 图表缓存 → 前端要的持仓行"""
    code = item["code"]
    name = item.get("name") or ""
    cost, qty = item.get("cost"), item.get("quantity")
    row = dict(code=code, name=name or code, cost=cost, quantity=qty,
               added_at=item.get("added_at"), note=item.get("note"),
               group=item.get("group"),   # 分组：空 = 未分组，统计时统一落「未分组」
               as_of=None,          # 该股行情所属交易日，由下方 K 线缓存回填
               price=None, chg=None, sub=None, stage=None, stage_name=None,
               sub_confirmed=None, dist52=None, rs60=None, pivot=None, stop=None,
               last_signal=None, has_chart=False, pnl=None, market_value=None,
               tracking=(track_idx or {}).get(code))
    ch = _chart_data(code)
    sector, sub_sector = tracking.sector_of(code)
    row["sector"] = sector
    if not ch:
        return row
    l = ch["last"]
    bars = ch.get("bars") or []
    prev = bars[-2][1] if len(bars) >= 2 else None
    sig = (ch.get("signals") or [None])[-1]
    pivots = ch.get("pivots") or []
    row.update(
        name=(name if name and name != code else (ch.get("name") or code)),
        as_of=(ch.get("dates") or [None])[-1],   # 这根 K 线的交易日，盈亏基准日用它
        price=l["close"],
        chg=(round((l["close"] / prev - 1) * 100, 2) if prev else None),
        sub=l["sub"], stage=l["stage"], stage_name=STAGE_NAME.get(l["stage"]),
        sub_confirmed=l["confirmed"], dist52=l["dist52"], rs60=l["rs60"],
        pivot=(pivots[-1]["price"] if pivots else None),
        stop=(sig.get("stop") if sig else None),
        last_signal=sig, has_chart=True,
        pnl=(round((l["close"] / cost - 1) * 100, 2) if cost else None),
        market_value=(round(l["close"] * qty, 2) if qty else None),
    )
    return row


def _holdings_view() -> list[dict]:
    """整个持仓列表的视图，保持用户在清单里的顺序"""
    try:
        tracking._reindex()   # 自动化任务直接写盘不触发索引，这里每次刷新保证期数/判定同步
    except Exception:
        pass
    idx = tracking.list_all()
    rows = [_holding_row(item, idx) for item in store.load()]
    # ---- 动态止损合并（每日收盘重算；数据过期时懒更新）----
    try:
        import stops as stops_mod
        # 最新交易日：取持仓K线缓存里最大的末根日期
        td = None
        for r in rows:
            ch = _chart_data(r["code"])
            if ch and ch.get("dates"):
                d = ch["dates"][-1]
                if d and (td is None or d > td):
                    td = d
        sd = stops_mod.load(current_trade_date=td)
        for r in rows:
            item = sd.get("items", {}).get(r["code"])
            if item:
                r["stop_dyn"] = item
                r["stop_history"] = (sd.get("history") or {}).get(r["code"]) or []
    except Exception as e:
        print(f"[holdings] 止损合并失败：{type(e).__name__}: {e}")
    return rows


def _attach_turnover(code: str, bars: list[dict]) -> None:
    """给现场抓来的日 K 补换手率；失败静默，绝不影响出图。"""
    try:
        from jobs.backfill_turnover import fill_bars
        fill_bars(code, bars)
    except Exception:
        pass


_TURNOVER_TRY: dict[str, float] = {}       # code → 上次尝试时间戳（失败也记，防反复撞东财）
_TURNOVER_COOLDOWN = 600                   # 秒


def _write_chart(code: str, d: dict) -> None:
    """原子写回图表缓存（失败静默：缓存写不进去不该影响这次出图）。"""
    try:
        os.makedirs(CHARTS, exist_ok=True)
        p = os.path.join(CHARTS, f"{safe_slug(code)}.json")
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, p)
    except Exception as e:
        print(f"[chart] {code} 缓存写回失败：{type(e).__name__}: {e}")


def _has_turnover(d: dict) -> bool:
    """缓存里的换手率是否可用：长度对齐 + 最近 5 根有值。"""
    dates = d.get("dates") or []
    tr = d.get("turnover") or []
    if not dates or len(tr) != len(dates):
        return False
    return any(x is not None for x in tr[-5:])


def _ensure_turnover(code: str, d: dict) -> None:
    """缓存 payload 缺换手率时自愈一次，补到就写回缓存。

    turnover 字段是后加的，早期生成的 charts/*.json 没有这一项，
    前端 tooltip 于是整块不显示「换手」。这里按 dates/bars 反解出日 K，
    交给 backfill_turnover.fill_bars 取东财 f61（只填空缺），成功后
    补进 payload 并原子写回缓存，下次直接命中，不再请求。

    失败静默且带 10 分钟冷却：换手率是增强项，绝不能拖慢或打断出图；
    指数/板块（pt、sh000、sz399）由 fill_bars 内部直接跳过。
    """
    if _has_turnover(d):
        return
    now = _time.time()
    if now - _TURNOVER_TRY.get(code, 0) < _TURNOVER_COOLDOWN:
        return
    _TURNOVER_TRY[code] = now
    dates = d.get("dates") or []
    bars = d.get("bars") or []
    vols = d.get("volumes") or []
    old = d.get("turnover") or []
    rows = []
    for i, dt in enumerate(dates):
        if i >= len(bars):
            break
        b = bars[i]
        if not isinstance(b, (list, tuple)) or len(b) < 4:
            continue
        rows.append({"date": dt, "open": b[0], "close": b[1], "low": b[2], "high": b[3],
                     "volume": vols[i] if i < len(vols) else 0,
                     "turnover": old[i] if i < len(old) else None})
    if not rows:
        return
    try:
        from jobs.backfill_turnover import fill_bars
        added = fill_bars(code, rows, days=max(260, len(rows)))
    except Exception:
        return
    if not added:
        return
    m = {r["date"]: r.get("turnover") for r in rows}
    d["turnover"] = [m.get(dt) if m.get(dt) is not None
                     else (old[i] if i < len(old) else None)
                     for i, dt in enumerate(dates)]
    _write_chart(code, d)
    print(f"[chart] {code} 补换手率 {added} 根")


def _build_chart(code: str) -> dict | None:
    """现场抓 K 线 → 补换手率 → 算阶段 → 产出图表 payload，并写缓存"""
    try:
        safe_slug(code, "股票代码")     # 写缓存文件名同样要过穿越校验
        from datasource.base import clean_qfq_bars
        bars, qsrc = clean_qfq_bars(code, 420, _src().fetch_kline, verbose=True)
        if not bars or qsrc == "unclean":
            return None
        _attach_turnover(code, bars)
        rows = bars
        bench = _bench()
        series = compute_series(rows, bench, keep=len(rows))
        if not series:
            return None
        pivots, sigs = scan(rows, series)
        name = _name_of(code)
        if name == code:
            # 从成分股快照里补名字（一次扫描所有行业索引太重，只查已缓存的行业文件）
            name = _find_member_name(code) or code
        d = chart_payload(code, name, rows, series, pivots, sigs)
        _write_chart(code, d)
        return d
    except Exception as e:  # 网络异常不应该把整个接口打成 500
        print(f"[chart] {code} 现场生成失败：{e}")
        return None


def _find_member_name(code: str) -> str | None:
    """在已生成的成分股快照里查中文名（首次调用建一次全局索引，之后 O(1)）"""
    global _MEMBER_NAMES
    if _MEMBER_NAMES is None:
        _MEMBER_NAMES = {}
        if os.path.isdir(MEMBERS):
            for fn in os.listdir(MEMBERS):
                if not fn.endswith(".json") or fn.startswith("_"):
                    continue
                try:
                    with open(os.path.join(MEMBERS, fn), encoding="utf-8") as f:
                        d = json.load(f)
                except Exception:
                    continue
                for m in d.get("members", []):
                    if m.get("code"):
                        _MEMBER_NAMES.setdefault(m["code"], m.get("name"))
    return _MEMBER_NAMES.get(code)


def _load_members(code: str) -> dict | None:
    try:
        safe_slug(code, "板块代码")
    except ValueError:
        return None
    p = os.path.join(MEMBERS, f"{code}.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _build_members(code: str) -> dict | None:
    """该行业还没有快照时现场生成（约 2 秒：取成分股 + 并发抓 K 线 + 算阶段）"""
    try:
        safe_slug(code, "板块代码")
    except ValueError:
        return None
    sectors = {s["code"]: s for s in (_load("sectors.json") or [])}
    meta = sectors.get(code)
    if not meta:
        return None
    try:
        from jobs.fetch_members import build_sector
        return build_sector(code, meta, _src(), _bench())
    except Exception as e:
        print(f"[members] {code} 现场生成失败：{e}")
        return None


def _live_calibrate_members(data: dict) -> dict:
    """成分股价格类字段用实时快照校准（阶段/RS60 等指标口径仍为快照 as_of 日）。

    成员快照是每天一次的全量计算（约 6 分钟），盘中不会重跑；但现价/涨跌/
    距52周高可以直接从实时快照覆盖，成本是每 60 只一次请求。
    """
    rows = data.get("members") or []
    if not rows:
        return data
    try:
        snaps = _src().snapshots([r.get("code") for r in rows])
    except Exception as e:
        print(f"[members] 实时校准失败：{e}")
        return data
    n = 0
    qdate = None
    for r in rows:
        q = snaps.get(r.get("code"))
        if not q or q.get("price") is None:
            continue
        r["price"] = r["close"] = q["price"]
        r["chg"] = q.get("chg")
        h52 = q.get("high52")
        if h52:
            try:
                r["dist52"] = round((q["price"] / h52 - 1) * 100, 1)
            except Exception:
                pass
        if q.get("quote_date"):
            qdate = q["quote_date"]
        n += 1
    if n:
        data = dict(data, live_as_of=datetime.now().strftime("%Y-%m-%d %H:%M"),
                    live_quote_date=qdate, live_calibrated=n)
    return data
