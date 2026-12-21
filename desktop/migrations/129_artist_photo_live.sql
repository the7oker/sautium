-- 129 — PHOTO-LIVE-1 (2026-12-21, B-328): an artist's photo kept as its
-- address alone — the MD5 Deezer's image store files the picture under —
-- never its bytes; the browser loads it from Deezer's CDN. The same DDL as
-- 001_initial.sql's block, for nodes that ran the earlier files. Idempotent:
-- a no-op on the schema 001 just created. The column it replaces,
-- artists.photo_cover_id, is read and dropped by db_migrate's data step
-- artist_photo_live_v1, which lets go of the stored photos.

ALTER TABLE artist_photo_picks ADD COLUMN IF NOT EXISTS picture BYTEA;
ALTER TABLE artist_photo_picks DROP CONSTRAINT IF EXISTS artist_photo_picks_picture_md5;
ALTER TABLE artist_photo_picks ADD CONSTRAINT artist_photo_picks_picture_md5
    CHECK (octet_length(picture) = 16);
