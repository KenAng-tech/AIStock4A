"""行情域 API：健康检查 / 搜索 / 全市场·行业·阶段迁移 / 信号 / 提醒 / 界面风格 /
上游连通性 / 板块资金流 / 国家队 ETF。

快照类只读接口统一走 _common._load() 读 jobs/build_snapshot.py 的产物，
资金流类接口自带进程内短 TTL 缓存（原 main.py 里的模块级字典照搬）。
"""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from api._common import SNAP, _code_state, _focus_pool, _load, _meta

router = APIRouter(prefix="/api", tags=["market"])


@router.get("/health")
def health():
    return {"code": 0, "data": {"ok": True, "snapshot": os.path.exists(SNAP), **_code_state()}}


@router.get("/search")
def search(q: str = "", limit: int = 24):
    """全平台搜索：股票代码 / 名称 + 申万二级行业代码 / 名称。

    结果带 tags（持仓 / 自选 / 异动 / 信号 / 档案 / K线），前端据此决定
    点击后跳到哪个模块定位。索引纯本地（行业 124 + 全 A 股约 5800 只），
    进程内缓存 5 分钟，不联网、不依赖连接器。
    """
    import search_index
    limit = max(1, min(limit, 60))
    return {"code": 0, "data": search_index.search(q, limit), "meta": _meta()}


@router.get("/market")
def market():
    data = _load("market.json")
    if not data:
        raise HTTPException(503, "快照未生成：先运行 python -m jobs.build_snapshot")
    return {"code": 0, "data": data, "meta": _meta()}


# ---------------------------------------------------------------- 盘中实时聚合
# 大盘页盘中实时数据：四大指数+科创50 腾讯批量快照 + 东财涨跌家数/涨停池。
# 与 /api/market（EOD 快照）互补：阶段类指标保持 T+1（日线口径，盘中实时化
# 只会产生抖动假信号），价格与涨跌家数这类盘中会变的我在这里给实时值。
# SSE 推送通道（stream_api）与本端点共用同一个 _market_live_payload，
# 经 ttlcache 10s TTL 天然去重：SSE 在推、页面在刷，上游也只被打一份。
_LIVE_INDICES = ("sh000001", "sz399001", "sz399006", "sh000300", "sh000688")


def _market_live_payload() -> dict:
    """全市场实时聚合。任一子源失败降级为 None，绝不让整个端点 5xx。"""
    from datetime import datetime

    from datasource import ttlcache
    from scheduler import calendar as cal

    session = cal.session_state()          # 盘前/盘中/午休/盘后/休市

    def _build() -> dict:
        from datasource.tencent import TencentSource
        src = TencentSource()
        try:
            quotes = src.snapshots(list(_LIVE_INDICES))
        except Exception:                  # noqa: BLE001
            quotes = {}
        try:
            sentiment = src.fetch_sentiment()
        except Exception:                  # noqa: BLE001
            sentiment = None
        return {
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "session": session,
            "live": session == "盘中",
            "indices": [quotes[c] for c in _LIVE_INDICES if quotes.get(c)],
            "sentiment": sentiment,
        }

    # 交易时段守卫：盘中 10s 新鲜度；非交易时段拉长到 5 分钟并标 stale，
    # 免得休市日/夜里前端轮询反复打上游拿回同一份静止数据。
    ttl = 10.0 if session == "盘中" else 300.0
    out = ttlcache.cached("market:live", ttl, _build)
    return {**out, "stale": session != "盘中"}


@router.get("/market/live")
def market_live():
    """盘中实时聚合（指数报价 + 涨跌家数 + 涨停池），10s TTL。"""
    return {"code": 0, "data": _market_live_payload(), "meta": _meta()}


