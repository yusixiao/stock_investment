"""Strategy monitor scheduling and the deliberately small execution seam."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
from typing import Any

from services.backtest import execution
from services.backtest.trading_period import period_key
from services.monitoring.models import StrategyMonitor
from services.monitoring.repository import FREQUENCIES, MonitoringRepository


logger = logging.getLogger(__name__)
STRATEGY_RUN_STALE_AFTER = timedelta(hours=1)
_STRATEGY_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="strategy-monitor")


def get_monitoring_connection() -> sqlite3.Connection:
    """Open the shared SQLite file without depending on the Portfolio domain."""
    from config import PORTFOLIO_DB
    from services.db_schema import init_monitoring_tables

    connection = sqlite3.connect(str(PORTFOLIO_DB))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    init_monitoring_tables(connection)
    return connection


def _period_key(frequency: str, value: date) -> tuple[int, ...]:
    """R5-W(c):period 语义收编 trading_period 单一实现。"""
    return period_key(frequency, value)


def _dates(store: Any, market: str, start: str | None = None, end: str | None = None) -> list[str]:
    # DuckDBStore is intentionally queried through its public query seam; no
    # monitor code reads parquet or invents a calendar.
    frame = store.query(
        f"SELECT DISTINCT CAST(date AS DATE) AS trading_date "
        f"FROM v_{market.lower()}_daily ORDER BY trading_date"
    )
    values = [str(value)[:10] for value in frame["trading_date"].tolist()]
    return [value for value in values if (start is None or value >= start) and (end is None or value <= end)]


def _iter_period_starts(dates: list[str], frequency: str):
    """O(n) 单遍产出每个调仓周期的首个交易日(period 首点)。

    取代旧版 _is_due_from_dates 内的全列表扫描(next_run_date 曾 O(n²))。"""
    prev_key = None
    for value in dates:
        key = _period_key(frequency, date.fromisoformat(value))
        if prev_key is not None and key != prev_key:
            yield value
        prev_key = key


def _is_due_from_dates(frequency: str, as_of_date: str, dates: list[str]) -> bool:
    current = date.fromisoformat(as_of_date)
    if as_of_date not in dates:
        return False
    if frequency == "quarterly" and current.month not in {1, 4, 7, 10}:
        return False
    period = _period_key(frequency, current)
    period_dates = [
        value for value in dates
        if _period_key(frequency, date.fromisoformat(value)) == period
    ]
    return bool(period_dates) and as_of_date == period_dates[0]


def is_due(frequency: str, market: str, as_of_date: str, store: Any) -> bool:
    if frequency not in FREQUENCIES:
        raise ValueError(f"invalid frequency: {frequency}")
    return _is_due_from_dates(frequency, as_of_date, _dates(store, market))


def next_run_date(frequency: str, market: str, after_date: str, store: Any) -> str | None:
    if frequency not in FREQUENCIES:
        raise ValueError(f"invalid frequency: {frequency}")
    dates = _dates(store, market)
    # O(n) 单遍(R5-W(c)):period 首点判定不再内嵌全列表扫描(旧 O(n²))
    for value in _iter_period_starts(dates, frequency):
        if value > after_date:
            return value
    return None


def initial_run_date(
    frequency: str, market: str, store: Any, today: str | None = None
) -> str | None:
    """Choose the first calendar date on which a new monitor can run."""
    if frequency not in FREQUENCIES:
        raise ValueError(f"invalid frequency: {frequency}")
    anchor = today or date.today().isoformat()
    dates = _dates(store, market)
    comparison = (lambda value: value >= anchor) if frequency == "daily" else (lambda value: value > anchor)
    if frequency == "daily":
        # daily:任一 >= anchor 的交易日即可跑(O(n) 直查)
        for value in dates:
            if comparison(value):
                return value
        return None
    # O(n) 单遍(R5-W(c)):anchor 之后的第一个 period 首点
    for value in _iter_period_starts(dates, frequency):
        if comparison(value):
            return value
    return None


def execute_strategy_current_date(monitor: StrategyMonitor, as_of_date: str, store: Any) -> dict[str, Any]:
    """Submit a six-month scan; the execution seam owns all task details."""
    end = date.fromisoformat(as_of_date)
    spec = execution.ExecutionSpec(
        mode=execution.ExecutionMode.SCAN,
        filepath=Path(monitor.filepath),
        strategy_class=monitor.strategy_class,
        strategy_name=monitor.name,
        params=monitor.params,
        frequency=monitor.frequency,
        market=monitor.market,
        symbols=monitor.symbols,
        start_date=(end - timedelta(days=182)).isoformat(),
        end_date=as_of_date,
        lookback_used="182d",
        task_type="monitor",
        trigger_source="monitor",
    )
    task_id = execution.submit_backtest(spec)
    return {
        "status": "submitted",
        "task_id": task_id,
    }


def _is_stale_run(started_at: str) -> bool:
    try:
        started = datetime.fromisoformat(started_at)
    except ValueError:
        return True
    if started.tzinfo is not None:
        started = started.replace(tzinfo=None)
    return datetime.now() - started > STRATEGY_RUN_STALE_AFTER


def _finish_claimed_run(
    connection: sqlite3.Connection,
    repo: MonitoringRepository,
    monitor: StrategyMonitor,
    run_id: int,
    as_of_date: str,
    outcome: dict[str, Any] | None = None,
    error: str | None = None,
    store: Any = None,
    commit: bool = True,
) -> None:
    if error is not None:
        repo.finish_strategy_run(run_id, "failed", error=error)
    elif outcome is not None and outcome.get("status") == "unexecuted":
        repo.finish_strategy_run(run_id, "failed", result=outcome, error=outcome["reason"])
    else:
        task_id = outcome.get("task_id") if outcome else None
        if task_id is not None:
            connection.execute(
                "UPDATE monitoring_strategy_runs SET task_id = ? WHERE id = ? AND status = 'running'",
                (str(task_id), run_id),
            )
        repo.finish_strategy_run(run_id, "success", result=outcome or {})
    following = next_run_date(monitor.frequency, monitor.market, as_of_date, store)
    current = repo.get_strategy_monitor(monitor.id)
    if current is not None and current.next_run_date in {None, as_of_date}:
        repo.update_strategy_monitor(monitor.id, next_run_date=following)
    if commit:
        connection.commit()


def _execute_claimed_strategy_run(
    monitor: StrategyMonitor,
    run_id: int,
    as_of_date: str,
    connection: sqlite3.Connection | None = None,
    store: Any = None,
) -> None:
    owned_connection = connection is None
    if connection is None:
        connection = get_monitoring_connection()
    if store is None:
        from services.market_data.duckdb_store import DuckDBStore

        store = DuckDBStore()
    repo = MonitoringRepository(connection)
    try:
        try:
            outcome = execute_strategy_current_date(monitor, as_of_date, store)
            _finish_claimed_run(
                connection, repo, monitor, run_id, as_of_date,
                outcome=outcome, store=store, commit=owned_connection,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("strategy monitor run failed: monitor=%s date=%s", monitor.id, as_of_date)
            _finish_claimed_run(
                connection, repo, monitor, run_id, as_of_date,
                error=str(exc), store=store, commit=owned_connection,
            )
    finally:
        if owned_connection:
            connection.close()


def _submit_strategy_run(
    monitor: StrategyMonitor,
    run: Any,
    as_of_date: str,
    *,
    connection: sqlite3.Connection | None = None,
    store: Any = None,
) -> None:
    """Dispatch work to a bounded executor; scheduler/API only claim and return."""
    _STRATEGY_EXECUTOR.submit(_execute_claimed_strategy_run, monitor, run.id, as_of_date)


def submit_strategy_run(monitor: StrategyMonitor, run: Any, as_of_date: str) -> None:
    _submit_strategy_run(monitor, run, as_of_date)


def _claim(repo: MonitoringRepository, monitor: StrategyMonitor, scheduled_date: str):
    conn = repo.conn
    owns_transaction = not conn.in_transaction
    savepoint = f"strategy_monitor_claim_{monitor.id}"
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        current = conn.execute(
            "SELECT * FROM monitoring_strategy_monitors "
            "WHERE id = ? AND is_active = 1 AND (next_run_date = ? OR next_run_date IS NULL)",
            (monitor.id, scheduled_date),
        ).fetchone()
        existing = conn.execute(
            "SELECT * FROM monitoring_strategy_runs WHERE monitor_id = ? AND scheduled_date = ?",
            (monitor.id, scheduled_date),
        ).fetchone()
        if current is None:
            if owns_transaction:
                conn.rollback()
            else:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            return None
        if existing is not None:
            if existing["status"] == "running" and _is_stale_run(existing["started_at"]):
                run = repo.reclaim_strategy_run(existing["id"])
            else:
                if owns_transaction:
                    conn.rollback()
                else:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                return None
        else:
            run = repo.create_strategy_run(monitor.id, scheduled_date)
        if owns_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        return run, owns_transaction
    except Exception:
        if owns_transaction:
            conn.rollback()
        else:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _recover_overdue_schedule(
    repo: MonitoringRepository, monitor: StrategyMonitor, as_of_date: str, store: Any
) -> StrategyMonitor:
    """Skip missed dates, recovering only stale runs for their own date."""
    scheduled = monitor.next_run_date
    if scheduled is None or scheduled >= as_of_date:
        return monitor
    while scheduled is not None and scheduled < as_of_date:
        old_run = repo.get_strategy_run(monitor.id, scheduled)
        if old_run is not None and old_run.status == "running" and _is_stale_run(old_run.started_at):
            repo.finish_strategy_run(
                old_run.id,
                "failed",
                error=f"stale strategy run recovered for scheduled date {scheduled}",
            )
        scheduled = next_run_date(monitor.frequency, monitor.market, scheduled, store)
    current = repo.get_strategy_monitor(monitor.id)
    if current is None:
        return monitor
    if current.next_run_date != scheduled:
        repo.update_strategy_monitor(monitor.id, next_run_date=scheduled)
        current = repo.get_strategy_monitor(monitor.id)
    return current or monitor


def run_due_strategy_monitors(
    as_of_date: str,
    markets: set[str] | None = None,
    connection: sqlite3.Connection | None = None,
    store: Any = None,
) -> int:
    owned_connection = connection is None
    if connection is None:
        connection = get_monitoring_connection()

    repo = MonitoringRepository(connection)
    monitors = repo.list_strategy_monitors()
    # 懒构造:没有注册监控时不建 DuckDB 视图(全量视图构造要数十秒 CPU,
    # 2026-12-28 refresh 完成回调空跑卡死根因)。
    candidates = [
        m for m in monitors
        if markets is None or m.market in markets
    ]
    if not candidates:
        if owned_connection:
            connection.close()
        return 0
    if store is None:
        from services.market_data.duckdb_store import DuckDBStore

        store = DuckDBStore()

    claimed = 0
    try:
        for monitor in candidates:
            if markets is not None and monitor.market not in markets:
                continue
            monitor = _recover_overdue_schedule(repo, monitor, as_of_date, store)
            if owned_connection:
                connection.commit()
            # None means the loaded calendar has no future date yet. Evaluate
            # today's due rule and let _claim deduplicate repeated scheduler calls.
            if monitor.next_run_date is not None and monitor.next_run_date != as_of_date:
                continue
            if not is_due(monitor.frequency, monitor.market, as_of_date, store):
                continue
            claimed_run = _claim(repo, monitor, as_of_date)
            if claimed_run is None:
                continue
            run, owns_claim_transaction = claimed_run
            claimed += 1
            try:
                _submit_strategy_run(monitor, run, as_of_date, connection=connection, store=store)
            except Exception as exc:  # noqa: BLE001
                logger.exception("strategy monitor dispatch failed: monitor=%s date=%s", monitor.id, as_of_date)
                _finish_claimed_run(
                    connection, repo, monitor, run.id, as_of_date,
                    error=str(exc), store=store, commit=owns_claim_transaction,
                )
    finally:
        if owned_connection:
            connection.close()
    return claimed
