-- 118 — AI-CANON-ALBUM (2026-12-14): the same DDL as 001_initial.sql's blocks,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.

-- An owned album of a node fed by slices waits for MusicBrainz's answers
-- about the AI canon's candidates for it (canon.ai_album)
ALTER TYPE mbws_subject ADD VALUE IF NOT EXISTS 'ai_album';

-- The AI canon's album tier: what the model left undecided, asked again only
-- when what it is shown of the album changes. Derived and local: no seal,
-- no sync.
CREATE TABLE IF NOT EXISTS ai_album_abstentions (
    album_id UUID PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    digest   TEXT NOT NULL,
    kind     ai_abstention NOT NULL,
    conf     ai_conf NOT NULL,
    mbid     UUID,
    why      TEXT NOT NULL DEFAULT '',
    asked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The track layer's stamp never reads a group the AI canon gave: one it gave
-- becoming another tier's, or the reverse, wakes it as a group set does
DROP TRIGGER IF EXISTS trg_albums_group_wakes_track_layer ON albums;
CREATE TRIGGER trg_albums_group_wakes_track_layer
AFTER UPDATE OF musicbrainz_id, mb_match_confidence ON albums
FOR EACH ROW WHEN (OLD.musicbrainz_id IS DISTINCT FROM NEW.musicbrainz_id
                   OR (OLD.mb_match_confidence IS NOT DISTINCT FROM 'ai')
                      <> (NEW.mb_match_confidence IS NOT DISTINCT FROM 'ai'))
EXECUTE FUNCTION albums_group_wakes_track_layer();
