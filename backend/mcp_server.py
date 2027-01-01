"""MCP server — Agent 化回测系统的第一接口(AGENTS.md「产品定位」)。

确定性算法核心的工具面:全部 tools 是 routers 层函数的薄包装,零业务
逻辑重复、零 LLM。Agent 传来的参数经 router 层既有确定性校验
(HTTPException 即校验失败,原样抛出),不因调用方是 Agent 而少验一步。

挂载(main.py):app.mount("/mcp", mcp.streamable_http_app()),
lifespan 中驱动 mcp.session_manager(见 main.py)。

工具面契约(给 Agent 的语义):
- list_strategies:回测/扫描前先调用,拿策略 params 全集与默认值;
- run_backtest:异步提交,返回 task_id,用 get_backtest_result 轮询
  (2C 部署一轮 12~15 分钟,不要同步阻塞等待);
- 结果解读(m ann / mdd / trades 含义)由 Agent 侧完成,服务只给
  确定性数字 —— 结果可复现(BYTE-IDENTICAL 门槛)是可信任的前提。
"""

from __future__ import annotations

import json

from mcp.server.mcpserver import MCPServer  # mcp 2.x(fastapi>=0.128)

from routers.backtest import (
    api_backtest_result,
    api_backtest_status,
    api_list_strategies,
    api_list_tasks,
    api_run_backtest,
    api_scan_radar,
    api_scan_radar_result,
)

mcp = MCPServer(
    "stockinv-backtest",
    instructions=(
        "确定性 A/H 股回测与选股平台(weekly/daily 双粒度,双模式逐字节一致)。"
        "流程:list_strategies 了解策略与参数 → run_backtest 异步提交 → "
        "get_backtest_result 轮询(2C 部署一轮约 12~15 分钟)→ 解读 metrics。"
        "市场:A 股全量;HK 港股通可用 market='HK' 或 'HK_CONNECT'(后者收敛到"
        "港股通成分股交集)。全历史扫描用 scan_radar + get_scan_radar_result。"
        "所有结果是确定性计算,同参数重跑逐字节一致;窗口/参数选择与结果"
        "解读是你的职责。"
    ),
)


@mcp.tool()
def list_strategies() -> str:
    """列出全部已部署策略:类名 / 中文描述 / 频率 / params 全集与默认值 / 文件路径。

    回测或扫描前先调用本工具,选择 strategy_class 并按 params 语义构造覆盖参数。
    返回 JSON 字符串(list[策略对象]:name/description/frequency/params/filepath/class_name)。"""
    return json.dumps(api_list_strategies(), ensure_ascii=False)


def _resolve_filepath(strategy_class: str) -> str:
    """按类名在已部署策略中解析唯一 filepath(收拢 filepath,Agent 不传路径)。"""
    matches = [s for s in api_list_strategies() if s["class_name"] == strategy_class]
    if not matches:
        raise ValueError(
            f"strategy_class {strategy_class!r} not found; call list_strategies first"
        )
    if len(matches) > 1:
        raise ValueError(
            f"strategy_class {strategy_class!r} ambiguous across files: "
            f"{sorted(m['filepath'] for m in matches)}"
        )
    return matches[0]["filepath"]


def _build_spec(
    strategy_class: str,
    start_date: str,
    end_date: str,
    params: dict | None,
    market: str,
    symbols: list[str] | None = None,
) -> dict:
    """构造 router 层 run body(路径解析 + 字段收敛,两个 tool 共用)。"""
    return {
        "strategy_class": strategy_class,
        "filepath": _resolve_filepath(strategy_class),
        "params": params or {},
        "start_date": start_date,
        "end_date": end_date,
        "market": market,
        "symbols": symbols,
    }


@mcp.tool()
def run_backtest(
    strategy_class: str,
    start_date: str,
    end_date: str,
    params: dict | None = None,
    market: str = "A",
    symbols: list[str] | None = None,
) -> str:
    """提交一次确定性回测(异步任务),返回 {"task_id", "status"}。

    strategy_class:来自 list_strategies;start_date/end_date:"YYYY-MM-DD"。
    params:策略参数覆盖(缺省字段用策略默认值)。
    market:"A" | "HK" | "HK_CONNECT"(收敛到港股通成分股交集)| "US"。
    ⚠️ stream 部署(DSA_BUNDLE_MODE=stream,如当前远端)仅支持 "A";
    HK/US 走 resident 模式(需要 MarketBundle 预载,大内存部署)。
    用 get_backtest_result(task_id) 轮询;2C 部署一轮约 12~15 分钟。
    返回 JSON 字符串 {"task_id", "status"}。"""
    body = _build_spec(
        strategy_class=strategy_class, start_date=start_date, end_date=end_date,
        params=params, market=market, symbols=symbols,
    )
    return json.dumps(api_run_backtest(body), ensure_ascii=False)


