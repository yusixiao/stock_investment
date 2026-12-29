"""qfq 周线物化器 — 把日线(经前复权)聚合成周线 parquet 落盘。

背景(2026-12-28,feat/weekly-engine):
低内存部署的周线引擎需要磁盘上有物化周线,而不是加载时从日线现算。
- qfq 语义:与 DuckDBStore.query_qfq_kline_bulk 完全同源(复用同一 ASOF JOIN
  查询),保证「日线模式聚合出的 weekly」与「物化 weekly」逐字节一致。
- 除权安全:qfq 先行、聚合在后。除权日落在周中时,raw 周线 OHLC 会混入
  复权前后价;先 qfq 再聚合天然规避。
- 输出 schema 与 daily 相同 7 列(date/open/high/low/close/volume/amount),
  date = 每周最后一个真实交易日(aggregate_kline W-FRI 语义),升序。
- 增量策略:refresh 后全量重建(~80s / 5524 只,每日一次可接受);后续若
  MarketUpdateResult 提供股票清单,可切换到 build_symbols 增量。
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pandas as pd

from config import MARKET_DIR
from services.market_data.duckdb_store import get_store
from services.market_data.stock_data import aggregate_kline

logger = logging.getLogger(__name__)

# 分批大小:控制 qfq 查询的中间物化峰值(500 只 ≈ 0.4G float64)
BATCH_SIZE = 500

WEEKLY_DIR_NAME = "weekly"
VALUATION_WEEKLY_NAME = "valuation_weekly.parquet"
DATES_INDEX_NAME = "_dates.json"


def weekly_dir(market: str) -> Path:
    return MARKET_DIR / market / WEEKLY_DIR_NAME


def dates_index_path(market: str) -> Path:
    return weekly_dir(market) / DATES_INDEX_NAME


def save_dates_index(market: str) -> int:
    """物化后落盘全局时间轴(全市场周五并集,升序去重)。

    stream 模式启动时零扫描拿到全局轴(2026-12-29 流式方案)。"""
    import json

    d = weekly_dir(market)
    dates: set[str] = set()
    for p in d.glob("*.parquet"):
        dates.update(pd.read_parquet(p, columns=["date"])["date"])
    ordered = sorted(dates)
    dates_index_path(market).write_text(json.dumps(ordered), encoding="utf-8")
    logger.info("weekly dates index saved: market=%s days=%d", market, len(ordered))
    return len(ordered)


def load_dates_index(market: str) -> list[str]:
    """读全局时间轴;无索引时即时构建并落盘(懒初始化)。"""
    p = dates_index_path(market)
    if not p.exists():
        save_dates_index(market)
    import json

    return json.loads(p.read_text(encoding="utf-8"))


def build_valuation_weekly(market: str = "A") -> dict:
    """日级估值 → 周五 as-of 采样,物化单文件 data/market/{mkt}/weekly/
    valuation_weekly.parquet(_symbol, date, peTTM, pbMRQ, psTTM, pcfNcfTTM)。

    动机(2026-12-29):流式 load_window 若每窗重查日级估值(DuckDB 大视图
    分批查询)需 ~110s/窗;采样是确定性变换,物化后窗口读取走单文件
    filters 下推(~3s)。跟随 build_weekly 一起产出(周线 date 是采样锚)。"""
    import time as _t

    t0 = _t.time()
    from services.market_data.duckdb_store import get_store

    store = get_store()
    vd = store.query_valuation_bulk(market, None)  # 全量日级,一次性
    rows: list[pd.DataFrame] = []
    d = weekly_dir(market)
    for sym, v in vd.items():
        f = d / f"{sym}.parquet"
        if not f.exists() or v is None or v.empty:
            continue
        wd = pd.read_parquet(f, columns=["date"])
        dates = pd.DataFrame({"_dt": pd.to_datetime(wd["date"])})
        vv = v.copy()
        vv["_dt"] = pd.to_datetime(vv["date"])
        sampled = pd.merge_asof(
            dates.sort_values("_dt"), vv.sort_values("_dt"),
            on="_dt", direction="backward",
        )
        sampled["date"] = sampled["_dt"].dt.strftime("%Y-%m-%d")
        sampled = sampled.drop(columns=["_dt"])
        sampled["_symbol"] = sym
        rows.append(sampled.reset_index(drop=True))
    if not rows:
        logger.warning("valuation_weekly: no data for market=%s", market)
        return {"rows": 0, "symbols": 0}
    merged = pd.concat(rows, ignore_index=True)
    merged = merged.sort_values(["_symbol", "date"]).reset_index(drop=True)
    out = d / VALUATION_WEEKLY_NAME
    tmp = d / "valuation_weekly.tmp"
    merged.to_parquet(tmp, index=False)
    tmp.replace(out)
    elapsed = _t.time() - t0
    logger.info(
        "valuation_weekly saved: market=%s rows=%d syms=%d elapsed=%.1fs",
        market, len(merged), merged["_symbol"].nunique(), elapsed,
    )
    return {"rows": len(merged), "symbols": int(merged["_symbol"].nunique()), "elapsed_sec": round(elapsed, 1)}


def list_weekly_symbols(market: str) -> list[str]:
    d = weekly_dir(market)
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.parquet"))


def build_weekly(market: str, symbols: list[str] | None = None) -> dict:
    """(重)构建周线 parquet。symbols=None 时全市场全量重建。

    返回 {built, skipped_empty, elapsed_sec}。写入临时文件后原子改名,
    中断不会留下半截文件。
    """
    import time

    t0 = time.time()
    store = get_store()
    out_dir = weekly_dir(market)
    out_dir.mkdir(parents=True, exist_ok=True)

    if symbols is None:
        symbols = store.query(
            f"SELECT DISTINCT _symbol FROM v_{market.lower()}_daily ORDER BY _symbol"
        )["_symbol"].tolist()

    built, empty = 0, 0
    for i in range(0, len(symbols), BATCH_SIZE):
        batch = symbols[i : i + BATCH_SIZE]
        qfq = store.query_qfq_kline_bulk(market=market, symbols=batch)
        for sym in batch:
            df = qfq.get(sym)
            if df is None or df.empty:
                empty += 1
                continue
            weekly = aggregate_kline(df, period="weekly")
            if weekly is None or weekly.empty:
                empty += 1
                continue
            # 升序落盘(与 daily parquet 语义一致;data_cache 加载时会再 sort)
            tmp = out_dir / f"{sym}.tmp"
            weekly.to_parquet(tmp, index=False)
            tmp.replace(out_dir / f"{sym}.parquet")
            built += 1

    elapsed = time.time() - t0
    # 全局时间轴 + 周采样估值同步产出(stream 模式依赖)
    n_dates = save_dates_index(market)
    try:
        build_valuation_weekly(market)
    except Exception as exc:  # noqa: BLE001 — 估值物化失败不阻断周线交付
        logger.warning("valuation_weekly build failed: %s", exc)
    logger.info(
        "weekly build done: market=%s built=%d empty=%d dates=%d elapsed=%.1fs",
        market, built, empty, n_dates, elapsed,
    )
    return {"built": built, "skipped_empty": empty, "dates": n_dates, "elapsed_sec": round(elapsed, 1)}


def sync_weekly_symbols(market: str, symbols: list[str]) -> dict:
    """增量:只重建指定股票(日线更新后调用;当前 updater 无股票清单,
    暂由 build_weekly 全量覆盖,本函数预留给将来增量切换)。"""
    return build_weekly(market, symbols=symbols)


def remove_weekly_stale(market: str, valid_symbols: set[str]) -> int:
    """删除日线中已不存在的股票的周线文件(退市清理)。返回删除数。"""
    d = weekly_dir(market)
    if not d.exists():
        return 0
    removed = 0
    for p in d.glob("*.parquet"):
        if p.stem not in valid_symbols:
            p.unlink()
            removed += 1
    if removed:
        logger.info("weekly stale cleanup: market=%s removed=%d", market, removed)
    return removed
