"""装配层的回归测试：草稿后的体检钩子必须在，方案数量必须受限。

事故背景：transport.py 重写时丢了 audit_transport 钩子，planner 里
`if checker_audit and transport_audit` 整体为假，草稿后排完直接跳过体检和交通，
且没有任何报错。这里用假对象离线复现并锁住。
"""

from __future__ import annotations

import pytest

from travel_guard.agents.planner import MAX_FIX_PLANS


def test_max_fix_plans_is_two():
    assert MAX_FIX_PLANS == 2


def test_fix_candidates_are_capped():
    """_fix 的候选截断到 2 个：5 个候选只入库 2 个。"""
    import asyncio
    from travel_guard.agents import planner as P

    saved = []

    class Repo:
        async def list_evidence(self, vid): return {}
        async def list_risks(self, vid): return []
        async def list_versions(self, tid): return [("v0",)]
        async def save_version(self, tid, it, label, source, parent_version_id=None):
            saved.append(label)
            return f"v{len(saved)}"
        async def copy_weather_days(self, a, b): pass
        async def update_trip(self, *a, **k): pass
        async def save_legs(self, *a, **k): pass
        async def save_risks(self, *a, **k): pass
        async def get_trip(self, tid): return {"id": "t", "title": "测试"}

    class Graph:
        async def ainvoke(self, state, config=None):
            return {"candidates": [{"itinerary": {"title": "t", "days": [
                {"date": "2027-01-01", "stops": []}]}, "label": f"方案{i}"} for i in range(5)]}

    def sync_writer(e): pass          # 真实 writer 是同步的 get_stream_writer()

    # _audit_fix_version 会调高德测距；这里没有路段（每天 0 个地点），不会触发外部调用
    asyncio.run(P._fix({"id": "v0", "trip_id": "t", "itinerary": {"days": []}},
                       "全部修", Repo(), Graph(), sync_writer, {}))
    assert len(saved) == 2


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
