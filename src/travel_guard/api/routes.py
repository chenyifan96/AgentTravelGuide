"""HTTP 路由与 SSE 推送（代码设计方案第 11 节）。

路由器拆分（v0.6 阶段 2）：`public` 是不需要登录的（健康检查、定时复检），
`router` 里的接口全部要求登录，且带 {trip_id}/{version_id} 的都校验归属——
不是自己的资源按 404 处理，不暴露存在性。账号接口在 api/auth_routes.py。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import time
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from PIL import Image
from pydantic import BaseModel, Field

from travel_guard import runtime
from travel_guard.agents.entry import UserContext, build_context_message
from travel_guard.auth.deps import current_user, owned_trip, owned_trip_of_version
from travel_guard.memory.context import (
    build_memory_blocks, profile_for_agents, read_memory, session_memory,
)
from travel_guard.memory.extract import extract_and_apply
from travel_guard.memory.review import is_checkpoint, review_conversation
from travel_guard.rules import dates as rdates
from travel_guard.rules import schedule as rsched

log = logging.getLogger(__name__)
public = APIRouter(prefix="/api")
router = APIRouter(prefix="/api", dependencies=[Depends(current_user)])

_THUMB_SIDE = 512

# 依赖星期（日历）的结论类型：平移日期后必须按新星期重算，
# 预约/天气/节奏/折返类结论不随日期变化，只平移 date 字段。
SCHEDULE_KINDS = {"closed_day", "last_entry", "outside_hours"}


def _version_dates(it: dict) -> tuple[str | None, str | None]:
    """行程的起止日期（ISO），给版本页签展示用。"""
    ds = sorted(x for x in (rdates.parse_iso(d.get("date")) for d in it.get("days") or []) if x)
    return (ds[0].isoformat(), ds[-1].isoformat()) if ds else (None, None)


# ---------------------------------------------------------------- 配置
@router.get("/config")
async def get_config():
    """页面初始化配置：地图提供方、是否配了地图 Key，以及前端需要的 Key。"""
    cfg = runtime.CTX.cfg
    if cfg.map_provider == "baidu":
        return {
            "map_provider": "baidu",
            "has_map": bool(cfg.baidu_web_ak),
            "map_key": cfg.baidu_web_ak,
            "map_secret": "",
        }
    return {
        "map_provider": "amap",
        "has_map": cfg.has_map,
        "map_key": cfg.amap_maps_web_key,
        "map_secret": cfg.amap_maps_web_key_encrypt,
    }


@router.post("/images")
async def upload_image(file: UploadFile = File(...), user: dict = Depends(current_user)):
    """上传截图：原图与缩略图都存进数据库（解析用原图，入口只看缩略图）。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "空文件")
    import io
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception:
        raise HTTPException(400, "不是可识别的图片格式")
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    # 缩略图：入口 Agent 只看缩略图（实测完整截图会让入口跑偏且变慢）
    thumb = img.copy()
    w, h = thumb.size
    if max(w, h) > _THUMB_SIDE:
        scale = _THUMB_SIDE / max(w, h)
        thumb = thumb.resize((int(w * scale), int(h * scale)))
    buf_full = io.BytesIO()
    img.save(buf_full, format="PNG")
    buf_thumb = io.BytesIO()
    thumb.save(buf_thumb, format="JPEG", quality=85)

    image_id = await runtime.CTX.repo.save_image(
        buf_full.getvalue(), "image/png", buf_thumb.getvalue(),
        user_id=user["user_id"])
    return {"image_id": image_id}


# ---------------------------------------------------------------- 行程
class TripIn(BaseModel):
    title: str = "我的行程"


@router.get("/trips")
async def list_trips(user: dict = Depends(current_user)):
    """历史规划列表（新规划 / 切换历史行程用），只列当前用户的。"""
    return await runtime.CTX.repo.list_trips(user["user_id"])


