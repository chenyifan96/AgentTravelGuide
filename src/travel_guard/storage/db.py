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
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from travel_guard.rules.dates import BEIJING

# update_trip 允许更新的列白名单（调用方传的是内部可信字段，这里再挡一道）
_TRIP_COLUMNS = {"title", "current_version_id", "start_date", "end_date"}


def _normalize_profile(data: dict) -> dict:
    """画像两种格式归一：阶段 3 之前的平面值（{"party": "情侣"}）转成带状态嵌套；
    已是嵌套的保持原样。preferences 不进画像（调用方把它转成已停用笔记）。"""
    out: dict[str, Any] = {}
    for key, value in (data or {}).items():
        if key == "preferences":
            continue
        if isinstance(value, str) and value.strip():
            out[key] = {"value": value.strip(), "status": "tentative", "trip_ids": []}
        elif isinstance(value, dict) and "value" in value:
            out[key] = value
    return out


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
                                         # 云库会掐断闲置会话（serverless 冻结也会断 TCP）：
                                         # TCP 保活 + 取连接时活性检查（死连接丢弃换新）+
                                         # 闲置 30 秒回收、寿命上限 10 分钟
                                         check=lambda conn: conn.execute("SELECT 1"),
                                         max_idle=30, max_lifetime=600,
                                         kwargs={"autocommit": True,
                                                 "keepalives": 1, "keepalives_idle": 30,
                                                 "keepalives_interval": 10,
                                                 "keepalives_count": 3})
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
        由外键级联删除；对话检查点由调用方另行删除。
        笔记的 trip_ids 没有外键管，这里手动清——否则删行程会把只剩一个行程的
        笔记“升级”成长期（设计方案 5.5）。"""
        await self._exec("DELETE FROM trips WHERE id = %s", (trip_id,))
        await self._exec(
            "UPDATE memory_notes SET trip_ids = array_remove(trip_ids, %s)"
            " WHERE %s = ANY(trip_ids)", (trip_id, trip_id))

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
        from travel_guard.rules.destination import infer_destination

        version_id = short_id("v")
        await self._exec(
            "INSERT INTO trip_versions (id, trip_id, label, source, parent_version_id,"
            " itinerary, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (version_id, trip_id, label, source, parent_version_id,
             Jsonb(itinerary), utcnow()))
        # 目的地随版本更新（往期行程用；推断不出来就维持原值）
        destination = infer_destination(itinerary)
        if destination:
            await self._exec("UPDATE trips SET destination = %s WHERE id = %s",
                             (destination, trip_id))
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
        """最近的 200 条（按时间正序返回）。旧实现取最早的 200 条，长途行程会把新消息挤出去。"""
        return await self._all(
            "SELECT role, content, created_at FROM ("
            " SELECT role, content, created_at FROM messages WHERE trip_id = %s"
            " ORDER BY created_at DESC LIMIT 200) recent ORDER BY created_at", (trip_id,))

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

        画像在这里一并搬运。旧数据可能是两种格式：阶段 3 之前的平面字段
        （{"party": "情侣", "preferences": [...]}）或之后的带状态嵌套。
        搬运前统一归一化成嵌套；preferences 不搬进画像，转成目标账号的“已停用”笔记。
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
                    old_data = _normalize_profile(old["data"])
                    await cur.execute("SELECT data FROM profiles WHERE user_id = %s",
                                      (user_id,))
                    mine = await cur.fetchone()
                    merged = {**(mine["data"] if mine else {}), **old_data}
                    await cur.execute(
                        "INSERT INTO profiles (user_id, data, updated_at)"
                        " VALUES (%s, %s, %s)"
                        " ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data,"
                        " updated_at = EXCLUDED.updated_at",
                        (user_id, Jsonb(merged), utcnow()))
                    # 旧 preferences → 目标账号的已停用笔记
                    for pref in old["data"].get("preferences") or []:
                        await cur.execute(
                            "INSERT INTO memory_notes (id, user_id, kind, text, status,"
                            " evidence_count, first_seen_at, last_seen_at)"
                            " VALUES (%s, %s, 'preference', %s, 'archived', 1, %s, %s)"
                            " ON CONFLICT (id) DO NOTHING",
                            ('mn_' + uuid.uuid4().hex[:10], user_id, str(pref),
                             utcnow(), utcnow()))
                    await cur.execute("DELETE FROM profiles WHERE user_id = 'local'")
                    counts["profile"] = 1
                else:
                    counts["profile"] = 0
        return counts

    # ------------------------------------------------------------ 长期记忆
    @asynccontextmanager
    async def lock_user(self, user_id: str):
        """用户行锁 + 同一条连接上的事务（长期记忆合并专用，设计方案 5.8）。

        普通 _one/_all/_exec 每次各借一条池化连接，凑不出同一个事务；
        这里单独开一条连接，锁住 users 行后把一个小事务门面交给调用方。
        """
        conn = await AsyncConnection.connect(self._dsn, autocommit=False)
        try:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE",
                              (user_id,))
            found = await cur.fetchone()
            if not found:
                await conn.rollback()
                raise ValueError(f"用户不存在：{user_id}")
            yield _TxSession(cur)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        finally:
            await conn.close()

    async def list_notes(self, user_id: str) -> list[dict[str, Any]]:
        """全部笔记（含已停用、已拒绝——合并时要拿它们去重和挡录入）。"""
        return await self._all(
            "SELECT * FROM memory_notes WHERE user_id = %s ORDER BY last_seen_at DESC",
            (user_id,))

    async def recent_trips_for_memory(self, user_id: str, exclude_trip_id: str | None = None,
                                      limit: int = 3) -> list[dict[str, Any]]:
        """往期行程：最近几次的目的地、日期、天数和去过的景点（记忆页和上下文用）。

        取每个行程最新的版本（不要求是“当前生效”版本——解析完还没激活的也算去过）。
        """
        rows = await self._all(
            "SELECT t.id, t.title, t.destination, t.start_date, t.end_date, v.itinerary"
            " FROM trips t LEFT JOIN LATERAL ("
            "   SELECT itinerary FROM trip_versions v WHERE v.trip_id = t.id"
            "   ORDER BY created_at DESC LIMIT 1) v ON true"
            " WHERE t.user_id = %s AND t.id <> COALESCE(%s, '')"
            "   AND EXISTS (SELECT 1 FROM trip_versions xv WHERE xv.trip_id = t.id)"
            " ORDER BY t.created_at DESC LIMIT %s",
            (user_id, exclude_trip_id, limit))
        from travel_guard.rules.destination import visited_places
        return [{**r, "visited": visited_places(r.get("itinerary") or {})} for r in rows]

    async def trips_left_unreviewed(self, user_id: str, idle_minutes: int,
                                    limit: int = 2) -> list[dict[str, Any]]:
        """兜底复盘的候选：超过 idle_minutes 没有新消息、且还有没复盘过的轮次（设计方案 5.3）。"""
        return await self._all(
            "SELECT t.id, t.reviewed_turns, count(*) AS turns"
            " FROM trips t JOIN messages m ON m.trip_id = t.id AND m.role = 'user'"
            " WHERE t.user_id = %s GROUP BY t.id, t.reviewed_turns"
            " HAVING max(m.created_at) < now() - (%s * interval '1 minute')"
            "    AND count(*) > t.reviewed_turns"
            " ORDER BY max(m.created_at) LIMIT %s",
            (user_id, idle_minutes, limit))

    async def set_reviewed_turns(self, trip_id: str, turns: int) -> None:
        await self._exec("UPDATE trips SET reviewed_turns = %s WHERE id = %s",
                         (turns, trip_id))

    async def last_user_message_at(self, user_id: str) -> datetime | None:
        """这个账号全部行程里用户消息的最新时间（会话开始判定用，设计方案 2.3）。"""
        row = await self._one(
            "SELECT max(m.created_at) AS at FROM messages m"
            " JOIN trips t ON t.id = m.trip_id WHERE t.user_id = %s AND m.role = 'user'",
            (user_id,))
        return row["at"] if row else None


class _TxSession:
    """锁内事务的小门面：只暴露长期记忆合并需要的读写，全部走同一条连接。"""

    def __init__(self, cur):
        self._cur = cur

    async def get_profile(self, user_id: str) -> dict[str, Any] | None:
        await self._cur.execute("SELECT data FROM profiles WHERE user_id = %s", (user_id,))
        row = await self._cur.fetchone()
        return row["data"] if row else None

    async def save_profile(self, user_id: str, data: dict[str, Any]) -> None:
        now = utcnow()
        await self._cur.execute(
            "INSERT INTO profiles (user_id, data, updated_at) VALUES (%s, %s, %s)"
            " ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data,"
            " updated_at = EXCLUDED.updated_at",
            (user_id, Jsonb(data), now))

    async def list_notes(self, user_id: str) -> list[dict[str, Any]]:
        await self._cur.execute(
            "SELECT * FROM memory_notes WHERE user_id = %s FOR UPDATE", (user_id,))
        return [dict(r) for r in await self._cur.fetchall()]

    async def insert_note(self, user_id: str, kind: str, text: str, status: str,
                          source_trip_id: str | None, trip_ids: list[str],
                          field: str | None = None) -> str:
        note_id = short_id("mn")
        now = utcnow()
        await self._cur.execute(
            "INSERT INTO memory_notes (id, user_id, kind, field, text, status,"
            " source_trip_id, trip_ids, evidence_count, first_seen_at, last_seen_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s)",
            (note_id, user_id, kind, field, text, status,
             source_trip_id, trip_ids, now, now))
        return note_id

    async def update_note(self, note_id: str, **fields: Any) -> None:
        allowed = {"text", "status", "trip_ids", "evidence_count",
                   "superseded_by", "field", "last_seen_at"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        cols = ", ".join(f"{k} = %s" for k in fields)
        await self._cur.execute(f"UPDATE memory_notes SET {cols} WHERE id = %s",
                                (*fields.values(), note_id))
