"""擒龙三档 / 首板低吸（明日关注池）/ 盘中 5min 承接 / 分时 API。

全部只读 data/ 下落盘结果 + 进程内短 TTL 缓存；refresh / build 参数才触发
一次现场计算，失败一律不影响读已有结果。
"""
from __future__ import annotations

import re
from datetime import datetime

from fastapi import APIRouter, HTTPException

from data_paths import safe_slug
from api._common import _chart_data, _meta

router = APIRouter(prefix="/api", tags=["dragon"])


_INTRADAY: dict[str, tuple[float, dict]] = {}      # code:days → (抓取时间, 数据)


@router.get("/intraday/{code}")
def intraday_points(code: str, days: int = 1, date: str | None = None):
    """分时（价格 / 均价 / 分钟量）。

    两种用法：
      · 不传 date —— 当日分时，供 K 线图切换成"分时"视图；days=2..5 可取多日
      · 传 date=2026-11-04 —— 指定交易日的历史分时，供日K下方联动子图用
        （近 5 日用 1 分钟粒度，更早退到 5 分钟粒度，历史日结果落盘只算一次）

    当日数据 30 秒缓存（够看，又不至于被东财限流）；收盘后同一份数据整天有效。
    """
    import time as _t
    from datasource.evidence import trend_points, trend_on
    code = code.lower()
    key = f"{code}:{date}" if date else f"{code}:{days}"
    now = _t.time()
    hit = _INTRADAY.get(key)
    if hit and now - hit[0] < 30:
        return {"code": 0, "data": hit[1], "meta": _meta()}
    try:
        d = trend_on(code, date) if date else trend_points(code, days)
    except Exception as e:
        raise HTTPException(502, f"分时取数失败：{type(e).__name__}: {e}")
    if not d.get("points"):
        raise HTTPException(404, f"无 {code} 的分时数据（可能停牌或代码无效）")
    _INTRADAY[key] = (now, d)
    return {"code": 0, "data": d, "meta": _meta()}


@router.get("/dragon")
def dragon(date: str | None = None, refresh: int = 0):
    """擒龙三档视图：确认龙 / 退位龙 / 只观察 + 盘中晋级轨迹。

    只读 data/dragon/ 的落盘结果（由 dragon_daily / dragon_intraday 产出）。
    refresh=1 时触发一次盘中腾讯快照验证（零东财请求），便于手动刷新。
    date 不传取最近一期潜龙池。
    """
    from engines import dragon as dg
    if date:
        safe_slug(date, "日期")
    if refresh:
        try:
            dg.intraday_check("close", date or datetime.now().strftime("%Y-%m-%d"))
        except Exception:
            pass  # 手动刷新失败不影响读已有结果
    return {"code": 0, "data": dg.current(date), "meta": _meta()}


@router.get("/dragon/tomorrow")
def dragon_tomorrow(date: str | None = None, build: int = 0):
    """首板低吸 · 明日关注池：从当日涨停池筛首板、剔一字/秒板/ST/北交所。

    只读 watchlist-{date}.json（由盘后 job 生成），零网络。
    build=1 时现场从涨停池缓存派生一次（不额外请求东财，涨停池本身已缓存）。
    返回的是「视图」：items 只含手动剔除后还留着的票，另带 removed 供恢复。
    """
    import engine_watchlist as wl
    if date:
        safe_slug(date, "日期")
    else:
        # 不传日期 → 最近一个有内容的池子（周末不会落到空池上）
        date = wl.default_date()
    d = wl.view(date, build_pool=bool(build))
    return {"code": 0, "data": d, "meta": _meta()}


