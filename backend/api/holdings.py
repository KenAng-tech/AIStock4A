"""自选 / 持仓 / 盈亏 / 持仓理由 / 个股档案 / 个股研究档案 API。

写接口一律「先校验代码格式 → 落库 → 顺手把 K 线算好缓存」，图表与盈亏口径
复用 _common 里的 _chart_data / _holdings_view / _holding_row，与页面显示同源。
"""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import profile
import store
import tracking

from data_paths import DATA_DIR
from api._common import (_chart_data, _holdings_view, _holding_row, _load, _meta,
                         _resolve_name)

router = APIRouter(prefix="/api", tags=["holdings"])


def _watchlist_view() -> list[dict]:
    """自选行情视图 = 当日快照 ∩ 用户清单；清单里新增但快照还没跑到的补占位行。"""
    snap = _load("watchlist.json") or []
    by_code = {r.get("code"): r for r in snap if isinstance(r, dict) and r.get("code")}
    import watchstore
    out = []
    for code, name in watchstore.items():
        row = by_code.get(code)
        if row:
            out.append(dict(row, name=row.get("name") or name))
        else:
            out.append(dict(code=code, name=name, price=None, chg=None, sub=None,
                            stage=None, rs60=None, dist52=None, pivot=None,
                            stop=None, has_chart=False, alert=None, pending=True))
    return out


@router.get("/watchlist")
def watchlist():
    return {"code": 0, "data": _watchlist_view(), "meta": _meta()}


class WatchIn(BaseModel):
    code: str
    name: str | None = None


