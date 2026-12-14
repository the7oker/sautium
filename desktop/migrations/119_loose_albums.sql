-- 119 — SINGLES-1 (2026-12-14): the same DDL as 001_initial.sql's blocks,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created. The rows the new folder rule makes an artist's loose tracks
-- move by the data step loose_tracks_v1 (backend/db_migrate.py), through the
-- scanner's own mover.

-- The album's kind: an artist's loose tracks, one album per artist whose id
-- holds no title (uuid_utils.loose_album_uuid). No release, so no group.
ALTER TABLE albums ADD COLUMN IF NOT EXISTS loose BOOLEAN NOT NULL DEFAULT FALSE;
DO $$ BEGIN
    ALTER TABLE albums ADD CONSTRAINT chk_albums_loose_ungrouped
        CHECK (NOT loose OR musicbrainz_id IS NULL);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
CREATE INDEX IF NOT EXISTS idx_albums_loose ON albums(id) WHERE loose;
