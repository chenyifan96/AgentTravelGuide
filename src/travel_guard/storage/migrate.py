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
