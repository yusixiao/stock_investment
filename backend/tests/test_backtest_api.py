import pytest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from main import app
from services.backtest import data_cache
from services.backtest.data_snapshot import create_snapshot

client = TestClient(app)


def _make_test_bundle(stock_data: dict) -> data_cache.MarketBundle:
    """构造一个可被 data_cache.get_market 返回的 MarketBundle(测试专用)。"""
    return data_cache.MarketBundle(
        market="A",
        stock_data=stock_data,
    )


class TestBacktestStrategies:
    def test_list_strategies(self):
        resp = client.get("/api/backtest/strategies")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)

    def test_strategies_have_correct_fields(self):
        resp = client.get("/api/backtest/strategies")
        assert resp.status_code == 200
        data = resp.json()
        if data:
            s = data[0]
            assert "name" in s
            assert "strategy_type" in s
            assert "params" in s
            assert "filepath" in s


class TestBacktestRun:
    def test_empty_pipeline_returns_400(self):
        resp = client.post("/api/backtest/run", json={"pipeline": []})
        assert resp.status_code == 400

    @patch("routers.backtest.submit_backtest", return_value="full-task")
    @patch("services.backtest.strategy_loader.load_strategy_from_file")
    def test_run_submits_full_execution_with_legacy_payload(
        self, mock_loader, mock_submit
    ):
        from pathlib import Path
        from services.backtest.strategy_base import Strategy

        class _FullStrategy(Strategy):
            name = "Full strategy"
            frequency = "weekly"
            params = {"threshold": {"default": 3}}

        mock_loader.return_value = [_FullStrategy]
        strategy_path = Path("/tmp/full_strategy.py")
        resp = client.post(
            "/api/backtest/run",
            json={
                "pipeline": [{
                    "filepath": str(strategy_path),
                    "class_name": "_FullStrategy",
                }],
                "param_overrides": {"_FullStrategy": {"threshold": 5}},
                "start_date": "2024-01-01",
                "end_date": "2024-02-01",
                "symbols": ["TEST.SH"],
                "market": "A",
            },
        )

        assert resp.status_code == 200
        assert resp.json() == {"task_id": "full-task", "status": "running"}
        spec = mock_submit.call_args.args[0]
        assert spec.mode.value == "full"
        assert spec.filepath == strategy_path
        assert spec.strategy_class == "_FullStrategy"
        assert spec.params == {"threshold": 5}
        assert spec.symbols == ["TEST.SH"]
        assert spec.start_date == "2024-01-01"
        assert spec.end_date == "2024-02-01"
        from config import LOG_DIR
        assert spec.log_dir == LOG_DIR / "backtest"

    @patch("routers.backtest.submit_backtest", return_value="scan-task")
    @patch("routers.backtest.data_cache.get_market")
    @patch("services.backtest.strategy_loader.load_strategy_from_file")
    def test_scan_submits_scan_execution_with_resolved_dates(
        self, mock_loader, mock_load, mock_submit
    ):
        import pandas as pd
        from pathlib import Path
        from services.backtest.strategy_base import Strategy

        class _ScanStrategy(Strategy):
            name = "Scan strategy"
            frequency = "daily"
            params = {"threshold": {"default": 3}}

        dates = pd.date_range("2024-01-01", periods=3, freq="B").strftime(
            "%Y-%m-%d"
        ).tolist()
        frame = pd.DataFrame({"date": dates})
        mock_loader.return_value = [_ScanStrategy]
        mock_load.return_value = _make_test_bundle({"TEST.SH": frame})

        resp = client.post(
            "/api/backtest/scan-radar",
            json={
                "strategy_class": "_ScanStrategy",
                "filepath": "/tmp/scan_strategy.py",
                "params": {"threshold": 5},
                "lookback": "1m",
                "market": "A",
            },
        )

        assert resp.status_code == 200
        assert resp.json() == {"task_id": "scan-task", "status": "running"}
        spec = mock_submit.call_args.args[0]
        assert spec.mode.value == "scan"
        assert spec.filepath == Path("/tmp/scan_strategy.py")
        assert spec.strategy_class == "_ScanStrategy"
        assert spec.params == {"threshold": 5}
        assert spec.start_date == "2023-12-04"
        assert spec.end_date == "2024-01-03"
        assert spec.lookback_used == "1m"
        from config import LOG_DIR
        assert spec.log_dir == LOG_DIR / "scan_radar"

    @patch("services.backtest.data_cache.get_market")
    def test_run_returns_task_id(self, mock_load):
        import pandas as pd
        import numpy as np

        n = 30
        np.random.seed(42)
        close = 100 + np.cumsum(np.random.randn(n))
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=n, freq="B")
                .strftime("%Y-%m-%d")
                .tolist(),
                "open": close,
                "high": close + 1,
                "low": close - 1,
                "close": close,
                "volume": [1e6] * n,
                "amount": [1e7] * n,
            }
        )
        mock_load.return_value = _make_test_bundle({"TEST.SH": df})

        from pathlib import Path

        strategies_dir = (
            Path(__file__).resolve().parent.parent / "services" / "backtest" / "strategies" / "experiments" / "ma_tangle_value"
        )
        screener_path = str(strategies_dir / "ma_tangle_value_strategy.py")

        resp = client.post(
            "/api/backtest/run",
            json={
                "pipeline": [
                    {
                        "filepath": screener_path,
                        "class_name": "MaTangleValueStrategy",
                    }
                ],
            },
        )
        assert resp.status_code == 200
        assert "task_id" in resp.json()

    @patch("services.backtest.execution.BacktestEngine")
    @patch("services.backtest.execution.create_snapshot", wraps=create_snapshot)
    @patch("services.backtest.data_cache.get_status")
    @patch("services.backtest.data_cache.get_market")
    def test_run_passes_data_snapshot_to_engine(
        self, mock_load, mock_status, mock_snapshot, mock_engine
    ):
        import time
        import pandas as pd
        from pathlib import Path

        dates = pd.date_range("2024-01-01", periods=3, freq="B").strftime(
            "%Y-%m-%d"
        ).tolist()
        df = pd.DataFrame(
            {
                "date": dates,
                "open": [10.0, 10.5, 11.0],
                "high": [10.5, 11.0, 11.5],
                "low": [9.5, 10.0, 10.5],
                "close": [10.2, 10.8, 11.2],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
            }
        )
        mock_load.return_value = _make_test_bundle({"TEST.SH": df})
        mock_status.return_value = {
            "generation": 3,
            "refresh_id": "refresh-test",
            "market_version": 2,
            "stale": False,
        }
        mock_engine.return_value.run.return_value = {
            "metrics": {},
            "equity_curve": [],
            "trades": [],
            "raw_trades": [],
            "end_prices": {},
        }

        strategy_path = (
            Path(__file__).resolve().parent.parent
            / "services"
            / "backtest"
            / "strategies"
            / "experiments"
            / "ma_tangle_value"
            / "ma_tangle_value_strategy.py"
        )
        resp = client.post(
            "/api/backtest/run",
            json={
                "strategy_class": "MaTangleValueStrategy",
                "filepath": str(strategy_path),
                "params": {},
            },
        )
        assert resp.status_code == 200
        task_id = resp.json()["task_id"]

        for _ in range(40):
            if mock_engine.called:
                break
            time.sleep(0.05)

        snapshot = mock_engine.call_args.kwargs["snapshot"]
        assert snapshot.market == "A"
        assert snapshot.refresh_id == "refresh-test"
        assert snapshot.market_version == 2
        assert snapshot.stale is False
        assert mock_snapshot.call_args.kwargs["generation"] == 3
        assert task_id

    @patch("routers.backtest.apply_market_filter", return_value=["TEST.SH"])
    @patch("routers.backtest._wait_for_data")
    @patch("services.backtest.data_cache.get_status")
    @patch("services.backtest.data_cache.get_market")
    @patch("services.backtest.strategy_loader.load_strategy_from_file", return_value=[])
    def test_scan_result_contains_snapshot_context(
        self,
        mock_loader,
        mock_load,
        mock_status,
        mock_wait,
        mock_filter,
    ):
        import time
        import pandas as pd
        from services.backtest.strategy_base import Strategy

        class _ScanStrategy(Strategy):
            frequency = "daily"

        mock_loader.return_value = [_ScanStrategy]
        dates = pd.date_range("2024-01-01", periods=3, freq="B").strftime(
            "%Y-%m-%d"
        ).tolist()
        df = pd.DataFrame(
            {
                "date": dates,
                "open": [10.0, 10.5, 11.0],
                "high": [10.5, 11.0, 11.5],
                "low": [9.5, 10.0, 10.5],
                "close": [10.2, 10.8, 11.2],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
            }
        )
        mock_load.return_value = _make_test_bundle({"TEST.SH": df})
        mock_status.return_value = {
            "generation": 5,
            "refresh_id": "refresh-scan",
            "market_version": 8,
            "stale": True,
        }

        fake_engine = MagicMock()
        fake_engine.run_scan.return_value = {
            "events": {},
            "dates": dates,
            "all_symbols_count": 1,
        }
        from services.backtest import execution

        with patch.object(
            execution,
            "resolve_strategy_class",
            return_value=_ScanStrategy,
        ), patch.object(execution, "BacktestEngine", return_value=fake_engine):
            resp = client.post(
                "/api/backtest/scan-radar",
                json={
                    "strategy_class": "_ScanStrategy",
                    "filepath": "ignored.py",
                    "lookback": "1m",
                    "market": "A",
                },
            )

        assert resp.status_code == 200
        task_id = resp.json()["task_id"]
        from services.backtest.task_manager import task_manager

        result = None
        last_status = None
        for _ in range(40):
            last_status = task_manager.get_status(task_id)
            result = task_manager.get_result(task_id)
            if result is not None:
                break
            time.sleep(0.05)
        assert result is not None, f"task hang: status={last_status}"
        payload = result["result"]
        assert payload["hits"] == []
        assert payload["date_range"] == {
            "start": "2023-12-04",
            "end": "2024-01-03",
        }
        assert list(payload) == [
            "hits",
            "total_scanned",
            "lookback_used",
            "date_range",
            "data_latest_date",
            "strategy_class",
            "strategy_name",
            "frequency",
            "data_context",
            "data_provenance",
        ]
        assert payload["data_context"] == {
            "market": "A",
            "data_as_of": dates[-1],
            "stale": True,
        }
        assert payload["data_provenance"]["refresh_id"] == "refresh-scan"

    @patch("routers.backtest.apply_market_filter", return_value=["TEST.SH"])
    @patch("routers.backtest._wait_for_data")
    @patch("services.backtest.data_cache.get_market", return_value=None)
    @patch("services.backtest.strategy_loader.load_strategy_from_file")
    def test_scan_does_not_implicitly_load_missing_cache(
        self, mock_loader, mock_load, mock_wait, mock_filter
    ):
        import time
        from services.backtest.strategy_base import Strategy
        from services.backtest.task_manager import task_manager

        class _ScanStrategy(Strategy):
            frequency = "daily"

        mock_loader.return_value = [_ScanStrategy]
        mock_wait.side_effect = AssertionError("implicit cache loading")

        from services.backtest import execution

        with patch.object(
            execution,
            "resolve_strategy_class",
            return_value=_ScanStrategy,
        ):
            resp = client.post(
                "/api/backtest/scan-radar",
                json={
                    "strategy_class": "_ScanStrategy",
                    "filepath": "ignored.py",
                    "lookback": "1m",
                    "market": "A",
                },
            )

        assert resp.status_code == 200
        task_id = resp.json()["task_id"]
        status = None
        for _ in range(40):
            status = task_manager.get_status(task_id)
            if status and status["status"] != "running":
                break
            time.sleep(0.05)

        mock_wait.assert_not_called()
        result = task_manager.get_result(task_id)
        assert "未加载" in result["error"]

    @patch("services.backtest.data_cache.get_market")
    def test_run_writes_decision_logs_to_task_dir(self, mock_load):
        """Phase 7: 路由必须把 LOG_DIR/backtest/{task_id}/ 传给 Engine,
        否则 DecisionLogSink 会被禁用,日志全部丢失。"""
        import time
        import pandas as pd
        import numpy as np
        from pathlib import Path
        from config import LOG_DIR

        n = 30
        np.random.seed(42)
        close = 100 + np.cumsum(np.random.randn(n))
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=n, freq="B")
                .strftime("%Y-%m-%d")
                .tolist(),
                "open": close,
                "high": close + 1,
                "low": close - 1,
                "close": close,
                "volume": [1e6] * n,
                "amount": [1e7] * n,
            }
        )
        mock_load.return_value = _make_test_bundle({"TEST.SH": df})

        strategies_dir = (
            Path(__file__).resolve().parent.parent / "services" / "backtest" / "strategies" / "experiments" / "ma_tangle_value"
        )
        screener_path = str(strategies_dir / "ma_tangle_value_strategy.py")

        resp = client.post(
            "/api/backtest/run",
            json={
                "strategy_class": "MaTangleValueStrategy",
                "filepath": screener_path,
                "params": {},
            },
        )
        assert resp.status_code == 200
        task_id = resp.json()["task_id"]

        # 等待后台线程跑完(数据小,通常 < 2s)
        from services.backtest.task_manager import task_manager

        for _ in range(40):
            status = task_manager.get_status(task_id)
            if status and status["status"] != "running":
                break
            time.sleep(0.1)

        log_dir = LOG_DIR / "backtest" / task_id
        # flow.jsonl 应至少含 engine.run.start
        flow_path = log_dir / "flow.jsonl"
        assert flow_path.exists(), f"flow.jsonl not written under {log_dir}"
        content = flow_path.read_text()
        assert "engine.run.start" in content

    @patch("services.backtest.data_cache.get_market")
    def test_run_accepts_flat_payload(self, mock_load):
        """Phase 5: 新扁平 payload {strategy_class, filepath, params}。"""
        import pandas as pd
        import numpy as np

        n = 30
        np.random.seed(42)
        close = 100 + np.cumsum(np.random.randn(n))
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=n, freq="B")
                .strftime("%Y-%m-%d")
                .tolist(),
                "open": close,
                "high": close + 1,
                "low": close - 1,
                "close": close,
                "volume": [1e6] * n,
                "amount": [1e7] * n,
            }
        )
        mock_load.return_value = _make_test_bundle({"TEST.SH": df})

        from pathlib import Path

        strategies_dir = (
            Path(__file__).resolve().parent.parent / "services" / "backtest" / "strategies" / "experiments" / "ma_tangle_value"
        )
        screener_path = str(strategies_dir / "ma_tangle_value_strategy.py")

        resp = client.post(
            "/api/backtest/run",
            json={
                "strategy_class": "MaTangleValueStrategy",
                "filepath": screener_path,
                "params": {},
            },
        )
        assert resp.status_code == 200
        task_id = resp.json()["task_id"]

        # 验证 pipeline_info 存为扁平结构
        from services.backtest.task_manager import task_manager

        result = task_manager.get_result(task_id)
        pi = result["pipeline_info"]
        assert pi["strategy_class"] == "MaTangleValueStrategy"
        assert "params" in pi
        # 不应再嵌套
        assert "strategies" not in pi


