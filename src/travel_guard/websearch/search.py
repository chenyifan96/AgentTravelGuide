"""联网搜索：百炼内置搜索（enable_search，夸克引擎）。

走 Token Plan 专属网关的 OpenAI 兼容接口，费用含在套餐里，无需单独的搜索密钥。
对核查和探索的 Agent 暴露成同一个 web_search 工具。
"""

from __future__ import annotations

import logging
from typing import Any, Callable

log = logging.getLogger(__name__)


async def build_web_search_tool(cfg, make_model) -> Callable:
    """构造 web_search 工具：基于百炼 enable_search 的联网搜索。"""
    model = make_model(cfg, cfg.llm_worker_model)
    log.info("联网搜索：百炼内置搜索（夸克引擎，模型 %s）", cfg.llm_worker_model)

    async def web_search(query: str) -> str:
        """联网搜索。返回基于网页结果、带引用来源的回答；查不到如实说明。"""
        try:
            result = await model.ainvoke([
                {"role": "system", "content": "你是联网搜索助手。基于搜索结果回答查询，"
                 "回答末尾列出引用来源的标题。搜索结果里没有的信息不要编造，如实说明没查到。"},
                {"role": "user", "content": query},
            ])
            text = result.text if isinstance(getattr(result, "text", None), str) else str(result.content)
            return f"[来源：百炼内置搜索（夸克引擎）]\n{text[:1500]}"
        except Exception as e:
            return f"查询失败：联网搜索暂不可用（{type(e).__name__}: {e}）"

    return web_search
