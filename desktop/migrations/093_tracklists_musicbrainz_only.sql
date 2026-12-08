-- 093 — CARRY-BY-ID-1 (2026-12-08): the same DDL as 001_initial.sql's blocks,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- A track's analysis travels by the track's own id and its fingerprint, never
-- by a tracklist row: the carry's album condition is gone, and with it the
-- two things it alone needed.
--
-- The rows a copy's tags wrote (album_tracks.source = 'tag', the signing
-- pass's materialiser since 2026-09-03) go where the album holds a copy: an
-- owned album's page is its files, so they were on no page. Where they go on
-- an album the seed picked, its artists are due for their discography run
-- again, which writes a pick's tracklist as MusicBrainz's, whole, where the
-- pick holds no row the seed gave (that one is its author's, and the next
-- seed's import writes it whole). A pick whose copy was removed keeps the
-- rows the removal spared, ordinary rows from here until that rule replaces
-- them. Then `source` and its type go, being one value.
--
-- The album layer's seals go too (albums, album_tracks: the columns, their
-- guards, their indexes): no node verified them, and that condition was
-- their one reader. A batch the album layer alone referenced stays in
-- signing_batches, as a stamp nothing else names — the next identity-rule
-- migration's clear, or none, takes it.

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'album_tracks'
                  AND column_name = 'source') THEN
        DELETE FROM album_tracks at
         WHERE at.source = 'tag'
           AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = at.album_id);
        UPDATE artists ar SET last_album_sync = NULL
         WHERE ar.last_album_sync IS NOT NULL
           AND ar.id IN (SELECT aa.artist_id FROM seed_picks sp
                           JOIN album_artists aa ON aa.album_id = sp.album_id
                          WHERE EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = sp.album_id));
    END IF;
END $$;

ALTER TABLE album_tracks DROP COLUMN IF EXISTS source;
DROP TYPE IF EXISTS tracklist_source;

DROP TRIGGER IF EXISTS trg_albums_seal_guard ON albums;
DROP TRIGGER IF EXISTS trg_album_tracks_seal_guard ON album_tracks;
DROP FUNCTION IF EXISTS seal_guard_albums();
DROP FUNCTION IF EXISTS seal_guard_album_tracks();
DROP INDEX IF EXISTS idx_albums_unsigned;
DROP INDEX IF EXISTS idx_albums_unstamped;
DROP INDEX IF EXISTS idx_album_tracks_unsigned;
DROP INDEX IF EXISTS idx_album_tracks_unstamped;
ALTER TABLE albums
    DROP COLUMN IF EXISTS author_pubkey,
    DROP COLUMN IF EXISTS signature,
    DROP COLUMN IF EXISTS batch_root,
    DROP COLUMN IF EXISTS merkle_proof;
ALTER TABLE album_tracks
    DROP COLUMN IF EXISTS author_pubkey,
    DROP COLUMN IF EXISTS signature,
    DROP COLUMN IF EXISTS batch_root,
    DROP COLUMN IF EXISTS merkle_proof;
