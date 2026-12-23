"""版本平移日期的回归测试（页签改日期 → 整体顺延）。

关键约束：
- 星期由代码重算；
- 预约/天气类结论只平移 date 字段；
- 闭馆/时段类结论依赖星期，必须按新日期用证据卡重算——
  故宫从周一挪到周二后闭馆风险要消失，挪回周一要重新出现。
"""

from __future__ import annotations

import asyncio

from travel_guard.api.routes import _shift_version_dates
from travel_guard.rules import dates as rdates

# 2026-12-28 是周一（运行日 2026-12-23 后的下一个周一），12-29 是周二
D1, D2 = "2026-12-28", "2026-12-29"

# 故宫的营业时间证据卡：全年开放，周一闭馆（结构按 hours.apply_hours 的要求）
PALACE_HOURS = {
    "status": {"state": "verified"},
    "seasons": [{
        "from_month_day": "01-01", "to_month_day": "12-31",
        "closed_weekdays": ["周一"],
        "open": {"周二": ["08:30-16:30"], "周三": ["08:30-16:30"], "周四": ["08:30-16:30"],
                 "周五": ["08:30-16:30"], "周六": ["08:30-16:30"], "周日": ["08:30-16:30"]},
    }],
}


def _itinerary():
    return {"title": "北京", "days": [
        {"date": D1, "weekday": "周一", "stops": [
            {"stop_id": "s1", "name": "故宫博物院", "poi_id": "B001",
             "kind": "attraction", "start": "09:30"}]},
        {"date": D2, "weekday": "周二", "stops": [
            {"stop_id": "s2", "name": "中国国家博物馆", "poi_id": "B002",
             "kind": "attraction", "start": "09:00"}]},
    ]}


class FakeRepo:
    """内存版 repo，只实现平移用到的部分。"""

    def __init__(self, risks):
        self.itinerary = _itinerary()
        self.evidence = {"s1": {"hours": dict(PALACE_HOURS), "booking_required": True}}
        self.risks = list(risks)          # [{found_by, risk, resolved}]
        self.trip_updates = {}

    async def update_version_itinerary(self, vid, it): self.itinerary = it
    async def list_evidence(self, vid): return self.evidence
    async def list_risks(self, vid):
        return [{"found_by": r["found_by"], "risk": r["risk"], "resolved": 0} for r in self.risks]
    async def save_risks(self, vid, found_by, group):
        self.risks = [r for r in self.risks if r["found_by"] != found_by]
        self.risks += [{"found_by": found_by, "risk": r, "resolved": 0} for r in group]
    async def delete_risks_by_kinds(self, vid, kinds):
        self.risks = [r for r in self.risks if r["risk"].get("kind") not in kinds]
    async def update_trip(self, trip_id, **fields): self.trip_updates.update(fields)


def _seed_risks():
    return [
        {"found_by": "checker", "resolved": 0, "risk": {
            "level": "high", "kind": "closed_day", "date": D1, "stop_ids": ["s1"],
            "title": "故宫博物院当天闭馆", "detail": "周一全天关闭"}},
        {"found_by": "checker", "resolved": 0, "risk": {
            "level": "high", "kind": "booking_missing", "date": D1, "stop_ids": ["s1"],
            "title": "故宫博物院需要预约，尚未确认", "detail": "微信小程序"}},
        {"found_by": "checker", "resolved": 0, "risk": {
            "level": "low", "kind": "weather", "date": D2, "stop_ids": [],
            "title": "天气暂不可查", "detail": ""}},
    ]


def _kinds(repo):
    return sorted(r["risk"]["kind"] for r in repo.risks)


def test_shift_to_tuesday_clears_closed_day():
    """故宫平移到周二：闭馆风险消失，预约/天气只平移日期，行程起止跟着更新。"""
    repo = FakeRepo(_seed_risks())
    version = {"id": "v1", "trip_id": "t1", "itinerary": repo.itinerary}
    out = asyncio.run(_shift_version_dates(repo, version, D2))

    assert out["date_start"] == D2 and out["date_end"] == "2026-12-30"
    assert repo.itinerary["days"][0]["weekday"] == "周二"
    assert repo.itinerary["days"][1]["weekday"] == "周三"
    assert _kinds(repo) == ["booking_missing", "weather"]   # closed_day 消失
    by_kind = {r["risk"]["kind"]: r["risk"] for r in repo.risks}
    assert by_kind["booking_missing"]["date"] == D2          # 风险日期同步平移
    assert by_kind["weather"]["date"] == "2026-12-30"
    assert repo.trip_updates["start_date"] == D2             # 行程起止跟随
    assert repo.trip_updates["end_date"] == "2026-12-30"


