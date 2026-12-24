"""HTTP 路由与 SSE 推送（代码设计方案第 11 节）。"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
import logging
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image
from pydantic import BaseModel, Field

from travel_guard import runtime
from travel_guard.agents.entry import UserContext, build_context_message
from travel_guard.rules import dates as rdates
from travel_guard.rules import schedule as rsched

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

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
async def upload_image(file: UploadFile = File(...)):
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
        buf_full.getvalue(), "image/png", buf_thumb.getvalue())
    return {"image_id": image_id}


# ---------------------------------------------------------------- 行程
class TripIn(BaseModel):
    title: str = "我的行程"


@router.get("/trips")
async def list_trips():
    """历史规划列表（新规划 / 切换历史行程用）。"""
    return await runtime.CTX.repo.list_trips()


@router.post("/trips")
async def create_trip(body: TripIn):
    trip_id = await runtime.CTX.repo.create_trip(body.title[:40])
    return {"trip_id": trip_id}


class TripRename(BaseModel):
    title: str
    start_date: str | None = None      # 可选：没有行程版本时直接改出发日期
    end_date: str | None = None        # 可选：同上，改返程日期


@router.patch("/trips/{trip_id}")
async def rename_trip(trip_id: str, body: TripRename):
    """改名；也可直接改起止日期（行程还没有版本时用，有版本应走版本平移接口）。"""
    repo = runtime.CTX.repo
    trip = await repo.get_trip(trip_id)
    if not trip:
        raise HTTPException(404, "行程不存在")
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
    return {"renamed": trip_id, **fields}


@router.delete("/trips/{trip_id}")
async def delete_trip(trip_id: str):
    await runtime.CTX.repo.delete_trip(trip_id)
    # 对话状态（检查点）在另一套表里，没有外键，这里单独删
    try:
        await runtime.CTX.checkpointer.delete_thread(trip_id)
    except Exception:
        logging.warning("删除行程 %s 的对话检查点失败", trip_id, exc_info=True)
    return {"deleted": trip_id}


@router.get("/trips/{trip_id}")
async def get_trip(trip_id: str):
    repo = runtime.CTX.repo
    trip = await repo.get_trip(trip_id)
    if not trip:
        raise HTTPException(404, "行程不存在")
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
async def activate_version(trip_id: str, version_id: str):
    repo = runtime.CTX.repo
    if not await repo.get_trip(trip_id):
        raise HTTPException(404, "行程不存在")
    version = await repo.get_version(version_id)
    if not version or version["trip_id"] != trip_id:
        raise HTTPException(404, "版本不存在")
    await repo.update_trip(trip_id, current_version_id=version_id)
    return {"activated": version_id, "label": version["label"]}


# ---------------------------------------------------------------- 版本改名 / 平移日期

class VersionLabelIn(BaseModel):
    label: str = ""


class VersionDatesIn(BaseModel):
    start_date: str          # 新的出发日期，YYYY-MM-DD
    end_date: str | None = None   # 可选：新的返程日期（与出发日一起决定天数）


@router.patch("/versions/{version_id}/label")
async def rename_version(version_id: str, body: VersionLabelIn):
    """版本改名：页签上双击名字修改。"""
    repo = runtime.CTX.repo
    version = await repo.get_version(version_id)
    if not version:
        raise HTTPException(404, "版本不存在")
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
async def trip_todos(trip_id: str):
    """出发前待办清单：从当前版本的体检数据确定性拼装，附已办标记。"""
    from travel_guard.agents.checker import prep_items
    repo = runtime.CTX.repo
    trip = await repo.get_trip(trip_id)
    if not trip:
        raise HTTPException(404, "行程不存在")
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
async def toggle_todo(trip_id: str, body: TodoToggle):
    repo = runtime.CTX.repo
    if not await repo.get_trip(trip_id):
        raise HTTPException(404, "行程不存在")
    await repo.set_todo_done(trip_id, body.key, body.done)
    return {"key": body.key, "done": body.done}


@router.patch("/versions/{version_id}/dates")
async def shift_version_dates(version_id: str, body: VersionDatesIn):
    """平移版本日期：侧栏上改出发/返程日期，全部天数整体顺延/提前并对齐天数。"""
    repo = runtime.CTX.repo
    version = await repo.get_version(version_id)
    if not version:
        raise HTTPException(404, "版本不存在")
    return await _shift_version_dates(repo, version, body.start_date, body.end_date)


@router.get("/trips/{trip_id}/versions/{version_id}")
async def get_version(trip_id: str, version_id: str):
    repo = runtime.CTX.repo
    if not await repo.get_trip(trip_id):
        raise HTTPException(404, "行程不存在")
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
async def list_messages(trip_id: str):
    if not await runtime.CTX.repo.get_trip(trip_id):
        raise HTTPException(404, "行程不存在")
    return await runtime.CTX.repo.list_messages(trip_id)


# ---------------------------------------------------------------- 对话（SSE）
class ChatIn(BaseModel):
    text: str = ""
    image_ids: list[str] = Field(default_factory=list)


@router.post("/trips/{trip_id}/chat")
async def chat(trip_id: str, body: ChatIn):
    repo = runtime.CTX.repo
    trip = await repo.get_trip(trip_id)
    if not trip:
        raise HTTPException(404, "行程不存在")
    if not body.text and not body.image_ids:
        raise HTTPException(400, "消息不能为空")

    for image_id in body.image_ids:
        img = await repo.get_image(image_id)
        if img:
            await repo.update_image_trip(image_id, trip_id)

    user_content = body.text or "（发来了截图）"
    if body.image_ids:
        user_content += f"\n[附图：{'、'.join(body.image_ids)}]"
    await repo.add_message(trip_id, "user", user_content)

    return StreamingResponse(
        _chat_stream(trip_id, body.text, body.image_ids),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse(event: dict) -> str:
    return f"event: {event.get('event', 'message')}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


async def _extract_profile(ctx, user_text: str) -> None:
    """从用户消息抽取画像增量并合并入库（跨会话保留）。"""
    from travel_guard.agents.factory import load_prompt

    model = ctx.agents.get("profile_model")
    if model is None:
        return
    result = await model.ainvoke([
        {"role": "system", "content": load_prompt("profile")},
        {"role": "user", "content": user_text[:500]},
    ])
    msg = result["messages"][-1] if isinstance(result, dict) else result
    text = getattr(msg, "text", None)
    text = text if isinstance(text, str) else str(msg.content)
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0]
    delta = json.loads(text.strip())
    if not isinstance(delta, dict) or not delta:
        return
    current = await ctx.repo.get_profile("local") or {}
    merged = {**current, **{k: v for k, v in delta.items() if v}}
    for k in ("preferences",):
        if current.get(k) and delta.get(k):
            merged[k] = list(dict.fromkeys([*current[k], *delta[k]]))
    await ctx.repo.save_profile("local", merged)


async def _chat_stream(trip_id: str, text: str, image_ids: list[str]):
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

    user_text = text or "（发来了截图）"
    profile = await runtime.CTX.repo.get_profile("local")
    content: list[dict] = [{"type": "text", "text":
        build_context_message(today, trip, itinerary, profile) + "\n用户消息：\n" + user_text}]
    # 入口只看缩略图（实测完整截图会让它自己分析行程、把星期算错）
    for image_id in image_ids:
        img = await ctx.repo.get_image(image_id)
        if img and img.get("thumb_path") and Path(img["thumb_path"]).exists():
            import base64
            b64 = base64.b64encode(Path(img["thumb_path"]).read_bytes()).decode()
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
            # 画像抽取在回复之后做（应用层钩子，不经过入口 Agent，硬规则 2 不破）
            if user_text:
                try:
                    await _extract_profile(ctx, user_text)
                except Exception:
                    log.warning("画像抽取失败", exc_info=True)
            await queue.put({"event": "done", "trip_id": trip_id})
        except Exception as e:
            log.exception("入口 Agent 本轮执行失败")
            await queue.put({"event": "error", "message": f"{type(e).__name__}: {e}"})

    dispatch_box = [0]                 # 本轮派发计数（零派发兜底用）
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


# ---------------------------------------------------------------- 行前复检
@router.post("/trips/{trip_id}/recheck")
async def force_recheck(trip_id: str):
    """手动触发复检（忽略日期窗口）。平台定时器也可调 GET /api/recheck/due。"""
    from travel_guard.scheduler.recheck import run_recheck_for_trip
    result = await run_recheck_for_trip(trip_id, force=True)
    return result


@router.get("/recheck/due")
async def recheck_due():
    """平台定时触发器入口：扫描所有进入复检窗口的行程并逐个复检。"""
    from travel_guard.scheduler.recheck import recheck_due_trips
    return await recheck_due_trips()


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
