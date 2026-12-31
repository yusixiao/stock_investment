"""调仓周期语义单一实现(R5-W(c) / R2 候选 4)。

period_key 把日期归入所属调仓周期。此前同一语义散在 3 个模块且算法
漂移:strategy_monitor._period_key((iso_year, week))、streaming 的
weekly 切窗吸附只比 ISO week 不比年(跨年周少切一窗)、date_utils
另持一份展示格式。统一为:

- weekly = (ISO year, ISO week) —— 周期归属跨年唯一(跨年周恢复切窗,
  与 monitor due 判定对齐;历史回测在该边界可能多切一窗,属语义修正)。
- streaming 切窗吸附 = 「相邻交易日 period_key 不同」的单一判定,
  _latest_month_start_le 与 _latest_period_start_le("monthly") 同语义
  两算法合一。

消费者:strategy_monitor(due/next_run/initial_run,已 O(n) 化)、
streaming.plan_windows;date_utils.format_match_date 是展示格式化
(W01/Q1 字符串),语义同源但不经本模块(比较场景不出现字符串形态)。
"""

from __future__ import annotations

from datetime import date

__all__ = ["period_key", "is_period_boundary", "SUPPORTED_FREQUENCIES"]

SUPPORTED_FREQUENCIES = (
    "daily",
    "weekly",
    "monthly",
    "quarterly",
    "semi-annual",
    "yearly",
)


def period_key(frequency: str, value: date) -> tuple[int, ...]:
    """日期 → 周期归属 key;同 key = 同一调仓周期。"""
    if frequency == "daily":
        return (value.toordinal(),)
    if frequency == "weekly":
        iso = value.isocalendar()
        return (iso[0], iso[1])
    if frequency == "monthly":
        return (value.year, value.month)
    if frequency == "quarterly":
        return (value.year, (value.month - 1) // 3)
    if frequency == "semi-annual":
        return (value.year, (value.month - 1) // 6)
    if frequency == "yearly":
        return (value.year,)
    raise ValueError(f"invalid frequency: {frequency}")


def is_period_boundary(frequency: str, prev_date: date, cur_date: date) -> bool:
    """相邻两交易日是否分属不同调仓周期(period 首点判定)。"""
    return period_key(frequency, prev_date) != period_key(frequency, cur_date)
