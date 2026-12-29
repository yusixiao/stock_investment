"""全市场回测数据缓存(方案 A:K 线 + 估值 + 分红 + 财务全部常驻内存)。

设计:
- 按 market("A"/"HK"/"US")组织 entry,每个 entry 含四份完整数据 +
  预聚合 weekly/monthly + 预算标准指标(ma/ema/macd/vol_ma/ret_1/vol_20d)
- HK/US 暂无估值/分红/财务数据,只缓存 K 线
- 加载在后台线程执行,通过 _progress 暴露进度
- backtest 时通过 get_market() 拿 bundle,按 symbols 切片(slice_bundle 返回
  SlicedBundle:全历史 daily/weekly/monthly + iter_start/iter_end)。日期范围
  仅用于决定迭代窗口,**不再裁剪 daily 数据**,这样月线 MA20 等长窗口指标
  在 1y lookback 下仍然有效(2026-05-22 架构升级,见 AGENTS.md / 决策 #9)。
- 数据更新后调用 invalidate(market) 失效缓存(scheduler 06:00 完成自动重建)

线程安全:
- _cache 写入用 _lock 保护
- 读取(get_market/get_status)允许并发,Python dict 原子读 + 不可变 bundle 字段
"""

from __future__ import annotations

import logging
import gc
import os
import threading
import time
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from services.backtest.indicators import compute_indicators
from services.market_data.duckdb_store import get_store
from services.market_data.stock_data import aggregate_kline

logger = logging.getLogger(__name__)


SUPPORTED_MARKETS = ("A", "HK", "US")

# ---------- 低内存部署开关(2026-12-28)----------
# 2C/4G 小机器部署:裁剪 bundle 常驻内存。三个旋钮(均可独立关):
# - DSA_BUNDLE_START_DATE="2016-01-01"  裁掉此日期前的日线/周线/月线/估值
#   (weekly/monthly 由裁剪后的 daily 重新聚合,指标窗口随数据起点自然预热)
# - DSA_BUNDLE_FLOAT32=1               OHLCV/估值数值列 float64→float32(内存减半)
# - DSA_BUNDLE_SKIP_HKUS=1             不预载 HK/US bundle(仅按需,监控用不到时省 2-3G)
# 未设置时行为与旧版完全一致(全历史 + float64),不影响本地/大内存环境。
BUNDLE_START_DATE = os.getenv("DSA_BUNDLE_START_DATE") or None
BUNDLE_FLOAT32 = os.getenv("DSA_BUNDLE_FLOAT32", "0") == "1"
BUNDLE_SKIP_HKUS = os.getenv("DSA_BUNDLE_SKIP_HKUS", "0") == "1"

# 周线引擎模式(feat/weekly-engine):bundle 底座 = 物化周线
# (data/market/{market}/weekly/),stock_data 即周线,引擎时间轴为周五序列。
from config import BUNDLE_GRANULARITY as _BUNDLE_GRANULARITY  # noqa: E402

WEEKLY_MODE = _BUNDLE_GRANULARITY == "weekly"

# 分批加载批大小(仅 DSA_BUNDLE_START_DATE 启用时走分批路径)
_BULK_BATCH_SIZE = 500

_FLOAT32_COLUMNS = ("open", "high", "low", "close", "volume", "amount")
_VALUATION_FLOAT32_COLUMNS = ("peTTM", "pbMRQ", "psTTM", "pcfNcfTTM")


def _downcast_float_columns(df: pd.DataFrame, columns) -> pd.DataFrame:
    """把指定 float64 列原地降为 float32,不存在的列跳过。"""
    for c in columns:
        if c in df.columns and str(df[c].dtype) == "float64":
            df[c] = df[c].astype("float32")
    return df


def _trim_bundle_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """按部署开关裁剪单个 DataFrame:历史窗口 + float32。"""
    if BUNDLE_START_DATE:
        df = df[df["date"] >= BUNDLE_START_DATE].copy()
        if df.empty:
            return df
    if BUNDLE_FLOAT32:
        df = _downcast_float_columns(df, _FLOAT32_COLUMNS)
        df = _downcast_float_columns(df, _VALUATION_FLOAT32_COLUMNS)
    return df


