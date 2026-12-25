"""FastAPI 入口和启动装配（代码设计方案第 4.1 节）。

启动顺序：读配置 → 连高德 MCP → 开业务库 → 开检查点库 → 装配 Agent → 起服务。
"""

from __future__ import annotations

import logging
import warnings
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from travel_guard.storage.migrate import already_provisioned, migrate

from travel_guard import runtime
from travel_guard.agents.checker import make_checker_handler
from travel_guard.agents.dispatch import dispatch_tool
from travel_guard.agents.entry import build_entry_agent
from travel_guard.agents.explorer import make_explorer_handler
from travel_guard.agents.factory import make_model
from travel_guard.agents.parser import make_parser_handler
from travel_guard.agents.planner import make_planner_handler
from travel_guard.agents.transport import make_transport_handler
from travel_guard.amap.client import AmapMcp
from travel_guard.amap.tools import build_tools
from travel_guard.providers.amap_provider import AmapProvider
from travel_guard.api.auth_routes import public as auth_public, protected as auth_protected
from travel_guard.api.routes import public, router
from travel_guard.config import Settings
from travel_guard.scheduler.recheck import recheck_due_trips
from travel_guard.storage.db import Repo

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# httpx2 的 INFO 日志会打印带 Key 的完整 URL，必须压掉
logging.getLogger("httpx2").setLevel(logging.WARNING)
warnings.filterwarnings("ignore", message=".*langchain.mcp.*is in beta.*")

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = Settings()
    if not cfg.api_key:
        raise RuntimeError("未配置 DASHSCOPE_TOKEN_PLAN_API_KEY（模型密钥）")

    # 地图提供方：amap（默认）或 baidu。高德 MCP 两种模式都保持连接——
    # 百度模式下天气走高德（配额独立），专属地图导出在高德额度恢复后可用。
    if cfg.map_provider == "baidu" and not (cfg.baidu_server_ak and cfg.baidu_server_sk):
        raise RuntimeError("MAP_PROVIDER=baidu 但未配置 BAIDU_MAP_SERVER_AK / BAIDU_MAP_SERVER_SK")

    async with AmapMcp(cfg.amap_mcp_url, max_concurrency=3) as amap:
        amap_provider = AmapProvider(amap)          # 天气/导出兜底（两种模式都可用）
        if cfg.map_provider == "baidu":
            from travel_guard.providers.baidu import BaiduProvider
            provider = BaiduProvider(cfg.baidu_server_ak, cfg.baidu_server_sk,
                                     weather_fallback=amap_provider.weather)
            log.info("地图提供方：百度（天气走高德，配额独立）")
        else:
            provider = amap_provider
            log.info("地图提供方：高德（托管 MCP）")

        async with Repo(cfg.database_url, cfg.database_pool_max) as repo:
            # 检查点器用独立的连接池（而不是单连接）：云库掐断闲置会话/实例冻结后
            # 单连接会死，池在取用时自动检测并换新连接（设计方案 10 节失效表）
            checkpoint_pool = AsyncConnectionPool(
                cfg.database_url, min_size=0, max_size=3, open=False, timeout=10,
                check=lambda conn: conn.execute("SELECT 1"),
                max_idle=30, max_lifetime=600,
                kwargs={"autocommit": True,
                        "keepalives": 1, "keepalives_idle": 30,
                        "keepalives_interval": 10, "keepalives_count": 3})
            await checkpoint_pool.open(wait=True)
            # 预检（零 DDL，只读）：库已被管理员预建且版本登记齐全时，跳过迁移和
            # 检查点建表——供“应用账号无 DDL 权限”的托管库部署形态使用（设计方案 8 节）。
            # 未预建（本地开发、首次部署到自由库）则照常自动迁移。
            provisioned = await already_provisioned(cfg.database_url)
            if provisioned:
                log.info("[migrate] 表已预建且版本登记齐全：跳过迁移和检查点建表")
            else:
                ran = await migrate(cfg.database_url)
                if ran:
                    log.info("[migrate] 本次执行：%s", "、".join(ran))
            checkpointer = AsyncPostgresSaver(conn=checkpoint_pool)
            if not provisioned:
                await checkpointer.setup()       # 首次建检查点表，之后是空操作
            runtime.CTX.cfg = cfg
            runtime.CTX.amap = amap
            runtime.CTX.repo = repo
            runtime.CTX.map_provider = cfg.map_provider
            runtime.CTX.checkpointer = checkpointer

            # 模型：主模型管入口/解析/规划，worker 模型管核查/交通（设计 4.2）
            main_model = make_model(cfg, cfg.llm_model)
            worker_model = make_model(cfg, cfg.llm_worker_model)

            # 联网搜索：百炼内置搜索（enable_search，夸克引擎），核查和探索共用
            from travel_guard.websearch.search import build_web_search_tool
            web_search_tool = await build_web_search_tool(cfg, make_model)

            amap_tools = build_tools(provider, repo)
            # 先建各功能 Agent 的 handler，再装配入口（planner 排草稿后要直接调核查/交通体检）
            parser_h = await make_parser_handler(amap_tools, main_model)
            checker_h = await make_checker_handler(amap_tools, worker_model, worker_model, web_search_tool)
            transport_h = await make_transport_handler(amap_tools, worker_model)
            # 体检钩子缺失会导致草稿后静默跳过体检（曾因 transport 重写丢钩子出过事故），
            # 所以这里缺失就直接报错，不让服务带病启动。
            if not hasattr(checker_h, "audit_run") or not hasattr(transport_h, "audit_transport"):
                raise RuntimeError("体检钩子缺失：checker/transport handler 未挂载 audit 入口")
            planner_h = await make_planner_handler(
                amap_tools, main_model,
                checker_audit=checker_h.audit_run,
                transport_audit=transport_h.audit_transport)
            explorer_h = await make_explorer_handler(amap_tools, worker_model, web_search_tool)

            # 体检钩子缺失会导致草稿后静默跳过体检（曾因 transport 重写丢钩子出过事故），
            # 所以这里缺失就直接报错，不让服务带病启动。
            if not hasattr(checker_h, "audit_run") or not hasattr(transport_h, "audit_transport"):
                raise RuntimeError("体检钩子缺失：checker/transport handler 未挂载 audit 入口")

            # 入口的工具列表里只有派发工具（设计硬规则 2），共 5 个，对应五个功能 Agent。
            entry = build_entry_agent(
                main_model,
                tools=[
                    dispatch_tool(
                        "parser",
                        "解析用户发来的行程（文字或截图），变成结构化行程并保存。"
                        "用户提供了行程内容时必须先调用它。",
                        parser_h),
                    dispatch_tool(
                        "checker",
                        "核查：行程存在时做整份体检（营业时间/闭馆日/预约/天气），"
                        "没有行程时回答事实问题（故宫周几开、明天天气、要不要预约）。"
                        "用户问出发前要准备什么/哪些要预约时 action 填 prep，"
                        "它会基于已存的体检数据直接出待办清单，不重跑核查。",
                        checker_h,
                        action_values="prep"),
                    dispatch_tool(
                        "transport",
                        "交通：行程存在时做体检（衔接过紧/过满/用餐缺失/折返），"
                        "没有行程时回答路线问题（从A到B怎么走、打车多久）。",
                        transport_h),
                    dispatch_tool(
                        "planner",
                        "规划 Agent。用户要修复风险/改行程时 action 填 fix；从零规划确认候选后排草稿时 "
                        "action 填 draft；选版本时 action 填 activate 且任务里写版本号（v_xxxx）；"
                        "导出到高德时 action 填 export。task 里写清用户的具体要求。",
                        planner_h,
                        action_values="fix|draft|activate|export"),
                    dispatch_tool(
                        "explorer",
                        "探索：按需求（城市/日期/同行人/节奏/必去/偏好）找候选景点和餐厅，"
                        "产出按区域归类的候选清单。从零规划、找替代地点时派给它。",
                        explorer_h),
                ],
                checkpointer=checkpointer,
            )
            runtime.CTX.agents = {"entry": entry}
            runtime.CTX.agents["profile_model"] = make_model(cfg, cfg.llm_worker_model)
            # 行前复检的审计入口（调度器和手动复检共用；与草稿后自动体检同一实现）
            runtime.CTX.agents["checker_audit"] = checker_h.audit_run
            runtime.CTX.agents["transport_audit"] = transport_h.audit_transport

            # 行前复检定时器：每天 08:00 扫描进入复检窗口的行程。
            # serverless 部署时改用平台定时触发器调 GET /api/recheck/due（第 18 节）。
            from apscheduler.schedulers.asyncio import AsyncIOScheduler
            sched = AsyncIOScheduler()
            sched.add_job(recheck_due_trips, "cron", hour=8, minute=0, id="pretrip_recheck")
            sched.start()
            app.state.scheduler = sched

            log.info("装配完成：入口 Agent（5 个派发工具）+ 业务库 %s",
                     cfg.database_url.rpartition("@")[-1] or cfg.database_url)
            yield
        sched.shutdown(wait=False)
        await checkpoint_pool.close()