@router.post("/trips")
async def create_trip(body: TripIn, user: dict = Depends(current_user)):
    trip_id = await runtime.CTX.repo.create_trip(body.title[:40], user["user_id"])
    return {"trip_id": trip_id}


class TripRename(BaseModel):
    title: str
    start_date: str | None = None      # 可选：没有行程版本时直接改出发日期
    end_date: str | None = None        # 可选：同上，改返程日期


@router.patch("/trips/{trip_id}")
async def rename_trip(trip_id: str, body: TripRename, trip: dict = Depends(owned_trip),
                      user: dict = Depends(current_user)):
    """改名；也可直接改起止日期（行程还没有版本时用，有版本应走版本平移接口）。"""
    repo = runtime.CTX.repo
    fields: dict = {"title": body.title.strip()[:40] or "我的行程"}
    if body.start_date:
        d0 = rdates.parse_iso(body.start_date)
        if not d0:
            raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
        fields["start_date"] = d0.isoformat()
        # 旧返程日期存在则按平移差值跟着动，保持天数不变
        old0 = rdates.parse_iso(trip.get("start_date") or "")
        old1 = rdates.parse_iso(trip.get("end_date") or "")
        if old0 and old1:
            fields["end_date"] = (old1 + (d0 - old0)).isoformat()
    if body.end_date:
        d1 = rdates.parse_iso(body.end_date)
        if not d1:
            raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
        fields["end_date"] = d1.isoformat()
    await repo.update_trip(trip_id, **fields)
    session_memory.evict(user["user_id"])     # 行程信息变了：会话记忆作废（4.1）
    return {"renamed": trip_id, **fields}


@router.delete("/trips/{trip_id}")
async def delete_trip(trip_id: str, trip: dict = Depends(owned_trip),
                      user: dict = Depends(current_user)):
    await runtime.CTX.repo.delete_trip(trip_id)
    # 对话状态（检查点）在另一套表里，没有外键，这里单独删
    try:
        await runtime.CTX.checkpointer.delete_thread(trip_id)
    except Exception:
        logging.warning("删除行程 %s 的对话检查点失败", trip_id, exc_info=True)
    session_memory.evict(user["user_id"])     # 笔记的 trip_ids 已清理，记忆作废
    return {"deleted": trip_id}


@router.get("/trips/{trip_id}")
async def get_trip(trip_id: str, trip: dict = Depends(owned_trip)):
    repo = runtime.CTX.repo
    versions = await repo.list_versions(trip_id)
    # 版本页签要显示"名字 + 日期"两部分，这里把每版的起止日期算好
    for v in versions:
        ver = await repo.get_version(v["id"])
        v["date_start"], v["date_end"] = _version_dates((ver or {}).get("itinerary") or {})
    current = None
    if trip.get("current_version_id"):
        version = await repo.get_version(trip["current_version_id"])
        current = version and {
            "version_id": version["id"],
            "label": version["label"],
            "itinerary": version["itinerary"],
        }
    risks = await repo.list_risks(trip.get("current_version_id") or "")
    weather = await repo.list_weather_days(trip.get("current_version_id") or "")
    # 跨版本风险：自动修复后当前版本的风险会被修掉，历史体检结论按版本保留在这里
    all_risks = []
    for v in versions:
        for r in await repo.list_risks(v["id"]):
            all_risks.append({"version_id": v["id"], **r})
    return {
        "trip": trip,
        "versions": versions,
        "current": current,
        "risks": risks,
        "all_risks": all_risks,
        "weather": weather,
    }


@router.post("/trips/{trip_id}/versions/{version_id}/activate")
async def activate_version(trip_id: str, version_id: str,
                           trip: dict = Depends(owned_trip)):
    repo = runtime.CTX.repo
    version = await repo.get_version(version_id)
    if not version or version["trip_id"] != trip_id:
        raise HTTPException(404, "版本不存在")
    await repo.update_trip(trip_id, current_version_id=version_id)
    user_id = (await runtime.CTX.repo.get_trip(trip_id) or {}).get("user_id")
    if user_id:
        session_memory.evict(user_id)         # 新方案生效：往期行程变了，记忆作废（4.1）
    return {"activated": version_id, "label": version["label"]}


