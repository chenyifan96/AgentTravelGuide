"""交通 Agent：路线问答（确定性管道）+ 行程体检的路段与节奏规则。

路线问答不再让模型自己决定调什么工具——那是之前"查不到"的根因
（qwen3.8-flash 在任务描述里有背景信息时会跳过工具调用）。
现在：一次模型调用只做要素抽取，其余全部由代码执行。
"""

from __future__ import annotations

import datetime as dt
import json
import logging

from travel_guard.agents.factory import build_worker, load_prompt
from travel_guard.rules import dates as rdates
from travel_guard.rules.pace import pace_risks
from travel_guard.rules.zigzag import zigzag_risks

log = logging.getLogger(__name__)


async def make_transport_handler(amap_tools, model):
    from travel_guard import runtime

    # 体检路径照旧由代码完成；问答路径用"要素抽取"一次模型调用
    audit_runner = None  # 体检在 _audit（纯代码），不需要模型

    async def handle(task: str, state: dict, writer) -> tuple[str, dict]:
        repo = runtime.CTX.repo
        version_id = state.get("active_version_id")
        version = await repo.get_version(version_id) if version_id else None
        stops_total = sum(len(d.get("stops") or []) for d in (version or {}).get("itinerary", {}).get("days", []))

        if version and stops_total and not _is_route_qa(task):
            writer({"event": "agent_progress", "agent": "transport",
                    "message": "预取路段耗时并检查节奏"})
            return await _audit(version, writer, repo, amap_tools)
        return await _qa(task, today=dt.date.today(), model=model, amap_tools=amap_tools)

    # 供 planner 排草稿后直接调用（代码保证"排完就查"，不依赖入口派发）
    handle.audit_transport = _audit
    return handle


def _is_route_qa(task: str) -> bool:
    """判断是不是单条路线问答（而不是整份体检）。

    体检的派发任务都带"预取路段耗时并检查节奏"这类字样（dispatch.py 固定文案）；
    用户的路线问题不会带。反向判断更稳：含"检查节奏/体检/预取"即体检。
    """
    return not any(k in task for k in ("体检", "预取路段", "检查节奏"))


# ================================================================ 体检（纯代码，按天推进+推送）

async def _audit(version: dict, writer, repo, amap_tools) -> tuple[str, dict]:
    itinerary = version["itinerary"]
    risks: list[dict] = []
    legs_all: list[dict] = []

    for day in itinerary.get("days", []):
        stops = day.get("stops") or []
        date_str = day.get("date")
        day_date = rdates.parse_iso(date_str)
        if not day_date or len(stops) < 2:
            continue

        legs: list[dict] = []
        for a, b in zip(stops, stops[1:]):
            if not (a.get("location") and b.get("location")):
                continue
            leg = await _fetch_leg(version["id"], a, b, amap_tools)
            legs.append(leg)
            legs_all.append(leg)

        day_risks: list[dict] = []
        day_risks.extend(pace_risks(stops, legs, day_date))
        day_risks.extend(zigzag_risks(stops, day_date, legs))

        cities = {s.get("city") for s in stops if s.get("city")}
        if len(cities) > 1:
            day_risks.append({
                "level": "medium", "kind": "transfer_risk", "found_by": "transport",
                "date": date_str, "stop_ids": [s.get("stop_id") for s in stops],
                "title": f"{date_str}当天跨城市移动（{'、'.join(sorted(cities))}）",
                "detail": "同一天安排了不同城市的地点，城际交通（高铁/大巴）至少要预留半天",
                "suggestion": "拆到两天，或确认城际交通班次",
                "sources": [], "status": {"state": "verified"},
            })
        risks.extend(day_risks)
        # 每查完一天就入库+推送：前端当天的风险标记立即亮起（用户要求）
        await repo.save_risks(version["id"], "transport", risks)
        await repo.save_legs(version["id"], legs_all)
        writer({"event": "audit_progress", "date": date_str, "risks": len(day_risks)})

    lines = [f"交通与节奏检查完成，共 {len(risks)} 条风险。"]
    for r in sorted(risks, key=lambda x: {"high": 0, "medium": 1, "low": 2}.get(x["level"], 3)):
        lines.append(f"- [{r['level']}] {r['date'] or ''} {r['title']}")
    if not risks:
        lines.append("没有发现衔接过紧、行程过满、用餐缺失或跨区折返的问题。")
    return "\n".join(lines)[:1000], {}


