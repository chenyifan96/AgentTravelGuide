"""进程级上下文。

单用户本机应用，启动时在 lifespan 里装配一次，各处从这里取服务。
（多用户 / serverless 时应改为按请求注入，见代码设计方案第 18 节。）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AppContext:
    cfg: Any
    amap: Any                 # amap.client.AmapMcp
    repo: Any                 # storage.db.Repo
    checkpointer: Any         # AsyncSqliteSaver
    agents: dict = field(default_factory=dict)


CTX = AppContext(cfg=None, amap=None, repo=None, checkpointer=None)