@dataclass
class MarketBundle:
    market: str
    stock_data: dict[str, pd.DataFrame]
    weekly_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    monthly_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    valuation_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    dividend_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    financial_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    # 现金流保守策略 v1(2026-05-27):balance/cashflow 用于 Layer 2 否决项
    # (商誉占比 / 净现金转负 / FCF 持续为负)
    balance_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    cashflow_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    # L1.3 信誉评级(2026-05-27):income 用于营收 CV + 利润调整幅度
    income_data: dict[str, pd.DataFrame] = field(default_factory=dict)
    loaded_at: float = 0.0  # epoch seconds

    @property
    def symbols_count(self) -> int:
        return len(self.stock_data)

    @property
    def last_date(self) -> str | None:
        """数据截止日(YYYY-MM-DD):取若干样本股的最后一行 date 取 max。

        cache 加载时 df 已按 date 升序(_aggregate_and_compute line 205),
        最后一行是最新交易日。同市场各股理论应对齐到同一交易日,但保险起见
        取多只 sample 取 max,避免某只股票数据缺失影响判定。
        """
        if not self.stock_data:
            return None
        latest = None
        for i, df in enumerate(self.stock_data.values()):
            if i >= 20:  # 采样上限
                break
            if df is None or df.empty or "date" not in df.columns:
                continue
            d = df["date"].iloc[-1]
            d_str = str(d)[:10]
            if latest is None or d_str > latest:
                latest = d_str
        return latest


@dataclass
class SlicedBundle:
    """slice_bundle 的返回值。daily/weekly/monthly 均保留 symbols 子集的全历史,
    iter_start_idx / iter_end_idx 限定回测主循环的迭代窗口(基于参考股 daily 日历)。
    """

    stock_data: dict[str, pd.DataFrame]
    weekly_data: dict[str, pd.DataFrame]
    monthly_data: dict[str, pd.DataFrame]
    valuation_data: dict[str, pd.DataFrame]
    dividend_data: dict[str, pd.DataFrame]
    financial_data: dict[str, pd.DataFrame]
    balance_data: dict[str, pd.DataFrame]
    cashflow_data: dict[str, pd.DataFrame]
    income_data: dict[str, pd.DataFrame]
    iter_start_idx: int
    iter_end_idx: int  # inclusive


@dataclass
class LoadProgress:
    status: str = "idle"  # idle / loading / loaded / failed
    current: int = 0
    total: int = 0
    phase: str = ""
    error: str | None = None
    started_at: float = 0.0
    finished_at: float = 0.0
    generation: int = 0
    refresh_id: str | None = None
    market_version: int | None = None
    stale: bool = False


_cache: dict[str, MarketBundle] = {}
_progress: dict[str, LoadProgress] = {m: LoadProgress() for m in SUPPORTED_MARKETS}
_generation: dict[str, int] = {m: 0 for m in SUPPORTED_MARKETS}
_lock = threading.Lock()


# ---------- 内部加载逻辑 ----------


def _load_stock_data_weekly() -> dict[str, pd.DataFrame]:
    """周线模式:直接逐文件读物化周线(data/market/{market}/weekly/)。

    周线文件本就是 qfq 口径(weekly_builder 先 qfq 后聚合),无需再过
    DuckDB ASOF;5524 文件逐文件 read_parquet 峰值极低。fp32/START_DATE
    同样适用(周线 date 即每周最后交易日)。
    """
    from services.market_data.updaters.weekly_builder import weekly_dir

    out: dict[str, pd.DataFrame] = {}
    d = weekly_dir("A")
    if not d.exists():
        raise RuntimeError(
            f"weekly bundle mode requires {d} — run scripts/build_weekly_parquet.py first"
        )
    for f in sorted(d.glob("*.parquet")):
        # 排除元文件:valuation_weekly(估值采样物化)不是行情,列结构不同
        if f.stem == "valuation_weekly":
            continue
        df = pd.read_parquet(f)
        if BUNDLE_START_DATE:
            df = df[df["date"] >= BUNDLE_START_DATE].copy()
            if df.empty:
                continue
        if BUNDLE_FLOAT32:
            df = _downcast_float_columns(df, _FLOAT32_COLUMNS)
        out[f.stem] = df.sort_values("date").reset_index(drop=True)
    logger.info(
        "_load_stock_data_weekly: %d symbols (start=%s fp32=%s)",
        len(out), BUNDLE_START_DATE, BUNDLE_FLOAT32,
    )
    return out