@router.post("/dragon/tomorrow/remove")
def dragon_tomorrow_remove(date: str | None = None, codes: str = "",
                           action: str = "remove"):
    """手动从关注池删票（或恢复）——只留符合自己规则的，减少无谓轮询与误盯。

    删掉的票不再进 judge_all / live_scan，也就是说：
      · 「刷新判定」不会再去拉它的东财 5min；
      · 盘中盯盘每 30 秒那一轮不会扫它、腾讯快照也不会带它。
    名单落在 watchlist-excl-{date}.json，被删的池子重建后依然保持删除，
    因此不用担心「重建关注池又把删掉的票拉回来」。

    action：remove（默认）/ restore / clear（把这一天删过的全恢复）。
    codes 逗号分隔；clear 时忽略 codes。
    """
    import engine_watchlist as wl
    if date:
        safe_slug(date, "日期")
    act = (action or "remove").strip().lower()
    if act not in ("remove", "restore", "clear"):
        raise HTTPException(400, f"action 只支持 remove / restore / clear：{action!r}")
    day = date or wl.default_date()
    if act == "clear":
        lst = wl.load_excluded(day)
        wl.set_excluded(day, lst, remove=False)
    else:
        lst = [c.strip().lower() for c in (codes or "").split(",") if c.strip()]
        if not lst:
            raise HTTPException(400, "codes 不能为空（多只用逗号分隔）")
        for c in lst:
            safe_slug(c, "股票代码")
        wl.set_excluded(day, lst, remove=(act == "remove"))
    return {"code": 0, "data": wl.view(day), "meta": _meta()}


@router.post("/dragon/tomorrow/stage")
def dragon_tomorrow_stage(date: str | None = None, codes: str = "", limit: int = 40):
    """给还没有阶段徽标的票补算日K（走图表缓存 → 会落盘），只为列表能显示 S1~S4。

    默认只补「缺的」，也可指定 codes 强制重算；limit 兜底防止一次抓太多（269 只那种
    异常池子会点到一半）——补不完就再点一次，已补的下次不再计入。
    """
    import engine_watchlist as wl
    if date:
        safe_slug(date, "日期")
    day = date or wl.default_date()
    want = [c.strip().lower() for c in (codes or "").split(",") if c.strip()]
    if not want:
        want = wl.stage_missing(day)
    lim = max(1, min(int(limit or 40), 120))
    todo, skipped = want[:lim], want[lim:]
    built, failed = [], []
    if todo:
        from concurrent.futures import ThreadPoolExecutor

        def _one(c):
            try:
                d = _chart_data(c)
                return c, bool(d and (d.get("last") or {}).get("stage"))
            except Exception:
                return c, False

        with ThreadPoolExecutor(max_workers=6) as ex:
            for c, ok in ex.map(_one, todo):
                (built if ok else failed).append(c)
        wl.drop_stage_cache(todo)
    return {"code": 0, "data": {**wl.view(day),
                                "stage_fill": {"asked": len(want), "built": len(built),
                                               "failed": failed, "skipped": len(skipped)}},
            "meta": _meta()}


@router.get("/dragon/tomorrow/dates")
def dragon_tomorrow_dates(limit: int = 20):
    """明日关注池可回溯日期列表。"""
    import engine_watchlist as wl
    return {"code": 0, "data": wl.latest(min(max(limit, 1), 60)), "meta": _meta()}


@router.get("/dragon/tomorrow/live")
def dragon_tomorrow_live(date: str | None = None, as_of: str | None = None):
    """盘中盯盘：给关注池跑当前时点判定，只回「可挂单 / 观察」，供前端自动轮询。

    与 /verdict 的区别：结果不落盘（盘中每 30 秒会把复盘缓存覆盖成中间态）。
    判定按 (T+1, 时点) 在内存缓存，10:00 后锁定时长 30 分钟、只刷现价，
    所以一次轮询通常只有 1 个腾讯快照请求（60 只/次），不会打东财 5min。
    """
    import engine_watchlist as wl
    if date:
        safe_slug(date, "日期")
    if as_of:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", (as_of or "").strip())
        if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
            raise HTTPException(400, f"时点不合法：{as_of!r}（应为 HH:MM，如 10:00）")
        as_of = f"{int(m.group(1)):02d}:{m.group(2)}"
    try:
        d = wl.live_scan(date, as_of)
    except Exception as e:
        raise HTTPException(502, f"盯盘扫描失败：{type(e).__name__}: {e}")
    return {"code": 0, "data": d, "meta": _meta()}


