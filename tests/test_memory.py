"""长期记忆合并规则的单元测试（真连库，模型不参与——ops 是手工构造的候选）。

覆盖设计方案 12.1：画像合并、笔记合并、敏感过滤、编号校验、复盘不计数。
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg")
pytestmark = pytest.mark.db

from travel_guard.memory.long_term import apply_memory, drop_sensitive  # noqa: E402


async def _trip(db) -> str:
    return await db.create_trip("测试行程", db.default_user_id)


async def _apply(db, trip_id, facts=(), notes=(), labels=None, count_evidence=True,
                 promote_adds=False):
    return await apply_memory(db, db.default_user_id, trip_id,
                              {"facts": list(facts), "notes": list(notes)},
                              labels or {}, count_evidence=count_evidence,
                              promote_adds=promote_adds)


async def _field_note(db, field):
    notes = await db.list_notes(db.default_user_id)
    return next(n for n in notes if n.get("field") == field and n["status"] == "trip")


# ---------------------------------------------------------------- 画像
async def test_fact_habitual_becomes_confirmed(db):
    trip_id = await _trip(db)
    await _apply(db, trip_id, facts=[{"field": "party", "text": "带父母", "scope": "habitual"}])
    profile = await db.get_profile(db.default_user_id)
    assert profile["party"]["status"] == "confirmed"
    assert profile["party"]["value"] == "带父母"


async def test_fact_unclear_first_time_is_tentative_with_trip_note(db):
    trip_id = await _trip(db)
    await _apply(db, trip_id, facts=[{"field": "party", "text": "带父母", "scope": ""}])
    profile = await db.get_profile(db.default_user_id)
    assert profile["party"] == {"value": "带父母", "status": "tentative", "trip_ids": [trip_id]}
    note = await _field_note(db, "party")
    assert note["text"] == "同行人：带父母" and note["status"] == "trip"


async def test_fact_second_trip_promotes_to_confirmed(db):
    t1, t2 = await _trip(db), await _trip(db)
    await _apply(db, t1, facts=[{"field": "diet", "text": "不吃辣", "scope": ""}])
    await _apply(db, t2, facts=[{"field": "diet", "text": "不吃辣", "scope": ""}])
    profile = await db.get_profile(db.default_user_id)
    assert profile["diet"]["status"] == "confirmed"
    assert sorted(profile["diet"]["trip_ids"]) == sorted([t1, t2])


async def test_fact_same_trip_repeat_keeps_status(db):
    t1 = await _trip(db)
    await _apply(db, t1, facts=[{"field": "diet", "text": "不吃辣", "scope": ""}])
    await _apply(db, t1, facts=[{"field": "diet", "text": "不吃辣", "scope": ""}])
    profile = await db.get_profile(db.default_user_id)
    assert profile["diet"]["status"] == "tentative"        # 同一个行程不算第二次
    assert profile["diet"]["trip_ids"] == [t1]


async def test_fact_conflict_waits_for_second_trip_then_replaces(db):
    t1, t2 = await _trip(db), await _trip(db)
    uid = db.default_user_id
    await db.save_profile(uid, {"party": {"value": "带父母", "status": "confirmed",
                                          "trip_ids": ["trip_old"]}})
    # 行程 A 说“和朋友”：画像不动，只记本次说法
    await _apply(db, t1, facts=[{"field": "party", "text": "和朋友", "scope": ""}])
    profile = await db.get_profile(uid)
    assert profile["party"]["value"] == "带父母"
    # 行程 B 再说“和朋友”：画像换成新值并转确定
    await _apply(db, t2, facts=[{"field": "party", "text": "和朋友", "scope": ""}])
    profile = await db.get_profile(uid)
    assert profile["party"]["value"] == "和朋友"
    assert profile["party"]["status"] == "confirmed"
    assert sorted(profile["party"]["trip_ids"]) == sorted([t1, t2])


async def test_fact_trip_scope_never_enters_profile(db):
    trip_id = await _trip(db)
    await _apply(db, trip_id, facts=[{"field": "party", "text": "带父母", "scope": "trip"}])
    profile = await db.get_profile(db.default_user_id)
    assert not profile                                     # 画像为空
    note = await _field_note(db, "party")
    assert note["status"] == "trip"


async def test_fact_same_trip_change_overwrites(db):
    trip_id = await _trip(db)
    await _apply(db, trip_id, facts=[{"field": "party", "text": "带父母", "scope": "trip"}])
    await _apply(db, trip_id, facts=[{"field": "party", "text": "和朋友", "scope": "trip"}])
    notes = [n for n in await db.list_notes(db.default_user_id) if n.get("field") == "party"]
    assert len(notes) == 1 and notes[0]["text"] == "同行人：和朋友"


async def test_empty_ops_write_nothing(db):
    trip_id = await _trip(db)
    result = await _apply(db, trip_id, facts=[], notes=[])
    assert result == {}
    assert await db.get_profile(db.default_user_id) is None
    assert await db.list_notes(db.default_user_id) == []


# ---------------------------------------------------------------- 偏好笔记
async def test_note_add_then_reinforce_promotes_to_long(db):
    t1, t2 = await _trip(db), await _trip(db)
    uid = db.default_user_id
    await _apply(db, t1, notes=[{"op": "add", "kind": "preference", "text": "博物馆尽量排在上午"}])
    notes = await db.list_notes(uid)
    assert notes[0]["status"] == "trip" and notes[0]["evidence_count"] == 1
    # 第二个行程再次出现（模型给编号）
    await _apply(db, t2, notes=[{"op": "reinforce", "ref": "N1"}],
                 labels={"N1": notes[0]["id"]})
    notes = await db.list_notes(uid)
    assert notes[0]["status"] == "long"
    assert notes[0]["evidence_count"] == 2 and sorted(notes[0]["trip_ids"]) == sorted([t1, t2])


async def test_note_normalized_same_text_counts_as_reinforce(db):
    t1, t2 = await _trip(db), await _trip(db)
    uid = db.default_user_id
    await _apply(db, t1, notes=[{"op": "add", "kind": "preference", "text": "博物馆，尽量排在上午"}])
    # 第二次写法差了个逗号：归一后视为同一条，不新增
    await _apply(db, t2, notes=[{"op": "add", "kind": "preference", "text": "博物馆尽量排在上午"}])
    notes = await db.list_notes(uid)
    assert len(notes) == 1 and notes[0]["status"] == "long" and notes[0]["evidence_count"] == 2


async def test_note_rejected_text_is_never_added(db):
    uid = db.default_user_id
    t1, t2 = await _trip(db), await _trip(db)
    await _apply(db, t1, notes=[{"op": "add", "kind": "preference", "text": "不怕爬山"}])
    note = (await db.list_notes(uid))[0]
    await _apply(db, t2, notes=[{"op": "reject", "ref": "N1"}], labels={"N1": note["id"]})
    await _apply(db, t2, notes=[{"op": "add", "kind": "preference", "text": "不怕爬山"}])
    notes = await db.list_notes(uid)
    assert [n["status"] for n in notes] == ["rejected"]    # 拒绝之后不再自动加入


async def test_note_explicit_remember_is_long_immediately(db):
    trip_id = await _trip(db)
    await _apply(db, trip_id, notes=[{"op": "add", "kind": "preference",
                                      "text": "以后都用简体中文回答", "long": True}])
    note = (await db.list_notes(db.default_user_id))[0]
    assert note["status"] == "long"


async def test_note_retire_archives_with_superseded_by(db):
    uid = db.default_user_id
    t1 = await _trip(db)
    await _apply(db, t1, notes=[{"op": "add", "kind": "preference", "text": "不怕爬山"}])
    old = (await db.list_notes(uid))[0]
    await _apply(db, t1, notes=[{"op": "retire", "ref": "N1"},
                                {"op": "add", "kind": "preference", "text": "现在很喜欢爬山"}],
                 labels={"N1": old["id"]})
    notes = {n["text"]: n for n in await db.list_notes(uid)}
    assert notes["不怕爬山"]["status"] == "archived"
    assert notes["不怕爬山"]["superseded_by"] == notes["现在很喜欢爬山"]["id"]


async def test_note_unknown_ref_is_ignored(db):
    trip_id = await _trip(db)
    result = await _apply(db, trip_id, notes=[{"op": "reinforce", "ref": "N99"}],
                          labels={"N99": "mn_does_not_exist"})
    # 编号对不上：忽略，不算失败（没有其他内容时整体什么都没写）
    assert result == {}


# ---------------------------------------------------------------- 敏感信息与复盘
def test_drop_sensitive_filters_all_three_kinds():
    ops = {"facts": [{"field": "home_city", "text": "我从 13812345678 这个号出发"}],
           "notes": [{"op": "add", "kind": "preference", "text": "身份证 11010119900307867X 存一下"},
                     {"op": "add", "kind": "preference", "text": "卡号 6222020200112233456 别丢"},
                     {"op": "add", "kind": "preference", "text": "博物馆尽量排在上午"}]}
    cleaned = drop_sensitive(ops)
    assert cleaned["facts"] == []
    assert [n["text"] for n in cleaned["notes"]] == ["博物馆尽量排在上午"]


async def test_apply_memory_drops_sensitive(db):
    trip_id = await _trip(db)
    result = await _apply(db, trip_id,
                          facts=[{"field": "home_city", "text": "我的卡号 6222020200112233456"}])
    assert result == {}
    assert await db.get_profile(db.default_user_id) is None


async def test_review_does_not_count_but_still_promotes(db):
    t1, t2 = await _trip(db), await _trip(db)
    uid = db.default_user_id
    await _apply(db, t1, notes=[{"op": "add", "kind": "preference", "text": "一天不跨两个区"}])
    note = (await db.list_notes(uid))[0]
    # 复盘（count_evidence=False）：补来源行程、不加出现次数；凑满两个行程照样转长期
    await _apply(db, t2, notes=[{"op": "reinforce", "ref": "N1"}],
                 labels={"N1": note["id"]}, count_evidence=False)
    note = (await db.list_notes(uid))[0]
    assert note["status"] == "long"
    assert note["evidence_count"] == 1
    assert sorted(note["trip_ids"]) == sorted([t1, t2])


# ---------------------------------------------------------------- 装配与会话记忆
from travel_guard.memory.context import (  # noqa: E402
    SessionMemory, build_memory_blocks, profile_for_agents,
)
from travel_guard.memory.review import is_checkpoint  # noqa: E402


def test_profile_for_agents_trip_overrides_profile():
    mem = {"profile": {"party": {"value": "带父母", "status": "confirmed", "trip_ids": []},
                       "pace": {"value": "慢", "status": "tentative", "trip_ids": []}},
           "notes": [{"id": "mn1", "status": "trip", "field": "party",
                      "text": "同行人：情侣", "trip_ids": ["trip_a"], "evidence_count": 1},
                     {"id": "mn2", "status": "long", "field": None,
                      "text": "博物馆尽量排在上午", "trip_ids": ["trip_x", "trip_y"],
                      "evidence_count": 3}],
           "trips": []}
    # 本次行程（trip_a）的说法优先于确定画像
    assert profile_for_agents(mem, "trip_a")["party"] == "情侣"
    # 其他行程用确定画像；暂定的也兜底
    assert profile_for_agents(mem, "trip_b")["party"] == "带父母"
    assert profile_for_agents(mem, "trip_b")["pace"] == "慢"
    prefs = profile_for_agents(mem, "trip_a")["preferences"]
    assert prefs == ["博物馆尽量排在上午", "同行人：情侣"]     # 长期在前、本次在后


def test_memory_blocks_render_and_caps():
    mem = {"profile": {"party": {"value": "带父母", "status": "confirmed", "trip_ids": []},
                       "home_city": {"value": "上海", "status": "tentative", "trip_ids": []}},
           "notes": [{"id": "mn1", "status": "long", "field": None,
                      "text": "博物馆尽量排在上午", "trip_ids": ["a", "b"], "evidence_count": 2},
                     {"id": "mn2", "status": "trip", "field": None,
                      "text": "不想早起", "trip_ids": ["trip_a"], "evidence_count": 1}],
           "trips": [{"title": "成都", "destination": "成都", "start_date": "2026-12-26",
                      "end_date": "2026-12-27", "visited": ["熊猫基地", "火锅店"]}]}
    blocks = build_memory_blocks(mem, "trip_a")
    assert "同行人：带父母" in blocks
    assert "暂定" in blocks and "出发城市：上海" in blocks
    assert "偏好：博物馆尽量排在上午" in blocks
    assert "不想早起" in blocks                       # 本次行程已知
    assert "2026-12 成都 2 天" in blocks and "熊猫基地" in blocks
    # 空记忆也不炸
    empty = build_memory_blocks({}, "trip_a")
    assert "还没有长期记忆" in empty and "还没有往期行程" in empty


def test_is_checkpoint_rules():
    # 用户明确表示结束
    assert is_checkpoint({"closing": True}, "好的，先这样", False)
    # 里程碑：版本变了且回复干净
    assert is_checkpoint({}, "方案已经排好，行程栏里可以直接看", True)
    # 回复里有待回答的问题（【可选项】或问号）：不算里程碑
    assert not is_checkpoint({}, "日期定哪天？【可选项】\n- 元旦", True)
    assert not is_checkpoint({}, "酒店住哪家？", True)
    # 版本没变、也没说结束
    assert not is_checkpoint({}, "排好了", False)


class _CountingRepo:
    """数 read_memory 会触发几次查询的假仓库。"""

    def __init__(self):
        self.reads = 0

    async def get_profile(self, uid):
        return {"party": {"value": "情侣", "status": "confirmed", "trip_ids": []}}

    async def list_notes(self, uid):
        return []

    async def recent_trips_for_memory(self, uid, exclude_trip_id=None, limit=3):
        self.reads += 1
        return []


async def test_session_memory_reads_once_until_evicted():
    repo = _CountingRepo()
    mem = SessionMemory(idle_minutes=30)
    first = await mem.load(repo, "u1")
    second = await mem.load(repo, "u1")           # 同一会话：不查库
    assert repo.reads == 1 and first is second
    await mem.load(repo, "u1")                    # 换行程也不查库（按新行程筛是内存操作）
    assert repo.reads == 1
    mem.evict("u1")                               # 写库之后作废：下一轮重新读
    await mem.load(repo, "u1")
    assert repo.reads == 2
    await mem.load(repo, "u2")                    # 另一个账号独立读
    assert repo.reads == 3


async def test_session_memory_expires_after_idle():
    repo = _CountingRepo()
    mem = SessionMemory(idle_minutes=0)           # 闲置 0 分钟 = 每次都过期（测丢弃路径）
    await mem.load(repo, "u1")
    await mem.load(repo, "u1")
    assert repo.reads == 2                        # 过期后按会话开始重新读


async def test_session_memory_cold_start_reads(db):
    repo = _CountingRepo()
    mem = SessionMemory(idle_minutes=30)          # 新建实例相当于进程重启
    await mem.load(repo, "u1")
    assert repo.reads == 1


async def test_review_adds_are_long_directly(db):
    """复盘通读确认了跨行程价值：它新增的笔记直接是“长期”（promote_adds）。"""
    trip_id = await _trip(db)
    await _apply(db, trip_id, notes=[{"op": "add", "kind": "preference",
                                      "text": "偏好就近安排"}], promote_adds=True)
    note = (await db.list_notes(db.default_user_id))[0]
    assert note["status"] == "long"
    # 逐轮提炼的新笔记仍是“仅本行程”
    trip2 = await _trip(db)
    await _apply(db, trip2, notes=[{"op": "add", "kind": "preference", "text": "不想早起"}])
    note2 = [n for n in await db.list_notes(db.default_user_id) if n["text"] == "不想早起"][0]
    assert note2["status"] == "trip"
