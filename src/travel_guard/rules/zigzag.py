"""折返规则：跨区折返、跨城跳（设计 7.4 zigzag）。纯坐标计算，不调接口。"""

from __future__ import annotations

import datetime as dt
import math


def _haversine_m(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    """两个经纬度之间的球面距离（米）。"""
    lon1, lat1, lon2, lat2 = map(math.radians, (p1[0], p1[1], p2[0], p2[1]))
    dlon, dlat = lon2 - lon1, lat2 - lat1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(a))


def _parse(loc: str | None) -> tuple[float, float] | None:
    if not loc or "," not in loc:
        return None
    try:
        lon, lat = loc.split(",")
        return float(lon), float(lat)
    except ValueError:
        return None


def _reversals(pts: list) -> int:
    """相邻两段路线的方向夹角超过 135° 记一次折返。"""
    vecs = []
    for (lon1, lat1), (lon2, lat2) in zip([p[2] for p in pts], [p[2] for p in pts][1:]):
        # 小范围等距柱面近似（米）
        mx = (lon2 - lon1) * 111320 * math.cos(math.radians((lat1 + lat2) / 2))
        my = (lat2 - lat1) * 110540
        vecs.append((mx, my))
    count = 0
    for (x1, y1), (x2, y2) in zip(vecs, vecs[1:]):
        n1 = math.hypot(x1, y1)
        n2 = math.hypot(x2, y2)
        if n1 == 0 or n2 == 0:
            continue
        cos = (x1 * x2 + y1 * y2) / (n1 * n2)
        cos = max(-1.0, min(1.0, cos))
        if math.degrees(math.acos(cos)) > 135:
            count += 1
    return count


def zigzag_risks(stops: list[dict], day_date: dt.date, legs: list[dict] | None = None) -> list[dict]:
    """一天的折返判断，两个条件满足其一即报：

    1. 方向折返：相邻两段路夹角 > 135° 的次数 >= 2（跨江/跨区来回穿的典型形态）；
    2. 绕路系数：路程 / 最远两点直线距离 > 2.2。
    """
    risks: list[dict] = []
    pts = [(s.get("stop_id"), s.get("name"), _parse(s.get("location"))) for s in stops]
    pts = [(sid, n, p) for sid, n, p in pts if p]
    if len(pts) < 3:
        return risks
    span = max(_haversine_m(pts[i][2], pts[j][2])
               for i in range(len(pts)) for j in range(i + 1, len(pts)))
    path = None
    if legs and len(legs) == len(pts) - 1 and all(l.get("distance_m") for l in legs):
        path = sum(l["distance_m"] for l in legs)
    else:
        path = sum(_haversine_m(pts[i][2], pts[i + 1][2]) for i in range(len(pts) - 1))
    bounces = _reversals(pts)
    ratio = path / span if span > 0 else 0
    if bounces >= 2 or ratio > 2.2:
        risks.append({
            "level": "medium", "kind": "backtrack", "found_by": "transport",
            "date": day_date.isoformat(),
            "stop_ids": [p[0] for p in pts],
            "title": "当天路线明显折返",
            "detail": f"按顺序走的总路程约 {path / 1000:.1f} 公里，最远两点直线 {span / 1000:.1f} 公里"
                      f"（绕路系数 {ratio:.1f}），路线方向折返 {bounces} 次，"
                      f"说明在两地之间来回穿。顺序：{' → '.join(p[1] for p in pts)}",
            "suggestion": "按地理顺序重排当天的地点，把同方向的放在一起",
            "sources": [], "status": {"state": "verified"},
        })
    return risks
