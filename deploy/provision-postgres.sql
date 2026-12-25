-- deploy/provision-postgres.sql — 托管库预建脚本（一次性执行）
--
-- 适用形态：托管 PostgreSQL（如 aidap/Supabase 系）给应用分配受限账号
-- （app_runner，对 public schema 只有 USAGE、没有 CREATE），因此：
--   1. 本脚本要在数据库控制台的 SQL 编辑器里执行一次（当前编辑器身份 postgres 即可，
--      它对 public schema 有 CREATE 权限——已实测验证）；
--   2. 建出来的表全部由执行身份拥有，表级 CRUD 授权给 app_runner；
--   3. 同时登记迁移版本（业务 001-005、检查点 1-10），应用启动时预检发现
--      “表齐全 + 版本登记齐”会自动跳过迁移和建表，零 DDL 运行。
--
-- 注意：索引用普通 CREATE INDEX（不用 CONCURRENTLY——部分编辑器有事务包裹会报错；
-- 空库上两者结果一致）。执行完成后无需再做任何 SQL 操作。

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);


-- ==== 001_baseline.sql ====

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

-- ==== 002_map_cache.sql ====

-- 002_map_cache.sql — 地图查询的持久缓存（地点/路线/天气）。
-- 查过的地点不再重复从平台查：重启、换实例、多实例部署都共享这份缓存。

CREATE TABLE map_cache (
    key        text PRIMARY KEY,          -- 含提供方前缀，如 "baidu:poi:B000A8UIN8"
    value      jsonb       NOT NULL,      -- 统一形状的工具返回
    expires_at timestamptz NOT NULL
);
CREATE INDEX map_cache_expiry ON map_cache (expires_at);

-- ==== 003_accounts.sql ====

-- 003_accounts.sql — 账号体系（v0.6 阶段 2）。
-- users/sessions 新建；trips/images 加 user_id（先允许为空，本机存量认领完之后
-- 由 004_owner_not_null.sql 再收紧为 NOT NULL —— 那份脚本要等认领完才放进 migrations/）。
-- profiles.user_id 一直是主键，阶段 2 起存真实用户编号，外键同样在 004 里补。

CREATE TABLE users (
    id                text PRIMARY KEY,
    email             text NOT NULL UNIQUE,      -- 已转小写
    password_hash     text NOT NULL,
    display_name      text NOT NULL DEFAULT '',
    email_verified_at timestamptz,               -- 第一版不用，给以后的邮箱验证预留
    created_at        timestamptz NOT NULL
);

CREATE TABLE sessions (
    id           text PRIMARY KEY,               -- 会话令牌的 SHA-256 摘要（不存原文）
    user_id      text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at   timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    expires_at   timestamptz NOT NULL,
    user_agent   text NOT NULL DEFAULT ''
);
CREATE INDEX sessions_user ON sessions (user_id);

ALTER TABLE trips  ADD COLUMN user_id text REFERENCES users(id) ON DELETE CASCADE;
ALTER TABLE images ADD COLUMN user_id text REFERENCES users(id) ON DELETE CASCADE;

-- ==== 004_owner_not_null.sql ====

-- 004_owner_not_null.sql — 存量数据认领完成后才启用（平时放在 migrations/pending/，
-- 认领完成后挪进 migrations/ 并重启服务）。
-- 线上/新库没有存量数据，直接通过；本机库必须先跑 claim-orphans。

ALTER TABLE trips  ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE images ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE profiles ADD CONSTRAINT profiles_user_fk
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE;

-- ==== 005_memory.sql ====

-- 005_memory.sql — 记忆体系（v0.6 阶段 3，设计方案第 7 节）。
-- 短期记忆不新增表或列；这里只有长期记忆的表、进度列和一个漏掉的索引。

CREATE TABLE memory_notes (
    id             text PRIMARY KEY,
    user_id        text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind           text NOT NULL,               -- preference / habit / constraint
    field          text,                        -- 对应的画像字段；空表示普通偏好
    text           text NOT NULL,
    status         text NOT NULL,               -- trip / long / archived / rejected
    source_trip_id text REFERENCES trips(id) ON DELETE SET NULL,
    trip_ids       text[] NOT NULL DEFAULT '{}', -- 出现过的行程
    evidence_count integer NOT NULL DEFAULT 1,
    superseded_by  text,                        -- 被哪条取代
    first_seen_at  timestamptz NOT NULL,
    last_seen_at   timestamptz NOT NULL
);
CREATE INDEX memory_notes_user ON memory_notes (user_id, status);

-- 复盘进行到第几轮（按对话表里的用户消息数计）
ALTER TABLE trips ADD COLUMN reviewed_turns integer NOT NULL DEFAULT 0;

-- 按用户读行程列表和往期行程都用它过滤。建表时漏了，实测只有主键索引
CREATE INDEX trips_user ON trips (user_id, created_at);

-- ==== data-migration（旧画像迁移；测试会单独重放这一段，改动要同步 tests/test_storage.py）====
-- 1) 复盘进度回填：老对话不回头复盘，直接从已有消息数起步
UPDATE trips t SET reviewed_turns = (
    SELECT count(*) FROM messages m WHERE m.trip_id = t.id AND m.role = 'user');

