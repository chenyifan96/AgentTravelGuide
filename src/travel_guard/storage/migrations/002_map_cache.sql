-- 002_map_cache.sql — 地图查询的持久缓存（地点/路线/天气）。
-- 查过的地点不再重复从平台查：重启、换实例、多实例部署都共享这份缓存。

CREATE TABLE map_cache (
    key        text PRIMARY KEY,          -- 含提供方前缀，如 "baidu:poi:B000A8UIN8"
    value      jsonb       NOT NULL,      -- 统一形状的工具返回
    expires_at timestamptz NOT NULL
);
CREATE INDEX map_cache_expiry ON map_cache (expires_at);
