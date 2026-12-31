"""DataAssembly — 回测数据装配的单一实现(resident 与 streaming 共用)。

CONTEXT.md「DataAssembly」:分批 DuckDB 查询 → qfq 复权 → fp32 降精度 →
估值 as-of 采样 → weekly/monthly 聚合 → 指标预计算。两个 adapter 消费:

- BundleCache(data_cache.py,resident 模式):装配全历史 Bundle。
- StreamingWindowProvider(streaming.py,stream 模式):按 Window 装配。

本模块是 ADR-0001「逐字节一致」property 的实现承载点:采样/聚合/降精度
逻辑只存在于此处,任何改动必须跑 scripts/verify_streaming.py 复验。

职责边界(ADR-0002):所有数据读取经 DuckDBStore 的查询方法;
本模块不做任何 pandas read_parquet 直连业务数据文件。
"""

from __future__ import annotations

import gc
import logging

import pandas as pd

from config import DEPLOY, MARKET_DIR
from services.market_data.duckdb_store import get_store
from services.market_data.stock_data import aggregate_kline

logger = logging.getLogger(__name__)

# ---------- 部署开关(消费 config.DeployConfig 单一解析点,R3-S1) ----------
# 旧名保留为别名兼容(消费方 BUNDLE_START_DATE/BUNDLE_FLOAT32 引用不动);
# 新代码直接用 config.DEPLOY 的具名字段。

BUNDLE_START_DATE = DEPLOY.bundle_trim_date
BUNDLE_FLOAT32 = DEPLOY.float32
BULK_BATCH_SIZE = 500

FLOAT32_COLUMNS = ("open", "high", "low", "close", "volume", "amount")
VALUATION_FLOAT32_COLUMNS = ("peTTM", "pbMRQ", "psTTM", "pcfNcfTTM")

_FINANCIAL_KIND_TO_TABLE = {
    "financial": "indicator",
    "balance": "balance",
    "cashflow": "cashflow",
    "income": "income",
}


# ---------- 降精度 ----------

def downcast_float_columns(df: pd.DataFrame, columns) -> pd.DataFrame:
    """把指定 float64 列原地降为 float32,不存在的列跳过。"""
    for c in columns:
        if c in df.columns and str(df[c].dtype) == "float64":
            df[c] = df[c].astype("float32")
    return df


def downcast_all_float(df: pd.DataFrame, *, keep_date: bool = True) -> pd.DataFrame:
    """全列 float64 → float32(date 除外)。指标列占比 > 50%,必须一起降。"""
    for c in df.columns:
        if (c != "date" or not keep_date) and str(df[c].dtype) == "float64":
            df[c] = df[c].astype("float32")
    return df


# ---------- qfq K 线(分批) ----------

def list_symbols(market: str, store=None) -> list[str]:
    """全市场 symbol 清单(从 v_{market}_daily 取,升序)。

    store 可注入(测试/嵌入式调用方传自己的 DuckDBStore 实例);
    缺省走全局单例。"""
    store = store or get_store()
    return store.query(
        f"SELECT DISTINCT _symbol FROM v_{market.lower()}_daily ORDER BY _symbol"
    )["_symbol"].tolist()


def load_qfq_klines(
    market: str,
    symbols: list[str] | None,
    start: str | None,
    end: str | None = None,
    batch_size: int = BULK_BATCH_SIZE,
    store=None,
) -> dict[str, pd.DataFrame]:
    """分批 qfq K 线查询。raw parquet 未复权,所有 K 线读取必须经此
    (DuckDB ASOF JOIN adjust_factor,ADR-0002)。

    symbols=None 时自动取全市场清单;store 可注入(缺省全局单例)。
    fp32 开启时逐批降精度,让中间结果尽早变小。"""
    store = store or get_store()
    if symbols is None:
        symbols = list_symbols(market, store=store)
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        part = store.query_qfq_kline_bulk(
            market=market, symbols=batch, start=start, end=end
        )
        if BUNDLE_FLOAT32:
            for df in part.values():
                downcast_float_columns(df, FLOAT32_COLUMNS)
        out.update(part)
        del part
        gc.collect()
    logger.info("DataAssembly.load_qfq_klines: %d symbols", len(out))
    return out


def load_valuation(
    market: str,
    symbols: list[str] | None,
    start: str | None,
    batch_size: int = BULK_BATCH_SIZE,
    store=None,
) -> dict[str, pd.DataFrame]:
    """日级估值全量(分批 fetch,ADR-0003)。周线模式的 as-of 采样由
    sample_valuation_asof 完成(锚定周线日期)。store 可注入。"""
    store = store or get_store()
    if symbols is None:
        symbols = list_symbols(market)
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            out.update(store.query_valuation_bulk(market, batch, start=start))
        except Exception as e:  # noqa: BLE001 — 单批失败不拖垮全量
            logger.exception("valuation batch failed (offset=%d): %s", i, e)
        gc.collect()
    logger.info("DataAssembly.load_valuation: %d symbols", len(out))
    return out


