"""表结构迁移：按文件名顺序执行 storage/migrations/ 下还没跑过的 .sql。

每个脚本在一个事务（保存点）里执行并登记到 schema_migrations；
advisory lock 保证两个实例同时启动也只有一个真正迁移。
"""

from __future__ import annotations

import logging
from pathlib import Path

from psycopg import AsyncConnection

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_LOCK_KEY = 7_402_180_001          # 本项目专用的 advisory lock 编号

# 预检要看到的关键表（业务表 + LangGraph 检查点表 + 两张迁移登记表）
_REQUIRED_TABLES = {
    "trips", "trip_versions", "images", "messages", "profiles", "risks",
    "evidence_cards", "legs", "weather_days", "todo_done", "rechecks",
    "map_cache", "users", "sessions", "memory_notes",
    "schema_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes",
    "checkpoint_migrations",
}


def expected_versions() -> tuple[set[str], set[str]]:
    """应该登记的版本：业务迁移（文件名）+ 检查点迁移（0..N-1，langgraph 从 0 编号）。"""
    from langgraph.checkpoint.postgres.base import MIGRATIONS as LG
    files = {p.stem for p in sorted(MIGRATIONS_DIR.glob("*.sql"))}
    return files, {str(i) for i in range(len(LG))}


async def already_provisioned(dsn: str) -> bool:
    """预检：关键表齐全、两个迁移登记表版本齐全 → 库已经预建好，
    启动时跳过迁移和检查点建表（零 DDL；供“管理员预建表、应用账号无 DDL 权限”
    的部署形态使用）。查询本身零 DDL，只读。"""
    file_versions, ckpt_versions = expected_versions()
    conn = await AsyncConnection.connect(dsn, autocommit=True, row_factory=None)
    try:
        cur = conn.cursor()
        await cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        have = {r[0] for r in await cur.fetchall()}
        if not _REQUIRED_TABLES <= have:
            return False
        await cur.execute("SELECT version FROM schema_migrations")
        versions = {r[0] for r in await cur.fetchall()}
        await cur.execute("SELECT v FROM checkpoint_migrations")
        versions |= {str(r[0]) for r in await cur.fetchall()}
        return file_versions <= versions and ckpt_versions <= versions
    except Exception:
        return False                                    # 表不存在/没权限查 → 按未预建处理
    finally:
        await conn.close()


async def migrate(dsn: str) -> list[str]:
    """执行还没跑过的迁移脚本。返回这次执行了的脚本名（如 ["001_baseline"]）。"""
    ran: list[str] = []
    async with await AsyncConnection.connect(dsn) as conn:
        async with conn.transaction():
            # 事务级 advisory lock：拿不到说明另一个实例正在迁移
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
            cur = await conn.execute("SELECT version FROM schema_migrations")
            done = {r[0] for r in await cur.fetchall()}

        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.stem in done:
                continue
            async with conn.transaction():          # 保存点：单个脚本失败整体回滚
                await conn.execute(path.read_text(encoding="utf-8"))
                await conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,))
                done.add(path.stem)
                ran.append(path.stem)
                log.info("[migrate] 已执行 %s", path.name)
    return ran
