# 周线引擎流式加载方案(feat/weekly-engine 二期)

日期:2026-12-29。目标:2C/3.6G 服务器(43.134.123.53)上 **stockinv-backend 常驻 ≤1GB**,
同时保留大内存机器的全量预载模式。部署通过环境变量二选一,策略代码零修改。

## 背景与实测

| 模式 | 常驻 | 实测/推算 |
|---|---|---|
| resident(现状) | 全量周线 bundle 2018+ | ~1.1G,容器 2.5G limit 下曾 cgroup OOM(加载尖峰 2.4G,已由估值/K线分批修复) |
| **stream(本方案)** | 常驻层 ~0.5G + 单窗 ~0.15G | **峰值 ~0.7G**,满足 ≤1G 目标;回测窗口可回全历史 1991+ |

设计动机:bundle 常驻为大内存机器服务(监控随时快速 scan + 本地高频回测);
内存受限机器上改用「时间换内存」——价格序列按时间窗进出,随机回溯数据(财务/
分红/指数)常驻。引擎是**按时间步进、横截面遍历**(每个 t 需要全市场 bar),
所以流式单位是**时间窗 × 全市场**,不是单只股票。

## 架构

```
DSA_BUNDLE_MODE=resident  →  data_cache 全量预载(现行为,默认)
DSA_BUNDLE_MODE=stream    →  常驻层 + StreamingWindowProvider
```

### 常驻层(stream 模式,~0.5G)

| 数据 | 内存 | 理由 |
|---|---|---|
| 财务 4 表 | 0.25G | `ctx.get_financial` 回看 3 年 CAGR,随机回溯 |
| 分红 | 0.01G | 分红年数 PIT 过滤,事件表极小 |
| CSI300 指数 | 0.05G | index_timing 全历史 bull/bear 判定 |
| stock_index / 全市场日期轴 | ~0.05G | 见「全局时间轴」 |
| Python/框架基线 | ~0.3G | uvicorn/duckdb/pandas |

### 流式层

- **全局时间轴**:build_weekly 物化时落盘 `data/market/A/weekly/_dates.json`
  (全市场周五并集)——stream 模式启动零扫描拿到全局轴。
- **窗口规划**(`plan_windows`):按「调仓周期边界」切窗(monthly→月初首个周五;
  weekly→每 N 周)。窗体 = 主窗 W + **60 周预热缓冲**(≥最长指标窗 ema26+signal≈35)。
  预算:52 周主窗 × 20 列 fp32 × 5524 只 ≈ **23MB 原始 / ~120MB pandas**。
- **WindowBundle 装配**(`load_window`):分批(500 只)读周线 parquet → 截
  [缓冲起点, 窗尾] → compute_indicators → fp32 → valuation 日级分批读+as-of
  采样到周五 → monthly 由(缓冲+主窗)聚合。拼成 SlicedBundle 同构结构。
- **驱动器**(`streaming_run` / `streaming_scan`):

```
windows = provider.plan_windows(start, end)
state = None
for w in windows:
    parts = provider.load_window(w)          # 峰值 ~0.15G
    eng = BacktestEngine(strategy=..., **parts, iter_start=..., iter_end=..., initial_state=state)
    result = eng.run()                       # 引擎主循环零修改
    state = eng.final_state                  # 跨窗状态
    del parts
# 汇总 metrics / equity_curve / trades
```

### 引擎跨窗状态(唯一侵入点)

`BacktestEngine.run()` 增加 `initial_state: dict | None = None` 参数与
`final_state` 输出。RunState = {portfolio(broker 连同持仓/现金/all_trades 引用),
screener_cache, target_symbols, prev_closes, prev_period_key, equity_curve,
decision_log 开关状态}。不传 = 现行为(单窗一次跑完),resident 模式零变化。
run_scan 流式版更简单:events/dates 累加,无 broker 状态。

### 一致性铁律(任一不满足 = 回测结果漂移)

1. **缓冲 ≥ 60 周**:窗首指标列与常驻版逐值相等(数据相同 + 相同 compute_indicators)。
2. **切窗点 = 调仓周期边界**:period 内切窗会断裂 screener_cache → 禁止。
   monthly 策略的 screen 在窗首重算一次,结果必须与常驻版同 period 相同。
3. **broker/portfolio 跨窗携带**:不重建(现金/持仓/all_trades 是连续状态)。
4. **估值 as-of 落在缓冲内**:screen 查询 date ≤ 窗尾,缓冲 60 周 > 任何
   staleness 上限,与常驻版同值。
5. **全局时间轴唯一**:engine 内 `idx` 全局编号(窗口 iter_start/end 由 provider
   映射),MarketData 构造时注入 `dates_override`(全局轴),get_bar_at 的
   searchsorted 语义不变。

### 逐字节验证(上线门槛)

- 本地大内存:同策略同窗口(含跨年、月度调仓、停牌股)resident 与 stream 各跑
  一遍,**equity_curve / raw_trades / run_scan events 逐值 diff = 0**。
- 边界用例:切窗点恰逢调仓月、缓冲起点早于 IPO、窗尾当周停牌。
- 远端:stream 模式跑 lynch_slow_growers 2022-06~2023-06,与本地 resident 基线比对。

## 部署

```yaml
# 远端(43.134.123.53,2C/3.6G)
DSA_BUNDLE_MODE: "stream"
DSA_STREAM_WINDOW_WEEKS: "52"     # 可调
# 本地/大内存:不设 = resident(现行为,1.1G 常驻)
```

start_date/START_DATE 在 stream 模式下失去意义(窗口覆盖用户回测区间即可,
回测全历史 → 窗口自然覆盖 1991+)。weekly 物化保持全历史落盘。

## 工程量

StreamingWindowProvider 0.5d + engine initial_state 0.5d + scan 流式 0.25d
+ dates 索引落盘 0.1d + 逐字节验证 0.5d ≈ **2 天**。

## 补充:流式粒度参数化(2026-12-29 确认)

流式窗体支持 weekly/daily 两种粒度(`DSA_STREAM_GRANULARITY`,回测请求级参数,
时间轴粒度随请求):

| 粒度 | 窗长 | 缓冲 | 峰值内存 | 数据源 |
|---|---|---|---|---|
| weekly | ~52 周 | 60 周 | ~0.6G | data/market/A/weekly/ |
| daily | ~1 年(250 交易日) | 按策略 max_lookback(60~420 交易日) | ~0.85G | data/market/A/daily/ |

- 缓冲长度 = 策略声明式参数 `max_lookback_periods`(Strategy 基类新增,
  默认 60;月线指标用户声明更大),流式 driver 据此定缓冲,不做全局最大值。
- daily 流式使 2C/4G 机器首次可跑全历史日线精度回测(常驻 4G+ 的唯一替代)。
- 实施顺序:weekly 先行,同一 Provider/driver 框架,daily 跟随。
