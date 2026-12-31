# ADR-0001 — 回测数据装配双模式(resident / stream)架构

日期:2026-12-30
状态:已接受
关联:ADR-0002(数据只从 DuckDB 读)、ADR-0003(内存纪律)、
docs/plans/2026-12-29-weekly-streaming.md

## 背景

回测/监控需要全市场数据(5524 只 × OHLCV + 指标列 + 估值/财务/分红)。
大内存机器(本地 48G)可以整包常驻(全历史日线 bundle ~8G);但部署目标
服务器(43.134.123.53,2C/3.6G,Docker mem limit 2.5G)装不下,且这台机器
还要跑其他服务,预算 ~1G。

## 决策

数据装配拆成两个 adapter,消费同一个 DataAssembly 实现:

1. **resident(常驻)** — 启动时预载 Bundle(BundleCache),回测直接切片。
   大内存机器默认模式。全历史 + fp64 可选。
2. **stream(流式)** — 不预载 Bundle;价格序列按时间窗(Window)装配、
   跑完释放;随机回溯数据(财务 4 表/分红/CSI300 指数)常驻。
   内存受限服务器模式。

一致性约束:**resident 与 stream 在同策略同窗口下逐字节一致**
(byte-identical property),由 scripts/verify_streaming.py 验证。
任何数据装配改动必须复验此 property 后才可合入。

数据粒度(granularity)与模式解耦:
- weekly(物化周线)/ daily(日线)两种底座,两种模式都可用;
- DSA_BUNDLE_GRANULARITY(调度器重建粒度)与 DSA_STREAM_GRANULARITY
  (回测请求粒度)是两个独立开关;
- 策略用 max_lookback_periods 声明最大回看,流式 driver 据此定窗口缓冲,
  不做全局最大值。

切窗点必须对齐调仓周期首点(monthly=月首/weekly=ISO 周首/daily=任意交易日),
否则 screener_cache 在 period 中段断裂,策略行为改变。

## 后果

- 流式路径与常驻路径共享 DataAssembly,采样/聚合/降精度 bug 集中一处(locality)。
- 双模式意味着每次改装配代码要同时跑两条路径的一致性验证——这是接受的代价,
  换取小内存机器可运行与大内存机器无妥协精度并存。
- 窗口生命周期必须显式管理(eng/parts 用完即 del + gc),否则跨窗累积触发
  cgroup OOM(2026-12-30 服务器事故复盘)。
- 常驻层(财务/分红/指数)是随机回溯数据,不流式化——流式只针对时间轴
  顺序消费的价格序列。