@router.get("/sectors")
def sectors(stage: int | None = None, sub: str | None = None, sort: str = "rs60", limit: int = 0):
    rows = _load("sectors.json") or []
    if stage:
        rows = [r for r in rows if r.get("stage") == stage]
    if sub:
        rows = [r for r in rows if sub in (r.get("sub") or "")]
    if sort in ("rs60", "dev30", "dev250", "chg"):
        rows.sort(key=lambda r: (r.get(sort) is None, -(r.get(sort) or 0)))
    if limit:
        rows = rows[:limit]
    return {"code": 0, "data": rows, "meta": _meta()}


@router.get("/transitions")
def transitions(days: int = 60, kind: str | None = None, type: str | None = None):
    rows = _load("transitions.json") or []
    if kind:
        rows = [r for r in rows if r.get("kind") == kind]
    if type == "up":      # 1→2 突破（进第二阶段）
        rows = [r for r in rows if (r.get("frm_stage") or 1) <= 1 and r.get("to_stage") == 2]
    elif type == "down":  # 2→3 / 3→4
        rows = [r for r in rows if (r.get("to_stage") or 0) > (r.get("frm_stage") or 0)]
    return {"code": 0, "data": rows[:120], "meta": _meta()}


@router.get("/signals")
def signals(response: Response, type: str | None = None, grade: str | None = None,
            limit: int = 200):
    # 关注池每日被 EOD 覆盖写，浏览器/代理一旦缓存住旧 JSON，F5 也看不出变化：
    # 名字和价格还是前一交易日的版本，看起来像「关注模块没更新」。
    response.headers["Cache-Control"] = "no-store"
    rows = _focus_pool()["items"]
    if type in ("buy", "sell"):
        rows = [r for r in rows if r.get("type") == type]
    if grade:
        rows = [r for r in rows if r.get("grade") == grade]
    return {"code": 0, "data": rows[:limit], "meta": _meta()}


# ---------------------------------------------------------------- 界面风格
class ThemeIn(BaseModel):
    theme: str


@router.get("/ui/theme")
def ui_theme_get():
    import ui_config
    return {"code": 0, "data": ui_config.describe(), "meta": _meta()}


@router.post("/ui/theme")
def ui_theme_set(body: ThemeIn):
    import ui_config
    try:
        t = ui_config.set_theme(body.theme)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"code": 0, "data": {"theme": t}, "meta": _meta()}


@router.get("/alerts")
def alerts():
    """站内提醒：自选 + 持仓 在最近 14 个自然日内触发的买卖点

    优先读 EOD 管道生成的 alerts.json（jobs.eod 产出），缺失时回退为实时计算，
    保证前端在只跑过 build_snapshot 的环境里也能出提醒。
    """
    snap = _load("alerts.json")
    if snap and isinstance(snap.get("items"), list):
        return {"code": 0, "data": snap["items"],
                "meta": dict(_meta(), generated_at=snap.get("generated_at"),
                             base_date=snap.get("base_date"))}

    watch = {r["code"] for r in (_load("watchlist.json") or [])}
    hold = {r["code"] for r in (_load("holdings.json") or [])}
    m = _load("market.json") or {}
    data_date = m.get("date") or ""
    try:
        from datetime import date as _date, timedelta as _td
        y, mo, d = (int(x) for x in data_date.split("-"))
        cutoff = (_date(y, mo, d) - _td(days=14)).isoformat()
    except Exception:
        cutoff = ""
    out = []
    for s in (_load("signals.json") or []):
        if s["code"] not in watch and s["code"] not in hold:
            continue
        if cutoff and s["date"] < cutoff:
            continue
        out.append(dict(s, scope="holding" if s["code"] in hold else "watchlist"))
    out.sort(key=lambda s: s["date"], reverse=True)
    return {"code": 0, "data": out[:30], "meta": _meta()}


_SECTORFLOW = {"t": 0.0, "data": None}


