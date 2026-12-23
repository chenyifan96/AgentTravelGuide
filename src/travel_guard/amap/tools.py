"""给 Agent 用的精简工具 + 进程内共享缓存。

Agent 拿到的不是原始 MCP 工具，而是这里封装后的版本：
原始返回先压缩，避免大 JSON 撑爆上下文（公交规划一次约 2.5 万字符）。
所有工具出错时返回"查询失败：<原因>"文本，让 Agent 如实转达，不吞错。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from travel_guard.amap import models as m
from travel_guard.amap.client import AmapMcp, AmapUnavailable

log = logging.getLogger(__name__)


class MemoryCache:
    """进程内 TTL 缓存。第二期换成业务库的共享缓存表。"""

    def __init__(self) -> None:
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any | None:
        hit = self._store.get(key)
        if not hit:
            return None
        at, value = hit
        if time.time() - at > self._ttl(key):
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        self._store[key] = (time.time(), value)

    @staticmethod
    def _ttl(key: str) -> float:
        if key.startswith("poi:"):
            return 7 * 86400     # 坐标和营业时间 7 天
        if key.startswith("route:"):
            return 86400         # 路线 24 小时
        return 3 * 3600          # 天气 3 小时


def _err(e: Exception) -> str:
    return f"查询失败：{e}"


def build_tools(amap: AmapMcp) -> dict[str, Any]:
    """构造精简工具集合。返回 {名称: 可调用函数}，供各 Agent 挑选注册。"""
    cache = MemoryCache()

    # ------------------------------------------------------------ 地点
    async def poi_search(keywords: str, city: str = "") -> str:
        """按关键词+城市搜索高德地点，返回候选列表（编号、名称、地址、类型，最多 10 条）。"""
        key = f"search:{city}:{keywords}"
        hit = cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            args: dict[str, Any] = {"keywords": keywords}
            if city:
                args["city"] = city
                args["citylimit"] = True
            raw = await amap.call("maps_text_search", **args)
            out = m.parse_poi_list(raw)
        except AmapUnavailable as e:
            return _err(e)
        cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    async def poi_detail(poi_id: str) -> str:
        """按高德地点编号查详情：坐标、城市、类型、等级、评分、营业时间原文。"""
        key = f"poi:{poi_id}"
        hit = cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            raw = await amap.call("maps_search_detail", id=poi_id)
            out = m.parse_poi_detail(raw)
        except AmapUnavailable as e:
            return _err(e)
        if out is None:
            return "查询失败：没有查到该地点编号的详情"
        cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    async def resolve_place(name: str, city: str = "") -> str:
        """地点名 -> 唯一确定的坐标详情（内部连搜两次）。多个候选时返回列表让 Agent 判断。"""
        try:
            args: dict[str, Any] = {"keywords": name}
            if city:
                args["city"] = city
                args["citylimit"] = True
            raw = await amap.call("maps_text_search", **args)
            candidates = m.parse_poi_list(raw)
            if not candidates:
                return json.dumps({"resolved": False, "reason": "没有搜到该地点"}, ensure_ascii=False)
            if len(candidates) == 1 or city:
                raw_detail = await amap.call("maps_search_detail", id=candidates[0]["poi_id"])
                detail = m.parse_poi_detail(raw_detail)
                if detail:
                    return json.dumps({"resolved": True, **detail}, ensure_ascii=False)
            return json.dumps({"resolved": False, "candidates": candidates}, ensure_ascii=False)
        except AmapUnavailable as e:
            return _err(e)

    async def geo(address: str, city: str = "") -> str:
        """结构化地址 -> 坐标和行政区划。"""
        try:
            args: dict[str, Any] = {"address": address}
            if city:
                args["city"] = city
            raw = await amap.call("maps_geo", **args)
            out = m.parse_geo(raw)
        except AmapUnavailable as e:
            return _err(e)
        return json.dumps(out or {"resolved": False}, ensure_ascii=False)

    async def poi_nearby(keywords: str, location: str, radius: int = 3000) -> str:
        """按中心坐标+半径搜周边地点（默认 3 公里）。"""
        try:
            raw = await amap.call("maps_around_search",
                                  keywords=keywords, location=location, radius=str(radius))
            out = m.parse_poi_list(raw)
        except AmapUnavailable as e:
            return _err(e)
        return json.dumps(out, ensure_ascii=False)

    # ------------------------------------------------------------ 路线与距离
    async def measure_distance(origins: str, destination: str, type: str = "1") -> str:
        """距离测量：origins 支持多个起点（竖线分隔）。type: 1=驾车 0=直线 3=步行。"""
        try:
            raw = await amap.call("maps_distance",
                                  origins=origins, destination=destination, type=type)
            out = m.summarize_distance(raw)
        except AmapUnavailable as e:
            return _err(e)
        return json.dumps(out, ensure_ascii=False)

    async def route_summary(origin: str, destination: str, city: str = "",
                            cityd: str = "", mode: str = "transit") -> str:
        """路线摘要（已压缩）：mode 可选 transit（公交，需 city 和 cityd）/ driving / walking。"""
        if mode == "transit" and not (city and cityd):
            return "查询失败：公交路线必须提供起点城市 city 和终点城市 cityd"
        key = f"route:{origin}|{destination}|{city}|{cityd}|{mode}"
        hit = cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            if mode == "driving":
                raw = await amap.call("maps_direction_driving", origin=origin, destination=destination)
                out = m.summarize_driving_or_walking(raw)
            elif mode == "walking":
                raw = await amap.call("maps_direction_walking", origin=origin, destination=destination)
                out = m.summarize_driving_or_walking(raw)
            else:
                raw = await amap.call("maps_direction_transit_integrated", origin=origin,
                                      destination=destination, city=city, cityd=cityd)
                out = m.summarize_transit(raw)
        except AmapUnavailable as e:
            return _err(e)
        if out is None:
            return "查询失败：没有规划出可用路线"
        cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    # ------------------------------------------------------------ 天气
    async def weather(city: str) -> str:
        """城市天气预报（实测今天起 4 天，城市级）。返回预报日期列表和每天的昼夜天气。"""
        key = f"weather:{city}"
        hit = cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            raw = await amap.call("maps_weather", city=city)
            out = m.parse_weather(raw)
        except AmapUnavailable as e:
            return _err(e)
        cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    # ------------------------------------------------------------ 唤起链接
    async def navi_link(lon: str, lat: str) -> str:
        """目的地坐标 -> 在高德 App 中发起导航的链接。"""
        try:
            return await amap.call_text("maps_schema_navi", lon=lon, lat=lat)
        except AmapUnavailable as e:
            return _err(e)

    async def taxi_link(slon: str, slat: str, sname: str, dlon: str, dlat: str, dname: str) -> str:
        """起终点 -> 唤起高德 App 打车的链接。"""
        try:
            return await amap.call_text(
                "maps_schema_take_taxi",
                slon=slon, slat=slat, sname=sname, dlon=dlon, dlat=dlat, dname=dname)
        except AmapUnavailable as e:
            return _err(e)

    async def personal_map(orgName: str, lineList: list[dict[str, Any]]) -> str:
        """整份行程 -> 高德 App 专属地图链接（手机高德打开）。lineList 每项:
        {title, pointInfoList:[{name, lon, lat, poiId}]}，每个点都必须带 poiId。"""
        try:
            return await amap.call_text("maps_schema_personal_map",
                                        orgName=orgName, lineList=lineList)
        except AmapUnavailable as e:
            return _err(e)

    return {
        "poi_search": poi_search,
        "poi_detail": poi_detail,
        "resolve_place": resolve_place,
        "geo": geo,
        "poi_nearby": poi_nearby,
        "measure_distance": measure_distance,
        "route_summary": route_summary,
        "weather": weather,
        "navi_link": navi_link,
        "taxi_link": taxi_link,
        "personal_map": personal_map,
    }
