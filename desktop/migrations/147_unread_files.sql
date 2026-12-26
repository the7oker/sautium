-- 147: UNREAD-FILES-1 (2026-12-26, B-673): the same DDL as 001_initial.sql's,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- media_files.decode_refused goes, and its marks are not carried over: it was
-- one yes or no for every reason, so nothing says which of the four below a
-- marked file had. Each such file is decoded once more, by the next analysis
-- run, and is marked again with its reason if it fails again.

DO $$ BEGIN
    CREATE TYPE unread_reason AS ENUM ('changed', 'short', 'no_decode', 'no_address');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Why no analysis is made of a file, and the reader that said so
-- (backend/not_analysed.py, READER_REV)
ALTER TABLE media_files ADD COLUMN IF NOT EXISTS unread unread_reason;
ALTER TABLE media_files ADD COLUMN IF NOT EXISTS unread_rev SMALLINT;
ALTER TABLE media_files DROP CONSTRAINT IF EXISTS chk_mf_unread;
ALTER TABLE media_files ADD CONSTRAINT chk_mf_unread CHECK ((unread IS NULL) = (unread_rev IS NULL));

-- A file of a copy that still has others, not found where its folder was
-- walked (scanner._set_aside)
ALTER TABLE media_files ADD COLUMN IF NOT EXISTS absent_since TIMESTAMPTZ;

ALTER TABLE media_files DROP COLUMN IF EXISTS decode_refused;

CREATE INDEX IF NOT EXISTS idx_media_files_absent ON media_files(album_variant_id) WHERE absent_since IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_media_files_unread ON media_files(id) WHERE unread IS NOT NULL;
