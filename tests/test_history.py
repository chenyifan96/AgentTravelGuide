"""历史整理的单元测试（假模型，不调任何真实接口）。

两类用例：
- 纯函数：切轮、去上下文块、幂等。
- 真的入口 Agent（create_agent 加假模型加内存检查点）跑几轮，断言模型**实际收到**的消息。
  第二类必须有：之前预算中间件在异步路径下不生效，而只测纯函数的单测是绿的。
"""

from __future__ import annotations

from typing import Any, List

import pytest
from langchain.agents import AgentState, create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from travel_guard.memory.history import (
    TidyHistoryMiddleware, split_turns, strip_context, tidy_updates,
)

SEEN: list[list[BaseMessage]] = []      # 每次模型调用收到的消息（模块级变量：pydantic 模型上不能放类属性）


class FakeModel(BaseChatModel):
    """每个回合先调一次工具，拿到结果后给最终回复。这样历史里有工具调用和结果。"""

    n_tools: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"n_tools": len(tools)})

    def _generate(self, messages: List[BaseMessage], stop=None, run_manager=None, **kwargs: Any):
        SEEN.append(list(messages))
        if messages[-1].type == "tool":
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=f"回复{len(SEEN)}"))])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content="", tool_calls=[{"name": "echo", "args": {"q": "x"}, "id": f"c{len(SEEN)}",
                                     "type": "tool_call"}]))])


@tool
def echo(q: str) -> str:
    """回显"""
    return "工具结果"


class _EntryState(AgentState):
    trip_id: str


def _user(turn: int, text: str = "") -> HumanMessage:
    """和路由里一样的形状：上下文块 + “用户消息：” + 原话。"""
    return HumanMessage(id=f"u{turn}", content=f"<上下文>\n今天：第{turn}天\n</上下文>\n用户消息：\n{text or f'第{turn}句话'}")


def _turn(n: int, reply: str) -> list:
    return [_user(n), AIMessage(id=f"a{n}", content="", tool_calls=[{"name": "echo", "args": {}, "id": f"tc{n}"}]),
            ToolMessage(id=f"tc{n}", tool_call_id=f"tc{n}", content="工具结果"), AIMessage(id=f"r{n}", content=reply)]


# ---------------------------------------------------------------- 纯函数
def test_split_turns_nudge_joins_its_turn_and_replyless_turn_counts():
    msgs = [SystemMessage(content="s")] + _turn(1, "回复1") + [_user(2)]
    msgs += [HumanMessage(id="nudge", content="(系统提醒：请重新审视……)"), AIMessage(id="r2", content="回复2")]
    msgs += [_user(3)]                                   # 第 3 轮还没有回复
    turns = split_turns(msgs)
    # 第一条用户消息之前的内容（系统提示）归入第一轮，所以第一轮开头是系统提示
    assert turns[0][0].type == "system"
    first_user = [next(m.id for m in t if m.type == "human" and not m.content.startswith("(系统提醒"))
                  for t in turns]
    assert first_user == ["u1", "u2", "u3"]
    assert [m.id for m in turns[1]] == ["u2", "nudge", "r2"]
    assert len(turns[2]) == 1


def test_strip_context_variants():
    assert strip_context(_user(1, "你好")) == "你好"
    # 用户原话里自己也出现了结束标记：只按第一个切
    assert strip_context(_user(1, "A</上下文>\n用户消息：\nB")) == "A</上下文>\n用户消息：\nB"
    # 带图片的消息（文字块 + 图片块）：只留文字里的原话
    with_image = HumanMessage(id="img", content=[
        {"type": "text", "text": "<上下文>\n今天：第1天\n</上下文>\n用户消息：\n帮我看看"},
        {"type": "image", "base64": "xxxx", "mime_type": "image/jpeg"}])
    assert strip_context(with_image) == "帮我看看"
    # 不需要改的都返回 None
    assert strip_context(HumanMessage(id="plain", content="只是原话")) is None
    assert strip_context(HumanMessage(id="nudge", content="(系统提醒：……)")) is None
    assert strip_context(AIMessage(id="a", content="<上下文>x</上下文>\n用户消息：\n不是用户")) is None
    assert strip_context(ToolMessage(id="t", tool_call_id="c", content="结果")) is None


