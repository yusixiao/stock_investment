"""流式 scan 驱动器 — 策略雷达/监控在 stream 模式下的分窗扫描。

与 streaming_run 同框架:窗内 run_scan 累加 events(无 broker 状态),
末窗保留 stock_data 供 aggregate_scan_hits 取最新价。
"""

from __future__ import annotations

import logging

from services.backtest.execution import aggregate_scan_hits
from services.backtest.streaming import StreamingWindowProvider

logger = logging.getLogger(__name__)


def streaming_scan(
    strategy,
    symbols: list[str] | None,
    start_date: str,
    end_date: str,
    market: str = "A",
    granularity: str = "weekly",
) -> dict:
    """分窗跑 run_scan,聚合 events;返回与 resident scan 同构的 events/dates。"""
    provider = StreamingWindowProvider(market, symbols=symbols, granularity=granularity)
    windows = provider.plan_windows(
        start_date,
        end_date,
        frequency=strategy.frequency,
        max_lookback_periods=getattr(strategy, "max_lookback_periods", 60),
    )
    if not windows:
        raise ValueError(f"streaming_scan: no window in [{start_date}, {end_date}]")

    events: dict[str, list[tuple[str, dict]]] = {}
    all_dates: list[str] = []
    all_symbols_count = 0
    last_parts: dict | None = None
    for i, w in enumerate(windows, 1):
        parts = provider.load_window(w, valuation=not last_parts)
        md_kwargs = dict(
            stock_data=parts["stock_data"],
            weekly_data=parts["weekly_data"],
            monthly_data=parts["monthly_data"],
            dividend=_resident_dividends(provider.symbols),
            financial=_resident_financial(provider.symbols, "financial"),
            balance=_resident_financial(provider.symbols, "balance"),
            cashflow=_resident_financial(provider.symbols, "cashflow"),
            income=_resident_financial(provider.symbols, "income"),
            frequency=strategy.frequency,
            dates_override=provider.dates,
        )
        if last_parts is None:
            md_kwargs["valuation"] = parts["valuation_data"]
        from services.backtest.market_data import MarketData
        from services.backtest.engine import BacktestEngine

        eng = BacktestEngine(
            strategy=strategy,
            stock_data=parts["stock_data"],
            valuation_data=parts["valuation_data"],
            dividend_data=md_kwargs["dividend"],
            financial_data=md_kwargs["financial"],
            balance_data=md_kwargs["balance"],
            cashflow_data=md_kwargs["cashflow"],
            income_data=md_kwargs["income"],
            weekly_data=parts["weekly_data"],
            monthly_data=parts["monthly_data"],
            iter_start=w.iter_start_idx,
            iter_end=w.iter_end_idx,
            enable_decision_log=False,
            dates_override=provider.dates,
        )
        scan = eng.run_scan()
        for sym, evs in scan["events"].items():
            events.setdefault(sym, []).extend(evs)
        all_dates.extend(scan["dates"])
        all_symbols_count = max(all_symbols_count, scan["all_symbols_count"])
        last_parts = parts
        logger.info(
            "streaming scan window %d/%d done: %s..%s events=%d",
            i, len(windows), w.period_start_date, w.period_end_date,
            sum(len(v) for v in scan["events"].values()),
        )

    assert last_parts is not None
    return {
        "events": events,
        "dates": all_dates,
        "all_symbols_count": all_symbols_count,
        "_last_stock_data": last_parts["stock_data"],
    }


def streaming_scan_hits(
    strategy,
    symbols: list[str] | None,
    start_date: str,
    end_date: str,
    market: str = "A",
) -> list[dict]:
    """streaming_scan + aggregate_scan_hits 一步到位(公共 hits 载荷)。"""
    result = streaming_scan(strategy, symbols, start_date, end_date, market)
    return aggregate_scan_hits(
        result["events"], result["_last_stock_data"], market
    )


def _resident_dividends(symbols):
    from services.backtest.data_cache import _load_dividend

    return _load_dividend("A", symbols)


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