def _load_stock_data_full(market: str) -> dict[str, pd.DataFrame]:
    """全市场拉取前复权 K 线。低内存部署(DSA_BUNDLE_START_DATE)时:
    - SQL 层裁历史(避免全量读入再裁的 2× 峰值)
    - 按 symbol 分批查询(每批 BULK_BATCH_SIZE 只),ASOF JOIN 的中间物化
      随批释放,峰值从 ~8-13G 降到 ~1-2G,这是小内存机器能跑的关键。
    未设置开关时保持单次全量 bulk(最快路径,与旧版一致)。"""
    store = get_store()
    start = BUNDLE_START_DATE
    if not start:
        return store.query_qfq_kline_bulk(market=market, symbols=None, start=None, end=None)

    # 分批:先拿 symbol 清单(不物化 K 线),再逐批 ASOF 查询
    all_syms = store.query(
        f"SELECT DISTINCT _symbol FROM v_{market.lower()}_daily "
        + ("WHERE date >= ?" if start else "")
        + " ORDER BY _symbol",
        [start] if start else [],
    )["_symbol"].tolist()
    logger.info(
        "data_cache: batched bulk load market=%s start=%s total_symbols=%d batch=%d",
        market, start, len(all_syms), _BULK_BATCH_SIZE,
    )
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(all_syms), _BULK_BATCH_SIZE):
        batch = all_syms[i : i + _BULK_BATCH_SIZE]
        part = store.query_qfq_kline_bulk(market=market, symbols=batch, start=start, end=None)
        # 立即降精度:OHLCV fp32(指标列在 _aggregate_and_compute 里降),
        # 让批量中间结果尽早变小
        if BUNDLE_FLOAT32:
            for df in part.values():
                _downcast_float_columns(df, _FLOAT32_COLUMNS)
        out.update(part)
        gc.collect()
    return out


