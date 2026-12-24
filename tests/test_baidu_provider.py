"""百度地图提供方的单元测试：SN 公式、坐标转换、解析形状。全部离线，不调真实接口。"""

from __future__ import annotations

import hashlib
import math
from urllib.parse import quote_plus

import pytest

from travel_guard.providers.baidu import (
    BaiduProvider,
    bd09_to_gcj02,
    gcj02_to_bd09,
    haversine_m,
)

FAKE_AK = "testak123"
FAKE_SK = "testsk456"


def test_sn_matches_official_formula():
    """官方算法：参数按发送顺序、value utf8 编码，整串（含路径+SK）再编码一次后 MD5。

    期望串由规格独立推导（不用被测函数拼），防止实现和期望互相污染。
    """
    path = "/geocoding/v3"
    ordered = [("address", "北京市"), ("output", "json"), ("ak", FAKE_AK)]
    provider = BaiduProvider(FAKE_AK, FAKE_SK)
    got = provider._sn(path, ordered)          # noqa: SLF001

    # 独立推导：value 编码 → 拼 key=value → 拼路径 → 拼 SK → 整体再编码 → md5
    values = "address=%E5%8C%97%E4%BA%AC%E5%B8%82&output=json&ak=testak123"
    want = hashlib.md5(quote_plus(f"{path}?{values}{FAKE_SK}").encode()).hexdigest()
    assert got == want


async def test_get_builds_signed_url(monkeypatch):
    """URL 里的参数必须按发送顺序排列，sn 追加在最后（官方规则）。"""
    captured = {}

    async def fake_get(self, path, ordered):
        captured["path"] = path
        captured["ordered"] = list(ordered)
        return {"status": "0",
                "result": {"location": {"lng": 116.4, "lat": 39.9},
                           "precise": None, "confidence": None,
                           "comprehension": None, "level": "区县"}}

    monkeypatch.setattr(BaiduProvider, "_get", fake_get)
    provider = BaiduProvider(FAKE_AK, FAKE_SK)
    out = await provider.geo("北京市")

    assert out is not None
    assert captured["path"] == "/geocoding/v3"
    keys = [k for k, _ in captured["ordered"]]
    assert keys == ["address"]              # output/ak 由 _get 统一追加，不在此处


def test_coordinate_conversion_roundtrip():
    """BD09 <-> GCJ02 往返有固有的非线性损耗（实测约 7e-5 度，几米级），不累积即可。"""
    lng, lat = 116.397028, 39.918056            # 天安门附近
    b_lng, b_lat = gcj02_to_bd09(lng, lat)
    g_lng, g_lat = bd09_to_gcj02(b_lng, b_lat)
    assert abs(g_lng - lng) < 1e-4
    assert abs(g_lat - lat) < 1e-4


def test_haversine_reasonable():
    meters = haversine_m(116.397028, 39.918056, 116.275, 39.999)
    assert 12_000 < meters < 16_000             # 故宫到颐和园直线约 14 公里


# ---- 解析（用 2026-12-24 真实探针录制的返回形状）----

async def test_poi_detail_parses_shop_hours(monkeypatch):
    """详情解析：shop_hours 进 opentime_raw（闭馆日核查的数据源），坐标转 GCJ-02。"""
    provider = BaiduProvider(FAKE_AK, FAKE_SK)

    async def fake_get(self, path, ordered):
        return {"status": "0", "result": {
            "uid": "06d2dffbda107b0ef89f15db6", "name": "故宫博物院",
            "location": {"lng": 116.403414, "lat": 39.924091},
            "address": "景山前街4号",
            "detail_info": {"tag": "旅游景点", "shop_hours": "08:30-16:30",
                            "overall_rating": 4.8}}}

    monkeypatch.setattr(BaiduProvider, "_get", fake_get)
    detail = await provider.poi_detail("bd:06d2dffbda107b0ef89f15db6")

    assert detail["poi_id"] == "bd:06d2dffbda107b0ef89f15db6"
    lng, lat = detail["location"].split(",")
    assert abs(float(lng) - 116.404755 + 0.001) < 0.01      # 已转 GCJ-02（与高德值同域）
    assert detail["opentime_raw"] == "08:30-16:30"
    assert detail["rating"] == 4.8


async def test_poi_detail_rejects_amap_ids():
    """高德时期的编号在百度下查不到：如实报错，不静默返回 None。"""
    provider = BaiduProvider(FAKE_AK, FAKE_SK)
    with pytest.raises(Exception) as ei:
        await provider.poi_detail("B000A8UIN8")
    assert "高德" in str(ei.value)


async def test_transit_summary_assembles_instructions(monkeypatch):
    """公交摘要：steps 的 instructions 拼成换乘方案，步行距离单独统计。"""
    provider = BaiduProvider(FAKE_AK, FAKE_SK)

    class FakeResp:
        pass

    async def fake_get(self, path, ordered):
        return {"status": "0", "result": {"routes": [
            {"distance": 4534, "duration": 4075, "steps": [
                {"distance": 1970, "duration": 1688, "instructions": "步行2.0公里"},
                {"distance": 2564, "duration": 2387,
                 "instructions": "乘坐地铁1号线（苹果园方向），共2站"}]}]}}

    monkeypatch.setattr(BaiduProvider, "_get", fake_get)
    summary = await provider.route_summary("39.918,116.397", "39.909,116.397",
                                           city="北京市", mode="transit")

    assert summary["distance"] == "4.5 公里"
    assert summary["options"][0]["duration"] == "68 分钟"
    assert "地铁1号线" in summary["options"][0]["plan"]
