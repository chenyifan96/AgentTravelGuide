"""核查 Agent：单点问答 + 行程体检小图（设计 7.3）。

小图结构（天气不依赖前面步骤，从起点单独分出）：

          ┌─► weather ────────────────────────┐
START ─► normalize ─► schedule_rules          ├─► assemble
                           │ 按需派发          │
                           └─► researcher ×K ─► gate ─┘

两点注意（代码设计方案 7.3）：
- 同一节点上不混用固定连线和条件连线；
- 没有需要联网的地点时条件连线不触发，assemble 只等 weather。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import operator
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from travel_guard import runtime
from travel_guard.agents.budget import BUDGETS, recursion_for
from travel_guard.agents.factory import build_worker, load_prompt, make_model
from travel_guard.agents.schemas import LookupStatus
from travel_guard.rules import dates as rdates
from travel_guard.rules import schedule as rsched
from travel_guard.rules.hours import parse_simple_daily, validate_hours
from travel_guard.rules.schedule import _unverified_booking
from travel_guard.rules.weather import weather_status

log = logging.getLogger(__name__)


# ================================================================ 单点问答（第一版已有）

async def prep_items(version: dict, repo) -> list[dict]:
    """出发前待办的结构化清单（确定性环节，不重跑核查）。

    数据来源：
    - 证据卡的 booking_required / booking_channel / booking_advance_days（体检时联网核实过的预约要求）；
    - 风险表里未解决的 booking_missing（体检发现、尚未确认办理的）。
    key 用 poi_id（缺失退回名称）+ 类型，重排行程/复检后仍能对上"已办"标记。
    排序：需要办理的在前，同组内按日期从近到远。
    """
    version_id = version["id"]
    risks = await repo.list_risks(version_id)
    evidence = await repo.list_evidence(version_id)

    # 体检发现且尚未确认办理的预约（按 stop_id 索引）
    pending: set[str] = set()
    for r in risks:
        rj = r.get("risk") or {}
        if rj.get("kind") == "booking_missing" and not r.get("resolved"):
            pending.update(rj.get("stop_ids") or [])

    items: list[dict] = []
    unverified: list[str] = []
    for d in (version.get("itinerary") or {}).get("days", []):
        for s in d.get("stops") or []:
            card = evidence.get(s.get("stop_id")) or {}
            # 景点类但没有体检数据（如换过的替代点）：如实列为未核实，不算"没问题"
            if (s.get("kind") or "attraction") == "attraction" and not card:
                unverified.append(s.get("name") or "")
            if card.get("booking_required"):
                key = f"{s.get('poi_id') or s.get('name') or s.get('stop_id')}:booking"
                items.append({
                    "key": key,
                    "kind": "booking",
                    "date": d.get("date") or "",
                    "name": s.get("name") or "",
                    "channel": card.get("booking_channel") or "官方渠道（体检未查到具体入口）",
                    "advance": card.get("booking_advance_days"),
                    "todo": s.get("stop_id") in pending,
                })
    # 未核实的地点：合并成一条提示（不算待办动作）
    if unverified:
        uniq = list(dict.fromkeys(u for u in unverified if u))
        items.append({
            "key": "unverified:places", "kind": "advisory", "date": "",
            "name": "未核实的地点：" + "、".join(uniq[:6]),
            "channel": "没有开放/预约数据，多半是新换进来的点，可让我补查",
            "advance": None, "todo": False,
        })
    # 天气复核：可查窗口有限，出发前再看一次
    wx_days = [r["risk"].get("date") for r in risks if (r.get("risk") or {}).get("kind") == "weather"]
    if wx_days:
        items.append({
            "key": "weather:recheck", "kind": "advisory", "date": "",
            "name": f"出发前 3 天复核天气（{len(wx_days)} 天暂不可查）",
            "channel": "让我复检一次，只报变化", "advance": None, "todo": False,
        })
    # 需要办理的在前；同组内日期近的在前，纯提示放最后
    items.sort(key=lambda x: (x["kind"] == "advisory", not x["todo"], x["date"]))
    return items


async def _prep_list(version: dict, repo) -> str:
    """出发前待办清单：结构化 items 排版成对话文本（面板接口共用 prep_items）。"""
    items = await prep_items(version, repo)
    bookings = [x for x in items if x["kind"] == "booking"]
    advisories = [x for x in items if x["kind"] == "advisory"]

    lines: list[str] = []
    if bookings:
        lines.append("**预约/购票待办**（已核实的渠道，办理完成后告诉我即可从清单销项）：")
        for i, x in enumerate(bookings, 1):
            when = f"（{x['date']} 用）" if x["date"] else ""
            ahead = f"，建议提前 {x['advance']} 天" if x.get("advance") else ""
            mark = "待办理" if x["todo"] else "已核实要求，请核对你是否已办"
            lines.append(f"{i}. {x['name']}{when}：{mark}。渠道：{x['channel']}{ahead}。")
    else:
        lines.append("**预约/购票待办**：体检没有发现需要预约或购票的地点（不等于一定不用预约——"
                     "体检未联网核实的地点不在此列，需要的话让我重新体检一次）。")
    for x in advisories:
        lines.append(f"**{x['name']}**：{x['channel']}。")
    lines.append("**通用建议**：证件/充电器/常用药按习惯准备；行程栏当前版本就是最新方案，有改动随时说。")
    return "\n".join(lines)


async def make_checker_handler(amap_tools, model, cheap_model, web_search_tool):
    """入口派发工具的 handler：
    action=prep 时出出发前待办清单（数据已存库，不重跑核查）；
    有行程就跑体检小图，没有就单点问答。"""
    from travel_guard import runtime

    qa_worker = build_worker(
        model=model,
        tools=[
            amap_tools["poi_search"],
            amap_tools["poi_detail"],
            amap_tools["resolve_place"],
            amap_tools["weather"],
            _weather_for_date(amap_tools["weather"]),
        ],
        prompt_name="checker",
        output=None,
        budget=BUDGETS["checker_qa"],
    )
    audit = AuditRunner(amap_tools=amap_tools, cheap_model=cheap_model, web_search_tool=web_search_tool)

    async def handle(task: str, state: dict, writer, action: str = "") -> tuple[str, dict]:
        version_id = state.get("active_version_id")
        version = await runtime.CTX.repo.get_version(version_id) if version_id else None
        stops_total = sum(len(d.get("stops") or []) for d in (version or {}).get("itinerary", {}).get("days", []))

        # 出发前待办清单：数据已完备的确定性环节——库里已有体检数据就直接拼清单，
        # 没有才补一次体检（之后仍走拼装，不靠模型重述）。
        if action == "prep":
            if not version or not stops_total:
                return "还没有行程，出不了待办清单。先把行程发给我或让我规划一个。", {}
            evidence = await runtime.CTX.repo.list_evidence(version["id"])
            if not evidence:
                writer({"event": "agent_progress", "agent": "checker",
                        "message": "该行程还没有体检数据，先核查一次再出清单"})
                await audit.run(version, writer)
            return await _prep_list(version, runtime.CTX.repo), {}

        if version and stops_total:
            writer({"event": "agent_progress", "agent": "checker",
                    "message": f"对 {stops_total} 个地点做核查"})
            return await audit.run(version, writer)
        return await _qa(task, today=dt.date.today(), qa_worker=qa_worker)

    # 供 planner 排草稿后直接调用（代码保证"排完就查"，不靠入口记得派）
    handle.audit_run = audit.run
    return handle


async def _qa(task: str, today: dt.date, qa_worker) -> tuple[str, dict]:
    text = (
        f"<上下文>\n今天：{rdates.describe(today)}\n</上下文>\n"
        f"要核实的问题：\n{task}"
    )
    result = await qa_worker.ainvoke(
        {"messages": [{"role": "user", "content": text}]},
        config={"recursion_limit": recursion_for(BUDGETS["checker_qa"])},
    )
    msg = result["messages"][-1]
    answer = msg.text if isinstance(getattr(msg, "text", None), str) else str(msg.content)
    return answer[:1200], {}


def _weather_for_date(weather_tool):
    """weather(city) + 目标日期 -> 代码判定的核实状态（设计硬规则 3）。"""
    async def weather_for_date(city: str, date_iso: str) -> str:
        """查某城市某一天的天气并判定能否查到。date_iso 格式 YYYY-MM-DD。"""
        raw = await weather_tool(city)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if "forecasts" not in data:
            return raw
        target = rdates.parse_iso(date_iso)
        if target is None:
            return "查询失败：日期格式不对，应为 YYYY-MM-DD"
        dates = [dt.date.fromisoformat(f["date"]) for f in data["forecasts"] if f.get("date")]
        status: LookupStatus = weather_status(dates, target)
        out = {"status": status.model_dump(mode="json")}
        if status.state == "verified":
            for f in data["forecasts"]:
                if f.get("date") == target.isoformat():
                    out["forecast"] = f
        return json.dumps(out, ensure_ascii=False)
    return weather_for_date


# ================================================================ 体检小图

class CheckState(TypedDict):
    version_id: str
    stops: list[dict]                       # 序列化的地点（含 day_date / opentime_raw）
    cards: dict[str, dict]                  # stop_id -> 证据卡
    risks: Annotated[list[dict], operator.add]   # 并行结果自动合并
    research_results: Annotated[list[dict], operator.add]
    need_research: list[dict]
    questions: Annotated[list[str], operator.add]
    weather_notes: Annotated[list[str], operator.add]


class AuditRunner:
    """核查小图的构建与运行。"""

    def __init__(self, amap_tools, cheap_model, web_search_tool):
        self.amap = amap_tools
        self.cheap_model = cheap_model
        self.web_search = web_search_tool
        self.graph = self._build()

    # ---- 节点 ----
    async def normalize_node(self, state: CheckState) -> dict:
        """营业时间原文解析：纯每日时段由代码确定性生成（零模型调用）；
        含星期/闭馆等结构的才走一次便宜模型批量解析，解析结果过代码校验。"""
        stops = state["stops"]
        raws = {s["stop_id"]: s["opentime_raw"] for s in stops if s.get("opentime_raw")}
        cards: dict[str, dict] = {s["stop_id"]: {} for s in stops}
        # 代码预解析：简单时段直接视为每日开放
        pending: dict[str, str] = {}
        for sid, raw in raws.items():
            simple = parse_simple_daily(raw)
            if simple is not None:
                cards[sid]["hours"] = simple
            else:
                pending[sid] = raw
        if pending:
            listing = "\n".join(f"[{sid}] {raw}" for sid, raw in pending.items())
            prompt = load_prompt("normalize")
            try:
                result = await self.cheap_model.ainvoke([
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": listing},
                ])
                text = result.text if isinstance(getattr(result, "text", None), str) else str(result.content)
                if "```json" in text:
                    text = text.split("```json", 1)[1].split("```", 1)[0]
                parsed = json.loads(text.strip())
            except Exception:
                # 解析失败重试一次（长输出偶发截断或格式漂移）
                try:
                    result = await self.cheap_model.ainvoke([
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": listing + "\n\n（注意：只输出一个 ```json 代码块）"},
                    ])
                    text = result.text if isinstance(getattr(result, "text", None), str) else str(result.content)
                    if "```json" in text:
                        text = text.split("```json", 1)[1].split("```", 1)[0]
                    parsed = json.loads(text.strip())
                except Exception as e2:
                    log.warning("营业时间批量解析两次失败：%s", e2)
                    parsed = {"hours": {}}
            for sid, raw in pending.items():
                hours_parsed = (parsed.get("hours") or {}).get(sid)
                seasons, err = validate_hours(hours_parsed or {})
                if err or not seasons:
                    status = LookupStatus(state="unverified", reason=f"原文无法可靠解析（{err or '结果为空'}）")
                else:
                    status = LookupStatus(state="verified")
                cards[sid]["hours"] = {
                    "raw_text": raw, "seasons": seasons, "status": status.model_dump(mode="json"),
                }
        # 没有原文的地点：标未核实
        for s in stops:
            if not s.get("opentime_raw"):
                cards[s["stop_id"]]["hours"] = {
                    "raw_text": "",
                    "seasons": [],
                    "status": LookupStatus(state="unverified",
                                           reason="高德没有收录营业时间").model_dump(mode="json"),
                }
        return {"cards": cards}

    def schedule_rules_node(self, state: CheckState) -> dict:
        """代码规则：闭馆日 / 时段外 / 停止检票；并决定哪些地点需要联网。"""
        risks: list[dict] = []
        need: list[dict] = []
        for s in state["stops"]:
            card = state["cards"].get(s["stop_id"], {})
            hours = card.get("hours") or {}
            day_date = rdates.parse_iso(s.get("day_date"))
            if day_date:
                risks.extend(rsched.schedule_risks(s, day_date, hours))
            if rsched.need_research(s, hours):
                need.append({"stop_id": s["stop_id"], "name": s["name"],
                             "city": s.get("city") or "", "day_date": s.get("day_date")})
        return {"risks": risks, "need_research": need}

    async def weather_node(self, state: CheckState) -> dict:
        """每个城市查一次天气，按日期判定可查性（代码硬规则 3）。

        查到的预报按版本存库（weather_days 表），日期标题旁直接展示。
        """
        risks: list[dict] = []
        notes: list[str] = []
        saved_days: list[dict] = []
        forecasts: dict[str, dict] = {}
        cities = sorted({s.get("city") or "" for s in state["stops"] if s.get("city")})
        if not cities or cities == [""]:
            # 城市字段缺失（探索输出漏了城市；百度模式搜索结果也不带城市）：
            # 从地点地址里提取"XX市"兜底，并把城市回填到行程，之后所有环节不再缺
            import re as _re_mod
            addr_cities: dict[str, int] = {}
            for s in state["stops"]:
                m = _re_mod.search(r"([一-龥]{2,5}市)", s.get("address") or "")
                if m:
                    addr_cities[m.group(1)] = addr_cities.get(m.group(1), 0) + 1
            if addr_cities:
                best = max(addr_cities, key=addr_cities.get)
                cities = [best]
                for s in state["stops"]:
                    s["city"] = s.get("city") or best
                try:
                    version = await runtime.CTX.repo.get_version(state["version_id"])
                    if version:
                        it = version["itinerary"]
                        for d2 in it.get("days", []):
                            for s2 in d2.get("stops") or []:
                                if not s2.get("city"):
                                    s2["city"] = best
                        await runtime.CTX.repo.update_version_itinerary(state["version_id"], it)
                        log.info("[audit] 地点缺城市字段，已按地址回填为 %s", best)
                except Exception:
                    log.warning("[audit] 城市回填写库失败", exc_info=True)
        dates = sorted({s["day_date"] for s in state["stops"] if s.get("day_date")})
        for city in cities:
            try:
                raw = await self.amap["weather"](city)
                data = json.loads(raw)
                forecasts[city] = data
            except (json.JSONDecodeError, Exception) as e:  # noqa: B014
                notes.append(f"{city}：天气查询失败（{e}）")
                continue
        # 预报覆盖到的行程日期：存库供界面展示
        date_set = set(dates)
        for city, data in forecasts.items():
            for f in data.get("forecasts", []):
                if f.get("date") in date_set and not any(w["date"] == f["date"] for w in saved_days):
                    saved_days.append({"date": f["date"], "city": city,
                                       "dayweather": f.get("dayweather"),
                                       "nightweather": f.get("nightweather"),
                                       "daytemp": f.get("daytemp"), "nighttemp": f.get("nighttemp")})
        if saved_days:
            try:
                await runtime.CTX.repo.save_weather_days(state["version_id"], saved_days)
            except Exception:
                log.warning("天气快照入库失败", exc_info=True)
        for city, data in forecasts.items():
            fdates = [dt.date.fromisoformat(f["date"]) for f in data.get("forecasts", []) if f.get("date")]
            for date_str in dates:
                d = rdates.parse_iso(date_str)
                if not d:
                    continue
                status = weather_status(fdates, d)
                if status.state == "unavailable_now":
                    risks.append({
                        "level": "low", "kind": "weather", "found_by": "checker",
                        "date": date_str, "stop_ids": [],
                        "title": f"{city} {date_str} 的天气暂不可查",
                        "detail": status.reason or "",
                        "suggestion": f"{status.available_from.isoformat() if status.available_from else '出发前 3 天'}起可自动复查，届时按天气调整户外安排",
                        "sources": [{"kind": "amap", "title": "地图天气预报", "url": None,
                                     "quoted": f"预报覆盖 {min(fdates)} 至 {max(fdates)}" if fdates else "",
                                     "fetched_at": None}],
                        "status": status.model_dump(mode="json"),
                    })
                elif status.state == "verified":
                    fc = next((f for f in data["forecasts"] if f.get("date") == date_str), {})
                    rain = any(k in str(fc.get("dayweather", "")) for k in ("雨", "雪"))
                    outdoor = [s for s in state["stops"]
                               if s.get("city") == city and s.get("day_date") == date_str
                               and s.get("kind") == "attraction"]
                    if rain and outdoor:
                        risks.append({
                            "level": "low", "kind": "weather", "found_by": "checker",
                            "date": date_str, "stop_ids": [s["stop_id"] for s in outdoor],
                            "title": f"{city} {date_str} 有{fc.get('dayweather')}，当天安排了户外景点",
                            "detail": f"白天天气：{fc.get('dayweather')}，{fc.get('daytemp')}~{fc.get('nighttemp')}℃",
                            "suggestion": "备雨具，或把室内馆类调到这天",
                            "sources": [{"kind": "amap", "title": "地图天气预报", "url": None,
                                         "quoted": f"{date_str} {fc.get('dayweather')}", "fetched_at": None}],
                            "status": LookupStatus(state="verified").model_dump(mode="json"),
                        })
        return {"risks": risks, "weather_notes": notes}

    async def researcher_node(self, item: dict) -> dict:
        """每个需要联网的地点一个实例（Send 传入单项输入）。"""
        question = f"{item['name']}（{item['city']}）预约要求和开放公告，行程日期 {item.get('day_date') or '未定'}"
        if self.web_search is None:
            return {"research_results": [{"stop_id": item["stop_id"],
                                          "unavailable": "联网搜索未配置"}]}
        worker = build_worker(
            model=self.cheap_model,
            tools=[self.web_search],
            prompt_name="researcher",
            output=None,
            budget=BUDGETS["researcher"],
        )
        try:
            result = await worker.ainvoke(
                {"messages": [{"role": "user", "content": question}]},
                config={"recursion_limit": recursion_for(BUDGETS["researcher"])},
            )
            msg = result["messages"][-1]
            text = msg.text if isinstance(getattr(msg, "text", None), str) else str(msg.content)
            if "```json" in text:
                text = text.split("```json", 1)[1].split("```", 1)[0]
            data = json.loads(text.strip())
        except Exception as e:
            log.warning("联网调查失败 %s：%s", item["name"], e)
            return {"research_results": [{"stop_id": item["stop_id"], "unavailable": f"联网调查失败（{type(e).__name__}）"}]}
        data["stop_id"] = item["stop_id"]
        return {"research_results": [data]}

    def to_researchers(self, state: CheckState) -> list[Send]:
        """按需派发：有需要联网的地点就派 researcher，没有就直接进 gate。"""
        sends = [Send("researcher", {"stop_id": r["stop_id"], "name": r["name"],
                                     "city": r["city"], "day_date": r.get("day_date")})
                 for r in state["need_research"]]
        return sends or ["gate"]

    def gate_node(self, state: CheckState) -> dict:
        """证据把关：每条结论必须有原文摘录，没有就降级"未核实"（设计 7.3 gate）。"""
        cards = dict(state["cards"])
        risks: list[dict] = []
        questions: list[str] = []
        by_sid = {r.get("stop_id"): r for r in state.get("research_results", [])}
        for item in state.get("need_research", []):
            sid = item["stop_id"]
            res = by_sid.get(sid) or {"stop_id": sid, "unavailable": "联网调查没有返回结果"}
            card = dict(cards.get(sid, {}))
            stop = next((s for s in state["stops"] if s["stop_id"] == sid), {})
            if res.get("unavailable"):
                card["status"] = card.get("status") or {}
                card["status"]["booking"] = LookupStatus(
                    state="unavailable_now", reason=res["unavailable"]).model_dump(mode="json")
                card["booking_note"] = res["unavailable"]
                cards[sid] = card
                # 常识兜底：博物馆类就算没核实到，也要提醒用户（未核实，非结论）
                if rsched._is_museum_like(stop.get("name", "")):
                    questions.append(f"{stop.get('name')}通常需要预约（常识判断，未能联网核实），请查官方渠道并告知是否已预约。")
                    risks.append(_unverified_booking(stop))
                continue
            sources = [s for s in (res.get("sources") or []) if s.get("quoted")]
            booking = res.get("booking_required")
            if booking is True and sources:
                card["booking_required"] = True
                card["booking_channel"] = res.get("booking_channel")
                card["booking_advance_days"] = res.get("booking_advance_days")
                card["sources"] = sources
                card["status"] = card.get("status") or {}
                card["status"]["booking"] = LookupStatus(state="verified").model_dump(mode="json")
                questions.append(f"{stop.get('name', sid)}需要预约（来源：{sources[0].get('title', '')}）。你是否已经预约行程当天的参观？")
                risks.append({
                    "level": "high", "kind": "booking_missing", "found_by": "checker",
                    "date": stop.get("day_date"), "stop_ids": [sid],
                    "title": f"{stop.get('name')}需要预约，尚未确认",
                    "detail": (res.get("booking_channel") or "官方渠道")
                              + (f"，通常提前 {res['booking_advance_days']} 天" if res.get("booking_advance_days") else ""),
                    "suggestion": questions[-1],
                    "sources": sources,
                    "status": LookupStatus(state="verified").model_dump(mode="json"),
                })
            elif booking is True and not sources:
                # 有结论没摘录 -> 降级未核实（gate 铁律）
                card["booking_required"] = True
                card["booking_note"] = "联网来源未提供原文摘录，未能核实"
                card["status"] = card.get("status") or {}
                card["status"]["booking"] = LookupStatus(state="unverified",
                                                         reason="未找到可引用的官方原文").model_dump(mode="json")
                questions.append(f"{stop.get('name', sid)}可能需要预约，但未核实到官方来源。出发前请查官方渠道。")
                risks.append(_unverified_booking(stop))
            elif booking is False:
                card["booking_required"] = False
            else:
                # 联网查了但没结论：博物馆类给未核实提醒
                if rsched._is_museum_like(stop.get("name", "")):
                    card["status"] = card.get("status") or {}
                    card["status"]["booking"] = LookupStatus(
                        state="unverified", reason="联网未找到官方预约说明").model_dump(mode="json")
                    questions.append(f"{stop.get('name')}通常需要预约（常识判断，未能联网核实），请查官方渠道并告知是否已预约。")
                    risks.append(_unverified_booking(stop))
            cards[sid] = card
        return {"cards": cards, "risks": risks, "questions": questions}

    async def assemble_node(self, state: CheckState) -> dict:
        """汇合点：合并两条分支的状态。入库由 run() 按天进行（逐天推送给前端）。"""
        return {}

    # ---- 组图 ----
    def _build(self):
        # 单链结构（离线验证过）：assemble 只执行一次，不会在联网分支结束前提前入库。
        # 没有需要联网的地点时，条件连线回退到 ["gate"] 直接进入把关。
        g = StateGraph(CheckState)
        g.add_node("normalize", self.normalize_node)
        g.add_node("schedule_rules", self.schedule_rules_node)
        g.add_node("researcher", self.researcher_node)
        g.add_node("gate", self.gate_node)
        g.add_node("weather", self.weather_node)
        g.add_node("assemble", self.assemble_node)
        g.add_edge(START, "normalize")
        g.add_edge("normalize", "schedule_rules")
        g.add_conditional_edges("schedule_rules", self.to_researchers, ["researcher", "gate"])
        g.add_edge("researcher", "gate")
        g.add_edge("gate", "weather")
        g.add_edge("weather", "assemble")
        g.add_edge("assemble", END)
        return g.compile()

    # ---- 入口 ----
    async def run(self, version: dict, writer) -> tuple[str, dict]:
        repo = runtime.CTX.repo
        itinerary = version["itinerary"]
        stops: list[dict] = []
        for day in itinerary.get("days", []):
            for s in day.get("stops", []):
                if s.get("kind") in ("station", "airport") and not s.get("poi_id"):
                    continue  # 车站机场没有对齐就跳过
                stops.append({
                    **s, "day_date": day.get("date"),
                })
        if not stops:
            return "当前版本没有可核查的地点。", {}

        # 按天分批核查：每查完一天就入库+推送，前端当天风险立即亮起（用户要求）
        import asyncio
        total_risks: list[dict] = []
        acc_cards: dict = {}
        questions: list[str] = []
        weather_notes: list[str] = []

        stop_meta: dict[str, tuple[str, str]] = {}      # stop_id -> (名称, 日期)
        for day in itinerary.get("days", []):
            day_date = day.get("date")
            day_stops = [{**s, "day_date": day_date} for s in day.get("stops", [])
                         if not (s.get("kind") in ("station", "airport") and not s.get("poi_id"))]
            if not day_stops:
                continue
            for s in day_stops:
                if s.get("stop_id"):
                    stop_meta[s["stop_id"]] = (s.get("name") or "", day.get("date") or "")

            writer({"event": "agent_progress", "agent": "checker",
                    "message": f"核查 {day_date}（{len(day_stops)} 个地点）"})

            # 补充营业时间原文：有界并发+错峰+失败补试（个人版 QPS 低，同解析器）
            sem = asyncio.Semaphore(3)

            async def fetch_raw(idx: int, s: dict):
                if not s.get("poi_id"):
                    return
                async with sem:
                    await asyncio.sleep(0.3 * min(idx, 10))
                    try:
                        detail = json.loads(await self.amap["poi_detail"](s["poi_id"]))
                        s["opentime_raw"] = detail.get("opentime_raw")
                    except (json.JSONDecodeError, Exception):  # noqa: B014
                        await asyncio.sleep(1.5)
                        try:
                            detail = json.loads(await self.amap["poi_detail"](s["poi_id"], s.get("name", "")))
                            s["opentime_raw"] = detail.get("opentime_raw")
                        except Exception:
                            s["opentime_raw"] = None

            await asyncio.gather(*[fetch_raw(i, s) for i, s in enumerate(day_stops)])

            state = {
                "version_id": version["id"],
                "stops": day_stops,
                "cards": {}, "risks": [], "research_results": [],
                "need_research": [], "questions": [], "weather_notes": [],
            }
            final = await self.graph.ainvoke(state, config={"recursion_limit": 60})
            total_risks.extend(final.get("risks", []))
            acc_cards.update(final.get("cards", {}))
            questions.extend(final.get("questions", []))
            weather_notes.extend(final.get("weather_notes", []))
            # 每查完一天就入库并推送：累积保存（replace 语义不会重复）
            await repo.save_risks(version["id"], "checker", total_risks)
            await repo.save_evidence(version["id"], acc_cards)
            writer({"event": "audit_progress", "date": day_date,
                    "risks": len(total_risks)})

        risks = total_risks

        # 摘要（给入口 Agent，不超过 300 字级别）
        by_level: dict[str, int] = {}
        for r in risks:
            by_level[r["level"]] = by_level.get(r["level"], 0) + 1
        lines = [f"核查完成，共 {len(risks)} 条风险"
                 + (f"（高 {by_level.get('high', 0)} / 中 {by_level.get('medium', 0)} / 低 {by_level.get('low', 0)}）"
                    if risks else "（没有发现明确冲突）") + "。"]
        for r in sorted(risks, key=lambda x: {"high": 0, "medium": 1, "low": 2}.get(x["level"], 3)):
            status = (r.get("status") or {}).get("state", "")
            tag = {"verified": "已核实", "unverified": "未核实", "unavailable_now": "暂不可查"}.get(status, "")
            lines.append(f"- [{tag or '规则'}|{r['level']}] {r['date'] or ''} {r['title']}")
        # 开放时间事实：没有风险 ≠ 没有信息——"周X开吗"这类问题需要知道正常开放的事实
        hours_lines = []
        for sid, card in acc_cards.items():
            hours = card.get("hours") or {}
            st = (hours.get("status") or {}).get("state")
            raw = (hours.get("raw_text") or "").strip()
            name, date = stop_meta.get(sid, ("", ""))
            seasons = hours.get("seasons") or []
            # 全年单一时段且一周七天都开放 → 明确写"每日开放"，模型才能回答"周X开吗"
            if (len(seasons) == 1 and seasons[0].get("from_month_day") == "01-01"
                    and seasons[0].get("to_month_day") == "12-31"
                    and not seasons[0].get("closed_weekdays")
                    and len(seasons[0].get("open") or {}) == 7):
                slots = sorted({r for ranges in seasons[0]["open"].values() for r in ranges})
                if st == "verified":
                    hours_lines.append(f"- {name}（{date}）：每日开放 {'、'.join(slots)}（已核实，原文未提及闭馆日）")
                    continue
            if st == "verified" and raw:
                hours_lines.append(f"- {name}（{date}）：营业 {raw}，行程当日未发现闭馆或时段冲突（已核实）")
            elif st == "unverified" and raw:
                hours_lines.append(f"- {name}（{date}）：营业时间原文「{raw}」未能可靠解析，请以官方渠道为准")
        if hours_lines:
            lines.append("各地点开放时间：")
            lines.extend(hours_lines[:10])
        if questions:
            lines.append("要向用户确认：" + "；".join(questions[:5]))
        for note in final.get("weather_notes", []):
            lines.append(f"- {note}")
        return "\n".join(lines)[:1500], {}
