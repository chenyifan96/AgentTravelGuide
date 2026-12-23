"""高德返回字段解析的单元测试。样本取自 2026-12-21/22 托管 MCP 实测录制的结构。"""

from __future__ import annotations

from travel_guard.amap import models as m

# 实测的故宫详情（截选）
POI_DETAIL_SAMPLE = {
    "id": "B000A8UIN8",
    "name": "故宫博物院",
    "location": "116.397029,39.917839",
    "address": "景山前街4号",
    "city": "北京市",
    "type": "风景名胜;风景名胜;世界遗产|科教文化服务;博物馆;博物馆",
    "alias": "紫禁城",
    "level": "AAAAA",
    "rating": "4.9",
    "cost": "",
    "opentime2": "淡季11月1日至3月31日 周二至周日 08:30-16:30 15:30停止检票，周一全天关闭，节假日营业时间以官方通知为准",
    "open_time": "",
}


def test_parse_poi_detail():
    d = m.parse_poi_detail(POI_DETAIL_SAMPLE)
    assert d["poi_id"] == "B000A8UIN8"
    assert d["location"] == "116.397029,39.917839"
    assert d["city"] == "北京"           # 去掉"市"
    assert "周一全天关闭" in d["opentime_raw"]
    assert "15:30停止检票" in d["opentime_raw"]


def test_parse_poi_detail_empty():
    assert m.parse_poi_detail({"status": "0"}) is None


def test_parse_poi_list():
    raw = {"pois": [
        {"id": "B1", "name": "故宫博物院", "address": "景山前街4号", "typecode": "110201"},
        {"id": "B2", "name": "检票处", "address": "", "typecode": "070000"},
    ]}
    out = m.parse_poi_list(raw)
    assert len(out) == 2
    assert out[0]["poi_id"] == "B1"


def test_parse_weather():
    raw = {"city": "北京市", "forecasts": [
        {"date": "2026-12-22", "week": "2", "dayweather": "晴", "nightweather": "多云",
         "daytemp": "4", "nighttemp": "-8", "daywind": "西", "daypower": "1-3"}]}
    out = m.parse_weather(raw)
    assert out["city"] == "北京市"
    assert out["forecasts"][0]["date"] == "2026-12-22"
    assert out["forecasts"][0]["dayweather"] == "晴"


def test_error_reason():
    assert "Key 无效" in m.error_reason({"status": "0", "infocode": "10001"})
    assert "用完" in m.error_reason({"status": "0", "infocode": "10003"})
    assert m.error_reason({"status": "1"}) is None


def test_summarize_distance():
    raw = {"results": [{"origin_id": "1", "dest_id": "1", "distance": "22882", "duration": "2885"}]}
    out = m.summarize_distance(raw)
    assert out[0]["distance"] == "22.9 公里"
    assert out[0]["duration"] == "48 分钟"


def test_summarize_driving():
    raw = {"route": {"paths": [{"distance": "12000", "duration": "1500"}]}}
    out = m.summarize_driving_or_walking(raw)
    assert out["duration"] == "25 分钟"


def test_summarize_transit_compressed():
    """原始公交返回 2.5 万字符，摘要必须只剩关键信息。"""
    raw = {
        "distance": "19478",
        "transits": [{
            "duration": "6026", "walking_distance": "3074",
            "segments": [
                {"walking": {"distance": "850", "duration": "720"}, "bus": {}},
                {"walking": {}, "bus": {"buslines": [{
                    "name": "地铁4号线(M4)", "departure_stop": {"name": "北京南站"},
                    "arrival_stop": {"name": "北宫门"}, "via_num": "12"}]}},
            ],
        }],
    }
    out = m.summarize_transit(raw)
    assert out["options"][0]["duration"] == "100 分钟"
    assert "地铁4号线" in out["options"][0]["plan"]
    assert "北京南站→北宫门" in out["options"][0]["plan"]
    # 压缩后远小于原始体量
    assert len(str(out)) < 600


def test_summarize_driving_mcp_top_level_shape():
    """托管 MCP 实测返回的形状：paths 在顶层（2026-12-23 录制）。"""
    raw = {"origin": "109.619275,18.226987", "destination": "109.649664,18.235582",
           "paths": [{"path": "", "distance": "5098", "duration": "537"}]}
    out = m.summarize_driving_or_walking(raw)
    assert out["duration"] == "9 分钟"
    assert out["distance"] == "5.1 公里"


def test_summarize_driving_rest_documented_shape():
    """公开文档的 route.paths 嵌套形状也要兼容。"""
    raw = {"route": {"paths": [{"distance": "12000", "duration": "1500"}]}}
    out = m.summarize_driving_or_walking(raw)
    assert out["duration"] == "25 分钟"
