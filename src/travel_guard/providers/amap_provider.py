"""高德提供方：把托管 MCP 的调用与解析包装成统一的形状。

原 amap/models.py 的解析逻辑保持不变，这里只做包装。
"""

from __future__ import annotations

from typing import Any

from travel_guard.providers import ProviderError
from travel_guard.amap import models as m
from travel_guard.amap.client import AmapMcp, AmapUnavailable


class AmapProvider:
    supports_personal_map = True
    name = "amap"

    def __init__(self, amap: AmapMcp):
        self.amap = amap

    async def _call(self, name: str, **args: Any):
        try:
            return await self.amap.call(name, **args)
        except AmapUnavailable as e:
            raise ProviderError(str(e)) from e

    # ------------------------------------------------------------ 地点
    async def poi_search(self, keywords: str, city: str = "") -> list[dict[str, Any]]:
        args: dict[str, Any] = {"keywords": keywords}
        if city:
            args["city"] = city
            args["citylimit"] = True
        return m.parse_poi_list(await self._call("maps_text_search", **args))

    async def poi_detail(self, poi_id: str, name: str = "") -> dict[str, Any] | None:
        return m.parse_poi_detail(await self._call("maps_search_detail", id=poi_id))

    async def poi_nearby(self, keywords: str, location: str, radius: int = 3000) -> list[dict[str, Any]]:
        return m.parse_poi_list(await self._call(
            "maps_around_search", keywords=keywords, location=location, radius=str(radius)))

    async def geo(self, address: str, city: str = "") -> dict[str, Any] | None:
        args: dict[str, Any] = {"address": address}
        if city:
            args["city"] = city
        return m.parse_geo(await self._call("maps_geo", **args))

    # ------------------------------------------------------------ 路线与距离
    async def measure_distance(self, origins: str, destination: str, type: str = "1") -> list[dict[str, Any]]:
        return m.summarize_distance(await self._call(
            "maps_distance", origins=origins, destination=destination, type=type))

    async def route_summary(self, origin: str, destination: str, city: str = "",
                            cityd: str = "", mode: str = "transit") -> dict[str, Any] | None:
        if mode == "driving":
            return m.summarize_driving_or_walking(await self._call(
                "maps_direction_driving", origin=origin, destination=destination))
        if mode == "walking":
            return m.summarize_driving_or_walking(await self._call(
                "maps_direction_walking", origin=origin, destination=destination))
        if not (city and cityd):
            raise ProviderError("公交路线必须提供起点城市 city 和终点城市 cityd")
        return m.summarize_transit(await self._call(
            "maps_direction_transit_integrated",
            origin=origin, destination=destination, city=city, cityd=cityd))

    # ------------------------------------------------------------ 天气
    async def weather(self, city: str) -> dict[str, Any]:
        return m.parse_weather(await self._call("maps_weather", city=city))

    # ------------------------------------------------------------ 唤起链接与导出
    async def navi_link(self, lon: str, lat: str) -> str:
        data = await self._call("maps_schema_navi", lon=lon, lat=lat)
        if isinstance(data, dict) and "_text" in data:
            return str(data["_text"])
        return json_dumps(data)

    async def taxi_link(self, slon: str, slat: str, sname: str,
                        dlon: str, dlat: str, dname: str) -> str:
        data = await self._call(
            "maps_schema_take_taxi",
            slon=slon, slat=slat, sname=sname, dlon=dlon, dlat=dlat, dname=dname)
        if isinstance(data, dict) and "_text" in data:
            return str(data["_text"])
        return json_dumps(data)

    async def personal_map(self, org_name: str, line_list: list[dict[str, Any]]) -> str:
        data = await self._call(
            "maps_schema_personal_map", orgName=org_name, lineList=line_list)
        if isinstance(data, dict) and "_text" in data:
            return str(data["_text"])
        return json_dumps(data)


def json_dumps(data: Any) -> str:
    import json
    return json.dumps(data, ensure_ascii=False)
