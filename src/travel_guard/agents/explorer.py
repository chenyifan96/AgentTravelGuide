"""探索 Agent 的 handler：按需求找候选地点（功能设计第 5 节）。

工具：联网搜索 + 高德关键字/周边/详情。不做营业时间和预约结论。
输出候选清单（结构化 JSON），由入口转给用户挑选。
"""

from __future__ import annotations

import datetime as dt
import json
import logging

from travel_guard.agents.factory import build_worker
from travel_guard.rules import dates as rdates

log = logging.getLogger(__name__)


async def make_explorer_handler(amap_tools, model, web_search_tool):
    # 只带联网搜索：高德编号和坐标的对齐由代码完成。
    # 工具预算管住搜索循环（软线提醒收尾，硬线收走工具强制给结果）。
    from travel_guard.agents.budget import BUDGETS, recursion_for
    worker = build_worker(
        model=model,
        tools=[web_search_tool] if web_search_tool else [],
        prompt_name="explorer",
        output=None,
        budget=BUDGETS["explorer"],
    )

    async def handle(task: str, state: dict, writer) -> tuple[str, dict]:
        today = dt.date.today()
        profile = state.get("_profile") or {}
        writer({"event": "agent_progress", "agent": "explorer", "message": "联网找攻略并对齐高德地点"})
        text = (
            f"<上下文>\n今天：{rdates.describe(today)}\n"
            f"旅行者画像：{json.dumps(profile, ensure_ascii=False) if profile else '（暂无）'}\n</上下文>\n"
            f"探索任务：\n{task}"
        )
        result = await worker.ainvoke(
            {"messages": [{"role": "user", "content": text}]},
            config={"recursion_limit": recursion_for(BUDGETS["explorer"])},
        )
        msg = result["messages"][-1]
        raw = msg.text if isinstance(getattr(msg, "text", None), str) else str(msg.content)
        if "```json" in raw:
            raw = raw.split("```json", 1)[1].split("```", 1)[0]
        try:
            data = json.loads(raw.strip())
        except json.JSONDecodeError:
            return "探索失败：没有产出合法的候选清单，请换个说法再试。", {}

        # 代码侧对齐：候选和餐厅并发对齐高德编号（有界并发+错峰，同解析器）
        import asyncio
        from travel_guard.agents.parser import _align_place
        fallback_city = data.get("city") or ""
        to_align = [c for c in (data.get("candidates") or []) + (data.get("meals") or [])
                    if not c.get("poi_id")]
        sem = asyncio.Semaphore(3)

        async def align_one(idx: int, c: dict):
            async with sem:
                await asyncio.sleep(0.3 * min(idx, 10))
                aligned = await _align_place(c.get("name", ""), c.get("city") or fallback_city, amap_tools)
                if aligned is None:
                    await asyncio.sleep(1.5)
                    aligned = await _align_place(c.get("name", ""), c.get("city") or fallback_city, amap_tools)
                return c, aligned

        aligned_pairs = await asyncio.gather(*[align_one(i, c) for i, c in enumerate(to_align)])
        unresolved = list(data.get("unresolved") or [])
        for c, aligned in aligned_pairs:
            if aligned:
                c["poi_id"], c["location"], c["city"] = aligned
            else:
                unresolved.append(c.get("name", ""))
        data["candidates"] = [c for c in (data.get("candidates") or []) if c.get("poi_id")]
        data["meals"] = [m for m in (data.get("meals") or []) if m.get("poi_id")]
        data["unresolved"] = unresolved

        candidates = data.get("candidates") or []
        meals = data.get("meals") or []
        if not candidates:
            return ("没找到合适的候选地点（" + "；".join(unresolved[:5]) + "）。"
                    "换个说法或补充偏好再试。"), {}

        # 摘要给入口：按区域归类列出，附编号方便用户删减
        lines = [f"找到 {len(candidates)} 个候选景点、{len(meals)} 个候选餐厅："]
        areas: dict[str, list] = {}
        for i, c in enumerate(candidates, 1):
            areas.setdefault(c.get("area") or "其他", []).append((i, c))
        for area, items in areas.items():
            names = "、".join(f"{i}.{c['name']}（约{(c.get('suggested_duration_min') or 90) // 60}小时）"
                              for i, c in items)
            lines.append(f"- {area}：{names}")
        if meals:
            lines.append("餐厅候选：" + "、".join(m["name"] for m in meals[:6]))
        for n in (data.get("notes") or [])[:4]:
            lines.append(f"备注：{n}")
        for u in (data.get("unresolved") or [])[:4]:
            lines.append(f"没对上：{u}")
        lines.append("请把这份清单给用户过目：可以直接去（复述编号或名字），也可以删减；"
                     "确认后把确认的候选派给 planner 排草稿。")
        # 完整清单放回状态，planner 排草稿时直接用（不靠入口转述）
        return "\n".join(lines)[:1500], {"_candidates": data}

    return handle
