"""工具预算中间件：模型决定怎么运转，运行时只管预算。

- 软线（约 60% 额度）：往请求里加提醒，让模型自己开始收尾；是否继续调工具仍由模型决定。
- 硬线（额度用完）：收走工具并要求模型基于已有信息输出最终结果（没查到的如实标注），
  最终结果仍由模型写，不代答。
- 重复查询提醒：同样的工具+参数再次调用时提醒模型（针对打转，不限制正常多步探索）。
- 递归上限由预算推出：recursion_limit = 2 * (hard + 3)，两个阀门不再打架。

机制已用假模型离线验证：停不下来的模型也能在预算内正常结束并给出最终结果。
"""

from __future__ import annotations

import logging
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

log = logging.getLogger(__name__)


def recursion_for(hard: int | None) -> int:
    """按工具预算推导递归上限（每轮工具调用 ≈ 2 个图步，+3 余量）；无预算给 60。"""
    if hard is None:
        return 60
    return 2 * (hard + 3)


class ToolBudgetMiddleware(AgentMiddleware):
    """工具预算护栏。

    每轮模型调用前检查已用工具次数（按消息里的 tool_calls 统计）：
    - < soft：放行；
    - [soft, hard)：注入"请开始收尾"提醒；
    - >= hard：收走工具（request.override(tools=[])），注入"必须输出最终结果"的指令。
    """

    def __init__(self, name: str, hard: int, soft: int | None = None, plain_model: Any = None):
        super().__init__()
        self.label = name   # 注意：AgentMiddleware 已有 name 属性，不能用
        self.hard = hard
        self.soft = soft if soft is not None else max(1, hard * 3 // 5)
        # 未绑定工具的裸模型：硬线时替换 request.model，确保模型调不出工具调用
        # （实测 async 路径下 override(tools=[]) 不生效，换模型实例才可靠）
        self.plain_model = plain_model

    @staticmethod
    def _current_turn(state: Any) -> list[Any]:
        """当前轮的消息范围：最后一条用户消息之后的部分。预算按轮算，不按行程累计——
        否则一个行程聊过几轮之后入口永远派不动工具（2026-12-24 实测）。"""
        msgs = (state or {}).get("messages") or []
        start = 0
        for i, m in enumerate(msgs):
            if getattr(m, "type", "") == "human":
                start = i + 1
        return msgs[start:]

    @classmethod
    def _used(cls, state: Any) -> int:
        msgs = cls._current_turn(state)
        return sum(len(m.tool_calls) for m in msgs
                   if isinstance(m, AIMessage))

    @classmethod
    def _repeated(cls, state: Any) -> bool:
        """本轮是否出现过完全相同的（工具名, 参数）调用。"""
        seen: set = set()
        for m in cls._current_turn(state):
            if isinstance(m, AIMessage) and m.tool_calls:
                for t in m.tool_calls:
                    key = (t["name"], str(t.get("args")))
                    if key in seen:
                        return True
                    seen.add(key)
        return False

    def _apply(self, request):
        used = self._used(request.state)
        base = request.system_prompt or ""
        notes = []
        if used >= self.hard:
            notes.append(
                f"<工具预算>工具额度已用完（{used}/{self.hard}），工具已全部收走。"
                "现在必须基于已经收集到的信息输出最终结果；没查到的部分如实说明，不要编造。</工具预算>")
        elif used >= self.soft:
            notes.append(
                f"<工具预算>已用 {used}/{self.hard}，请开始收尾：只有缺少关键信息时才再调用一次，"
                "否则直接基于已有信息给出最终结果。</工具预算>")
        if self._repeated(request.state):
            notes.append(
                "<工具预算>你刚才重复了之前做过的相同查询，结果不会变化。"
                "请改用别的查询，或直接给出结论。</工具预算>")
        if notes:
            log.info("[budget] %s：已用 %d/%d%s", self.label, used, self.hard,
                     "（硬线，工具已收走）" if used >= self.hard else "（软线提醒）")
            if used >= self.hard:
                # 三重保险（async 路径下 tools 覆盖实测不生效，所以必须换模型实例）：
                # 1) 换成从未绑定工具的裸模型实例；2) tools 清空；3) tool_choice 禁止
                overrides: dict[str, Any] = {
                    "system_message": SystemMessage(content=(base + "\n\n" + "\n".join(notes)).strip()),
                    "tools": [],
                    "tool_choice": "none",
                }
                if self.plain_model is not None:
                    overrides["model"] = self.plain_model
                return request.override(**overrides)
            return request.override(
                system_message=SystemMessage(content=(base + "\n\n" + "\n".join(notes)).strip()),
            )
        return request

    def wrap_model_call(self, request, handler):
        return handler(self._apply(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._apply(request))

    # ---- 工具执行层硬拦截（异步路径下模型层覆盖不生效，这里必须兜底）----

    # ---- 工具执行层硬拦截 ----
    # 实测（langchain 1.7.1）：模型层的 tools/tool_choice 覆盖在异步路径下不生效
    # （system_message 能生效，tools 不能），所以硬线必须在工具执行层兜底：
    # 超预算后工具不再真正执行，直接返回"请收尾"的结果——模型看到后通常会
    # 立即输出最终结果；就算继续尝试，每次也是零成本的本地拒绝。

    def _over_budget(self, request) -> bool:
        return self._used(request.state) >= self.hard

    def _refusal(self, request) -> ToolMessage:
        return ToolMessage(
            content="工具预算已用完，无法继续执行。请立即基于已经收集到的信息输出最终结果；"
                    "未查到的部分如实说明，不要编造，也不要再调用任何工具。",
            tool_call_id=request.tool_call["id"],
        )

    def wrap_tool_call(self, request, handler):
        if self._over_budget(request):
            log.info("[budget] %s：硬线拦截工具执行（%s）", self.label, request.tool_call["name"])
            return self._refusal(request)
        log.info("[trace] %s 工具调用 %s %s", self.label, request.tool_call["name"],
                 str(request.tool_call.get("args"))[:150])
        return handler(request)

    async def awrap_tool_call(self, request, handler):
        if self._over_budget(request):
            log.info("[budget] %s：硬线拦截工具执行（%s）", self.label, request.tool_call["name"])
            return self._refusal(request)
        log.info("[trace] %s 工具调用 %s %s", self.label, request.tool_call["name"],
                 str(request.tool_call.get("args"))[:150])
        return await handler(request)


# 各 Agent 的预算（第 5 节方案定的起步值，看了调用轨迹再调）
BUDGETS = {
    "entry": 12,       # 入口：每轮的派发次数
    "explorer": 15,    # 探索：联网搜索 + 高德对齐
    "checker_qa": 8,   # 核查单点问答
    "researcher": 5,   # 单地点联网调查
    "transport_qa": 10,  # 路线问答
    "planner": 15,     # 规划：草稿 / 修复
}
