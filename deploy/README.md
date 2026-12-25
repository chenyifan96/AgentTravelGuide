# 部署手册（阶段 4：脚本与清单，实际部署是之后的操作）

探针（`deploy/probe/`）是给“没在该平台验证过流式”的情况准备的——同平台已经部署过流式 agent 的话，这一步可以跳过，直接按下面部署主应用。万一线上发现流式被缓冲或掐断（对话长时间无输出、中途断开），再回来跑探针定位；确认平台不支持就改用单机容器（根目录 `Dockerfile` + `docker-compose.yml`）。

## 1. 控制台配置（火山 veFaaS，设计方案 5.7）

| 配置项 | 值 |
|---|---|
| 创建方式 | 应用 → 创建应用 → GitHub 仓库 |
| 运行时 | Native Python 3.12 |
| 构建命令 | `bash build.sh` |
| 启动命令 | `./start.sh`（**脚本要有可执行权限**，否则报 permission denied） |
| 监听端口 | 8002（start.sh 会优先用平台注入的 `_FAAS_RUNTIME_PORT`；serverless 下以平台为准） |
| 执行超时 | 900 秒（一轮规划 + 体检可能要几分钟） |
| 单实例多并发 | 开启，设 10 |
| 实例数上限 | 1（多实例下会话记忆和行程互斥锁是进程内的，见设计方案 4.2、10 节） |
| 私有网络 | 选云数据库所在的私有网络、子网、安全组 |

## 2. 环境变量

| 变量 | 必需 | 说明 |
|---|---|---|
| `DASHSCOPE_TOKEN_PLAN_API_KEY` | 是 | 模型密钥 |
| `AMAP_MAPS_API_KEY` | 是 | 高德托管 MCP 的 Key |
| `DATABASE_URL` | 是 | 云 PostgreSQL 连接串；启动时迁移自动执行 |
| `CRON_TOKEN` | 是 | 定时复检接口的内部令牌（自己生成一串随机字符） |
| `MAP_PROVIDER` | 否 | `amap`（默认）/ `baidu`；baidu 需要再配 `BAIDU_MAP_SERVER_AK/SK`、`BAIDU_MAP_WEB_AK` |
| `AMAP_MAPS_WEB_KEY`、`AMAP_MAPS_WEB_KEY_ENCRYPT` | 否 | 页面地图；不配则退回路线示意图 |
| `COOKIE_SECURE` | 否 | HTTPS 域名下设 `true`（默认 auto：平台透传 X-Forwarded-Proto 就不用设） |
| `ALLOW_DEBUG_CONTEXT` | 否 | 调试接口开关，**生产不开** |

`DATA_DIR` 不再需要：业务数据、对话检查点、图片都在数据库里。`.env.local` 不上传（在 .gitignore 里）。

## 3. 依赖

`requirements.txt` 已按方案 5.3 锁定（uv pip compile 从 pyproject 生成）。build.sh 把依赖装进代码目录的 `.pylibs/` 并做一次导入自检——构建日志里看到“[build] 依赖自检通过”才算过。

## 4. 定时复检

进程内的 APScheduler 在 serverless 上不可靠。用平台定时触发器调 `GET /api/recheck/due`，请求头 `X-Cron-Token: <CRON_TOKEN 的值>`；Web 应用挂不了定时触发器的话，建一个带定时触发器的小事件函数去调这个接口。每天 08:00（北京时间）一次。

## 5. 上线检查清单（设计方案 5.10）

1. 启动日志里有“[migrate] 本次执行：…”（首次部署会列 001–005）和“装配完成”。
2. 打开公网地址出现登录页；注册后进入功能页。
3. 上传截图或发文字行程，走完解析、体检、修复；进度逐条出现。
4. 出发前待办能勾选；导出能出二维码。
5. 刷新页面、过一会儿再来，数据还在。
6. 手动调一次定时复检接口（带 X-Cron-Token），返回正常。
7. 退出后刷新，回到登录页。
8. 用另一个账号登录，看不到前一个账号的行程。
9. 聊一个行程后隔 30 分钟再发一句，日志里出现 `[memory] 复盘完成`（会话总结在工作）。
