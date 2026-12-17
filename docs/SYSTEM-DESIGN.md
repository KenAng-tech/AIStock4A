# SYSTEM-DESIGN · 架构与算法详设

> 本文描述 AIStock4A 的整体架构、核心算法口径与关键设计决策。
> 代码为唯一事实源，本文与代码冲突时以代码为准（欢迎提 PR 修正本文）。

## 1. 定位

**盘后批处理管道 + 只读查询看板**。每日收盘后对 A 股四大指数与申万二级板块跑
温斯坦阶段 / 利弗莫尔关键点计算，产出快照供前端展示；提供持仓跟踪、关注池、
异动、资讯等辅助复盘能力。不做实时行情推送，不接券商下单（自动交易仅本地模拟记账）。

## 2. 总体架构

```
frontend/index.html（单页 6 页签）+ config/jobs/ops/autotrade 运维页
        │ 同源 fetch /api/*
backend/main.py（FastAPI；按域拆分为 backend/api/ 各 APIRouter，
│               auth_api / config_api / scheduler.api 同样以 router 挂载）
        │
storage_runtime ── 读路径开关 STORAGE_READ=files|db
        │            files(JSON) 为权威副本；db(SQLite) 仅为读视图
data/ ── "文件即数据库"：portfolio/（用户持仓）、snapshot/（每日快照）、logs/
        │
jobs/ ── 盘后管道（eod.py 编排，子进程逐段执行，退出码 0/1/2）
  ├─ 常驻链路：fetch_daily / fetch_sector_klines / fetch_members /
  │            build_snapshot / build_focus_pool / snapshot_pnl /
  │            autotrade_daily / build_research / fetch_news / news_judge …
  └─ oneoff/：一次性回补与修复脚本（不在管道与调度链路里，手动执行）
datasource/ ── 取数层：腾讯行情 / 东财资金流（三层降级）/ 板块成员 / 证据链
engines/ ── 纯算法（无 IO）：温斯坦阶段 / 利弗莫尔关键点 / 周期聚合 / 图表装配
producers/ ── AI 解读四档：rule / llm_direct / agent / manual
contracts/ ── pydantic 契约 + 落盘前校验（防幻觉闸门）
scheduler/ ── 双后端调度（APScheduler / 标准库），交易日历，启动追补
```

### 目录职责速查

| 目录 | 职责 | 关键约束 |
|---|---|---|
| `backend/engines/` | 纯算法 | 禁止 IO / 联网；输入输出均为普通 dict/list |
| `backend/datasource/` | 取数与降级 | 每个源都有回退路径；失败显式标注 |
| `backend/jobs/` | 批处理 | 以子进程运行，stdout 逐行透传进 EOD 日志 |
| `backend/contracts/` | 产出闸门 | AI 产出必须过校验才落盘，失败退规则档 |
| `backend/db/` | SQLite 存储层 | 只在 `STORAGE_READ=db` 时启用 |
| `tests/` | 引擎回归 | 黄金样本 + 性质断言，零第三方依赖 |

## 3. 数据流

1. **抓取**：`jobs/fetch_daily`（指数/个股日 K）、`fetch_sector_klines`（板块日 K）、
   `fetch_members`（东财 BK 行业成分股，当日缓存复用）写入 `data/raw/`。
2. **快照**：`jobs/build_snapshot` 调 `engines/` 计算阶段/关键点，产出
   `data/snapshot/*.json`（signals / alerts / holdings 视图 / charts 等）。
3. **解读**：`build_cases` / `news_judge` 等把规则或 LLM 产出过 `contracts/` 校验后落盘。
4. **服务**：`main.py` 只读快照与 JSON；`STORAGE_READ=db` 时读函数运行期改走 SQLite。
5. **编排**：`jobs/eod.py` 顺序拉起上述步骤；调度器（`SCHEDULER_ENABLED=1` 时）
   按交易日历定时触发，`SCHEDULER_DRY_RUN=1` 只记运行态不真抓数。

## 4. 核心算法口径

### 4.1 温斯坦阶段（`engines/stage.py`）

无记忆、逐日可回放的判定树（日线口径，唯一口径来源）：

```
if close > MA250:
    if slope_5w > 0.3:                       # 年线明确上行
        align & rs60>0        -> S2标准（MA30>MA60>MA120>MA250 且跑赢基准）
        close>=MA30 & close>=MA60 -> S2发展
        else                  -> S2回调
    elif slope_5w >= -0.3:                   # 年线走平
        dist52>=-8 & dev30>0 & dev60>0 -> S2突破
        dev30<0 & dev60<0              -> S3
        else                           -> S1末临界
    else:                                    # 年线明显下行
        dev30>0 & dev60>0 & chg20>0    -> S2尝试
        else                           -> S3
else:
    close > MA120 -> S1末（dev250>-7 且 chg20>0）否则 S1
    else          -> S4
```

参数：`SLOPE_UP=0.3`、`SLOPE_FLAT=-0.3`、`DIST52_NEAR=-8`、`DEV_NEAR=-7`，
年线 250 日、斜率回看 25 日（5 周）。`extract_transitions` 提取阶段切换事件
（`min_hold=3` 为确认口径），`confirmed_sub` 供 UI 徽标做 n 日确认防抖动。

### 4.2 利弗莫尔六档记录（`engines/livermore_key.py`）

