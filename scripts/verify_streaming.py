"""逐字节一致性验证:resident vs streaming,同策略同窗口(ADR-0001 门槛)。

用法(项目根目录):
    python scripts/verify_streaming.py resident | stream

env 覆盖:VERIFY_START / VERIFY_END(窗口)、VERIFY_STRATEGY(类名路径)。
输出:单行 JSON(equity_curve/raw_trades/metrics),两份 diff 即一致。

任何 DataAssembly 改动必须跑本脚本复验后才可合入。
"""
import sys, os, time, json

MODE = sys.argv[1] if len(sys.argv) > 1 else "stream"
if MODE not in ("resident", "stream"):
    print(f"usage: verify_streaming.py resident|stream (got {MODE!r})")
    sys.exit(2)

os.environ.setdefault("DSA_BUNDLE_GRANULARITY", "weekly")
os.environ.setdefault("DSA_BUNDLE_START_DATE", "2016-01-01")
os.environ.setdefault("DSA_BUNDLE_FLOAT32", "1")
if MODE == "stream":
    # 切碎窗口以考验边界(26 周,覆盖 ≥2 个切窗点)
    os.environ["DSA_STREAM_WINDOW_WEEKS"] = os.getenv(
        "VERIFY_STREAM_WINDOW_WEEKS", "26"
    )

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "backend"))
sys.path.insert(0, _ROOT)
os.chdir(_ROOT)

START = os.getenv("VERIFY_START", "2022-06-01")
END = os.getenv("VERIFY_END", "2023-06-30")

b = None
if MODE == "resident":
    from services.backtest import data_cache as dc
    dc.load_market_async("A")
    while dc.get_status("A")["status"] not in ("loaded", "failed"):
        time.sleep(2)
    b = dc.get_market("A")
from services.backtest.strategy_loader import load_strategy_from_file
cls = load_strategy_from_file("backend/services/backtest/strategies/deployed/lynch_slow_growers_strategy.py")[0]
strategy = cls()

if MODE == "resident":
    from services.backtest.market_data import MarketData as MD
    _md = MD(stock_data=b.stock_data, weekly_data=b.weekly_data, monthly_data=b.monthly_data)
    dates = _md.dates
else:
    from services.market_data.updaters.weekly_builder import load_dates_index
    dates = load_dates_index("A")
i0 = next(i for i, d in enumerate(dates) if d >= START)
i1 = next(i for i, d in enumerate(dates) if d >= END)

t0 = time.time()
if MODE == "resident":
    from services.backtest.engine import BacktestEngine
    eng = BacktestEngine(
        strategy=strategy, stock_data=b.stock_data,
        valuation_data=b.valuation_data, dividend_data=b.dividend_data,
        financial_data=b.financial_data, balance_data=b.balance_data,
        cashflow_data=b.cashflow_data, income_data=b.income_data,
        weekly_data=b.weekly_data, monthly_data=b.monthly_data,
        iter_start=i0, iter_end=i1, enable_decision_log=False,
    )
    r = eng.run()
else:
    from services.backtest.streaming_run import streaming_run
    r = streaming_run(strategy, symbols=None, start_date=START, end_date=END)
elapsed = time.time() - t0

# 摘要输出(为 diff 稳定,取关键结构)
eq = [(p["date"], round(p["total_value"], 4)) for p in r["equity_curve"]]
tr = [(t["date"], t["symbol"], t["direction"], round(t["price"], 4)) for t in r["raw_trades"]]
m = r["metrics"]
print(json.dumps({
    "mode": MODE, "elapsed": round(elapsed, 1),
    "ann": round(m["annualized_return"], 6), "mdd": round(m["max_drawdown"], 6),
    "sharpe": round(m["sharpe_ratio"], 4),
    "n_equity": len(eq), "n_trades": len(tr),
    "equity_head": eq[:3], "equity_tail": eq[-3:],
    "trades": tr,
}, ensure_ascii=False))
