-- 117 — TERMS-1 (2026-12-13): the same DDL as 001_initial.sql's block, for
-- nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.

-- The records this node does not serve, by track and kind (since
-- 2026-12-13, TERMS-1): the maintainer's answer to a rightholder's letter
-- (TERMS.md clause 8), written by hand on his own nodes (`python -m
-- withhold`). Every serve path of the kind leaves the track out — the
-- walk's pull and inventory, the holdings filter, the carry's push, the
-- seed and the share file, which all read the pull handlers
-- (desktop/p2p/sync_queries.py WITHHELD). Nothing is deleted: the records
-- stay, signed and searchable here, and a removed row serves them again.
-- Local, never synced.
DO $$ BEGIN
    CREATE TYPE withheld_kind AS ENUM ('lyrics_vector', 'segments', 'audio_features', 'instruments');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS withheld_records (
    track_id    UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    kind        withheld_kind NOT NULL,
    -- the maintainer's own words: the letter it answers, its date
    note        TEXT,
    withheld_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (track_id, kind)
);
