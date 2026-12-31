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
    _unused_result, last_parts, state = driver.drive(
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
        "end_prices": _end_prices_from_window(
            last_parts["stock_data"],
            windows[-1].period_end_date,
            {t["symbol"] for t in broker.all_trades},
        ),
        "streaming": {
            "windows": len(windows),
            "start": windows[0].period_start_date,
            "end": windows[-1].period_end_date,
        },
    }
    return final


def _end_prices_from_window(
    last_stock: dict, iter_end_date: str, traded_symbols: set
) -> dict[str, float]:
    """末交易日收盘价(与 resident engine.run() 同源同语义:iter_end 当日
    bar 的 close,strict=False 回退最近交易日)。

    从仍驻内存的末窗 qfq stock_data 直接取 —— 运行时不再读周线 parquet
    文件(R3-S3 修复 ADR-0002 运行时旁路;旧实现读文件末行,当回测窗口
    早于数据集末尾时与 resident 存在偏差)。traded symbol 不在末窗数据
    (如已退市)时跳过,与 engine 的 bar=None 分支一致。"""
    out: dict[str, float] = {}
    for sym in traded_symbols:
        df = last_stock.get(sym)
        if df is None or df.empty:
            continue
        sub = df[df["date"] <= iter_end_date]
        if len(sub):
            out[sym] = float(sub["close"].iloc[-1])
    return out
