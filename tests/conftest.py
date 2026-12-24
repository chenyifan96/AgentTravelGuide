"""真连数据库的存储用例夹具。

用独立的测试库（默认 postgresql:///travel_guard_test），每个用例执行前重建表结构。
本机没有 PostgreSQL 时自动跳过（其余用假仓库的测试不受影响）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_asyncio
from psycopg import AsyncConnection

TEST_DSN = os.environ.get("TEST_DATABASE_URL")


def _dsn_from_env_local() -> str | None:
    """从 .env.local 读测试库连接串（devdb / 手工配置写入的机器相关配置）。"""
    p = Path(".env.local")
    if not p.exists():
        return None
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.startswith("TEST_DATABASE_URL="):
            return line.split("=", 1)[1].strip()
        if line.startswith("DATABASE_URL="):
            dsn = line.split("=", 1)[1].strip()
            return dsn.rsplit("/", 1)[0] + "/travel_guard_test"
    return None


if not TEST_DSN:
    TEST_DSN = _dsn_from_env_local() or "postgresql:///travel_guard_test"


@pytest_asyncio.fixture
async def db():
    try:
        conn = await AsyncConnection.connect(TEST_DSN, autocommit=True)
    except Exception as exc:                                   # 本机没有可用的 PostgreSQL
        pytest.skip(f"本机没有可用的 PostgreSQL 测试库（{TEST_DSN}）：{exc}")
    async with conn:
        async with conn.cursor() as cur:
            await cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    from travel_guard.storage.migrate import migrate
    await migrate(TEST_DSN)
    from travel_guard.storage.db import Repo
    async with Repo(TEST_DSN) as repo:
        # 004 起 trips.user_id 非空：给测试准备一个默认账号，用例里用 repo.default_user_id 建行程
        repo.default_user_id = await repo.create_user("fixture@travelguard.dev", "fixture-hash")
        yield repo
    await conn.close()
