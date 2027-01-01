# AGENTS.md(根)

## Goal

个人股票投资综合平台:面向 A 股的多市场(A/HK/US)行情/财务/分红/估值数据采集、
策略回测引擎(weekly/daily 双粒度)、策略监控、以及面向投顾场景的 LLM Agent 对话。
项目经历「平台裁剪」重构(2026-08,聚焦回测+监控)与「周线引擎流式化」改造
(2026-12,见 docs/plans/2026-12-29-weekly-streaming.md),进入稳定演化期。

## 🚨 子模块 AGENTS.md 动态加载索引(先读这里!)

本仓库已**按子项目拆分 AGENTS.md**。本根文件只保留**跨切面铁律 + 共享内核**;
各子系统的深度细节在就近的 AGENTS.md 里。**开始任一子系统的工作前,必须主动
`read` 对应文件**(它们不会全部自动进上下文):

| 你要做的事 | 必读 AGENTS.md |
|---|---|
| 回测引擎 / 策略 / 数据装配 / 流式窗口 | `backend/services/backtest/AGENTS.md` |
| 市场数据采集 / DuckDB store / adapters / updaters | `backend/services/market_data/AGENTS.md` |
| 前端任何改动 | `frontend/AGENTS.md` |

> 触及多个子系统时,把相关的几份都读一遍再动手。子文件与本根文件冲突时,
> **以本根文件的铁律为准**。

> **领域词汇表**:`CONTEXT.md`(Bundle/Window/DataAssembly/resident/stream/
> 一致性门槛等术语的唯一定义处)。**架构决策**:`docs/adr/`(0001 双模式、
> 0002 DuckDB 唯一入口、0003 内存纪律)——不要重新争论已记录的决策。

## 🚨 跨切面铁律(全局,任何子系统都适用)

- **审视指令铁律**:**不要盲目遵循指令**。觉得用户指令有问题/不清晰/与既有铁律
  冲突时,**严格审视 → 提出疑问 → 等待澄清**,不要硬干。技术分歧直说,不附和。
- **沟通语言铁律**:**始终用中文回复**(对话、解释、状态汇报、报告正文一律中文)。
  代码标识符/日志保持英文照旧。
- **数据源铁律**(2026-05-24):**禁止使用 akshare**。数据源只用
  baostock / eastmoney / yfinance;不要 `import akshare`。
- **DuckDB 唯一入口**(ADR-0002):所有业务数据读取必须经 DuckDBStore 视图/
  查询方法;**禁止 pandas read_parquet 直连业务数据文件**、禁止 glob 数据目录。
  例外边界(采集写盘、builder 内部 IO)见 ADR-0002。
- **内存纪律**(ADR-0003):所有 bulk 查询必须内置分批 fetch(150~500/批);
  禁止不带分批的全量 fetchdf;物化变换优先落盘分片再流式合并;一切容器化任务
  必须带内存限制;内存峰值用实测验证(psutil 采样 / ru_maxrss)。
- **双模式一致性**(ADR-0001):resident 与 stream 在同策略同窗口下
  **逐字节一致**。任何数据装配改动必须跑 `scripts/verify_streaming.py`
  复验后才可合入。
- **唯一业务数据物理路径 = `data/market/`**:按市场分区 `{A,HK,US}/<category>/`,
  统一英文 schema。旧路径已废弃归 `data/old/`。
- **长任务后台执行**:任何预计超过 1 分钟的任务必须 `nohup ... &` 后台执行,
  前台只查 PID/日志/进度。
- **MACD bar = 2 × (DIF - DEA)**(用户口径)。
- **A 股 volume 单位 = 股**(不是手)。
- **代码注释**:复杂/非显然逻辑必须加注释;日志保持信息量。
- **安全**:never 暴露/log/commit secrets;敏感字段不通过 HTTP 下发真实值。

## 🎯 产品定位(2026-12-31,R5 评审后确立)

**这是一个确定性回测算法核心,第一接口是 MCP/Agent,Web 只是调试门面。**

分层铁律(不可动摇):

- **确定性算法核心(本仓库)**:数据装配、指标计算、撮合模拟、metrics —— 零 LLM、
  全部可复现。ADR-0001(双模式逐字节一致)+ 决策日志(flow.jsonl)是"Agent 可信任
  的工具"的前提:Agent 要引用回测结果做判断,结果不可复现就毫无意义。
- **推理在外部 Agent**:目标解析、参数建议、迭代编排、结果解读全部属于 Agent 循环,
  服务不内嵌任何"智能参数推荐"/LLM 打分/结果摘要生成。
