-- 082 — NODE-FIXES-2 (2026-12-01): the same DDL as 001_initial.sql's "Sync
-- refusals" block and its mbws_kind type, for nodes that ran the earlier
-- files. Idempotent: a no-op on the schema 001 just created.
--
-- sync_refusals: a record the import gate refused, by its track, its kind and
-- the digest of its seals — the planner asks no peer for it again until its
-- seals or the gate change (B-212: a node pulled the same ~36 off-the-grid
-- segment bundles from the master at every walk, ~2.5 min, and dropped each).
-- mbws_kind 'genre_list': MusicBrainz's genre vocabulary queued for the
-- consumer of its pace, asked again after a pause or a failure (B-217).

ALTER TYPE mbws_kind ADD VALUE IF NOT EXISTS 'genre_list';

DO $$ BEGIN
    CREATE TYPE sync_record_kind AS ENUM ('segments', 'audio_features', 'instruments');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS sync_refusals (
    track_id    UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    kind        sync_record_kind NOT NULL,
    seal_digest CHAR(32) NOT NULL,
    gate_rev    SMALLINT NOT NULL,
    reason      TEXT NOT NULL,
    refused_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (track_id, kind, seal_digest)
);