@router.get("/market/flow")
def market_flow():
    """申万行业主力资金流排行，按主力净流入降序；带本地阶段/RS60 富化。

    主源东财（496 个一/二/三级，带超大单拆分），东财限流时自动切腾讯（124 个
    二级，与本地板块一一对应），两者都失败则回落上次成功抓取的磁盘缓存。
    返回里 source / stale / asof / note 说明当前口径，前端据此提示。
    """
    import time as _t
    from datasource.sectorflow import attach_local, ranking, upstream_state
    now = _t.time()
    if _SECTORFLOW["data"] and now - _SECTORFLOW["t"] < 300:
        return {"code": 0, "data": _SECTORFLOW["data"], "meta": _meta()}
    try:
        d = ranking()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"资金流取数失败：{type(e).__name__}: {e}")
    payload = {
        "rows": attach_local(d.get("rows") or []),
        "source": d.get("source"), "stale": bool(d.get("stale")),
        "asof": d.get("asof"), "note": d.get("note") or "",
        "upstream": d.get("upstream") or upstream_state(),
    }
    _SECTORFLOW["t"] = now
    _SECTORFLOW["data"] = payload
    return {"code": 0, "data": payload, "meta": _meta()}


@router.get("/upstream/status")
def upstream_status():
    """上游连通性诊断：一眼区分「代理端口挂了」还是「东财把 IP 封了」。

    这两种故障在日志里都表现为 curl rc=56 schannel，极易误判——前者改代理
    配置即可，后者只能冷处理等解禁，处理方向完全相反，所以单独暴露出来。
    2026-11-27 P0：熔断状态改由 nethttp 统一维护（按 host、跨进程共享），
    这里直接读聚合结果，覆盖东财全部域名而不只是板块资金流那一条链路。
    """
    from datasource import nethttp
    return {"code": 0, "data": nethttp.status(), "meta": _meta()}


@router.get("/market/flow/history")
def market_flow_history(bk: str, days: int = 30):
    """单板块近 N 日主力资金流（默认 30 日，上限 120 日），供连续对比。

    BK 代码（东财）返回逐日 + 超大/大单拆分；PT 代码（腾讯备源）没有逐日历史，
    返回「今日 / 近5日 / 近20日」三段摘要，结构一致、前端可直接画柱图。
    """
    from datasource.sectorflow import history
    try:
        d = history(bk, days)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"板块资金流历史取数失败：{type(e).__name__}: {e}")
    if not d.get("days"):
        raise HTTPException(404, f"{bk} 无资金流历史数据")
    return {"code": 0, "data": d, "meta": _meta()}


_ETF_NAT: dict[str, tuple[float, dict]] = {}


@router.get("/market/etf-national")
def market_etf_national():
    """国家队资金跟踪：8 只宽基 ETF 的份额反推 + 净申购 + 疑似信号。

    份额口径而不是主力净流入：一篮子股票换 ETF 的套利会把 f62 推得很高而份额
    不动，只有一级申赎能改变份额。代价是没有任何官方日频披露，「谁的钱」无从
    确认，所以接口里所有判读都是「疑似」。

    请求预算：日常一天 1 次（挂在 EOD 成功分支），本接口只读本地 JSON；只有
    「工作日 15:05 之后且当天还没有记录」才会补抓一次，同一天最多 3 次。
    """
    import time as _t
    from datasource.etfwatch import ensure_today
    now = _t.time()
    hit = _ETF_NAT.get("data"), _ETF_NAT.get("t") or 0.0
    if hit[0] and now - hit[1] < 120:
        return {"code": 0, "data": hit[0], "meta": _meta()}
    d = ensure_today()
    _ETF_NAT.update({"data": d, "t": now})
    return {"code": 0, "data": d, "meta": _meta()}


