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
