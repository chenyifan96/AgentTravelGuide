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
