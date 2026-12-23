"""高德托管 MCP 的连接与直接调用。

全项目只有这个类碰高德。连接托管 MCP（Streamable HTTP），
把 MCP 工具适配后的返回（内容块列表，文本是一段 JSON，2026-12-22 实测）
统一解析成 dict 或 list。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

from langchain.mcp import MCPAdapter

from travel_guard.amap.models import error_reason

log = logging.getLogger(__name__)

# 出错转"暂不可查"时抛这个，调用方按第 12 节如实回复
class AmapUnavailable(Exception):
    pass


def _extract_text(raw: Any) -> str:
    """工具返回 -> 文本。实测是内容块列表，兜底处理 str / ToolMessage。"""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False)
    if isinstance(raw, (list, tuple)):
        parts = []
        for b in raw:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text", ""))
            elif isinstance(b, str):
                parts.append(b)
            else:  # ToolMessage 等对象
                t = getattr(b, "text", None)
                if t:
                    parts.append(t)
        return "".join(parts)
    t = getattr(raw, "text", None)
    return t if isinstance(t, str) else ""


class AmapMcp:
    """托管 MCP 客户端。支持 URL（生产）或进程内 FastMCP 实例（测试）。"""

    def __init__(self, target: Any, max_concurrency: int = 5):
        self._adapter = MCPAdapter(target)
        self._tools: dict[str, Any] = {}
        self._sem = asyncio.Semaphore(max_concurrency)
        self._retry_delays = (1.0, 2.0, 4.0)  # 限流时指数退避，最多 3 次

    async def __aenter__(self) -> "AmapMcp":
        await self._adapter.__aenter__()
        tools = await self._adapter.list_tools()
        self._tools = {t.name: t for t in tools}
        log.info("高德托管 MCP 已连接，工具：%s", ", ".join(sorted(self._tools)))
        return self

    async def __aexit__(self, *exc) -> None:
        await self._adapter.__aexit__(*exc)

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    async def call(self, name: str, **args: Any) -> dict[str, Any] | list[Any]:
        """按名调用托管 MCP 工具，返回解析后的 JSON。

        限流按指数退避重试，最多 3 次；Key 无效/额度用完不重试，直接转"暂不可查"。
        """
        tool = self._tools.get(name)
        if tool is None:
            raise AmapUnavailable(f"高德托管 MCP 没有提供工具 {name}")

        last_reason = "接口调用失败"
        for attempt in range(len(self._retry_delays) + 1):
            try:
                async with self._sem:  # 并发受 QPS 限制
                    raw = await tool.ainvoke(args)
            except Exception as e:  # 传输层错误：重试
                last_reason = f"连接高德失败（{type(e).__name__}）"
                if attempt < len(self._retry_delays):
                    await asyncio.sleep(self._retry_delays[attempt])
                    continue
                raise AmapUnavailable(last_reason) from e

            text = _extract_text(raw).strip()
            if not text:
                raise AmapUnavailable("高德返回为空")

            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                # 不是 JSON：高德的 schema 类工具返回的是提示文本，原样交给调用方
                return {"_text": text}

            if isinstance(data, dict) and str(data.get("status", "1")) == "0":
                reason = error_reason(data)
                last_reason = reason or last_reason
                retriable = any(k in last_reason for k in ("频繁", "QPS"))
                if retriable and attempt < len(self._retry_delays):
                    await asyncio.sleep(self._retry_delays[attempt])
                    continue
                raise AmapUnavailable(last_reason)
            return data
        raise AmapUnavailable(last_reason)

    async def call_text(self, name: str, **args: Any) -> str:
        """调用返回提示文本的 schema 类工具（专属地图 / 导航 / 打车）。"""
        data = await self.call(name, **args)
        if isinstance(data, dict) and "_text" in data:
            return str(data["_text"])
        return json.dumps(data, ensure_ascii=False)
