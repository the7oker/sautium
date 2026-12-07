-- 092 — ALBUM-CREDITS-1 (2026-12-07): the same DDL as 001_initial.sql's blocks,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.

-- An owned album of a node fed by slices waits for MusicBrainz's answer about
-- its group's credit (credits.derive_album_credits)
ALTER TYPE mbws_subject ADD VALUE IF NOT EXISTS 'album_credit';

-- What MusicBrainz credits an owned album to: a local derived fact (001's
-- comment). The first derive is the listener's sweep at the backend's start.
CREATE TABLE IF NOT EXISTS album_credits (
    album_id UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    release_group UUID NOT NULL,
    position SMALLINT NOT NULL,
    name TEXT NOT NULL,                    -- as credited
    join_phrase TEXT NOT NULL DEFAULT '',
    mbid UUID NOT NULL,                    -- MusicBrainz's artist: which namesake
    artist_id UUID REFERENCES artists(id) ON DELETE RESTRICT ON UPDATE CASCADE,
    PRIMARY KEY (album_id, position)
);
CREATE INDEX IF NOT EXISTS idx_album_credits_artist ON album_credits(artist_id)
    WHERE artist_id IS NOT NULL;

-- An owned album's credit is derived again when its group is set, changed or
-- cleared, and when an album gains or loses a copy.
CREATE OR REPLACE FUNCTION album_credits_due() RETURNS trigger AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = NEW.id) THEN
        PERFORM pg_notify('sautium_album_credits', NEW.id::text);
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION album_credits_copy_due() RETURNS trigger AS $$
BEGIN
    IF TG_OP <> 'DELETE' THEN
        PERFORM pg_notify('sautium_album_credits', NEW.album_id::text);
    END IF;
    IF TG_OP <> 'INSERT' THEN
        PERFORM pg_notify('sautium_album_credits', OLD.album_id::text);
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_albums_group_credits_due ON albums;
CREATE TRIGGER trg_albums_group_credits_due
AFTER UPDATE OF musicbrainz_id ON albums
FOR EACH ROW WHEN (OLD.musicbrainz_id IS DISTINCT FROM NEW.musicbrainz_id)
EXECUTE FUNCTION album_credits_due();

DROP TRIGGER IF EXISTS trg_album_variants_credits_due ON album_variants;
CREATE TRIGGER trg_album_variants_credits_due
AFTER INSERT OR UPDATE OF album_id OR DELETE ON album_variants
FOR EACH ROW EXECUTE FUNCTION album_credits_copy_due();
