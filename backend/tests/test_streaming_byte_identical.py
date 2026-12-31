"""流式逐字节一致性门槛测试(ADR-0001)。

mini fixture:2 只股票 × 80 周合成周线,物化到 tmp MARKET_DIR
(weekly parquet + valuation_weekly + _dates.json);resident
(BacktestEngine 直跑全程)与 streaming_run(切窗流式)各跑同一
MA 交叉策略,断言 metrics / equity_curve / raw_trades 完全一致。

任何 streaming / DataAssembly 装配改动,本测试与 scripts/verify_streaming.py
是合入前的双重门槛(本测试 CI 可跑 ~秒级,verify 脚本跑全量真实数据)。
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from services.backtest.strategy_base import Strategy


N_WEEKS = 80
START = "2022-10-07"  # 约第 40 周,留足 warmup buffer
END = "2023-06-02"  # 末个周五

SYMS = ("000001", "600000")


def _gen_weekly(sym: str) -> pd.DataFrame:
    """确定性合成周线:MA5/MA20 多次交叉,保证两侧都有交易可比。"""
    dates = [d.strftime("%Y-%m-%d") for d in pd.date_range("2022-01-07", periods=N_WEEKS, freq="W-FRI")]
    if sym == "000001":
        closes = [10 + 3 * __import__("math").sin(i / 6) + 0.05 * i for i in range(N_WEEKS)]
    else:
        closes = [15 - 0.05 * i + 2 * __import__("math").sin(i / 8 + 1) for i in range(N_WEEKS)]
    rows = []
    for i, (d, c) in enumerate(zip(dates, closes)):
        o = closes[i - 1] if i else c
        rows.append(
            {
                "date": d,
                "open": o,
                "high": max(o, c) + 0.3,
                "low": min(o, c) - 0.3,
                "close": c,
                "volume": 10000.0 + i * 10,
                "amount": (10000.0 + i * 10) * c,
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture
def mini_market(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """tmp MARKET_DIR:物化 weekly parquet / valuation_weekly / _dates.json。

    monkeypatch 三处模块级 MARKET_DIR 绑定 + 重置 DuckDB 单例,让
    resident/stream 两侧全部数据 IO 只见 fixture;分红/财务目录缺失
    (视图不建 → load_dividends/periodic_report except → {}),两侧一致。
    """
    market_dir = tmp_path / "market"
    weekly_dir = market_dir / "A" / "weekly"
    weekly_dir.mkdir(parents=True)

    stock: dict[str, pd.DataFrame] = {}
    for sym in SYMS:
        df = _gen_weekly(sym)
        stock[sym] = df
        df.to_parquet(weekly_dir / f"{sym}.parquet", index=False)

    # 全局时间轴(两股周五并集,构造上同轴)
    dates = sorted(stock[SYMS[0]]["date"])
    (weekly_dir / "_dates.json").write_text(json.dumps(dates), encoding="utf-8")

    # 物化周估值采样单文件(build_weekly 顺带产出的同构 mini 版)
    val_rows = []
    for sym in SYMS:
        for _, r in stock[sym].iterrows():
            val_rows.append(
                {
                    "_symbol": sym,
                    "date": r["date"],
                    "peTTM": 100.0 / r["close"],
                    "pbMRQ": 2.0,
                    "psTTM": 3.0,
                    "pcfNcfTTM": 4.0,
                }
            )
    pd.DataFrame(val_rows).to_parquet(weekly_dir / "valuation_weekly.parquet", index=False)

    # 重定向所有模块级 MARKET_DIR 绑定(config 源头 + 已 import 的绑定方)。
    # pytest9:字符串 target 只支持两参形式;三参必须传对象。
    monkeypatch.setattr("config.MARKET_DIR", market_dir)
    import services.backtest.streaming as st
    import services.market_data.duckdb_store as duckdb_store
    import services.market_data.updaters.weekly_builder as weekly_builder

    for mod in (duckdb_store, weekly_builder, st):
        monkeypatch.setattr(mod, "MARKET_DIR", market_dir)
    # DuckDB 单例重置:确保视图在 fixture 目录上重建(teardown 自动还原)
    monkeypatch.setattr(duckdb_store, "_store", None)
    # 窗口常量可能已被其他测试 import 固化 → 强制 13 周切窗,覆盖多窗边界
    monkeypatch.setattr(st, "STREAM_WINDOW_WEEKS", 13)
    return market_dir


class _MaCross(Strategy):
    """MA5>MA20 持有、跌破离场;无内部状态(跨窗状态全走 engine state)。"""

    frequency = "weekly"
    max_lookback_periods = 30

    def screen(self, ctx, symbols):
        picked = []
        for sym in symbols:
            bars = ctx.get_history(sym, n=20, period="weekly")
            if len(bars) < 20:
                continue
            closes = [b["close"] for b in bars]
            if sum(closes[-5:]) / 5 > sum(closes) / 20:
                picked.append(sym)
        return picked

    def on_buy(self, ctx):
        held = set(ctx.get_positions())
        for sym in sorted(ctx.new_symbols):
            if sym in held:
                continue
            ctx.order_shares(sym, 100)

    def on_sell(self, ctx):
        target = set(ctx.target_symbols)
        for sym, pos in list(ctx.get_positions().items()):
            sh = pos.shares if hasattr(pos, "shares") else pos.get("shares", 0)
            if sh > 0 and sym not in target:
                ctx.order_shares(sym, -int(sh))


def _norm(r: dict) -> str:
    """可比投影:metrics / equity_curve / raw_trades 三键,JSON 规范化。"""
    payload = {
        "metrics": r["metrics"],
        "equity_curve": r["equity_curve"],
        "raw_trades": r["raw_trades"],
        "end_prices": r.get("end_prices", {}),
    }
    return json.dumps(payload, sort_keys=True, default=str)


def test_streaming_byte_identical_resident(mini_market: Path):
    """resident(整段一次跑)vs streaming(13 周切窗)逐字节一致。"""
    from services.backtest.data_assembly import aggregate_period, sample_valuation_asof
    from services.backtest.engine import BacktestEngine
    from services.backtest.streaming import StreamingWindowProvider
    from services.backtest.streaming_run import streaming_run

    provider = StreamingWindowProvider("A", symbols=None, granularity="weekly")
    windows = provider.plan_windows(
        START, END, frequency="weekly", max_lookback_periods=30
    )
    assert len(windows) >= 3, "fixture 应切出 ≥3 窗,否则门槛没测到边界"

    # ---- resident:全量周线一次装配,iter 跨度 = 首窗起点..末窗终点 ----
    stock = {sym: pd.read_parquet(mini_market / "A" / "weekly" / f"{sym}.parquet") for sym in SYMS}
    val_raw = {
        sym: g[["date", "peTTM", "pbMRQ", "psTTM", "pcfNcfTTM"]].reset_index(drop=True)
        for sym, g in pd.read_parquet(mini_market / "A" / "weekly" / "valuation_weekly.parquet").groupby("_symbol")
    }
    val = sample_valuation_asof(val_raw, stock)
    monthly = aggregate_period(stock, "monthly")

    eng = BacktestEngine(
        strategy=_MaCross(),
        stock_data=stock,
        valuation_data=val,
        dividend_data={},
        financial_data={},
        balance_data={},
        cashflow_data={},
        income_data={},
        weekly_data=stock,
        monthly_data=monthly,
        iter_start=windows[0].iter_start_idx,
        iter_end=windows[-1].iter_end_idx,
        enable_decision_log=False,
    )
    resident = eng.run()

    # ---- stream:切窗流式(窗口数据用完即释放)----
    stream = streaming_run(_MaCross(), None, START, END)

    # ---- 断言:两模式同策略同窗口必须逐字节一致(ADR-0001)----
    assert _norm(resident) == _norm(stream)
    # sanity:fixture 必须真的产生交易与净值序列,否则断言空洞
    assert len(resident["raw_trades"]) >= 2
    assert len(resident["equity_curve"]) >= 30
