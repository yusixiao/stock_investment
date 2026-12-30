"""流式回测驱动器 — 按时间窗装配数据、跨窗续跑引擎(feat/weekly-engine 二期)。

docs/plans/2026-12-29-weekly-streaming.md:DSA_BUNDLE_MODE=stream 时
execution seam 走本模块;resident 模式走原 data_cache 预载路径,行为不变。

一致性门槛:同策略同窗口 streaming_run 与 resident 引擎的 equity_curve /
raw_trades 逐字节 diff=0(验证脚本 scripts/verify_streaming.py)。
"""

from __future__ import annotations

import logging

from config import BUNDLE_GRANULARITY
from services.backtest.analyzer import compute_metrics, pair_round_trips
from services.backtest.engine import BacktestEngine
from services.backtest.streaming import StreamingWindowProvider

logger = logging.getLogger(__name__)


def streaming_run(strategy, symbols, start_date, end_date) -> dict:
    """流式跑一个完整回测窗口(weekly 粒度,周线模式限定)。

    - 常驻层(财务/分红/指数)由 data_cache resident 路径提供;
    - 价格序列按 StreamingWindowProvider 装配窗口,跑完释放;
    - 跨窗状态经 engine.initial_state/final_state 传递。
    返回结构与 BacktestEngine.run() 相同(metrics/equity_curve/trades/...),
    数据由最终窗的状态聚合。
    """
    if BUNDLE_GRANULARITY != "weekly":
        raise ValueError("streaming_run requires weekly bundle mode")
    provider = StreamingWindowProvider("A", symbols=symbols)
    windows = provider.plan_windows(start_date, end_date, frequency=strategy.frequency)
    if not windows:
        raise ValueError(f"streaming: no window in [{start_date}, {end_date}]")

    state: dict | None = None
    last_result: dict | None = None
    last_engine: BacktestEngine | None = None
    # 常驻层只加载一次(财务/分红是随机回溯数据,跨窗复用;每窗重拉 = 5×40s 浪费)
    resident_div = _resident_dividends(provider.symbols)
    resident_fin = {
        kind: _resident_financial(provider.symbols, kind)
        for kind in ("financial", "balance", "cashflow", "income")
    }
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
            enable_decision_log=False,
            dates_override=provider.dates,
        )

        last_result = eng.run(initial_state=state)
        last_engine = eng
        state = eng.final_state
        logger.info(
            "streaming window %d/%d done: %s..%s trades=%d equity_pts=%d",
            i, len(windows), w.period_start_date, w.period_end_date,
            len(last_result["raw_trades"]), len(last_result["equity_curve"]),
        )

    assert last_result is not None
    # 窗口 result 的 metrics 只覆盖末窗 → 用累积 equity_curve + all_trades 重算
    from services.backtest.analyzer import compute_metrics

    broker = state["broker"]
    final = {
        "metrics": compute_metrics(
            state["equity_curve"], broker.all_trades, broker.portfolio.initial_capital
        ),
        "equity_curve": state["equity_curve"],
        "trades": pair_round_trips(broker.all_trades),
        "raw_trades": broker.all_trades,
        "end_prices": _end_prices(last_engine._market_data, broker),
        "streaming": {
            "windows": len(windows),
            "start": windows[0].period_start_date,
            "end": windows[-1].period_end_date,
        },
    }
    final.pop("data_context", None)
    return final


def _end_prices(market_data, broker) -> dict[str, float]:
    out: dict[str, float] = {}
    for t in broker.all_trades:
        sym = t["symbol"]
        if sym in out:
            continue
        bar = market_data.get_bar_at(sym, len(market_data.dates) - 1, strict=False)
        if bar is not None:
            out[sym] = float(bar["close"])
    return out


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