@router.post("/dragon/tomorrow/verdict")
def dragon_tomorrow_verdict(date: str | None = None, as_of: str = "10:00",
                            refresh: int = 1, codes: str | None = None):
    """批量给关注池里每只票打 T+1 的 10:00 承接标签（可挂单/追高/放弃…），落盘缓存。

    逐只跑东财 5min，并发 6；结果写回 watchlist-{date}.json 的 `verdicts`，
    列表接口之后零网络读取。codes 传逗号分隔的代码时只算这几只并 merge
    （前端按 50 只分批调用，池子 200+ 只时能边算边看进度）。
    T+1 还没到时不发请求，全部标 pending（等那天 10:00 后再点）。
    """
    import engine_watchlist as wl
    if date:
        safe_slug(date, "日期")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (as_of or "").strip())
    if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
        raise HTTPException(400, f"决策时点不合法：{as_of!r}（应为 HH:MM，如 10:00）")
    as_of = f"{int(m.group(1)):02d}:{m.group(2)}"
    code_list = [c.strip().lower() for c in (codes or "").split(",") if c.strip()]
    for c in code_list:
        safe_slug(c, "股票代码")
    try:
        d = wl.judge_all(date, as_of, bool(refresh), codes=code_list or None)
    except Exception as e:
        raise HTTPException(502, f"批量判定失败：{type(e).__name__}: {e}")
    return {"code": 0, "data": {"date": d.get("date"), "t1": d.get("t1"),
                               "verdicts": d.get("verdicts") or {},
                               "verdict_meta": d.get("verdict_meta") or {}},
            "meta": _meta()}


@router.get("/m5/{code}")
def m5_analyze(code: str, date: str | None = None, as_of: str | None = None):
    """首板低吸 · 盘中 5min 承接判定。

    取东财当日 5min K 线（30 秒缓存），算早盘涨幅/回撤/买盘量比，
    按 10:00 时点做「可挂单 / 放弃 / 追高别碰 / 观察」三色（实为四档）判定。
    as_of 可传 '09:35'/'10:30'/'15:00' 切换决策时点；默认 10:00。
    date 不传取当日；传历史日走 5min 缓存（10 分钟进程内）。
    """
    from engine_m5 import analyze
    code = code.lower()
    if date:
        safe_slug(date, "日期")
    if as_of:
        # as_of 只参与逻辑比较、不拼路径，不能用 safe_slug（'10:00' 的冒号会被挡成 400）。
        # 这里按 HH:MM 校验并归一化，避免 '9:5' 这种形态和 K 线时间串比不出结果。
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", as_of.strip())
        if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
            raise HTTPException(400, f"决策时点不合法：{as_of!r}（应为 HH:MM，如 10:00）")
        as_of = f"{int(m.group(1)):02d}:{m.group(2)}"
    try:
        d = analyze(code, date, as_of)
    except Exception as e:
        raise HTTPException(502, f"5min 承接判定失败：{type(e).__name__}: {e}")
    return {"code": 0, "data": d, "meta": _meta()}


@router.get("/dragon/dates")
def dragon_dates(limit: int = 20):
    """擒龙可回溯日期列表（含已验证 + 最新待验证池），零网络只读落盘。"""
    from engines import dragon as dg
    return {"code": 0, "data": dg.history_dates(min(max(limit, 1), 60)), "meta": _meta()}


@router.get("/dragon/evolution")
def dragon_evolution(days: int = 10):
    """龙头接力矩阵 + 每日交接摘要，跨日聚合已有 verdict，零网络。"""
    from engines import dragon as dg
    return {"code": 0, "data": dg.evolution(min(max(days, 2), 30)), "meta": _meta()}


@router.post("/dragon/run")
def dragon_run(mode: str = "daily", date: str | None = None, slot: str = "close"):
    """手动触发擒龙任务（盘后建池 / 盘中验证），返回子进程日志。"""
    from scheduler import handlers
    ctx = {"dry_run": False, "trade_date": date}
    params = {"mode": mode, "slot": slot}
    return {"code": 0, "data": handlers.h_dragon(params, ctx), "meta": _meta()}
