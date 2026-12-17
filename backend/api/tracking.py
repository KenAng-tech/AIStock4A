"""持仓跟踪 API：跟踪方案生成 / 启停 / 频率 / 期次回填 / 手动跑一期。

频率只能选预设档（_TRACK_KINDS 与 tracking.FREQ_PRESETS 对齐）；手动跑一期
只负责起子进程「点火」，进度由 /runs 轮询。
"""
from __future__ import annotations

import os
import time as _time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import profile
import tracking

from api._common import HERE, _meta, _resolve_name

router = APIRouter(prefix="/api", tags=["tracking"])


# ---------------------------------------------------------------- 持仓跟踪
class TrackingIn(BaseModel):
    action: str = "plan"                     # plan | activate
    plan: dict | None = None
    frequency: dict | None = None
    dimensions: list | None = None


class TrackingPatch(BaseModel):
    status: str | None = None                # active | paused | stopped
    frequency: dict | None = None


# 频率白名单：用户只能选预设档，不能塞任意 rrule/cron（否则自定义频率负担失控）。
# 与 tracking.FREQ_PRESETS 的 kind 对齐；event 由 EOD 巡检兜底，不注册 cron。
_TRACK_KINDS = {"daily", "weekly", "twice_weekly", "biweekly",
                "monthly", "yearly", "event"}


def _check_frequency(freq: dict | None) -> None:
    if not freq:
        return
    kind = str(freq.get("kind") or "").strip().lower()
    if kind and kind not in _TRACK_KINDS:
        raise HTTPException(400, f"跟踪频率只能是 {sorted(_TRACK_KINDS)} 之一")


@router.get("/tracking")
def tracking_list():
    """哪些持仓股已启动跟踪（持仓表用）"""
    return {"code": 0, "data": tracking.list_all(), "meta": _meta()}


@router.get("/tracking/{code}")
def tracking_detail(code: str):
    meta = tracking.load(code)
    periods = tracking.period_list(code)
    if not meta:
        raise HTTPException(404, f"{code} 尚未启动跟踪")
    # 环比 / 口径分段 / 健康度都在读接口现算：历史期次已落盘，改口径不能污染历史
    dec = tracking.decorate(meta, periods)
    try:
        import ai as _ai
        llm_ok = bool(_ai.config())
    except Exception:
        llm_ok = False
    job = None
    try:
        import tracking_jobs
        from scheduler.core import get_scheduler
        jd = get_scheduler().state.get_def(tracking_jobs.job_id(code))
        if jd:
            # job_defs.cron 统一存**标准 crontab 口径**（1=周一 … 5=周五），
            # 与 builtin/APScheduler 两个后端都对齐（APScheduler 侧在
            # backends.crontab_to_apscheduler 里映射）。所以这里直接用
            # scheduler.cron.next_fire 算，不要再套 APScheduler 的
            # from_crontab —— 那是 0=周一，会把「每周一 08:20」显示成周日。
            from scheduler.cron import next_fire
            nxt = next_fire(jd["cron"])
            job = {"id": jd["id"], "cron": jd["cron"],
                   "enabled": jd.get("enabled"),
                   "next": nxt.strftime("%Y-%m-%d %H:%M") if nxt else None}
    except Exception:
        pass
    return {"code": 0, "data": dict(
        meta=meta, periods=dec["periods"], cohorts=dec["cohorts"],
        since=dec["since"], cohort_count=dec["cohort_count"],
        # 后端产出通道的现场：最近一次跑了什么、模型配没配、历史诊断
        run=tracking.latest_run(code), runs=tracking.runs(code, 5), llm=llm_ok,
        job=job,
    ), "meta": _meta()}


