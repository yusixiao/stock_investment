# CONTEXT.md — 领域词汇表

> 本文件是项目的 Ubiquitous Language(统一语言)。命名新 module、写注释、
> 讨论架构时使用这里的术语;术语定义变化时同步更新本文件。

## 市场(Market)

- **A 股 / HK / US** — 三个数据市场。低内存部署(见 ADR-0001)仅覆盖 A 股。
- **CSI300** — 沪深300 指数,index_timing(regime 择时)的数据源,物理文件
  `data/market/A/index/CSI300.parquet`。

## 数据底座(Data Foundation)

- **raw parquet** — 采集层落盘的原始数据:`data/market/{market}/daily|adjust_factor|
  dividend|financial/...`。daily raw **未复权**;A 股 indicator raw 含 100+ 拼音列。
- **financial_lite** — 财务投影单文件(`data/market/A/financial_lite/{table}.parquet`),
  由 raw 财务(5858 文件 × ~200 列 schema 不齐)抽取业务列生成。存在动机见 ADR-0003。
- **valuation_weekly** — 周采样估值单文件(周五 as-of),由日级估值分批采样物化。
  内存纪律见 ADR-0003。

## 数据访问(Data Access)

- **DuckDBStore** — 唯一业务数据入口(见 ADR-0002):视图 DDL + 批量查询。
  内部又分:视图创建(_setup_views 系列)、通用 bulk 查询(query_*_bulk)、
  问股 section adapter(AskStockReader,计划拆出)。
- **分批 fetch(batched fetch)** — 全量 fetchdf 会一次物化几十万~上千万行,
  是服务器 OOM 的主要来源(见 ADR-0003)。所有 bulk 查询必须支持按 symbol
  子集分批,批间释放。

## 回测数据装配(Backtest Data Assembly)

- **Bundle(MarketBundle)** — 常驻内存的全市场数据集合(stock_data + weekly +
  monthly + valuation + 财务 4 表)。resident 模式一次装配、长期持有。
- **BundleCache** — Bundle 的生命周期管理:异步加载、generation(世代计数)、
  invalidate(失效)、stale(旧数据兜底)、进度上报。threading 协议内化于此。
- **BundleSlicer(SlicedBundle)** — 从 Bundle 按 symbols + 日期区间切片,
  iter_start/iter_end 限定引擎迭代窗口。
- **Window(StreamWindow)** — 流式模式的时间窗:主窗 + 预热缓冲(覆盖策略
  max_lookback_periods)。切窗点必须对齐调仓周期首点(否则 screener_cache
  在 period 中段断裂)。
- **DataAssembly** — 数据装配的单一实现:分批 DuckDB 查询 → qfq 复权 →
  fp32 降精度 → 估值 as-of 采样 → weekly/monthly 聚合 → 指标预计算。
  resident(BundleCache)与 streaming(WindowProvider)两个 adapter 消费同一实现。
- **指标预计算(indicators)** — ma5/10/20/30、ema12/26、MACD(bar=2×(DIF-DEA))、
  vol_ma、ret_1、vol_20d,由 `compute_indicators` 追加列。

## 执行模式(Execution Modes)

- **resident(常驻)** — 启动时预载 Bundle,回测/监控直接取用。大内存机器
  (本地 48G)默认模式。
- **stream(流式)** — 不预载 Bundle;价格序列按 Window 装配、跑完释放;
  随机回溯数据(财务/分红/CSI300 指数)常驻。2C/4G 服务器模式。
- **一致性门槛(byte-identical property)** — resident 与 stream 在同策略同窗口
  下 equity_curve/raw_trades/metrics 逐字节一致。由 `scripts/verify_streaming.py`
  验证,任何数据装配改动必须复验。
- **granularity** — 数据底座粒度:weekly(物化周线)/ daily(日线)。
  BUNDLE_GRANULARITY(调度器重建粒度)与 DSA_STREAM_GRANULARITY(回测请求
  粒度)解耦。

## 回测引擎(Backtest Engine)

- **Strategy** — 单一类三钩子模型:screen()(选股,按 frequency 周期触发)+
  on_buy() + on_sell()。max_lookback_periods 声明策略最大回看周期数(流式用)。
- **Context / ScreenContext** — 策略的数据访问 interface:估值/财务/分红/K线/
  指标查询,全部 PIT(防 look-ahead,财务走 NOTICE_DATE)。
- **Broker** — 撮合:T+1、涨跌停检查(fill_price_mode/limit_check 可关,周线
  模式关闭涨跌停)、佣金/滑点。
- **跨窗状态(cross-window state)** — 流式模式下 broker/portfolio、
  screener_cache、prev_closes、equity_curve 等经 engine 的
  initial_state/final_state 在窗间传递。

## 数据更新(Data Refresh)

- **RefreshRunner** — 刷新流水线唯一编排者:update → precache(流通股/周线/
  financial_lite)→ views → cache rebuild → metadata。
- **熔断早停 + 限次延迟重跑** — 数据源故障(baostock 10002007 等)连续失败
  达阈值即中止本市场,调度器限次延迟重试。

## 监控(Monitoring)

- **StrategyMonitor** — 策略定期 scan(按 frequency);**StockPriceMonitor** —
  价格阈值触发。执行经 execution seam(与回测同一条路径)。

## 部署(Deployment)

- **低内存部署开关** — `DSA_*` 环境变量族,收敛于 config.py 的 DeployConfig
  (见 ADR-0001)。两个关键开关:DSA_BUNDLE_GRANULARITY(数据底座粒度)与
  DSA_BUNDLE_MODE(resident/stream)。
- **服务器** — 43.134.123.53(2C/3.6G,Docker 单 worker,--memory 2.5G limit)。
  所有容器化任务(含一次性数据任务)必须带内存限制。