class TestBacktestStatus:
    def test_nonexistent_task(self):
        resp = client.get("/api/backtest/status/nonexistent")
        assert resp.status_code == 404

    def test_nonexistent_result(self):
        resp = client.get("/api/backtest/result/nonexistent")
        assert resp.status_code == 404


class TestExecutionMetadataApi:
    def test_task_list_and_detail_include_execution_metadata(self, isolated_task_manager):
        task_id = isolated_task_manager.create_task(
            strategy_class="ExampleStrategy", params={}
        )
        isolated_task_manager.set_execution_account(task_id, 7)

        listed = client.get("/api/backtest/tasks").json()
        item = next(task for task in listed if task["task_id"] == task_id)
        detail = client.get(f"/api/backtest/result/{task_id}").json()

        assert item["execution_status"] == "active"
        assert item["execution_account_id"] == 7
        assert detail["execution_status"] == "active"
        assert detail["execution_account_id"] == 7


class TestTaskManagerSourceTask:
    @pytest.fixture(autouse=True)
    def _setup(self, isolated_task_manager):
        # 使用 conftest 提供的临时 DB,避免污染真实 data/portfolio.db
        self.tm = isolated_task_manager

    def test_create_task_with_source_task_id(self):
        tid = self.tm.create_task(
            task_type="screener",
            source_task_id="src123",
        )
        result = self.tm.get_result(tid)
        assert result["source_task_id"] == "src123"

    def test_create_task_without_source_task_id(self):
        tid = self.tm.create_task(task_type="screener")
        result = self.tm.get_result(tid)
        assert result.get("source_task_id") is None

    def test_list_tasks_includes_source_task_id(self):
        tid = self.tm.create_task(
            task_type="screener",
            strategy_class="DummyStrategy",
            params={},
            source_task_id="src456",
        )
        tasks = self.tm.list_tasks()
        task = next(t for t in tasks if t["task_id"] == tid)
        assert task["source_task_id"] == "src456"


class TestSoftDeleteApi:
    def test_delete_task(self, isolated_task_manager):
        task_id = isolated_task_manager.create_task(task_type="screener")
        resp = client.delete(f"/api/backtest/tasks/{task_id}")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_deleted_task_hidden_by_default(self, isolated_task_manager):
        task_id = isolated_task_manager.create_task(task_type="screener")
        isolated_task_manager.delete_task(task_id)
        resp = client.get("/api/backtest/tasks")
        ids = [t["task_id"] for t in resp.json()]
        assert task_id not in ids

    def test_deleted_task_visible_with_show_deleted(self, isolated_task_manager):
        task_id = isolated_task_manager.create_task(task_type="screener")
        isolated_task_manager.delete_task(task_id)
        resp = client.get("/api/backtest/tasks?show_deleted=true")
        ids = [t["task_id"] for t in resp.json()]
        assert task_id in ids

    def test_deleted_task_has_deleted_flag(self, isolated_task_manager):
        task_id = isolated_task_manager.create_task(task_type="screener")
        isolated_task_manager.delete_task(task_id)
        resp = client.get("/api/backtest/tasks?show_deleted=true")
        match = next(t for t in resp.json() if t["task_id"] == task_id)
        assert match["deleted"] is True
