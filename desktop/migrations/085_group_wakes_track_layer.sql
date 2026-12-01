-- 085 — CANON-COST-2 (2026-12-01): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- An album's release group set, changed or cleared (any writer: the cascade,
-- the positional pass, an edition split, the distill passes) is the event the
-- track layer waits on: its stamp gives a grouped album's file the group's own
-- recording (canon.content._TRACK_STAMP_SQL), so every artist with a file on
-- that album and no owned album of its own — none whose own tracks it is
-- primary album artist of, the test the canon routes an artist to the track
-- layer by — is due again (last_mb_sync cleared; canonicalize_pending takes it
-- by its watermark). The album artists are not woken: their own canon set the
-- group (CANON-COST-2, review rounds 1 M2 and 2). A row trigger on the one
-- column: an UPDATE that leaves the group as it was costs nothing.
CREATE OR REPLACE FUNCTION albums_group_wakes_track_layer() RETURNS trigger AS $$
BEGIN
    UPDATE artists ar SET last_mb_sync = NULL
     WHERE ar.last_mb_sync IS NOT NULL
       AND ar.id IN (SELECT ta.artist_id FROM album_variants av
                       JOIN owned_files f ON f.album_variant_id = av.id
                       JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                      WHERE av.album_id = NEW.id)
       AND NOT EXISTS (SELECT 1 FROM album_artists aa
                         JOIN album_variants av ON av.album_id = aa.album_id
                         JOIN owned_files f ON f.album_variant_id = av.id
                         JOIN track_artists ta2 ON ta2.track_id = f.track_id
                          AND ta2.artist_id = aa.artist_id AND ta2.role = 'primary'
                        WHERE aa.artist_id = ar.id AND aa.role = 'primary');
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_albums_group_wakes_track_layer ON albums;
CREATE TRIGGER trg_albums_group_wakes_track_layer
AFTER UPDATE OF musicbrainz_id ON albums
FOR EACH ROW WHEN (OLD.musicbrainz_id IS DISTINCT FROM NEW.musicbrainz_id)
EXECUTE FUNCTION albums_group_wakes_track_layer();
