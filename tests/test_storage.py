"""存储层的单元测试（真连 PostgreSQL，用 conftest 的 db 夹具；无库时自动跳过）。

pytest.importorskip 放在模块级：psycopg 没装时整个文件跳过。
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg")

pytestmark = pytest.mark.db


async def test_trip_and_versions(db):
    trip_id = await db.create_trip("北京两日")
    trip = await db.get_trip(trip_id)
    assert trip["title"] == "北京两日"

    itinerary = {"title": "北京两日", "days": [{"date": "2027-01-18", "weekday": "周一", "stops": []}]}
    v1 = await db.save_version(trip_id, itinerary, label="解析", source="parser")
    v2 = await db.save_version(trip_id, itinerary, label="修复", source="planner", parent_version_id=v1)

    await db.update_trip(trip_id, current_version_id=v2, title="北京两日·冬")
    trip = await db.get_trip(trip_id)
    assert trip["current_version_id"] == v2
    assert trip["title"] == "北京两日·冬"

    versions = await db.list_versions(trip_id)
    assert [v["id"] for v in versions] == [v1, v2]

    got = await db.get_version(v1)
    assert got["itinerary"]["days"][0]["weekday"] == "周一"


async def test_images_and_messages(db):
    trip_id = await db.create_trip()
    other = await db.create_trip()
    image_id = await db.save_image(b"png-bytes", "image/png", b"jpg-bytes", trip_id=trip_id)
    img = await db.get_image(image_id)
    assert img["content"] == b"png-bytes"
    assert img["mime"] == "image/png"
    assert img["trip_id"] == trip_id

    await db.update_image_trip(image_id, other)
    assert (await db.get_image(image_id))["trip_id"] == other

    await db.add_message(trip_id, "user", "你好")
    await db.add_message(trip_id, "assistant", "你好呀")
    msgs = await db.list_messages(trip_id)
    assert [m["role"] for m in msgs] == ["user", "assistant"]


async def test_risks(db):
    trip_id = await db.create_trip()
    version_id = await db.save_version(trip_id, {"days": []}, label="解析", source="parser")
    await db.save_risks(version_id, "checker", [
        {"level": "high", "kind": "closed_day", "title": "周一闭馆"},
    ])
    # 同来源重跑是替换，不是累积
    await db.save_risks(version_id, "checker", [
        {"level": "high", "kind": "closed_day", "title": "周一闭馆（复检）"},
        {"level": "medium", "kind": "over_packed", "title": "太满"},
    ])
    risks = await db.list_risks(version_id)
    assert len(risks) == 2
    assert risks[0]["risk"]["title"] == "周一闭馆（复检）"
    assert risks[0]["resolved"] is False
    assert risks[0]["found_by"] == "checker"


async def test_jsonb_roundtrip_and_upsert(db):
    """JSONB 往返：嵌套结构原样存取。画像按键 upsert。"""
    trip_id = await db.create_trip()
    itinerary = {"days": [{"date": "2027-01-18", "stops": [
        {"stop_id": "s1", "name": "故宫", "meta": {"tags": ["世界遗产"], "rating": 4.8}}]}]}
    vid = await db.save_version(trip_id, itinerary, label="解析", source="parser")
    got = await db.get_version(vid)
    assert got["itinerary"]["days"][0]["stops"][0]["meta"]["rating"] == 4.8

    await db.save_profile("local", {"party": {"value": "带父母", "status": "tentative"}})
    await db.save_profile("local", {"pace": {"value": "慢", "status": "confirmed"}})
    profile = await db.get_profile("local")
    assert "party" not in profile                     # 覆盖式保存：以最后一次为准
    assert profile["pace"]["value"] == "慢"


async def test_cascade_delete(db):
    """删除行程：版本、风险、对话、待办由外键级联删除。"""
    trip_id = await db.create_trip()
    vid = await db.save_version(trip_id, {"days": []}, label="解析", source="parser")
    await db.save_risks(vid, "checker", [{"level": "high", "kind": "closed_day", "title": "闭馆"}])
    await db.add_message(trip_id, "user", "你好")
    await db.set_todo_done(trip_id, "B000A8UIN8:booking", True)

    await db.delete_trip(trip_id)

    assert await db.get_trip(trip_id) is None
    assert await db.get_version(vid) is None
    assert await db.list_risks(vid) == []
    assert await db.list_messages(trip_id) == []
    assert await db.todo_done_keys(trip_id) == set()


async def test_todo_done_toggle(db):
    trip_id = await db.create_trip()
    key = "B000A8UIN8:booking"
    await db.set_todo_done(trip_id, key, True)
    assert key in await db.todo_done_keys(trip_id)
    await db.set_todo_done(trip_id, key, False)
    assert key not in await db.todo_done_keys(trip_id)
