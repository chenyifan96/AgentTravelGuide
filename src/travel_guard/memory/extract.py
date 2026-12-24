"""变动时提炼（设计方案 5.2/5.7）：每轮回复之后看用户这句话，偏好或画像变了才写库。

取代 routes.py 里旧的画像抽取（_extract_profile）：模型调用次数不变，每轮最多 1 次，
但候选要过合并规则（long_term.apply_memory）才落库。失败只记日志，不影响回复。
调用方负责套超时（20 秒）并在写库成功后作废会话记忆。
"""

from __future__ import annotations

import json
import logging

from travel_guard.agents.factory import load_prompt
from travel_guard.memory.context import build_prompt_labels
from travel_guard.memory.long_term import apply_memory

log = logging.getLogger(__name__)


def _parse_json_block(text: str) -> dict | None:
    """从回复里抠 ```json 代码块并解析。坏 JSON 返回 None（上层只记日志）。"""
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0]
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0]
    try:
        ops = json.loads(text.strip())
    except json.JSONDecodeError:
        return None
    return ops if isinstance(ops, dict) else None


async def extract_and_apply(repo, model, user_id: str, trip_id: str,
                            user_text: str, assistant_prev: str = "") -> dict:
    """提炼这一轮的候选并合并入库。返回 ops（含 closing，检查点判定用）。

    没有可写的、模型没配、模型出错、JSON 坏——都返回 {}，不抛异常。
    """
    ops: dict = {}
    if model is not None and (user_text or "").strip():
        notes = await repo.list_notes(user_id)
        existing_text, do_not_text, labels = build_prompt_labels(notes, trip_id)
        prompt = (load_prompt("memory_extract")
                  .replace("{assistant_prev}", (assistant_prev or "（无）")[:300])
                  .replace("{user_text}", user_text[:500])
                  .replace("{existing_notes}", existing_text)
                  .replace("{do_not_record}", do_not_text))
        try:
            result = await model.ainvoke(prompt)
            msg = result["messages"][-1] if isinstance(result, dict) else result
            raw = getattr(msg, "text", None)
            raw = raw if isinstance(raw, str) else str(msg.content)
            ops = _parse_json_block(raw) or {}
        except Exception:
            log.warning("[memory] 提炼失败（不影响回复）", exc_info=True)
            return {}
        if not ops:
            return {}

    try:
        result = await apply_memory(repo, user_id, trip_id, ops, labels)
    except Exception:
        log.warning("[memory] 合并入库失败（事务已回滚，下一次复盘会补）", exc_info=True)
        return ops          # ops 里的 closing 仍然有效：检查点判定不受合并失败影响
    if result:
        log.info("[memory] 变动时写入：画像 %s、笔记 %s 处",
                 result.get("profile"), result.get("notes"))
    return ops
