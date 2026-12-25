CREATE TABLE IF NOT EXISTS schema_migrations (
version text PRIMARY KEY,
applied_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE trips (
id                 text PRIMARY KEY,
title              text NOT NULL,
start_date         text,
end_date           text,
current_version_id text,
destination        text,
created_at         timestamptz NOT NULL
);
CREATE TABLE trip_versions (
id                text PRIMARY KEY,
trip_id           text NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
label             text NOT NULL,
source            text NOT NULL,
parent_version_id text REFERENCES trip_versions(id) ON DELETE SET NULL,
itinerary         jsonb       NOT NULL,
created_at        timestamptz NOT NULL
);
CREATE INDEX trip_versions_trip ON trip_versions (trip_id, created_at);
CREATE TABLE images (
id         text PRIMARY KEY,
trip_id    text REFERENCES trips(id) ON DELETE CASCADE,
mime       text NOT NULL,
content    bytea,
thumb      bytea NOT NULL,
created_at timestamptz NOT NULL
);
CREATE TABLE messages (
id         text PRIMARY KEY,
trip_id    text NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
role       text NOT NULL,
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
found_by   text NOT NULL,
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
CREATE TABLE map_cache (
key        text PRIMARY KEY,
value      jsonb       NOT NULL,
expires_at timestamptz NOT NULL
);
CREATE INDEX map_cache_expiry ON map_cache (expires_at);
CREATE TABLE users (
id                text PRIMARY KEY,
email             text NOT NULL UNIQUE,
password_hash     text NOT NULL,
display_name      text NOT NULL DEFAULT '',
email_verified_at timestamptz,
created_at        timestamptz NOT NULL
);
CREATE TABLE sessions (
id           text PRIMARY KEY,
user_id      text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
created_at   timestamptz NOT NULL,
last_seen_at timestamptz NOT NULL,
expires_at   timestamptz NOT NULL,
user_agent   text NOT NULL DEFAULT ''
);
CREATE INDEX sessions_user ON sessions (user_id);
ALTER TABLE trips  ADD COLUMN user_id text REFERENCES users(id) ON DELETE CASCADE;
ALTER TABLE images ADD COLUMN user_id text REFERENCES users(id) ON DELETE CASCADE;
ALTER TABLE trips  ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE images ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE profiles ADD CONSTRAINT profiles_user_fk
FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE;
CREATE TABLE memory_notes (
id             text PRIMARY KEY,
user_id        text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
kind           text NOT NULL,
field          text,
text           text NOT NULL,
status         text NOT NULL,
source_trip_id text REFERENCES trips(id) ON DELETE SET NULL,
trip_ids       text[] NOT NULL DEFAULT '{}',
evidence_count integer NOT NULL DEFAULT 1,
superseded_by  text,
first_seen_at  timestamptz NOT NULL,
last_seen_at   timestamptz NOT NULL
);
CREATE INDEX memory_notes_user ON memory_notes (user_id, status);
ALTER TABLE trips ADD COLUMN reviewed_turns integer NOT NULL DEFAULT 0;
CREATE INDEX trips_user ON trips (user_id, created_at);
UPDATE trips t SET reviewed_turns = (
SELECT count(*) FROM messages m WHERE m.trip_id = t.id AND m.role = 'user');
INSERT INTO memory_notes (id, user_id, kind, text, status, evidence_count, first_seen_at, last_seen_at)
SELECT DISTINCT 'mn_' || substr(md5(p.user_id || '|' || pref), 1, 10),
p.user_id, 'preference', pref, 'archived', 1, now(), now()
FROM profiles p, jsonb_array_elements_text(p.data -> 'preferences') AS pref
WHERE jsonb_typeof(p.data -> 'preferences') = 'array';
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
CREATE TABLE IF NOT EXISTS checkpoint_migrations (
v INTEGER PRIMARY KEY
);;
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
CREATE TABLE IF NOT EXISTS checkpoint_blobs (
thread_id TEXT NOT NULL,
checkpoint_ns TEXT NOT NULL DEFAULT '',
channel TEXT NOT NULL,
version TEXT NOT NULL,
type TEXT NOT NULL,
blob BYTEA,
PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);;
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
ALTER TABLE checkpoint_blobs ALTER COLUMN blob DROP not null;;
SELECT 1;;
CREATE INDEX IF NOT EXISTS checkpoints_thread_id_idx ON checkpoints(thread_id);;
CREATE INDEX IF NOT EXISTS checkpoint_blobs_thread_id_idx ON checkpoint_blobs(thread_id);;
CREATE INDEX IF NOT EXISTS checkpoint_writes_thread_id_idx ON checkpoint_writes(thread_id);;
ALTER TABLE checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';;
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
GRANT USAGE ON SCHEMA public TO app_runner;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_runner;
