"""日程规则：闭馆日、时段外、停止检票时间、预约（设计 7.3 schedule_rules 节点）。"""

from __future__ import annotations

import datetime as dt

from travel_guard.rules.hours import apply_hours
from travel_guard.rules import dates as rdates

# 通常需要预约的场馆关键词（常识判断，非核实结论；卡片里要写明来源类型）
BOOKING_HINTS = ("博物馆", "纪念馆", "科技馆", "美术馆", "博物院", "故宫")


def schedule_risks(stop: dict, day_date: dt.date, hours: dict | None) -> list[dict]:
    """对一个地点应用日程规则，返回风险字典列表（Risk 模型的 dict）。"""
    risks: list[dict] = []
    applied = apply_hours(hours or {}, day_date)
    start = stop.get("start")  # "HH:MM" 字符串或 None
    sid = stop.get("stop_id")
    name = stop.get("name", "")

    if applied["judged"]:
        raw = (hours or {}).get("raw_text", "")
        if applied["closed"]:
            risks.append(_risk(
                "closed_day", "high", stop_ids=[sid], date=day_date, title=f"{name}当天闭馆",
                detail=f"{day_date.isoformat()}（{rdates.weekday_str(day_date)}）{name}不开放。营业时间原文：{raw[:120]}",
                suggestion="调整日期或去掉该地点",
                sources=[_amap_source(name, raw)], status="verified"))
        elif start:
            last = applied.get("last_entry")
            if last and start > last:
                risks.append(_risk(
                    "last_entry", "high", stop_ids=[sid], date=day_date,
                    title=f"{name}到达晚于停止检票时间",
                    detail=f"计划 {start} 到，停止检票 {last}（原文：{raw[:100]}）",
                    suggestion="提前出发或调整顺序",
                    sources=[_amap_source(name, raw)], status="verified"))
            elif not _in_ranges(start, applied["ranges"]):
                risks.append(_risk(
                    "outside_hours", "low", stop_ids=[sid], date=day_date,
                    title=f"{name}到达时间在开放时段之外",
                    detail=f"计划 {start} 到，开放时段：{'、'.join(applied['ranges']) or '当天未开放'}",
                    suggestion="调整到达时间",
                    sources=[_amap_source(name, raw)], status="verified"))

    # 预约：只有证据卡明确 booking_required=True 且用户未确认时才报
    card = (hours or {}).get("_card") or {}
    if card.get("booking_required") is True and not card.get("user_confirmed"):
        risks.append(_risk(
            "booking_missing", "high", stop_ids=[sid], date=day_date,
            title=f"{name}需要预约，尚未确认",
            detail=(card.get("booking_channel") or "需预约") +
                   (f"，通常提前 {card['booking_advance_days']} 天" if card.get("booking_advance_days") else ""),
            suggestion=f"请确认是否已预约：{(card.get('questions_for_user') or ['是否已预约？'])[0]}",
            sources=card.get("sources") or [], status="verified" if card.get("sources") else "unverified"))
    return risks


def need_research(stop: dict, hours: dict | None) -> bool:
    """是否需要联网核查（设计 7.3）：没营业时间原文 / 博物馆类 / 用户必去。"""
    raw = (hours or {}).get("raw_text")
    if not raw:
        return True
    name = stop.get("name", "")
    if any(k in name for k in BOOKING_HINTS):
        return True
    return False


def _is_museum_like(name: str) -> bool:
    """博物馆类常识判断（非核实结论）。"""
    return any(k in name for k in BOOKING_HINTS)


def _unverified_booking(stop: dict, reason: str = "未能核实到官方预约说明") -> dict:
    return {
        "level": "medium", "kind": "booking_missing", "found_by": "checker",
        "date": stop.get("day_date"), "stop_ids": [stop.get("stop_id")],
        "title": f"{stop.get('name')}可能需要预约（未核实）",
        "detail": reason + "。博物馆/热门场馆通常需要提前预约，这是常识判断，不是核实结论。",
        "suggestion": f"请查{stop.get('name')}的官方公众号/小程序，并告知是否已预约",
        "sources": [],
        "status": {"state": "unverified"},
    }


def _in_ranges(start: str, ranges: list[str]) -> bool:
    for r in ranges:
        try:
            lo, hi = r.split("-")
        except ValueError:
            continue
        if lo <= start <= hi:
            return True
    return False


def _risk(kind, level, *, stop_ids, date, title, detail, suggestion="", sources=None, status="rule"):
    return {
        "level": level, "kind": kind, "found_by": "checker",
        "date": date.isoformat() if date else None,
        "stop_ids": stop_ids, "title": title, "detail": detail,
        "suggestion": suggestion, "sources": sources or [],
        "status": {"state": status},
    }


def _amap_source(name: str, quoted: str) -> dict:
    return {"kind": "amap", "title": f"高德地点详情（{name}）营业时间原文",
            "url": None, "quoted": quoted[:200], "fetched_at": None}
