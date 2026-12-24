"""高德 MCP 层的测试：用进程内的假 MCP 服务（FastMCP 实例），不调真实接口。"""

from __future__ import annotations

import datetime as dt
import json

import pytest
from fastmcp import FastMCP

from travel_guard.amap.client import AmapMcp, AmapUnavailable
from travel_guard.amap.tools import build_tools
from travel_guard.providers.amap_provider import AmapProvider
from travel_guard.rules import dates as rdates

# 录制的真实返回样本（2026-12-22 实测）
WEATHER_SAMPLE = {
    "city": "北京市",
    "forecasts": [
        {"date": (dt.date.today() + dt.timedelta(days=i)).isoformat(),
         "week": str(i + 2), "dayweather": "晴", "nightweather": "多云",
         "daytemp": "4", "nighttemp": "-8", "daywind": "西", "daypower": "1-3"}
        for i in range(4)
    ],
}
DETAIL_SAMPLE = {
    "id": "B000A8UIN8", "name": "故宫博物院", "location": "116.397029,39.917839",
    "city": "北京市", "address": "景山前街4号", "level": "AAAAA",
    "opentime2": "周二至周日 08:30-16:30 15:30停止检票，周一全天关闭",
}
SEARCH_SAMPLE = {"pois": [{"id": "B000A8UIN8", "name": "故宫博物院",
                           "address": "景山前街4号", "typecode": "110201"}]}
LIMIT_SAMPLE = {"status": "0", "info": "CUQPS_HAS_EXCEEDED_THE_LIMIT",
                "infocode": "10021"}


@pytest.fixture
def fake_mcp():
    server = FastMCP("fake-amap")

    @server.tool
    def maps_weather(city: str) -> str:
        return json.dumps(WEATHER_SAMPLE, ensure_ascii=False)

    @server.tool
    def maps_search_detail(id: str) -> str:
        return json.dumps(DETAIL_SAMPLE, ensure_ascii=False)

    @server.tool
    def maps_text_search(keywords: str, city: str = "", citylimit: bool = False) -> str:
        if keywords == "限流":
            return json.dumps(LIMIT_SAMPLE, ensure_ascii=False)
        return json.dumps(SEARCH_SAMPLE, ensure_ascii=False)

    return server


async def test_call_parses_json(fake_mcp):
    async with AmapMcp(fake_mcp) as amap:
        data = await amap.call("maps_weather", city="北京")
        assert len(data["forecasts"]) == 4
        assert amap.has_tool("maps_search_detail")


async def test_call_missing_tool(fake_mcp):
    async with AmapMcp(fake_mcp) as amap:
        with pytest.raises(AmapUnavailable):
            await amap.call("maps_not_exist")


async def test_error_maps_to_honest_reason(fake_mcp):
    """额度/Key 错误转成"暂不可查"的原因，不猜测（设计第 12 节）。"""
    async with AmapMcp(fake_mcp) as amap:
        with pytest.raises(AmapUnavailable) as ei:
            await amap.call("maps_text_search", keywords="限流")
        # 10021 会重试 3 次后仍失败
        assert "频繁" in str(ei.value)


async def test_brief_tools(fake_mcp):
    async with AmapMcp(fake_mcp) as amap:
        tools = build_tools(AmapProvider(amap))
        detail = json.loads(await tools["poi_detail"]("B000A8UIN8"))
        assert detail["city"] == "北京"
        assert "周一全天关闭" in detail["opentime_raw"]

        # poi 走缓存：第二次不再触发工具调用（结果一致即可）
        again = json.loads(await tools["poi_detail"]("B000A8UIN8"))
        assert again == detail


async def test_weather_for_date_status(fake_mcp):
    """weather_for_date 的核实状态由代码判定（设计硬规则 3）。"""
    from travel_guard.agents.checker import _weather_for_date

    async with AmapMcp(fake_mcp) as amap:
        tools = build_tools(AmapProvider(amap))
        wfd = _weather_for_date(tools["weather"])

        today = dt.date.today()
        covered = json.loads(await wfd(city="北京", date_iso=(today + dt.timedelta(days=1)).isoformat()))
        assert covered["status"]["state"] == "verified"
        assert covered["forecast"]["dayweather"] == "晴"

        far = json.loads(await wfd(city="北京", date_iso=(today + dt.timedelta(days=30)).isoformat()))
        assert far["status"]["state"] == "unavailable_now"
        assert "4 天" in far["status"]["reason"]
        assert far["status"]["available_from"]
