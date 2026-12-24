"""业务库（PostgreSQL / psycopg）。

只存业务数据。对话状态在 LangGraph 的检查点库里，两者分开（代码设计方案第 10 节）。
接口方法按"存储层可替换"设计：方法名和返回结构对调用方保持稳定，
换数据库种类只改本文件。表结构见 storage/migrations/。

时间约定：库里是 timestamptz（UTC），写入口用 aware datetime，读出口原样返回
datetime（FastAPI 能直接序列化）；需要"北京时间某天"的地方自行 astimezone。
行程的起止日期两列是 ISO 文本：复检和改日期的代码按字符串读它们。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from travel_guard.rules.dates import BEIJING

# update_trip 允许更新的列白名单（调用方传的是内部可信字段，这里再挡一道）
_TRIP_COLUMNS = {"title", "current_version_id", "start_date", "end_date"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def short_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


class Repo:
    """业务库读写。方法名按用途起，不暴露 SQL 概念。"""

    def __init__(self, dsn: str, pool_max: int = 5):
        self._dsn = dsn
        self._pool: AsyncConnectionPool | None = None

    async def __aenter__(self) -> "Repo":
        self._pool = AsyncConnectionPool(self._dsn, min_size=0, max_size=5,
                                         open=False, timeout=10,
                                         kwargs={"autocommit": True})
        await self._pool.open(wait=True)
        return self

    async def __aexit__(self, *exc) -> None:
        if self._pool:
            await self._pool.close()
            self._pool = None

    # ------------------------------------------------------------ 内部小工具
    async def _one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            row = await cur.fetchone()
            return dict(row) if row else None

    async def _all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return [dict(r) for r in await cur.fetchall()]

    async def _exec(self, sql: str, params: tuple = ()) -> None:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)

    # ------------------------------------------------------------ 行程与版本
    async def create_trip(self, title: str = "我的行程",
                          user_id: str | None = None) -> str:
        trip_id = short_id("trip")
        await self._exec(
            "INSERT INTO trips (id, title, user_id, created_at) VALUES (%s, %s, %s, %s)",
            (trip_id, title, user_id, utcnow()))
        return trip_id

    async def get_trip(self, trip_id: str,
                       user_id: str | None = None) -> dict[str, Any] | None:
        """行程详情。给了 user_id 就只返回属于该用户的（不是自己的按不存在处理）。"""
        if user_id:
            return await self._one(
                "SELECT * FROM trips WHERE id = %s AND user_id = %s", (trip_id, user_id))
        return await self._one("SELECT * FROM trips WHERE id = %s", (trip_id,))

    async def list_trips(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """行程列表，按创建时间倒序（历史规划列表）。给了 user_id 只列该用户的。"""
        if user_id:
            return await self._all(
                "SELECT id, title, start_date, end_date, current_version_id, created_at"
                " FROM trips WHERE user_id = %s ORDER BY created_at DESC", (user_id,))
        return await self._all(
            "SELECT id, title, start_date, end_date, current_version_id, created_at"
            " FROM trips ORDER BY created_at DESC")

    async def delete_trip(self, trip_id: str) -> None:
        """删除行程。行程、版本、风险、证据卡、路段、天气、对话、待办、复检记录
        由外键级联删除；对话检查点由调用方另行删除。"""
        await self._exec("DELETE FROM trips WHERE id = %s", (trip_id,))

    async def update_trip(self, trip_id: str, **fields: Any) -> None:
        fields = {k: v for k, v in fields.items() if k in _TRIP_COLUMNS and v is not None}
        if not fields:
            return
        cols = ", ".join(f"{k} = %s" for k in fields)
        await self._exec(f"UPDATE trips SET {cols} WHERE id = %s",
                         (*fields.values(), trip_id))

    async def save_version(
        self, trip_id: str, itinerary: dict[str, Any],
        label: str, source: str, parent_version_id: str | None = None,
    ) -> str:
        version_id = short_id("v")
        await self._exec(
            "INSERT INTO trip_versions (id, trip_id, label, source, parent_version_id,"
            " itinerary, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (version_id, trip_id, label, source, parent_version_id,
             Jsonb(itinerary), utcnow()))
        return version_id

    async def get_version(self, version_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM trip_versions WHERE id = %s", (version_id,))

    async def list_versions(self, trip_id: str) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT id, label, source, parent_version_id, created_at"
            " FROM trip_versions WHERE trip_id = %s ORDER BY created_at", (trip_id,))

    async def update_version_label(self, version_id: str, label: str) -> None:
        """版本改名（用户在行程栏页签上直接改）。"""
        await self._exec("UPDATE trip_versions SET label = %s WHERE id = %s",
                         (label, version_id))

    async def update_version_itinerary(self, version_id: str, itinerary: dict[str, Any]) -> None:
        """整体替换版本的行程 JSON（平移日期等代码侧确定性修改用）。"""
        await self._exec("UPDATE trip_versions SET itinerary = %s WHERE id = %s",
                         (Jsonb(itinerary), version_id))

    async def delete_version(self, version_id: str) -> None:
        """删除单个版本及其全部关联数据（风险/路段/天气/证据卡，外键级联）。"""
        await self._exec("DELETE FROM trip_versions WHERE id = %s", (version_id,))

    # ------------------------------------------------------------ 图片（存库，不落盘）
    async def save_image(self, content: bytes, mime: str, thumb: bytes,
                         trip_id: str | None = None,
                         user_id: str | None = None) -> str:
        image_id = short_id("img")
        await self._exec(
            "INSERT INTO images (id, trip_id, user_id, mime, content, thumb, created_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (image_id, trip_id, user_id, mime, content, thumb, utcnow()))
        # 原图只在解析当轮用，超 24 小时的置空（不依赖定时器，serverless 上也能生效）
        await self._exec(
            "UPDATE images SET content = NULL WHERE content IS NOT NULL"
            " AND created_at < now() - interval '24 hours'")
        return image_id

    async def get_image(self, image_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT id, trip_id, user_id, mime, content, thumb, created_at"
                               " FROM images WHERE id = %s", (image_id,))

    async def update_image_trip(self, image_id: str, trip_id: str) -> None:
        await self._exec("UPDATE images SET trip_id = %s WHERE id = %s",
                         (trip_id, image_id))

    # ------------------------------------------------------------ 对话
    async def add_message(self, trip_id: str, role: str, content: str) -> None:
        await self._exec(
            "INSERT INTO messages (id, trip_id, role, content, created_at)"
            " VALUES (%s, %s, %s, %s, %s)",
            (short_id("msg"), trip_id, role, content, utcnow()))

    async def list_messages(self, trip_id: str) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT role, content, created_at FROM messages WHERE trip_id = %s"
            " ORDER BY created_at LIMIT 200", (trip_id,))

    # ------------------------------------------------------------ 旅行者画像
    async def get_profile(self, user_id: str) -> dict[str, Any] | None:
        row = await self._one("SELECT data FROM profiles WHERE user_id = %s", (user_id,))
        return row["data"] if row else None

    async def save_profile(self, user_id: str, data: dict[str, Any]) -> None:
        await self._exec(
            "INSERT INTO profiles (user_id, data, updated_at) VALUES (%s, %s, %s)"
            " ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data,"
            " updated_at = EXCLUDED.updated_at",
            (user_id, Jsonb(data), utcnow()))

    # ------------------------------------------------------------ 风险 / 证据卡 / 路段
    async def save_risks(self, version_id: str, found_by: str, risks: list[dict[str, Any]]) -> None:
        """按来源替换该版本的风险（重跑体检不重复累积）。删旧、插新在同一个事务里。"""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            async with conn.transaction():
                await cur.execute("DELETE FROM risks WHERE version_id = %s AND found_by = %s",
                                  (version_id, found_by))
                await cur.executemany(
                    "INSERT INTO risks (id, version_id, found_by, risk, created_at)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    [(short_id("risk"), version_id, found_by, Jsonb(r), utcnow())
                     for r in risks])

    async def list_risks(self, version_id: str) -> list[dict[str, Any]]:
        rows = await self._all(
            "SELECT id, found_by, risk, resolved FROM risks WHERE version_id = %s"
            " ORDER BY created_at", (version_id,))
        return [{"id": r["id"], "found_by": r["found_by"],
                 "risk": r["risk"], "resolved": r["resolved"]} for r in rows]

    async def delete_risks_by_kinds(self, version_id: str, kinds: set[str]) -> None:
        """按类型删风险（平移日期后闭馆/时段类结论要按新星期重算，旧的先清掉）。"""
        await self._exec(
            "DELETE FROM risks WHERE version_id = %s AND risk->>'kind' = ANY(%s)",
            (version_id, list(kinds)))

    async def save_evidence(self, version_id: str, cards: dict[str, dict[str, Any]]) -> None:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO evidence_cards (version_id, stop_id, card, created_at)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (version_id, stop_id)"
                " DO UPDATE SET card = EXCLUDED.card, created_at = EXCLUDED.created_at",
                [(version_id, stop_id, Jsonb(card), utcnow())
                 for stop_id, card in cards.items()])

    async def list_evidence(self, version_id: str) -> dict[str, dict[str, Any]]:
        rows = await self._all("SELECT stop_id, card FROM evidence_cards WHERE version_id = %s",
                               (version_id,))
        return {r["stop_id"]: r["card"] for r in rows}

    async def save_legs(self, version_id: str, legs: list[dict[str, Any]]) -> None:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO legs (version_id, from_stop_id, to_stop_id, leg, created_at)"
                " VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (version_id, from_stop_id, to_stop_id)"
                " DO UPDATE SET leg = EXCLUDED.leg, created_at = EXCLUDED.created_at",
                [(version_id, leg["from_stop_id"], leg["to_stop_id"], Jsonb(leg), utcnow())
                 for leg in legs])

    async def list_legs(self, version_id: str) -> list[dict[str, Any]]:
        rows = await self._all("SELECT leg FROM legs WHERE version_id = %s", (version_id,))
        return [r["leg"] for r in rows]

    # ------------------------------------------------------------ 天气（按版本存，供日期旁展示）
    async def save_weather_days(self, version_id: str, days: list[dict[str, Any]]) -> None:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO weather_days (version_id, date, city, data, created_at)"
                " VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (version_id, date)"
                " DO UPDATE SET city = EXCLUDED.city, data = EXCLUDED.data,"
                " created_at = EXCLUDED.created_at",
                [(version_id, w["date"], w.get("city"), Jsonb(w), utcnow()) for w in days])

    async def list_weather_days(self, version_id: str) -> dict[str, dict[str, Any]]:
        """{日期: 天气数据}"""
        rows = await self._all(
            "SELECT date, data FROM weather_days WHERE version_id = %s", (version_id,))
        return {r["date"]: r["data"] for r in rows}

    async def copy_weather_days(self, from_version: str, to_version: str) -> None:
        """新版本继承父版本的天气（日期相同的直接带过去）。"""
        rows = await self.list_weather_days(from_version)
        if rows:
            await self.save_weather_days(to_version, list(rows.values()))

    # ------------------------------------------------------------ 地图查询缓存（持久）
    async def get_cache(self, key: str) -> Any | None:
        '有且未过期的缓存值（统一形状）；过期或不存在返回 None。'
        row = await self._one(
            "SELECT value FROM map_cache WHERE key = %s AND expires_at > now()", (key,))
        return row["value"] if row else None

    async def set_cache(self, key: str, value: Any, ttl_s: int) -> None:
        await self._exec(
            "INSERT INTO map_cache (key, value, expires_at) VALUES (%s, %s,"
            " now() + (%s * interval '1 second'))"
            " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,"
            " expires_at = EXCLUDED.expires_at",
            (key, Jsonb(value), ttl_s))

    # ------------------------------------------------------------ 出发前待办
    async def todo_done_keys(self, trip_id: str) -> set[str]:
        """该行程已标记办完的待办 key 集合（key 用 poi/名称+类型，重排不丢）。"""
        rows = await self._all("SELECT item_key FROM todo_done WHERE trip_id = %s", (trip_id,))
        return {r["item_key"] for r in rows}

    async def set_todo_done(self, trip_id: str, item_key: str, done: bool) -> None:
        if done:
            await self._exec(
                "INSERT INTO todo_done (trip_id, item_key, done_at) VALUES (%s, %s, %s)"
                " ON CONFLICT (trip_id, item_key) DO UPDATE SET done_at = EXCLUDED.done_at",
                (trip_id, item_key, utcnow()))
        else:
            await self._exec("DELETE FROM todo_done WHERE trip_id = %s AND item_key = %s",
                             (trip_id, item_key))

    # ------------------------------------------------------------ 复检记录
    async def save_recheck(self, trip_id: str, kind: str, result: str) -> None:
        await self._exec(
            "INSERT INTO rechecks (id, trip_id, kind, result, created_at)"
            " VALUES (%s, %s, %s, %s, %s)",
            (short_id("rc"), trip_id, kind, result, utcnow()))

    async def last_recheck_date(self, trip_id: str) -> str | None:
        """最近一次复检的日期（北京时间），没有则 None。"""
        row = await self._one(
            "SELECT max(created_at) AS at FROM rechecks WHERE trip_id = %s", (trip_id,))
        at = row["at"] if row else None
        return at.astimezone(BEIJING).date().isoformat() if at else None

    # ------------------------------------------------------------ 用户与会话
    async def create_user(self, email: str, password_hash: str,
                          display_name: str = "") -> str:
        user_id = short_id("usr")
        await self._exec(
            "INSERT INTO users (id, email, password_hash, display_name, created_at)"
            " VALUES (%s, %s, %s, %s, %s)",
            (user_id, email, password_hash, display_name, utcnow()))
        return user_id

    async def get_user(self, user_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM users WHERE id = %s", (user_id,))

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM users WHERE email = %s", (email.lower(),))

    async def update_user_password(self, user_id: str, password_hash: str) -> None:
        await self._exec("UPDATE users SET password_hash = %s WHERE id = %s",
                         (password_hash, user_id))

    async def delete_user(self, user_id: str) -> None:
        """删除用户。行程、图片、画像、会话由外键级联删除。"""
        await self._exec("DELETE FROM users WHERE id = %s", (user_id,))

    async def create_session(self, user_id: str, token_digest: str,
                             expires_at: datetime, user_agent: str = "") -> None:
        now = utcnow()
        await self._exec(
            "INSERT INTO sessions (id, user_id, created_at, last_seen_at,"
            " expires_at, user_agent) VALUES (%s, %s, %s, %s, %s, %s)",
            (token_digest, user_id, now, now, expires_at, user_agent[:200]))

    async def get_session(self, token_digest: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM sessions WHERE id = %s", (token_digest,))

    async def touch_session(self, token_digest: str, expires_at: datetime) -> None:
        """滑动续期：使用中把过期时间往后推。"""
        await self._exec(
            "UPDATE sessions SET last_seen_at = %s, expires_at = %s WHERE id = %s",
            (utcnow(), expires_at, token_digest))

    async def delete_session(self, token_digest: str) -> None:
        await self._exec("DELETE FROM sessions WHERE id = %s", (token_digest,))

    async def delete_other_sessions(self, user_id: str, keep_digest: str) -> None:
        """改密码后踢掉其它设备；keep_digest 是当前会话。"""
        await self._exec(
            "DELETE FROM sessions WHERE user_id = %s AND id <> %s",
            (user_id, keep_digest))

    async def list_user_trip_ids(self, user_id: str) -> list[str]:
        rows = await self._all("SELECT id FROM trips WHERE user_id = %s", (user_id,))
        return [r["id"] for r in rows]

    async def claim_orphans(self, user_id: str) -> dict[str, int]:
        """把没有归属的存量行程和图片认领给某账号（本机开发库用，返回认领数量）。

        画像在这里一并搬运：旧库里画像挂在占位 user_id='local' 下，目标账号还没有
        画像时直接改主键搬过去，已有画像时把两份浅合并（新值优先）。
        """
        counts: dict[str, int] = {}
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            async with conn.transaction():
                await cur.execute(
                    "UPDATE trips SET user_id = %s WHERE user_id IS NULL", (user_id,))
                counts["trips"] = cur.rowcount
                await cur.execute(
                    "UPDATE images SET user_id = %s WHERE user_id IS NULL", (user_id,))
                counts["images"] = cur.rowcount
                await cur.execute("SELECT data FROM profiles WHERE user_id = 'local'")
                old = await cur.fetchone()
                if old:
                    await cur.execute("SELECT data FROM profiles WHERE user_id = %s",
                                      (user_id,))
                    mine = await cur.fetchone()
                    merged = {**(mine["data"] if mine else {}), **old["data"]}
                    await cur.execute(
                        "INSERT INTO profiles (user_id, data, updated_at)"
                        " VALUES (%s, %s, %s)"
                        " ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data,"
                        " updated_at = EXCLUDED.updated_at",
                        (user_id, Jsonb(merged), utcnow()))
                    await cur.execute("DELETE FROM profiles WHERE user_id = 'local'")
                    counts["profile"] = 1
                else:
                    counts["profile"] = 0
        return counts
