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
    """周线流式窗口装配器(weekly 粒度;daily 粒度同框架后续跟随)。"""

    def __init__(self, market: str = "A", symbols: list[str] | None = None):
        self.market = market.upper()
        self.dates: list[str] = load_dates_index(market)
        self.weekly_root = weekly_dir(market)
        if symbols is None:
            # 排除元文件(_dates.json 不匹配 *.parquet;valuation_weekly 会匹配)
            symbols = sorted(
                p.stem
                for p in self.weekly_root.glob("*.parquet")
                if p.stem != "valuation_weekly"
            )
        self.symbols = symbols
        self._date_pos = {d: i for i, d in enumerate(self.dates)}

    # ---------- 窗口规划 ----------

    def plan_windows(
        self, start_date: str, end_date: str, frequency: str = "weekly"
    ) -> list[StreamWindow]:
        """按调仓周期边界切窗。

        monthly:切窗点 = 每月首个出现在全局轴上的交易日;
        weekly/daily:每 STREAM_WINDOW_WEEKS 周的周期首点。
        缓冲起点 = max(0, iter_start_idx - STREAM_WARMUP_WEEKS)。
        """
        axis = self.dates
        n = len(axis)
        start_idx = self._first_idx_ge(start_date)
        end_idx = self._last_idx_le(end_date)
        if start_idx is None or end_idx is None or start_idx > end_idx:
            return []

        boundaries: list[int] = [start_idx]
        if frequency == "monthly":
            # 粗切按窗长推进,切点吸附到最近的月首(切窗点必须 = 调仓周期边界,
            # 否则 screener_cache 在 period 中段断裂)。窗长始终 ≥ 目标窗长。
            cur = start_idx
            while True:
                target = cur + max(STREAM_WINDOW_WEEKS, 1)
                if target >= end_idx:
                    break
                snap = self._latest_month_start_le(target)
                if snap is None or snap <= cur:
                    snap = target
                boundaries.append(snap)
                cur = snap
        else:
            step = max(STREAM_WINDOW_WEEKS, 1)
            boundaries.extend(range(start_idx + step, end_idx + 1, step))
        boundaries.append(end_idx + 1)  # 终点哨兵

        windows: list[StreamWindow] = []
        for a, b in zip(boundaries[:-1], boundaries[1:]):
            if a >= b:
                continue
            buf = max(0, a - STREAM_WARMUP_WEEKS)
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
            "stream plan: %d windows, axis=%d, span=%s..%s",
            len(windows), n, axis[start_idx], axis[end_idx],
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

    # ---------- 窗口装配 ----------

    def load_window(
        self, w: StreamWindow, valuation: bool = True
    ) -> dict[str, dict[str, pd.DataFrame]]:
        """装配窗口数据(与 MarketBundle 字段同构,周线模式语义)。

        返回 {stock_data, weekly_data, monthly_data, valuation_data}——
        stock_data/weekly_data 是同一 dict(周线模式引用复用语义),
        monthly 由窗口数据二次聚合,valuation 分批读日级 as-of 采样。
        """
        buf_start_date = self.dates[w.buffer_start_idx]
        iter_end_date = self.dates[w.iter_end_idx]

        stock: dict[str, pd.DataFrame] = {}
        d = self.weekly_root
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
            "weekly_data": stock,  # 周线模式引用复用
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
