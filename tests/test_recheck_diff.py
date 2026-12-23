"""行前复检差异对比的单元测试：只报变化，无变化时安静。"""

from __future__ import annotations

from travel_guard.scheduler.recheck import diff_risks, diff_weather


def _w(date, dw, hi, lo):
    return {"date": date, "dayweather": dw, "daytemp": hi, "nighttemp": lo}


def test_weather_change_detected():
    old = {"2026-12-24": _w("2026-12-24", "晴", "4", "-8")}
    new = {"2026-12-24": _w("2026-12-24", "小雨", "4", "-8")}
    changes = diff_weather(old, new)
    assert len(changes) == 1
    assert "晴" in changes[0] and "小雨" in changes[0]


def test_weather_unchanged_is_quiet():
    old = {"2026-12-24": _w("2026-12-24", "晴", "4", "-8")}
    new = {"2026-12-24": _w("2026-12-24", "晴", "4", "-8")}
    assert diff_weather(old, new) == []


def test_risks_added_and_removed():
    old = [
        {"kind": "closed_day", "date": "2027-01-18", "level": "high", "title": "故宫周一闭馆"},
        {"kind": "booking_missing", "date": "2027-01-19", "level": "high", "title": "国博需预约"},
    ]
    new = [
        # 闭馆风险已消除（修掉了），国博预约仍在，新增过满
        {"kind": "booking_missing", "date": "2027-01-19", "level": "high", "title": "国博需预约"},
        {"kind": "over_packed", "date": "2027-01-19", "level": "medium", "title": "Day2 过满"},
    ]
    added, removed = diff_risks(old, new)
    assert [r["kind"] for r in added] == ["over_packed"]
    assert [r["kind"] for r in removed] == ["closed_day"]


def test_risks_identical_is_quiet():
    risks = [{"kind": "closed_day", "date": "2027-01-18", "level": "high", "title": "闭馆"}]
    added, removed = diff_risks(risks, [dict(r) for r in risks])
    assert added == [] and removed == []
