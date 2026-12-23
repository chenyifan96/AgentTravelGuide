"""入口 Agent：只做看懂输入、拆分派发、兜底（设计第 5 节）。

工具列表里只能有功能 Agent 的派发工具（设计硬规则 2）。
日期和星期由代码算好放进上下文，入口不自己推算（实测模型算错过星期）。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from langchain.agents import AgentState, create_agent

from travel_guard.agents.budget import ToolBudgetMiddleware, BUDGETS
from travel_guard.agents.factory import load_prompt
from travel_guard.rules.dates import describe


class EntryState(AgentState):
    trip_id: str
    active_version_id: str | None
    # 功能 Agent 之间传递的大块数据（对入口不可见的约定键）。
    # 必须在这里声明：Command 更新未声明的键会被 LangGraph 静默丢弃。
    _candidates: dict | None
    _pending_image_ids: list[str]
    _profile: dict | None


@dataclass
class UserContext:
    user_id: str = "local"


def build_context_message(today: dt.date, trip_row: dict | None, itinerary: dict | None,
                          profile: dict | None = None) -> str:
    """每轮输入前面的上下文块。今天的日期和星期由代码算好写进去。"""
    lines = ["<上下文>", f"今天：{describe(today)}"]
    if profile:
        parts = [f"{k}：{v}" for k, v in profile.items() if v and k != "preferences"]
        if profile.get("preferences"):
            parts.append("偏好：" + "、".join(profile["preferences"]))
        if parts:
            lines.append("旅行者画像：" + "；".join(parts))
    if trip_row:
        lines.append(f"行程编号：{trip_row['id']}，标题：{trip_row['title']}")
        if itinerary:
            days = itinerary.get("days") or []
            dates = [d.get("date") for d in days if d.get("date")]
            stops_total = sum(len(d.get("stops") or []) for d in days)
            lines.append(
                f"当前版本：{trip_row.get('current_version_id') or '无'}，"
                f"{len(days)} 天 {stops_total} 个地点"
                + (f"，{dates[0]} 至 {dates[-1]}" if dates else ""))
    else:
        lines.append("当前还没有行程。用户发来行程时派给 parser；用户要从零规划时按剧本先追问再派 explorer。")
    lines.append("</上下文>")
    return "\n".join(lines)


def build_entry_agent(model, tools: list, checkpointer):
    """入口 Agent。tools 只允许放派发工具；派发次数由工具预算管。"""
    return create_agent(
        model=model,
        tools=tools,
        system_prompt=load_prompt("entry"),
        state_schema=EntryState,
        middleware=[ToolBudgetMiddleware(name="entry", hard=BUDGETS["entry"], soft=8)],
        checkpointer=checkpointer,
    )
