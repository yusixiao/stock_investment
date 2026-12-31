# ADR-0002 — 业务数据只从 DuckDB 读(DuckDBStore 唯一入口)

日期:2026-12-30
状态:已接受
关联:AGENTS.md 铁律(2026-05-18 确立)、ADR-0001

## 背景

业务数据(行情/财务/分红/估值)的物理形态是 parquet 文件
(data/market/{market}/...)。pandas 可以直接 read_parquet,绕过查询层;
历史上确实出现过 glob parquet 直读的旁路。

## 决策

**所有业务代码的数据读取必须经 DuckDBStore**(views + 查询方法)。
不允许 pandas read_parquet 直连数据文件,不允许 glob 数据目录。

## 理由(为什么不是教条)

- 视图层(v_*_daily / v_*_periodic_report)承载了**业务语义**:qfq 复权
  (ASOF JOIN adjust_factor)、轻量模式财务视图指向 financial_lite 投影、
  HK/US 估值派生覆盖。绕过视图 = 绕过这些语义,直接产生精度 bug
  (2026-12-30 实测:daily raw 直读成交价差 2 倍,一致性验证抓出)。
- DuckDB 谓词下推/统计裁剪使视图查询在小内存机器上依然高效;
  pandas 直读全文件反而更贵。
- 单一入口让「分批 fetch 内存纪律」(ADR-0003)有统一的实施点。

## 例外边界

- **采集层(adapters/)写 parquet** 时不经过 DuckDBStore——那是数据生产,
  不是业务读取。
- **builder 脚本**(weekly_builder / financial_lite_builder)读取 raw parquet
  的**单股明细文件**(如采样锚用的 weekly/{sym}.parquet date 列)属于
  物化任务的内部 IO,不是业务查询路径。业务语义复权/视图仍只存在于
  DuckDBStore。
- 如未来某条查询确实需要绕过视图,必须先在 ADR 里记录理由并给
  DuckDBStore 加对应的查询方法,而不是旁路。

## 后果

- 任何「绕过 DuckDB 直读」的提议一律拒绝(AGENTS.md 铁律)。
- 性能问题在 DuckDBStore 内解决(分批 fetch / 视图投影 / memory_limit),
  不通过绕过入口解决。
- stream 模式的数据装配同样经 DuckDB(分批 qfq 查询),与 resident 同源,
  这是逐字节一致性的前提之一。
