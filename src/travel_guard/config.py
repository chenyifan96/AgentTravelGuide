"""配置：读环境变量和 .env。"""

from __future__ import annotations

import os

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Token Plan 专属网关（2026-12 实测可用，两个域名返回相同模型列表）
DEFAULT_LLM_BASE_URL = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


class Settings(BaseSettings):
    """全部配置项。环境变量名见 .env.example。"""

    model_config = SettingsConfigDict(
        env_file=(".env.local", ".env"),   # .env.local 放机器相关配置（如本地数据库连接），不进版本库
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- 模型 ----
    llm_base_url: str = DEFAULT_LLM_BASE_URL
    llm_api_key: str = ""          # 为空时回落到 DASHSCOPE_TOKEN_PLAN_API_KEY
    llm_model: str = "qwen4-max"   # 入口 / 行程解析 / 规划
    llm_worker_model: str = "qwen3.8-flash"  # 联网调查 / 探索 / 交通 / 批量解析
    llm_max_concurrency: int = 2   # Token Plan 并发上限（用户已定 2）
    llm_thinking: bool = False     # qwen 系列的 enable_thinking 开关

    # ---- 高德 ----
    amap_maps_api_key: str = ""            # 托管 MCP 的 Key
    amap_maps_web_key: str = ""            # 页面地图底图（可选）
    amap_maps_web_key_encrypt: str = ""    # 页面地图安全密钥（可选）

    # ---- 地图提供方 ----
    map_provider: str = "amap"             # amap / baidu
    # 字段名与历史环境变量名（BAIDU_MAP_*）不同，用别名显式绑定
    baidu_server_ak: str = Field(default="", validation_alias="BAIDU_MAP_SERVER_AK")     # 百度服务端 AK
    baidu_server_sk: str = Field(default="", validation_alias="BAIDU_MAP_SERVER_SK")     # 百度服务端 SK（SN 校验）
    baidu_web_ak: str = Field(default="", validation_alias="BAIDU_MAP_WEB_AK")           # 百度浏览器端 AK（页面地图）

    # ---- 联网搜索 ----
    # 用百炼内置搜索（enable_search，含在 Token Plan 套餐里），不需要单独的搜索密钥

    # ---- 账号与安全 ----
    cron_token: str = ""       # 定时复检接口 /api/recheck/due 的内部令牌；为空则该接口一律 403
    allow_debug_context: bool = False   # /api/debug/* 调试接口的开关（记忆回归样例用；生产不开）
    # 会话 Cookie 的 Secure 标志：auto（默认，按请求是否 HTTPS 自动判断）/ true / false。
    # 部署在 HTTPS 域名后面但平台不透传 X-Forwarded-Proto 时，显式设 true。
    cookie_secure: str = "auto"

    # ---- 数据库 ----
    database_url: str = "postgresql:///travel_guard"   # 云上形如 postgresql://用户:密码@主机:5432/库名
    database_pool_max: int = 5

    # ---- 派生 ----
    @property
    def api_key(self) -> str:
        """模型密钥：LLM_API_KEY 优先，其次 DASHSCOPE_TOKEN_PLAN_API_KEY。"""
        return (
            self.llm_api_key
            or os.environ.get("DASHSCOPE_TOKEN_PLAN_API_KEY", "")
        )

    @property
    def amap_mcp_url(self) -> str:
        if not self.amap_maps_api_key:
            raise ValueError("未配置 AMAP_MAPS_API_KEY（高德托管 MCP 的 Key）")
        return "https://mcp.amap.com/mcp?key=" + self.amap_maps_api_key

    @property
    def has_map(self) -> bool:
        return bool(self.amap_maps_web_key and self.amap_maps_web_key_encrypt)
