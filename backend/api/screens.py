"""选股域 API：关注池 / K 线图 / 成分股下钻 / 实时行情 / 量能异动 /
板块资金雷达 / AI 证据包与解读。

K 线与成分股下钻是「快照优先、缺失现场算并落盘缓存」这一套，实现在
_common（_chart_data / _build_chart / _build_members），本模块只做接口层。
"""
from __future__ import annotations

import json
import os
from datetime import datetime

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from data_paths import safe_slug
from api._common import (CHARTS, MEMBERS, _build_members, _chart_data, _focus_pool,
                         _live_calibrate_members, _load_members, _meta, _name_of)

router = APIRouter(prefix="/api", tags=["screens"])


@router.get("/focus/pool")
def focus_pool(response: Response):
    """关注池口径元信息（扫描只数 / 入选只数 / 规则 / 数据日），供前端标题展示。"""
    response.headers["Cache-Control"] = "no-store"
    d = _focus_pool()
    return {"code": 0,
            "data": {"meta": d.get("meta") or {}, "items": d.get("items") or [],
                     "warmed": d.get("warmed") or {}, "counts": d.get("counts") or {}},
            "meta": _meta()}


@router.get("/chart/{code}")
def chart(code: str, response: Response, refresh: int = 0, period: str = "day"):
    """K 线图数据。

    period=day      → 原有日线（快照缓存 / 现场生成，含阶段带、信号、枢轴）
    period=week/month/year → 本地日K聚合的多周期K（见 engines/periods.py）

    快照里已有的标的直接读文件；行业下钻点到的成分股没有预生成文件，
    这里改用公开行情接口现场抓 K 线并计算（约 0.3 秒），结果落盘缓存。
    """
    # charts/pt*.json 每日被快照覆盖写。浏览器若启发式缓存住旧 JSON，
    # 图上仍是上一版 K 线，看起来就像「数据没更新 / 有断层」。
    response.headers["Cache-Control"] = "no-store"
    # 板块指数（pt 开头）：K 线由 EOD 从东财 BK 源补齐后写入 klines.json，
    # 再由 build_snapshot 生成 charts/pt*.json。这里优先读该缓存并正常返回，
    # 前端点板块才能出图。只有缓存确实不存在/无数据时才回落空图，
    # 避免前端拿到 null 再 .slice() 崩；绝不现场走腾讯 pt 源（只回 1 根）。
    if str(code).lower().startswith("pt"):
        try:
            p = os.path.join(CHARTS, f"{safe_slug(code)}.json")
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                if d and d.get("dates"):
                    name = d.get("name")
                    if not name or name == code:
                        d["name"] = _name_of(code) or name or code
                    return {"code": 0, "data": d, "meta": _meta()}
        except Exception:
            pass
        empty = dict(code=code, name=_name_of(code) or code,
                     dates=[], bars=[], volumes=[], pivot_line=[],
                     ma30=[], ma60=[], ma120=[], ma250=[], bands=[],
                     pivots=[], signals=[], last=None)
        return {"code": 0, "data": empty, "meta": _meta()}
    if period != "day":
        from engines.periods import build as build_period
        d = build_period(code, period, name=_name_of(code))
        if not d:
            cn = {"week": "周", "month": "月", "year": "年"}.get(period, period)
            raise HTTPException(404, (
                f"{code} 暂无可用于聚合{cn}K的日K：未纳入每日批量历史库，也没有日K图缓存，"
                "在线补历史也未成功。请先在日K视图打开一次该标的（会自动缓存），再切周期；"
                "若是新上市标的，则历史交易日确实不足。"
            ))
        return {"code": 0, "data": d, "meta": _meta()}
    d = _chart_data(code, refresh=bool(refresh))
    if not d:
        raise HTTPException(404, f"无 {code} 的图表数据（该标的尚未抓取历史K线，接口也未能取到）")
    return {"code": 0, "data": d, "meta": _meta()}


@router.get("/sector/{code}/members")
def sector_members(code: str, stage: int | None = None, sub: str | None = None, refresh: int = 0):
    """某个行业的成分股阶段明细（板块 → 个股下钻）

    返回全部成分股，前端负责按阶段/细分态筛选；服务端也支持 stage/sub 过滤便于排查。
    """
    data = None if refresh else _load_members(code)
    if not data:
        data = _build_members(code)
    if not data:
        raise HTTPException(404, f"{code} 不是有效的行业代码，或该行业暂无成分股数据")

    data = _live_calibrate_members(data)

    rows = data.get("members", [])
    if stage:
        rows = [r for r in rows if r.get("stage") == stage]
    if sub:
        rows = [r for r in rows if r.get("sub") == sub]
    if stage or sub:
        data = dict(data, members=rows, filtered=len(rows))
    return {"code": 0, "data": data, "meta": _meta()}


@router.get("/members/index")
def members_index():
    """哪些行业已有成分股快照（前端用来提示"可下钻"）"""
    p = os.path.join(MEMBERS, "_index.json")
    if not os.path.exists(p):
        return {"code": 0, "data": {}, "meta": _meta()}
    with open(p, encoding="utf-8") as f:
        return {"code": 0, "data": json.load(f), "meta": _meta()}


