# ADR-0003 — 内存纪律(fetchdf 分批 / 物化降尖峰 / 容器限内存)

日期:2026-12-30
状态:已接受
关联:ADR-0001、ADR-0002

## 背景

2026-12-28 ~ 12-30 在 43.134.123.53(2C/3.6G)部署期间连续三次把服务器
打到内核 OOM,每次事故复盘都指向同一类根因:**大结果集一次性 fetchdf**。
实测数据:

| 场景 | 全量 fetchdf 尖峰 | 分批后峰值 |
|---|---|---|
| query_qfq_kline_bulk 全市场(ASOF) | 4.3G | 1.9G(150/批) |
| query_periodic_report_bulk 4 表 | 8.3G | 1.36G(500/批) |
| query_valuation_bulk 日级估值 | 7.2G | 1.66G(150/批) |
| streaming 窗口生命周期跨窗累积 | 2.4G 触顶 | 1.5G(显式释放) |

## 决策

1. **所有 bulk 查询必须内置分批**(按 symbol 子集,150~500/批),批间释放;
   禁止新增不带分批的全量 fetchdf 路径。`_BULK_BATCH_SIZE` 是统一批大小常量。
2. **物化变换优先落盘分片再合并**:确定性变换(如估值周五采样)逐批写出
   分片 parquet,合并用 ParquetWriter 流式追加——不在内存里 hold 全量中间态
   (pa.concat_tables / pandas concat 全量物化都曾贡献 1G+ 尖峰)。
3. **一切容器化任务必须带内存限制**:`--memory` / compose mem_limit 不可省,
   包括一次性数据任务。无限制的 docker run 在宿主机上直接打挂内核
   (12-30 事故)。
4. **窗口/大对象生命周期显式管理**:跨窗循环中 eng/parts 用完即 del +
   gc.collect;长期持有仅限跨窗状态(broker/portfolio/equity_curve)。
5. **数值列降精度(fp32)**作为常驻内存的标配开关(DSA_BUNDLE_FLOAT32),
   对策略阈值粒度的影响 ~1e-7,可忽略。
6. **内存峰值用实测验证**:psutil 采样曲线或 ru_maxrss,不凭估算。

## 后果

- 新增数据访问方法时,分批是默认要求(code review 检查项)。
- 大内存机器同样受益:fp64 中间态消失,加载时间可预测。
- 物化文件(valuation_weekly / financial_lite)是内存纪律的一部分,
  不是可选优化——它们把"每次查询的大尖峰"变成"一次性低峰物化 + 查询时
  filters 下推"。
