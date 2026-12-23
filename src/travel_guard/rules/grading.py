"""风险等级：各类风险的默认等级已在生成处标定，这里只做兜底映射。"""

from __future__ import annotations

DEFAULT_LEVEL = {
    "closed_day": "high",
    "last_entry": "high",
    "booking_missing": "high",
    "transport_tight": "medium",
    "transfer_risk": "medium",
    "backtrack": "medium",
    "over_packed": "medium",
    "meal_missing": "medium",
    "outside_hours": "low",
    "weather": "low",
    "unverified": "low",
}
