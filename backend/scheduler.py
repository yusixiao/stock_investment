from apscheduler.schedulers.background import BackgroundScheduler

scheduler = BackgroundScheduler()

# 熔断早停市场的限次延迟重跑:数据源故障(如 baostock 10002007)多为间歇性,
# 隔一段时间大概率恢复;最多重试 MARKET_RETRY_MAX_ATTEMPTS 次,仍失败则告警放弃。
MARKET_RETRY_DELAY_MIN = 30
MARKET_RETRY_MAX_ATTEMPTS = 3


def _make_refresh_runner(**kwargs):
    """集中装配 refresh runner，测试可替换而不触发真实数据加载。"""
    from services.market_data.refresh_runner import RefreshRunner

    return RefreshRunner(**kwargs)


def _on_market_refresh_complete(record):
    import logging

    logger = logging.getLogger(__name__)
    source = getattr(record, "source", "")
    aborted = [
        market
        for market, state in record.market_states.items()
        if state.get("update", {}).get("detail", {}).get("aborted", False)
    ]
    if aborted:
        if isinstance(source, str) and source.startswith("scheduler_retry_"):
            suffix = source.rsplit("_", 1)[-1]
            try:
                attempt = int(suffix)
            except ValueError:
                logger.warning("Ignoring malformed market refresh retry source: %s", source)
            else:
                if attempt < MARKET_RETRY_MAX_ATTEMPTS:
                    _schedule_market_retry(aborted, attempt + 1)
                else:
                    logger.error(
                        f"Market update still aborted after {MARKET_RETRY_MAX_ATTEMPTS} "
                        f"retries: {aborted} — manual intervention needed"
                    )
        elif source == "scheduler":
            _schedule_market_retry(aborted, attempt=1)

    if getattr(record, "status", None) in {"completed", "partial"}:
        from datetime import date

        markets = {
            market for market, stages in record.market_states.items()
            if stages.get("update", {}).get("status") == "success"
            and stages.get("view", {}).get("status") == "success"
            and stages.get("cache", {}).get("status") == "success"
            and stages.get("result", {}).get("status", "ready") == "ready"
        }
        if markets:
            as_of_date = date.today().isoformat()
            for market in sorted(markets):
                try:
                    from services.monitoring.strategy_monitor import run_due_strategy_monitors

                    count = run_due_strategy_monitors(as_of_date, markets={market})
                    logger.info(
                        "strategy monitor scheduling completed: market=%s date=%s count=%s",
                        market, as_of_date, count,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "strategy monitor scheduling failed for market=%s date=%s: %s",
                        market, as_of_date, exc,
                    )

                try:
                    from services.monitoring.stock_price_monitor import (
                        evaluate_stock_price_monitors,
                    )

                    count = evaluate_stock_price_monitors(as_of_date, markets={market})
                    logger.info(
                        "stock price monitor evaluation completed: market=%s date=%s count=%s",
                        market, as_of_date, count,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "stock price monitor evaluation failed for market=%s date=%s: %s",
                        market, as_of_date, exc,
                    )


def _refresh_circulating_shares(_markets):
    """在新 market data 进入 cache 前刷新流通股快照。"""
    from services.market_data.updaters.circulating_shares import (
        update_circulating_shares,
    )

    result = update_circulating_shares()
    import logging

    logging.getLogger(__name__).info("circulating_shares refreshed: %s", result)


def _refresh_weekly_parquet(markets):
    """周线引擎模式下,日线更新后重建物化周线(每市场 ~60s,A 股专用)。

    非 weekly 模式是 no-op(weekly 由 data_cache 加载时从日线现算,无需物化)。
    """
    import logging

    from config import BUNDLE_GRANULARITY

    if BUNDLE_GRANULARITY != "weekly":
        return
    from services.market_data.updaters.weekly_builder import build_weekly

    log = logging.getLogger(__name__)
    for market in markets:
        if market != "A":
            continue  # 周线仅物化 A 股(低内存部署不含 HK/US)
        try:
            result = build_weekly(market)
            log.info("weekly parquet rebuild: market=%s %s", market, result)
        except Exception as exc:  # noqa: BLE001
            log.warning("weekly parquet rebuild failed market=%s: %s", market, exc)


def _refresh_financial_lite(markets):
    """轻量模式(DSA_BUNDLE_START_DATE)下,财务 raw 更新后重建投影单文件。

    raw 200 列 glob 视图在轻量模式不建,utils SQL 依赖 financial_lite;
    A 股专用(HK/US 财务不在低内存部署范围)。非轻量模式 no-op。
    """
    import logging
    import os as _os

    if not _os.getenv("DSA_BUNDLE_START_DATE"):
        return
    if "A" not in [m.upper() for m in markets]:
        return
    from services.market_data.updaters.financial_lite_builder import build_financial_lite

    log = logging.getLogger(__name__)
    try:
        results = build_financial_lite("A")
        log.info("financial_lite rebuild: %s", results)
    except Exception as exc:  # noqa: BLE001
        log.warning("financial_lite rebuild failed: %s", exc)


