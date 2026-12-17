"""SSE 实时推送通道：/api/stream（text/event-stream）。

解决的是「实时数据全靠前端逐票拉」的放大问题：N 个标签页 × M 只票 =
N×M 次外呼直打腾讯/东财。这里把上游请求收敛到**一个服务端生产者**：

  · 生产者任务（懒启动，最后一个订阅者断开即停）按节奏调
    api.market._market_live_payload()——它自带 ttlcache 10s TTL 与请求
    合并，所以 SSE 在推、页面同时手动刷新，上游也只被打一份；
  · 盘中 10s 一拍，非交易时段 120s 一拍并带 stale 标记（交易时段守卫，
    休市日/夜里不空打上游）；
  · 每个订阅者一个 asyncio.Queue（maxsize=4，满了丢最旧的），15s 无数据
    发 `: ping` 心跳注释防代理掐连接；EventSource 原生自动重连。

payload 与 GET /api/market/live 完全同构，前端拿哪条通道都一样渲染。
事件格式：event: market / data: {...}。认证与其它只读 GET 一致
（AUTH_REQUIRED 开启时的全局约束由外层负责，本端点不单独设卡）。
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, FastAPI
from fastapi.responses import StreamingResponse

router = APIRouter(prefix="/api", tags=["stream"])

# 单进程内的广播中枢：订阅者队列集合 + 唯一生产者任务。
# 本项目就是 uvicorn 单进程常驻，不引入跨进程复杂度；多 worker 部署时
# 每个 worker 各推各的，语义仍正确（只是上游请求 ×worker 数）。
_subscribers: set[asyncio.Queue] = set()
_producer: asyncio.Task | None = None

_INTERVAL_LIVE = 10.0        # 盘中推送节奏（秒）
_INTERVAL_IDLE = 120.0       # 非交易时段（秒）
_HEARTBEAT = 15.0            # 无数据时心跳间隔（秒）
_QUEUE_MAX = 4               # 慢订阅者积压上限，满了丢旧不丢新


def _market_payload() -> dict:
    """阻塞取数（urllib 直连上游），只允许在执行器线程里调用。"""
    from api.market import _market_live_payload
    return _market_live_payload()


async def _broadcast(msg: dict) -> None:
    for q in list(_subscribers):
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            # 慢订阅者：丢最旧的一条再放新的，保证他永远看到最新状态
            try:
                q.get_nowait()
                q.put_nowait(msg)
            except Exception:               # noqa: BLE001
                _subscribers.discard(q)


async def _producer_loop() -> None:
    loop = asyncio.get_running_loop()
    try:
        while _subscribers:
            try:
                data = await loop.run_in_executor(None, _market_payload)
            except Exception as e:           # noqa: BLE001
                # 上游全挂也保持通道活着：推错误摘要，前端自行降级轮询
                data = {"error": f"{type(e).__name__}: {e}", "stale": True}
            await _broadcast({"event": "market", "data": data})
            interval = (_INTERVAL_LIVE if (data or {}).get("session") == "盘中"
                        else _INTERVAL_IDLE)
            await asyncio.sleep(interval)
    finally:
        # 最后一个订阅者走了（或异常）：停生产者，下次连接再懒启动
        global _producer
        _producer = None


@router.get("/stream")
async def stream():
    """SSE 订阅端点。浏览器侧用 EventSource('/api/stream') 即可。"""
    q: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAX)
    _subscribers.add(q)
    global _producer
    if _producer is None or _producer.done():
        _producer = asyncio.create_task(_producer_loop())

    async def gen():
        try:
            # retry：断线后 EventSource 的重连等待毫秒数
            yield "retry: 3000\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=_HEARTBEAT)
                    payload = json.dumps(msg["data"], ensure_ascii=False,
                                         separators=(",", ":"))
                    yield f"event: {msg['event']}\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"       # 心跳注释，防反向代理空闲掐连
        finally:
            _subscribers.discard(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store",
                 "X-Accel-Buffering": "no"},   # nginx 不缓冲 SSE
    )


def mount(app: FastAPI) -> None:
    app.include_router(router)