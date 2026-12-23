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

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

_THUMB_SIDE = 512


# ---------------------------------------------------------------- 配置
@router.get("/config")
async def get_config():
    cfg = runtime.CTX.cfg
    return {
        "has_map": cfg.has_map,
        "map_key": cfg.amap_maps_web_key if cfg.has_map else "",
        "map_secret": cfg.amap_maps_web_key_encrypt if cfg.has_map else "",
    }


# ---------------------------------------------------------------- 图片
@router.post("/images")
async def upload_image(file: UploadFile = File(...)):
    cfg = runtime.CTX.cfg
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

    image_id = await runtime.CTX.repo.save_image("", "")  # 先占位拿 id
    base = cfg.data_path / "images"
    path = base / f"{image_id}.png"
    img.save(path, format="PNG")

    # 缩略图：入口 Agent 只看缩略图（实测完整截图会让入口跑偏且变慢）
    thumb = img.copy()
    w, h = thumb.size
    if max(w, h) > _THUMB_SIDE:
        scale = _THUMB_SIDE / max(w, h)
        thumb = thumb.resize((int(w * scale), int(h * scale)))
    thumb_path = base / f"{image_id}.thumb.jpg"
    thumb.save(thumb_path, format="JPEG", quality=85)

    await runtime.CTX.repo.update_image_paths(image_id, str(path), str(thumb_path))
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


@router.patch("/trips/{trip_id}")
async def rename_trip(trip_id: str, body: TripRename):
    repo = runtime.CTX.repo
    if not await repo.get_trip(trip_id):
        raise HTTPException(404, "行程不存在")
    await repo.update_trip(trip_id, title=body.title.strip()[:40] or "我的行程")
    return {"renamed": trip_id, "title": body.title.strip()[:40]}


@router.delete("/trips/{trip_id}")
async def delete_trip(trip_id: str):
    import os
    files = await runtime.CTX.repo.delete_trip(trip_id)
    for path in files:  # 图片文件一并清理
        try:
            os.remove(path)
        except OSError:
            pass
    return {"deleted": trip_id}


@router.get("/trips/{trip_id}")
async def get_trip(trip_id: str):
    repo = runtime.CTX.repo
    trip = await repo.get_trip(trip_id)
    if not trip:
        raise HTTPException(404, "行程不存在")
    versions = await repo.list_versions(trip_id)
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