# ---------------------------------------------------------------- 版本改名 / 平移日期

class VersionLabelIn(BaseModel):
    label: str = ""


class VersionDatesIn(BaseModel):
    start_date: str          # 新的出发日期，YYYY-MM-DD
    end_date: str | None = None   # 可选：新的返程日期（与出发日一起决定天数）


@router.patch("/versions/{version_id}/label")
async def rename_version(version_id: str, body: VersionLabelIn,
                         owned: dict = Depends(owned_trip_of_version)):
    """版本改名：页签上双击名字修改。"""
    repo = runtime.CTX.repo
    version = owned["version"]
    label = body.label.strip()[:40] or version["label"]
    await repo.update_version_label(version_id, label)
    return {"version_id": version_id, "label": label}


async def _shift_version_dates(repo, version: dict, new_start_iso: str,
                               new_end_iso: str | None = None) -> dict:
    """平移版本日期：出发日改为 new_start（代码确定性修改，不联网）。

    - 每天的日期与星期由代码重算；
    - 给了返程日期时天数跟着对齐：变长补空白天（标注待安排），变短把移出地点记进
      行程备注（不悄悄丢数据）；
    - 风险的 date 字段同步平移（预约要求、节奏结论不随日期变化）；只挂在被移出
      地点/已不在行程内的日期上的结论一并清掉；
    - 闭馆/时段类结论依赖星期：清掉旧结论，用证据卡里的营业时间按新日期重算，
      重算结果以 found_by=rule 存库（未核实的地点没有营业时间，如实不产结论）；
    - 行程的起止日期跟着更新（复检窗口按它扫描）。
    """
    vid = version["id"]
    it = version["itinerary"]
    days = it.get("days") or []
    old_first = next(
        (d for d in (rdates.parse_iso(x.get("date")) for x in days) if d), None)
    new_first = rdates.parse_iso(new_start_iso)
    new_end_d = rdates.parse_iso(new_end_iso) if new_end_iso else None
    if not old_first or not new_first:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD（如 2027-01-01）")
    if new_end_d and new_end_d < new_first:
        new_first, new_end_d = new_end_d, new_first   # 选反了自动对调
    delta = dt.timedelta(days=(new_first - old_first).days)

    for d in days:
        dv = rdates.parse_iso(d.get("date"))
        if dv:
            dv += delta
            d["date"] = dv.isoformat()
            d["weekday"] = rdates.weekday_str(dv)

    # 返程日期决定天数：与现有天数对齐
    dropped_ids: set = set()
    if new_end_d:
        target = (new_end_d - new_first).days + 1
        cur = len(days)
        if target > cur:
            for i in range(cur, target):
                dv = new_first + dt.timedelta(days=i)
                days.append({"date": dv.isoformat(), "weekday": rdates.weekday_str(dv),
                             "stops": []})
            it.setdefault("notes", []).append(
                f"出行日期改为 {new_first.isoformat()} ~ {new_end_d.isoformat()}，"
                "多出的日期待安排")
        elif target < cur:
            dropped_days = days[target:]
            del days[target:]
            dropped_ids = {s.get("stop_id") for d in dropped_days
                           for s in d.get("stops") or []}
            names = [s.get("name", "") for d in dropped_days
                     for s in d.get("stops") or [] if s.get("name")]
            if names:
                it.setdefault("notes", []).append(
                    "缩短日期移出的地点（可让我重新安排进剩余日期）："
                    + "、".join(dict.fromkeys(names)))
    await repo.update_version_itinerary(vid, it)

    # 非日历类风险只平移日期；日历类（闭馆/时段）丢弃待重算；
    # 只挂在被移出地点上的、或日期已不在行程内的结论一并清掉
    kept_dates = {d.get("date") for d in days}
    kept_stop_ids = {s.get("stop_id") for d in days for s in d.get("stops") or []}
    kept: dict[str, list] = {}
    for r in await repo.list_risks(vid):
        rj = dict(r["risk"])
        if rj.get("date"):
            d = rdates.parse_iso(rj["date"])
            if d:
                rj["date"] = (d + delta).isoformat()
        if rj.get("kind") in SCHEDULE_KINDS:
            continue
        if rj.get("date") and rj["date"] not in kept_dates:
            continue
        sids = set(rj.get("stop_ids") or [])
        if dropped_ids and sids and not (sids & kept_stop_ids):
            continue
        kept.setdefault(r["found_by"], []).append(rj)
    for fb, group in kept.items():
        await repo.save_risks(vid, fb, group)

    # 按新日期重算闭馆/时段类（数据来自本版本已存的证据卡，不联网）
    evidence = await repo.list_evidence(vid)
    fresh: list[dict] = []
    for d in days:
        day_date = rdates.parse_iso(d.get("date"))
        if not day_date:
            continue
        for s in d.get("stops") or []:
            hours = (evidence.get(s.get("stop_id")) or {}).get("hours")
            fresh.extend(rsched.schedule_risks(
                {"stop_id": s.get("stop_id"), "name": s.get("name", ""), "start": s.get("start")},
                day_date, hours))
    await repo.delete_risks_by_kinds(vid, SCHEDULE_KINDS)
    if fresh:
        await repo.save_risks(vid, "rule", fresh)

    # 行程起止日期跟随（复检窗口、上下文里的日期都以它为准）
    new_dates = sorted(
        x for x in (rdates.parse_iso(d.get("date")) for d in days) if x)
    if new_dates:
        await repo.update_trip(version["trip_id"],
                               start_date=new_dates[0].isoformat(),
                               end_date=new_dates[-1].isoformat())
    return {"version_id": vid,
            "date_start": new_dates[0].isoformat(), "date_end": new_dates[-1].isoformat()}


