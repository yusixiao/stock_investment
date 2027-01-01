"""统一的回测执行 seam。

该模块只负责装配现有 loader、缓存快照、引擎和任务持久化，不改变
``BacktestEngine.run`` / ``run_scan`` 的结果 schema。
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, cast

from config import DEPLOY, LOG_DIR
from services.api_utils import safe_json
from services.backtest import data_cache
from services.backtest.data_snapshot import create_snapshot
from services.backtest.engine import BacktestEngine
from services.backtest.market_filter import resolve_data_market
from services.backtest.strategy_loader import resolve_strategy_class
from services.backtest.task_manager import TaskManager, task_manager
from services.market_data.stock_index import get_name as get_stock_name


class ExecutionMode(str, Enum):
    FULL = "full"
    SCAN = "scan"


@dataclass
class ExecutionSpec:
    mode: ExecutionMode | str
    filepath: Path | str
    strategy_class: str
    strategy_name: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    frequency: str | None = None
    market: str = "A"
    symbols: list[str] | None = None
    start_date: str | None = None
    end_date: str | None = None
    lookback_used: str | None = None
    task_type: str | None = None
    trigger_source: str | None = None
    log_dir: Path | str | None = None

    def __post_init__(self) -> None:
        self.mode = ExecutionMode(self.mode)
        self.filepath = Path(self.filepath)
        self.params = dict(self.params or {})
        self.market = self.market.upper()
        if self.log_dir is not None:
            self.log_dir = Path(self.log_dir)


def aggregate_scan_hits(
    events: dict[str, list[tuple[str, dict]]],
    stock_data: dict,
    market: str,
) -> list[dict]:
    """Aggregate raw scan events into the public per-symbol hit payload."""
    hits: list[dict] = []
    for sym, evs in events.items():
        if not evs:
            continue
        last_date, last_factors = evs[-1]
        df = stock_data.get(sym)
        if df is None or df.empty:
            continue
        current_price = float(df["close"].iloc[-1])
        match = df.loc[df["date"] == last_date]
        if match.empty:
            signal_close = None
            change_pct = None
        else:
            signal_close = float(match["close"].iloc[0])
            change_pct = (
                (current_price - signal_close) / signal_close if signal_close else None
            )
        hits.append(
            {
                "symbol": sym,
                "name": get_stock_name(sym, market),
                "current_price": current_price,
                "signal_close": signal_close,
                "change_pct_since_signal": change_pct,
                "last_match_date": last_date,
                "match_count": len(evs),
                "factors": last_factors,
            }
        )
    hits.sort(key=lambda hit: (hit["match_count"], hit["last_match_date"]), reverse=True)
    return hits


def execute_backtest(spec: ExecutionSpec, *, task_id: str | None = None,
                     task_manager: TaskManager | None = None) -> dict:
    """同步执行一次 full 或 scan，返回引擎原始结果载荷。

    DSA_BUNDLE_MODE=stream(内存受限部署)时走流式路径:不依赖常驻
    MarketBundle,价格序列按时间窗装配(docs/plans/2026-12-29-weekly-streaming.md)。
    """
    manager = task_manager or globals()["task_manager"]
    strategy_cls = resolve_strategy_class(Path(spec.filepath), spec.strategy_class)

    strategy = strategy_cls(param_overrides=spec.params)
    data_market = resolve_data_market(spec.market)

    if DEPLOY.mode == "stream":
        if data_market != "A":
            raise RuntimeError("stream 模式当前仅支持 A 股(低内存部署范围)")
        # 数据粒度(2026-12-30 二期):stream 模式下回测数据底座由
        # DSA_STREAM_GRANULARITY 决定(weekly=物化周线 / daily=日线 parquet),
        # 与 bundle_granularity(调度器重建粒度)解耦:weekly 部署也可以
        # 发起 daily 粒度回测(daily parquet 同步落盘时)。
        stream_granularity = DEPLOY.stream_granularity
        if stream_granularity not in ("weekly", "daily"):
            raise RuntimeError(f"unsupported DSA_STREAM_GRANULARITY: {stream_granularity}")
        if task_id is not None:
            manager.update_progress(task_id, 0, 0, f"流式窗口装配中({stream_granularity})...")
        if spec.mode is ExecutionMode.SCAN:
            from services.backtest.streaming_scan import streaming_scan

            scan_result = streaming_scan(
                strategy, spec.symbols, spec.start_date, spec.end_date, data_market,
                granularity=stream_granularity,
            )
            data_latest_date = scan_result["data_latest_date"]
            return build_scan_payload(
                spec, strategy, strategy_cls,
                hits=scan_result["hits"],
                total_scanned=scan_result["all_symbols_count"],
                data_latest_date=data_latest_date,
                data_context={
                    "market": data_market,
                    "data_as_of": data_latest_date,
                    "stale": False,
                    "mode": "stream",
                },
                data_provenance={
                    "refresh_id": None,
                    "generation": None,
                    "market_version": None,
                },
            )
        from services.backtest.streaming_run import streaming_run

        result = streaming_run(
            strategy, spec.symbols, spec.start_date, spec.end_date,
            granularity=stream_granularity,
        )
        result["data_context"] = {
            "market": data_market,
            "data_as_of": result["equity_curve"][-1]["date"] if result["equity_curve"] else None,
            "stale": False,
            "mode": "stream",
        }
        return result

    bundle = data_cache.get_market(data_market)
    if bundle is None:
        page = "策略雷达" if spec.mode is ExecutionMode.SCAN else "策略回测"
        raise RuntimeError(
            f"{data_market} 市场数据未加载,请先在「{page}」页点击「加载数据」"
        )
    status = data_cache.get_status(data_market)
    snapshot = create_snapshot(
        bundle,
        data_market,
        spec.symbols,
        spec.start_date,
        spec.end_date,
        generation=status.get("generation"),
        refresh_id=status.get("refresh_id"),
        market_version=status.get("market_version"),
        stale=status.get("stale", False),
    )

    def on_progress(current: int, total: int, phase: str | None = None) -> None:
        if task_id is not None:
            progress_phase = phase or (
                "扫描中..." if spec.mode is ExecutionMode.SCAN else "回测中..."
            )
            manager.update_progress(task_id, current, total, progress_phase)

    task_log_dir = (
        Path(spec.log_dir or LOG_DIR / "backtest") / task_id
        if task_id
        else None
    )
    if task_id is not None:
        manager.update_progress(task_id, 0, 0, "切片数据中...")
    engine = BacktestEngine(
        strategy=strategy,
        snapshot=snapshot,
        on_progress=on_progress,
        log_dir=task_log_dir,
    )
    if spec.mode is ExecutionMode.SCAN:
        scan_result = engine.run_scan()
        return build_scan_payload(
            spec, strategy, strategy_cls,
            hits=aggregate_scan_hits(
                scan_result["events"], snapshot.sliced.stock_data, spec.market
            ),
            total_scanned=scan_result["all_symbols_count"],
            data_latest_date=_latest_date_from(bundle.stock_data),
            data_context=snapshot.data_context(),
            data_provenance={
                "refresh_id": snapshot.refresh_id,
                "generation": snapshot.generation,
                "market_version": snapshot.market_version,
            },
        )
    return engine.run()


def _latest_date_from(stock_data: dict) -> str:
    """stock_data 全市场最新交易日(R5-W:resident/stream 单一实现)。"""
    latest = ""
    for frame in stock_data.values():
        if frame is not None and not frame.empty:
            latest = max(latest, str(frame["date"].iloc[-1]))
    return latest


def build_scan_payload(
    spec,
    strategy,
    strategy_cls,
    *,
    hits: list,
    total_scanned: int,
    data_latest_date: str,
    data_context: dict,
    data_provenance: dict,
) -> dict:
    """SCAN 结果公共载荷(10-key)—— resident/stream 只注入数据来源差异
    (R5-W(a):两段逐行重复的 payload 组装收拢,防模式漂移)。"""
    return {
        "hits": hits,
        "total_scanned": total_scanned,
        "lookback_used": spec.lookback_used or "custom",
        "date_range": {"start": spec.start_date, "end": spec.end_date},
        "data_latest_date": data_latest_date,
        "strategy_class": spec.strategy_class,
        "strategy_name": spec.strategy_name or getattr(strategy_cls, "name", None) or spec.strategy_class,
        "frequency": spec.frequency or getattr(strategy, "frequency", None),
        "data_context": data_context,
        "data_provenance": data_provenance,
    }


def submit_backtest(spec: ExecutionSpec, *, task_manager: TaskManager | None = None) -> str:
    """创建可审计任务后，在后台执行并持久化成功或失败结果。"""
    manager = task_manager or globals()["task_manager"]
    task_id = manager.create_task(
        task_type=spec.task_type or ("scan-radar" if spec.mode is ExecutionMode.SCAN else "backtest"),
        strategy_class=spec.strategy_class,
        strategy_name=spec.strategy_name,
        params=spec.params,
        frequency=spec.frequency,
        symbols=spec.symbols,
        market=spec.market,
        start_date=spec.start_date,
        end_date=spec.end_date,
        log_dir=str(spec.log_dir or LOG_DIR / "backtest"),
        trigger_source=spec.trigger_source,
    )

    def run_task() -> None:
        try:
            result = cast(
                dict,
                safe_json(
                    execute_backtest(spec, task_id=task_id, task_manager=manager)
                ),
            )
            manager.complete_task(task_id, result)
        except Exception as exc:
            manager.fail_task(task_id, str(exc))

    threading.Thread(target=run_task, daemon=True).start()
    return task_id


# ---------- 参数扫描(参数批量编排;R5 后 Agent 化第二工具) ----------

def submit_sweep(
    spec: ExecutionSpec,
    param_grid: list[dict],
    *,
    task_manager: TaskManager | None = None,
) -> str:
    """参数扫描:同一策略/窗口按 param_grid 串行跑 N 组回测,汇总对比载荷。

    - 每组参数创建独立子任务(复用 submit_backtest 完整审计链);
    - 编排任务自身也是 task(sweep 类型),轮询可见进度 i/N 与逐组结果;
    - 子任务串行执行(2C 部署资源约束;不并行挤内存)。

    param_grid:每组是「完整 params 覆盖」的列表,如
      [{"min_div_yield": 0.03}, {"min_div_yield": 0.05}]。
    汇总载荷 get_sweep_result:
      {status, total, done, best, results: [{index, params, task_id, status,
        error?, annualized_return?, max_drawdown?, sharpe?, n_trades?}]}
    """
    if not param_grid or not isinstance(param_grid, list):
        raise ValueError("param_grid must be a non-empty list of param dicts")
    if len(param_grid) > 30:
        raise ValueError(f"param_grid too large ({len(param_grid)}); max 30 per sweep")
    # 资源守卫(2026-12-31 两次挂死复盘):sweep 走 resident 常驻装配路径,
    # stream 部署(共享 2C/3.6G 机器)跑 sweep 会把宿主拖垮 —— 诚实拒绝
    # 优于挂机器;Agent 应改用 run_backtest 单组迭代。
    if DEPLOY.mode == "stream":
        raise RuntimeError(
            "sweep 在 stream 部署(DSA_BUNDLE_MODE=stream,小内存机器)下不可用:"
            "sweep 走 resident 常驻装配路径会挤爆宿主。请改用 run_backtest "
            "单组迭代,或在大内存 resident 部署上使用 sweep。"
        )

    manager = task_manager or globals()["task_manager"]
    sweep_id = manager.create_task(
        task_type="sweep",
        strategy_class=spec.strategy_class,
        strategy_name=spec.strategy_name,
        params={"grid_size": len(param_grid)},
        market=spec.market,
        start_date=spec.start_date,
        end_date=spec.end_date,
        log_dir=str(spec.log_dir or LOG_DIR / "sweep"),
    )

    def run_sweep() -> None:
        results: list[dict] = []
        done = 0
        try:
            for i, params in enumerate(param_grid):
                sub_spec = ExecutionSpec(
                    mode=spec.mode,
                    filepath=spec.filepath,
                    strategy_class=spec.strategy_class,
                    strategy_name=spec.strategy_name,
                    params=dict(params or {}),
                    frequency=spec.frequency,
                    market=spec.market,
                    symbols=spec.symbols,
                    start_date=spec.start_date,
                    end_date=spec.end_date,
                    task_type=f"sweep[{i}]",
                    log_dir=spec.log_dir,
                )
                sub_id = submit_backtest(sub_spec, task_manager=manager)
                entry: dict = {"index": i, "params": params, "task_id": sub_id}
                # 串行等待子任务完成(轮询自身状态表,与 Agent 侧语义一致)
                while True:
                    st = manager.get_status(sub_id) or {}
                    if st.get("status") in ("success", "failed"):
                        break
                    time.sleep(5)
                if st.get("status") == "success":
                    # complete_task 的 payload 会包一层 result 键(decode
                    # 语义),取 metrics 需两层穿透
                    metrics: dict = {}
                    inner: dict = {}
                    for _ in range(10):
                        result = manager.get_result(sub_id) or {}
                        payload = result.get("result") or {}
                        if isinstance(payload, dict) and "result" in payload:
                            payload = payload.get("result") or {}
                        inner = payload if isinstance(payload, dict) else {}
                        metrics = inner.get("metrics") or {}
                        if metrics:
                            break
                        time.sleep(0.2)
                    entry.update(
                        status="success",
                        annualized_return=metrics.get("annualized_return"),
                        max_drawdown=metrics.get("max_drawdown"),
                        sharpe=metrics.get("sharpe_ratio"),
                        n_trades=len(inner.get("raw_trades") or []),
                    )
                else:
                    failed_result = manager.get_result(sub_id) or {}
                    entry.update(
                        status="failed",
                        error=str(failed_result.get("error") or "")[:300],
                    )
                results.append(entry)
                done += 1
                manager.update_progress(sweep_id, done, len(param_grid), f"sweep {done}/{len(param_grid)}")

            summary = sorted(
                (r for r in results if r.get("status") == "success"),
                key=lambda r: (r.get("annualized_return") or -9e9),
                reverse=True,
            )
            manager.complete_task(
                sweep_id,
                safe_json({
                    "total": len(param_grid),
                    "done": done,
                    "best": summary[0]["params"] if summary else None,
                    "results": results,
                }),
            )
        except Exception as exc:
            manager.fail_task(sweep_id, f"sweep aborted at {done}/{len(param_grid)}: {exc}")

    threading.Thread(target=run_sweep, daemon=True).start()
    return sweep_id
