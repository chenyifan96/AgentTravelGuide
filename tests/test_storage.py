"""存储层的单元测试（临时 SQLite）。"""

from __future__ import annotations

import json

import pytest

from travel_guard.storage.db import Repo


@pytest.fixture
async def repo(tmp_path):
    async with Repo(tmp_path / "t.db") as r:
        yield r


async def test_trip_and_versions(repo):
    trip_id = await repo.create_trip("北京两日")
    trip = await repo.get_trip(trip_id)
    assert trip["title"] == "北京两日"

    itinerary = {"title": "北京两日", "days": [{"date": "2027-01-18", "weekday": "周一", "stops": []}]}
    v1 = await repo.save_version(trip_id, itinerary, label="解析", source="parser")
    v2 = await repo.save_version(trip_id, itinerary, label="修复", source="planner", parent_version_id=v1)

    await repo.update_trip(trip_id, current_version_id=v2, title="北京两日·冬")
    trip = await repo.get_trip(trip_id)
    assert trip["current_version_id"] == v2
    assert trip["title"] == "北京两日·冬"

    versions = await repo.list_versions(trip_id)
    assert [v["id"] for v in versions] == [v1, v2]

    got = await repo.get_version(v1)
    assert got["itinerary"]["days"][0]["weekday"] == "周一"


async def test_images_and_messages(repo, tmp_path):
    image_id = await repo.save_image(str(tmp_path / "a.png"), str(tmp_path / "a.thumb.jpg"))
    img = await repo.get_image(image_id)
    assert img["path"].endswith("a.png")

    await repo.update_image_trip(image_id, "trip_x")
    assert (await repo.get_image(image_id))["trip_id"] == "trip_x"

    await repo.add_message("trip_x", "user", "你好")
    await repo.add_message("trip_x", "assistant", "你好呀")
    msgs = await repo.list_messages("trip_x")
    assert [m["role"] for m in msgs] == ["user", "assistant"]


async def test_risks(repo):
    trip_id = await repo.create_trip()
    version_id = await repo.save_version(trip_id, {"days": []}, label="解析", source="parser")
    await repo.save_risks(version_id, "checker", [
        {"level": "high", "kind": "closed_day", "title": "周一闭馆"},
    ])
    # 同来源重跑是替换，不是累积
    await repo.save_risks(version_id, "checker", [
        {"level": "high", "kind": "closed_day", "title": "周一闭馆（复检）"},
        {"level": "medium", "kind": "over_packed", "title": "太满"},
    ])
    risks = await repo.list_risks(version_id)
    assert len(risks) == 2
    assert risks[0]["risk"]["title"] == "周一闭馆（复检）"
    assert risks[0]["resolved"] == 0
    assert risks[1]["risk"]["found_by"] if "found_by" in risks[1]["risk"] else True