# ---------------------------------------------------------------- 出发前待办
class TodoToggle(BaseModel):
    key: str
    done: bool


@router.get("/trips/{trip_id}/todos")
async def trip_todos(trip_id: str, trip: dict = Depends(owned_trip)):
    """出发前待办清单：从当前版本的体检数据确定性拼装，附已办标记。"""
    from travel_guard.agents.checker import prep_items
    repo = runtime.CTX.repo
    vid = trip.get("current_version_id")
    if not vid:
        return {"items": []}
    version = await repo.get_version(vid)
    if not version:
        return {"items": []}
    items = await prep_items(version, repo)
    done = await repo.todo_done_keys(trip_id)
    for it in items:
        it["done"] = it["key"] in done
    return {"items": items}


@router.post("/trips/{trip_id}/todos/toggle")
async def toggle_todo(trip_id: str, body: TodoToggle,
                      trip: dict = Depends(owned_trip)):
    await runtime.CTX.repo.set_todo_done(trip_id, body.key, body.done)
    return {"key": body.key, "done": body.done}


@router.patch("/versions/{version_id}/dates")
async def shift_version_dates(version_id: str, body: VersionDatesIn,
                              owned: dict = Depends(owned_trip_of_version)):
    """平移版本日期：侧栏上改出发/返程日期，全部天数整体顺延/提前并对齐天数。"""
    repo = runtime.CTX.repo
    result = await _shift_version_dates(
        repo, owned["version"], body.start_date, body.end_date)
    session_memory.evict(owned["user_id"])    # 日期变了：会话记忆作废（4.1）
    return result


@router.get("/trips/{trip_id}/versions/{version_id}")
async def get_version(trip_id: str, version_id: str,
                      trip: dict = Depends(owned_trip)):
    repo = runtime.CTX.repo
    version = await repo.get_version(version_id)
    if not version or version["trip_id"] != trip_id:
        raise HTTPException(404, "版本不存在")
    return {
        "version_id": version["id"],
        "label": version["label"],
        "source": version["source"],
        "itinerary": version["itinerary"],
    }


