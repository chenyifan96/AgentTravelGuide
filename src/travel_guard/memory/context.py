"""长期记忆的读出与装配（记忆体系设计方案第 4、6 节）。

会话记忆：会话开始时从库里读一次，之后这个会话里的每一轮直接用内存里的那份。
写库成功后由调用方作废（evict），30 分钟没用丢弃，进程重启自然消失。
"""

from __future__ import annotations

import time
from typing import Any

from travel_guard.memory.long_term import FIELDS, _FIELD_LABELS

# 注入上限（设计方案 13 节）：两套上限，别混看
MAX_EXISTING_IN_PROMPT = 30     # 给提炼/复盘模型看的已有笔记
MAX_LONG_IN_CONTEXT = 10        # 入口上下文块里的长期偏好
MAX_PREFS_FOR_AGENTS = 12       # 给功能 Agent 的 preferences 合计
MAX_REJECTED_IN_PROMPT = 20     # “不要记的清单”注入全文的条数上限，超过只给条数


def _label_for(note: dict) -> str:
    """给模型看的笔记行：状态 + 来源 + 原文。"""
    if note["status"] == "long":
        return f"（长期，{len(note.get('trip_ids') or [])} 个行程里说过）{note['text']}"
    return f"（本次行程）{note['text']}"


def build_prompt_labels(notes: list[dict], trip_id: str | None = None) -> tuple[str, str, dict[str, str]]:
    """渲染【已有笔记】和【不要记的清单】，返回 (已有笔记文本, 不要记清单文本, 编号→真实编号)。

    已有笔记 = 长期笔记（按出现次数排序）+ 本次行程的笔记，最多 30 条；
    编号用 N1、N2，由代码换回真实编号（模型抄 10 位十六进制容易错）。
    """
    longs = sorted((n for n in notes if n["status"] == "long"),
                   key=lambda n: (-n.get("evidence_count", 1), str(n.get("last_seen_at") or "")))
    mine = [n for n in notes if n["status"] == "trip"
            and (not trip_id or trip_id in (n.get("trip_ids") or []))]
    chosen = (longs + mine)[:MAX_EXISTING_IN_PROMPT]
    lines, labels = [], {}
    for i, n in enumerate(chosen, 1):
        labels[f"N{i}"] = n["id"]
        lines.append(f"N{i}. {_label_for(n)}")
    rejected = [n for n in notes if n["status"] == "rejected"]
    if len(rejected) > MAX_REJECTED_IN_PROMPT:
        do_not = [f"- （另有 {len(rejected)} 条已拒绝，从略）"]
    else:
        do_not = [f"- {n['text']}" for n in rejected]
    return "\n".join(lines) or "（暂无）", "\n".join(do_not) or "（暂无）", labels


def profile_for_agents(mem: dict, trip_id: str | None = None) -> dict:
    """给探索/规划 Agent 的画像：形状和阶段 3 之前一致，两个 Agent 的代码不用改。

    取值顺序：本次的说法 > 确定的画像 > 暂定的画像。
    preferences = 长期笔记 + 本次行程的笔记。
    """
    profile = mem.get("profile") or {}
    notes = mem.get("notes") or []
    out: dict[str, Any] = {}
    for field in FIELDS:
        trip_note = next((n for n in notes if n.get("field") == field
                          and n["status"] == "trip"
                          and (not trip_id or trip_id in (n.get("trip_ids") or []))), None)
        cur = profile.get(field) or {}
        value = (trip_note["text"].split("：", 1)[-1] if trip_note
                 else cur.get("value") if cur.get("value") else "")
        if value:
            out[field] = value
    longs = sorted((n for n in notes if n["status"] == "long"),
                   key=lambda n: (-n.get("evidence_count", 1), str(n.get("last_seen_at") or "")))
    trip_notes = [n for n in notes if n["status"] == "trip"
                  and (not trip_id or trip_id in (n.get("trip_ids") or []))]
    out["preferences"] = [n["text"] for n in (longs + trip_notes)[:MAX_PREFS_FOR_AGENTS]]
    return out


