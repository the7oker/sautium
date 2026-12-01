-- 085 — CANON-COST-2 (2026-12-01): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- An album's release group set or changed (any writer: the cascade, the
-- positional pass, an edition split, the distill passes) is the event the
-- track layer waits on: its stamp gives a grouped album's file the group's own
-- recording (canon.content._TRACK_STAMP_SQL), so every artist whose only
-- presence here is a track on someone else's album — no owned album of its
-- own as primary — and who has a file on that album is due again
-- (last_mb_sync cleared; canonicalize_pending takes it by its watermark).
-- The album artists are not woken: their own canon set the group
-- (CANON-COST-2, review round 1 M2).
CREATE OR REPLACE FUNCTION albums_group_wakes_track_layer() RETURNS trigger AS $$
BEGIN
    UPDATE artists ar SET last_mb_sync = NULL
     WHERE ar.last_mb_sync IS NOT NULL
       AND EXISTS (SELECT 1 FROM regrouped n JOIN grouped_before o ON o.id = n.id
                     JOIN album_variants av ON av.album_id = n.id
                     JOIN owned_files f ON f.album_variant_id = av.id
                     JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                    WHERE ta.artist_id = ar.id
                      AND n.musicbrainz_id IS DISTINCT FROM o.musicbrainz_id
                      AND n.musicbrainz_id IS NOT NULL)
       AND NOT EXISTS (SELECT 1 FROM album_artists aa
                         JOIN album_variants av ON av.album_id = aa.album_id
                         JOIN owned_files f ON f.album_variant_id = av.id
                        WHERE aa.artist_id = ar.id AND aa.role = 'primary');
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_albums_group_wakes_track_layer ON albums;
CREATE TRIGGER trg_albums_group_wakes_track_layer
AFTER UPDATE ON albums
REFERENCING OLD TABLE AS grouped_before NEW TABLE AS regrouped
FOR EACH STATEMENT EXECUTE FUNCTION albums_group_wakes_track_layer();