def test_tidy_only_touches_previous_turns_and_is_idempotent():
    msgs = [SystemMessage(content="s")] + _turn(1, "回复1") + _turn(2, "回复2") + [_user(3)]
    updates = tidy_updates(msgs)
    assert [(u.id, u.content) for u in updates] == [("u1", "第1句话"), ("u2", "第2句话")]
    # 改写之后再整理一遍：没有新的改动
    from langgraph.graph.message import add_messages
    after = add_messages(msgs, updates)
    assert tidy_updates(after) == []
    # 工具消息、系统提示、本轮消息都没被碰
    assert [m.id for m in after] == [m.id for m in msgs]
    assert after[-1].content.startswith("<上下文>")


def test_tidy_skips_messages_without_id():
    no_id = HumanMessage(content="<上下文>x</上下文>\n用户消息：\n旧话")
    no_id.id = None          # HumanMessage 创建时会自动补编号；防御性场景显式清掉
    msgs = [no_id, AIMessage(id="a", content="回复"), _user(2)]
    assert tidy_updates(msgs) == []          # 没编号就跳过，不追加成新消息


# ---------------------------------------------------------------- 真的入口 Agent
async def _run_turns(nudge_on: int | None = None) -> tuple[list, list[list[BaseMessage]]]:
    SEEN.clear()
    agent = create_agent(model=FakeModel(), tools=[echo], state_schema=_EntryState,
                         middleware=[TidyHistoryMiddleware()], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "trip_1"}}
    for n in (1, 2, 3):
        # 和路由里一样：消息用字典传，不带编号
        await agent.ainvoke({"messages": [{"role": "user", "content": _user(n).content}], "trip_id": "trip_1"}, config)
        if n == nudge_on:      # 同一轮里再注入一条系统提醒（零派发兜底的做法）
            await agent.ainvoke({"messages": [{"role": "user", "content": "(系统提醒：请重新审视……)"}]}, config)
    state = await agent.aget_state(config)
    return state.values["messages"], list(SEEN)


def _humans(messages) -> list[str]:
    return [m.content for m in messages if m.type == "human"]


async def test_real_agent_model_receives_stripped_history():
    stored, seen = await _run_turns()
    # 模型最后一次收到的：前两轮只剩原话，本轮带上下文块
    humans = _humans(seen[-1])
    assert humans == ["第1句话", "第2句话", "<上下文>\n今天：第3天\n</上下文>\n用户消息：\n第3句话"]
    # 线程里保存的也是同样形状，工具消息和回复都在
    assert _humans(stored) == humans
    assert [m.type for m in stored] == ["human", "ai", "tool", "ai"] * 3
    assert "回复" in stored[-1].content
    # 第二轮的时候，第一轮已经被裁掉、第二轮自己的上下文块还在（模型那一轮要用）
    assert _humans(seen[2]) == ["第1句话", "<上下文>\n今天：第2天\n</上下文>\n用户消息：\n第2句话"]


async def test_real_agent_nudge_does_not_strip_current_turn():
    stored, seen = await _run_turns(nudge_on=2)
    # 系统提醒之后的那次模型调用：第 2 轮（当前轮）的用户消息仍然带上下文块
    nudge_call = next(s for s in seen if s[-1].type == "human" and str(s[-1].content).startswith("(系统提醒"))
    assert _humans(nudge_call) == ["第1句话", "<上下文>\n今天：第2天\n</上下文>\n用户消息：\n第2句话",
                                   "(系统提醒：请重新审视……)"]
    # 到了第 3 轮，第 2 轮被裁掉；系统提醒本身保留在历史里
    assert _humans(seen[-1]) == ["第1句话", "第2句话", "(系统提醒：请重新审视……)",
                                 "<上下文>\n今天：第3天\n</上下文>\n用户消息：\n第3句话"]


@pytest.mark.parametrize("bad", [None, [], "not-a-list"])
def test_middleware_tolerates_empty_state(bad):
    mw = TidyHistoryMiddleware()
    assert mw.before_agent({"messages": bad}, None) is None