def build_memory_blocks(mem: dict, trip_id: str | None = None) -> str:
    """拼 <长期记忆>/<本次行程已知>/<往期行程> 三个块（6.1），给入口模型的上下文用。"""
    profile = mem.get("profile") or {}
    notes = mem.get("notes") or []
    lines: list[str] = ["<长期记忆>"]
    confirmed = [f"{_FIELD_LABELS[f]}：{profile[f]['value']}" for f in FIELDS
                 if (profile.get(f) or {}).get("value")
                 and (profile[f].get("status") == "confirmed")]
    tentative = [f"{_FIELD_LABELS[f]}：{profile[f]['value']}" for f in FIELDS
                 if (profile.get(f) or {}).get("value")
                 and (profile[f].get("status") == "tentative")]
    if confirmed:
        lines.append("；".join(confirmed))
    if tentative:
        lines.append("暂定（只出现过一次，以用户本次说法为准）：" + "；".join(tentative))
    longs = sorted((n for n in notes if n["status"] == "long"),
                   key=lambda n: (-n.get("evidence_count", 1), str(n.get("last_seen_at") or "")))
    prefs = [n["text"] for n in longs[:MAX_LONG_IN_CONTEXT]]
    if prefs:
        lines.append("偏好：" + "；".join(prefs))
    if len(lines) == 1:
        lines[-1] = "（还没有长期记忆）"
    lines.append("</长期记忆>")

    trip_notes = [n for n in notes if n["status"] == "trip"
                  and (not trip_id or trip_id in (n.get("trip_ids") or []))]
    lines.append("<本次行程已知>")
    if trip_notes:
        lines.append("；".join(n["text"] for n in trip_notes))
    else:
        lines.append("（本次行程还没有记录过说法）")
    lines.append("</本次行程已知>")

    lines.append("<往期行程>")
    trips = mem.get("trips") or []
    if trips:
        for t in trips:
            date = t.get("start_date") or ""
            dest = t.get("destination") or t.get("title") or ""
            days = ""
            if t.get("start_date") and t.get("end_date"):
                from datetime import date as _d
                try:
                    n_days = (_d.fromisoformat(t["end_date"]) - _d.fromisoformat(t["start_date"])).days + 1
                    days = f" {n_days} 天"
                except ValueError:
                    pass
            line = f"{date[:7]} {dest}{days}"
            if t.get("visited"):
                line += "，去过：" + "、".join(t["visited"][:6])
            lines.append(line)
    else:
        lines.append("（还没有往期行程）")
    lines.append("</往期行程>")
    return "\n".join(lines)


class SessionMemory:
    """按账号存的会话记忆（4.1）。会话开始读一次；写库后作废；闲置丢弃。"""

    def __init__(self, idle_minutes: int = 30):
        self._data: dict[str, tuple[dict, float]] = {}   # 账号 → (记忆, 最后使用时刻)
        self._idle = idle_minutes * 60

    async def load(self, repo, user_id: str) -> dict:
        hit = self._data.get(user_id)
        if hit and time.monotonic() - hit[1] < self._idle:
            self._data[user_id] = (hit[0], time.monotonic())
            return hit[0]
        mem = await read_memory(repo, user_id)
        self._data[user_id] = (mem, time.monotonic())
        return mem

    def evict(self, user_id: str) -> None:
        """任何一次长期记忆写库、或行程信息变化之后都要调用——漏掉就会用旧数据。"""
        self._data.pop(user_id, None)


async def read_memory(repo, user_id: str, exclude_trip_id: str | None = None) -> dict:
    """从库里读一次长期记忆：画像、全部笔记、往期行程。会话开始时调用。"""
    profile = await repo.get_profile(user_id) or {}
    profile = {k: v for k, v in profile.items() if isinstance(v, dict)}   # 平面旧格式不进装配
    notes = await repo.list_notes(user_id)
    trips = await repo.recent_trips_for_memory(user_id, exclude_trip_id=exclude_trip_id)
    return {"profile": profile, "notes": notes, "trips": trips}


# 进程内唯一的会话记忆。多实例下每台实例各一份（已知限制，设计方案 4.2）
session_memory = SessionMemory()
