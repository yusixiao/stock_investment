"""流式 scan 驱动器 — 策略雷达/监控在 stream 模式下的分窗扫描。

与 streaming_run 同框架(窗循环骨架已收拢到
streaming_driver.StreamingDriver,R2 评审候选 3):窗内 run_scan 累加
events(无 broker 状态),末窗保留 stock_data 供 aggregate_scan_hits
取最新价。此前 scan 每窗重拉常驻层(财务/分红 5×40s 级浪费)的结构性
漂移由骨架根除:常驻层只在窗循环前装配一次。
"""

from __future__ import annotations

import logging

from services.backtest.execution import aggregate_scan_hits
from services.backtest.streaming import StreamingWindowProvider
from services.backtest.streaming_driver import StreamingDriver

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

    def _exec_window(i, w, eng, parts, carry):
        nonlocal all_symbols_count
        scan = eng.run_scan()
        for sym, evs in scan["events"].items():
            events.setdefault(sym, []).extend(evs)
        all_dates.extend(scan["dates"])
        all_symbols_count = max(all_symbols_count, scan["all_symbols_count"])
        logger.info(
            "streaming scan window %d/%d done: %s..%s events=%d",
            i, len(windows), w.period_start_date, w.period_end_date,
            sum(len(v) for v in scan["events"].values()),
        )
        return scan, None

    driver = StreamingDriver(provider, strategy)
    # valuation_first_only = scan 现行为(仅首窗装载估值);已知与 resident
    # 的每窗估值漂移,待 run_scan 估值语义统一后改 False。
    _last_scan, last_parts, _carry = driver.drive(
        windows, _exec_window, valuation_first_only=True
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