def _precache_refresh(markets):
    """refresh_before_cache 组合钩子:流通股快照 → 周线物化 → 财务投影。"""
    _refresh_circulating_shares(markets)
    _refresh_weekly_parquet(markets)
    _refresh_financial_lite(markets)


def _schedule_market_retry(markets, attempt):
    """为熔断早停的市场安排一次性延迟重跑(APScheduler date 触发)。"""
    import logging
    from datetime import datetime, timedelta

    logger = logging.getLogger(__name__)
    run_date = datetime.now() + timedelta(minutes=MARKET_RETRY_DELAY_MIN)
    scheduler.add_job(
        _market_retry_job,
        "date",
        run_date=run_date,
        args=[markets, attempt],
        id=f"market_update_retry_{attempt}",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    logger.warning(
        f"Market update aborted for {markets}; scheduled retry attempt "
        f"{attempt}/{MARKET_RETRY_MAX_ATTEMPTS} at {run_date:%Y-%m-%d %H:%M}"
    )


def _market_retry_job(markets, attempt):
    """熔断重跑:逐个市场重试;若仍被熔断且未达上限则再排下一次,否则告警放弃。"""
    import logging

    logger = logging.getLogger(__name__)
    logger.info(f"Market update retry attempt {attempt} for {markets}")
    from services.market_data.refresh_state import RefreshAlreadyRunning
    from services.market_data.updaters import market_updater as mu

    try:
        runner = _make_refresh_runner(
            update_market=mu.update_single_market,
            refresh_before_cache=_precache_refresh,
            auto_start=False,
            on_complete=_on_market_refresh_complete,
        )
        record = runner.start(f"scheduler_retry_{attempt}", markets)
        runner.run(record.refresh_id, markets)
    except RefreshAlreadyRunning as exc:
        logger.warning(
            "Market retry skipped because refresh %s is still running", exc.refresh_id
        )


def _market_update_job():
    """每日增量更新市场 K线数据;完成后失效 data_cache 并触发后台重建,
    让回测/雷达页 6:30 之后立刻能用最新数据(含预算指标)。

    若某市场因数据源故障被熔断早停(result.aborted),安排限次延迟重跑。
    周线引擎模式(低内存部署)仅物化 A 股 → 只更新 A(HK/US 无本地数据)。"""
    import logging

    logger = logging.getLogger(__name__)
    logger.info("Scheduled market update started")
    from config import BUNDLE_GRANULARITY
    from services.market_data.refresh_state import RefreshAlreadyRunning
    from services.market_data.updaters import market_updater as mu

    markets = ["A"] if BUNDLE_GRANULARITY == "weekly" else ["A", "HK", "US"]
    try:
        # daily 模式沿用 update_markets(并行三市场,mock/测试面不变);
        # weekly 模式只更新 A,走 update_market 串行路径(runner 内逐市场)。
        common = dict(
            refresh_before_cache=_precache_refresh,
            auto_start=False,
            on_complete=_on_market_refresh_complete,
        )
        if BUNDLE_GRANULARITY == "weekly":
            runner = _make_refresh_runner(
                update_market=mu.update_single_market, **common
            )
        else:
            runner = _make_refresh_runner(
                update_markets=lambda: mu.update_all_markets(parallel=True), **common
            )
        record = runner.start("scheduler")
        runner.run(record.refresh_id, markets)
    except RefreshAlreadyRunning as exc:
        logger.warning(
            "Scheduled market refresh skipped; active refresh=%s", exc.refresh_id
        )


def _financial_sync_job():
    """每周日 02:00 同步全 A 股财务 4 表(EastMoney → parquet,append 去重)。

    选 02:00 是为了在 03:00 备份任务前完成。EM 接口对全市场 ~5800 只股票
    在 0.15s throttle 下约 30-60 分钟跑完。失败个股自动落 logs/<date>.failed.txt。
    """
    import logging

    logger = logging.getLogger(__name__)
    logger.info("Scheduled financial sync started")
    try:
        from services.market_data.updaters.financial_sync import sync_a_share_financial

        result = sync_a_share_financial()
        logger.info(
            f"financial_sync done: success={result['success']}/{result['total']} "
            f"failed={result['failed']} elapsed={result['elapsed'] / 60:.1f}min"
        )
    except Exception as e:
        logger.error(f"Scheduled financial sync failed: {e}")


def _adjust_factor_update_job():
    """每周六 02:00 全量刷新 A/HK/US 复权因子(baostock / yfinance)。

    放在周六:避开周日 02:00 A股财务 + 03:00 备份的拥挤窗口,且周日 03:00
    备份能纳入周六刷新好的因子。除权除息事件落在周一~周五交易日,周六刷新
    可完整捕获本周事件。yfinance(HK/US)数千只全量耗时较久,更新器内部已带
    单 session 复用 + retry + throttle + 进度日志。
    注:qfq 视图 / data_cache 由每个工作日 06:00 市场更新负责重建,因此周末
    回测在周一 06:00 前仍用上周因子(可接受的批处理滞后)。
    """
    import logging

    logger = logging.getLogger(__name__)
    logger.info("Scheduled adjust factor update started")
    try:
        from services.market_data.updaters.market_updater import update_adjust_factors

        results = update_adjust_factors()
        logger.info(f"adjust factor update done: {results}")
    except Exception as e:
        logger.error(f"adjust factor update failed: {e}")


def _hk_connect_refresh_job():
    """每周一 06:30 刷新港股通成分股快照(EastMoney push2)。
    放在 06:00 市场更新之后,不强依赖。"""
    import logging

    logger = logging.getLogger(__name__)
    logger.info("Scheduled hk_connect refresh started")
    try:
        from services.market_data.updaters.hk_connect_updater import fetch_and_save_hk_connect

        result = fetch_and_save_hk_connect()
        logger.info(f"hk_connect refresh done: {result}")
    except Exception as e:
        logger.error(f"hk_connect refresh failed: {e}")


def _hk_industry_refresh_job():
    """每周一 07:00 刷新港股 sector/industry(yfinance)。
    放在 06:30 hk_connect 名单刷新之后,确保拿到最新成分股。"""
    import logging

    logger = logging.getLogger(__name__)
    logger.info("Scheduled hk_industry refresh started")
    try:
        from services.market_data.updaters.hk_industry_updater import fetch_and_save_hk_industry

        result = fetch_and_save_hk_industry()
        logger.info(f"hk_industry refresh done: {result}")
    except Exception as e:
        logger.error(f"hk_industry refresh failed: {e}")


def _index_update_job():
    """每日 06:15 增量更新指数日线(HSI / 恒生科技 / 沪深300)。
    放在 06:00 市场更新之后,与个股数据同源刷新。"""
    import logging

    logger = logging.getLogger(__name__)
    logger.info("Scheduled index update started")
    try:
        from services.market_data.updaters.index_updater import update_all_indices

        results = update_all_indices(full=False)
        logger.info(f"index update done: {results}")
    except Exception as e:
        logger.error(f"index update failed: {e}")


def _backup_job():
    """每周备份 data/market/ 到百度网盘"""
    import logging
    import subprocess
    from pathlib import Path

    logger = logging.getLogger(__name__)
    logger.info("Scheduled backup started")
    script = Path(__file__).resolve().parent.parent / "scripts" / "backup_to_baidu.py"
    try:
        result = subprocess.run(
            ["python", str(script)],
            capture_output=True,
            text=True,
            timeout=7200,
        )
        if result.returncode == 0:
            logger.info("Scheduled backup completed")
        else:
            logger.error(f"Backup failed: {result.stderr[-500:]}")
    except Exception as e:
        logger.error(f"Backup exception: {e}")


def start_scheduler():
    # misfire_grace_time=3600: 进程在计划时间后 1 小时内启动仍补跑,避免错过定时任务
    scheduler.add_job(
        _market_update_job,
        "cron",
        day_of_week="mon-fri",
        hour=6,
        minute=0,
        id="daily_market_update",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _financial_sync_job,
        "cron",
        day_of_week="sun",
        hour=2,
        minute=0,
        id="weekly_financial_sync",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _index_update_job,
        "cron",
        day_of_week="mon-fri",
        hour=6,
        minute=15,
        id="daily_index_update",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _hk_connect_refresh_job,
        "cron",
        day_of_week="mon",
        hour=6,
        minute=30,
        id="weekly_hk_connect_refresh",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _hk_industry_refresh_job,
        "cron",
        day_of_week="mon",
        hour=7,
        minute=0,
        id="weekly_hk_industry_refresh",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _adjust_factor_update_job,
        "cron",
        day_of_week="sat",
        hour=2,
        minute=0,
        id="weekly_adjust_factor_update",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _backup_job,
        "cron",
        day_of_week="sun",
        hour=3,
        minute=0,
        id="weekly_backup",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.start()


def shutdown_scheduler():
    scheduler.shutdown(wait=False)
