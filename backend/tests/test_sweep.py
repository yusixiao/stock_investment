"""submit_sweep 参数扫描编排单测(fake 子任务,秒级)。

覆盖:grid 校验(空/超限)/ 编排任务创建(sweep 类型)/ 子任务串行派发 /
成功组指标提取 + best 排序 / 失败组容错(error 摘要)/ 进度上报。
"""

from __future__ import annotations

import sqlite3
import pathlib

import pytest

from services.backtest import execution
from services.backtest.execution import ExecutionSpec, submit_sweep
from services.db_schema import init_backtest_tables


@pytest.fixture
def manager(tmp_path):
    from services.backtest.task_manager import TaskManager

    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    init_backtest_tables(conn)
    conn.close()
    return TaskManager(db_path=str(db))


class _FakeEngine:
    """按 params 产出可预测 metrics 的假引擎(直接替 execute_backtest)。"""

    def __init__(self, strategy, snapshot=None, on_progress=None, log_dir=None):
        self.strategy = strategy

    def run(self):
        ann = self.strategy.params.get("ann", 0.0)
        return {
            "metrics": {"annualized_return": ann, "max_drawdown": -0.1,
                        "sharpe_ratio": ann * 10},
            "equity_curve": [{"date": "2025-01-01", "total_value": 100.0}],
            "trades": [],
            "raw_trades": [{"symbol": "600519.SH"}] * int(ann * 100 % 7 or 1),
            "end_prices": {},
        }


def _patch(monkeypatch):
    # sweep 是编排层:整体替换 execute_backtest(引擎+数据装配全在它后面),
    # 只验证编排语义(派发/串行/指标提取/容错/排序)。
    def fake_execute(spec, task_id=None, task_manager=None):
        ann = spec.params.get("ann", 0.0)
        if ann == 666:
            raise RuntimeError("boom")
        return {
            "metrics": {"annualized_return": ann, "max_drawdown": -0.1,
                        "sharpe_ratio": ann * 10},
            "equity_curve": [],
            "trades": [],
            "raw_trades": [{"symbol": "600519.SH"}],
            "end_prices": {},
        }

    monkeypatch.setattr(execution, "execute_backtest", fake_execute)


def _spec(tmp_path):
    return ExecutionSpec(
        mode="full",
        filepath=tmp_path / "fake.py",
        strategy_class="Fake",
        params={},
        market="A",
        start_date="2025-07-01",
        end_date="2026-06-30",
    )


def _wait_sweep(manager, sweep_id, timeout=20):
    import time
    for _ in range(timeout * 2):
        st = manager.get_status(sweep_id) or {}
        if st.get("status") in ("success", "failed"):
            outer = manager.get_result(sweep_id) or {}
            return st, outer.get("result") or {}
        time.sleep(0.5)
    raise AssertionError("sweep timeout")


def test_sweep_rejects_empty_and_oversized_grid(manager):
    spec = _spec(manager and None or __import__("pathlib").Path("/tmp"))
    with pytest.raises(ValueError, match="non-empty"):
        submit_sweep(spec, [], task_manager=manager)
    with pytest.raises(ValueError, match="too large"):
        submit_sweep(spec, [{"ann": 0.1}] * 31, task_manager=manager)


def test_sweep_rejects_stream_deploy(manager, monkeypatch):
    """资源守卫:stream 部署下 sweep 必须拒绝(2026-12-31 两次挂死复盘)。"""
    monkeypatch.setattr(execution, "DEPLOY", type("D", (), {"mode": "stream"}))
    with pytest.raises(RuntimeError, match="stream"):
        submit_sweep(_spec(pathlib.Path("/tmp")), [{"ann": 0.1}], task_manager=manager)


def test_sweep_runs_grid_and_ranks_by_ann(manager, tmp_path, monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(execution.time, "sleep", lambda *_: None)  # 子任务轮询加速

    grid = [{"ann": 0.05}, {"ann": 0.20}, {"ann": 0.12}, {"ann": -0.03}]
    sweep_id = submit_sweep(_spec(tmp_path), grid, task_manager=manager)
    st, payload = _wait_sweep(manager, sweep_id)

    assert st["status"] == "success"
    assert payload["total"] == 4 and payload["done"] == 4
    assert payload["best"] == {"ann": 0.20}  # 按年化降序取最优参数组

    results = payload["results"]
    assert [r["annualized_return"] for r in results] == [0.05, 0.20, 0.12, -0.03]
    assert all(r["status"] == "success" for r in results)
    # 每组都有独立子任务 id(完整审计链;子任务类型 task_type 在
    # list_tasks 视图可见,get_status 投影不含)
    assert len({r["task_id"] for r in results}) == 4


def test_sweep_tolerates_failed_group(manager, tmp_path, monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(execution.time, "sleep", lambda *_: None)

    # 失败注入在 _patch 的 fake_execute 内(ann=666 → RuntimeError("boom"))

    grid = [{"ann": 0.1}, {"ann": 666}, {"ann": 0.3}]
    sweep_id = submit_sweep(_spec(tmp_path), grid, task_manager=manager)
    st, payload = _wait_sweep(manager, sweep_id)

    assert st["status"] == "success"  # 单组失败不拖垮编排
    assert payload["done"] == 3
    failed = next(r for r in payload["results"] if r["params"] == {"ann": 666})
    assert failed["status"] == "failed" and "boom" in failed["error"]
    assert payload["best"] == {"ann": 0.3}