@router.post("/watchlist")
def watchlist_add(body: WatchIn):
    """加入自选（已在清单里则只补名字）。行情视图下次收盘快照后补全。"""
    import watchstore
    code = store.norm_code(body.code)
    if not code:
        raise HTTPException(400, "代码格式不对：请输入 6 位数字，或带 sh/sz/bj 前缀")
    name = body.name or _resolve_name(code)
    try:
        row, created = watchstore.add(code, name=name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if created:
        try:
            _chart_data(code)              # 先把 K 线算好并缓存，避免前端点开空白
        except Exception:
            pass
    return {"code": 0,
            "data": dict(item=row, created=created, list=_watchlist_view()),
            "meta": _meta()}


@router.delete("/watchlist/{code}")
def watchlist_delete(code: str):
    """从自选清单删除（只删清单与当日快照里的视图，不动行情/K线缓存）"""
    import watchstore
    if not watchstore.remove(code):
        raise HTTPException(404, f"{code} 不在自选清单里")
    return {"code": 0, "data": dict(removed=code, list=_watchlist_view()), "meta": _meta()}


@router.get("/holdings")
def holdings():
    """持仓列表 = 用户清单（data/portfolio/holdings.json）+ 实时行情视图

    行情部分每次请求现算（读图表缓存，缺失则现场抓），所以前端增删后立刻能看到
    最新的阶段 / 关键点 / 盈亏，不依赖有没有重跑快照。
    """
    return {"code": 0, "data": _holdings_view(), "meta": _meta()}


@router.get("/holdings/pnl")
def holdings_pnl():
    """持仓盈亏汇总：今日盈亏 / 累计盈亏 / 覆盖率 / 各股贡献 + 每日历史

    与前端 calcPnlSummary() 同口径；这里用实时视图现算，便于接口层核对。
    """
    import pnl
    as_of = (_load("market.json") or {}).get("date")
    return {"code": 0,
            "data": {"summary": pnl.summarize(_holdings_view(), as_of=as_of),
                     "history": pnl.history(10)},
            "meta": _meta()}


@router.get("/holdings/pnl/history")
def holdings_pnl_history(limit: int = 10):
    """每日盈亏历史（EOD 落盘，一天一条）"""
    import pnl
    return {"code": 0, "data": pnl.history(limit), "meta": _meta()}


@router.get("/holdings/pnl/stats")
def holdings_pnl_stats():
    """盈亏统计：按日 / 按月聚合 + 已清仓已实现台账 + 分组历史"""
    import pnl
    return {"code": 0, "data": pnl.stats(), "meta": _meta()}


@router.get("/holdings/groups")
def holdings_groups():
    """持仓分组汇总：当前持仓收益 + 已清仓收益 + 历史盈亏，按分组拆解。

    每组金额 = 该组当前持仓盈亏 + 该组已清仓已实现；口径与 /api/holdings/pnl 一致。
    前端据此画分组收益面板；历史逐日/逐月来自 pnl_daily 里定格的分组。
    """
    import pnl
    rows = _holdings_view()
    as_of = (_load("market.json") or {}).get("date")
    items = [pnl.row_pnl(r, ref_date=as_of) for r in rows]
    summary = pnl.group_summary(items, pnl.load_realized(), as_of=as_of)
    stats = pnl.stats()
    return {"code": 0,
            "data": {**summary,
                     "names": store.groups(),
                     "history": stats.get("group_history") or {"daily": {}, "monthly": {}},
                     "total_groups": len(summary["groups"])},
            "meta": _meta()}


@router.get("/holdings/pnl/calendar")
def holdings_pnl_calendar(month: str | None = None):
    """盈亏日历：按月返回每个交易日的盈亏金额 + 当日各持仓股的盈亏明细

    month 形如 2026-11；不传则取最新记录所在月份。
    明细从 EOD 开始落盘的那天起才有，早期日期只返回汇总，前端会标注「无个股明细」。
    """
    import pnl
    as_of = (_load("market.json") or {}).get("date")
    return {"code": 0,
            "data": pnl.calendar(month, rows=_holdings_view(), as_of=as_of),
            "meta": _meta()}


@router.get("/holdings/realized")
def holdings_realized():
    """清仓股查看：逐条清仓流水 + 按股票聚合的已实现盈亏与战绩"""
    import pnl
    return {"code": 0, "data": pnl.realized_summary(), "meta": _meta()}


class RealizedNoteIn(BaseModel):
    key: str                       # 台账条目标识：code|清仓日|入库时间
    note: str | None = None        # 传空 = 删除该条笔记


@router.put("/holdings/realized/note")
def holdings_realized_note(body: RealizedNoteIn):
    """给某笔清仓交易写/改交易笔记。

    笔记单独落在 data/portfolio/realized_notes.json，不写回台账 ——
    台账是金额的唯一真源，不该被文本编辑污染。
    """
    import pnl
    saved = pnl.save_note(body.key, body.note)
    if saved is None:
        raise HTTPException(404, "找不到对应的清仓记录（key 不匹配台账）")
    return {"code": 0, "data": saved, "meta": _meta()}


class ClearRealizedIn(BaseModel):
    confirm: bool = False          # 必须为 true 才执行，防止误触/爬虫直接打接口


@router.post("/holdings/realized/clear")
def holdings_realized_clear(body: ClearRealizedIn):
    """清空已清仓已实现台账，使「累计盈亏」回到等于「持仓盈亏」。

    只清 realized 台账 + 笔记，不动盈亏日历的每日历史（pnl_daily.json）。
    db 档下同步把 realized 表清空，文件仍是权威副本。
    必须显式带 confirm=true，避免误触造成不可逆删除。
    """
    if not body.confirm:
        raise HTTPException(400, "需要 confirm=true 才能清空台账（此操作不可撤销）")
    import pnl
    cleared = pnl.clear_realized()
    return {"code": 0,
            "data": dict(cleared=cleared,
                         realized_total=0.0,
                         summary=pnl.summarize(_holdings_view(),
                                              as_of=(_load("market.json") or {}).get("date"))),
            "meta": _meta()}


class HoldingIn(BaseModel):
    code: str
    name: str | None = None
    cost: float | None = None
    quantity: float | None = None
    note: str | None = None
    group: str | None = None


class HoldingPatch(BaseModel):
    cost: float | None = None
    quantity: float | None = None
    name: str | None = None
    note: str | None = None
    group: str | None = None


@router.post("/holdings")
def holdings_add(body: HoldingIn):
    """加入持仓（已在持仓里则更新成本/数量）"""
    code = store.norm_code(body.code)
    if not code:
        raise HTTPException(400, "代码格式不对：请输入 6 位数字，或带 sh/sz/bj 前缀，如 002897 / sz002897")
    name = body.name or _resolve_name(code)
    try:
        row, created = store.add(code, name=name, cost=body.cost,
                                 quantity=body.quantity, group=body.group)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _chart_data(code)                      # 先把 K 线算好并缓存，避免前端点开空白
    # 备注与分组也走 update，让 db 档的写后同步一并触发（add 已带 group，
    # 这里只在真的传了新值时再写，避免无谓地覆盖）。
    if body.note or body.group is not None:
        store.update(code, **{k: v for k, v in (("note", body.note),
                                                ("group", body.group)) if v is not None})
    return {"code": 0,
            "data": dict(item=_holding_row(row), created=created, list=_holdings_view()),
            "meta": _meta()}


@router.patch("/holdings/{code}")
def holdings_patch(code: str, body: HoldingPatch):
    """改成本价 / 数量 / 备注 / 分组（group 传空串 = 清掉分组）"""
    row = store.update(code, cost=body.cost, quantity=body.quantity,
                       name=body.name, note=body.note, group=body.group)
    if not row:
        raise HTTPException(404, f"{code} 不在持仓列表里")
    return {"code": 0, "data": dict(item=_holding_row(row), list=_holdings_view()), "meta": _meta()}


class HoldingNoteIn(BaseModel):
    text: str


@router.get("/holdings/{code}/notes")
def holding_notes_list(code: str):
    """个股持仓理由时间轴（多版本，独立文件不污染持仓金额真源）"""
    import holdnotes
    norm = store.norm_code(code)
    if not norm:
        raise HTTPException(400, "代码格式不对")
    return {"code": 0, "data": holdnotes.list_notes(norm), "meta": _meta()}


@router.post("/holdings/{code}/notes")
def holding_notes_add(code: str, body: HoldingNoteIn):
    """新增一条持仓理由（追加到时间轴末尾）"""
    import holdnotes
    norm = store.norm_code(code)
    if not norm:
        raise HTTPException(400, "代码格式不对")
    try:
        items = holdnotes.add(norm, body.text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"code": 0, "data": items, "meta": _meta()}


@router.put("/holdings/{code}/notes/{note_id}")
def holding_notes_update(code: str, note_id: str, body: HoldingNoteIn):
    """编辑一条持仓理由（保留创建时间，更新修改时间）"""
    import holdnotes
    norm = store.norm_code(code)
    items = holdnotes.update(norm, note_id, body.text)
    if items is None:
        raise HTTPException(404, "找不到该条持仓理由")
    return {"code": 0, "data": items, "meta": _meta()}


@router.delete("/holdings/{code}/notes/{note_id}")
def holding_notes_delete(code: str, note_id: str):
    """删除一条持仓理由"""
    import holdnotes
    norm = store.norm_code(code)
    items = holdnotes.remove(norm, note_id)
    if items is None:
        raise HTTPException(404, "找不到该条持仓理由")
    return {"code": 0, "data": items, "meta": _meta()}


@router.delete("/holdings/{code}")
def holdings_delete(code: str):
    """从持仓列表删除：把 (现价 − 成本) × 数量 结转为已实现盈亏，累计盈亏保持不变。

    只删清单、结转台账，不动行情缓存。数量/成本缺失时只记审计条目，不影响金额。
    """
    norm = store.norm_code(code)
    row = next((r for r in _holdings_view() if r.get("code") == norm), None)
    if not row:
        raise HTTPException(404, f"{code} 不在持仓列表里")
    if not store.remove(norm):
        raise HTTPException(404, f"{code} 不在持仓列表里")
    import pnl
    as_of = (_load("market.json") or {}).get("date")
    realized = pnl.record_realized(norm, row.get("name"), row.get("price"),
                                   row.get("cost"), row.get("quantity"), date=as_of,
                                   buy_date=row.get("added_at"), group=row.get("group"))
    # 删掉持仓 = 不再跟踪这只股票：方案停用 + 专属 job 撤掉。
    # 历史期次和简报保留，随时能查，只是不再往里追加新的一期。
    tracked = bool(tracking.load(norm))
    job_removed = False
    if tracked:
        tracking.remove(norm)
        try:
            import tracking_jobs
            job_removed = tracking_jobs.remove(norm)
        except Exception as e:
            print(f"[tracking] 删持仓后撤销任务失败 {norm}: {type(e).__name__}: {e}")
    return {"code": 0,
            "data": dict(removed=norm, realized=realized,
                         tracking_stopped=tracked, job_removed=job_removed,
                         realized_total=pnl.realized_total(),
                         list=_holdings_view()),
            "meta": _meta()}


# ---------------------------------------------------------------- 个股档案
@router.get("/profile/{code}")
def stock_profile(code: str, refresh: int = 0):
    """基本信息 + 财务摘要 + 券商研报概述（缓存 24 小时）"""
    d = profile.profile(code, refresh=bool(refresh))
    if not d.get("basic") and not d.get("finance"):
        raise HTTPException(404, f"取不到 {code} 的档案数据")
    return {"code": 0, "data": d, "meta": _meta()}


# ---------------------------------------------------------------- 个股研究档案
# 注意：具体路径要先于 /api/research/{code} 声明，否则 status 会被当成 code 匹配。
@router.get("/research/status")
def research_status(code: str | None = None):
    """档案总览 / 单只生成状态（前端按需生成后轮询这里）"""
    import research
    s = research.status()
    if code:
        s["job"] = s["jobs"].get(code) or {}
        s["exists"] = os.path.exists(os.path.join(DATA_DIR, "research", f"{code}.md"))
    return {"code": 0, "data": s, "meta": _meta()}


@router.post("/research/{code}/refresh")
def research_refresh(code: str, force: int = 0):
    """按需生成 / 强制重建。后台线程执行，立即返回 queued。"""
    import research
    return {"code": 0, "data": research.generate_async(code, force=bool(force)),
            "meta": _meta()}


@router.get("/research/{code}")
def research_get(code: str):
    """读取落盘的六章档案（不联网、不调模型）"""
    import research
    return {"code": 0, "data": research.read(code), "meta": _meta()}
