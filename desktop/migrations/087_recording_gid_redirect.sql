-- 087 — CANON-SYNC-1D (2026-12-05): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- MusicBrainz's word that a recording MBID was merged into another recording
-- (the dump's recording_gid_redirect, one hop: MusicBrainz re-points the
-- older redirects at a merge). A file stamped with a gid since merged reads
-- its recording through it (canon.occurrence._FILES_SQL, B-265). A node with
-- the dump loads it at its next update — the night's check where automatic
-- updates are on, else the Update its page offers: the loader lists it among
-- the tables its completed load lacks (mb_dump_load.missing_tables).
CREATE TABLE IF NOT EXISTS mb_recording_gid_redirect (
    gid     UUID,
    new_id  INTEGER,
    created TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_recording_gid_redirect ON mb_recording_gid_redirect(gid);