@router.post("/tracking/{code}")
def tracking_post(code: str, body: TrackingIn):
    """action=plan 生成方案草案；action=activate 保存并启用"""
    prof = profile.profile(code)
    name = _resolve_name(code) or (prof.get("basic") or {}).get("name") or code
    if body.action == "plan":
        plan = tracking.build_plan(code, name, prof)
        return {"code": 0, "data": plan, "meta": _meta()}

    _check_frequency(body.frequency)
    # 多用户上限：每个用户最多跟踪 5 只（已激活的才算，停用的不占名额）。
    # 用 tracking.list_all() —— db 档下它按请求 owner 隔离，天然只数当前用户。
    active_count = sum(1 for row in (tracking.list_all() or {}).values()
                       if (row.get("status") or "active") == "active"
                       and row.get("code") != code)
    if active_count >= 5:
        raise HTTPException(400, "最多同时跟踪 5 只，请先停止其它跟踪再启动")
    plan = body.plan or tracking.build_plan(code, name, prof)
    plan.update(code=code, name=plan.get("name") or name, status="active")
    if body.frequency:
        plan["frequency"] = body.frequency
    if body.dimensions:
        plan["dimensions"] = body.dimensions
    plan.setdefault("automation", dict(id=None, state="pending_agent"))
    saved = tracking.save(plan)
    # 只有显式点「启动跟踪」才会走到 activate，这里才登记定时任务。
    # 失败不回滚方案：方案本身有效，运维能从 /api/jobs 补登记。
    try:
        import tracking_jobs
        tracking_jobs.upsert(code)
    except Exception as e:
        print(f"[tracking] 定时任务登记失败 {code}: {type(e).__name__}: {e}")
    return {"code": 0, "data": saved, "meta": _meta()}


@router.patch("/tracking/{code}")
def tracking_patch(code: str, body: TrackingPatch):
    meta = tracking.load(code)
    if not meta:
        raise HTTPException(404, f"{code} 尚未启动跟踪")
    if body.status:
        meta["status"] = body.status
    _check_frequency(body.frequency)
    if body.frequency:
        meta["frequency"] = body.frequency
    saved = tracking.save(meta)
    if body.frequency:
        try:
            import tracking_jobs
            tracking_jobs.upsert(code)       # 改频率要同步改专属 job 的 cron
        except Exception as e:
            print(f"[tracking] 更新定时任务失败 {code}: {type(e).__name__}: {e}")
    return {"code": 0, "data": saved, "meta": _meta()}


@router.delete("/tracking/{code}")
def tracking_delete(code: str):
    if not tracking.remove(code):
        raise HTTPException(404, f"{code} 尚未启动跟踪")
    stopped_job = False
    try:
        import tracking_jobs
        stopped_job = tracking_jobs.remove(code)   # 取消跟踪 = 同时撤掉定时 job
    except Exception as e:
        print(f"[tracking] 撤销定时任务失败 {code}: {type(e).__name__}: {e}")
    return {"code": 0, "data": dict(stopped=code, job_removed=stopped_job,
                                    index=tracking.list_all()), "meta": _meta()}


class BackfillIn(BaseModel):
    weeks: int = 8
    force: bool = False


@router.post("/tracking/{code}/backfill")
def tracking_backfill(code: str, body: BackfillIn):
    """首期回填：按方案维度补最近 N 期（只补能从历史数据算出的维度）"""
    if not tracking.load(code):
        raise HTTPException(404, f"{code} 尚未启动跟踪")
    from jobs.backfill_tracking import backfill
    made = backfill(code, body.weeks, body.force)
    return {"code": 0, "data": dict(made=made, periods=tracking.period_list(code)), "meta": _meta()}


# ---- 跟踪期：后端自己跑（不再依赖会话侧自动化） ----
_TRACK_RUNNING: dict[str, float] = {}


class RunIn(BaseModel):
    force: bool = False


@router.post("/tracking/{code}/run")
def tracking_run(code: str, body: RunIn | None = None):
    """手动跑一期。后台起子进程，立刻返回，结果由 /runs 轮询。

    同步跑会让浏览器等到 http 超时（一层检索就要 10~20 秒，四层跑满可能一分钟），
    所以这里只负责「点火」，进度看 runs 记录。
    """
    if not tracking.load(code):
        raise HTTPException(404, f"{code} 尚未启动跟踪")
    import subprocess
    import sys
    now = _time.time()
    last = _TRACK_RUNNING.get(code) or 0
    if now - last < 120:
        return {"code": 0, "data": dict(started=False, reason="上一次还在跑，稍等",
                                        since=int(now - last)), "meta": _meta()}
    args = [sys.executable, "-m", "jobs.tracking_review", "--code", code]
    if body and body.force:
        args.append("--force")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        subprocess.Popen(args, cwd=HERE, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        raise HTTPException(500, f"启动失败：{type(e).__name__}: {e}")
    _TRACK_RUNNING[code] = now
    return {"code": 0, "data": dict(started=True, command=" ".join(args)), "meta": _meta()}


@router.get("/tracking/{code}/runs")
def tracking_runs(code: str, limit: int = 8):
    if not tracking.load(code):
        raise HTTPException(404, f"{code} 尚未启动跟踪")
    return {"code": 0, "data": dict(runs=tracking.runs(code, limit),
                                    latest=tracking.latest_run(code)), "meta": _meta()}
