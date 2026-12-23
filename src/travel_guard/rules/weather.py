"""天气是否可查：核实状态由代码判定。

高德天气只返回今天起 4 天（2026-12-22 实测），超出范围的日期如实说查不到。
"""

from __future__ import annotations

import datetime as dt

from travel_guard.agents.schemas import LookupStatus


def weather_status(forecast_dates: list[dt.date], target: dt.date) -> LookupStatus:
    """按目标日期是否在预报范围内判定核实状态。"""
    if target in forecast_dates:
        return LookupStatus(state="verified")
    if forecast_dates and target > max(forecast_dates):
        last = max(forecast_dates)
        n = len(forecast_dates)
        return LookupStatus(
            state="unavailable_now",
            reason=f"高德天气只提供今天起 {n} 天的预报，目前能查到 {last.isoformat()}",
            # target - (n-1) 天时，target 恰好是预报的最后一天
            available_from=target - dt.timedelta(days=n - 1),
        )
    return LookupStatus(state="unverified", reason="该日期不在预报返回的范围内")