-- 2) 旧画像的 preferences 数组 → “已停用”的笔记（默认不生效，页面可恢复）。
--    同一用户完全相同的文字只留一条；编号 md5 派生，重放不产生新行。
INSERT INTO memory_notes (id, user_id, kind, text, status, evidence_count, first_seen_at, last_seen_at)
SELECT DISTINCT 'mn_' || substr(md5(p.user_id || '|' || pref), 1, 10),
       p.user_id, 'preference', pref, 'archived', 1, now(), now()
FROM profiles p, jsonb_array_elements_text(p.data -> 'preferences') AS pref
WHERE jsonb_typeof(p.data -> 'preferences') = 'array';

-- 3) 画像平面字段 → 带状态嵌套（party/pace/diet/home_city 里是非空字符串的才动；
--    空字符串表示没有这项信息，不生成字段。重放或新格式不受影响）。
--    jsonb_build_object 的 NULL 值由 jsonb_strip_nulls 去掉。
UPDATE profiles SET data = jsonb_strip_nulls(jsonb_build_object(
    'party', CASE WHEN jsonb_typeof(data -> 'party') = 'string' AND data ->> 'party' <> ''
                  THEN jsonb_build_object('value', data -> 'party', 'status', 'tentative', 'trip_ids', '[]'::jsonb) END,
    'pace',  CASE WHEN jsonb_typeof(data -> 'pace') = 'string' AND data ->> 'pace' <> ''
                  THEN jsonb_build_object('value', data -> 'pace', 'status', 'tentative', 'trip_ids', '[]'::jsonb) END,
    'diet',  CASE WHEN jsonb_typeof(data -> 'diet') = 'string' AND data ->> 'diet' <> ''
                  THEN jsonb_build_object('value', data -> 'diet', 'status', 'tentative', 'trip_ids', '[]'::jsonb) END,
    'home_city', CASE WHEN jsonb_typeof(data -> 'home_city') = 'string' AND data ->> 'home_city' <> ''
                  THEN jsonb_build_object('value', data -> 'home_city', 'status', 'tentative', 'trip_ids', '[]'::jsonb) END
)) WHERE data ?| ARRAY['party', 'pace', 'diet', 'home_city', 'preferences']
   AND (jsonb_typeof(data -> 'party') = 'string' OR jsonb_typeof(data -> 'pace') = 'string'
        OR jsonb_typeof(data -> 'diet') = 'string' OR jsonb_typeof(data -> 'home_city') = 'string'
        OR jsonb_typeof(data -> 'preferences') = 'array');

-- ==== LangGraph 检查点表（与应用安装的 langgraph-checkpoint-postgres 版本一致）====

-- 检查点迁移 1

CREATE TABLE IF NOT EXISTS checkpoint_migrations (
    v INTEGER PRIMARY KEY
);;

-- 检查点迁移 2

CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);;

-- 检查点迁移 3

CREATE TABLE IF NOT EXISTS checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);;

-- 检查点迁移 4

CREATE TABLE IF NOT EXISTS checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);;

-- 检查点迁移 5

ALTER TABLE checkpoint_blobs ALTER COLUMN blob DROP not null;;

-- 检查点迁移 6

SELECT 1;;

-- 检查点迁移 7

CREATE INDEX IF NOT EXISTS checkpoints_thread_id_idx ON checkpoints(thread_id);;

-- 检查点迁移 8

CREATE INDEX IF NOT EXISTS checkpoint_blobs_thread_id_idx ON checkpoint_blobs(thread_id);;

-- 检查点迁移 9

CREATE INDEX IF NOT EXISTS checkpoint_writes_thread_id_idx ON checkpoint_writes(thread_id);;

-- 检查点迁移 10

ALTER TABLE checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';;

-- ==== 版本登记（让应用启动时识别“已预建”，跳过迁移）====

INSERT INTO schema_migrations (version) VALUES ('001_baseline');

INSERT INTO schema_migrations (version) VALUES ('002_map_cache');

INSERT INTO schema_migrations (version) VALUES ('003_accounts');

INSERT INTO schema_migrations (version) VALUES ('004_owner_not_null');

INSERT INTO schema_migrations (version) VALUES ('005_memory');

INSERT INTO checkpoint_migrations (v) VALUES (0);

INSERT INTO checkpoint_migrations (v) VALUES (1);

INSERT INTO checkpoint_migrations (v) VALUES (2);

INSERT INTO checkpoint_migrations (v) VALUES (3);

INSERT INTO checkpoint_migrations (v) VALUES (4);

INSERT INTO checkpoint_migrations (v) VALUES (5);

INSERT INTO checkpoint_migrations (v) VALUES (6);

INSERT INTO checkpoint_migrations (v) VALUES (7);

INSERT INTO checkpoint_migrations (v) VALUES (8);

INSERT INTO checkpoint_migrations (v) VALUES (9);

-- ==== 表级权限：应用账号只有 CRUD，没有 DDL ====

GRANT USAGE ON SCHEMA public TO app_runner;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_runner;
