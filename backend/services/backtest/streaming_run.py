"""流式回测驱动器 — 按时间窗装配数据、跨窗续跑引擎(feat/weekly-engine 二期)。

docs/plans/2026-12-29-weekly-streaming.md:DSA_BUNDLE_MODE=stream 时
execution seam 走本模块;resident 模式走原 data_cache 预载路径,行为不变。

一致性门槛:同策略同窗口 streaming_run 与 resident 引擎的 equity_curve /
raw_trades 逐字节 diff=0(验证脚本 scripts/verify_streaming.py + pytest
backend/tests/test_streaming_byte_identical.py)。

R2 评审候选 3:窗循环骨架(常驻层一次装配 / engine 构造 / 生命周期释放)
已收拢到 streaming_driver.StreamingDriver,本模块只保留 run 语义的
execute_window(状态传递)与末窗聚合(metrics 重算 / end_prices)。
"""

from __future__ import annotations

import logging

from services.backtest.streaming import StreamingWindowProvider
from services.backtest.streaming_driver import StreamingDriver

logger = logging.getLogger(__name__)


def streaming_run(strategy, symbols, start_date, end_date, granularity: str = "weekly") -> dict:
    """流式跑一个完整回测窗口(weekly/daily 粒度可选)。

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

    # 决策日志:stream 模式开启(screen skip 原因排查依赖 strategy.screen.skip)
    from config import LOG_DIR as _LOG_DIR

    log_dir = _LOG_DIR / "streaming" / f"{start_date}_{end_date}".replace(":", "")
    log_dir.mkdir(parents=True, exist_ok=True)

    def _exec_window(i, w, eng, parts, carry):
        result = eng.run(initial_state=carry)
        logger.info(
            "streaming window %d/%d done: %s..%s trades=%d equity_pts=%d",
            i, len(windows), w.period_start_date, w.period_end_date,
            len(result["raw_trades"]), len(result["equity_curve"]),
        )
        return result, eng.final_state

    driver = StreamingDriver(provider, strategy)
    _last_result, last_parts, state = driver.drive(
        windows, _exec_window, log_dir=log_dir
    )

    assert state is not None
    assert last_parts is not None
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
        "end_prices": _end_prices_from_symbols(broker.all_trades),
        "streaming": {
            "windows": len(windows),
            "start": windows[0].period_start_date,
            "end": windows[-1].period_end_date,
        },
    }
    final.pop("data_context", None)
    return final


def _end_prices_from_symbols(all_trades) -> dict[str, float]:
    """末交易日收盘价:流式模式下窗口已释放,回退为读周线单文件最后一行
    (与 resident 末窗内存取价等价语义;逐 trade symbol 去重读文件)。"""
    from services.market_data.updaters.weekly_builder import weekly_dir

    out: dict[str, float] = {}
    d = weekly_dir("A")
    for t in all_trades:
        sym = t["symbol"]
        if sym in out:
            continue
        f = d / f"{sym}.parquet"
        if not f.exists():
            continue
        try:
            close = pd_read_last_close(f)
            if close is not None:
                out[sym] = close
        except Exception:  # noqa: BLE001
            continue
    return out


def pd_read_last_close(f):
    import pandas as pd

    df = pd.read_parquet(f, columns=["date", "close"])
    if df.empty:
        return None
    return float(df.sort_values("date")["close"].iloc[-1])
