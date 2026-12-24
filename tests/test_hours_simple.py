"""rules/hours.parse_simple_daily：纯每日时段的确定性解析。"""

import datetime as dt

from travel_guard.rules.hours import apply_hours, parse_simple_daily


def test_simple_range_becomes_daily_verified():
    h = parse_simple_daily("08:00-17:00")
    assert h["status"]["state"] == "verified"
    season = h["seasons"][0]
    assert season["from_month_day"] == "01-01" and season["to_month_day"] == "12-31"
    assert season["open"]["周一"] == ["08:00-17:00"]
    assert len(season["open"]) == 7                    # 一周七天都开放
    assert h["raw_text"] == "08:00-17:00"


def test_midnight_end_and_multi_ranges():
    h = parse_simple_daily("00:00-24:00")
    assert h["status"]["state"] == "verified"
    assert h["seasons"][0]["open"]["周六"] == ["00:00-24:00"]

    h2 = parse_simple_daily("09:00-12:00,13:30-17:00")
    assert h2["seasons"][0]["open"]["周二"] == ["09:00-12:00", "13:30-17:00"]


def test_all_day_keyword():
    h = parse_simple_daily("全天开放")
    assert h["seasons"][0]["open"]["周日"] == ["00:00-24:00"]


def test_structural_text_returns_none():
    """含星期/闭馆/季节结构词的原文返回 None，交给主解析。"""
    for text in ("周一闭馆，周二至周日 08:30-16:30",
                 "11月1日至3月31日 08:30-16:30",
                 "法定节假日除外 09:00-17:00",
                 "每周一 09:00-17:00"):
        assert parse_simple_daily(text) is None, text


def test_apply_hours_monday_open():
    """升级后的结构在周一判定为开放（此前简单文本无法解析，周一状态未知）。"""
    h = parse_simple_daily("08:00-17:00")
    monday = dt.date(2027, 1, 4)                       # 周一
    applied = apply_hours(h, monday)
    assert applied["judged"] is True
    assert applied["closed"] is False
    assert applied["ranges"] == ["08:00-17:00"]


def test_garbage_returns_none():
    assert parse_simple_daily("") is None
    assert parse_simple_daily("步行2.0公里") is None
    assert parse_simple_daily("08:00") is None
