"""历史整理：之前各轮的用户消息只留原话（记忆体系设计方案第 3 节）。

每轮的用户消息开头都带一段 <上下文>，不处理的话它会一直留在历史里，每轮重复一份
（实测占历史的 27%）。这里把之前各轮的用户消息就地改成只剩“用户消息”下面的原话。

纯代码，不调模型。挂在入口 Agent 的 before_agent 上：每次运行（一轮）开头执行一次。
返回的状态更新走和派发工具的 Command(update=…) 同一条通道，随本轮的检查点保存；
不依赖 request.override（实测异步路径下那种覆盖不完全可靠）。

不动的东西：本轮的消息（模型这一轮要用它的上下文块）、工具调用和结果、系统注入的提醒。
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.messages import HumanMessage

# 零派发兜底注入的提醒以它开头。它不是新的一轮，并入它所在的那一轮
NUDGE_PREFIX = "(系统提醒"
# 路由里拼用户消息时分隔上下文块和原话的标记：build_context_message(...) + "\n用户消息：\n" + 原话
_END_MARKER = "</上下文>\n用户消息：\n"


def is_real_user_message(message: Any) -> bool:
    """用户真正发来的消息。系统注入的提醒、助手的消息、工具结果都不算。"""
    return (getattr(message, "type", "") == "human"
            and not str(message.content).startswith(NUDGE_PREFIX))


def split_turns(messages: list) -> list[list]:
    """按真实用户消息切轮。第一条用户消息之前的内容（正常不会有）归入第一轮。"""
    turns: list[list] = [[]]
    has_user = False                 # 当前轮里是否已经有真实的用户消息
    for m in messages:
        if is_real_user_message(m) and has_user:
            turns.append([])         # 当前轮已有一条用户消息：再遇到就开新一轮
            has_user = False
        turns[-1].append(m)
        if is_real_user_message(m):
            has_user = True
    return turns


def strip_context(message: Any) -> str | None:
    """用户消息去掉开头的上下文块和图片之后剩下的原话。不需要改的返回 None。

    已经只剩原话、没带上下文块、是系统提醒或不是用户消息，都返回 None。所以重复执行没有副作用。
    """
    if not is_real_user_message(message):
        return None
    content = message.content
    if isinstance(content, list):        # 带图片的消息：只取文字块
        text = "".join(b.get("text", "") for b in content if isinstance(b, dict))
    else:
        text = content
    if _END_MARKER not in text:
        return None
    return text.split(_END_MARKER, 1)[1]


def tidy_updates(messages: list) -> list[HumanMessage]:
    """算出这次整理要做的改写。只动之前各轮；同编号的消息会被就地替换，顺序不变。"""
    updates: list[HumanMessage] = []
    for turn in split_turns(messages)[:-1]:
        for m in turn:
            plain = strip_context(m)
            # 没有编号的消息不能改写（会被当成新消息追加进去），跳过
            if plain is not None and getattr(m, "id", None):
                updates.append(HumanMessage(id=m.id, content=plain))
    return updates


class TidyHistoryMiddleware(AgentMiddleware):
    """入口 Agent 的历史整理。每轮开头跑一次，纯代码。"""

    def before_agent(self, state, runtime) -> dict | None:
        updates = tidy_updates((state or {}).get("messages") or [])
        return {"messages": updates} if updates else None

    async def abefore_agent(self, state, runtime) -> dict | None:
        return self.before_agent(state, runtime)
