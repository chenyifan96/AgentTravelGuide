"""存储层的单元测试（真连 PostgreSQL，用 conftest 的 db 夹具；无库时自动跳过）。

pytest.importorskip 放在模块级：psycopg 没装时整个文件跳过。
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg")

pytestmark = pytest.mark.db


async def _new_trip(db, title: str = "我的行程") -> str:
    """004 起行程必有归属：测试统一用夹具准备好的默认账号建行程。"""
    return await db.create_trip(title, db.default_user_id)


async def test_trip_and_versions(db):
    trip_id = await _new_trip(db, "北京两日")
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
    trip_id = await _new_trip(db)
    other = await _new_trip(db)
    image_id = await db.save_image(b"png-bytes", "image/png", b"jpg-bytes", trip_id=trip_id,
                                   user_id=db.default_user_id)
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
    trip_id = await _new_trip(db)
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
    trip_id = await _new_trip(db)
    itinerary = {"days": [{"date": "2027-01-18", "stops": [
        {"stop_id": "s1", "name": "故宫", "meta": {"tags": ["世界遗产"], "rating": 4.8}}]}]}
    vid = await db.save_version(trip_id, itinerary, label="解析", source="parser")
    got = await db.get_version(vid)
    assert got["itinerary"]["days"][0]["stops"][0]["meta"]["rating"] == 4.8

    uid = db.default_user_id          # 004 起画像的外键指向 users，必须用真实账号
    await db.save_profile(uid, {"party": {"value": "带父母", "status": "tentative"}})
    await db.save_profile(uid, {"pace": {"value": "慢", "status": "confirmed"}})
    profile = await db.get_profile(uid)
    assert "party" not in profile                     # 覆盖式保存：以最后一次为准
    assert profile["pace"]["value"] == "慢"


async def test_cascade_delete(db):
    """删除行程：版本、风险、对话、待办由外键级联删除。"""
    trip_id = await _new_trip(db)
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
    trip_id = await _new_trip(db)
    key = "B000A8UIN8:booking"
    await db.set_todo_done(trip_id, key, True)
    assert key in await db.todo_done_keys(trip_id)
    await db.set_todo_done(trip_id, key, False)
    assert key not in await db.todo_done_keys(trip_id)


# ---------------------------------------------------------------- 记忆体系（005）
async def _replay_005_data_migration(db):
    """重放 005 的数据迁移段（文件里 data-migration 标记之后的语句）。"""
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1]
           / "src/travel_guard/storage/migrations/005_memory.sql")
    data_part = (sql.read_text(encoding="utf-8")
                 .split("-- ==== data-migration", 1)[1].split("====", 1)[1])
    async with db._pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(data_part)


async def test_migration_005_data_migration(db):
    """005 数据迁移：平面画像→嵌套、preferences→已停用笔记、复盘进度回填，且可重放。"""
    from psycopg.types.json import Jsonb
    uid = db.default_user_id
    trip_id = await _new_trip(db, "旧行程")
    async with db._pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO messages (id, trip_id, role, content, created_at)"
            " VALUES ('m1', %s, 'user', 'a', now()), ('m2', %s, 'user', 'b', now()),"
            " ('m3', %s, 'assistant', 'c', now())", (trip_id, trip_id, trip_id))
        await cur.execute("UPDATE trips SET reviewed_turns = 0 WHERE id = %s", (trip_id,))
        await cur.execute(
            "INSERT INTO profiles (user_id, data, updated_at) VALUES (%s, %s, now())"
            " ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data, updated_at = now()",
            (uid, Jsonb({"party": "情侣", "home_city": "",
                         "preferences": ["经典景点", "经典景点", "想去都江堰"]})))

    await _replay_005_data_migration(db)

    profile = await db.get_profile(uid)
    assert profile["party"] == {"value": "情侣", "status": "tentative", "trip_ids": []}
    assert "home_city" not in profile and "preferences" not in profile   # 空值和数组不进画像
    notes = await db.list_notes(uid)
    archived = sorted(n["text"] for n in notes if n["status"] == "archived")
    assert archived == ["想去都江堰", "经典景点"]          # 完全重复的只留一条
    assert all(n["id"].startswith("mn_") for n in notes)
    row = await db._one("SELECT reviewed_turns FROM trips WHERE id = %s", (trip_id,))
    assert row["reviewed_turns"] == 2                     # 只数用户消息

    await _replay_005_data_migration(db)                  # 幂等：重放结果不变
    assert await db.get_profile(uid) == profile
    assert len(await db.list_notes(uid)) == len(notes)


async def test_destination_written_on_save_version(db):
    uid = db.default_user_id
    trip_id = await _new_trip(db, "成都")
    it = {"days": [{"stops": [{"city": "成都", "kind": "attraction", "name": "熊猫基地"},
                              {"city": "成都", "kind": "meal", "name": "火锅"}]}]}
    await db.save_version(trip_id, it, "解析", "parser")
    assert (await db.get_trip(trip_id))["destination"] == "成都"
    rows = await db.recent_trips_for_memory(uid)
    assert rows[0]["destination"] == "成都"
    assert rows[0]["visited"] == ["熊猫基地"]             # 只算景点
    # 没有当前版本的行程不出现
    await _new_trip(db, "空行程")
    assert len(await db.recent_trips_for_memory(uid)) == 1


async def test_trips_left_unreviewed(db):
    uid = db.default_user_id
    trip_id = await _new_trip(db)
    await db.add_message(trip_id, "user", "你好")
    # 消息是刚写的：不算离开
    assert await db.trips_left_unreviewed(uid, idle_minutes=30) == []


async def test_lock_user_transaction(db):
    uid = db.default_user_id
    async with db.lock_user(uid) as tx:
        await tx.save_profile(uid, {"party": {"value": "情侣", "status": "confirmed", "trip_ids": []}})
        profile = await tx.get_profile(uid)
        assert profile["party"]["status"] == "confirmed"
        note_id = await tx.insert_note(uid, "preference", "不吃辣", "trip", source_trip_id=None,
                                       trip_ids=[])
        await tx.update_note(note_id, status="long", evidence_count=2)
    notes = await db.list_notes(uid)
    assert [(n["text"], n["status"], n["evidence_count"]) for n in notes] == [("不吃辣", "long", 2)]


async def test_delete_trip_cleans_note_trip_ids(db):
    uid = db.default_user_id
    t1, t2 = await _new_trip(db), await _new_trip(db)
    async with db.lock_user(uid) as tx:
        note_id = await tx.insert_note(uid, "preference", "不吃辣", "trip", source_trip_id=t1,
                                       trip_ids=[t1, t2])
    await db.delete_trip(t2)
    notes = await db.list_notes(uid)
    assert notes[0]["trip_ids"] == [t1]                   # 清理后只剩一个行程，不会再“升级”
