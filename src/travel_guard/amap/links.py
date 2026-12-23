"""跳转到高德地图的链接（拼接网址，不算数据调用）。

- URI API 单点标注：不需要 Key，浏览器打开高德网页地图。
- 专属地图工具返回的 amapuri:// 链接：手机高德 App 打开，页面上做成二维码。
"""

from __future__ import annotations


def marker_link(location: str, name: str = "") -> str:
    """单点标注链接。location 形如 "116.397029,39.917839"。"""
    url = f"https://uri.amap.com/marker?position={location}"
    if name:
        from urllib.parse import quote
        url += f"&name={quote(name)}"
    return url
