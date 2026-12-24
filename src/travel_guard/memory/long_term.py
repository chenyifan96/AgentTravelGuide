"""长期记忆的合并规则（记忆体系设计方案第 5 节）。

模型只提候选（ops），记不记、记成什么状态，全部由这里的代码决定。
所有写入走 Repo.lock_user 的一条事务：先锁用户行，锁内重读画像和笔记，
笔记编号的归属在这里校验。调用方（提炼、复盘）在事务外调模型。

画像的两本账：
- profiles.data 里的字段带 {"value", "status", "trip_ids"}——长期画像；
- memory_notes 里 field 非空、状态 trip 的“本次说法”——只属于一个行程。
  取值时本次说法优先（context.profile_for_agents）。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

FIELDS = ("party", "pace", "diet", "home_city")
_FIELD_LABELS = {"party": "同行人", "pace": "节奏", "diet": "饮食", "home_city": "出发城市"}

# 敏感信息的第二道关（5.6；第一道在提示词）：手机号、18 位身份证号、16-19 位银行卡号
_SENSITIVE = (
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
)
# 文字归一：去空白和常见标点再转小写，用来做精确去重（5.5）
_PUNCT = re.compile(r"[\s，。！？；：、“”‘’《》,，\.!?:;'\"()（）\[\]【】\-—_·…]")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _norm(text: str) -> str:
    return _PUNCT.sub("", (text or "")).lower()


def _is_sensitive(text: str) -> bool:
    return any(p.search(text or "") for p in _SENSITIVE)


def drop_sensitive(ops: dict) -> dict:
    """候选里带敏感数字的直接丢弃并记日志。"""
    dropped = 0
    facts = []
    for f in ops.get("facts") or []:
        if _is_sensitive(f.get("text") or ""):
            dropped += 1
            continue
        facts.append(f)
    notes = []
    for n in ops.get("notes") or []:
        if n.get("op") == "add" and _is_sensitive(n.get("text") or ""):
            dropped += 1
            continue
        notes.append(n)
    if dropped:
        log.warning("[memory] 丢弃 %d 条带敏感信息的候选", dropped)
    return {"facts": facts, "notes": notes}


def _fact_note_text(field: str, value: str) -> str:
    return f"{_FIELD_LABELS.get(field, field)}：{value}"


async def _apply_facts(tx, user_id: str, trip_id: str, facts: list[dict],
                       added_note_ids: list[str]) -> bool:
    """画像合并（5.4）。返回画像是否被改写。"""
    profile = await tx.get_profile(user_id) or {}
    existing = await tx.list_notes(user_id)
    changed = False
    for f in facts:
        field = f.get("field")
        value = (f.get("text") or "").strip()
        if field not in FIELDS or not value:
            continue
        scope = f.get("scope") or ""
        cur = profile.get(field)
        note_text = _fact_note_text(field, value)

        # 本次的说法每次都记；同一行程里改口，覆盖旧的那条
        old = next((n for n in existing if n.get("field") == field
                    and n.get("status") == "trip" and trip_id in (n.get("trip_ids") or [])), None)
        if old and old["text"] != note_text:
            await tx.update_note(old["id"], text=note_text, last_seen_at=_now())
            existing = await tx.list_notes(user_id)
        elif not old:
            added_note_ids.append(await tx.insert_note(
                user_id, "preference", note_text, "trip", source_trip_id=trip_id,
                trip_ids=[trip_id], field=field))
            existing = await tx.list_notes(user_id)       # 让后续轮次能看到新笔记

        if scope == "trip":
            continue                                      # 明确限定这一次：不进画像
        if scope == "habitual":                           # 一贯习惯：直接确定
            new = {"value": value, "status": "confirmed",
                   "trip_ids": sorted(set((cur or {}).get("trip_ids") or []) | {trip_id})}
            if cur != new:
                profile[field] = new
                changed = True
            continue

        # 没说清范围
        if not cur:                                       # 画像里还没有：记为暂定
            profile[field] = {"value": value, "status": "tentative", "trip_ids": [trip_id]}
            changed = True
        elif (cur or {}).get("value") == value:           # 和画像相同：记下行程，满 2 个转确定
            trips = sorted(set(cur.get("trip_ids") or []) | {trip_id})
            new = {**cur, "trip_ids": trips,
                   **({"status": "confirmed"} if len(trips) >= 2 and cur.get("status") != "confirmed" else {})}
            if new != cur:
                profile[field] = new
                changed = True
        else:
            # 和画像不同：画像先不动。同一个新说法出现在第二个行程时，画像换成新值（5.4 第四行）
            trips: set = {trip_id}
            for n in existing:
                if (n.get("field") == field and n.get("status") in ("trip", "long")
                        and _norm(n["text"]) == _norm(note_text)):
                    trips |= set(n.get("trip_ids") or [])
            if len(trips) >= 2:
                profile[field] = {"value": value, "status": "confirmed", "trip_ids": sorted(trips)}
                changed = True
    if changed:
        await tx.save_profile(user_id, profile)
    return changed


async def _reinforce(tx, note: dict, trip_id: str, count_evidence: bool = True) -> None:
    """再次出现：来源行程加一个；提炼来的加出现次数，复盘来的不加（5.5）。
    出现在 2 个或以上行程转“长期”，状态一旦转长期不回落。"""
    trips = sorted(set(note.get("trip_ids") or []) | {trip_id})
    fields: dict[str, Any] = {"trip_ids": trips, "last_seen_at": _now()}
    if count_evidence:
        fields["evidence_count"] = note.get("evidence_count", 1) + 1
    if len(trips) >= 2 and note.get("status") == "trip":
        fields["status"] = "long"
    await tx.update_note(note["id"], **fields)


async def _apply_notes(tx, user_id: str, trip_id: str, note_ops: list[dict],
                       labels: dict[str, str], added_note_ids: list[str],
                       count_evidence: bool = True, promote_adds: bool = False) -> int:
    """偏好笔记合并（5.5）。返回发生写入的次数。

    promote_adds：复盘用的开关。复盘通读确认了跨行程价值，它新增的笔记直接是“长期”
    （用户定的：“把关键元素写进长期记忆”）；逐轮提炼的新笔记仍是“仅本行程”。
    """
    existing = await tx.list_notes(user_id)
    writes = 0

    # 第一遍：add。文字归一后和任何一条没停用的笔记相同 → 按“再次出现”处理
    for n in note_ops:
        if n.get("op") != "add":
            continue
        text = (n.get("text") or "").strip()
        key = _norm(text)
        if not key:
            continue
        if any(x["status"] == "rejected" and _norm(x["text"]) == key for x in existing):
            continue                                      # 用户说过别记
        hit = next((x for x in existing if x["status"] in ("trip", "long")
                    and _norm(x["text"]) == key), None)
        if hit:
            await _reinforce(tx, hit, trip_id, count_evidence)
        else:
            added_note_ids.append(await tx.insert_note(
                user_id, n.get("kind") or "preference", text,
                "long" if (n.get("long") or promote_adds) else "trip",
                source_trip_id=trip_id, trip_ids=[trip_id]))
        existing = await tx.list_notes(user_id)
        writes += 1

    # 第二遍：带编号的操作。编号在这里换算并校验归属（labels 由调用方按现有笔记生成）
    for n in note_ops:
        op = n.get("op")
        if op not in ("reinforce", "retire", "reject"):
            continue
        ref = labels.get(n.get("ref") or "")
        if not ref:
            if n.get("ref"):
                log.warning("[memory] 笔记编号 %s 对不上，忽略", n.get("ref"))
            continue
        target = next((x for x in existing if x["id"] == ref), None)
        if not target:
            continue
        if op == "reinforce":
            await _reinforce(tx, target, trip_id, count_evidence)
        elif op == "retire":                              # 矛盾：旧的停用，记下被哪条取代
            await tx.update_note(ref, status="archived",
                                 superseded_by=added_note_ids[0] if added_note_ids else None,
                                 last_seen_at=_now())
        else:                                             # reject：用户说别记这个
            await tx.update_note(ref, status="rejected", last_seen_at=_now())
        existing = await tx.list_notes(user_id)
        writes += 1
    return writes


async def apply_memory(repo, user_id: str, trip_id: str, ops: dict,
                       labels: dict[str, str] | None = None,
                       count_evidence: bool = True, promote_adds: bool = False) -> dict:
    """合并入口（5.8）。返回本次发生了什么；什么都没发生返回空字典。"""
    labels = labels or {}
    ops = drop_sensitive(ops)
    if not ops.get("facts") and not ops.get("notes"):
        return {}
    added_note_ids: list[str] = []
    async with repo.lock_user(user_id) as tx:
        profile_changed = await _apply_facts(
            tx, user_id, trip_id, ops.get("facts") or [], added_note_ids)
        note_writes = await _apply_notes(
            tx, user_id, trip_id, ops.get("notes") or [], labels,
            added_note_ids, count_evidence=count_evidence, promote_adds=promote_adds)
    if not profile_changed and not note_writes:
        return {}
    return {"profile": profile_changed, "notes": note_writes, "added": added_note_ids}