@mcp.tool()
def get_backtest_result(task_id: str) -> str:
    """取回测任务状态与结果(已扁平化):status / error / metrics(ann/mdd/
    sharpe 等)/ equity_curve / raw_trades / end_prices / data_context
    (mode/market/data_as_of)。

    task 不存在返回 404 错误;status=running 时继续轮询。"""
    payload = api_backtest_result(task_id)
    inner = payload.get("result") or {}
    flat = {
        "task_id": payload.get("task_id"),
        "status": payload.get("status"),
        "error": payload.get("error"),
        **inner,
    }
    return json.dumps(flat, ensure_ascii=False, default=str)


@mcp.tool()
def get_task_status(task_id: str) -> str:
    """轻量查任务状态(不携带结果载荷)。"""
    return json.dumps(api_backtest_status(task_id), ensure_ascii=False)


@mcp.tool()
def list_tasks() -> str:
    """列出全部历史回测/扫描任务(供 Agent 引用或续查)。"""
    return json.dumps(api_list_tasks(), ensure_ascii=False)


@mcp.tool()
def scan_radar(
    strategy_class: str,
    lookback: str = "1y",
    params: dict | None = None,
    market: str = "A",
) -> dict:
    """策略雷达扫描(选股,无 trader):提交 lookback 窗口的全市场 screen 扫描。

    lookback:"yesterday"|"1m"|"1y"|"3y"|"5y"(无 6m;全市场扫描,不支持 symbols 子集)。
    结果用 get_scan_radar_result(task_id) 轮询,返回 hits 命中列表与 data_latest_date。
    返回 JSON 字符串 {"task_id", "status"}。"""
    body = {
        "strategy_class": strategy_class,
        "filepath": _resolve_filepath(strategy_class),
        "params": params or {},
        "lookback": lookback,
        "market": market,
    }
    return json.dumps(api_scan_radar(body), ensure_ascii=False)


@mcp.tool()
def get_scan_radar_result(task_id: str) -> str:
    """取雷达扫描结果:hits(命中股列表)与 data_latest_date 等。"""
    return json.dumps(api_scan_radar_result(task_id), ensure_ascii=False, default=str)


@mcp.tool()
def sweep_backtest(
    strategy_class: str,
    start_date: str,
    end_date: str,
    param_grid: list[dict],
    market: str = "A",
) -> str:
    """参数扫描:同一策略/窗口批量跑 N 组参数(串行,最多 30 组),按年化排序汇总。

    ⚠️ stream 部署(小内存机器)不可用:调用会返回错误,请改用 run_backtest
    单组迭代。仅 resident 部署(大内存机器)可用。

    参数搜索的正确用法:先 run_backtest 摸底 → 用 param_grid 有假设地扫参数 →
    **换窗口复验再下结论**(避免过拟合;单窗口最优参数不可直接采信)。
    返回 JSON 字符串 {"task_id", "status"};结果用 get_sweep_result(task_id)
    轮询(running 态看 progress.current):逐组 {params, task_id, status,
    annualized_return, ...} + best。"""
    from services.backtest.execution import ExecutionSpec, submit_sweep
    from services.backtest.task_manager import task_manager

    spec = ExecutionSpec(
        mode="full",
        filepath=_resolve_filepath(strategy_class),
        strategy_class=strategy_class,
        params={},
        market=market,
        start_date=start_date,
        end_date=end_date,
        task_type="sweep",
    )
    sweep_id = submit_sweep(spec, param_grid, task_manager=task_manager)
    return json.dumps({"task_id": sweep_id, "status": "running", "grid_size": len(param_grid)}, ensure_ascii=False)


@mcp.tool()
def get_sweep_result(task_id: str) -> str:
    """取参数扫描进度与汇总:status / progress{current,total,phase}(running
    时)/ total / done / best(最优参数组)/ results(逐组 params+task_id+
    annualized_return+sharpe+n_trades,success 时全量)。

    status=running 时轮询 progress.current 看已完成组数。"""
    from services.backtest.task_manager import task_manager

    payload = task_manager.get_result(task_id) or {}
    status = task_manager.get_status(task_id) or {}
    inner = payload.get("result") or {}
    flat = {
        "task_id": task_id,
        "status": payload.get("status") or status.get("status"),
        "error": payload.get("error") or status.get("error"),
        "progress": status.get("progress"),  # running 时:{current,total,phase}
        **inner,
    }
    return json.dumps(flat, ensure_ascii=False, default=str)