@router.get("/trips/{trip_id}/messages")
async def list_messages(trip_id: str, trip: dict = Depends(owned_trip)):
    return await runtime.CTX.repo.list_messages(trip_id)


# ---------------------------------------------------------------- 对话（SSE）
class ChatIn(BaseModel):
    text: str = ""
    image_ids: list[str] = Field(default_factory=list)


@router.post("/trips/{trip_id}/chat")
async def chat(trip_id: str, body: ChatIn,
               trip: dict = Depends(owned_trip), user: dict = Depends(current_user)):
    repo = runtime.CTX.repo
    if not body.text and not body.image_ids:
        raise HTTPException(400, "消息不能为空")

    for image_id in body.image_ids:
        img = await repo.get_image(image_id)
        if not img or img.get("user_id") != user["user_id"]:
            raise HTTPException(400, "附图不存在或不属于当前用户")
        await repo.update_image_trip(image_id, trip_id)

    user_content = body.text or "（发来了截图）"
    if body.image_ids:
        user_content += f"\n[附图：{'、'.join(body.image_ids)}]"
    # 兜底复盘的候选必须在保存本轮消息之前算：保存之后本行程就不是“30 分钟没消息”了（5.3）
    stale_trips = await repo.trips_left_unreviewed(user["user_id"], idle_minutes=30)
    mem = await session_memory.load(repo, user["user_id"])
    await repo.add_message(trip_id, "user", user_content)

    return StreamingResponse(
        _chat_stream(trip_id, body.text, body.image_ids, user["user_id"], mem, stale_trips),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse(event: dict) -> str:
    return f"event: {event.get('event', 'message')}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


def _trip_lock(trip_id: str) -> asyncio.Lock:
    """同一行程并发请求互斥（设计方案 10）：单实例下后到的等前一轮写完检查点再跑。"""
    if trip_id not in _trip_locks:
        _trip_locks[trip_id] = asyncio.Lock()
    return _trip_locks[trip_id]


_trip_locks: dict[str, asyncio.Lock] = {}


async def _chat_stream(trip_id: str, text: str, image_ids: list[str], user_id: str,
                       mem: dict, stale_trips: list[dict] | None = None):
    """跑入口 Agent 一轮，把进度和最终回复转成 SSE 事件。

    第一版：进度事件实时推，最终回复整段推（设计里的 token 级流式后续再开）。
    """
    ctx = runtime.CTX
    entry = ctx.agents["entry"]
    queue: asyncio.Queue = asyncio.Queue()
    today = dt.date.today()

    trip = await ctx.repo.get_trip(trip_id)
    itinerary = None
    if trip.get("current_version_id"):
        version = await ctx.repo.get_version(trip["current_version_id"])
        itinerary = version and version.get("itinerary")
    old_version_id = trip.get("current_version_id")

    user_text = text or "（发来了截图）"
    profile = profile_for_agents(mem, trip_id)      # 内存里的会话记忆，本轮不再查库
    context_text = build_context_message(
        today, trip, itinerary, memory_blocks=build_memory_blocks(mem, trip_id))
    content: list[dict] = [{"type": "text", "text": context_text + "\n用户消息：\n" + user_text}]
    # 入口只看缩略图（实测完整截图会让它自己分析行程、把星期算错）。缩略图字节在库里（JPEG）
    for image_id in image_ids:
        img = await ctx.repo.get_image(image_id)
        if img and img.get("thumb"):
            import base64
            b64 = base64.b64encode(img["thumb"]).decode()
            content.append({"type": "image", "base64": b64, "mime_type": "image/jpeg"})

    inputs = {
        "messages": [{"role": "user", "content": content}],
        "trip_id": trip_id,
        "active_version_id": trip.get("current_version_id"),
        "_pending_image_ids": image_ids,
        "_profile": profile,
    }
    config = {"configurable": {"thread_id": trip_id}, "recursion_limit": 60}

    async def run():
        # 断言兜底：整轮结束却零派发、且用户消息像正经请求时，自动提醒入口重审一次
        # （最多一次；闲聊/短消息/带【可选项】的合法追问不触发——见下方条件）
        async def astream_turn(text_or_inputs):
            last = ""
            async for chunk in entry.astream(
                text_or_inputs, config, stream_mode=["custom", "updates"], version="v2",
            ):
                if chunk["type"] == "custom" and isinstance(chunk.get("data"), dict):
                    await queue.put(chunk["data"])
                    if chunk["data"].get("event") == "dispatch":
                        dispatch_box[0] += 1
            
            return await entry.aget_state(config)

        try:
            snapshot = await astream_turn(inputs)
            # 零派发兜底：用户请求需要干活但入口没派任何 Agent，自动提醒重审（最多一次）
            final = ""
            for msg in reversed(snapshot.values.get("messages", [])):
                if getattr(msg, "type", "") == "ai":
                    text_prop = getattr(msg, "text", None)
                    final = text_prop() if callable(text_prop) else str(msg.content)
                    break
            if (dispatch_box[0] == 0 and len(user_text) >= 10
                    and "【可选项】" not in final and not final.startswith("新规划")):
                await queue.put({"event": "agent_progress", "agent": "entry",
                                 "message": "重新确认派发……"})
                nudge = ("(系统提醒：用户的消息看起来需要查询或修改行程，但你还没有派发任何功能 Agent。"
                         "请按剧本重新审视：需要处理就现在调用对应工具；若确实是闲聊或无需处理，"
                         "请简短重申你的回答，并说明已按无需处理结束。)")
                snapshot = await astream_turn({"messages": [{"role": "user", "content": nudge}]})
                final = ""
                for msg in reversed(snapshot.values.get("messages", [])):
                    if getattr(msg, "type", "") == "ai":
                        text_prop = getattr(msg, "text", None)
                        final = text_prop() if callable(text_prop) else str(msg.content)
                        break
            await queue.put({"event": "message", "text": final})
            await ctx.repo.add_message(trip_id, "assistant", final)
            # 记忆收尾（设计方案 5.2/5.3）：全部限时、失败只记日志、都在回复显示之后
            model = ctx.agents.get("profile_model")
            ops: dict = {}
            if user_text and model is not None:
                try:
                    ops = await asyncio.wait_for(
                        extract_and_apply(ctx.repo, model, user_id, trip_id,
                                          user_text, assistant_prev=final), 20)
                except asyncio.TimeoutError:
                    log.warning("[memory] 提炼超时（20 秒），本轮放弃")
                except Exception:
                    log.warning("[memory] 提炼失败（不影响回复）", exc_info=True)
            new_trip = await ctx.repo.get_trip(trip_id)
            version_changed = ((new_trip or {}).get("current_version_id") != old_version_id)
            for stale in stale_trips or []:                 # 兜底：上次没打招呼就结束的对话
                try:
                    await asyncio.wait_for(
                        review_conversation(ctx.repo, model, stale["id"], user_id), 30)
                except asyncio.TimeoutError:
                    log.warning("[memory] 兜底复盘超时：行程 %s", stale["id"])
                except Exception:
                    log.warning("[memory] 兜底复盘失败：行程 %s", stale["id"], exc_info=True)
            if is_checkpoint(ops, final, version_changed):   # 检查点：本轮回复之后复盘
                try:
                    await asyncio.wait_for(
                        review_conversation(ctx.repo, model, trip_id, user_id), 30)
                except asyncio.TimeoutError:
                    log.warning("[memory] 检查点复盘超时：行程 %s", trip_id)
                except Exception:
                    log.warning("[memory] 检查点复盘失败：行程 %s", trip_id, exc_info=True)
            if ops or version_changed or stale_trips:        # 有写入或行程变化：会话记忆作废
                session_memory.evict(user_id)
            await queue.put({"event": "done", "trip_id": trip_id})
        except Exception as e:
            log.exception("入口 Agent 本轮执行失败")
            await queue.put({"event": "error", "message": f"{type(e).__name__}: {e}"})

    dispatch_box = [0]                 # 本轮派发计数（零派发兜底用）
    lock = _trip_lock(trip_id)         # 同一行程并发请求互斥（单实例；多实例是已知限制 4.2）
    await lock.acquire()
    task = asyncio.create_task(run())
    phase_started = time.monotonic()   # 当前动作的起点；每个新动作开始时重置（用户要求分动作计时）
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=15)
            except asyncio.TimeoutError:
                if task.done():
                    break
                if time.monotonic() - phase_started > 300:
                    # 单个动作超过 5 分钟才算超时（排方案 / 体检 / 修复各自独立计时）
                    task.cancel()
                    yield _sse({"event": "error",
                                "message": "当前步骤超过 5 分钟未完成，已停止。已完成的部分都在行程栏里，请重试或换个问法。"})
                    break
                yield ": ping\n\n"   # SSE 心跳，防止连接超时
                continue
            yield _sse(item)
            # 新动作开始就重置计时：入口派发（dispatch）、排草稿后的体检
            # （agent_start）在用户眼里都是独立动作，各自有 5 分钟（用户要求）
            if item.get("event") in ("dispatch", "agent_start"):
                phase_started = time.monotonic()
            if item.get("event") in ("done", "error"):
                break
    finally:
        if not task.done():
            task.cancel()
        lock.release()


