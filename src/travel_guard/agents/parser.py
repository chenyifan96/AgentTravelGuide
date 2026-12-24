"""行程解析 Agent 的 handler：文字或截图 -> 结构化行程（设计第 7.1 节）。"""

from __future__ import annotations

import base64
import io
import datetime as dt
import json
import logging
from pathlib import Path

from PIL import Image

from travel_guard.agents.factory import build_worker
from travel_guard.agents.schemas import Day, Itinerary, ParsedStop, Stop
from travel_guard.rules import dates as rdates

log = logging.getLogger(__name__)

# 原图最大边长（控制读图 token；入口看的是更小的缩略图，原图给解析）
_MAX_SIDE = 2000
# 单次最多带的图片数
_MAX_IMAGES = 3


def _load_image_b64(data: bytes, max_side: int = _MAX_SIDE) -> tuple[str, str] | None:
    """图片字节 -> (base64, mime)。先按最大边长缩小。"""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        return None
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode(), "image/png"


def _kind_of(name: str) -> str:
    """按名字粗判地点类型（ meals/车站等，规划时会细化）。"""
    for kw, kind in [
        ("机场", "airport"), ("高铁", "station"), ("火车", "station"), ("南站", "station"),
        ("北站", "station"), ("站)", "station"), ("饭店", "meal"), ("烤鸭", "meal"),
        ("餐厅", "meal"), ("火锅", "meal"), ("小吃", "meal"), ("午饭", "meal"), ("晚饭", "meal"),
        ("酒店", "hotel"), ("宾馆", "hotel"), ("民宿", "hotel"),
    ]:
        if kw in name:
            return kind
    return "attraction"


async def make_parser_handler(amap_tools, model):
    """构造派发工具的 handler。amap_tools 是 tools.build_tools() 的结果。"""
    from travel_guard import runtime

    worker = build_worker(
        model=model,
        tools=[],  # 读图一次出 JSON；地点对齐由代码侧完成（设计 7.1）
        prompt_name="parser",
        output=None,
    )
    # 说明：不用 ToolStrategy，因为输出要带图片多模态内容；
    # 提示词要求最终回复只输出一个 ```json 代码块，由代码解析。

    async def handle(task: str, state: dict, writer) -> tuple[str, dict]:
        repo = runtime.CTX.repo
        today = dt.date.today()

        trip_id = state.get("trip_id")
        if not trip_id:
            trip_id = await repo.create_trip(title="我的行程")

        # 收集要带的原图（实测格式：{"type":"image","base64":...,"mime_type":...}）
        image_ids = state.get("_pending_image_ids") or []
        image_blocks = []
        for image_id in image_ids[:_MAX_IMAGES]:
            row = await repo.get_image(image_id)
            if not row or not row.get("content"):
                continue   # 原图超过 24 小时被清理，只剩缩略图
            loaded = _load_image_b64(row["content"])
            if loaded:
                b64, mime = loaded
                image_blocks.append({"type": "image", "base64": b64, "mime_type": mime})
        if image_ids and not image_blocks:
            return "图片读取失败，请重新上传。", {}

        # 组任务消息：今天的日期和星期由代码算好
        text = (
            f"<上下文>\n今天：{rdates.describe(today)}\n"
            f"附图编号：{', '.join(image_ids) or '无'}\n</上下文>\n"
            f"用户消息：\n{task}"
        )
        content: list[dict] = [{"type": "text", "text": text}] + image_blocks

        writer({"event": "agent_progress", "agent": "parser", "message": "识别行程内容并对照高德地点"})
        result = await worker.ainvoke(
            {"messages": [{"role": "user", "content": content}]},
            config={"recursion_limit": 30},
        )
        raw = result["messages"][-1].content
        output = _extract_json(raw)
        if output is None:
            return "行程解析失败：模型没有返回合法的结构化结果，请换个说法重试。", {}

        itinerary, pending = await _to_itinerary(output, today, amap_tools)

        # 存版本
        version_id = await repo.save_version(
            trip_id, itinerary.model_dump(mode="json"), label="解析", source="parser")
        trip = await repo.get_trip(trip_id)
        update: dict = {"trip_id": trip_id, "active_version_id": version_id}
        days = itinerary.days
        updates = {"current_version_id": version_id}
        if days and all(d.date for d in days):
            updates["start_date"] = min(d.date for d in days).isoformat()
            updates["end_date"] = max(d.date for d in days).isoformat()
        if trip and trip["title"] == "我的行程" and itinerary.title:
            updates["title"] = itinerary.title[:40]
        await repo.update_trip(trip_id, **updates)

        # 摘要（不超过 300 字）
        stops_total = sum(len(d.stops) for d in days)
        lines = [f"已解析行程：{itinerary.title}，{len(days)} 天 {stops_total} 个地点（版本 {version_id}）。"]
        if pending:
            lines.append("待确认：" + "；".join(pending[:5]) + ("。" if len(pending) <= 5 else " 等。"))
            lines.append("请先向用户确认这些信息，确认后再做检查。")
        else:
            lines.append("可以直接进行行程体检了。")
        return "\n".join(lines), update

    return handle