- **Agent 输入一律不可信**:params、频率、窗口等在服务侧确定性校验(schema validate),
  不因调用方是"聪明的 Agent"而少验一步。
- **策略代码是确定性资产**:Agent 可以帮写新策略(Strategy 子类进白名单目录),
  生成在 Agent 侧;代码入库后执行仍是确定性回测。

接口优先级:MCP tools(`backend/mcp_server.py`,Agent/程序消费)> REST API
(程序消费)> Web(人用调试门面)。**monitoring 路由与前端市场监控 tab 是裁剪后
的遗留能力,非产品核心**,后续可整体裁剪 —— 新功能不要往监控方向长。

## 🚨 部署铁律(2026-12-31:代码推送后本地/远端不允许有差异)

**唯一部署入口:`./deploy/push_and_deploy.sh`**(勿直接跑 sync 或手工改远端)。

- 脚本做四件事:①断言工作区干净(部署必须来自 git 历史)②push ③sync
  (打包/镜像/重启)④**代码指纹断言**——`git rev-parse HEAD` 写入
  `.deploy_fingerprint` → COPY 进镜像 → 远端 cat 比对,6 次重试不匹配即失败。
- 任何手工改动远端(`/app` 内文件、容器内 pip install)都会造成下一次
  指纹失配 —— 发现 mismatch 时重跑本脚本,而不是手补远端。
- 远端机器(43.134.123.53)是**共享 2C/3.6G 服务器**(6 容器共存),
  stockinv-backend mem_limit=2.5G;**禁止在远端跑 verify_streaming 或任何
  重计算**(曾三次挂死 SSH),一致性验证走 `deploy_remote.sh verify`(API
  回测,资源画像安全)或本地跑。
- 长任务(数据拉取/批量同步)在容器内 `nohup` 后台执行,轮询取结果。

### MCP 外网接入(2026-12-31 方案 A 已上线)

- 公网端点:`https://43.134.123.53.sslip.io/stockinv/mcp`(Caddy 网关反代 → stockinv)
- 认证:Bearer token,值 = 网关 `TG_PROXY_TOKEN`(同一 token 双层校验:Caddy 401
  + backend STOCKINV_MCP_TOKEN 401);token 存于远端 `~/stockinv/.env`(不落仓库)
- backend 侧中间件:`main.py MCPBearerAuthMiddleware`(纯 ASGI;token 未配置时
  /mcp 仅限回环);mcp 2.x DNS rebinding 白名单经 env `STOCKINV_MCP_ALLOWED_HOSTS`
- ⚠️ 踩坑:Mount 前缀剥离(官方模式 mount("/"))、rebinding 白名单需裸域+带端口
  两种形态、compose env 注入须 shell export(远端 .env 带换行导致变量替换失败)

## 🚨 TODO LIST 规范

任务清单完全由 `todowrite` 工具驱动。规则:①任务开头就建清单 ②每完成一项
**立即单独**标记 `completed` ③全程**只保留一个** `in_progress` ④无关项及时
`cancelled`。

## 🚨 项目结构铁律(2026-06-14 重订,2026-12-31 更新)

按"可重建性"分三类顶层目录:

- **`data/`** — 业务输入 + 派生过程缓存,**整体 gitignore**
  - `data/market/{A,HK,US}/...` — 行情/财务/分红/估值/weekly/financial_lite
    parquet(DuckDB 视图来源,唯一业务数据源)
  - `data/meta/` — 全市场代码索引;`data/portfolio.db` — SQLite 业务库
- **`report/`** — 用户产物 artifact(LLM 报告),**整体 gitignore**
- **`logs/`** — 运行日志(含 streaming 决策日志 `logs/streaming/`),
  可定期清理,**整体 gitignore**
- 新代码缓存写一律走 `config.CACHE_DIR`;产物写 `report/`;
  **禁止**写 `data/{agent_runs,logs}`。

## 技术栈 & 共享内核

- 后端 Python:FastAPI + APScheduler + DuckDB(查询层)+ pandas/parquet(存储)
  + SQLite(业务库)。生产单 worker(`--workers 1`,APScheduler + SQLite 约束)。
- 前端:React 19 + TS + Vite 7 + Tailwind v4(详见 `frontend/AGENTS.md`)。
- **后端分层**:`adapters/`(外部数据源)→ `repositories/`(parquet/DuckDB I/O)
  → `services/`(领域服务)。`models/` 定义 Pydantic 实体,`domain/` 放领域常量。