# ---------------------------------------------------------------- 异动扫描
@router.get("/live/{code}")
def live_bar(code: str):
    """当日实时行情（含今开/最高/最低/量），供前端拼进 K 线最后一根。

    5s TTL + 同键请求合并：原来零缓存，自选股一屏 20 只 × N 个标签页
    就是直打腾讯的放大流量（501 封 IP 的前科就是这么来的）。5 秒对
    盘中肉眼足够新鲜，放大效应归一。
    """
    from datasource import ttlcache
    from datasource.tencent import TencentSource
    c = code.lower()
    try:
        q = ttlcache.cached(f"live:{c}", 5.0,
                            lambda: TencentSource().snapshots([c]).get(c))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"实时行情取数失败：{e}")
    if not q or not q.get("price"):
        raise HTTPException(status_code=404, detail="该代码暂无实时行情")
    today = datetime.now().strftime("%Y-%m-%d")
    return {"code": 0, "data": {
        **q,
        "date": q.get("quote_date") or today,
        "time": datetime.now().strftime("%H:%M"),
        "is_today": (q.get("quote_date") or today) == today,
    }, "meta": _meta()}


@router.get("/screener")
def screener(date: str | None = None):
    """量能异动清单；date 不传则返回最近一期，同时带回可用日期列表"""
    import screener
    d = screener.load(date)
    return {"code": 0, "data": {"dates": screener.dates(), "current": d}, "meta": _meta()}


@router.post("/screener/scan")
def screener_scan():
    """手动触发全市场量能异动扫描（约 30~60 秒）"""
    import screener
    try:
        d = screener.scan()
        return {"code": 0, "data": {"dates": screener.dates(), "current": d}, "meta": _meta()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/flow-radar")
def flow_radar(date: str | None = None, refresh: int = 0):
    """板块资金雷达：资金流 → 强势股 → 理由，每日一张因果表。

    默认读 data/radar/flow-radar-{date}.json（15:55 定时任务产出）；
    refresh=1 时现算并落盘，失败仍返回已有结果，不让前端白屏。
    """
    from engines import flow_radar as fr
    if date:
        safe_slug(date, "日期")
    if refresh:
        try:
            fr.build(date, live=True)
        except Exception:
            pass  # noqa: BLE001 手动刷新失败不影响读已有落盘
    d = fr.load(date)
    if not d:
        raise HTTPException(404, f"暂无 {date or '任何日期'} 的资金雷达（15:55 定时任务尚未产出）")
    return {"code": 0, "data": d, "meta": _meta()}


@router.post("/flow-radar/run")
def flow_radar_run(date: str | None = None, offline: int = 0):
    """手动触发板块资金雷达，返回子进程日志。offline=1 只读磁盘缓存。"""
    from scheduler import handlers
    if date:
        safe_slug(date, "日期")
    ctx = {"dry_run": False, "trade_date": date}
    return {"code": 0,
            "data": handlers.h_flow_radar({"date": date, "offline": bool(offline)}, ctx),
            "meta": _meta()}


@router.get("/ai/case/{code}")
def ai_case(code: str, date: str | None = None, refresh: int = 0, hard: int = 0):
    """异动证据包（公告/龙虎榜/资金流/分时/涨停池 + 本地盘口板块）。

    refresh=1 只重取「盘中会变」的源（分时/日K/资金流），公告/龙虎榜/新闻命中缓存；
    hard=1    才是全部重打，给排查与人工兜底用。
    """
    from datasource import evidence
    try:
        d = evidence.build_case(code, date, refresh=bool(refresh), hard=bool(hard))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"证据获取失败：{e}")
    return {"code": 0, "data": d, "meta": _meta()}


@router.get("/ai/brief/{code}")
def ai_brief(code: str, date: str | None = None, refresh: int = 0):
    """异动解读：规则归因打底 + 预生成/模型叙述（source 表示当前生效通道）"""
    import ai as ai_mod
    from datasource import evidence
    try:
        case = evidence.build_case(code, date)
        d = ai_mod.brief(case, refresh=bool(refresh))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"解读生成失败：{e}")
    d["quote"], d["tech"] = case.get("quote"), case.get("tech")
    d["industry"] = case.get("industry")
    d["source_status"] = case.get("source_status")
    return {"code": 0, "data": d, "meta": _meta()}


class ChatIn(BaseModel):
    messages: list[dict] = []
    date: str | None = None


@router.post("/ai/chat/{code}")
def ai_chat(code: str, body: ChatIn):
    """多轮对话（SSE 流式）。无模型通道时返回一段说明文本，不报错"""
    import ai as ai_mod
    from fastapi.responses import StreamingResponse
    from datasource import evidence
    try:
        case = evidence.build_case(code, body.date)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"证据获取失败：{e}")

    def gen():
        try:
            for chunk in ai_mod.chat_stream(case, body.messages):
                yield "data: " + json.dumps({"delta": chunk}, ensure_ascii=False) + "\n\n"
        except Exception as e:
            yield "data: " + json.dumps({"error": str(e)}, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})