@router.get("/market/etf-national/raw")
def market_etf_national_raw(days: int = 30):
    """原始记录（按日、按份额），排查「某天数字为什么跳」用。"""
    from datasource.etfwatch import POOL, _load
    st = _load()
    ds = sorted((st.get("days") or {}).keys())[-max(1, min(int(days or 30), 120)):]
    return {"code": 0, "data": {
        "pool": [{"code": p["code"], "name": p["name"], "mgr": p["mgr"], "idx": p["idx"]}
                 for p in POOL],
        "days": [{"date": d, "src": (st["days"][d] or {}).get("src"),
                  "draft": (st["days"][d] or {}).get("draft"),
                  "quote_clock": (st["days"][d] or {}).get("quote_clock"),
                  "rows": (st["days"][d] or {}).get("rows") or []} for d in ds],
        "updated_at": st.get("updated_at"), "last_try": st.get("last_try"),
        "backfill": st.get("backfill"),
    }, "meta": _meta()}


_FLOW_SECTOR: dict[str, tuple[float, dict]] = {}

@router.get("/market/flow/sector")
def market_flow_sector(bk: str):
    """单个东财申万行业的详情：真实成分股 + 近 30 日资金 + 本地近似板块。

    首页资金流的行业清单（496 个）与板块模块（124 个本地申万二级）不是同一套
    分类，像「集成电路制造」在本地根本没有同名行。这个接口让板块页可以直接
    展示该资金流行业自己的成分股，而不是只给一个含糊的近似板块。
    """
    import time as _t
    from datasource.sectorflow import (CACHE_DIR, CLIST_URL, _get, _load_map,
                                       _num, _read_json, _write_json,
                                       attach_local, history, ranking,
                                       upstream_state)
    bk = str(bk or "").strip().upper()
    if not bk.startswith("BK"):
        raise HTTPException(400, f"板块代码不合法：{bk}")
    hit = _FLOW_SECTOR.get(bk)
    if hit and _t.time() - hit[0] < 300:
        return {"code": 0, "data": hit[1], "meta": _meta()}

    # 成分股明细以前是直连无缓存：东财一限流就 502。和 ranking()/history() 一样
    # 落盘兜底；熔断期间直接读缓存，不再反复撞东财（越点越糟）。
    ck_path = os.path.join(CACHE_DIR, f"sectorflow_members_{bk}.json")
    try:
        rows = attach_local(ranking()["rows"])
    except Exception:  # noqa: BLE001 - 东财全链路熔断时 ranking 也会失败，不能挡住备源
        rows = []
    row = next((r for r in rows if r.get("bk") == bk), None)
    name = (row or {}).get("name") or bk
    members, pn = [], 1
    fetch_err = None
    st = upstream_state()
    if st.get("blocked"):
        fetch_err = RuntimeError(f"东财限流熔断中（{st.get('why') or '上游不可用'}）")
    else:
        try:
            while pn <= 5:
                q = ("?pn=%d&pz=100&po=1&np=1&fltt=2&invt=2&fid=f62"
                     "&fs=b:%s&fields=f12,f14,f2,f3,f62,f184" % (pn, bk))
                d = (_get(CLIST_URL + q, timeout=10, retry=1).get("data") or {})
                diff = d.get("diff") or []
                for x in diff:
                    c = str(x.get("f12") or "").strip()
                    if not c:
                        continue
                    pfx = "sh" if c.startswith(("6", "9")) else ("bj" if c.startswith(("4", "8")) else "sz")
                    members.append({
                        "code": pfx + c, "name": x.get("f14"),
                        "price": _num(x.get("f2")), "chg": _num(x.get("f3")),
                        "main": _num(x.get("f62")), "main_pct": _num(x.get("f184")),
                    })
                if len(diff) < 100 or len(members) >= (d.get("total") or 0):
                    break
                pn += 1
            if not members:
                raise RuntimeError("东财成分股返回空")
        except Exception as e:  # noqa: BLE001
            fetch_err = e

    if fetch_err is not None:
        # 东财不可用时先切 Tushare 备源（dc_member + 当日批量 daily/moneyflow），
        # 拿不到再退回缓存；只有两者都空才 502。Tushare 为盘后口径，明确标注。
        try:
            from datasource import tushare
            if tushare.available():
                tmembers = tushare.sector_members(bk)
                if tmembers:
                    tname = (tushare._bk_name_map().get(bk + ".DC")
                             or tushare._bk_name_map().get(bk) or name)
                    tdays = []
                    try:
                        tdays = history(bk, 30).get("days") or []
                    except Exception:  # noqa: BLE001
                        pass
                    mp = (_load_map() or {}).get(bk) or {}
                    asof = _t.strftime("%Y-%m-%d %H:%M:%S")
                    tdata = {
                        "bk": bk, "name": tname, "total": len(tmembers),
                        "members": sorted(tmembers,
                                          key=lambda m: (m["main"] is not None, m["main"] or 0),
                                          reverse=True),
                        "days": tdays,
                        "local": {
                            "code": (row or {}).get("code"),
                            "name": (row or {}).get("local_name"),
                            "match": (row or {}).get("match") or mp.get("match") or "none",
                            "coverage": (row or {}).get("coverage") or mp.get("coverage") or 0,
                            "via": (row or {}).get("via") or mp.get("via"),
                            "hits": (row or {}).get("hits") or mp.get("hits") or 0,
                            "total": (row or {}).get("total") or mp.get("total") or 0,
                            "stage": (row or {}).get("stage"), "rs60": (row or {}).get("rs60"),
                        },
                        "source": "tushare", "stale": False, "asof": asof,
                        "note": (f"东财暂不可用（{str(fetch_err)[:60]}），已切 Tushare 盘后口径；"
                                 "价格/资金为最近交易日收盘值"),
                    }
                    _write_json(ck_path, {"saved_at": asof, "data": tdata})
                    _FLOW_SECTOR[bk] = (_t.time(), tdata)
                    return {"code": 0, "data": tdata, "meta": _meta()}
        except Exception:  # noqa: BLE001 - 备源失败继续走缓存
            pass
        # 有缓存就降级返回（与板块列表一致：200 + stale，不让页面报错）
        ck = _read_json(ck_path) or {}
        cached = ck.get("data") or {}
        if cached.get("members"):
            out = dict(cached)
            out.update({
                "source": "cache", "stale": True,
                "asof": ck.get("saved_at") or cached.get("asof"),
                "note": (f"东财暂不可用（{str(fetch_err)[:80]}），"
                         f"显示上次成功抓取的数据；上游恢复后自动重试"),
            })
            _FLOW_SECTOR[bk] = (_t.time(), out)
            return {"code": 0, "data": out, "meta": _meta()}
        raise HTTPException(502, f"{name} 成分股取数失败：{type(fetch_err).__name__}: {fetch_err}")

    try:
        days = history(bk, 30).get("days") or []
    except Exception:
        days = []
    mp = (_load_map() or {}).get(bk) or {}
    data = {
        "bk": bk, "name": name, "total": len(members),
        "members": sorted(members, key=lambda m: (m["main"] is not None, m["main"] or 0), reverse=True),
        "days": days,
        "local": {
            "code": (row or {}).get("code"), "name": (row or {}).get("local_name"),
            "match": (row or {}).get("match") or mp.get("match") or "none",
            "coverage": (row or {}).get("coverage") or mp.get("coverage") or 0,
            "via": (row or {}).get("via") or mp.get("via"),
            "hits": (row or {}).get("hits") or mp.get("hits") or 0,
            "total": (row or {}).get("total") or mp.get("total") or 0,
            "stage": (row or {}).get("stage"), "rs60": (row or {}).get("rs60"),
        },
    }
    asof = _t.strftime("%Y-%m-%d %H:%M:%S")
    data.update({"source": "eastmoney", "stale": False, "asof": asof})
    _write_json(ck_path, {"saved_at": asof, "data": data})
    _FLOW_SECTOR[bk] = (_t.time(), data)
    return {"code": 0, "data": data, "meta": _meta()}