async def same_origin_writes(request: Request, call_next):
    """写操作校验请求来源：跨站的带 Cookie 请求（CSRF）直接 403。

    只拦带了 Origin 头的请求——同源 fetch/表单也会带 Origin（POST 起带），
    而老浏览器或某些工具不带就不拦，登录 Cookie 本身有 SameSite=Lax 兜底。
    独立成函数是为了测试里也能挂到小应用上。
    """
    if request.method in ("POST", "PATCH", "PUT", "DELETE"):
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "请求来源不被允许"}, status_code=403)
    return await call_next(request)


app = FastAPI(title="旅行规划师", lifespan=lifespan)
app.include_router(auth_public)      # /api/health、/api/auth/register、/api/auth/login
app.include_router(auth_protected)   # /api/auth/logout、/api/auth/me、/api/auth/password、/api/account
app.include_router(public)           # /api/recheck/due（内部令牌校验）
app.include_router(router)           # 其余全部，默认需要登录
app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parent / "ui"), name="static")
app.middleware("http")(same_origin_writes)


@app.middleware("http")
async def no_cache_for_pages(request, call_next):
    """页面和静态资源禁缓存：更新代码后浏览器刷新即生效，不会跑旧脚本。"""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/", include_in_schema=False)
async def index():
    """聊天页面（挂在根路径，不能放进 /api 路由器）。"""
    from fastapi.responses import FileResponse
    return FileResponse(Path(__file__).resolve().parent / "ui" / "index.html")
