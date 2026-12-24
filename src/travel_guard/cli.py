"""运维命令行。

用法：
    python -m travel_guard.cli import-sqlite <旧库路径> [--email <邮箱>]
        把本机 SQLite 旧库里的行程、版本、对话、待办勾选、复检记录导入 PostgreSQL
        （老编号原样保留，外键关系和对话线程号不会断），归属给指定账号。
        图片暂不导入（旧库里只有文件路径，原图超过 24 小时后本就已被清理）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from psycopg.types.json import Jsonb


async def _import_sqlite(old_path: Path, email: str | None) -> None:
    from travel_guard.config import Settings
    from travel_guard.storage.db import Repo, utcnow
    from travel_guard.storage.migrate import migrate

    cfg = Settings()
    await migrate(cfg.database_url)

    if not old_path.exists():
        print(f"旧库不存在：{old_path}")
        sys.exit(1)
    old = sqlite3.connect(old_path)
    old.row_factory = sqlite3.Row

    owner = email or "local"

    async with Repo(cfg.database_url, cfg.database_pool_max) as repo:
        async with repo._pool.connection() as conn, conn.cursor() as cur:
            # 1) trips / messages / todo_done / rechecks：直接插（冲突跳过）
            for table, cols in [
                ("trips", "id, title, start_date, end_date, current_version_id, created_at"),
                ("messages", "id, trip_id, role, content, created_at"),
                ("todo_done", "trip_id, item_key, done_at"),
                ("rechecks", "id, trip_id, kind, result, created_at"),
            ]:
                col_list = cols.split(", ")
                rows = [dict(r) for r in old.execute(f"SELECT {cols} FROM {table}")]
                sql = (f"INSERT INTO {table} ({cols})"
                       f" VALUES ({', '.join(['%s'] * len(col_list))})"
                       f" ON CONFLICT DO NOTHING")
                await cur.executemany(sql, [tuple(r[c] for c in col_list) for r in rows])
                print(f"  {table}: {len(rows)} 行")

            # 2) 版本：老库的 parent 可能指向已被清理的版本（单版本清理机制所致），
            #    先不带父链接插入，全部落库后再把指向仍然存在的父版本挂回去
            vcols = "id, trip_id, label, source, parent_version_id, itinerary_json, created_at"
            vrows = [dict(r) for r in old.execute(f"SELECT {vcols} FROM trip_versions")]
            await cur.execute("DROP TABLE IF EXISTS tmp_trip_versions")
            await cur.execute(
                "CREATE TEMP TABLE tmp_trip_versions ("
                " id text, trip_id text, label text, source text,"
                " parent_version_id text, itinerary jsonb, created_at timestamptz)")
            await cur.executemany(
                "INSERT INTO tmp_trip_versions VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [(r["id"], r["trip_id"], r["label"], r["source"], r["parent_version_id"],
                  Jsonb(json.loads(r["itinerary_json"])), r["created_at"]) for r in vrows])
            await cur.execute(
                "INSERT INTO trip_versions (id, trip_id, label, source, itinerary, created_at)"
                " SELECT id, trip_id, label, source, itinerary, created_at"
                " FROM tmp_trip_versions ON CONFLICT (id) DO NOTHING")
            await cur.execute(
                "UPDATE trip_versions c SET parent_version_id = t.parent_version_id"
                " FROM tmp_trip_versions t"
                " WHERE c.id = t.id AND t.parent_version_id IS NOT NULL"
                " AND EXISTS (SELECT 1 FROM trip_versions p WHERE p.id = t.parent_version_id)")
            await cur.execute("DROP TABLE tmp_trip_versions")
            print(f"  trip_versions: {len(vrows)} 行")

        # 画像：旧库只有 local 一个用户，导入后归属给指定账号
        row = old.execute("SELECT data FROM profiles WHERE user_id = 'local'").fetchone()
        if row:
            await repo.save_profile(owner, json.loads(row["data"]))
            print(f"  profiles: 1 行（归属 {owner}）")

    print("完成。旧编号原样保留，对话线程号不受影响。")


def main() -> None:
    ap = argparse.ArgumentParser("travel_guard.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import-sqlite", help="导入本机 SQLite 旧库到 PostgreSQL")
    imp.add_argument("old_db", type=Path)
    imp.add_argument("--email", default=None, help="归属账号的邮箱；默认写 local 占位")
    args = ap.parse_args()
    if args.cmd == "import-sqlite":
        asyncio.run(_import_sqlite(args.old_db, args.email))


if __name__ == "__main__":
    main()
