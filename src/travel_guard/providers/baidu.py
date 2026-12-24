"""百度地图提供方（服务端 REST + SN 校验）。

与高德提供方产出完全相同的统一形状。要点（2026-12-24 实测）：
- SN 校验：参数按"请求中出现的顺序"拼接（GET 不排序！），value 先做 utf8 编码，
  整串（含路径和 SK）再编码一次后取 MD5。
- 坐标系：百度返回 BD-09，统一转成 GCJ-02 存库和给 Agent；发给百度前再转回去。
- 地点详情有 shop_hours / regular_open_hour 字段，闭馆日核查不降级。
- 天气需要行政区划代码，而地理编码不返回它——天气委托给高德提供方（配额是分开的）。
- 批量算路端点在 SN 下无法通过，距离测量改用驾车路线规划（单起终点，够用）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from typing import Any
from urllib.parse import quote_plus

import httpx

from travel_guard.providers import BaiduUnavailable, ProviderError

log = logging.getLogger(__name__)

_BASE = "https://api.map.baidu.com"
_RETRY_DELAYS = (1.0, 2.0)


def _m_to_km(meters: Any) -> str:
    try:
        v = float(meters)
    except (TypeError, ValueError):
        return "?"
    return f"{v / 1000:.1f} 公里" if v >= 1000 else f"{v:.0f} 米"


def _s_to_min(seconds: Any) -> str:
    try:
        v = float(seconds)
    except (TypeError, ValueError):
        return "?"
    return f"{round(v / 60)} 分钟"


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def bd09_to_gcj02(lng: float, lat: float) -> tuple[float, float]:
    x_pi = math.pi * 3000.0 / 180.0
    x, y = lng - 0.0065, lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(x_pi * x)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x_pi * x)
    return round(z * math.cos(theta), 6), round(z * math.sin(theta), 6)


def gcj02_to_bd09(lng: float, lat: float) -> tuple[float, float]:
    x_pi = math.pi * 3000.0 / 180.0
    x, y = lng + 0.0065, lat + 0.006
    z = math.sqrt(x * x + y * y) + 0.00002 * math.sin(x_pi * x)
    theta = math.atan2(y, x) + 0.000003 * math.cos(x_pi * x)
    return round(z * math.cos(theta) + 0.000065, 6), round(z * math.sin(theta) + 0.000006, 6)


def haversine_m(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    """直线距离（米）。两套坐标系差异对直线距离的影响可忽略。"""
    from math import asin, cos, radians, sin, sqrt
    dlat = radians(lat2 - lat1)
    dlng = radians(lng2 - lng1)
    a = (sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlng / 2) ** 2)
    return 6371000 * 2 * asin(sqrt(a))


def _parse_lnglat_pair(text: str) -> tuple[float, float]:
    """GCJ-02 "经度,纬度" 文本 -> (经度, 纬度)。"""
    lng, lat = text.split(",")
    return float(lng), float(lat)


class BaiduProvider:
    supports_personal_map = False
    name = "baidu"      # 百度没有个人地图 API，导出降级为提示

    def __init__(self, server_ak: str, server_sk: str,
                 weather_fallback: Any = None, max_concurrency: int = 2,
                 min_interval_s: float = 0.45):
        """weather_fallback: async (city: str) -> 天气 dict 的回调。
        百度天气需要行政区划代码而我们的数据源拿不到，天气继续走高德（配额独立）。
        min_interval_s: 两次请求之间的最小间隔——百度个人版检索/路线 QPS 上限 3，
        限流到 2.5 QPS 留出余量，避免体检/规划并发时触发平台限流。"""
        self.ak = server_ak
        self.sk = server_sk
        self.weather_fallback = weather_fallback
        self._max = max_concurrency
        self._min_interval = min_interval_s
        self._sem: asyncio.Semaphore | None = None
        self._last_request = 0.0
        self._gate = asyncio.Lock()

    async def __aenter__(self) -> "BaiduProvider":
        self._sem = asyncio.Semaphore(self._max)
        return self

    async def __aexit__(self, *exc) -> None:
        self._sem = None

    async def _throttle(self) -> None:
        """全局匀速放行：保证任意两次请求的发起间隔不小于 min_interval_s。"""
        import time
        async with self._gate:
            wait = self._last_request + self._min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = time.monotonic()

    # ------------------------------------------------------------ 底层请求
    def _sn(self, path: str, ordered_params: list[tuple[str, str]]) -> str:
        """官方 SN：参数按发送顺序、value 做 utf8 编码拼接，整串（含路径和 SK）再编码一次后 MD5。"""
        params_str = "&".join(f"{k}={quote_plus(str(v))}" for k, v in ordered_params)
        whole = f"{path}?{params_str}{self.sk}"
        return hashlib.md5(quote_plus(whole).encode("utf-8")).hexdigest()

    async def _get(self, path: str, ordered_params: list[tuple[str, str]]) -> dict[str, Any]:
        if self._sem is None:               # 允许不经 __aenter__ 的简单使用
            await self.__aenter__()
        await self._throttle()              # 全局限流：体检/规划并发时稳住 QPS
        ordered_params = list(ordered_params) + [("output", "json"), ("ak", self.ak)]
        params_str = "&".join(f"{k}={quote_plus(str(v))}" for k, v in ordered_params)
        sn = self._sn(path, ordered_params)
        url = f"{_BASE}{path}?{params_str}&sn={sn}"

        last = "接口调用失败"
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                async with self._sem, httpx.AsyncClient(timeout=25) as client:
                    resp = await client.get(url)
                data = resp.json()
            except Exception as e:
                last = f"连接百度地图失败（{type(e).__name__}）"
                if attempt < len(_RETRY_DELAYS):
                    await asyncio.sleep(_RETRY_DELAYS[attempt])
                    continue
                raise BaiduUnavailable(last) from e
            status = str(data.get("status", "1"))
            if status == "0":
                return data
            msg = str(data.get("message", "")) or "接口返回失败"
            if "QPS" in msg or "并发" in msg or "频繁" in msg:
                last = "请求过于频繁（QPS 超限）"
                if attempt < len(_RETRY_DELAYS):
                    await asyncio.sleep(_RETRY_DELAYS[attempt])
                    continue
            if any(word in msg for word in ("配额", "限额", "超限", "quota")):
                raise BaiduUnavailable("调用配额已用完")
            last = msg
        raise BaiduUnavailable(last)

    # ------------------------------------------------------------ 地点
    async def poi_search(self, keywords: str, city: str = "") -> list[dict[str, Any]]:
        """按关键词+城市搜索（scope=2）：一次调用同时返回编号、坐标（已转 GCJ-02）
        和营业时间原文——省一次 ID 查询（个人版地点检索仅 100 次/天，省一半）。"""
        ordered = [("query", keywords), ("scope", "2"), ("page_size", "10")]
        if city:
            ordered += [("region", city), ("city_limit", "true")]
        data = await self._get("/place/v2/search", ordered)
        out = []
        for p in (data.get("results") or [])[:10]:
            if not isinstance(p, dict) or not p.get("uid"):
                continue
            di = p.get("detail_info") or {}
            loc = p.get("location") or {}
            location = None
            if loc.get("lng") is not None:
                lng, lat = bd09_to_gcj02(float(loc["lng"]), float(loc["lat"]))
                location = f"{lng},{lat}"
            out.append({
                "poi_id": f"bd:{p.get('uid')}",
                "name": p.get("name", ""),
                "address": p.get("address", ""),
                "type": di.get("tag") or di.get("label") or "",
                # scope=2 附带的字段：有了坐标就能省一次 ID 查询
                "location": location,
                "opentime_raw": (di.get("shop_hours") or di.get("regular_open_hour")
                                 or di.get("opening_hours") or "").strip() or None,
                "rating": di.get("overall_rating") or None,
            })
        return out

    async def poi_detail(self, poi_id: str, name: str = "") -> dict[str, Any] | None:
        """按地点编号查详情：坐标（已转 GCJ-02）、地址、营业时间原文。
        编号不是本厂商的（如高德时期的老行程）时，按名称重新搜索对齐。"""
        if not poi_id.startswith("bd:") and name:
            found = await self.poi_search(name)
            hit = next((c for c in found if c["name"] == name), None) or (found[0] if found else None)
            if not hit:
                raise ProviderError(f"百度没有搜到地点「{name}」，无法核查其开放信息")
            poi_id, name = hit["poi_id"], ""
        uid = poi_id[3:] if poi_id.startswith("bd:") else None
        if not uid:
            raise ProviderError(f"该地点编号（{poi_id[:24]}）来自高德，百度地图查不到。请重新搜索这个地点。")
        data = await self._get("/place/v2/detail", [
            ("uid", uid), ("scope", "2")])
        result = data.get("result") or {}
        if not result:
            return None
        di = result.get("detail_info") or {}
        loc = result.get("location") or {}
        location = None
        if loc.get("lng") is not None:
            lng, lat = bd09_to_gcj02(float(loc["lng"]), float(loc["lat"]))
            location = f"{lng},{lat}"
        return {
            "poi_id": f"bd:{uid}",
            "name": result.get("name", ""),
            "location": location,
            "address": result.get("address", ""),
            "city": None,
            "type": di.get("tag") or di.get("label") or "",
            "alias": di.get("new_alias") or None,
            "level": None,
            "rating": di.get("overall_rating") or None,
            "cost": di.get("price") or None,
            # 营业时间原文（可能有闭馆日信息）；2026-12-24 实测字段名
            "opentime_raw": (di.get("shop_hours") or di.get("regular_open_hour")
                             or di.get("opening_hours") or "").strip() or None,
        }

    async def poi_nearby(self, keywords: str, location: str, radius: int = 3000) -> list[dict[str, Any]]:
        """按中心坐标（GCJ-02）+半径搜周边地点。发给百度前转成 BD-09。"""
        lng, lat = _parse_lnglat_pair(location)
        blng, blat = gcj02_to_bd09(lng, lat)
        data = await self._get("/place/v2/search", [
            ("query", keywords), ("location", f"{blat},{blng}"),
            ("radius", str(radius)), ("scope", "2"), ("page_size", "10")])
        out = []
        for p in (data.get("results") or [])[:10]:
            if not isinstance(p, dict) or not p.get("uid"):
                continue
            di = p.get("detail_info") or {}
            loc = p.get("location") or {}
            location = None
            if loc.get("lng") is not None:
                lng, lat = bd09_to_gcj02(float(loc["lng"]), float(loc["lat"]))
                location = f"{lng},{lat}"
            out.append({
                "poi_id": f"bd:{p.get('uid')}",
                "name": p.get("name", ""),
                "address": p.get("address", ""),
                "type": di.get("tag") or di.get("label") or "",
                "location": location,
                "opentime_raw": (di.get("shop_hours") or di.get("regular_open_hour")
                                 or "").strip() or None,
            })
        return out

    async def geo(self, address: str, city: str = "") -> dict[str, Any] | None:
        ordered = [("address", address)]
        if city:
            ordered += [("city", city)]
        data = await self._get("/geocoding/v3", ordered)
        result = data.get("result") or {}
        loc = result.get("location") or {}
        if not loc:
            return None
        lng, lat = bd09_to_gcj02(float(loc["lng"]), float(loc["lat"]))
        return {
            "location": f"{lng},{lat}",
            "country": "中国",
            "province": None,
            "city": None,
            "district": None,
            "adcode": None,
            "level": result.get("level"),
        }

    # ------------------------------------------------------------ 路线与距离
    async def measure_distance(self, origins: str, destination: str, type: str = "1") -> list[dict[str, Any]]:
        """距离测量。type: 1=驾车 0=直线 3=步行。
        百度的批量算路端点在 SN 校验下不可用，改用驾车路线规划（逐起点）。"""
        origin_list = [o for o in origins.split("|") if o]
        dest_lng, dest_lat = _parse_lnglat_pair(destination)
        out = []
        for origin in origin_list:
            o_lng, o_lat = _parse_lnglat_pair(origin)
            if type == "0":                        # 直线距离
                meters = haversine_m(o_lng, o_lat, dest_lng, dest_lat)
                out.append({"distance_m": round(meters), "duration_min": None,
                            "distance": _m_to_km(round(meters)), "duration": None})
                continue
            mode = "walking" if type == "3" else "driving"
            o_bd = gcj02_to_bd09(o_lng, o_lat)
            d_bd = gcj02_to_bd09(dest_lng, dest_lat)
            data = await self._get(f"/direction/v2/{mode}", [
                ("origin", f"{o_bd[1]},{o_bd[0]}"),
                ("destination", f"{d_bd[1]},{d_bd[0]}")])
            routes = (data.get("result") or {}).get("routes") or []
            if routes:
                meters = _num(routes[0].get("distance"))
                seconds = _num(routes[0].get("duration"))
                out.append({"distance_m": meters,
                            "duration_min": round(seconds / 60) if seconds is not None else None,
                            "distance": _m_to_km(meters), "duration": _s_to_min(seconds)})
            else:
                out.append({"distance_m": None, "duration_min": None,
                            "distance": "?", "duration": "?"})
        return out

    async def route_summary(self, origin: str, destination: str, city: str = "",
                            cityd: str = "", mode: str = "transit") -> dict[str, Any] | None:
        """路线摘要（已压缩）。公交用 direction/v2/transit；驾车/步行同理。"""
        o_lng, o_lat = _parse_lnglat_pair(origin)
        d_lng, d_lat = _parse_lnglat_pair(destination)
        o_bd = gcj02_to_bd09(o_lng, o_lat)
        d_bd = gcj02_to_bd09(d_lng, d_lat)
        if mode == "transit" and not city:
            raise ProviderError("公交路线必须提供起点城市 city")
        ordered = [("origin", f"{o_bd[1]},{o_bd[0]}"),
                   ("destination", f"{d_bd[1]},{d_bd[0]}")]
        if mode == "transit":
            ordered += [("city", city)]
        path = f"/direction/v2/{mode if mode in ('driving', 'walking', 'transit') else 'driving'}"
        data = await self._get(path, ordered)
        routes = (data.get("result") or {}).get("routes") or []
        if not routes:
            return None
        r0 = routes[0]
        if mode == "transit":
            options = []
            for route in routes[:2]:
                steps = route.get("steps") or []
                parts = [s.get("instructions", "") for s in steps if s.get("instructions")]
                walking_m = sum(
                    _num(s.get("distance")) or 0
                    for s in steps if str(s.get("instructions", "")).startswith("步行"))
                options.append({
                    "duration": _s_to_min(route.get("duration")),
                    "walking_distance": _m_to_km(walking_m),
                    "plan": "；".join(parts)[:220] if parts else "（未解析出具体换乘）",
                })
            return {"distance": _m_to_km(r0.get("distance")), "options": options}
        return {"distance": _m_to_km(r0.get("distance")),
                "duration": _s_to_min(r0.get("duration")),
                "strategy": "百度路线规划"}

    # ------------------------------------------------------------ 天气
    async def weather(self, city: str) -> dict[str, Any]:
        if self.weather_fallback is not None:
            return await self.weather_fallback(city)
        raise ProviderError("天气服务未配置")

    # ------------------------------------------------------------ 唤起链接与导出
    async def navi_link(self, lon: str, lat: str) -> str:
        """目的地（GCJ-02）-> 百度地图网页导航链接（无需 Key，浏览器打开）。"""
        return ("https://api.map.baidu.com/direction?"
                f"destination={lat},{lon}&mode=driving&coord_type=gcj02"
                "&output=html&src=travel_guard")

    async def taxi_link(self, slon: str, slat: str, sname: str,
                        dlon: str, dlat: str, dname: str) -> str:
        """起终点（GCJ-02）-> 百度地图打车调起链接（手机百度地图打开）。"""
        return ("baidumap://map/taxi?"
                f"sname={quote_plus(sname or '')}&slat={slat}&slon={slon}"
                f"&dname={quote_plus(dname or '')}&dlat={dlat}&dlon={dlon}"
                "&coord_type=gcj02&src=travel_guard")

    async def personal_map(self, org_name: str, line_list: list[dict[str, Any]]) -> str:
        raise ProviderError(
            "百度地图暂不支持一键生成专属地图链接。可以把行程截图留存，"
            "或等高德额度恢复后使用\"导出到高德\"。")