def test_shift_back_to_monday_restores_closed_day():
    """再挪回周一：闭馆风险按新日期重新出现（来源 rule）。"""
    repo = FakeRepo([])
    version = {"id": "v1", "trip_id": "t1", "itinerary": _itinerary()}
    asyncio.run(_shift_version_dates(repo, version, D1))
    assert _kinds(repo) == ["closed_day"]
    risk = repo.risks[0]["risk"]
    assert risk["date"] == D1
    assert repo.risks[0]["found_by"] == "rule"


def test_shift_to_next_week_monday_recomputes():
    """跨周边界：12-28 后再挪到下周一（2027-01-04），闭馆风险日期跟随。"""
    repo = FakeRepo(_seed_risks())
    version = {"id": "v1", "trip_id": "t1", "itinerary": _itinerary()}
    out = asyncio.run(_shift_version_dates(repo, version, "2027-01-04"))
    assert rdates.weekday_str(rdates.parse_iso(out["date_start"])) == "周一"
    assert _kinds(repo) == ["booking_missing", "closed_day", "weather"]
    by_kind = {r["risk"]["kind"]: r["risk"] for r in repo.risks}
    assert by_kind["closed_day"]["date"] == "2027-01-04"


def test_shift_with_end_extends_days():
    """给了返程日期且更长：补空白天，行程起止跟随，备注说明待安排。

    原 2 天（12-28、12-29），改到 12-28 ~ 12-31 共 4 天，补 12-30、12-31 两个空白天。
    """
    repo = FakeRepo([])
    version = {"id": "v1", "trip_id": "t1", "itinerary": _itinerary()}
    out = asyncio.run(_shift_version_dates(repo, version, D1, "2026-12-31"))
    days = repo.itinerary["days"]
    assert len(days) == 4
    assert out["date_end"] == "2026-12-31"
    assert days[2]["date"] == "2026-12-30" and days[2]["stops"] == []
    assert days[2]["weekday"] == "周三"
    assert days[3]["date"] == "2026-12-31" and days[3]["weekday"] == "周四"
    assert repo.trip_updates["end_date"] == "2026-12-31"
    assert any("待安排" in n for n in repo.itinerary.get("notes", []))


def test_shift_with_end_shrinks_days():
    """给了返程日期且更短：移出的地点记入备注，只挂在移出地点/日期上的风险清掉。

    原 2 天，改到 12-28 ~ 12-28 共 1 天，第二天（含国博和其预约结论）移出。
    """
    risks = _seed_risks() + [
        {"found_by": "checker", "resolved": 0, "risk": {
            "level": "high", "kind": "booking_missing", "date": D2, "stop_ids": ["s2"],
            "title": "国家博物馆需要预约", "detail": ""}}]
    repo = FakeRepo(risks)
    version = {"id": "v1", "trip_id": "t1", "itinerary": _itinerary()}
    out = asyncio.run(_shift_version_dates(repo, version, D1, D1))
    days = repo.itinerary["days"]
    assert len(days) == 1                                # 只剩第一天
    assert out["date_end"] == D1
    notes = "；".join(repo.itinerary.get("notes", []))
    assert "中国国家博物馆" in notes                      # 移出地点有交代，不悄悄丢
    kinds = {r["risk"]["kind"]: r["risk"] for r in repo.risks}
    assert "weather" not in kinds                        # 第二天的天气结论已不在行程内
    assert kinds["booking_missing"]["stop_ids"] == ["s1"]  # 只剩第一天的预约结论


def test_shift_with_reversed_dates_swaps():
    """出发/返程选反了自动对调。"""
    repo = FakeRepo([])
    version = {"id": "v1", "trip_id": "t1", "itinerary": _itinerary()}
    out = asyncio.run(_shift_version_dates(repo, version, D2, D1))
    assert out["date_start"] == D1 and out["date_end"] == D2
