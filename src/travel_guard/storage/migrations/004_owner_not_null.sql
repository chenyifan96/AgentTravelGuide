-- 004_owner_not_null.sql — 存量数据认领完成后才启用（平时放在 migrations/pending/，
-- 认领完成后挪进 migrations/ 并重启服务）。
-- 线上/新库没有存量数据，直接通过；本机库必须先跑 claim-orphans。

ALTER TABLE trips  ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE images ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE profiles ADD CONSTRAINT profiles_user_fk
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE;
