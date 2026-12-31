"""分步数据补齐(服务器安全版)——每步独立小任务,内存打点,失败可定位。

用法(每步一次 docker run,--memory 1800m):
    python /app/scripts/fetch_step.py <step>
steps: kline | adjust | dividends | financial | index | circulating | weekly | all
"""

import logging
import os
import sys
import resource

sys.path.insert(0, "/app/backend")
sys.path.insert(0, "/app")
os.chdir("/app/backend")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("fetch_step")


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


def mark(tag):
    log.info(f"[MEM] {tag}: peak RSS = {rss_mb()} MB")


def step_kline():
    from services.market_data.updaters.market_updater import update_single_market

    r = update_single_market("A")
    mark("kline done")
    return {"kline": {"updated": r.updated, "failed": r.failed}}


def step_adjust():
    from services.market_data.updaters.market_updater import update_adjust_factors

    r = update_adjust_factors(["A"])
    mark("adjust done")
    return r


def step_dividends():
    # R5 收尾修正:分红必须走 EastMoney 单接口(f43d1c5,一次返回全历史;
    # BaoStock query_dividend_data 的 year="" 实测只回最近一年 —— 2026-12-31
    # 远端首建踩坑:600519.SH 仅 2 条 2026 记录,min_div_years=5 全灭,
    # 筛选链 dividend stage passed=0 → 回测 0 交易)。
    from backend.adapters.eastmoney_adapter import EastMoneyAdapter
    from backend.repositories.market_repo import MarketRepository
    from backend.config import DATA_DIR
    from backend.repositories.base import write_models_as_parquet

    adapter = EastMoneyAdapter()
    repo = MarketRepository(
        DATA_DIR / "market" / "A" / "daily",
        DATA_DIR / "market" / "A" / "adjust_factor",
    )
    codes = repo.list_codes()
    div_dir = DATA_DIR / "market" / "A" / "dividend"
    div_dir.mkdir(parents=True, exist_ok=True)
    written, failed = 0, 0
    import time

    t0 = time.time()
    for idx, code in enumerate(codes, 1):
        try:
            records = adapter.fetch_dividends(code)
            if records:
                write_models_as_parquet(
                    div_dir / f"{code}.parquet", records, sort_by="date"
                )
                written += 1
            if idx % 500 == 0:
                mark(f"dividends {idx}/{len(codes)}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            if failed <= 5:
                log.warning(f"dividend {code} failed: {e}")
    mark("dividends done")
    return {"written": written, "failed": failed, "elapsed": round(time.time() - t0)}


def step_financial():
    from services.market_data.updaters.financial_sync import sync_a_share_financial
    from services.market_data.updaters.financial_lite_builder import build_financial_lite

    mark("financial sync start")
    r1 = sync_a_share_financial()
    mark("financial raw synced")
    r2 = build_financial_lite("A")
    mark("financial lite built")
    return {"raw": r1, "lite": r2}


def step_index():
    from services.market_data.updaters.index_updater import (
        INDEX_CATALOG,
        update_index,
    )

    results = [
        update_index(item, full=True)
        for item in INDEX_CATALOG
        if item.get("code") == "CSI300"
    ]
    mark("index done")
    return results


def step_circulating():
    from services.market_data.updaters.circulating_shares import (
        update_circulating_shares,
    )

    r = update_circulating_shares()
    mark("circulating done")
    return r


def step_weekly():
    from services.market_data.updaters.weekly_builder import build_weekly

    r = build_weekly("A")
    mark("weekly built")
    return r


def step_valuation():
    from services.market_data.updaters.weekly_builder import build_valuation_weekly

    r = build_valuation_weekly("A", start_date="2014-01-01")
    mark("valuation weekly built")
    return r


STEPS = {
    "kline": step_kline,
    "adjust": step_adjust,
    "dividends": step_dividends,
    "financial": step_financial,
    "index": step_index,
    "circulating": step_circulating,
    "weekly": step_weekly,
    "valuation": step_valuation,
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in STEPS:
        print(f"usage: fetch_step.py <{'|'.join(STEPS)}>")
        sys.exit(2)
    name = sys.argv[1]
    log.info(f"===== fetch_step {name} start (baseline peak {rss_mb()} MB) =====")
    result = STEPS[name]()
    mark(f"===== {name} COMPLETE =====")
    print("RESULT:", result)
