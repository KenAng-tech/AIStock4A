"""
股票跟踪分析平台 · M0/M1 服务端（FastAPI）

职责（M1）：
  1. 读取 jobs/build_snapshot.py 产出的快照（M2 换成 MySQL 查询，接口契约不变）
  2. 对外提供 /api/* 只读接口
  3. 托管 frontend/ 单页前端

本文件只留服务骨架：环境引导、FastAPI 实例、CORS、BadParam 异常处理、首页、
静态托管与 router 挂载。业务端点已按域拆到 api/ 包（market / holdings /
tracking / news / autotrade / dragon / screens），共享常量与图表计算链在
api/_common.py；拆分是纯搬运，路径、方法、模型、校验与错误处理逐条不变。

启动（影子期默认 8100，生产 8000 全程不动）：
    cd backend && uvicorn main:app --port 8100
    浏览器打开 http://127.0.0.1:8100/
"""
from __future__ import annotations

# 必须最先执行：仓库根 .env 合进 os.environ，后面的 app_profile / storage_runtime
# 与各模块在导入期就读环境变量。真实环境变量优先，文件不覆盖已有值。
import env_loader
env_loader.load_env()

# 运维页只读静态快照（脱敏、不含密钥值）；失败静默降级，不影响服务。
import ops_config
ops_config.write_snapshot()

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import store        # noqa: F401  见下方说明：保留在 storage_runtime 之前导入
import profile      # noqa: F401
import tracking     # noqa: F401

# 读路径开关：默认 files 时这里什么也不做（零侵入）；STORAGE_READ=db 时
# 在进程启动阶段把文件数据自举进 SQLite，并把绿区模块的读函数接到 db.bridge。
# 绿区 6 个存储模块源码一行不改，sha256 仍与生产一致。
import storage_runtime
storage_runtime.install_from_env()

# 上面三个存储/引擎模块必须在 install_from_env() 之前完成导入（拆分前就是
# 这个顺序），所以在这里显式导入一次；api/ 各域模块随后复用已加载的实例。
import data_paths

HERE = os.path.dirname(os.path.abspath(__file__))
FRONTEND = os.path.abspath(os.path.join(HERE, "..", "frontend"))

app = FastAPI(title="股票跟踪分析平台 API", version="0.2.0")

# 跨域只放行本机自访问（前端由本服务托管，页面与 API 同源，正常使用不依赖 CORS）。
# 之前的 allow_origins=["*"] 会让任意恶意网页跨域读写本机接口（含持仓增删与
# 密钥配置联动），必须收紧。个别特殊部署需要额外来源时用 CORS_ALLOW_ORIGINS 配置。
_CORS_ORIGINS = [x.strip() for x in (os.environ.get("CORS_ALLOW_ORIGINS") or "").split(",")
                 if x.strip()] or [
    "http://127.0.0.1:8000", "http://localhost:8000",
    "http://127.0.0.1:8100", "http://localhost:8100",
    "http://127.0.0.1:8101", "http://localhost:8101",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

# 路径分量校验失败（../、斜杠等穿越输入）→ 统一转成 400，不暴露 500 堆栈
@app.exception_handler(data_paths.BadParam)
async def _bad_param_handler(request, exc):
    return JSONResponse(status_code=400,
                        content={"code": 1, "message": str(exc)})


@app.get("/")
def index():
    p = os.path.join(FRONTEND, "index.html")
    if not os.path.exists(p):
        return JSONResponse({"code": 404, "message": "frontend/index.html 不存在"}, status_code=404)
    # 页面迭代频繁：禁用缓存，确保浏览器每次都拿最新 HTML/JS，
    # 避免旧脚本 + 新接口/新数据结构组合导致的"图表空白"类问题。
    return FileResponse(p, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


if os.path.isdir(FRONTEND):
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


# ---------------------------------------------------------------- 业务域路由
# 原先散在本文件里的 80 余个 @app.get/post/... 端点，按业务域搬到 api/ 包，
# 每个模块导出自己的 APIRouter（prefix="/api"）。这里统一挂载；各域之间没有
# 路径前缀重叠（如 /api/holdings/* 与 /api/dragon/*），挂载顺序不影响匹配。
from api import autotrade as autotrade_api      # noqa: E402
from api import dragon as dragon_api            # noqa: E402
from api import holdings as holdings_api        # noqa: E402
from api import market as market_api            # noqa: E402
from api import news as news_api                # noqa: E402
from api import screens as screens_api          # noqa: E402
from api import tracking as tracking_api        # noqa: E402

for _domain_router in (market_api.router, holdings_api.router, tracking_api.router,
                       news_api.router, autotrade_api.router, dragon_api.router,
                       screens_api.router):
    app.include_router(_domain_router)


# ---------------------------------------------------------------- Key 自助配置
# 只有 POST 端点：影子差分按 openapi 的 GET 路由集合比对（见 tools/diff_apis.py），
# 纯 POST 不进那份清单，所以默认开启也不打破 32:32。HOST 非本机时 mount() 会
# 自行拒绝，避免写密钥的接口暴露到公网。设 CONFIG_API_ENABLED=0 可整体关闭。
if (os.getenv("CONFIG_API_ENABLED") or "1").strip().lower() not in ("0", "false", "no", "off"):
    try:
        import config_api
        config_api.mount(app)
    except Exception as _ce:                     # noqa: BLE001
        print(f"[config] 挂载失败，服务照常运行：{type(_ce).__name__}: {_ce}")


# ---------------------------------------------------------------- SSE 实时通道
# /api/stream：盘中把全市场实时聚合（指数+涨跌家数）推给所有订阅标签页，
# 上游请求收敛为服务端单生产者。挂载失败只降级为轮询，不影响 Web 服务。
try:
    import stream_api
    stream_api.mount(app)
except Exception as _se:                       # noqa: BLE001
    print(f"[stream] 挂载失败，前端自动退回轮询：{type(_se).__name__}: {_se}")


# ---------------------------------------------------------------- 阶段1：认证与多用户底座
# 默认宽松（AUTH_REQUIRED=0）：无 token 落 owner=default，现有前端零改动照常用。
# 挂载失败只降级认证，不影响 Web 服务；AUTH_ENABLED=0 可完全关闭（影子差分用）。
if (os.getenv("AUTH_ENABLED") or "1").strip().lower() not in ("0", "false", "no", "off"):
    try:
        import auth_api
        auth_api.mount(app)
    except Exception as _ae:                       # noqa: BLE001
        print(f"[auth] 挂载失败，服务照常运行：{type(_ae).__name__}: {_ae}")


# ---------------------------------------------------------------- 可选调度层
# 默认关闭：影子期不注册任何新路由，保证原有 32 个 GET 路由集合与响应逐字段一致。
# 设 SCHEDULER_ENABLED=1 才挂载 /api/jobs/*；启动失败也只降级调度，不影响 Web 服务。
# SCHEDULER_DRY_RUN 默认开，未显式关闭前不会真的抓行情或写业务数据。
if (os.getenv("SCHEDULER_ENABLED") or "").strip().lower() in ("1", "true", "yes"):
    try:
        from scheduler.api import mount as mount_scheduler, router as scheduler_router
        app.include_router(scheduler_router)
        mount_scheduler(app)
    except Exception as _e:                     # noqa: BLE001
        print(f"[scheduler] 挂载失败，服务照常运行：{type(_e).__name__}: {_e}")