async def _fetch_leg(version_id: str, a: dict, b: dict, amap_tools) -> dict:
    """一条相邻路段：优先走缓存（业务库），没有再调高德测距。"""
    cached = []
    from travel_guard import runtime
    try:
        cached = await runtime.CTX.repo.list_legs(version_id)
    except Exception:
        pass
    for leg in cached:
        if leg.get("from_stop_id") == a.get("stop_id") and leg.get("to_stop_id") == b.get("stop_id"):
            return leg
    leg = {"from_stop_id": a.get("stop_id"), "to_stop_id": b.get("stop_id"),
           "from_name": a.get("name"), "to_name": b.get("name"),
           "duration_min": None, "distance_m": None}
    try:
        raw = await amap_tools["measure_distance"](origins=a["location"], destination=b["location"])
        data = json.loads(raw)
        if isinstance(data, list) and data:
            leg["distance_m"] = data[0].get("distance_m")
            leg["duration_min"] = data[0].get("duration_min")
    except (json.JSONDecodeError, Exception):  # noqa: B014
        log.warning("路段测距失败 %s→%s", a.get("name"), b.get("name"))
    return leg


# ================================================================ 单点问答（确定性管道）

async def _qa(task: str, today: dt.date, model, amap_tools) -> tuple[str, dict]:
    """路线问答：要素抽取（一次模型调用）→ 代码查询 → 模板组装。"""
    from travel_guard.agents.factory import load_prompt

    # ① 要素抽取（一次模型调用，无工具）
    from langchain_core.messages import SystemMessage, HumanMessage
    result = await model.ainvoke([
        SystemMessage(content=load_prompt("transport_extract")),
        HumanMessage(content=f"<上下文>\n今天：{rdates.describe(today)}\n</上下文>\n交通问题：\n{task}"),
    ], config={"recursion_limit": 12})
    msg = result["messages"][-1] if isinstance(result, dict) else result
    text = msg.text if isinstance(getattr(msg, "text", None), str) else str(msg.content)
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0]
    try:
        q = json.loads(text.strip())
    except json.JSONDecodeError:
        return "查询失败：没能从问题里解析出地点，请换个说法（写明起点和终点）。", {}
    origin_name = (q.get("origin") or "").strip()
    dest_name = (q.get("destination") or "").strip()
    city = (q.get("city") or "").strip()
    mode = q.get("mode") or "transit"
    if not origin_name or not dest_name:
        return "查询失败：没解析出起点或终点，请写明从哪到哪。", {}

    # ② 代码执行：解析两端坐标
    a = await _resolve(amap_tools, origin_name, city)
    b = await _resolve(amap_tools, dest_name, city)
    if not a or not b:
        missing = "起点" if not a else "终点"
        return (f"查询失败：{missing}「{dest_name if not a else origin_name}」"
                f"没有在地图上定位到，请确认名称。"), {}
    loc_a, loc_b = a["location"], b["location"]

    # ③ 路线查询
    parts = [f"**{origin_name} → {dest_name}**"]
    if mode == "transit":
        if not city:
            city = a.get("city") or ""
        raw = await amap_tools["route_summary"](origin=loc_a, destination=loc_b,
                                                city=city, cityd=city, mode="transit")
        parts.append(f"🚇 公交：{_one_line(raw)}")
    raw = await amap_tools["route_summary"](origin=loc_a, destination=loc_b, mode="driving")
    parts.append(f"🚗 驾车：{_one_line(raw)}")

    links = []
    if q.get("want_taxi"):
        sa, sb = loc_a.split(","), loc_b.split(",")
        links.append(await amap_tools["taxi_link"](
            slon=sa[0], slat=sa[1], sname=origin_name,
            dlon=sb[0], dlat=sb[1], dname=dest_name))
    if q.get("want_navi"):
        sb = loc_b.split(",")
        links.append(await amap_tools["navi_link"](lon=sb[0], lat=sb[1]))

    lines = [f"**{origin_name} → {dest_name}**", parts_line(parts)]
    for link in links:
        if link and not link.startswith("查询失败"):
            lines.append(f"🔗 {link}")

    out = "\n".join(lines)
    out += "\n\n（以上为高德实时路线估算，高峰期建议预留更多时间。）"
    return out[:900], {}


def parts_line(parts: list[str]) -> str:
    return "\n".join(p for p in parts if p)


def _one_line(text: str) -> str:
    return str(text).replace("\n", "；")[:160]


async def _resolve(amap_tools, name: str, city: str):
    """地名 -> 坐标详情。多个候选时返回第一个有坐标的。"""
    raw = await amap_tools["resolve_place"](name, city)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if data.get("resolved"):
        return {"location": data.get("location"), "city": data.get("city"), "name": data.get("name")}
    return None
