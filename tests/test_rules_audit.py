"""第 2 步规则引擎的单元测试：营业时间结构、闭馆判断、节奏、折返。"""

from __future__ import annotations

import datetime as dt

from travel_guard.rules.hours import apply_hours, validate_hours
from travel_guard.rules.pace import pace_risks
from travel_guard.rules.schedule import schedule_risks
from travel_guard.rules.zigzag import zigzag_risks

# 故宫样例（2026-12-21 实测原文，简化）
GUGONG_RAW = "淡季11月1日至3月31日 周二至周日 08:30-16:30 15:30停止检票，周一全天关闭"
GUGONG_PARSED = {
    "seasons": [{
        "from_month_day": "11-01", "to_month_day": "03-31",
        "open": {f"周{c}": ["08:30-16:30"] for c in "二三四五六日"},   # 周二至周日
        "closed_weekdays": ["周一"], "last_entry": "15:30", "note": None,
    }],
}
GUGONG_HOURS = {"raw_text": GUGONG_RAW, "seasons": GUGONG_PARSED["seasons"],
                "status": {"state": "verified"}}


def test_validate_hours_ok():
    seasons, err = validate_hours(GUGONG_PARSED)
    assert err is None
    assert len(seasons) == 1
    assert seasons[0]["last_entry"] == "15:30"


def test_validate_hours_bad():
    """时间格式不对 -> 整体作废（宁可不核实，不要错误结论）。"""
    bad = {"seasons": [{"from_month_day": "11-01", "to_month_day": "03-31",
                        "open": {"周二": ["8点半开门"]}, "closed_weekdays": []}]}
    seasons, err = validate_hours(bad)
    assert seasons == []
    assert "时段格式" in err


def test_apply_hours_closed_monday():
    """2027-01-18 是周一 -> 闭馆。"""
    r = apply_hours(GUGONG_HOURS, dt.date(2027, 1, 18))
    assert r["judged"] and r["closed"]


def test_apply_hours_open_tuesday_last_entry():
    """2027-01-19 周二：开放，09:30 在时段内，15:31 晚于停止检票。"""
    r = apply_hours(GUGONG_HOURS, dt.date(2027, 1, 19))
    assert r["judged"] and not r["closed"]
    assert r["ranges"] == ["08:30-16:30"]
    assert r["last_entry"] == "15:30"


def test_apply_hours_season_wrap():
    """跨年季节：7 月不在 11-01~03-31 内 -> 找不到匹配季节，judged=False。"""
    r = apply_hours(GUGONG_HOURS, dt.date(2027, 7, 10))
    assert not r["judged"]


def test_apply_hours_unverified_never_judged():
    hours = {**GUGONG_HOURS, "status": {"state": "unverified"}}
    assert not apply_hours(hours, dt.date(2027, 1, 18))["judged"]


def test_schedule_risks_closed_day():
    """周一安排故宫 -> 高风险闭馆（已核实，带原文来源）。"""
    stop = {"stop_id": "s1", "name": "故宫博物院", "start": "09:30"}
    risks = schedule_risks(stop, dt.date(2027, 1, 18), GUGONG_HOURS)
    kinds = [r["kind"] for r in risks]
    assert "closed_day" in kinds
    r = next(r for r in risks if r["kind"] == "closed_day")
    assert r["level"] == "high"
    assert r["status"]["state"] == "verified"
    assert "周一全天关闭" in r["sources"][0]["quoted"]


def test_schedule_risks_last_entry():
    """周二 16:00 到 -> 高风险晚于停止检票。"""
    stop = {"stop_id": "s1", "name": "故宫博物院", "start": "16:00"}
    risks = schedule_risks(stop, dt.date(2027, 1, 19), GUGONG_HOURS)
    kinds = [r["kind"] for r in risks]
    assert "last_entry" in kinds
    assert "closed_day" not in kinds


def test_schedule_risks_outside_hours_low():
    """周二 08:00 到 -> 还没开门，低风险。"""
    stop = {"stop_id": "s1", "name": "故宫博物院", "start": "08:00"}
    risks = schedule_risks(stop, dt.date(2027, 1, 19), GUGONG_HOURS)
    assert any(r["kind"] == "outside_hours" and r["level"] == "low" for r in risks)


def test_schedule_risks_booking():
    """证据卡明确需要预约 + 用户未确认 -> booking_missing。"""
    stop = {"stop_id": "s2", "name": "中国国家博物馆", "start": "09:00"}
    hours = {"raw_text": "09:00-17:00", "seasons": [], "status": {"state": "unverified"},
             "_card": {"booking_required": True, "booking_channel": "官方小程序",
                       "questions_for_user": ["是否已预约？"]}}
    risks = schedule_risks(stop, dt.date(2027, 1, 19), hours)
    assert any(r["kind"] == "booking_missing" for r in risks)


def test_pace_over_packed():
    """5 个景点 -> 过满。"""
    stops = [{"stop_id": f"s{i}", "name": f"景点{i}", "kind": "attraction",
              "start": f"{9 + i}:00", "duration_min": 90} for i in range(1, 6)]
    risks = pace_risks(stops, [], dt.date(2027, 1, 18))
    assert any(r["kind"] == "over_packed" for r in risks)


def test_pace_meal_missing():
    """午间窗口被游览占满且没有用餐 -> meal_missing。"""
    stops = [
        {"stop_id": "s1", "name": "上午馆", "kind": "attraction", "start": "09:00", "duration_min": 240},
        {"stop_id": "s2", "name": "下午馆", "kind": "attraction", "start": "14:00", "duration_min": 180},
    ]
    risks = pace_risks(stops, [], dt.date(2027, 1, 18))
    assert any(r["kind"] == "meal_missing" for r in risks)


def test_pace_transport_tight():
    """间隔 40 分钟 < 路程 60 分钟 -> 高风险衔接不足。"""
    stops = [
        {"stop_id": "s1", "name": "A", "kind": "attraction", "start": "09:00", "duration_min": 60},
        {"stop_id": "s2", "name": "B", "kind": "attraction", "start": "09:40", "duration_min": 60},
    ]
    legs = [{"from_stop_id": "s1", "to_stop_id": "s2", "duration_min": 60, "distance_m": 20000}]
    risks = pace_risks(stops, legs, dt.date(2027, 1, 18))
    tight = [r for r in risks if r["kind"] == "transport_tight"]
    assert tight and tight[0]["level"] == "high"


def test_zigzag_backtrack():
    """东→西→东→西→东 来回穿：绕路系数大于 2.2 -> backtrack。"""
    stops = [
        {"stop_id": "s1", "name": "东", "location": "116.500,39.900"},
        {"stop_id": "s2", "name": "西", "location": "116.300,39.900"},
        {"stop_id": "s3", "name": "东2", "location": "116.480,39.905"},
        {"stop_id": "s4", "name": "西2", "location": "116.320,39.910"},
        {"stop_id": "s5", "name": "东3", "location": "116.500,39.900"},
    ]
    risks = zigzag_risks(stops, dt.date(2027, 1, 18))
    assert any(r["kind"] == "backtrack" for r in risks)


def test_zigzag_normal_route():
    """顺路安排 -> 不报。"""
    stops = [
        {"stop_id": "s1", "name": "西", "location": "116.300,39.900"},
        {"stop_id": "s2", "name": "中西", "location": "116.360,39.900"},
        {"stop_id": "s3", "name": "中东", "location": "116.430,39.905"},
        {"stop_id": "s4", "name": "东", "location": "116.500,39.910"},
    ]
    assert zigzag_risks(stops, dt.date(2027, 1, 18)) == []
