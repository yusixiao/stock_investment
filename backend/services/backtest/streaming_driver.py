"""StreamingDriver — streaming_run / streaming_scan 共享窗循环骨架。

R2 架构评审候选 3(2026-12-31):两个流式 driver 的骨架
(provider→windows→常驻层→窗循环→聚合)此前重复且已实际漂移:
streaming_scan 每窗重拉常驻层(财务/分红 5×40s 级浪费,与 run 行为
不一致)、_resident_* helper 两份拷贝。本骨架统一三件事,漂移在结构上
不可能再发生:

1. 常驻层一次装配(load_resident_layers):财务/分红是随机回溯数据,
   跨窗复用,只在窗循环前查一次;
2. 窗循环顺序与 BacktestEngine 构造(provider.dates / iter 索引 /
   dates_override)单一实现;
3. 窗口生命周期释放:eng/parts 回调返回后 del + gc(run 每窗持有
   全部窗口数据 ~2.4G,不释放则下一窗装配时叠加 → OOM,ADR-0003)。

两个入口只注入差异(execute_window 回调):
- streaming_run:broker 状态跨窗传递(eng.run(initial_state) →
  final_state) + 决策日志开启;
- streaming_scan:无状态 run_scan + events 累加 + 仅首窗估值
  (现有行为;已知与 resident 的估值漂移,待 run_scan 估值语义
  统一后改 valuation_first_only=False)。

内存纪律(ADR-0003):骨架只保留**最新** payload 与 last_parts;
前一窗 payload 在下一窗回调返回后被覆盖释放。
"""

from __future__ import annotations

import gc
import logging
from typing import Callable

logger = logging.getLogger(__name__)

_FINANCIAL_KINDS = ("financial", "balance", "cashflow", "income")


def load_resident_layers(market: str, symbols):
    """常驻层一次装配:分红 + 财务 4 表(经 DataAssembly 分批查询)。"""
    from services.backtest.data_assembly import load_dividends, load_periodic_report

    dividend = load_dividends(market, symbols)
    financial = {
        kind: load_periodic_report(market, symbols, kind)
        for kind in _FINANCIAL_KINDS
    }
    return dividend, financial


class StreamingDriver:
    """窗循环骨架;provider + strategy 决定装配面,execute_window 注入差异。"""

    def __init__(self, provider, strategy):
        self.provider = provider
        self.strategy = strategy

    def drive(
        self,
        windows,
        execute_window: Callable,
        *,
        valuation_first_only: bool = False,
        log_dir=None,
    ):
        """按窗迭代:装配 → 构造 engine → 回调 → 释放。

        execute_window(index, window, engine, parts, carry) -> (payload, next_carry)
        carry 由调用方语义决定(run=broker 跨窗状态,scan=None 恒传)。

        valuation_first_only=True 时仅首窗装载估值(scan 现行为;
        load_window 的 valuation=False 返回空 dict)。

        返回 (last_payload, last_parts, final_carry);
        last_parts 供 scan 聚合末窗最新价 / run 计算末交易日收盘。
        """
        dividend, financial = load_resident_layers(
            self.provider.market, self.provider.symbols
        )
        carry = None
        payload = None
        last_parts = None
        for i, w in enumerate(windows, 1):
            parts = self.provider.load_window(
                w,
                valuation=not (valuation_first_only and last_parts is not None),
            )
            from services.backtest.engine import BacktestEngine

            eng = BacktestEngine(
                strategy=self.strategy,
                stock_data=parts["stock_data"],
                valuation_data=parts["valuation_data"],
                dividend_data=dividend,
                financial_data=financial["financial"],
                balance_data=financial["balance"],
                cashflow_data=financial["cashflow"],
                income_data=financial["income"],
                weekly_data=parts["weekly_data"],
                monthly_data=parts["monthly_data"],
                iter_start=w.iter_start_idx,
                iter_end=w.iter_end_idx,
                enable_decision_log=log_dir is not None,
                log_dir=log_dir,
                dates_override=self.provider.dates,
            )
            payload, carry = execute_window(i, w, eng, parts, carry)
            last_parts = parts
            del eng, parts
            gc.collect()
        return payload, last_parts, carry
