"""检查点判定与复盘（设计方案 5.3/5.4）。

检查点综合判定：用户明确说到此为止（提炼模型的 closing）、新方案生效且回复里
没有待回答的问题（代码判）、30 分钟没消息的兜底（下次发消息时补）。
复盘通读未复盘的轮次，只写换一个行程也用得上的内容。
调用方负责套超时（30 秒）并在写库成功后作废会话记忆。
"""

from __future__ import annotations

import logging

from travel_guard.agents.factory import load_prompt
from travel_guard.memory.context import build_prompt_labels
from travel_guard.memory.extract import _parse_json_block
from travel_guard.memory.long_term import apply_memory

log = logging.getLogger(__name__)

MAX_REVIEW_TURNS = 40           # 一次复盘最多读的轮数，超出取最近 40 轮（更早的轮次被跳过）


def is_checkpoint(ops: dict, final_text: str, version_changed: bool) -> bool:
    """本轮回复之后要不要复盘。

    - 用户明确表示到此为止（提炼模型顺带输出的 closing）；
    - 到了里程碑：本轮有新方案生效，且回复里没有待回答的问题——
      开放问题可以合法地不带【可选项】，所以还要看问号（设计方案 5.3）。
    """
    if ops.get("closing"):
        return True
    if not version_changed:
        return False
    text = final_text or ""
    return "【可选项】" not in text and "？" not in text and "?" not in text


async def review_conversation(repo, model, trip_id: str, user_id: str) -> bool:
    """复盘一个行程未复盘的轮次。返回是否真的跑了（没有新轮次或模型失败返回 False）。

    成功后把 reviewed_turns 推到最新；模型失败什么都不改，留到下一个检查点。
    """
    from psycopg.rows import dict_row
    async with repo._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT reviewed_turns FROM trips WHERE id = %s", (trip_id,))
        row = await cur.fetchone()
        if not row:
            return False
        reviewed = row["reviewed_turns"]
        await cur.execute(
            "SELECT role, content, created_at FROM messages WHERE trip_id = %s"
            " ORDER BY created_at", (trip_id,))
        msgs = [dict(r) for r in await cur.fetchall()]
    total_turns = sum(1 for m in msgs if m["role"] == "user")
    if total_turns <= reviewed:
        return False                                     # 没有没复盘过的轮次

    # 取第 reviewed+1 轮开始的对话：用户原话 + 助手的最终回复，最多 40 轮
    picked: list[tuple[str | None, str]] = []
    turn_index = -1
    for m in msgs:
        if m["role"] == "user":
            turn_index += 1
        if turn_index < reviewed:
            continue
        if turn_index >= reviewed + MAX_REVIEW_TURNS:
            break
        if m["role"] == "user":
            picked.append((m["role"], m["content"]))
        elif picked and picked[-1][0] == "assistant":
            picked[-1] = ("assistant", picked[-1][1] + "\n" + m["content"])
        else:
            picked.append(("assistant", m["content"]))
    if not picked:
        return False
    if total_turns > reviewed + MAX_REVIEW_TURNS:
        log.warning("[memory] 行程 %s 复盘只读最近 %d 轮，更早的轮次被跳过",
                    trip_id, MAX_REVIEW_TURNS)
    conversation = "\n".join(
        f"{'用户' if role == 'user' else '助手'}：{content}" for role, content in picked)

    notes = await repo.list_notes(user_id)
    existing_text, _do_not, labels = build_prompt_labels(notes, trip_id)
    prompt = (load_prompt("memory_review")
              .replace("{existing_notes}", existing_text)
              .replace("{conversation}", conversation[:20000]))

    async def _run_model() -> dict:
        result = await model.ainvoke(prompt)
        msg = result["messages"][-1] if isinstance(result, dict) else result
        raw = getattr(msg, "text", None)
        raw = raw if isinstance(raw, str) else str(msg.content)
        return _parse_json_block(raw) or {}

    ops: dict = {}
    if model is not None:
        try:
            ops = await _run_model()
        except Exception:
            log.warning("[memory] 复盘的模型调用失败（标记不动，留到下一个检查点）",
                        exc_info=True)
            return False

    reviewed_now = min(total_turns, reviewed + MAX_REVIEW_TURNS)
    # 复盘新增的笔记直接是“长期”：它通读确认了跨行程价值（用户定的，5.3）
    result = await apply_memory(repo, user_id, trip_id, ops, labels,
                                count_evidence=False, promote_adds=True)
    await repo.set_reviewed_turns(trip_id, reviewed_now)
    if result:
        log.info("[memory] 复盘写入行程 %s：画像 %s、笔记 %s 处",
                 trip_id, result.get("profile"), result.get("notes"))
    else:
        log.info("[memory] 复盘完成行程 %s（%d 轮），没有要记的", trip_id, len(picked))
    return True