# ---------------------------------------------------------------- 行前复检
@router.post("/trips/{trip_id}/recheck")
async def force_recheck(trip_id: str, trip: dict = Depends(owned_trip)):
    """手动触发复检（忽略日期窗口）。平台定时器走公开的 /api/recheck/due。"""
    from travel_guard.scheduler.recheck import run_recheck_for_trip
    result = await run_recheck_for_trip(trip_id, force=True)
    return result


@public.get("/recheck/due")
async def recheck_due(request: Request):
    """平台定时触发器入口：扫描所有进入复检窗口的行程并逐个复检。

    不走登录（定时器没有用户），改用 X-Cron-Token 内部令牌校验。
    """
    from fastapi import Header
    from fastapi.responses import JSONResponse
    token = runtime.CTX.cfg.cron_token
    got = request.headers.get("x-cron-token") or ""
    if not token or got != token:
        return JSONResponse({"detail": "内部令牌不对"}, status_code=403)
    from travel_guard.scheduler.recheck import recheck_due_trips
    return await recheck_due_trips()


# ---------------------------------------------------------------- 记忆（“你记得我的什么”页面）
class MemoryProfileIn(BaseModel):
    field: str
    value: str = ""                  # 空 = 删除该字段


@router.get("/memory")
async def get_memory(user: dict = Depends(current_user)):
    """画像、笔记、往期行程。已停用/已拒绝的也返回，面板分组展示。"""
    repo = runtime.CTX.repo
    return {"profile": await repo.get_profile(user["user_id"]) or {},
            "notes": await repo.list_notes(user["user_id"]),
            "trips": await repo.recent_trips_for_memory(user["user_id"], limit=10)}