原书未给「自然 vs 次级」的可执行判据，本模块实现两种候选口径对照：

- **pos（位置口径）**：创新高/新低才进趋势列；逆向高点越过上一个同向摆动点 → 自然，否则次级；
- **amp（幅度口径）**：逆向幅度 ≥ 2×thr → 自然，≥ thr → 次级。

共同基础：ZigZag 摆动点（thr = 1.2×ATR20 逐日自适应）；幅度 < thr 的逆向波动视为噪音；
每次换列，离开那列的最后一条价格划线为该列关键点。末端未确认极值以 `tentative` 输出，
避免最后一段单边行情丢失。`trade_signals` / `pair_trades` / `trade_stats` 在其上
做严格 point-in-time 的信号与配对统计。

### 4.3 回归保障（`tests/`）

`tests/test_engines_golden.py`：黄金样本（`tests/golden/engines_golden.json`，
由 `tests/make_golden.py` 从当前实现生成冻结）+ 性质断言（趋势方向→阶段大类、
确定性、枚举合法、ZigZag 交替）。零第三方依赖，`python tests/test_engines_golden.py`
直接跑。改引擎后测试失败 = 先 diff 黄金文件确认行为变化，再决定是否刷新。

## 5. 存储设计

### 5.1 文件即数据库（默认）

`data/` 下 JSON 即权威数据。理由：目标用户双击 `start.bat` 本地跑，零运维；
JSON 可读、可手改、可 git 管理样例。持仓每次写入保留最近 30 份带时间戳备份
（`data/portfolio/backup/`）。

### 5.2 SQLite 读路径（`STORAGE_READ=db`）

`storage_runtime.install_from_env()` 在启动阶段把文件数据自举进 SQLite，
**运行期替换**绿区存储模块的读函数（14 读 + 12 写包装），绿区源码保持不动；
文件仍是权威副本与回滚点，每次写完把对应表整表同步回库。任何一步失败打告警
回退 files（`STORAGE_STRICT=1` 直接抛错），绝不产出「半库半文件」。
MySQL/PostgreSQL 仅接口骨架，选中明确报错不静默降级。

## 6. AI 层与防幻觉契约

- **四档产出**（`producers/`）：rule（无 Key 也能出的规则版）/ llm_direct /
  agent / manual，界面按档位降级展示。
- **三份契约**（`contracts/models.py`，schema 导出至 `docs/contracts/`）：
  ai_brief / digest / news_patch。
- **落盘前校验**（`contracts/validate.py`）：
  1. `[依据:字段]` 必须能在证据包里解析到非 null 值；
  2. 文本中每个数字必须能在证据包或检索 snippet 中找到（允许 ±0.01、1% 相对
     误差与万/亿/百分比换算；日期时刻不参与核对）；
  3. 买卖建议词一律拒绝；confidence=low 时禁「确认/必然」等强断言；
  4. 检索 snippet 命中 prompt-injection 模式整条拒绝。
  校验失败退规则档或整条跳过并记录原因，绝不静默落盘。

## 7. 调度器

双后端：装了 APScheduler 用之，否则退回标准库 timer。交易日历判断、启动追补
（错过的工作日补跑）、自定义任务热增删。默认 `SCHEDULER_ENABLED=0`、
`SCHEDULER_DRY_RUN=1`，确认无误再放开。

## 8. 多用户与认证（v2）

JWT + PBKDF2 口令散列认证（`backend/auth.py` / `auth_api.py`，前端 `frontend/auth.js`
登录注册弹窗）；数据按 owner 隔离（`owner_kv.py`），持仓等写接口精准防护，
调度器按 owner 隔离任务。历史数据用 `tools/migrate_owner_data.py` 迁移。

## 9. 安全设计

- CORS 只放行本机来源（曾为 `*`，因任意网页可跨域读写本机接口而收紧）；
- 密钥自助配置接口仅 POST 且强制本机，回显只给「前6…后4」掩码，
  密钥落 `data/.secrets/`（gitignore）；
- `.env` 永不入库；`ops_config` 运维快照脱敏不含密钥值；
- AI 产出的合规词/injection 闸门见 §6。

## 10. 验收与自检

`tools/verify*.py` 系列离线自检：安装自检（`--offline` 不联网不写数）、
存储对账（verify_storage）、调度（verify_scheduler）、产出档（verify_producers）、
接线（verify_wiring）、密钥连通（verify_keys_live）、认证（verify_auth）、
owner 隔离（verify_owner_isolation）、写防护（verify_write_guard）。
`main.py` 暴露 boot_at/code_at 用于分辨「代码改了但进程没重启」。

## 11. 关键设计决策记录

| 决策 | 理由 |
|---|---|
| 文件即数据库为默认 | 散户本机部署零运维；JSON 可读可回滚 |
| db 只切读路径、运行期替换函数 | 绿区模块零改动可回退；失败自动降级 |
| eod 用子进程编排而非线程 | 段间故障隔离；stdout 逐行透传保进度可见 |
| AI 产出必须过契约才落盘 | 数字可溯源、建议词拒绝、injection 整条丢弃 |
| 规则档永远可用 | 无 Key 用户也能完整跑通全链路 |
| 调度默认关 + DRY_RUN 默认开 | 防止用户升级后被动产生意外写入 |
| 引擎纯函数化 + 黄金样本回归 | 算法改动可回放、可 diff、可评审 |