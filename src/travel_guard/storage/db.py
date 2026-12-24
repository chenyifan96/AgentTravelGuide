"""业务库（SQLite / aiosqlite）。

只存业务数据。对话状态在 LangGraph 的检查点库里，两者分开（代码设计方案第 10 节）。
接口方法按"存储层可替换"设计：换 PostgreSQL 时只改本文件。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    current_version_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trip_versions (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    label TEXT NOT NULL,
    source TEXT NOT NULL,             -- parser / explorer / checker / transport / planner / user
    parent_version_id TEXT,
    itinerary_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    id TEXT PRIMARY KEY,
    trip_id TEXT,
    path TEXT NOT NULL,
    thumb_path TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    role TEXT NOT NULL,               -- user / assistant
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS poi_cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS route_cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weather_cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    user_id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS risks (
    id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL,
    found_by TEXT NOT NULL,
    risk_json TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence_cards (
    version_id TEXT NOT NULL,
    stop_id TEXT NOT NULL,
    card_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (version_id, stop_id)
);
CREATE TABLE IF NOT EXISTS legs (
    version_id TEXT NOT NULL,
    from_stop_id TEXT NOT NULL,
    to_stop_id TEXT NOT NULL,
    leg_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (version_id, from_stop_id, to_stop_id)
);
CREATE TABLE IF NOT EXISTS weather_days (
    version_id TEXT NOT NULL,
    date TEXT NOT NULL,
    city TEXT,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (version_id, date)
);
CREATE TABLE IF NOT EXISTS todo_done (
    trip_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    done_at TEXT NOT NULL,
    PRIMARY KEY (trip_id, item_key)
);
CREATE TABLE IF NOT EXISTS rechecks (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    result TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_versions_trip ON trip_versions(trip_id);
CREATE INDEX IF NOT EXISTS idx_messages_trip ON messages(trip_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def short_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


class Repo:
    """业务库读写。方法名按用途起，不暴露 SQL 概念。"""

    def __init__(self, path: Path):
        self._path = path
        self._db: aiosqlite.Connection | None = None

    async def __aenter__(self) -> "Repo":
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(_SCHEMA)
        await self._migrate()
        await self._db.commit()
        return self

    async def _migrate(self) -> None:
        """开发期的小迁移：老表缺列就补上（CREATE IF NOT EXISTS 不会改已有表）。"""
        cur = await self._db.execute("PRAGMA table_info(risks)")
        cols = {r[1] for r in await cur.fetchall()}
        if "found_by" not in cols:
            await self._db.execute("ALTER TABLE risks ADD COLUMN found_by TEXT NOT NULL DEFAULT 'checker'")
        if "legs" not in cols:  # 老库的 risks 表也没有 resolved 前的旧结构时兜底
            pass

    async def __aexit__(self, *exc) -> None:
        if self._db:
            await self._db.close()

    # ------------------------------------------------------------ 行程与版本
    async def create_trip(self, title: str = "我的行程") -> str:
        trip_id = short_id("trip")
        await self._db.execute(
            "INSERT INTO trips (id, title, created_at) VALUES (?, ?, ?)",
            (trip_id, title, now()))
        await self._db.commit()
        return trip_id

    async def get_trip(self, trip_id: str) -> dict[str, Any] | None:
        cur = await self._db.execute("SELECT * FROM trips WHERE id = ?", (trip_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_trips(self) -> list[dict[str, Any]]:
        """全部行程，按创建时间倒序（历史规划列表）。"""
        cur = await self._db.execute(
            "SELECT id, title, start_date, end_date, current_version_id, created_at"
            " FROM trips ORDER BY created_at DESC")
        return [dict(r) for r in await cur.fetchall()]

    async def delete_trip(self, trip_id: str) -> list[str]:
        """删除行程及其全部关联数据，返回被删图片的文件路径（调用方负责删文件）。"""
        cur = await self._db.execute(
            "SELECT path, thumb_path FROM images WHERE trip_id = ?", (trip_id,))
        image_files = [tuple(r) for r in await cur.fetchall()]
        for table, col in [("trip_versions", "trip_id"), ("messages", "trip_id"),
                           ("images", "trip_id"), ("rechecks", "trip_id")]:
            await self._db.execute(f"DELETE FROM {table} WHERE {col} = ?", (trip_id,))
        for table in ("risks", "evidence_cards", "legs", "weather_days"):
            await self._db.execute(
                f"DELETE FROM {table} WHERE version_id IN"
                " (SELECT id FROM trip_versions WHERE trip_id = ?)", (trip_id,))
        await self._db.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
        await self._db.commit()
        return [p for pair in image_files for p in pair if p]

    async def update_trip(self, trip_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self._db.execute(
            f"UPDATE trips SET {cols} WHERE id = ?",
            (*fields.values(), trip_id))
        await self._db.commit()

    async def save_version(
        self, trip_id: str, itinerary: dict[str, Any],
        label: str, source: str, parent_version_id: str | None = None,
    ) -> str:
        version_id = short_id("v")
        await self._db.execute(
            "INSERT INTO trip_versions (id, trip_id, label, source, parent_version_id,"
            " itinerary_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (version_id, trip_id, label, source, parent_version_id,
             json.dumps(itinerary, ensure_ascii=False), now()))
        await self._db.commit()
        return version_id

    async def get_version(self, version_id: str) -> dict[str, Any] | None:
        cur = await self._db.execute(
            "SELECT * FROM trip_versions WHERE id = ?", (version_id,))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["itinerary"] = json.loads(d.pop("itinerary_json"))
        return d

    async def list_versions(self, trip_id: str) -> list[dict[str, Any]]:
        cur = await self._db.execute(
            "SELECT id, label, source, parent_version_id, created_at"
            " FROM trip_versions WHERE trip_id = ? ORDER BY created_at", (trip_id,))
        return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------ 图片
    async def save_image(self, path: str, thumb_path: str, trip_id: str | None = None) -> str:
        image_id = short_id("img")
        await self._db.execute(
            "INSERT INTO images (id, trip_id, path, thumb_path, created_at) VALUES (?, ?, ?, ?, ?)",
            (image_id, trip_id, path, thumb_path, now()))
        await self._db.commit()
        return image_id

    async def get_image(self, image_id: str) -> dict[str, Any] | None:
        cur = await self._db.execute("SELECT * FROM images WHERE id = ?", (image_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def update_image_paths(self, image_id: str, path: str, thumb_path: str) -> None:
        await self._db.execute(
            "UPDATE images SET path = ?, thumb_path = ? WHERE id = ?",
            (path, thumb_path, image_id))
        await self._db.commit()

    async def update_image_trip(self, image_id: str, trip_id: str) -> None:
        await self._db.execute(
            "UPDATE images SET trip_id = ? WHERE id = ?", (trip_id, image_id))
        await self._db.commit()

    # ------------------------------------------------------------ 对话
    async def add_message(self, trip_id: str, role: str, content: str) -> None:
        await self._db.execute(
            "INSERT INTO messages (id, trip_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (short_id("msg"), trip_id, role, content, now()))
        await self._db.commit()

    async def list_messages(self, trip_id: str) -> list[dict[str, Any]]:
        cur = await self._db.execute(
            "SELECT role, content, created_at FROM messages WHERE trip_id = ?"
            " ORDER BY created_at LIMIT 200", (trip_id,))
        return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------ 旅行者画像
    async def get_profile(self, user_id: str) -> dict[str, Any] | None:
        cur = await self._db.execute("SELECT data FROM profiles WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return json.loads(row[0]) if row else None

    async def save_profile(self, user_id: str, data: dict[str, Any]) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO profiles (user_id, data, updated_at) VALUES (?, ?, ?)",
            (user_id, json.dumps(data, ensure_ascii=False), now()))
        await self._db.commit()

    # ------------------------------------------------------------ 风险 / 证据卡 / 路段
    async def save_risks(self, version_id: str, found_by: str, risks: list[dict[str, Any]]) -> None:
        """按来源替换该版本的风险（重跑体检不重复累积）。"""
        await self._db.execute(
            "DELETE FROM risks WHERE version_id = ? AND found_by = ?",
            (version_id, found_by))
        for r in risks:
            await self._db.execute(
                "INSERT INTO risks (id, version_id, found_by, risk_json, resolved, created_at)"
                " VALUES (?, ?, ?, ?, 0, ?)",
                (short_id("risk"), version_id, found_by,
                 json.dumps(r, ensure_ascii=False), now()))
        await self._db.commit()

    # ------------------------------------------------------------ 出发前待办
    async def todo_done_keys(self, trip_id: str) -> set[str]:
        """该行程已标记办完的待办 key 集合（key 用 poi/名称+类型，重排不丢）。"""
        cur = await self._db.execute(
            "SELECT item_key FROM todo_done WHERE trip_id = ?", (trip_id,))
        return {r["item_key"] for r in await cur.fetchall()}

    async def set_todo_done(self, trip_id: str, item_key: str, done: bool) -> None:
        if done:
            await self._db.execute(
                "INSERT OR REPLACE INTO todo_done (trip_id, item_key, done_at) VALUES (?, ?, ?)",
                (trip_id, item_key, now()))
        else:
            await self._db.execute(
                "DELETE FROM todo_done WHERE trip_id = ? AND item_key = ?",
                (trip_id, item_key))
        await self._db.commit()

    async def update_version_label(self, version_id: str, label: str) -> None:
        """版本改名（用户在行程栏页签上直接改）。"""
        await self._db.execute(
            "UPDATE trip_versions SET label = ? WHERE id = ?", (label, version_id))
        await self._db.commit()

    async def update_version_itinerary(self, version_id: str, itinerary: dict[str, Any]) -> None:
        """整体替换版本的行程 JSON（平移日期等代码侧确定性修改用）。"""
        await self._db.execute(
            "UPDATE trip_versions SET itinerary_json = ? WHERE id = ?",
            (json.dumps(itinerary, ensure_ascii=False), version_id))
        await self._db.commit()

    async def delete_risks_by_kinds(self, version_id: str, kinds: set[str]) -> None:
        """按类型删风险（平移日期后闭馆/时段类结论要按新星期重算，旧的先清掉）。"""
        marks = ", ".join("?" for _ in kinds)
        await self._db.execute(
            f"DELETE FROM risks WHERE version_id = ? AND "
            f"json_extract(risk_json, '$.kind') IN ({marks})",
            (version_id, *kinds))
        await self._db.commit()

    async def list_risks(self, version_id: str) -> list[dict[str, Any]]:
        cur = await self._db.execute(
            "SELECT id, found_by, risk_json, resolved FROM risks WHERE version_id = ?"
            " ORDER BY created_at", (version_id,))
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            d["risk"] = json.loads(d.pop("risk_json"))
            out.append(d)
        return out

    async def save_evidence(self, version_id: str, cards: dict[str, dict[str, Any]]) -> None:
        for stop_id, card in cards.items():
            await self._db.execute(
                "INSERT OR REPLACE INTO evidence_cards"
                " (version_id, stop_id, card_json, created_at) VALUES (?, ?, ?, ?)",
                (version_id, stop_id, json.dumps(card, ensure_ascii=False), now()))
        await self._db.commit()

    async def list_evidence(self, version_id: str) -> dict[str, dict[str, Any]]:
        cur = await self._db.execute(
            "SELECT stop_id, card_json FROM evidence_cards WHERE version_id = ?", (version_id,))
        return {r["stop_id"]: json.loads(r["card_json"]) for r in await cur.fetchall()}

    async def save_legs(self, version_id: str, legs: list[dict[str, Any]]) -> None:
        for leg in legs:
            await self._db.execute(
                "INSERT OR REPLACE INTO legs"
                " (version_id, from_stop_id, to_stop_id, leg_json, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (version_id, leg["from_stop_id"], leg["to_stop_id"],
                 json.dumps(leg, ensure_ascii=False), now()))
        await self._db.commit()

    async def list_legs(self, version_id: str) -> list[dict[str, Any]]:
        cur = await self._db.execute(
            "SELECT leg_json FROM legs WHERE version_id = ?", (version_id,))
        return [json.loads(r["leg_json"]) for r in await cur.fetchall()]

    # ------------------------------------------------------------ 天气（按版本存，供日期旁展示）
    async def save_recheck(self, trip_id: str, kind: str, result: str) -> None:
        await self._db.execute(
            "INSERT INTO rechecks (id, trip_id, kind, result, created_at) VALUES (?, ?, ?, ?, ?)",
            (short_id("rc"), trip_id, kind, result, now()))
        await self._db.commit()

    async def last_recheck_date(self, trip_id: str) -> str | None:
        cur = await self._db.execute(
            "SELECT created_at FROM rechecks WHERE trip_id = ? ORDER BY created_at DESC LIMIT 1",
            (trip_id,))
        row = await cur.fetchone()
        return row[0][:10] if row else None

    async def delete_version(self, version_id: str) -> None:
        """删除单个版本及其全部关联数据（风险/路段/天气/证据卡）。"""
        for table in ("risks", "legs", "weather_days", "evidence_cards"):
            await self._db.execute(f"DELETE FROM {table} WHERE version_id = ?", (version_id,))
        await self._db.execute("DELETE FROM trip_versions WHERE id = ?", (version_id,))
        await self._db.commit()

    async def save_weather_days(self, version_id: str, days: list[dict[str, Any]]) -> None:
        for w in days:
            await self._db.execute(
                "INSERT OR REPLACE INTO weather_days"
                " (version_id, date, city, data, created_at) VALUES (?, ?, ?, ?, ?)",
                (version_id, w["date"], w.get("city"),
                 json.dumps(w, ensure_ascii=False), now()))
        await self._db.commit()

    async def list_weather_days(self, version_id: str) -> dict[str, dict[str, Any]]:
        """{日期: 天气数据}"""
        cur = await self._db.execute(
            "SELECT date, data FROM weather_days WHERE version_id = ?", (version_id,))
        return {r["date"]: json.loads(r["data"]) for r in await cur.fetchall()}

    async def copy_weather_days(self, from_version: str, to_version: str) -> None:
        """新版本继承父版本的天气（日期相同的直接带过去）。"""
        rows = await self.list_weather_days(from_version)
        if rows:
            await self.save_weather_days(to_version, list(rows.values()))
