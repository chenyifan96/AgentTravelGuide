"""规则引擎的单元测试：日期星期、天气可查判定。"""

from __future__ import annotations

import datetime as dt

from travel_guard.rules import dates as rdates
from travel_guard.rules.weather import weather_status


def test_weekday_str():
    assert rdates.weekday_str(dt.date(2026, 12, 22)) == "周二"
    assert rdates.weekday_str(dt.date(2027, 1, 18)) == "周一"


def test_describe():
    assert rdates.describe(dt.date(2027, 1, 18)) == "2027-01-18（周一）"


def test_parse_iso():
    assert rdates.parse_iso("2027-01-18") == dt.date(2027, 1, 18)
    assert rdates.parse_iso("2027/1/18") == dt.date(2027, 1, 18)
    assert rdates.parse_iso("1月18日") is None
    assert rdates.parse_iso("") is None
    assert rdates.parse_iso("2027-13-01") is None


def test_parse_time_text():
    assert rdates.parse_time_text("09:30") == dt.time(9, 30)
    assert rdates.parse_time_text("9点30") == dt.time(9, 30)
    assert rdates.parse_time_text("下午") is None


def test_next_weekday():
    # 2026-12-22 是周二
    today = dt.date(2026, 12, 22)
    assert rdates.next_weekday(today, 0) == dt.date(2026, 12, 28)   # 下一个周一
    assert rdates.next_weekday(dt.date(2026, 12, 28), 0) == dt.date(2027, 1, 4)  # 当天是周一取下周


def test_weather_status_covered():
    dates = [dt.date(2026, 12, 22) + dt.timedelta(days=i) for i in range(4)]
    s = weather_status(dates, dt.date(2026, 12, 23))
    assert s.state == "verified"


def test_weather_status_beyond_range():
    """超出 4 天：如实标暂不可查，并给出能查的日期（代码设计方案第 12 节）。"""
    dates = [dt.date(2026, 12, 22) + dt.timedelta(days=i) for i in range(4)]  # 到 12-25
    s = weather_status(dates, dt.date(2027, 1, 15))
    assert s.state == "unavailable_now"
    assert "2026-12-25" in (s.reason or "")
    # 1 月 15 日出发 → 1 月 12 日起能查到
    assert s.available_from == dt.date(2027, 1, 12)


def test_weather_status_before_range():
    dates = [dt.date(2026, 12, 22) + dt.timedelta(days=i) for i in range(4)]
    s = weather_status(dates, dt.date(2026, 12, 20))
    assert s.state == "unverified"
