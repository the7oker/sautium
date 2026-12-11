-- 109 — UI-READS-1 (2026-12-11; QUERY-AUDIT-1 § 3.6): a stored, indexed key
-- for the names of genres and Last.fm tags — the name with case and
-- everything but a-z0-9 dropped, the rule the genre page and the artist's
-- genre chips match a tag to a genre by ("nu-jazz" is "Nu Jazz"). They
-- computed it per row with regexp_replace over every tag. The same DDL as
-- 001_initial.sql's; a no-op on the schema 001 just created. Each ADD
-- COLUMN rewrites its table once (a few tens of thousands of rows).
ALTER TABLE genres ADD COLUMN IF NOT EXISTS name_key TEXT
    GENERATED ALWAYS AS (regexp_replace(lower(name), '[^a-z0-9]', '', 'g')) STORED;
ALTER TABLE tags ADD COLUMN IF NOT EXISTS name_key TEXT
    GENERATED ALWAYS AS (regexp_replace(lower(name), '[^a-z0-9]', '', 'g')) STORED;
CREATE INDEX IF NOT EXISTS idx_tags_name_key ON tags(name_key);
CREATE INDEX IF NOT EXISTS idx_genres_name_key ON genres(name_key);
