"""高德返回字段的解析与压缩。

字段名（如 opentime2）不在高德公开文档里，是 2026-12 实测看到的，可能变。
所有字段名只允许出现在本文件，其他模块只用统一的输出模型。
"""

from __future__ import annotations

from typing import Any

# 接口错误码 -> 用户能看懂的原因（代码设计方案第 12 节：如实回复）
INFO_REASONS = {
    "10001": "Key 无效或未开通对应服务",
    "10003": "每日调用量已用完",
    "10009": "Key 类型与接口不匹配",
    "10014": "调用量超限",
    "10019": "请求过于频繁（QPS 超限）",
    "10021": "请求过于频繁（QPS 超限）",
    "20003": "日调用量已用完",
    "CUQPS_HAS_EXCEEDED_THE_LIMIT": "请求过于频繁（QPS 超限）",
    "USER_DAILY_QUERY_OVER_LIMIT": "每日调用量已用完",
}


def error_reason(resp: dict[str, Any]) -> str | None:
    """status=0 时给出原因，否则返回 None。"""
    if str(resp.get("status", "1")) != "0":
        return None
    info = str(resp.get("info", ""))
    infocode = str(resp.get("infocode", ""))
    return INFO_REASONS.get(infocode) or INFO_REASONS.get(info) or (info or "接口返回失败")


# ---------------------------------------------------------------- 详情

def parse_poi_detail(raw: dict[str, Any]) -> dict[str, Any] | None:
    """maps_search_detail 的 JSON -> 统一地点详情。"""
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    return {
        "poi_id": raw.get("id"),
        "name": raw.get("name", ""),
        "location": raw.get("location") or None,   # "经度,纬度"
        "address": raw.get("address", ""),
        "city": (raw.get("city") or "").strip("市") or None,
        "type": raw.get("type", ""),
        "alias": raw.get("alias") or None,
        "level": raw.get("level") or None,          # "AAAAA" 等
        "rating": raw.get("rating") or None,
        "cost": raw.get("cost") or None,            # 人均消费
        # 营业时间原文：opentime2 常带闭馆日和停止检票时间；open_time 是简版
        "opentime_raw": (raw.get("opentime2") or raw.get("open_time") or "").strip() or None,
    }


def parse_poi_list(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """maps_text_search / maps_around_search 的 JSON -> 候选列表（最多 10 条）。"""
    pois = raw.get("pois") or []
    out = []
    for p in pois[:10]:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        out.append({
            "poi_id": p.get("id"),
            "name": p.get("name", ""),
            "address": p.get("address", ""),
            "type": p.get("typecode") or p.get("type", ""),
        })
    return out


def parse_geo(raw: dict[str, Any]) -> dict[str, Any] | None:
    """maps_geo 的 JSON -> 坐标和行政区划。"""
    results = raw.get("results") or []
    if not results:
        return None
    r = results[0]
    return {
        "location": r.get("location"),
        "country": r.get("country"),
        "province": r.get("province"),
        "city": (r.get("city") or "").strip("市") or None,
        "district": r.get("district") or None,
        "adcode": r.get("adcode"),
        "level": r.get("level"),
    }


# ---------------------------------------------------------------- 天气

def parse_weather(raw: dict[str, Any]) -> dict[str, Any]:
    """maps_weather 的 JSON -> 预报列表（实测今天起 4 天，城市级）。"""
    casts = raw.get("forecasts") or []
    forecasts = []
    for c in casts:
        forecasts.append({
            "date": c.get("date"),
            "weekday": c.get("week"),
            "dayweather": c.get("dayweather"),
            "nightweather": c.get("nightweather"),
            "daytemp": c.get("daytemp"),
            "nighttemp": c.get("nighttemp"),
            "daywind": f'{c.get("daywind", "")}{c.get("daypower", "")}'.strip(),
        })
    return {"city": raw.get("city"), "forecasts": forecasts}


# ---------------------------------------------------------------- 路线压缩
# 原始公交规划一次返回约 2.5 万字符，进 Agent 上下文前必须压到两百字以内。

def _m_to_km(text: Any) -> str:
    try:
        m = float(text)
    except (TypeError, ValueError):
        return "?"
    return f"{m / 1000:.1f} 公里" if m >= 1000 else f"{m:.0f} 米"


def _s_to_min(text: Any) -> str:
    try:
        s = float(text)
    except (TypeError, ValueError):
        return "?"
    return f"{round(s / 60)} 分钟"


def _num(text: Any) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def summarize_distance(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """maps_distance -> 数值 + 可读文本，规则引擎用数值。"""
    out = []
    for r in raw.get("results") or []:
        meters = _num(r.get("distance"))
        seconds = _num(r.get("duration"))
        out.append({
            "distance_m": meters,
            "duration_min": round(seconds / 60) if seconds is not None else None,
            "distance": _m_to_km(r.get("distance")),
            "duration": _s_to_min(r.get("duration")),
        })
    return out


def summarize_driving_or_walking(raw: dict[str, Any]) -> dict[str, Any] | None:
    """maps_direction_driving / maps_direction_walking -> 压缩摘要。

    结构注意（2026-12-23 实测）：托管 MCP 返回的 paths 在顶层，
    没有公开文档里 route.paths 的嵌套——两种形状都兼容。
    """
    paths = raw.get("paths") or []
    if not paths:
        route = raw.get("route") or {}
        paths = route.get("paths") or []
    if not paths:
        return None
    p = paths[0]
    return {
        "distance": _m_to_km(p.get("distance")),
        "duration": _s_to_min(p.get("duration")),
        "strategy": raw.get("strategy") or raw.get("route", {}).get("strategy"),
    }


def summarize_transit(raw: dict[str, Any]) -> dict[str, Any] | None:
    """maps_direction_transit_integrated -> 压缩摘要（前 2 个方案）。"""
    transits = raw.get("transits") or []
    if not transits:
        return None
    options = []
    for t in transits[:2]:
        parts: list[str] = []
        for seg in t.get("segments") or []:
            walking = seg.get("walking") or {}
            wd = walking.get("distance")
            if wd and float(wd) > 0:
                parts.append(f"步行{_m_to_km(wd)}")
            bus = seg.get("bus") or {}
            for line in bus.get("buslines") or []:
                name = line.get("name", "线路")
                dep = (line.get("departure_stop") or {}).get("name", "")
                arr = (line.get("arrival_stop") or {}).get("name", "")
                via = line.get("via_num") or line.get("via_stops") or ""
                via_txt = f" 经{via}站" if via else ""
                seg_txt = f"乘 {name}"
                if dep or arr:
                    seg_txt += f"（{dep}→{arr}）"
                seg_txt += via_txt
                parts.append(seg_txt)
            railway = seg.get("railway") or {}
            for line in railway.get("train") if isinstance(railway.get("train"), list) else [railway] if railway else []:
                if isinstance(line, dict) and line.get("name"):
                    parts.append(f"乘火车 {line['name']}")
        options.append({
            "duration": _s_to_min(t.get("duration")),
            "walking_distance": _m_to_km(t.get("walking_distance")),
            "plan": "；".join(parts) if parts else "（未解析出具体换乘）",
        })
    return {
        "distance": _m_to_km(raw.get("distance")),
        "options": options,
    }
