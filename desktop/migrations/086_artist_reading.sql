-- 086 — CANON-SYNC-1 (2026-12-02): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- The AI canon's verdicts (CANON-SYNC-1, 2026-12-02): a name the artist
-- layer read off a file's tag (canon.occurrence._ArtistReading) that its own
-- rules left with no fit or an undecided ambiguity, and the MB artist the AI
-- canon judged it names. The reading consults it there, and the settle puts
-- the files on that artist's name; nothing else names an artist from it.
-- Keyed by the name as read, so a change of the identity rule leaves it whole.
-- Local only: no seal, no sync.
CREATE TABLE IF NOT EXISTS ai_artist_verdicts (
    name       TEXT PRIMARY KEY,
    mbid       UUID NOT NULL,
    mb_name    TEXT NOT NULL,   -- MusicBrainz's own name of it (a slice's row may differ)
    decided_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The artist layer's looser candidates of a name no MB artist bears
-- (canon.occurrence._ArtistReading._candidates: the probe variants' exact
-- hits and the trigram search), kept by the name as read under the mark of
-- the MB rows they were read from (mb_backend.MB_DATA_MARK_SQL): a dump load
-- or a slice import changes the mark and the name is read again. Derived and
-- local; a pass's end settle reads the same names every pass.
CREATE TABLE IF NOT EXISTS artist_loose_candidates (
    name      TEXT PRIMARY KEY,
    data_mark TEXT NOT NULL,
    gids      UUID[] NOT NULL
);
