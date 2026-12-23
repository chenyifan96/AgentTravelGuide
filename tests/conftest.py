"""pytest 公共配置：真实接口的测试标 live，默认不跑。"""

from __future__ import annotations

import os


def pytest_collection_modifyitems(config, items):
    # 默认跳过 live 标记的测试
    if os.environ.get("TRAVEL_GUARD_LIVE") == "1":
        return
    skip_live = __import__("pytest").mark.skip(reason="live 测试需要显式 -m live / TRAVEL_GUARD_LIVE=1")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)
