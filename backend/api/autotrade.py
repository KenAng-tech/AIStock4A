"""自动交易配置 / 只读试算 / 手动触发 / 换仓提案 API。

参数接口只接受白名单字段（非密钥）；写接口不加 config_api._check_local 的
本机硬校验，理由见 autotrade_set_config 的注释。
"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException

from data_paths import safe_slug
from api._common import _meta

router = APIRouter(prefix="/api", tags=["autotrade"])


# ---------------------------------------------------------------- 自动交易配置
@router.get("/autotrade/config")
def autotrade_get_config():
    """自动交易参数（非密钥，可回显）；前端设置页回填用。"""
    import autotrade_config
    data = autotrade_config.load()
    # 附带当前生效单票金额（自动模式=总金额/数量），供前端实时核对，口径与建仓一致。
    data["effective_amount"] = autotrade_config.effective_amount_per_stock(data)
    return {"code": 0, "data": data, "meta": _meta()}


@router.post("/autotrade/config")
def autotrade_set_config(payload: dict = Body(...)):
    """修改自动交易参数：只接受白名单字段（非密钥），写入即生效。

    不加 config_api._check_local：那是给「写密钥」接口用的本机硬校验，
    request.client.host 只看直连 IP，生产经反向代理访问时会是网关 IP 而误判 403。
    本接口只写业务数值开关，与持仓/分组等其它写接口一致，访问边界交由外层网关控制。
    """
    import autotrade_config
    try:
        data = autotrade_config.save(payload)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"code": 0, "data": data, "meta": _meta()}


@router.get("/autotrade/preview")
def autotrade_preview(date: str | None = None):
    """只读试算：今天会买什么、哪些持仓会触发止损；不落盘、不改持仓。"""
    import autotrade
    if date:
        safe_slug(date, "日期")
    day = date or autotrade.market_date()
    return {"code": 0,
            "data": {"date": day,
                     "buy": autotrade.buy_a_grade(day, dry_run=True),
                     "sell": autotrade.check_and_sell(day, dry_run=True),
                     "swap": autotrade.load_swap(),
                     "swap_expire": autotrade.expire_swap(day, dry_run=True)},
            "meta": _meta()}


@router.post("/autotrade/run")
def autotrade_run(date: str | None = None, buy_only: int = 0, sell_only: int = 0):
    """手动触发一次自动交易（真实记账）。生产由 EOD 自动调；这里供补跑。

    直接同进程执行并返回与 preview 一致的 {buy, sell} 结构，前端才能读到
    made/sold 数量。旧实现走 handler 子进程、返回的是 {command, returncode,
    stdout_tail...} 诊断字典，前端读 d.buy 永远为空 → 误报「建仓 0 只」。
    主服务启动时已 storage_runtime.install_from_env() 装好 db 钩子，写入同样落库。
    """
    import autotrade
    if date:
        safe_slug(date, "日期")
    day = date or autotrade.market_date()
    out: dict = {"date": day}
    try:
        out["swap_expire"] = autotrade.expire_swap(day, dry_run=False)
        if not sell_only:
            out["buy"] = autotrade.buy_a_grade(day, dry_run=False)
        if not buy_only:
            out["sell"] = autotrade.check_and_sell(day, dry_run=False)
        out["swap"] = autotrade.load_swap()
        out["ok"] = True
    except Exception as e:                       # noqa: BLE001
        out["ok"] = False
        out["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    return {"code": 0, "data": out, "meta": _meta()}


@router.get("/autotrade/swap")
def autotrade_get_swap():
    """读取当前换仓提案（供页面提示用户确认）。"""
    import autotrade
    return {"code": 0, "data": autotrade.load_swap(), "meta": _meta()}


@router.post("/autotrade/swap/decision")
def autotrade_swap_decision(decision: str = "accept", date: str | None = None):
    """用户确认换仓：decision=accept 执行 / dismiss 保持不动（当日锁定）。"""
    import autotrade
    if decision not in ("accept", "dismiss"):
        raise HTTPException(400, "decision 只能是 accept 或 dismiss")
    if date:
        safe_slug(date, "日期")
    return {"code": 0,
            "data": autotrade.apply_swap(date or autotrade.market_date(),
                                         decision=decision, dry_run=False),
            "meta": _meta()}
