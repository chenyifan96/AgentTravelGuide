"""目的地与去过地点：从行程 JSON 里确定性推断，写进行程表，供“往期行程”使用（记忆体系设计方案第 7 节）。

不调模型。地点的 city 字段由解析和探索 Agent 对齐地图时写入（如“成都”“三亚”）。
"""

from __future__ import annotations

from collections import Counter

# 算“去过”的地点类型。用餐、住宿、车站不算去过哪儿
_VISITED_KINDS = {"attraction"}


def _norm_city(city) -> str:
    """统一写法：去掉首尾空白和直辖市的“市”后缀（“上海市”和“上海”算同一个）。"""
    c = (city or "").strip()
    if len(c) > 2 and c.endswith("市"):
        c = c[:-1]
    return c


def infer_destination(itinerary: dict | None) -> str | None:
    """行程的目的地：地点里出现最多的城市。并列时取先出现的；没有城市信息返回 None。"""
    counts: Counter[str] = Counter()
    for day in (itinerary or {}).get("days") or []:
        for stop in day.get("stops") or []:
            city = _norm_city(stop.get("city"))
            if city:
                counts[city] += 1
    if not counts:
        return None
    return counts.most_common(1)[0][0]


def visited_places(itinerary: dict | None, limit: int = 8) -> list[str]:
    """这个行程去过的景点名，按行程顺序去重，最多 limit 个。"""
    names: list[str] = []
    for day in (itinerary or {}).get("days") or []:
        for stop in day.get("stops") or []:
            if stop.get("kind") in _VISITED_KINDS and stop.get("name") and stop["name"] not in names:
                names.append(stop["name"])
    return names[:limit]
