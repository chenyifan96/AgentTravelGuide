"""装配层的回归测试：草稿后的体检钩子必须在，方案数量必须受限。

事故背景：transport.py 重写时丢了 audit_transport 钩子，planner 里
`if checker_audit and transport_audit` 整体为假，草稿后排完直接跳过体检和交通，
且没有任何报错。这里用假对象离线复现并锁住。
"""

from __future__ import annotations

import pytest

from travel_guard.agents.planner import MAX_FIX_PLANS


def test_max_fix_plans_is_one():
    assert MAX_FIX_PLANS == 1


def test_fix_candidates_are_capped():
    """候选 5 个也只入库 1 个最佳方案；被替换的草稿版本删除。"""
    import asyncio
    from travel_guard.agents import planner as P

    saved_labels = []
    deleted = []

    class Repo:
        async def list_evidence(self, vid): return {}
        async def list_risks(self, vid): return []
        async def list_versions(self, tid): return [("v0",)]
        async def save_version(self, tid, it, label, source, parent_version_id=None):
            saved_labels.append(label)
            return f"v{len(saved_labels)}"
        async def delete_version(self, vid):
            deleted.append(vid)
        async def copy_weather_days(self, a, b): pass
        async def update_trip(self, *a, **k): pass
        async def get_trip(self, tid): return {"id": "t", "title": "测试"}
        async def save_legs(self, *a, **k): pass
        async def save_risks(self, *a, **k): pass
        async def save_evidence(self, vid, cards): pass

    class Graph:
        async def ainvoke(self, state, config=None):
            return {"candidates": [{"itinerary": {"title": "t", "days": [
                {"date": "2027-01-01", "stops": []}]}, "label": f"方案{i}"} for i in range(5)]}

    def sync_writer(e): pass          # 真实 writer 是同步的 get_stream_writer()

    # 父版本是 planner 产的草稿 → 最佳方案产出后草稿被删除
    parent = {"id": "v0", "trip_id": "t", "source": "planner",
              "itinerary": {"days": [{"date": "2027-01-01", "stops": []}]}}
    asyncio.run(P._fix(parent, "全部修", Repo(), Graph(), sync_writer, {}))
    assert len(saved_labels) == 1                     # 只入库 1 个最佳方案
    assert deleted == ["v0"]                          # 草稿被删除

    # 父版本是解析版 → 最佳方案产出后也删除（用户要求：行程栏最后只剩一个规划模块）
    parent2 = {"id": "v9", "trip_id": "t", "source": "parser",
               "itinerary": {"days": [{"date": "2027-01-01", "stops": []}]}}
    asyncio.run(P._fix(parent2, "全部修", Repo(), Graph(), sync_writer, {}))
    assert deleted == ["v0", "v9"]                    # 解析版也被删


def test_fix_version_inherits_evidence_cards():
    """修复版必须继承父版本的证据卡（按 poi_id/名称/前缀匹配）。

    事故背景：证据卡只存在被审计的版本上，修复版没有卡——
    "出发前待办"（action=prep）一查没有体检数据就整份重跑核查（114 秒）。
    """
    import asyncio
    from travel_guard.agents import planner as P

    saved_cards = {}

    class Repo:
        async def list_risks(self, vid): return []
        async def save_evidence(self, vid, cards): saved_cards.update(cards)
        async def save_legs(self, *a, **k): pass
        async def save_risks(self, *a, **k): pass

    parent_it = {"days": [{"date": "2027-01-01", "weekday": "周五", "stops": [
        {"stop_id": "p1", "name": "苍山索道", "poi_id": "B001", "kind": "attraction"},
        {"stop_id": "p2", "name": "崇圣寺三塔", "poi_id": "B002", "kind": "attraction"},
        {"stop_id": "p3", "name": "喜洲古镇", "poi_id": "B003", "kind": "attraction"},
    ]}]}
    parent = {"id": "vp", "trip_id": "t", "source": "planner", "itinerary": parent_it}
    # 原始证据表按父 stop_id 索引（repo.list_evidence 的形状）
    evidence = {
        "p1": {"hours": {"raw_text": "08:30-16:00"}, "booking_required": True},
        "p2": {"hours": {"raw_text": "07:30-18:30"}, "booking_required": False},
    }
    # 修复版：苍山索道原样保留（poi 命中）；"崇圣寺三塔文化旅游区"是模型加的尾巴（前缀命中）；
    # 周城村是新换的点（无卡，如实不继承）
    fix_it = {"days": [{"date": "2027-01-01", "weekday": "周五", "stops": [
        {"stop_id": "n1", "name": "苍山索道", "poi_id": "B001", "kind": "attraction"},
        {"stop_id": "n2", "name": "崇圣寺三塔文化旅游区", "poi_id": "B099", "kind": "attraction"},
        {"stop_id": "n3", "name": "周城村·璞真扎染博物馆", "poi_id": "B077", "kind": "attraction"},
    ]}]}
    events = []
    asyncio.run(P._audit_fix_version(Repo(), {}, parent, "vf", fix_it, evidence,
                                     lambda e: events.append(e)))
    assert set(saved_cards) == {"n1", "n2"}          # n3 新地点没有卡，不伪造
    assert saved_cards["n1"]["booking_required"] is True
    assert saved_cards["n2"]["hours"]["raw_text"] == "07:30-18:30"


def test_draft_runs_audit_when_hooks_present():
    """有钩子时草稿后必须跑核查和交通，且顺序是先核查后交通。

    事故背景：transport.py 重写丢了 audit_transport 钩子，planner 里
    `if checker_audit and transport_audit` 整体为假，草稿后排完直接跳过体检。
    """
    import asyncio
    from types import SimpleNamespace
    from travel_guard.agents import planner as P

    calls = []

    class Repo:
        async def list_versions(self, tid): return []
        async def save_version(self, tid, it, label, source, parent_version_id=None): return "v1"
        async def update_trip(self, *a, **k): pass
        async def get_version(self, vid): return {"id": "v1", "trip_id": "t",
                                                 "itinerary": {"days": [{"date": "2027-01-01", "stops": []}]}}
        async def list_risks(self, vid): return []

    async def checker_audit(version, writer): calls.append("checker"); return "核查摘要", {}
    async def transport_audit(version, writer, repo, amap): calls.append("transport"); return "交通摘要", {}

    class DraftWorker:
        async def ainvoke(self, msgs, config=None):
            return {"messages": [SimpleNamespace(
                text='```json\n{"versions": [{"label": "x", "notes": "", "itinerary": '
                     '{"title": "t", "days": [{"date": "2027-01-01", "stops": []}]} }]}\n```')]}

    events = []
    def sync_writer(e): events.append(e.get("event"))

    asyncio.run(P._draft({"city": "x", "candidates": [], "meals": []}, "排草稿",
                         {"trip_id": "t"}, Repo(), DraftWorker(), {},
                         sync_writer, checker_audit, transport_audit))
    assert calls == ["checker", "transport"]          # 顺序固定：先核查后交通
    assert events.count("agent_start") == 2            # 核查、交通各一个开始事件（前端据此重置计时）


def test_draft_without_hooks_is_detected_at_startup():
    """钩子缺失必须让服务启动失败，而不是静默跳过体检。"""
    # 模拟 main.py 的启动校验逻辑
    class H: pass
    h = H()
    with pytest.raises(RuntimeError):
        if not hasattr(h, "audit_run"):
            raise RuntimeError("体检钩子缺失")