@router.patch("/memory/profile")
async def patch_memory_profile(body: MemoryProfileIn, user: dict = Depends(current_user)):
    """改画像。用户改的直接算“确定”；值为空表示删除。"""
    from travel_guard.memory.long_term import FIELDS
    if body.field not in FIELDS:
        raise HTTPException(400, "未知的画像字段")
    repo = runtime.CTX.repo
    uid = user["user_id"]
    profile = await repo.get_profile(uid) or {}
    if body.value.strip():
        old = profile.get(body.field) or {}
        profile[body.field] = {"value": body.value.strip(), "status": "confirmed",
                               "trip_ids": old.get("trip_ids") or []}
    else:
        profile.pop(body.field, None)
    await repo.save_profile(uid, profile)
    session_memory.evict(uid)        # 改完作废会话记忆（4.1）
    return {"ok": True, "profile": profile}


class MemoryNoteIn(BaseModel):
    text: str | None = None          # 改文字
    confirm: bool = False            # 设为长期（已停用的也可以这样恢复）


async def _own_note(repo, user_id: str, note_id: str) -> dict:
    notes = await repo.list_notes(user_id)
    note = next((n for n in notes if n["id"] == note_id), None)
    if not note:
        raise HTTPException(404, "笔记不存在")
    return note


@router.patch("/memory/notes/{note_id}")
async def patch_memory_note(note_id: str, body: MemoryNoteIn,
                            user: dict = Depends(current_user)):
    repo = runtime.CTX.repo
    uid = user["user_id"]
    await _own_note(repo, uid, note_id)
    fields: dict = {"last_seen_at": dt.datetime.now(dt.timezone.utc)}
    if body.text is not None and body.text.strip():
        fields["text"] = body.text.strip()
    if body.confirm:
        fields["status"] = "long"
    async with repo.lock_user(uid) as tx:
        await tx.update_note(note_id, **fields)
    session_memory.evict(uid)
    return {"ok": True}


