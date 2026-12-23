"""规划 Agent：草稿 → 校验 → 修改 的小循环（设计 7.5）。

            ┌──────────────────────────────┐
            ▼                              │
draft ───► validate ──没通过，且不到 2 轮──► revise
            │
            │ 通过，或已满 2 轮
            ▼
           END

validate 是纯代码：用规则引擎复核（闭馆/时段/节奏/折返），改动过的路段用
高德重算耗时。两轮后仍有未解决项的版本照样返回，但标明"还有 N 项没解决"。

handler 还带两个轻分支（一次调用能完成，不进图）：
- 激活版本：用户在聊天里说"选这个版本"
- 导出高德：拼接专属地图链接（手机高德 App 打开）
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import operator
import re
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.errors import GraphRecursionError

import re

from travel_guard.agents.budget import BUDGETS, recursion_for
from travel_guard.agents.factory import build_worker, load_prompt
from travel_guard.rules import dates as rdates
from travel_guard.rules import schedule as rsched
from travel_guard.rules.hours import apply_hours
from travel_guard.rules.pace import pace_risks
from travel_guard.rules.zigzag import zigzag_risks

log = logging.getLogger(__name__)

MAX_FIX_PLANS = 1   # 只保留一个最佳方案；草稿在最佳方案产出后删除（用户要求）

_BRACKETS_RE = re.compile(r"【[^】]*】")
_NOTE_CUT_RE = re.compile(r"[（，；。]")


def _clean_stop_name(name: str) -> tuple[str, str]:
    """去掉名字里混入的说明文字，返回 (干净名称, 摘出的说明)。

    有 poi_id 的地点优先用高德标准名（由调用方处理）；这里做兜底清洗：
    去【】块，在第一个括号/逗号/分号处截断（前 4 字符内不截），超长再截。
    """
    note = ""
    name = _BRACKETS_RE.sub("", name or "").strip(" 　-—·")
    m = _NOTE_CUT_RE.search(name)
    if m and m.start() >= 4:
        note = name[m.start():]
        name = name[:m.start()]
    if len(name) > 24:
        note, name = name[24:] + note, name[:24]
    return name, note.strip(" 　-—·，；。")


async def _restore_stop_locations(it: dict, parent_it: dict | None, amap_tools) -> None:
    """修复/草稿模型的输出不稳定：地点可能漏掉坐标和编号。

    代码兜底：① 从父版本（或候选清单）按地点名继承；② 仍缺的用 poi_detail 按编号补查。
    """
    import asyncio

    idx = {}
    for d in (parent_it or {}).get("days", []):
        for s in d.get("stops", []):
            n = (s.get("name") or "").strip()
            if n:
                idx[n] = s

    stops = [s for d in it.get("days", []) for s in d.get("stops", [])]
    sem = asyncio.Semaphore(3)

    async def one(s: dict):
        if s.get("location") and s.get("poi_id"):
            return
        n = (s.get("name") or "").strip()
        src = idx.get(n)
        if src is None:
            for k, v in idx.items():
                if n and (k.startswith(n) or n.startswith(k)):
                    src = v
                    break
        if src:
            s["poi_id"] = s.get("poi_id") or src.get("poi_id")
            s["location"] = s.get("location") or src.get("location")
            s["city"] = s.get("city") or src.get("city")
        if not s.get("location") and s.get("poi_id"):
            async with sem:
                try:
                    detail = json.loads(await amap_tools["poi_detail"](s["poi_id"]))
                    s["location"] = s["location"] or detail.get("location")
                    s["city"] = s["city"] or detail.get("city")
                except Exception:  # 详情查询失败不阻断流程，地点保留"待确认"
                    pass

    await asyncio.gather(*[one(s) for s in stops])


async def _sanitize_stop_names(it: dict, amap_tools) -> None:
    """就地清洗行程里的地点名：有编号的用高德标准名，无编号的截掉说明段。

    原文不丢——挪进 note。规划模型反复把预约提醒拼进名字（实测多次），代码兜底。
    """
    import asyncio

    stops = [s for d in it.get("days", []) for s in d.get("stops", [])]

    async def one(s: dict):
        original = s.get("name") or ""
        clean = None
        if s.get("poi_id"):
            try:
                detail = json.loads(await amap_tools["poi_detail"](s["poi_id"]))
                pn = (detail.get("name") or "").strip()
                if pn:
                    clean = pn
            except Exception:  # 详情查询失败不阻断流程，地点保留"待确认"
                pass
        if clean is None:
            clean, extra = _clean_stop_name(original)
            if extra:
                s["note"] = ((s.get("note") or "") + "；" if s.get("note") else "") + extra
        if clean and clean != original:
            if original != clean:
                s["note"] = ((s.get("note") or "") + "；" if s.get("note") else "") + f"原名：{original[:40]}"
            s["name"] = clean

    await asyncio.gather(*[one(s) for s in stops])


class PlanState(TypedDict):
    context: str                       # 组好的上下文（行程+证据+风险+要求）
    instructions: list[str]            # 校验违规项（给 revise）
    candidates: list[dict]             # [{"label","solved","itinerary","notes","violations"}]
    round: int
    evidence: dict                     # stop name/poi_id -> hours 卡片
    version_id: str


def build_plan_graph(model, amap_tools):
    # 草稿/修订 worker 不带 poi_nearby（实测会反复调用打爆递归）：
    # 候选清单和证据卡已含全部所需数据，修正环节若确实需要新地点，
    # 模型可在输出里说明，由入口派探索补齐。
    draft_worker = build_worker(
        model=model,
        tools=[],
        prompt_name="planner",
        output=None,
    )
    revise_worker = build_worker(
        model=model,
        tools=[],
        prompt_name="planner",
        output=None,
    )

    async def _call(worker, messages: list) -> dict | None:
        result = await worker.ainvoke({"messages": messages}, config={"recursion_limit": recursion_for(BUDGETS["planner"])})
        parsed = await _parse_json_result(result)
        if parsed is None:
            # 解析失败重试一次：长上下文下模型偶发输出推理文字而非 JSON
            log.warning("规划模型输出无法解析，追加格式提醒重试一次")
            retry = messages + [{"role": "user", "content":
                "（你上一次的输出不是合法的 JSON 代码块。重新输出：只输出一个 ```json 代码块，"
                "内部为中文，不要任何推理文字或前后说明。）"}]
            result = await worker.ainvoke({"messages": retry}, config={"recursion_limit": recursion_for(BUDGETS["planner"])})
            parsed = await _parse_json_result(result)
            if parsed is None:
                rmsg = result["messages"][-1] if isinstance(result, dict) else result
                log.warning("规划模型重试后输出仍无法解析（前 200 字）：%r",
                            str(rmsg.content)[:200])
        return parsed

    async def _parse_json_result(result):
        msg = result["messages"][-1] if isinstance(result, dict) else result
        text = msg.text if isinstance(getattr(msg, "text", None), str) else str(msg.content)
        if "```json" in text:
            text = text.split("```json", 1)[1].split("```", 1)[0]
        try:
            return json.loads(text.strip())
        except json.JSONDecodeError:
            log.warning("规划模型输出无法解析为 JSON（前 400 字）：%r", text[:400])
            return None

    async def draft_node(state: PlanState) -> dict:
        out = await _call(draft_worker, [
            {"role": "system", "content": load_prompt("planner")},
            {"role": "user", "content": state["context"]},
        ])
        cands = (out or {}).get("versions") or []
        return {"candidates": cands, "round": 0, "instructions": []}

    async def revise_node(state: PlanState) -> dict:
        instructions = "\n".join(f"- {v}" for v in state["instructions"])
        context = state["context"] + "\n\n<上一次版本的问题，逐条修掉>\n" + instructions
        out = await _call(revise_worker, [
            {"role": "system", "content": load_prompt("planner")},
            {"role": "user", "content": context},
        ])
        cands = (out or {}).get("versions") or []
        return {"candidates": cands, "round": state["round"] + 1}

    async def validate_node(state: PlanState) -> dict:
        """规则复核：闭馆/时段/节奏/折返。违规项写回 candidates。"""
        from travel_guard import runtime
        repo = runtime.CTX.repo
        violations: list[str] = []
        for cand in state["candidates"]:
            it = cand.get("itinerary") or {}
            cand["violations"] = await _validate_itinerary(it, state["evidence"], amap_tools, repo, state["version_id"])
            for v in cand["violations"]:
                violations.append(f"[{cand.get('label', '候选')}] {v}")
        return {"candidates": state["candidates"], "instructions": violations}

    def route_after_validate(state: PlanState) -> str:
        clean = all(not c.get("violations") for c in state["candidates"] if c.get("itinerary"))
        if clean or state["round"] >= 2:
            return END
        return "revise"

    g = StateGraph(PlanState)
    g.add_node("draft", draft_node)
    g.add_node("validate", validate_node)
    g.add_node("revise", revise_node)
    g.add_edge(START, "draft")
    g.add_edge("draft", "validate")
    g.add_conditional_edges("validate", route_after_validate, {"revise": "revise", END: END})
    g.add_edge("revise", "validate")
    return g.compile()


async def _validate_itinerary(it: dict, evidence: dict, amap_tools, repo, version_id: str) -> list[str]:
    """对一个候选行程跑规则复核，返回违规项描述列表。"""
    violations: list[str] = []
    if not it or not it.get("days"):
        return ["没有产出有效行程"]
    for day in it["days"]:
        date_val = rdates.parse_iso(day.get("date"))
        stops = day.get("stops") or []
        if not date_val:
            violations.append("有日期缺失的一天")
            continue
        if day.get("weekday") and day["weekday"] != rdates.weekday_str(date_val):
            violations.append(f"{date_val} 的星期写错了（应为{rdates.weekday_str(date_val)}）")
        # 闭馆 / 时段
        for s in stops:
            hours = _hours_for(evidence, s)
            if hours:
                applied = apply_hours(hours, date_val)
                if applied["judged"] and applied["closed"]:
                    violations.append(f"{s.get('name')} 在 {date_val}（{rdates.weekday_str(date_val)}）闭馆")
                elif applied["judged"] and s.get("start"):
                    last = applied.get("last_entry")
                    if last and s["start"] > last:
                        violations.append(f"{s.get('name')} {s['start']} 到，晚于停止检票 {last}")
                    elif not _in_ranges(s["start"], applied["ranges"]):
                        violations.append(f"{s.get('name')} {s['start']} 到，不在开放时段（{'、'.join(applied['ranges'])}）")
        # 路段耗时（改动过的顺序重算）
        legs = []
        for a, b in zip(stops, stops[1:]):
            if a.get("location") and b.get("location"):
                legs.append(await _leg_minutes(a, b, amap_tools))
        # pace 规则用临时结构复用
        tmp_stops = [{**s, "start": s.get("start")} for s in stops]
        for r in pace_risks(tmp_stops, [{"duration_min": l} for l in legs], date_val):
            violations.append(r["title"] + ("：" + r["detail"][:60] if r.get("detail") else ""))
        for r in zigzag_risks([{**s, "location": s.get("location")} for s in stops], date_val):
            violations.append(r["title"])
    return violations


def _hours_for(evidence: dict, stop: dict) -> dict | None:
    """按 poi_id 或名称匹配证据卡里的营业时间结构。"""
    for key in (stop.get("poi_id"), stop.get("name")):
        if key and key in evidence:
            card = evidence[key]
            return card.get("hours")
    # 名称模糊匹配
    name = stop.get("name") or ""
    for _, card in evidence.items():
        if name and name in (card.get("hours") or {}).get("raw_text", ""):
            return card.get("hours")
    return None


def _in_ranges(start: str, ranges: list[str]) -> bool:
    for r in ranges or []:
        try:
            lo, hi = r.split("-")
        except ValueError:
            continue
        if lo <= start <= hi:
            return True
    return False


async def _leg_minutes(a: dict, b: dict, amap_tools) -> int | None:
    if not (a.get("location") and b.get("location")):
        return None
    try:
        raw = await amap_tools["measure_distance"](origins=a["location"], destination=b["location"])
        data = json.loads(raw)
        if isinstance(data, list) and data:
            return data[0].get("duration_min")
    except Exception:  # 详情查询失败不阻断流程，地点保留"待确认"
        pass
    return None


# ================================================================ handler

async def make_planner_handler(amap_tools, model, checker_audit=None, transport_audit=None):
    from travel_guard import runtime

    graph = build_plan_graph(model, amap_tools)
    # 草稿 worker 不带工具：候选清单已含全部所需数据（编号/坐标/餐厅），
    # 工具是纯多余——实测带 poi_nearby 时模型会反复调用打爆递归上限（三次事故）。
    # 候选数据由代码在派发前预取完备，循环从结构上消失。
    draft_worker = build_worker(
        model=model,
        tools=[],
        prompt_name="planner",
        output=None,
    )

    async def handle(task: str, state: dict, writer, action: str = "") -> tuple[str, dict]:
        repo = runtime.CTX.repo
        log.info("planner 调用：action=%r 候选=%s 当前版本=%s task=%r",
                 action, bool(state.get("_candidates")), state.get("active_version_id"), task[:80])
        version_id = state.get("active_version_id")
        version = await repo.get_version(version_id) if version_id else None

        # 结构化路由优先（入口在 action 里显式给动作，避免任务描述的关键字歧义）
        if action == "export":
            return await _export(state, repo, amap_tools, writer)
        if action == "draft":
            candidates = state.get("_candidates")
            if not candidates:
                return "还没有候选清单。先派 explorer 找候选，再排草稿。", {}
            return await _draft(candidates, task, state, repo, draft_worker, amap_tools, writer,
                                checker_audit, transport_audit)
        if action == "activate":
            return await _activate(task, state, repo)
        if action == "fix":
            if not version:
                return "还没有行程可修复。", {}
            writer({"event": "agent_progress", "agent": "planner", "message": "生成修复方案"})
            return await _fix(version, task, repo, graph, writer, amap_tools)

        # 兜底：action 没填时按任务描述猜（导出 > 草稿 > 激活（须带版本号） > 修复）
        if "导出" in task or "专属地图" in task:
            return await _export(state, repo, amap_tools, writer)
        candidates = state.get("_candidates")
        if candidates and any(k in task for k in ("排草稿", "排行程", "从零", "生成行程", "安排行程")):
            return await _draft(candidates, task, state, repo, draft_worker, amap_tools, writer,
                                checker_audit, transport_audit)
        if ("激活" in task or "切换" in task) and re.search(r"v_[0-9a-f]+", task):
            return await _activate(task, state, repo)
        if not version:
            return "还没有行程。先发一份行程给我解析，或先派探索找地点。", {}
        writer({"event": "agent_progress", "agent": "planner", "message": "生成修复方案"})
        return await _fix(version, task, repo, graph, writer, amap_tools)

    return handle


async def _draft(candidates: dict, task: str, state: dict, repo, draft_worker, amap_tools, writer,
                 checker_audit=None, transport_audit=None) -> tuple[str, dict]:
    """从候选清单排草稿：模型排行程 -> 规则复核一轮 -> 存为草稿版本并设为当前。"""
    import json as _json

    trip_id = state.get("trip_id")
    if not trip_id:
        return "还没有行程。先新建一个行程再排。", {}
    writer({"event": "agent_progress", "agent": "planner", "message": "按候选清单排草稿"})
    today = dt.date.today()
    profile = state.get("_profile") or {}
    context = (
        "<候选清单（已对齐高德编号）>\n"
        + _json.dumps(candidates, ensure_ascii=False)
        + "\n</候选清单>\n"
        + f"<用户要求>\n{task}\n</用户要求>\n"
        + f"<今天>\n{rdates.describe(today)}\n</今天>\n"
        + (f"<旅行者画像>\n{_json.dumps(profile, ensure_ascii=False)}\n</旅行者画像>\n" if profile else "")
        + "请从候选清单排出新行程（用「从候选清单排新行程」的规则）。"
    )
    try:
        result = await draft_worker.ainvoke(
            {"messages": [
                {"role": "system", "content": load_prompt("planner")},
                {"role": "user", "content": context},
            ]},
            config={"recursion_limit": recursion_for(BUDGETS["planner"])},
        )
    except GraphRecursionError:
        return ("排程未能完成：模型陷入了重复查询，已自动停止（未产生错误数据）。"
                "请重试一次，或精简候选清单后再试。"), {}
    msg = result["messages"][-1]
    text = msg.text if isinstance(getattr(msg, "text", None), str) else str(msg.content)
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0]
    try:
        out = json.loads(text.strip())
    except json.JSONDecodeError:
        return "排程失败：模型没有返回合法结果，请重试或调整候选。", {}
    versions = out.get("versions") or []
    if not versions or not versions[0].get("itinerary"):
        return "排程失败：没有产出有效行程。", {}

    cand = versions[0]
    it = cand["itinerary"]
    # 日期兜底：没给日期按今天起连排；星期由代码重算
    for i, d in enumerate(it.get("days", [])):
        dv = rdates.parse_iso(d.get("date"))
        if dv is None:
            dv = today + dt.timedelta(days=i)
            d["date"] = dv.isoformat()
        d["weekday"] = rdates.weekday_str(dv)
    # 地点名清洗：模型会把预约提醒拼进名字，代码兜底
    await _sanitize_stop_names(it, amap_tools)
    # 硬性裁剪：每天景点最多 4 个（必去全保，其余按顺序补足；超出的移入 notes）。
    # 模型反复想"全都排下"，这里用代码保证慢节奏不变满。
    cut: list[str] = []
    for d in it.get("days", []):
        stops = d.get("stops") or []
        attr_idx = [i for i, s in enumerate(stops) if s.get("kind") == "attraction"]
        if len(attr_idx) <= 4:
            continue
        must_idx = [i for i in attr_idx if stops[i].get("must_keep")]
        other_idx = [i for i in attr_idx if i not in must_idx]
        keep_idx = set(must_idx) | set(other_idx[:max(0, 4 - len(must_idx))])
        kept, day_cut = [], []
        for i, s in enumerate(stops):
            if i in attr_idx and i not in keep_idx:
                day_cut.append(s.get("name", ""))
            else:
                kept.append(s)
        d["stops"] = kept
        cut.extend(f"{d.get('date', '')} {n}" for n in day_cut)
    if cut:
        it.setdefault("notes", []).append(
            "以下候选因当天超排未能排入（建议删除或再加一天）：" + "；".join(cut[:6]))
    # 坐标兜底：从候选清单按名称继承，仍缺的按编号查高德
    cand_parent = {"days": [{"stops": (candidates.get("candidates") or []) + (candidates.get("meals") or [])}]}
    await _restore_stop_locations(it, cand_parent, amap_tools)

    # 规则复核一轮；有违规就让模型带着违规项修一次
    violations = await _validate_itinerary(it, {}, amap_tools, repo, state.get("version_id") or "")
    if violations:
        writer({"event": "agent_progress", "agent": "planner", "message": f"复核发现 {len(violations)} 个问题，修订中"})
        fix_context = context + "\n<上一次草稿的问题，逐条修掉>\n" + "\n".join(f"- {v}" for v in violations) \
            + "\n<上一次草稿>\n" + _json.dumps(it, ensure_ascii=False) + "\n</上一次草稿>"
        result2 = await draft_worker.ainvoke(
            {"messages": [
                {"role": "system", "content": load_prompt("planner")},
                {"role": "user", "content": fix_context},
            ]},
            config={"recursion_limit": recursion_for(BUDGETS["planner"])},
        )
        msg2 = result2["messages"][-1]
        text2 = msg2.text if isinstance(getattr(msg2, "text", None), str) else str(msg2.content)
        if "```json" in text2:
            text2 = text2.split("```json", 1)[1].split("```", 1)[0]
        try:
            out2 = json.loads(text2.strip())
            cand2 = (out2.get("versions") or [{}])[0]
            if cand2.get("itinerary"):
                it = cand2["itinerary"]
                for i, d in enumerate(it.get("days", [])):
                    dv = rdates.parse_iso(d.get("date"))
                    if dv is None:
                        dv = today + dt.timedelta(days=i)
                        d["date"] = dv.isoformat()
                    d["weekday"] = rdates.weekday_str(dv)
                violations = await _validate_itinerary(it, {}, amap_tools, repo, state.get("version_id") or "")
        except json.JSONDecodeError:
            pass

    n = len(await repo.list_versions(trip_id)) + 1
    label = f"规划{n}·{(cand.get('label') or '新行程')}"
    version_id = await repo.save_version(trip_id, it, label=label[:30], source="planner")
    updates = {"current_version_id": version_id}
    days = it.get("days") or []
    if days:
        updates["start_date"] = days[0].get("date")
        updates["end_date"] = days[-1].get("date")
    await repo.update_trip(trip_id, **updates)
    # 草稿先推给前端：时间线立刻显示草稿，不用等体检和修复（用户反馈等待过长）
    writer({"event": "version", "version_id": version_id, "label": label,
            "state": "草稿已生成，正在体检……"})

    stops_total = sum(len(d.get("stops") or []) for d in days)
    lines = [f"草稿已排好并设为当前版本（{version_id}，{label}）：{len(days)} 天 {stops_total} 个地点。"]
    for d in days:
        names = "、".join(s.get("name", "") for s in d.get("stops", []))
        lines.append(f"- {d.get('date')}（{d.get('weekday')}）：{names}")
    if violations:
        lines.append(f"复核提示：还有 {len(violations)} 项待确认（{violations[0][:60]}…），体检会进一步核实。")

    # 排完就查：直接对新版本跑核查和交通体检（代码保证，不依赖入口派发）。
    # 发 agent_start/end 事件：前端显示进度，回归也能识别体检发生过。
    if checker_audit and transport_audit:
        # 顺序固定为：草稿 → 核查 → 交通 → （入口再派）规划修复。三个动作分先后，
        # 每个开始时前端计时归零，对应 agent_start 事件。
        new_version = await repo.get_version(version_id)
        writer({"event": "agent_start", "agent": "checker", "task": "草稿体检"})
        checker_summary, _ = await checker_audit(new_version, writer)
        writer({"event": "agent_end", "agent": "checker"})
        writer({"event": "agent_start", "agent": "transport", "task": "草稿体检"})
        transport_summary, _ = await transport_audit(new_version, writer, repo, amap_tools)
        writer({"event": "agent_end", "agent": "transport"})
        # 体检完成再推一次：时间线上的风险标记和天气补上
        n_risks = len(await repo.list_risks(version_id))
        writer({"event": "version", "version_id": version_id, "label": label,
                "state": f"体检完成：{n_risks} 条风险"})
        lines.append("")
        lines.append(checker_summary[:600])
        lines.append(transport_summary[:400])
    lines.append("以上是草稿的体检结果。接下来自动修复发现的风险，修好的方案会推送到行程栏。")
    return "\n".join(lines)[:1800], {"active_version_id": version_id}


async def _fix(version: dict, task: str, repo, graph, writer, amap_tools) -> tuple[str, dict]:
    itinerary = version["itinerary"]
    evidence = await repo.list_evidence(version["id"])
    # 证据卡按 poi_id / 名称双索引，方便规划匹配
    ev_index: dict = {}
    trip = await repo.get_trip(version["trip_id"])
    stops_flat = [s for d in itinerary.get("days", []) for s in d.get("stops", [])]
    for s in stops_flat:
        card = evidence.get(s.get("stop_id")) or {}
        if s.get("poi_id"):
            ev_index[s["poi_id"]] = card
        ev_index[s["name"]] = card
    risks = await repo.list_risks(version["id"])
    risk_lines = [
        f"- [{r['risk']['level']}|{r['risk']['kind']}] {r['risk']['date'] or ''} {r['risk']['title']}：{r['risk']['detail'][:80]}"
        for r in risks if not r["resolved"]
    ] or ["（没有已记录的风险，按用户要求修改）"]

    context = (
        "<当前行程>\n" + json.dumps(itinerary, ensure_ascii=False, default=str) + "\n</当前行程>\n"
        "<证据卡：营业时间与预约>\n" + json.dumps(
            {k: {"hours": (v.get("hours") or {}).get("raw_text"),
                 "seasons": (v.get("hours") or {}).get("seasons"),
                 "booking": v.get("booking_required")} for k, v in ev_index.items() if v},
            ensure_ascii=False, default=str) + "\n</证据卡>\n"
        "<要修复的风险>\n" + "\n".join(risk_lines) + "\n</要修复的风险>\n"
        f"用户要求：{task}\n"
        "请产出修复后的版本。"
    )
    final = await graph.ainvoke({
        "context": context, "instructions": [], "candidates": [], "round": 0,
        "evidence": ev_index, "version_id": version["id"],
    }, config={"recursion_limit": 40})

    candidates = [c for c in final.get("candidates", []) if c.get("itinerary")][:MAX_FIX_PLANS]   # 除草稿外最多 2 个方案（用户要求）
    if not candidates:
        return "规划没能产出可用的修改版本，请换个说法再试（比如指定要修哪条风险）。", {}

    # 入库并逐个推送：每个方案保存（含继承天气与轻量体检）后，
    # 立即设为当前版本并推送 version 事件——用户在行程栏看着方案一个个出现。
    n_base = len(await repo.list_versions(version["trip_id"]))
    lines = [f"产出了 {len(candidates)} 个方案，已按顺序推送到行程栏："]
    last_vid = version["id"]
    for i, cand in enumerate(candidates, 1):
        it = cand["itinerary"]
        # 星期由代码重算一遍，不信任模型
        for d in it.get("days", []):
            dv = rdates.parse_iso(d.get("date"))
            if dv:
                d["weekday"] = rdates.weekday_str(dv)
        # 地点名清洗（修复模式的模型同样会把说明拼进名字）
        await _sanitize_stop_names(it, amap_tools)
        # 坐标兜底：从父版本同名地点继承，仍缺的按编号查高德
        await _restore_stop_locations(it, version.get("itinerary"), amap_tools)
        # 命名：替换草稿时叫"最佳方案"，否则按顺序叫"规划N"
        if version.get("source") == "planner":
            label = f"最佳方案·{cand.get('label', '方案')}"[:30]
        else:
            label = f"规划{n_base + i}·{cand.get('label', '方案')}"[:30]
        vid = await repo.save_version(version["trip_id"], it, label=label,
                                      source="planner", parent_version_id=version["id"])
        await repo.copy_weather_days(version["id"], vid)   # 天气随版本继承
        # 轻量体检：规则用代码跑，预约和天气从父版本继承——
        # 让每个版本都有自己的风险数据，切换版本时标记和天气都能跟着显示。
        await _audit_fix_version(repo, amap_tools, version, vid, it, evidence, writer)
        await repo.update_trip(version["trip_id"], current_version_id=vid)
        last_vid = vid
        remaining = len(cand.get("violations") or [])
        solved = "、".join(cand.get("solved") or []) or "见 notes"
        state_txt = "已通过规则复核" if not remaining else f"还有 {remaining} 项未自动消除（已如实标注在行程栏）"
        lines.append(
            f"- {vid}（{label}）：解决了 {solved}"
            + (f"；仍有 {remaining} 项模型无法自动消除的项目，已在行程栏如实标注（是否可修由用户判断）"
               if remaining else "，已通过规则复核"))
        if cand.get("notes"):
            lines.append(f"  思路：{cand['notes'][:80]}")
        writer({"event": "version", "version_id": vid, "label": label,
                "solved": solved, "state": state_txt})
    # 行程栏只保留规划产出（用户要求：最后只剩一个规划模块）。
    # 在全部方案推送完之后删父版本——多方案时不影响后续方案的天气/风险继承。
    # 父版本是被替换的草稿（planner）或解析版（parser）都删；只有规划产出会留下。
    if version.get("source") in ("planner", "parser"):
        await repo.delete_version(version["id"])
    lines.append("行程栏当前显示的就是最佳方案；要调整或导出到高德随时说。")

    return "\n".join(lines)[:1200], {"active_version_id": last_vid}


async def _audit_fix_version(repo, amap_tools, parent_version: dict, fix_version_id: str,
                             it: dict, evidence: dict, writer) -> None:
    """修复版本的轻量体检（不联网、不调模型）：

    - 日程/节奏/折返规则用代码重跑（行程改了，这些结论会变）；
    - 预约和天气类风险从父版本按地点名继承（重排不改变预约要求与天气）。
    产出以 found_by=planner 存库，父版本的风险不受影响。
    """
    risks: list[dict] = []
    legs_all: list[dict] = []

    # 父版本：地点编号 -> 名称（供风险继承时映射 stop_id）
    parent_stops = {s.get("stop_id"): s.get("name", "")
                    for d in parent_version["itinerary"].get("days", [])
                    for s in d.get("stops", [])}

    for day in it.get("days", []):
        stops = day.get("stops") or []
        day_date = rdates.parse_iso(day.get("date"))
        if not day_date:
            continue
        # 日程规则（闭馆/时段外/停止检票）：营业时间结构按地点名从父版本证据卡取
        for s in stops:
            hours = _hours_by_name(evidence, s)
            if hours:
                risks.extend(rsched.schedule_risks(
                    {"stop_id": s.get("stop_id"), "name": s.get("name", ""),
                     "start": s.get("start")}, day_date, hours))
        # 路段耗时（改了顺序要重算）
        legs: list[dict] = []
        for a, b in zip(stops, stops[1:]):
            if not (a.get("location") and b.get("location")):
                continue
            leg = {"from_stop_id": a.get("stop_id"), "to_stop_id": b.get("stop_id"),
                   "duration_min": None, "distance_m": None}
            try:
                raw = await amap_tools["measure_distance"](
                    origins=a["location"], destination=b["location"])
                data = json.loads(raw)
                if isinstance(data, list) and data:
                    leg["distance_m"] = data[0].get("distance_m")
                    leg["duration_min"] = data[0].get("duration_min")
            except Exception:  # 详情查询失败不阻断流程，地点保留"待确认"
                pass
            legs.append(leg)
        legs_all.extend(legs)
        risks.extend(pace_risks(stops, legs, day_date))
        risks.extend(zigzag_risks(stops, day_date, legs))

    # 继承父版本的预约/天气风险，映射到修复版的新 stop_id。
    # 规划常给地点名加括号后缀（"国博（只看古代中国展厅…）"），所以用"一方包含另一方"来匹配，
    # 同一个父地点只映射一次；映射不上的保留原 stop_id（宁可挂错也不丢风险）。
    fix_stops = [s for d in it.get("days", []) for s in d.get("stops", [])]
    taken: set = set()

    def _match(parent_name: str) -> str | None:
        best = None
        for s in fix_stops:
            n = s.get("name", "")
            if s.get("stop_id") in taken or not n or not parent_name:
                continue
            if n == parent_name or n.startswith(parent_name) or parent_name.startswith(n):
                if best is None or abs(len(n) - len(parent_name)) < abs(len(best[1]) - len(parent_name)):
                    best = (s.get("stop_id"), n)
        if best:
            taken.add(best[0])
            return best[0]
        return None

    seen_keys: set = set()
    for r in await repo.list_risks(parent_version["id"]):
        pr = dict(r["risk"])
        dup_key = (pr["kind"], pr.get("date"))
        if dup_key in seen_keys:
            continue   # 继承链去重：同类型同日期的风险只保留一条
        seen_keys.add(dup_key)
        if pr["kind"] == "booking_missing":
            mapped = [_match(parent_stops.get(sid, "")) or sid for sid in pr.get("stop_ids", [])]
            risks.append({**pr, "stop_ids": mapped})
        elif pr["kind"] == "weather":
            risks.append(pr)   # 日期级风险，直接继承

    # 证据卡随地点继承：预约要求不因重排而变。不继承的话，修复版没有体检数据，
    # "出发前待办"会被迫整份重跑核查（已踩坑：换过方案后问待办又核査了 114 秒）。
    # 注意：这里的 evidence 是原始表（父 stop_id -> 卡），先换算成 poi_id/名称两张索引。
    # 匹配顺序：poi_id 精确（稳定）→ 名称精确 → 名称前缀（模型爱加尾巴）。
    # 匹配不上的新地点（如用户换的替代点）如实不继承——待办清单会把它们列为未核实。
    parent_poi_card: dict = {}
    parent_name_card: dict = {}
    for d in parent_version["itinerary"].get("days", []):
        for ps in d.get("stops", []):
            card = evidence.get(ps.get("stop_id"))
            if not card:
                continue
            if ps.get("poi_id"):
                parent_poi_card[ps["poi_id"]] = card
            if ps.get("name"):
                parent_name_card[ps["name"].strip()] = card
    new_cards: dict = {}
    for s in fix_stops:
        if not s.get("stop_id"):
            continue
        n = (s.get("name") or "").strip()
        card = parent_poi_card.get(s.get("poi_id")) or parent_name_card.get(n)
        if card is None and n:
            for pn, pc in parent_name_card.items():
                if pn.startswith(n) or n.startswith(pn):
                    card = pc
                    break
        if card:
            new_cards[s["stop_id"]] = card
    if new_cards:
        await repo.save_evidence(fix_version_id, new_cards)

    await repo.save_legs(fix_version_id, legs_all)
    await repo.save_risks(fix_version_id, "planner", risks)
    writer({"event": "agent_progress", "agent": "planner",
            "message": f"修复版本轻量体检完成（{len(risks)} 条）"})


def _hours_by_name(evidence: dict, stop: dict) -> dict | None:
    """按名称（其次 poi_id）从证据卡里取营业时间结构。"""
    name = stop.get("name", "")
    for key in (stop.get("poi_id"), name):
        card = evidence.get(key)
        if card and card.get("hours"):
            return card["hours"]
    for _, card in evidence.items():
        if name and name in ((card.get("hours") or {}).get("raw_text") or ""):
            return card["hours"]
    return None


async def _activate(task: str, state: dict, repo) -> tuple[str, dict]:
    """用户说"选这个版本"：从任务里找版本号。"""
    import re
    trip_id = state.get("trip_id")
    m = re.search(r"(v_[0-9a-f]+)", task)
    if not m:
        return "请告诉我要激活哪个版本（版本号形如 v_xxxx，面板上能看到）。", {}
    vid = m.group(1)
    version = await repo.get_version(vid)
    if not version or version["trip_id"] != trip_id:
        return f"没有找到版本 {vid}，或它不属于当前行程。", {}
    await repo.update_trip(trip_id, current_version_id=vid)
    return f"已切换到 {vid}（{version['label']}）。", {"active_version_id": vid}


async def _export(state: dict, repo, amap_tools, writer) -> tuple[str, dict]:
    """导出专属地图：每个点必须带 poiId；缺的对齐不上的就跳过并说明。"""
    version_id = state.get("active_version_id")
    version = await repo.get_version(version_id) if version_id else None
    if not version:
        return "还没有行程可导出。", {}
    it = version["itinerary"]
    trip = await repo.get_trip(version["trip_id"])
    writer({"event": "agent_progress", "agent": "planner", "message": "生成高德专属地图"})
    line_list = []
    skipped: list[str] = []
    for day in it.get("days", []):
        points = []
        for s in day.get("stops", []):
            if not s.get("poi_id"):
                skipped.append(s.get("name", ""))
                continue
            loc = (s.get("location") or "").split(",")
            if len(loc) != 2:
                skipped.append(s.get("name", ""))
                continue
            points.append({"name": s["name"], "lon": float(loc[0]),
                           "lat": float(loc[1]), "poiId": s["poi_id"]})
        if points:
            line_list.append({"title": f"{day.get('date', '')} {day.get('weekday', '')}".strip(),
                              "pointInfoList": points})
    if not line_list:
        return "行程里的地点都没有对上高德编号，导出不了。先让我重新解析一次。", {}
    try:
        link = await amap_tools["personal_map"](
            orgName=(trip.get("title") or "旅行行程")[:20], lineList=line_list)
    except Exception as e:
        return f"导出失败：{e}", {}
    note = (f"（有 {len(skipped)} 个地点没对上高德编号，未包含：{'、'.join(skipped[:5])}）"
            if skipped else "")
    return (f"专属地图已生成。\n"
            f"【必须原样转发给用户，一个字符都不能改，否则页面无法生成二维码】\n{link}\n"
            f"请把上面这行链接原样放进你的回复里。{note}"), {}
