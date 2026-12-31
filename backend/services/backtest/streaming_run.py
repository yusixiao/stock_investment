"""流式回测驱动器 — 按时间窗装配数据、跨窗续跑引擎(feat/weekly-engine 二期)。

docs/plans/2026-12-29-weekly-streaming.md:DSA_BUNDLE_MODE=stream 时
execution seam 走本模块;resident 模式走原 data_cache 预载路径,行为不变。

一致性门槛:同策略同窗口 streaming_run 与 resident 引擎的 equity_curve /
raw_trades 逐字节 diff=0(验证脚本 scripts/verify_streaming.py)。
"""

from __future__ import annotations

import logging

from services.backtest.engine import BacktestEngine
from services.backtest.streaming import StreamingWindowProvider

logger = logging.getLogger(__name__)


def streaming_run(strategy, symbols, start_date, end_date, granularity: str = "weekly") -> dict:
    """流式跑一个完整回测窗口(weekly/daily 粒度可选)。

    - 常驻层(财务/分红/指数)由 data_cache resident 路径提供;
    - 价格序列按 StreamingWindowProvider 装配窗口,跑完释放;
    - 跨窗状态经 engine.initial_state/final_state 传递。
    返回结构与 BacktestEngine.run() 相同(metrics/equity_curve/trades/...),
    数据由最终窗的状态聚合。

    granularity:
    - "weekly":数据底座 = 物化周线,要求 BUNDLE_GRANULARITY=weekly
      (周线引擎模式)。
    - "daily":数据底座 = 日线 parquet,时间轴 = 日线并集;resident 常驻
      模式亦可调用(daily 常驻 bundle 在大内存机器可用,流式在小内存机器
      可用 —— 两种模式都能跑 daily 回测,结果逐字节一致为目标)。
    """
    provider = StreamingWindowProvider("A", symbols=symbols, granularity=granularity)
    windows = provider.plan_windows(
        start_date,
        end_date,
        frequency=strategy.frequency,
        max_lookback_periods=getattr(strategy, "max_lookback_periods", 60),
    )
    if not windows:
        raise ValueError(f"streaming: no window in [{start_date}, {end_date}]")

    state: dict | None = None
    last_result: dict | None = None
    # 常驻层只加载一次(财务/分红是随机回溯数据,跨窗复用;每窗重拉 = 5×40s 浪费)
    resident_div = _resident_dividends(provider.symbols)
    resident_fin = {
        kind: _resident_financial(provider.symbols, kind)
        for kind in ("financial", "balance", "cashflow", "income")
    }
    # 决策日志:stream 模式开启(screen skip 原因排查依赖 strategy.screen.skip)
    from config import LOG_DIR as _LOG_DIR

    log_dir = _LOG_DIR / "streaming" / f"{start_date}_{end_date}".replace(":", "")
    log_dir.mkdir(parents=True, exist_ok=True)
    for i, w in enumerate(windows, 1):
        parts = provider.load_window(w)
        eng = BacktestEngine(
            strategy=strategy,
            stock_data=parts["stock_data"],
            valuation_data=parts["valuation_data"],
            dividend_data=resident_div,
            financial_data=resident_fin["financial"],
            balance_data=resident_fin["balance"],
            cashflow_data=resident_fin["cashflow"],
            income_data=resident_fin["income"],
            weekly_data=parts["weekly_data"],
            monthly_data=parts["monthly_data"],
            iter_start=w.iter_start_idx,
            iter_end=w.iter_end_idx,
            enable_decision_log=True,
            log_dir=log_dir,
            dates_override=provider.dates,
        )

        last_result = eng.run(initial_state=state)
        state = eng.final_state
        logger.info(
            "streaming window %d/%d done: %s..%s trades=%d equity_pts=%d",
            i, len(windows), w.period_start_date, w.period_end_date,
            len(last_result["raw_trades"]), len(last_result["equity_curve"]),
        )
        # 窗口生命周期(2026-12-30 服务器 OOM 修复):eng 持有本窗全部数据
        # (MarketData._period_cache/_ohlc_arrays/_indicator_arrays + 静态表),
        # 不 del 则下一窗装配时叠加 → 2.4G+ 触顶。last_engine 改为持有
        # 引擎级轻引用(仅 end_prices 计算所需的市场元数据)。
        last_engine_ref = {
            "dates": provider.dates,
            "symbols": list(parts["stock_data"].keys()),
        }
        del eng, parts, last_result
        import gc as _gc

        _gc.collect()

    assert state is not None
    # 窗口 result 的 metrics 只覆盖末窗 → 用累积 equity_curve + all_trades 重算
    from services.backtest.analyzer import compute_metrics, pair_round_trips

    broker = state["broker"]
    final = {
        "metrics": compute_metrics(
            state["equity_curve"], broker.all_trades, broker.portfolio.initial_capital
        ),
        "equity_curve": state["equity_curve"],
        "trades": pair_round_trips(broker.all_trades),
        "raw_trades": broker.all_trades,
        "end_prices": _end_prices_from_symbols(last_engine_ref, broker),
        "streaming": {
            "windows": len(windows),
            "start": windows[0].period_start_date,
            "end": windows[-1].period_end_date,
        },
    }
    final.pop("data_context", None)
    return final


def _end_prices_from_symbols(last_engine_ref, broker) -> dict[str, float]:
    """末交易日收盘价:end_prices 只在最后窗数据尚在内存时可直接取;
    流式模式下窗口已释放,回退为读周线单文件最后一行(等价语义)。"""
    from services.market_data.updaters.weekly_builder import weekly_dir

    out: dict[str, float] = {}
    d = weekly_dir("A")
    for t in broker.all_trades:
        sym = t["symbol"]
        if sym in out:
            continue
        f = d / f"{sym}.parquet"
        if not f.exists():
            continue
        try:
            df = pd_read_last_close(f)
            if df is not None:
                out[sym] = df
        except Exception:  # noqa: BLE001
            continue
    return out


def pd_read_last_close(f):
    import pandas as pd

    df = pd.read_parquet(f, columns=["date", "close"])
    if df.empty:
        return None
    return float(df.sort_values("date")["close"].iloc[-1])


def _resident_dividends(symbols):
    from services.backtest.data_cache import _load_dividend

    return _load_dividend("A", symbols)


# 流式财务预取:走 DuckDB 统一查询入口(铁律:数据只能从 DuckDB 读)。
# query_periodic_report_bulk 已内置分批 fetch(500 只/批,峰值 ~0.3G,
# 2026-12-29 全量 4 表实测 14s/1.36G),不再需要 lite 直读绕行。

def _resident_financial(symbols, kind: str):
    from services.backtest.data_cache import (
        _load_balance,
        _load_cashflow,
        _load_financial,
        _load_income,
    )

    fn = {
        "financial": _load_financial,
        "balance": _load_balance,
        "cashflow": _load_cashflow,
        "income": _load_income,
    }[kind]
    return fn("A", symbols)
