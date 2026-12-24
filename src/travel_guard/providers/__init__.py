"""地图数据提供方：高德（托管 MCP）与百度（REST）产出统一的形状。

上层（tools.py 与各 Agent）只依赖这里的统一形状，不感知具体厂商。
"""

from __future__ import annotations


class ProviderError(Exception):
    """提供方调用失败。消息会原样转给 Agent（如实回复，不吞错）。"""


class BaiduUnavailable(ProviderError):
    pass
