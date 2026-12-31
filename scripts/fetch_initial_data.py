"""远端首建数据拉取(一次性容器内执行,baoStock 国内源)。

在空数据目录上自建 A 股全量数据,周线引擎部署的初始化步骤:
  1. A 股股票清单 + 全历史日线(baostock,~5500 只,2-3h)
  2. 复权因子(随日线一并,market_updater 内部处理)
  3. 沪深300 指数(index_timing 策略依赖)
  4. 沪深300 流通股快照(circulating_shares)
  5. 财务 4 表 raw(EastMoney 全量,~1h)+ financial_lite 投影
  6. 物化周线(weekly_builder,~1min)

用法(宿主机):
  docker run --rm -v ~/stockinv/data:/app/data -v ~/stockinv/logs:/app/logs \
      -w /app/backend stockinv-backend python /app/scripts/fetch_initial_data.py

失败重跑安全:各步骤均为增量(空目录=全量),可反复执行。
"""
import logging
import os
import sys
import time

sys.path.insert(0, "/app/backend")
sys.path.insert(0, "/app")
os.chdir("/app/backend")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

log = logging.getLogger("fetch_initial")


def step(name, fn):
    t0 = time.time()
    log.info(f"=== step: {name} ===")
    try:
        result = fn()
        log.info(f"=== done: {name} ({time.time()-t0:.0f}s) {result}")
        return True
    except Exception as exc:  # noqa: BLE001
        log.exception(f"=== FAILED: {name}: {exc}")
        return False


def main():
    ok = True

    # 1+2:日线 + 复权因子(baostock;空目录即全历史)
    def _kline():
        from services.market_data.updaters.market_updater import (
            update_single_market,
            update_adjust_factors,
        )

        r1 = update_single_market("A")
        r2 = update_adjust_factors(["A"])
        return {"kline": r1, "adjust": r2}

    ok &= step("A 股日线全量(baostock)", _kline)

    # 2:财务 raw(EastMoney 全量,依赖日线 code 清单)+ lite 投影
    #    (circulating_shares 依赖 indicator 视图,必须在财务之后)
    ok &= step("财务 4 表同步(EastMoney)", _financial)

    # 2.5:分红事件(baostock,全历史;min_div_years 门槛依赖,缺失 = 全市场
    #      股票被 dividend 过滤器筛掉 → screen 0 命中,2026-12-30 远端定位)
    ok &= step("分红事件(baostock)", _dividends)

    # 3:指数(周线引擎仅需 CSI300;HSI/恒科属 HK 部署范围)
    ok &= step("沪深300 指数", _index)

    # 4:流通股(依赖 indicator 视图)
    ok &= step("流通股快照", _circulating)

    # 5:周线物化
    ok &= step("周线物化", _weekly)

    log.info(f"===== fetch_initial finished, all_ok={ok} =====")
    return 0 if ok else 1


def _index():
    from services.market_data.updaters.index_updater import (
        INDEX_CATALOG,
        update_index,
    )

    results = [
        update_index(item, full=True)
        for item in INDEX_CATALOG
        if item.get("code") == "CSI300"
    ]
    return results


def _circulating():
    from services.market_data.updaters.circulating_shares import (
        update_circulating_shares,
    )

    return update_circulating_shares()


def _dividends():
    """分红事件全量(baostock;A股 ~5100 只有分红史,单 session 复用)。"""
    from backend.adapters.baostock_adapter import BaoStockAdapter
    from backend.repositories.market_repo import MarketRepository
    from backend.config import DATA_DIR
    from backend.repositories.base import write_models_as_parquet
    import time

    adapter = BaoStockAdapter()
    repo = MarketRepository(
        DATA_DIR / "market" / "A" / "daily",
        DATA_DIR / "market" / "A" / "adjust_factor",
    )
    codes = repo.list_codes()
    div_dir = DATA_DIR / "market" / "A" / "dividend"
    div_dir.mkdir(parents=True, exist_ok=True)
    adapter.login()
    t0 = time.time()
    written, failed = 0, 0
    try:
        for idx, code in enumerate(codes, 1):
            try:
                records = adapter.fetch_dividends(code)
                if records:
                    write_models_as_parquet(
                        div_dir / f"{code}.parquet", records, sort_by="date"
                    )
                    written += 1
                if idx % 500 == 0:
                    print(f"  dividends {idx}/{len(codes)} written={written}")
            except Exception:
                failed += 1
    finally:
        adapter.logout()
    return {"written": written, "failed": failed, "elapsed": round(time.time() - t0)}


def _financial():
    from services.market_data.updaters.financial_lite_builder import build_financial_lite
    from services.market_data.updaters.financial_sync import sync_a_share_financial

    r1 = sync_a_share_financial()
    r2 = build_financial_lite("A")
    return {"raw": r1, "lite": r2}


def _weekly():
    from services.market_data.updaters.weekly_builder import build_weekly

    return build_weekly("A")


if __name__ == "__main__":
    sys.exit(main())
