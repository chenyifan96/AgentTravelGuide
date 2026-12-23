"""把功能 Agent 包成入口 Agent 的派发工具。

工具负责：准备输入、运行功能 Agent、把完整结果存库，只把摘要交回入口
（设计第 6 节）。handler 统一签名：
    async def handle(task: str, state: dict, writer) -> (摘要, 状态更新)

动作复杂的 handler（如 planner）可多收一个 action 参数：
    async def handle(task: str, state: dict, writer, action: str = "") -> ...
由入口在工具调用里显式选动作，比任务描述的关键字匹配可靠
（"选""修"这类字在中文任务描述里歧义太多，已三次踩坑）。
"""

from __future__ import annotations

import inspect
import logging
from typing import Annotated, Any, Awaitable, Callable

from langchain.messages import ToolMessage
from langchain.tools import InjectedToolCallId, ToolRuntime, tool
from langgraph.config import get_stream_writer
from langgraph.types import Command

from travel_guard.agents.entry import EntryState

log = logging.getLogger(__name__)

Handler = Callable[..., Awaitable[tuple[str, dict]]]


def dispatch_tool(name: str, description: str, handler: Handler, action_values: str = ""):
    """构造一个派发工具。入口 Agent 的工具列表里只能有这些（设计硬规则 2）。

    action_values 非空时，工具带一个 action 参数让入口显式选动作，
    handler 按 action 路由。
    """
    takes_action = "action" in inspect.signature(handler).parameters

    @tool(name, description=description)
    async def run(
        task: str,
        runtime: ToolRuntime[None, EntryState],
        tool_call_id: Annotated[str, InjectedToolCallId],
        action: str = "",
    ) -> Command:
        writer = get_stream_writer()
        try:
            # dispatch 事件：标记"入口新派发了一个任务"，前端据此重置等待计时
            # （planner 内部自动调核查/交通时不会经过这里，属于同一轮）
            writer({"event": "dispatch", "agent": name, "task": task})
        except Exception:  # 非流式调用时没有 writer
            pass
        try:
            writer({"event": "agent_start", "agent": name, "task": task})
        except Exception:  # 非流式调用时没有 writer
            pass
        try:
            if takes_action:
                summary, state_update = await handler(task, dict(runtime.state), writer, action=action)
            else:
                summary, state_update = await handler(task, dict(runtime.state), writer)
        except Exception as e:
            log.exception("功能 Agent %s 执行失败", name)
            summary = f"{name} 执行失败：{type(e).__name__}: {e}"
            state_update = {}
        try:
            writer({"event": "agent_end", "agent": name, "summary": summary[:200]})
        except Exception:
            pass
        return Command(update={
            **state_update,
            "messages": [ToolMessage(content=summary, tool_call_id=tool_call_id)],
        })

    run.__name__ = name
    return run
