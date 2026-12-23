"""工具预算中间件的单元测试（假模型，不调任何真实接口）。

复现生产事故的形态：模型永远在调工具"停不下来"。
预算中间件应保证：软线提醒、硬线收走工具强制收尾，最终正常结束而不是崩在递归上限。
"""

from __future__ import annotations

from typing import Any, List

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import ToolRetryMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain.tools import tool
from langgraph.errors import GraphRecursionError

from travel_guard.agents.budget import ToolBudgetMiddleware, recursion_for


SEEN_SYSTEMS: list[str] = []   # 收集每轮模型看到的系统提示（pydantic 模型类属性会变成实例字段，不能放类上）


class FakeModel(BaseChatModel):
    """可编程行为的假模型。

    - runaway：只要手里还有工具就一直调用（复现生产事故形态）；
      工具被收走（bind_tools 传空）后输出最终结果。
    - cooperative：看到"请开始收尾"的提醒就主动收尾。
    """

    behavior: str = "runaway"
    n_tools: int = 0


    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"n_tools": len(tools)})

    def _generate(self, messages: List[BaseMessage], stop=None, run_manager=None, **kwargs: Any):
        used = sum(len(m.tool_calls) for m in messages if isinstance(m, AIMessage))
        system = str(messages[0].content)
        SEEN_SYSTEMS.append(system)
        if self.n_tools == 0:  # 工具被收走：只能给最终结果
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content='{"result": "基于已收集信息的最终结果"}'))])
        if self.behavior == "cooperative" and "请开始收尾" in system:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content='{"result": "提醒后主动收尾"}'))])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content="", tool_calls=[{"name": "echo", "args": {"q": f"q{used + 1}"},
                                     "id": f"c{used + 1}", "type": "tool_call"}]))])


@tool
def echo(q: str) -> str:
    """回显查询"""
    return f"result {q}"


def run_agent(behavior: str, hard: int, soft: int | None = None):
    """跑一个带预算的 Agent，返回 (模型调用次数, 最后一条消息, 系统提示序列)。"""
    SEEN_SYSTEMS.clear()
    agent = create_agent(
        model=FakeModel(behavior=behavior),
        tools=[echo],
        middleware=[ToolBudgetMiddleware(name="测试", hard=hard, soft=soft)],
    )
    recursion = recursion_for(hard)
    steps, model_calls, last = 0, 0, None
    for chunk in agent.stream({"messages": [{"role": "user", "content": "x"}]},
                              stream_mode="updates",
                              config={"recursion_limit": recursion}):
        steps += 1
        for upd in chunk.values():
            msgs = (upd or {}).get("messages") or []
            for m in msgs:
                if isinstance(m, AIMessage):
                    last = m
                    if m.tool_calls:
                        model_calls += 1
    return model_calls, last, list(SEEN_SYSTEMS), steps


def test_recursion_derived_from_budget():
    assert recursion_for(10) == 26
    assert recursion_for(15) == 36
    assert recursion_for(None) == 60


def test_runaway_model_forced_to_finish_within_budget():
    """停不下来的模型：硬线收走工具后必须正常结束，崩不了递归上限。"""
    hard = 10
    model_calls, last, systems, steps = run_agent("runaway", hard)
    assert model_calls == hard                # 硬线前每轮都带工具调用（预算=工具轮数）
    assert steps < recursion_for(hard)        # 没撞递归上限
    assert "基于已收集信息" in str(last.content)   # 硬线后模型收走了工具，输出最终结果
    assert any("工具额度已用完" in s for s in systems)  # 硬线提醒注入过


def test_cooperative_model_stops_at_soft_line():
    """配合的模型：软线提醒后就自己收尾，不耗完整预算。"""
    hard, soft = 10, 6
    model_calls, last, systems, _ = run_agent("cooperative", hard, soft)
    assert model_calls <= soft + 1            # 软线后最多再调一次
    assert "提醒后主动收尾" in str(last.content)


def test_runaway_never_crashes_recursion_even_with_big_budget():
    hard = 25
    model_calls, last, _, steps = run_agent("runaway", hard)
    assert steps < recursion_for(hard)
    assert "基于已收集信息" in str(last.content)


def test_repeat_query_warning_injected():
    """重复相同查询时注入提醒（打转识别）。"""
    run_agent("runaway", 6)
    # runaway 模型每次参数都不同（q1, q2…），不会触发重复提醒——这条只验证不抛错
    # 真正的重复注入由 HardCase 覆盖：构造一个参数恒定的模型
    class SameArgsModel(FakeModel):
        def _generate(self, messages: List[BaseMessage], stop=None, run_manager=None, **kwargs: Any):
            used = sum(len(m.tool_calls) for m in messages if isinstance(m, AIMessage))
            system = str(messages[0].content)
            SEEN_SYSTEMS.append(system)   # 子类重写后也要记轨迹
            if self.n_tools == 0:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])
            if used >= 2 and "重复" in system:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="重复提醒后收尾"))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="", tool_calls=[{"name": "echo", "args": {"q": "same"},
                                         "id": f"c{used + 1}", "type": "tool_call"}]))])

    SEEN_SYSTEMS.clear()
    agent = create_agent(model=SameArgsModel(behavior="runaway"), tools=[echo],
                         middleware=[ToolBudgetMiddleware(name="测试", hard=8, soft=3)])
    out = agent.invoke({"messages": [{"role": "user", "content": "x"}]},
                       config={"recursion_limit": recursion_for(8)})
    # 重复提醒从第 3 次调用起注入；模型在硬线（工具收走）后收尾
    assert any("重复了之前做过的相同查询" in s for s in SEEN_SYSTEMS)
    assert str(out["messages"][-1].content) in ("done", "重复提醒后收尾")


@pytest.mark.asyncio
async def test_runaway_async_ends_gracefully():
    """异步路径（生产路径）：工具层硬拦截生效，停不下来的模型也能优雅收尾。

    回归背景：langchain 1.7.1 异步路径下模型层的 tools 覆盖不生效，
    硬拦截由 wrap_tool_call 拒绝执行实现——工具结果里明确要求模型收尾。
    """
    from langgraph.errors import GraphRecursionError

    seen_refusal = {"tool": 0, "finish": False}

    class WrapUpModel(BaseChatModel):
        n_tools: int = 1

        @property
        def _llm_type(self):
            return "fake"

        def bind_tools(self, tools, **kwargs):
            return self.model_copy(update={"n_tools": len(tools)})

        def _generate(self, messages: List[BaseMessage], stop=None, run_manager=None, **kwargs: Any):
            last_tool = None
            for m in reversed(messages):
                if getattr(m, "type", "") == "tool":
                    last_tool = str(m.content)
                    break
            if last_tool and "预算已用完" in last_tool:
                seen_refusal["finish"] = True
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content='{"result": "基于已收集信息的收尾"}'))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="", tool_calls=[{"name": "echo", "args": {"q": "x"},
                                         "id": "c", "type": "tool_call"}]))])

    agent = create_agent(model=WrapUpModel(), tools=[echo],
                         middleware=[ToolBudgetMiddleware(name="测试", hard=2)])
    try:
        out = await agent.ainvoke({"messages": [{"role": "user", "content": "x"}]},
                                  config={"recursion_limit": recursion_for(2)})
        assert "收尾" in str(out["messages"][-1].content)
        assert seen_refusal["finish"]
    except GraphRecursionError:
        raise AssertionError("异步路径在预算内未能优雅结束（撞了递归上限）")