def _load_valuation(market: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """估值序列(English schema:date / peTTM / pbMRQ / psTTM / pcfNcfTTM)。"""
    try:
        out = get_store().query_valuation_bulk(market, symbols, start=BUNDLE_START_DATE)
        logger.info(
            "_load_valuation: market=%s in=%d out=%d", market, len(symbols), len(out)
        )
        return out
    except Exception as e:
        logger.exception("_load_valuation failed: %s", e)
        return {}


def _load_valuation_weekly_batched(
    market: str, symbols: list[str], stock_data: dict[str, pd.DataFrame]
) -> dict[str, pd.DataFrame]:
    """周线模式估值:分批读日级 → 逐批 as-of 采样到周五 → fp32 → 释放。

    与 K 线分批同理:一次性物化日级全量估值(~0.9G)在 2.5G 容器 limit
    下触发 cgroup OOM(2026-12-29 远端部署实测);分批后峰值 = 单批
    (~0.08G)+ 已存采样(~0.2G)。
    """
    out: dict[str, pd.DataFrame] = {}
    store = get_store()
    for i in range(0, len(symbols), _BULK_BATCH_SIZE):
        batch = symbols[i : i + _BULK_BATCH_SIZE]
        try:
            daily_val = store.query_valuation_bulk(
                market, batch, start=BUNDLE_START_DATE
            )
        except Exception as e:  # noqa: BLE001 — 单批失败不拖垮全量
            logger.exception("valuation batch failed (offset=%d): %s", i, e)
            continue
        out.update(_sample_valuation_weekly(daily_val, stock_data))
        del daily_val
        gc.collect()
    logger.info("_load_valuation_weekly_batched: %d symbols", len(out))
    return out


def _sample_valuation_weekly(
    valuation: dict[str, pd.DataFrame], stock_data: dict[str, pd.DataFrame]
) -> dict[str, pd.DataFrame]:
    """周线模式估值降采样:按每只股的周线日期(as-of 向后回退)采样日级估值。

    周五收盘 screen 查估值必须命中;月度调仓日不在周五序列(engine 时间轴
    只有周五),screen 实际发生在月初第一个周五,as-of 回退语义一致。
    输出行数 ≈ 日级 1/5,fp32 后 ~0.2G(原 0.9G)。
    """
    out: dict[str, pd.DataFrame] = {}
    for sym, w_df in stock_data.items():
        v = valuation.get(sym)
        if v is None or v.empty:
            continue
        # merge_asof 的 on 列不支持 object 字符串,转 datetime 合并后转回 str
        dates = pd.DataFrame({"_dt": pd.to_datetime(w_df["date"])})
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
            sampled = _downcast_float_columns(sampled, _VALUATION_FLOAT32_COLUMNS)
        out[sym] = sampled.reset_index(drop=True)
    logger.info("_sample_valuation_weekly: %d symbols", len(out))
    return out


def _load_dividend(market: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """分红事件(English schema:date / cash_dividend / stocks_ps / record_date / pay_date)。"""
    try:
        out = get_store().query_dividend_bulk(market, symbols)
        logger.info(
            "_load_dividend: market=%s in=%d out=%d", market, len(symbols), len(out)
        )
        return out
    except Exception as e:
        logger.exception("_load_dividend failed: %s", e)
        return {}


def _load_financial(market: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """财务指标 — 走业务视图 v_{market}_periodic_report 的 indicator 列子集
    (REPORT_DATE / ROEJQ / EPSJB / BPS / 三市场共有 + A 独有 NULL 占位)。
    Phase 2(2026-05-28):从 raw view 切到业务视图,HK/US schema 自动统一。
    轻量模式(不建财务大视图)时改走逐文件 pandas 读路径。
    """
    try:
        out = get_store().query_periodic_report_bulk(
            market, symbols, fin_type="indicator"
        )
        logger.info(
            "_load_financial: market=%s in=%d out=%d", market, len(symbols), len(out)
        )
        return out
    except Exception as e:
        logger.exception("_load_financial failed: %s", e)
        return {}


def _load_balance(market: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """资产负债表 — 走业务视图 balance 列子集(MONETARYFUNDS 已从 HK/US 的
    CASH_EQUIVALENTS 同义统一,GOODWILL/INDUSTRY_NAME 在 HK NULL fill)。
    Phase 2(2026-05-28)切业务视图;轻量模式走逐文件读。
    """
    try:
        out = get_store().query_periodic_report_bulk(
            market, symbols, fin_type="balance"
        )
        logger.info(
            "_load_balance: market=%s in=%d out=%d", market, len(symbols), len(out)
        )
        return out
    except Exception as e:
        logger.exception("_load_balance failed: %s", e)
        return {}


def _load_cashflow(market: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """现金流量表 — 走业务视图 cashflow 列子集(CAPEX / CONSTRUCT_LONG_ASSET
    互为别名,HK/US 物理 CAPEX 自动暴露到 CONSTRUCT_LONG_ASSET 兼容旧引用)。
    Phase 2(2026-05-28)切业务视图;轻量模式走逐文件读。
    """
    try:
        out = get_store().query_periodic_report_bulk(
            market, symbols, fin_type="cashflow"
        )
        logger.info(
            "_load_cashflow: market=%s in=%d out=%d", market, len(symbols), len(out)
        )
        return out
    except Exception as e:
        logger.exception("_load_cashflow failed: %s", e)
        return {}


def _load_income(market: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """利润表 — 走业务视图 income 列子集(PARENT_NETPROFIT 三市场共有,
    TOTAL_OPERATE_INCOME 仅 A 股,HK/US NULL fill)。L1.3 信誉评级用。
    Phase 2(2026-05-28)切业务视图;轻量模式走逐文件读。
    """
    try:
        out = get_store().query_periodic_report_bulk(market, symbols, fin_type="income")
        logger.info(
            "_load_income: market=%s in=%d out=%d", market, len(symbols), len(out)
        )
        return out
    except Exception as e:
        logger.exception("_load_income failed: %s", e)
        return {}


def _aggregate_and_compute(
    daily: dict[str, pd.DataFrame], progress: LoadProgress
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """对每只股票预聚合 weekly/monthly 并预算指标。

    daily 入参按股票逐项转换为带指标的日线;weekly/monthly 由同一项 daily
    经 ``aggregate_kline`` 聚合后再调一次 compute_indicators。

    周线模式(WEEKLY_MODE):daily 入参实际是物化周线(已带/将补指标);
    weekly_data 与 stock_data 是同一 dict(引用复用,零复制),monthly 由
    周线二次聚合(周 date=周最后交易日,按自然月 groupby 语义一致)。
    """
    weekly: dict[str, pd.DataFrame] = {}
    monthly: dict[str, pd.DataFrame] = {}
    # Reuse the market-level daily container. Keeping a second full dict here
    # doubles the peak memory while the bundle is being built.
    daily_with_indicators = daily

    total = len(daily)
    progress.total = total
    progress.current = 0
    progress.phase = "预算指标(daily/weekly/monthly)..."

    for sym, df in list(daily.items()):
        # daily:升序后追加指标列
        d = df.sort_values("date").reset_index(drop=True)
        daily_with_indicators[sym] = compute_indicators(d)

        # weekly/monthly:从原始 daily(无指标列)聚合,再追加指标列。
        # aggregate_kline 用 OHLCV 聚合,指标列对其无意义,所以用未加指标的 d。
        if WEEKLY_MODE:
            # 周线模式:weekly 与 stock_data 同一内容(引用即可);
            # monthly 由周线聚合(周 OHLCV 求和/极值,与日线聚合口径一致)。
            weekly[sym] = daily_with_indicators[sym]
            m = aggregate_kline(d, period="monthly")
            if m is not None and not m.empty:
                m = m.sort_values("date").reset_index(drop=True)
                monthly[sym] = compute_indicators(m)
            progress.current += 1
            continue

        w = aggregate_kline(d, period="weekly")
        if w is not None and not w.empty:
            w = w.sort_values("date").reset_index(drop=True)
            weekly[sym] = compute_indicators(w)

        m = aggregate_kline(d, period="monthly")
        if m is not None and not m.empty:
            m = m.sort_values("date").reset_index(drop=True)
            monthly[sym] = compute_indicators(m)

        progress.current += 1

    return daily_with_indicators, weekly, monthly


def _load_market_blocking(
    market: str,
    generation: int | None = None,
    refresh_id: str | None = None,
    progress: LoadProgress | None = None,
) -> MarketBundle:
    """同步加载指定市场全量数据,期间更新 _progress[market]。"""
    with _lock:
        generation = _generation[market] if generation is None else generation
        if _generation[market] != generation:
            return _cache.get(market)
        p = progress or _progress[market]
    p.status = "loading"
    p.generation = generation
    p.refresh_id = refresh_id
    p.stale = _cache.get(market) is not None
    p.started_at = time.time()
    p.finished_at = 0.0
    p.error = None
    p.phase = "加载 K 线..."
    p.current = 0
    p.total = 0
    logger.info("data_cache: 开始加载 market=%s 全市场数据...", market)

    try:
        t0 = time.time()
        stock_data_raw = _load_stock_data_weekly() if WEEKLY_MODE else _load_stock_data_full(market)
        if BUNDLE_START_DATE and not WEEKLY_MODE:
            # 低内存部署:裁历史 + 降精度。在聚合前裁 daily,
            # weekly/monthly 与指标窗口都从裁剪后数据预热(见 _trim_bundle_dataframe)。
            # (周线模式已在 _load_stock_data_weekly 内裁剪,且 fp32 已就地降)
            trimmed = {}
            for sym, df in stock_data_raw.items():
                t = _trim_bundle_dataframe(df)
                if not t.empty:
                    trimmed[sym] = t
            dropped = len(stock_data_raw) - len(trimmed)
            stock_data_raw = trimmed
            gc.collect()
            logger.info(
                "data_cache: bundle trim applied market=%s start=%s fp32=%s "
                "symbols=%d (dropped %d pre-cutoff)",
                market, BUNDLE_START_DATE, BUNDLE_FLOAT32, len(stock_data_raw), dropped,
            )
        symbols = list(stock_data_raw.keys())
        p.current = len(symbols)
        p.total = len(symbols)
        p.phase = f"K 线加载完成({len(symbols)} 只),聚合 weekly/monthly + 预算指标..."
        logger.info(
            "data_cache: [%s] K 线加载完成 — symbols=%d, 耗时 %.1fs",
            market,
            len(symbols),
            time.time() - t0,
        )

        # 预聚合 + 预算指标(daily/weekly/monthly 三套)— 是本架构升级的关键
        # 一次性付出 30-60s 成本,后续回测/雷达全部 O(1) 查列
        t1 = time.time()
        stock_data, weekly_data, monthly_data = _aggregate_and_compute(
            stock_data_raw, p
        )
        logger.info(
            "data_cache: [%s] 指标预算完成 — daily=%d / weekly=%d / monthly=%d, 耗时 %.1fs",
            market,
            len(stock_data),
            len(weekly_data),
            len(monthly_data),
            time.time() - t1,
        )

        p.phase = f"指标预算完成,加载估值/分红/财务({len(symbols)} 只)..."
        # DuckDB 单连接不支持并发查询(会触发 "result closed"),串行执行。
        t2 = time.time()
        if WEEKLY_MODE:
            # 周线模式:分批读日级 → 逐批采样到周五(全量物化会 OOM,见函数 doc)
            valuation_data = _load_valuation_weekly_batched(market, symbols, stock_data)
        else:
            valuation_data = _load_valuation(market, symbols)
        if (BUNDLE_START_DATE or BUNDLE_FLOAT32) and not WEEKLY_MODE and valuation_data:
            valuation_data = {
                sym: t
                for sym, df in valuation_data.items()
                if (t := _trim_bundle_dataframe(df)) is not None and not t.empty
            }
            gc.collect()
        dividend_data = _load_dividend(market, symbols)
        financial_data = _load_financial(market, symbols)
        balance_data = _load_balance(market, symbols)
        cashflow_data = _load_cashflow(market, symbols)
        income_data = _load_income(market, symbols)
        logger.info(
            "data_cache: [%s] 估值/分红/财务/资产负债/现金流/利润表加载完成 — "
            "valuation=%d / dividend=%d / financial=%d / balance=%d / cashflow=%d / income=%d, 耗时 %.1fs",
            market,
            len(valuation_data),
            len(dividend_data),
            len(financial_data),
            len(balance_data),
            len(cashflow_data),
            len(income_data),
            time.time() - t2,
        )

        bundle = MarketBundle(
            market=market,
            stock_data=stock_data,
            weekly_data=weekly_data,
            monthly_data=monthly_data,
            valuation_data=valuation_data,
            dividend_data=dividend_data,
            financial_data=financial_data,
            balance_data=balance_data,
            cashflow_data=cashflow_data,
            income_data=income_data,
            loaded_at=time.time(),
        )
        if not _publish_bundle_if_current(market, generation, bundle):
            logger.info(
                "data_cache: discard stale bundle market=%s generation=%s",
                market,
                generation,
            )
            return bundle
        p.status = "loaded"
        p.stale = False
        p.phase = (
            f"完成:K 线 {len(stock_data)} / 周 {len(weekly_data)} / "
            f"月 {len(monthly_data)} / 估值 {len(valuation_data)} / "
            f"分红 {len(dividend_data)} / 财务 {len(financial_data)} / "
            f"资产负债 {len(balance_data)} / 现金流 {len(cashflow_data)} / 利润表 {len(income_data)}"
        )
        p.finished_at = time.time()
        logger.info(
            "data_cache: %s loaded in %.1fs (stocks=%d, weekly=%d, monthly=%d)",
            market,
            p.finished_at - p.started_at,
            len(stock_data),
            len(weekly_data),
            len(monthly_data),
        )
        return bundle
    except Exception as e:
        if _generation.get(market) == generation:
            p.status = "failed"
            p.error = str(e)
            p.stale = _cache.get(market) is not None
            p.finished_at = time.time()
        logger.exception("data_cache load failed: market=%s", market)
        raise


# ---------- 公开 API ----------


def load_market_async(
    market: str, generation: int | None = None, refresh_id: str | None = None
) -> dict:
    """异步触发加载。已在加载中或已加载会原地返回当前状态(不重入)。"""
    market = market.upper()
    if market not in SUPPORTED_MARKETS:
        raise ValueError(f"Unsupported market: {market}")
    if WEEKLY_MODE and market != "A":
        # 周线模式仅物化了 A 股周线(refresh 端也 skip HK/US cache);
        # 显式报错,避免静默落到日线路径吃爆内存。
        p = _progress[market]
        p.status = "failed"
        p.error = f"weekly bundle mode supports market=A only (got {market})"
        p.phase = "unsupported in weekly mode"
        return _status_dict(market)

    with _lock:
        p = _progress[market]
        if p.status == "loading":
            return _status_dict(market)
        current_generation = _generation[market]
        if generation is not None and generation != current_generation:
            return _status_dict(market)
        generation = current_generation
        p = _progress[market]
        p.status = "loading"
        p.phase = "排队中..."
        p.started_at = time.time()
        p.finished_at = 0.0
        p.error = None
        p.generation = generation
        p.refresh_id = refresh_id
        p.stale = _cache.get(market) is not None

    def _run():
        try:
            _load_market_blocking(market, generation, refresh_id, p)
        except Exception:
            pass  # 错误已记录到 _progress

    threading.Thread(target=_run, daemon=True, name=f"data_cache_load_{market}").start()
    return _status_dict(market)


def get_market(market: str) -> MarketBundle | None:
    return _cache.get(market.upper())


def invalidate(market: str | None = None) -> None:
    """递增 generation 并标记缓存待重建，保留旧 bundle 作为 stale fallback。"""
    with _lock:
        if market is None:
            for m in SUPPORTED_MARKETS:
                _generation[m] += 1
                _progress[m] = LoadProgress(
                    status="stale" if m in _cache else "idle",
                    generation=_generation[m],
                    stale=m in _cache,
                )
        else:
            m = market.upper()
            _generation[m] += 1
            _progress[m] = LoadProgress(
                status="stale" if m in _cache else "idle",
                generation=_generation[m],
                stale=m in _cache,
            )


def get_generation(market: str) -> int:
    with _lock:
        return _generation[market.upper()]


def _publish_bundle_if_current(market: str, generation: int, bundle) -> bool:
    """只允许最新 generation 的 loader 发布 bundle，防止旧线程回写。"""
    with _lock:
        if _generation.get(market) != generation:
            return False
        _cache[market] = bundle
        return True


def set_market_metadata(
    market: str, refresh_id: str | None, market_version: int | None, stale: bool
) -> None:
    """写入当前市场 cache 对应的 refresh 元数据。"""
    with _lock:
        p = _progress[market.upper()]
        p.refresh_id = refresh_id
        p.market_version = market_version
        p.stale = stale


def _status_dict(market: str) -> dict:
    p = _progress[market]
    bundle = _cache.get(market)
    return {
        "market": market,
        "status": p.status,
        "loaded": bundle is not None,
        "symbols": bundle.symbols_count if bundle else 0,
        "valuation_count": len(bundle.valuation_data) if bundle else 0,
        "dividend_count": len(bundle.dividend_data) if bundle else 0,
        "financial_count": len(bundle.financial_data) if bundle else 0,
        "balance_count": len(bundle.balance_data) if bundle else 0,
        "cashflow_count": len(bundle.cashflow_data) if bundle else 0,
        "income_count": len(bundle.income_data) if bundle else 0,
        "loaded_at": bundle.loaded_at if bundle else 0.0,
        "last_date": bundle.last_date if bundle else None,
        "progress": {
            "current": p.current,
            "total": p.total,
            "phase": p.phase,
        },
        "error": p.error,
        "generation": p.generation,
        "refresh_id": p.refresh_id,
        "market_version": p.market_version,
        "stale": p.stale,
        "elapsed": (
            (p.finished_at or time.time()) - p.started_at if p.started_at else 0.0
        ),
    }


def get_status_all() -> dict:
    return {m: _status_dict(m) for m in SUPPORTED_MARKETS}


def get_status(market: str) -> dict:
    return _status_dict(market.upper())


def slice_bundle(
    bundle: MarketBundle,
    symbols: list[str] | None,
    start_date: str | None,
    end_date: str | None,
) -> SlicedBundle:
    """从 bundle 切出 symbols 子集 + 决定迭代窗口。

    ⚠️ 关键变化(2026-05-22):**daily/weekly/monthly 数据始终保留全历史**,
    start_date/end_date 仅用于计算 iter_start_idx/iter_end_idx。这样 1y lookback
    回测 + 月线 MA20 长窗口指标也能正确运转(否则 daily 切到 1y 后聚合月线只剩 12 根)。

    - symbols=None → 全市场子集
    - start/end=None → iter window 默认覆盖参考股全历史
    - 参考股 = 子集第一只(用作时间轴,与 MarketData.dates 一致)
    """
    target_syms = set(symbols) if symbols else None

    def _subset(d: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        if target_syms is None:
            return dict(d)
        return {s: d[s] for s in target_syms if s in d}

    stock = _subset(bundle.stock_data)
    weekly = _subset(bundle.weekly_data)
    monthly = _subset(bundle.monthly_data)
    val = _subset(bundle.valuation_data)
    div = _subset(bundle.dividend_data)
    fin = _subset(bundle.financial_data)
    bal = _subset(bundle.balance_data)
    cf = _subset(bundle.cashflow_data)
    inc = _subset(bundle.income_data)

    if not stock:
        return SlicedBundle(
            stock_data={},
            weekly_data={},
            monthly_data={},
            valuation_data=val,
            dividend_data=div,
            financial_data=fin,
            balance_data=bal,
            cashflow_data=cf,
            income_data=inc,
            iter_start_idx=0,
            iter_end_idx=-1,
        )

    # 迭代时间轴 = 子集内所有股票 date 列的并集(升序去重),与
    # MarketData.dates 的算法保持一致,保证 iter_start/iter_end 落在同一索引空间。
    # ⚠️ 2026-06-15 修复:旧实现取 next(iter(stock)) 单股日历作轴,而 stock 是按
    # set(symbols) 哈希序构建的 dict,"第一只股"是任意的 —— 全市场回测时可能命中
    # 一只晚上市的股,把长窗口静默截断(如 16 年回测被截成 ~4.5 年)。
    _date_arrays = [df["date"].to_numpy() for df in stock.values()]
    ref_dates = (
        np.unique(np.concatenate(_date_arrays)) if _date_arrays else np.array([])
    )
    n = len(ref_dates)

    if n == 0:
        iter_start = 0
        iter_end = -1
    else:
        # start_date / end_date 都按 "≥/≤" 边界对齐到最近的存在日历日
        if start_date:
            iter_start = int(np.searchsorted(ref_dates, start_date, side="left"))
            iter_start = min(iter_start, n - 1)
        else:
            iter_start = 0
        if end_date:
            # searchsorted right - 1 = 最大 ≤ end_date 的索引
            iter_end = int(np.searchsorted(ref_dates, end_date, side="right")) - 1
            iter_end = max(iter_end, 0)
        else:
            iter_end = n - 1

    return SlicedBundle(
        stock_data=stock,
        weekly_data=weekly,
        monthly_data=monthly,
        valuation_data=val,
        dividend_data=div,
        financial_data=fin,
        balance_data=bal,
        cashflow_data=cf,
        income_data=inc,
        iter_start_idx=iter_start,
        iter_end_idx=iter_end,
    )
