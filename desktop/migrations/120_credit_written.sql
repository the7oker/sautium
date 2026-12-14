-- 120 — COMPOSER-SORT-1 (2026-12-14): the same DDL as 001_initial.sql's
-- blocks, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created.

-- The name a 'tag' credit was derived from (written by the derive,
-- credits._derive): a derive keeps the credit's artist while the name it is
-- written from stands, whatever the canon renamed or merged that artist into
-- since — raw against raw, as a re-read keeps a file's links. NULL where no
-- name was kept; db_migrate's composer_commas_v3 gives the rows derived
-- before this delta theirs where it can (credits.fill_written).
ALTER TABLE track_credits ADD COLUMN IF NOT EXISTS written TEXT;

-- Whether any file writes a name as its composer: evidence that an inverted
-- value turned is that person (credits._known_turned, at every derive that
-- holds one)
CREATE INDEX IF NOT EXISTS idx_hqp_library_files_raw_composers ON hqp_library_files USING gin (raw_composers);
CREATE INDEX IF NOT EXISTS idx_media_files_raw_composers ON media_files USING gin (raw_composers);