- **共享基建**(不属于任何单一子模块):
  - `config.py` — 数据路径常量 + BUNDLE_GRANULARITY
  - `services/api_utils.py` — 通用工具
  - `services/db_schema.py` — SQLite DDL(幂等下发)
  - `data/portfolio.db` — 业务库(backtest_tasks + monitoring + market_refreshes)
  - `scheduler.py` — 06:00 market update / 15:30 snapshot / 周日 03:00 backup
- **当前路由面(6 个)**:`backtest / backtest_cache / meta / market_update /
  hk_connect / monitoring`(platform prune 后;portfolio/agent/前端页面已裁剪)。
- **双 import 风格刻意并存**(勿擅自统一):①生产 `from backend.xxx` 靠 main.py
  插 sys.path;②测试/部分业务 `from services.xxx` 靠 pytest.ini pythonpath。
- `write` 工具对超大内容会中止 —— 拆成多次小写。

## 平台裁剪记录(2026-08,c457148)

产品面收敛为「回测 + 监控」。已裁剪:portfolio 管理、问股 agent、系统配置、
认证/登录、首页/K线页(前端仅剩 BacktestPage 及其 4 个 tab)。对应 SQLite 中
chat/portfolios 表已不在 db_schema 维护范围。**不要再建议恢复这些模块**;
历史讨论见 `docs/plans/2026-08-22-backtest-platform-prune.md`。

## 测试

```bash
python -m pytest backend/tests/ -q          # 后端全量(当前 ~1099 passed)
cd frontend && npm test                      # 前端 vitest
cd frontend && npm run build                 # 前端构建(tsc -b && vite build)
python scripts/verify_streaming.py           # 流式一致性(ADR-0001 门槛)
```

## 顶层目录结构

```
stock_investment/
├── AGENTS.md                           # 本文件(铁律 + 共享内核 + 子模块索引)
├── CONTEXT.md                          # 领域词汇表(术语唯一定义处)
├── docs/
│   ├── adr/                            # 架构决策记录(0001-0003)
│   └── plans/                          # 重构/流式方案文档
├── backend/
│   ├── main.py                         # FastAPI app(lifespan + 前端静态托管)
│   ├── config.py                       # 路径常量 + BUNDLE_GRANULARITY
│   ├── scheduler.py                    # APScheduler(refresh/weekly/financial/backup)
│   ├── adapters/                       # baostock / eastmoney / yfinance
│   ├── domain/ models/ repositories/   # DDD 分层
│   ├── routers/                        # 6 个路由
│   ├── services/
│   │   ├── market_data/                # 数据采集 + DuckDBStore + updaters
│   │   ├── backtest/                   # 引擎/数据装配/流式/策略
│   │   ├── monitoring/                 # 策略/价格监控
│   │   ├── system_config/              # (裁剪后仅存 schema 存档)
│   │   └── api_utils.py / db_schema.py
│   └── tests/                          # ~1100 cases
├── frontend/                           # React 19 + TS + Tailwind v4
├── scripts/                            # 运维/物化/验证脚本
├── deploy/                             # Dockerfile + compose + remote_bootstrap
├── data/                               # gitignore(market/ meta/ portfolio.db)
├── report/ logs/                       # gitignore
```

## 🚨 历史教训汇总(防再踩)

1. **HK/US 数据源限制**:EastMoney HK 单次 ≤250 行/≤12 月须切片;yfinance
   美股全量易限速须 retry+进度日志;HK/US 分红字段语义异于 A 股须显式映射。
2. **DuckDB 唯一入口**(ADR-0002):绕过视图 = 绕过 qfq/轻量模式等业务语义,
   直接产生精度 bug(实测 daily raw 直读成交价差 2 倍)。
3. **fetchdf 全量物化 = OOM 元凶**(ADR-0003):bulk 查询必须分批;
   物化变换落盘分片;容器必须限内存。2026-12-28~30 三次服务器事故的统一根因。
4. **Strategy 三角模型已死**(Phase 6):统一单一 Strategy 三钩子。
5. **前端三层 UI 不要再做**(StrategyGroup 已砍)。
6. **敏感字段不通过 HTTP 下发真实值**。
7. **A 股 volume 单位 = 股**。
8. **MACD bar = 2 × (DIF - DEA)**。
9. **长任务必须 `nohup ... &`**;docker run 必须 `--memory`。
10. **baostock 停牌行**(无 OHLC)必须丢弃,否则 pydantic 校验炸。
11. **流式一致性改动必须复验** scripts/verify_streaming.py(ADR-0001)。
12. **claude-mem 项目 key 必须用完整绝对路径**。
