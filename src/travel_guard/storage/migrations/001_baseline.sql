-- 001_baseline.sql — 基线表结构（v0.6 阶段 1）。
-- 编号由应用生成（trip_xxx 等），已经出现在前端和对话里，主键沿用。
-- start_date、end_date、weather_days.date 保持 ISO 文本：复检和改日期的代码按字符串读它们。
-- 对话检查点的三张表由 langgraph-checkpoint-postgres 自己建，不在这里。

CREATE TABLE trips (
    id                 text PRIMARY KEY,
    title              text NOT NULL,
    start_date         text,
    end_date           text,
    current_version_id text,
    destination        text,                -- 行程目的地（阶段 3 的往期行程用；存版本时由代码计算写入）
    created_at         timestamptz NOT NULL
);

CREATE TABLE trip_versions (
    id                text PRIMARY KEY,
    trip_id           text NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    label             text NOT NULL,
    source            text NOT NULL,        -- parser / explorer / checker / transport / planner / user
    parent_version_id text REFERENCES trip_versions(id) ON DELETE SET NULL,
    itinerary         jsonb       NOT NULL,
    created_at        timestamptz NOT NULL
);
CREATE INDEX trip_versions_trip ON trip_versions (trip_id, created_at);

CREATE TABLE images (
    id         text PRIMARY KEY,
    trip_id    text REFERENCES trips(id) ON DELETE CASCADE,
    mime       text NOT NULL,               -- 原图的 MIME
    content    bytea,                       -- 原图；上传 24 小时后置空（只有解析当轮会用）
    thumb      bytea NOT NULL,              -- 缩略图，JPEG，最长边 512，入口 Agent 当轮用
    created_at timestamptz NOT NULL
);

CREATE TABLE messages (
    id         text PRIMARY KEY,
    trip_id    text NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    role       text NOT NULL,               -- user / assistant
    content    text NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX messages_trip ON messages (trip_id, created_at);

CREATE TABLE profiles (
    user_id    text PRIMARY KEY,
    data       jsonb       NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TABLE risks (
    id         text PRIMARY KEY,
    version_id text NOT NULL REFERENCES trip_versions(id) ON DELETE CASCADE,
    found_by   text NOT NULL,               -- checker / transport / planner / rule
    risk       jsonb  NOT NULL,
    resolved   boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL
);
CREATE INDEX risks_version ON risks (version_id, found_by);

CREATE TABLE evidence_cards (
    version_id text NOT NULL REFERENCES trip_versions(id) ON DELETE CASCADE,
    stop_id    text NOT NULL,
    card       jsonb       NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (version_id, stop_id)
);

CREATE TABLE legs (
    version_id   text NOT NULL REFERENCES trip_versions(id) ON DELETE CASCADE,
    from_stop_id text NOT NULL,
    to_stop_id   text NOT NULL,
    leg          jsonb       NOT NULL,
    created_at   timestamptz NOT NULL,
    PRIMARY KEY (version_id, from_stop_id, to_stop_id)
);

CREATE TABLE weather_days (
    version_id text NOT NULL REFERENCES trip_versions(id) ON DELETE CASCADE,
    date       text NOT NULL,
    city       text,
    data       jsonb       NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (version_id, date)
);

CREATE TABLE todo_done (
    trip_id  text NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    item_key text NOT NULL,
    done_at  timestamptz NOT NULL,
    PRIMARY KEY (trip_id, item_key)
);

CREATE TABLE rechecks (
    id         text PRIMARY KEY,
    trip_id    text NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    kind       text NOT NULL,
    result     text,
    created_at timestamptz NOT NULL
);
