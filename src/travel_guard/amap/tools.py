"""给 Agent 用的精简工具 + 进程内共享缓存。

Agent 拿到的不是地图厂商的原始工具，而是这里封装后的版本：
原始返回先压缩，避免大 JSON 撑爆上下文（公交规划一次约 2.5 万字符）。
所有工具出错时返回"查询失败：<原因>"文本，让 Agent 如实转达，不吞错。

具体查询由 providers/ 下的地图提供方完成（高德或百度），本文件只做
缓存、压缩和把异常转成可读文本——换厂商不动这一层。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from travel_guard.providers import ProviderError

log = logging.getLogger(__name__)


class MemoryCache:
    """进程内 TTL 缓存（热路径）。持久层在 PostgreSQL 的 map_cache 表。"""

    def __init__(self) -> None:
        self._store: dict[str, tuple[float, Any]] = {}

    async def get(self, key: str) -> Any | None:
        hit = self._store.get(key)
        if not hit:
            return None
        at, value = hit
        if time.time() - at > self._ttl(key):
            self._store.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: Any) -> None:
        self._store[key] = (time.time(), value)

    @staticmethod
    def _ttl(key: str) -> float:
        if key.startswith("poi:"):
            return 7 * 86400     # 坐标和营业时间 7 天
        if key.startswith("distance:"):
            return 6 * 3600      # 路段距离 6 小时
        if key.startswith("route:"):
            return 86400         # 路线 24 小时
        return 3 * 3600          # 天气 3 小时


class TieredCache:
    """内存热路径 + PostgreSQL 持久层。

    查过的地点重启、换实例之后仍在——不会再从平台重复查。
    键带提供方前缀，高德和百度的数据互不污染。
    """

    def __init__(self, provider_name: str, repo: Any):
        self.provider_name = provider_name
        self.repo = repo
        self.mem = MemoryCache()

    async def get(self, key: str) -> Any | None:
        full = f"{self.provider_name}:{key}"
        hit = await self.mem.get(full)
        if hit is not None:
            return hit
        try:
            value = await self.repo.get_cache(full)
        except Exception:
            return None                          # 缓存层故障不影响查询本身
        if value is not None:
            await self.mem.set(full, value)
        return value

    async def set(self, key: str, value: Any) -> None:
        full = f"{self.provider_name}:{key}"
        await self.mem.set(full, value)
        try:
            await self.repo.set_cache(full, value, int(MemoryCache._ttl(key)))
        except Exception:
            log.warning("缓存写库失败（不影响查询）", exc_info=True)


def _err(e: Exception) -> str:
    return f"查询失败：{e}"


def build_tools(provider: Any, repo: Any = None) -> dict[str, Any]:
    """构造精简工具集合。provider 是 providers/ 下的地图提供方实例；
    传入 repo 时启用持久缓存（查过的地点重启后不再重复查平台）。"""
    cache = TieredCache(getattr(provider, "name", provider.__class__.__name__), repo) if repo \
        else MemoryCache()

    # ------------------------------------------------------------ 地点
    async def poi_search(keywords: str, city: str = "") -> str:
        """按关键词+城市搜索地点，返回候选列表（编号、名称、地址、类型，最多 10 条）。"""
        key = f"search:{city}:{keywords}"
        hit = await cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            out = await provider.poi_search(keywords, city)
        except ProviderError as e:
            return _err(e)
        await cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    async def poi_detail(poi_id: str, name: str = "") -> str:
        """按地点编号查详情：坐标、城市、类型、等级、评分、营业时间原文。
        name 备用：编号来自其他地图厂商时按名称重新搜索（如高德时期的老行程在百度模式下）。"""
        key = f"poi:{poi_id}"
        hit = await cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            out = await provider.poi_detail(poi_id)
        except ProviderError as e:
            return _err(e)
        if out is None:
            return "查询失败：没有查到该地点编号的详情"
        await cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    async def resolve_place(name: str, city: str = "") -> str:
        """地点名 -> 唯一确定的坐标详情（内部连搜两次）。多个候选时返回列表让 Agent 判断。"""
        try:
            candidates = await provider.poi_search(name, city)
            if not candidates:
                return json.dumps({"resolved": False, "reason": "没有搜到该地点"}, ensure_ascii=False)
            if len(candidates) == 1 or city:
                c0 = candidates[0]
                if c0.get("location"):          # scope=2 搜索自带坐标：省一次 ID 查询
                    return json.dumps({"resolved": True, **c0}, ensure_ascii=False)
                detail = await provider.poi_detail(c0["poi_id"], name)
                if detail and detail.get("location"):
                    return json.dumps({"resolved": True, **detail}, ensure_ascii=False)
            return json.dumps({"resolved": False, "candidates": candidates}, ensure_ascii=False)
        except ProviderError as e:
            return _err(e)

    async def geo(address: str, city: str = "") -> str:
        """结构化地址 -> 坐标和行政区划。"""
        try:
            out = await provider.geo(address, city)
        except ProviderError as e:
            return _err(e)
        return json.dumps(out or {"resolved": False}, ensure_ascii=False)

    async def poi_nearby(keywords: str, location: str, radius: int = 3000) -> str:
        """按中心坐标+半径搜周边地点（默认 3 公里）。"""
        try:
            out = await provider.poi_nearby(keywords, location, radius)
        except ProviderError as e:
            return _err(e)
        return json.dumps(out, ensure_ascii=False)

    # ------------------------------------------------------------ 路线与距离
    async def measure_distance(origins: str, destination: str, type: str = "1") -> str:
        """距离测量：origins 支持多个起点（竖线分隔）。type: 1=驾车 0=直线 3=步行。
        有缓存：规划审核和交通审核会先后测同一对起终点，第二次直接命中。"""
        key = f"distance:{origins}|{destination}|{type}"
        hit = await cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            out = await provider.measure_distance(origins, destination, type)
        except ProviderError as e:
            return _err(e)
        await cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    async def route_summary(origin: str, destination: str, city: str = "",
                            cityd: str = "", mode: str = "transit") -> str:
        """路线摘要（已压缩）：mode 可选 transit（公交，需 city）/ driving / walking。"""
        key = f"route:{origin}|{destination}|{city}|{cityd}|{mode}"
        hit = await cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            out = await provider.route_summary(origin, destination, city, cityd, mode)
        except ProviderError as e:
            return _err(e)
        if out is None:
            return "查询失败：没有规划出可用路线"
        await cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    # ------------------------------------------------------------ 天气
    async def weather(city: str) -> str:
        """城市天气预报。返回预报日期列表和每天的昼夜天气。"""
        key = f"weather:{city}"
        hit = await cache.get(key)
        if hit is not None:
            return json.dumps(hit, ensure_ascii=False)
        try:
            out = await provider.weather(city)
        except ProviderError as e:
            return _err(e)
        await cache.set(key, out)
        return json.dumps(out, ensure_ascii=False)

    # ------------------------------------------------------------ 唤起链接
    async def navi_link(lon: str, lat: str) -> str:
        """目的地坐标 -> 在地图 App 中发起导航的链接。"""
        try:
            return await provider.navi_link(lon, lat)
        except ProviderError as e:
            return _err(e)

    async def taxi_link(slon: str, slat: str, sname: str, dlon: str, dlat: str, dname: str) -> str:
        """起终点 -> 唤起地图 App 打车的链接。"""
        try:
            return await provider.taxi_link(slon, slat, sname, dlon, dlat, dname)
        except ProviderError as e:
            return _err(e)

    async def personal_map(orgName: str, lineList: list[dict[str, Any]]) -> str:
        """整份行程 -> 地图 App 专属链接。lineList 每项:
        {title, pointInfoList:[{name, lon, lat, poiId}]}。不支持的厂商会给出说明文本。"""
        try:
            return await provider.personal_map(orgName, lineList)
        except ProviderError as e:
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
