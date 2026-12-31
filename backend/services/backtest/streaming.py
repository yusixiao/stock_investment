"""流式窗口 Provider — 内存受限环境按时间窗加载周线数据(feat/weekly-engine 二期)。

设计(docs/plans/2026-12-29-weekly-streaming.md):
- 引擎按时间步进、横截面遍历(每个 t 需要全市场 bar)→ 流式单位 = 时间窗 × 全市场。
- 常驻层(财务/分红/指数,随机回溯)由 data_cache 的 resident 路径负责;
  本 Provider 只管**价格序列窗口**的装配与释放。
- 窗体 = 主窗(≈ DSA_STREAM_WINDOW_WEEKS,默认 52 周)+ 预热缓冲(≥60 周,
  覆盖 ema26+signal≈35 的最长指标窗)。
- 切窗点强制对齐调仓周期边界(monthly→月初首个周五;weekly→每 N 周边界),
  避免 screener_cache 在 period 中段断裂。

一致性铁律(与 resident bundle 逐字节 diff=0 的前提):
1. 缓冲 ≥ 60 周,窗首指标列与常驻版同值(数据同源 + 相同 compute_indicators)。
2. 切窗点 = period 边界。
3. broker/portfolio 状态由 engine initial_state 跨窗携带(provider 不管)。
4. 估值 as-of 落在缓冲内(缓冲 60 周 > 任何 staleness)。
5. 全局时间轴唯一:weekly_builder._dates.json;窗口 iter_start/end 用全局编号。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from config import MARKET_DIR
from services.market_data.updaters.weekly_builder import (
    load_dates_index,
    weekly_dir,
)

logger = logging.getLogger(__name__)

STREAM_WINDOW_WEEKS = int(os.getenv("DSA_STREAM_WINDOW_WEEKS", "52"))
STREAM_WARMUP_WEEKS = max(int(os.getenv("DSA_STREAM_WARMUP_WEEKS", "60")), 1)
STREAM_BATCH_SIZE = int(os.getenv("DSA_STREAM_BATCH_SIZE", "500"))
# daily 粒度:窗长(交易日)与默认缓冲可由策略 max_lookback_periods 覆盖
STREAM_WINDOW_DAYS = int(os.getenv("DSA_STREAM_WINDOW_DAYS", "250"))


@dataclass
class StreamWindow:
    """一个流式窗口:全局时间轴上的 [buffer_start_idx, iter_end_idx]。

    engine 迭代区间 = (iter_start_idx, iter_end_idx];缓冲用于指标预热与
    as-of 回看,不参与主循环。idx 为全局轴编号。
    """

    iter_start_idx: int
    iter_end_idx: int
    buffer_start_idx: int
    period_start_date: str  # 切窗点(调仓周期边界,含)
    period_end_date: str  # 窗尾(含)


class StreamingWindowProvider:
    """流式窗口装配器(weekly / daily 双粒度,2026-12-30 二期)。

    granularity="weekly":数据源 = 物化周线(data/market/{mkt}/weekly/),
      轴 = _dates.json(周并集);stock_data 与 weekly_data 引用复用。
    granularity="daily":数据源 = 日线 parquet(data/market/{mkt}/daily/),
      轴 = 日线日期并集(启动时扫描);stock_data=daily,weekly/monthly 由
      窗口日线聚合(与 resident data_cache 聚合口径一致)。
    """

    def __init__(
        self,
        market: str = "A",
        symbols: list[str] | None = None,
        granularity: str = "weekly",
    ):
        self.market = market.upper()
        self.granularity = granularity.lower()
        if self.granularity not in ("weekly", "daily"):
            raise ValueError(f"unsupported granularity: {granularity}")
        if self.granularity == "weekly":
            self.dates: list[str] = load_dates_index(market)
            self._root = weekly_dir(market)
            if symbols is None:
                symbols = sorted(
                    p.stem
                    for p in self._root.glob("*.parquet")
                    if p.stem != "valuation_weekly"
                )
        else:
            self._root = MARKET_DIR / market / "daily"
            if symbols is None:
                symbols = sorted(p.stem for p in self._root.glob("*.parquet"))
            # daily 轴:抽样扫描日线日期并集(全量扫太贵,抽 200 只并集
            # 覆盖交易日历;个别冷门停牌日差异由 get_bar_at strict 容错)
            sample = symbols[:200] if len(symbols) > 200 else symbols
            dates: set[str] = set()
            for sym in sample:
                f = self._root / f"{sym}.parquet"
                if f.exists():
                    dates.update(
                        pd.read_parquet(f, columns=["date"])["date"].astype(str)
                    )
            self.dates: list[str] = sorted(dates)
        self.symbols = symbols
        self._date_pos = {d: i for i, d in enumerate(self.dates)}

    # ---------- 窗口规划 ----------

    def plan_windows(
        self,
        start_date: str,
        end_date: str,
        frequency: str = "weekly",
        max_lookback_periods: int | None = None,
    ) -> list[StreamWindow]:
        """按调仓周期边界切窗。

        monthly:切窗点 = 每月首个出现在全局轴上的交易日;
        weekly/daily:每 STREAM_WINDOW_WEEKS(WEEKS 或 DAYS)的周期首点。
        缓冲 = max_lookback_periods(策略声明,≥默认 60),weekly 单位=周,
        daily 单位=交易日。
        """
        axis = self.dates
        n = len(axis)
        start_idx = self._first_idx_ge(start_date)
        end_idx = self._last_idx_le(end_date)
        if start_idx is None or end_idx is None or start_idx > end_idx:
            return []

        is_daily = self.granularity == "daily"
        warmup = max(max_lookback_periods or 0, STREAM_WARMUP_WEEKS)
        window_len = (
            max(STREAM_WINDOW_DAYS, 1) if is_daily else max(STREAM_WINDOW_WEEKS, 1)
        )

        boundaries: list[int] = [start_idx]
        if frequency == "monthly" and not is_daily:
            # 粗切按窗长推进,切点吸附到最近的月首(切窗点必须 = 调仓周期边界,
            # 否则 screener_cache 在 period 中段断裂)。窗长始终 ≥ 目标窗长。
            cur = start_idx
            while True:
                target = cur + window_len
                if target >= end_idx:
                    break
                snap = self._latest_month_start_le(target)
                if snap is None or snap <= cur:
                    snap = target
                boundaries.append(snap)
                cur = snap
        else:
            # daily 粒度 / weekly 粒度非 monthly:等距切,月首不吸附
            # (daily 粒度 screen 走 daily frequency 或 weekly,period 内切窗
            #  仍要求边界=period 首点 → 切点吸附周期首日)
            cur = start_idx
            while True:
                target = cur + window_len
                if target >= end_idx:
                    break
                snap = self._latest_period_start_le(target, frequency)
                if snap is None or snap <= cur:
                    snap = target
                boundaries.append(snap)
                cur = snap
        boundaries.append(end_idx + 1)  # 终点哨兵

        windows: list[StreamWindow] = []
        for a, b in zip(boundaries[:-1], boundaries[1:]):
            if a >= b:
                continue
            buf = max(0, a - warmup)
            windows.append(
                StreamWindow(
                    iter_start_idx=a,
                    iter_end_idx=b - 1,
                    buffer_start_idx=buf,
                    period_start_date=axis[a],
                    period_end_date=axis[b - 1],
                )
            )
        logger.info(
            "stream plan: %d windows, granularity=%s, axis=%d, span=%s..%s, warmup=%d",
            len(windows), self.granularity, n, axis[start_idx], axis[end_idx], warmup,
        )
        return windows

    def _first_idx_ge(self, date: str) -> int | None:
        for i, d in enumerate(self.dates):
            if d >= date:
                return i
        return None

    def _last_idx_le(self, date: str) -> int | None:
        result = None
        for i, d in enumerate(self.dates):
            if d <= date:
                result = i
            else:
                break
        return result

    def _latest_month_start_le(self, idx: int) -> int | None:
        """idx 之前(含)最近的「月首」在全局轴上的位置(月首个交易日)。"""
        month = self.dates[idx][:7]
        for i in range(idx, -1, -1):
            if self.dates[i][:7] != month:
                return i + 1 if i + 1 <= idx else None
            if i == 0:
                return 0
        return None

    def _latest_period_start_le(self, idx: int, frequency: str) -> int | None:
        """idx 之前(含)最近 period 首点(调仓周期边界)。

        weekly:ISO 周首(周一);monthly:月首;daily:自然日首。
        切窗点必须落在 period 首点,避免 screener_cache 在 period 中段断裂。"""
        axis = self.dates
        from datetime import date as _d

        cur = _d.fromisoformat(axis[idx][:10])
        for i in range(idx, -1, -1):
            d_i = _d.fromisoformat(axis[i][:10])
            boundary = False
            if frequency == "monthly":
                boundary = d_i.month != cur.month or d_i.year != cur.year
            elif frequency == "weekly":
                boundary = d_i.isocalendar()[1] != cur.isocalendar()[1]
            else:  # daily frequency:任何交易日都可以是 period 边界
                boundary = True
            if boundary:
                return i + 1 if i + 1 <= idx else None
        return 0

    # ---------- 窗口装配 ----------

    def load_window(
        self, w: StreamWindow, valuation: bool = True
    ) -> dict[str, dict[str, pd.DataFrame]]:
        """装配窗口数据(与 MarketBundle 字段同构)。

        weekly 粒度:stock_data=weekly_data(引用复用),monthly 二次聚合,
        valuation 读物化采样文件。
        daily 粒度:stock_data=日线,weekly/monthly 由窗口日线聚合
        (与 resident data_cache 聚合口径一致),valuation 读物化采样文件。
        """
        buf_start_date = self.dates[w.buffer_start_idx]
        iter_end_date = self.dates[w.iter_end_idx]

        stock: dict[str, pd.DataFrame] = {}
        if self.granularity == "daily":
            # daily 原始 parquet 未复权 → 必须经 DuckDB qfq 分批查询
            # (与 resident data_cache 的 query_qfq_kline_bulk 同源,
            #  2026-12-30 一致性验证:raw 直读成交价差 2 倍)
            from services.market_data.duckdb_store import get_store

            store = get_store()
            syms = self.symbols
            for i in range(0, len(syms), STREAM_BATCH_SIZE):
                batch = syms[i : i + STREAM_BATCH_SIZE]
                part = store.query_qfq_kline_bulk(
                    market=self.market, symbols=batch,
                    start=buf_start_date, end=iter_end_date,
                )
                if _BUNDLE_FLOAT32:
                    for df_q in part.values():
                        _downcast(df_q, _FLOAT32_COLUMNS)
                stock.update(part)
                import gc as _gc

                _gc.collect()
        else:
            d = self._root
            files = [(sym, d / f"{sym}.parquet") for sym in self.symbols]

            def _read_one(item):
                sym, f = item
                if not f.exists():
                    return None
                df = pd.read_parquet(
                    f,
                    filters=[
                        ("date", ">=", buf_start_date),
                        ("date", "<=", iter_end_date),
                    ],
                )
                if df.empty:
                    return None
                return sym, df.sort_values("date").reset_index(drop=True)

            from concurrent.futures import ThreadPoolExecutor

            # pyarrow 读取释放 GIL,8 线程并行把 5524 文件 I/O 压缩 ~6x
            with ThreadPoolExecutor(max_workers=8) as pool:
                for res in pool.map(_read_one, files):
                    if res is not None:
                        stock[res[0]] = res[1]
        _compute_indicators_batched(stock)

        if self.granularity == "weekly":
            weekly = stock  # 引用复用
            monthly = _aggregate_monthly(stock)
        else:
            weekly = _aggregate_weekly(stock)
            monthly = _aggregate_monthly(stock)

        val = {}
        if valuation:
            val = _load_valuation_window(
                self.market, self.symbols, buf_start_date, iter_end_date, stock
            )

        logger.info(
            "stream window loaded: %s..%s (buffer=%s) syms=%d",
            self.dates[w.iter_start_idx], iter_end_date, buf_start_date, len(stock),
        )
        return {
            "stock_data": stock,
            "weekly_data": weekly,
            "monthly_data": monthly,
            "valuation_data": val,
        }


# ---------- 内部工具(与 data_cache 同口径) ----------

_FLOAT32_COLUMNS = ("open", "high", "low", "close", "volume", "amount")
_VALUATION_FLOAT32_COLUMNS = ("peTTM", "pbMRQ", "psTTM", "pcfNcfTTM")

_BUNDLE_FLOAT32 = os.getenv("DSA_BUNDLE_FLOAT32", "0") == "1"


def _downcast(df: pd.DataFrame, columns) -> pd.DataFrame:
    for c in columns:
        if c in df.columns and str(df[c].dtype) == "float64":
            df[c] = df[c].astype("float32")
    return df


def _compute_indicators_batched(stock: dict[str, pd.DataFrame]) -> None:
    """分批预算指标 + fp32(每 500 只 collect 一次,控制 fp64 中间态峰值)。"""
    import gc

    from services.backtest.indicators import compute_indicators

    syms = list(stock.keys())
    for i in range(0, len(syms), STREAM_BATCH_SIZE):
        for sym in syms[i : i + STREAM_BATCH_SIZE]:
            stock[sym] = compute_indicators(stock[sym])
            if _BUNDLE_FLOAT32:
                for c in stock[sym].columns:
                    if c != "date" and str(stock[sym][c].dtype) == "float64":
                        stock[sym][c] = stock[sym][c].astype("float32")
        gc.collect()


def _aggregate_weekly(
    stock: dict[str, pd.DataFrame]
) -> dict[str, pd.DataFrame]:
    """窗口日线 → 周线聚合(与 resident data_cache._aggregate_and_compute 口径一致)。"""
    from services.backtest.indicators import compute_indicators
    from services.market_data.stock_data import aggregate_kline

    weekly: dict[str, pd.DataFrame] = {}
    for sym, df in stock.items():
        w = aggregate_kline(df, period="weekly")
        if w is not None and not w.empty:
            w = w.sort_values("date").reset_index(drop=True)
            weekly[sym] = compute_indicators(w)
    return weekly


def _aggregate_monthly(
    stock: dict[str, pd.DataFrame]
) -> dict[str, pd.DataFrame]:
    """窗口周线 → 月线聚合(与 data_cache weekly 模式口径一致)。"""
    from services.backtest.indicators import compute_indicators
    from services.market_data.stock_data import aggregate_kline

    monthly: dict[str, pd.DataFrame] = {}
    for sym, df in stock.items():
        m = aggregate_kline(df, period="monthly")
        if m is not None and not m.empty:
            m = m.sort_values("date").reset_index(drop=True)
            monthly[sym] = compute_indicators(m)
    return monthly


def _load_valuation_window(
    market: str,
    symbols: list[str],
    start_date: str,
    end_date: str,
    stock: dict[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    """窗口估值:读物化周采样单文件(build_weekly 顺带产出),filters 下推。

    曾实现为分批查日级大视图(~110s/窗);采样是确定性变换,物化后单文件
    filters 读取 ~3s。文件缺失时回落分批路径并告警。"""
    import gc

    vfile = weekly_dir(market) / "valuation_weekly.parquet"
    if not vfile.exists():
        logger.warning(
            "valuation_weekly.parquet missing — fallback to batched daily query"
        )
        return _load_valuation_window_batched(market, symbols, start_date, end_date, stock)

    out: dict[str, pd.DataFrame] = {}
    symset = set(symbols)
    df = pd.read_parquet(
        vfile,
        filters=[
            ("_symbol", "in", list(symset)),
            ("date", ">=", start_date),
            ("date", "<=", end_date),
        ],
    )
    for sym, g in df.groupby("_symbol", sort=False):
        w_df = stock.get(sym)
        if w_df is None or g.empty:
            continue
        # 物化文件已按周线日期对齐;窗段截取后与 stock 行对齐由 as-of 语义保证
        dates = pd.DataFrame({"date": w_df["date"]})
        vv = g[["date", "peTTM", "pbMRQ", "psTTM", "pcfNcfTTM"]].copy()
        sampled = pd.merge_asof(
            dates.assign(_dt=pd.to_datetime(dates["date"])).sort_values("_dt"),
            vv.assign(_dt=pd.to_datetime(vv["date"])).sort_values("_dt"),
            on="_dt", direction="backward",
        )
        sampled["date"] = sampled["_dt"].dt.strftime("%Y-%m-%d")
        sampled = sampled.drop(columns=["_dt"])
        if _BUNDLE_FLOAT32:
            sampled = _downcast(sampled, _VALUATION_FLOAT32_COLUMNS)
        out[sym] = sampled.reset_index(drop=True)
    del df
    gc.collect()
    return out


def _load_valuation_window_batched(
    market: str,
    symbols: list[str],
    start_date: str,
    end_date: str,
    stock: dict[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    """回退路径:分批读日级大视图 → 逐批 as-of 采样 → fp32 → 释放(~110s/窗)。"""
    import gc

    from services.market_data.duckdb_store import get_store

    store = get_store()
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), STREAM_BATCH_SIZE):
        batch = symbols[i : i + STREAM_BATCH_SIZE]
        try:
            dv = store.query_valuation_bulk(market, batch, start=start_date)
        except Exception as e:  # noqa: BLE001
            logger.exception("stream valuation batch failed offset=%d: %s", i, e)
            continue
        for sym, v in dv.items():
            w_df = stock.get(sym)
            if w_df is None or v is None or v.empty:
                continue
            dates = pd.DataFrame({"_dt": pd.to_datetime(w_df["date"])})
            vv = v.copy()
            vv["_dt"] = pd.to_datetime(vv["date"])
            sampled = pd.merge_asof(
                dates.sort_values("_dt"), vv.sort_values("_dt"),
                on="_dt", direction="backward",
            )
            sampled["date"] = sampled["_dt"].dt.strftime("%Y-%m-%d")
            sampled = sampled.drop(columns=["_dt"])
            if _BUNDLE_FLOAT32:
                sampled = _downcast(sampled, _VALUATION_FLOAT32_COLUMNS)
            out[sym] = sampled.reset_index(drop=True)
        del dv
        gc.collect()
    return out