def _extract_json(raw) -> dict | None:
    """从模型回复中提取 ```json 代码块；没有代码块就当整段是 JSON。"""
    text = raw if isinstance(raw, str) else "".join(
        b.get("text", "") for b in raw if isinstance(b, dict))
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0]
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0]
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        return None


async def _to_itinerary(output: dict, today: dt.date, amap_tools) -> tuple[Itinerary, list[str]]:
    """模型输出 -> 行程模型。日期和星期由代码换算；地点对齐由代码并发完成。"""
    import asyncio

    pending: list[str] = []
    day_dates: list[dt.date | None] = []
    for i, ds in enumerate(output.get("days") or []):
        d = rdates.parse_iso(ds) if ds else None
        if d is None and i == 0:
            pending.append("行程日期不完整，请确认出发日期")
        day_dates.append(d)

    parsed: list[ParsedStop] = []
    for s in output.get("stops") or []:
        parsed.append(ParsedStop(**{k: v for k, v in s.items() if k in ParsedStop.model_fields}))

    # 代码侧对齐：没有编号的地点有界并发查（个人版搜索 QPS 低，限 3 个在途并错峰启动）
    fallback_city = _infer_city(output)
    to_align = {i: ps for i, ps in enumerate(parsed) if not ps.poi_id}
    sem = asyncio.Semaphore(3)

    async def align_bounded(idx: int, ps: ParsedStop):
        async with sem:
            await asyncio.sleep(0.3 * idx)  # 错峰，避免触发 QPS 限制
            aligned = await _align_place(ps.name, ps.city or fallback_city, amap_tools)
            if aligned is None:  # 失败补试一次（可能是限流）
                await asyncio.sleep(1.5)
                aligned = await _align_place(ps.name, ps.city or fallback_city, amap_tools)
            return idx, aligned

    aligned_map = dict(await asyncio.gather(*[align_bounded(i, ps) for i, ps in to_align.items()]))
    for i, aligned in aligned_map.items():
        if aligned:
            parsed[i].poi_id, parsed[i].location, parsed[i].city = aligned
        else:
            pending.append(f"地点“{parsed[i].name}”没有对上高德地点，请确认")

    stops: list[Stop] = []
    name_count: dict[str, int] = {}
    for ps in parsed:
        n = name_count.get(ps.name, 0) + 1
        name_count[ps.name] = n
        stop_id = f"s{len(stops) + 1}" + (f"_{n}" if n > 1 else "")
        stops.append(Stop(
            stop_id=stop_id,
            name=ps.name,
            poi_id=ps.poi_id,
            location=ps.location,
            city=ps.city,
            kind=ps.kind if ps.kind != "attraction" else _kind_of(ps.name),
            start=rdates.parse_time_text(ps.time_text),
            note=ps.note,
        ))

    days: list[Day] = []
    n_days = max(len(day_dates), 1)
    raw_stops = output.get("stops") or []
    for i in range(n_days):
        d = day_dates[i] or (today + dt.timedelta(days=i))
        days.append(Day(
            date=d,
            weekday=rdates.weekday_str(d),
            stops=[s for j, s in enumerate(stops)
                   if j < len(raw_stops) and int(raw_stops[j].get("day_index", 1)) == i + 1],
        ))

    for extra in output.get("unresolved") or []:
        pending.append(f"看不清/存疑：{extra}")

    itinerary = Itinerary(
        title=(output.get("title") or "我的行程")[:40],
        days=days,
        travel_party=output.get("travel_party"),
        notes=output.get("notes") or [],
    )
    return itinerary, pending


def _infer_city(output: dict) -> str:
    notes = " ".join(output.get("notes") or [])
    for city in ["北京", "上海", "西安", "南京", "成都", "杭州", "广州", "厦门", "张家界"]:
        if city in output.get("title", "") + notes:
            return city
    return ""


async def _align_place(name: str, city: str, amap_tools) -> tuple[str | None, str | None, str | None] | None:
    """代码侧地点对齐：搜索 -> 取第一个候选的详情。
    搜索结果自带坐标时（百度 scope=2）直接用，省一次 ID 查询。"""
    search_raw = await amap_tools["poi_search"](name, city)
    try:
        candidates = json.loads(search_raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(candidates, list) or not candidates:
        return None
    if len(candidates) == 1 or city:
        c0 = candidates[0]
        if c0.get("location"):              # 搜索已带坐标：省一次 ID 查询
            return c0["poi_id"], c0["location"], (city or None)
        detail_raw = await amap_tools["poi_detail"](c0["poi_id"], name)
        try:
            detail = json.loads(detail_raw)
        except json.JSONDecodeError:
            return None
        if detail.get("poi_id"):
            return detail["poi_id"], detail.get("location"), detail.get("city")
    return None
