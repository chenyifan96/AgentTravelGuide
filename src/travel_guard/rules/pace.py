"""节奏规则：过满、用餐被挤掉、交通衔接过紧（设计 7.4）。"""

from __future__ import annotations

import datetime as dt

from travel_guard.rules import dates as rdates

# 各类地点的默认停留分钟数
DEFAULT_STAY = {"attraction": 90, "meal": 60, "hotel": 0, "station": 30, "airport": 60, "other": 60}
LUNCH = (dt.time(11, 0), dt.time(14, 0))
DINNER = (dt.time(17, 30), dt.time(20, 30))
TRANSFER_BUFFER_MIN = 15  # 到站后步行/安检缓冲


def _min(t: str) -> int:
    # 兼容 "09:30" 和 dt.time.isoformat() 的 "09:30:00"
    parts = t.split(":")
    return int(parts[0]) * 60 + int(parts[1])


def pace_risks(stops: list[dict], legs: list[dict], day_date: dt.date) -> list[dict]:
    """一天的风险。stops: 当天的 Stop dict（按顺序）；legs: 相邻地点的路段。

    leg 形如 {"from_stop_id","to_stop_id","duration_min","distance_m"}。
    """
    risks: list[dict] = []
    weekday = rdates.weekday_str(day_date)
    visited = [s for s in stops if s.get("kind") in ("attraction", "meal", "other", "hotel")]
    attractions = [s for s in stops if s.get("kind") == "attraction"]

    # ---- 过满：景点多于 4 个，或游览+路程超过 10 小时 ----
    if len(attractions) > 4:
        risks.append(_risk(
            "over_packed", "medium", date=day_date,
            title=f"{weekday}排了 {len(attractions)} 个景点，太满",
            detail="景点：" + "、".join(s["name"] for s in attractions),
            suggestion="删掉 1~2 个或拆到别的天"))
    total_min = 0
    for s in stops:
        total_min += s.get("duration_min") or DEFAULT_STAY.get(s.get("kind", "other"), 60)
    for leg in legs:
        total_min += leg.get("duration_min") or 0
    first_start = min((s["start"] for s in stops if s.get("start")), default=None)
    if total_min > 600:
        risks.append(_risk(
            "over_packed", "medium", date=day_date,
            title=f"{weekday}全天安排约 {total_min // 60} 小时，偏满",
            detail="含游览停留和路段交通时间的估算",
            suggestion="留出吃饭和休息的时间，删减 1~2 个地点"))

    # ---- 用餐：全天在外且午/晚窗口被游览占满，却没有用餐安排 ----
    has_meal = any(s.get("kind") == "meal" for s in stops)
    if stops and not has_meal and first_start:
        for label, (lo, hi) in (("午餐", LUNCH), ("晚餐", DINNER)):
            lo_m, hi_m = _min(lo.isoformat()), _min(hi.isoformat())
            occupied = 0
            for s in stops:
                if not s.get("start"):
                    continue
                st = _min(s["start"])
                dur = s.get("duration_min") or DEFAULT_STAY.get(s.get("kind", "other"), 60)
                if st < hi_m and st + dur > lo_m and s.get("kind") == "attraction":
                    occupied += dur
            if occupied >= 120:
                risks.append(_risk(
                    "meal_missing", "medium", date=day_date,
                    title=f"{weekday}{label}时间被游览占满，没有安排用餐",
                    detail=f"{label}时段（{lo}-{hi}）附近的游览合计约 {occupied} 分钟，行程里没有用餐安排",
                    suggestion=f"在 {lo}-{hi} 之间插入{label}"))

    # ---- 衔接：上一段的耗时比两站间隔还长 ----
    timed = [s for s in stops if s.get("start")]
    for i in range(1, len(timed)):
        prev, cur = timed[i - 1], timed[i]
        gap = _min(cur["start"]) - _min(prev["start"])
        prev_dur = prev.get("duration_min") or DEFAULT_STAY.get(prev.get("kind", "other"), 60)
        leg = next((l for l in legs
                    if l.get("from_stop_id") == prev.get("stop_id")
                    and l.get("to_stop_id") == cur.get("stop_id")), None)
        if not leg:
            continue
        need = (leg.get("duration_min") or 0) + TRANSFER_BUFFER_MIN
        if gap < need:
            tight = gap < (leg.get("duration_min") or 0)
            risks.append(_risk(
                "transport_tight", "high" if tight else "medium",
                stop_ids=[prev.get("stop_id"), cur.get("stop_id")], date=day_date,
                title=f"{prev['name']} → {cur['name']} 时间{'不够' if tight else '偏紧'}",
                detail=f"{prev['name']} 玩到约 {_hmin(_min(prev['start']) + prev_dur)}，"
                       f"{cur['name']} {cur['start']} 要到；路程约 {leg.get('duration_min')} 分钟 + "
                       f"{TRANSFER_BUFFER_MIN} 分钟缓冲，间隔只有 {gap} 分钟",
                suggestion="推迟下一站或提前出发"))
    return risks


def _hmin(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _risk(kind, level, *, date, title, detail, suggestion="", stop_ids=None):
    return {
        "level": level, "kind": kind, "found_by": "transport",
        "date": date.isoformat(), "stop_ids": stop_ids or [],
        "title": title, "detail": detail, "suggestion": suggestion,
        "sources": [], "status": {"state": "verified"},
    }