# ---------- 聚合 + 指标 ----------

def compute_indicators_inplace(
    stock: dict[str, pd.DataFrame], batch_size: int = BULK_BATCH_SIZE
) -> None:
    """dict 内逐股追加指标列;fp32 开启时指标列一并降精度。"""
    from services.backtest.indicators import compute_indicators

    syms = list(stock.keys())
    for i in range(0, len(syms), batch_size):
        for sym in syms[i : i + batch_size]:
            stock[sym] = compute_indicators(stock[sym])
            if BUNDLE_FLOAT32:
                downcast_all_float(stock[sym])
        gc.collect()


def aggregate_period(
    stock: dict[str, pd.DataFrame], period: str
) -> dict[str, pd.DataFrame]:
    """日线 → weekly/monthly 聚合 + 指标(resident/stream 同一口径)。"""
    from services.backtest.indicators import compute_indicators

    out: dict[str, pd.DataFrame] = {}
    for sym, df in stock.items():
        agg = aggregate_kline(df, period=period)
        if agg is not None and not agg.empty:
            agg = agg.sort_values("date").reset_index(drop=True)
            out[sym] = compute_indicators(agg)
    return out


# ---------- 估值(as-of 采样) ----------

def sample_valuation_asof(
    valuation: dict[str, pd.DataFrame],
    anchor_stock_data: dict[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    """日级估值按锚(周线/日线日期)as-of backward 采样。

    anchor_stock_data 的 date 列是采样锚;merge_asof backward 语义保证
    无未来函数。fp32 开启时估值列一并降精度。"""
    out: dict[str, pd.DataFrame] = {}
    for sym, anchor_df in anchor_stock_data.items():
        v = valuation.get(sym)
        if v is None or v.empty:
            continue
        dates = pd.DataFrame({"_dt": pd.to_datetime(anchor_df["date"])})
        vv = v.copy()
        vv["_dt"] = pd.to_datetime(vv["date"])
        sampled = pd.merge_asof(
            dates.sort_values("_dt"),
            vv.sort_values("_dt"),
            on="_dt",
            direction="backward",
        )
        sampled["date"] = sampled["_dt"].dt.strftime("%Y-%m-%d")
        sampled = sampled.drop(columns=["_dt"])
        if BUNDLE_FLOAT32:
            downcast_float_columns(sampled, VALUATION_FLOAT32_COLUMNS)
        out[sym] = sampled.reset_index(drop=True)
    logger.info("DataAssembly.sample_valuation_asof: %d symbols", len(out))
    return out


def load_valuation_sampled(
    market: str,
    symbols: list[str],
    anchor_stock_data: dict[str, pd.DataFrame],
    start: str | None,
    batch_size: int = BULK_BATCH_SIZE,
) -> dict[str, pd.DataFrame]:
    """分批读日级估值 → as-of 采样 → fp32 → 批间释放。

    一次性 fetchdf 日级全量(~0.9G)在 2.5G 容器 limit 下触发 cgroup OOM
    (2026-12-29 远端实测,ADR-0003);分批后峰值 = 单批 + 已存采样。"""
    out: dict[str, pd.DataFrame] = {}
    store = get_store()
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            daily_val = store.query_valuation_bulk(market, batch, start=start)
        except Exception as e:  # noqa: BLE001 — 单批失败不拖垮全量
            logger.exception("valuation batch failed (offset=%d): %s", i, e)
            continue
        out.update(sample_valuation_asof(daily_val, anchor_stock_data))
        del daily_val
        gc.collect()
    return out


# ---------- 财务/分红(随机回溯,常驻层) ----------

def load_dividends(market: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """分红事件(English schema:date / cash_dividend / stocks_ps / record_date / pay_date)。"""
    try:
        out = get_store().query_dividend_bulk(market, symbols)
        logger.info(
            "DataAssembly.load_dividends: in=%s out=%d",
            len(symbols) if symbols else "ALL", len(out),
        )
        return out
    except Exception as e:
        logger.exception("load_dividends failed: %s", e)
        return {}


def load_periodic_report(
    market: str, symbols: list[str], fin_type: str
) -> dict[str, pd.DataFrame]:
    """财务报表(业务视图 v_{market}_periodic_report 列子集,三市场 schema 统一)。

    fin_type ∈ financial(→indicator) | indicator | income | balance | cashflow。
    内置 500/批分批 fetch(ADR-0003)。"""
    table = _FINANCIAL_KIND_TO_TABLE.get(fin_type, fin_type)
    try:
        out = get_store().query_periodic_report_bulk(market, symbols, fin_type=table)
        logger.info(
            "DataAssembly.load_periodic_report: table=%s in=%s out=%d",
            table, len(symbols) if symbols else "ALL", len(out),
        )
        return out
    except Exception as e:
        logger.exception("load_periodic_report(%s) failed: %s", table, e)
        return {}