@router.delete("/memory/notes/{note_id}")
async def delete_memory_note(note_id: str, user: dict = Depends(current_user)):
    """删除 = 标记“已拒绝”：保留记录是为了以后不再自动加入；面板里可以彻底清除。"""
    repo = runtime.CTX.repo
    uid = user["user_id"]
    await _own_note(repo, uid, note_id)
    async with repo.lock_user(uid) as tx:
        await tx.update_note(note_id, status="rejected",
                             last_seen_at=dt.datetime.now(dt.timezone.utc))
    session_memory.evict(uid)
    return {"ok": True}


# ---------------------------------------------------------------- 调试接口（回归样例用）
def _debug_enabled() -> bool:
    return bool(getattr(runtime.CTX.cfg, "allow_debug_context", False))


@router.get("/debug/context")
async def debug_context(trip_id: str, trip: dict = Depends(owned_trip),
                        user: dict = Depends(current_user)):
    """拼好的记忆上下文和轮数统计，供回归脚本断言。只在 ALLOW_DEBUG_CONTEXT=1 时存在。"""
    if not _debug_enabled():
        raise HTTPException(404, "未开启调试")
    repo = runtime.CTX.repo
    mem = await read_memory(repo, user["user_id"], exclude_trip_id=trip_id)
    blocks = build_memory_blocks(mem, trip_id)
    row = await repo._one("SELECT reviewed_turns FROM trips WHERE id = %s", (trip_id,))
    msgs = await repo.list_messages(trip_id)
    return {"blocks": blocks, "profile": profile_for_agents(mem, trip_id),
            "reviewed_turns": (row or {}).get("reviewed_turns"),
            "turns": sum(1 for m in msgs if m["role"] == "user")}


@router.post("/debug/review")
async def debug_review(trip_id: str, trip: dict = Depends(owned_trip),
                       user: dict = Depends(current_user)):
    """立刻对指定行程做一次复盘，不等检查点。只在 ALLOW_DEBUG_CONTEXT=1 时存在。"""
    if not _debug_enabled():
        raise HTTPException(404, "未开启调试")
    model = runtime.CTX.agents.get("profile_model")
    ran = await review_conversation(runtime.CTX.repo, model, trip_id, user["user_id"])
    session_memory.evict(user["user_id"])
    return {"reviewed": ran}


# ---------------------------------------------------------------- 二维码
@router.get("/qr")
async def qr(text: str):
    """把专属地图的 amapuri:// 链接转成二维码 PNG（手机高德扫码打开）。"""
    import qrcode
    img = qrcode.make(text)
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    from fastapi.responses import Response
    return Response(content=buf.getvalue(), media_type="image/png")


# ---------------------------------------------------------------- 页面
# 首页挂在应用根路径上（不能放进 prefix="/api" 的路由器），见 main.py
