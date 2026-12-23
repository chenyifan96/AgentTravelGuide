"""模型工厂与功能 Agent 的通用创建。"""

from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Any, Sequence

import yaml
from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain.agents.middleware import ToolRetryMiddleware
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, PrivateAttr

from travel_guard.agents.budget import ToolBudgetMiddleware, recursion_for

log = logging.getLogger(__name__)

_PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"


@functools.lru_cache(maxsize=None)
def load_prompt(name: str) -> str:
    """读 prompts/<name>.yaml 的 prompt 字段（中文提示词，改完即生效需重启）。"""
    path = _PROMPTS_DIR / f"{name}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data["prompt"].strip()


class ThrottledChatOpenAI(ChatOpenAI):
    """带全局并发上限的对话模型（Token Plan 按档位限制并发，用户已定 2）。"""

    _limiter: Any = PrivateAttr(default=None)

    def __init__(self, **kwargs: Any) -> None:
        limiter = kwargs.pop("limiter", None)
        super().__init__(**kwargs)
        self._limiter = limiter

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if self._limiter is None:
            return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        async with self._limiter:
            return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)


def make_model(cfg, model_name: str) -> ThrottledChatOpenAI:
    """构造对话模型。所有模型走 Token Plan 专属网关。"""
    extra_body: dict[str, Any] = {}
    if model_name.startswith("qwen") and not cfg.llm_thinking:
        extra_body["enable_thinking"] = False  # 2026-12-22 实测 qwen 系列接受该参数
    import asyncio
    return ThrottledChatOpenAI(
        model=model_name,
        api_key=cfg.api_key,
        base_url=cfg.llm_base_url,
        limiter=asyncio.Semaphore(cfg.llm_max_concurrency),
        extra_body=extra_body,
        timeout=120,
        max_retries=2,
    )


def build_worker(
    model: ChatOpenAI,
    tools: Sequence,
    prompt_name: str,
    output: type[BaseModel] | None = None,
    budget: int | None = None,
):
    """功能 Agent：每次调用都从头开始，不配检查点（设计第 6 节）。

    budget 是工具预算（ToolBudgetMiddleware 管软线提醒和硬线收尾）；
    没有工具的 worker 不需要预算。
    """
    tools = list(tools)
    middleware: list = [ToolRetryMiddleware(max_retries=2, initial_delay=1.0, max_delay=30.0)]
    if budget is not None and tools:
        # plain_model：未绑定工具的裸模型，硬线时换掉绑定模型强制收尾
        middleware.insert(0, ToolBudgetMiddleware(name=prompt_name, hard=budget, plain_model=model))
    kwargs: dict[str, Any] = dict(
        model=model,
        tools=tools,
        system_prompt=load_prompt(prompt_name),
        middleware=middleware,
    )
    if output is not None:
        # 靠工具调用拿结构化结果，不依赖服务商原生 JSON 模式
        kwargs["response_format"] = ToolStrategy(output)
    return create_agent(**kwargs)


def recursion_limit_for(budget: int | None) -> int:
    """按预算推导 ainvoke 的递归上限（无预算的 worker 给 60）。"""
    from travel_guard.agents.budget import recursion_for
    return recursion_for(budget) if budget else 60
