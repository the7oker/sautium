-- 089 — LB-USER-1 (2026-12-05, B-79): the same DDL as 001_initial.sql's, for
-- nodes that ran the earlier files. Idempotent: a no-op on the schema 001 just
-- created.
--
-- The person's ListenBrainz account: their history imported (a third listen
-- source, the import's cursor, the waiting room's source and recording MBID)
-- and Sautium's listens submitted (the outbox). A value added to an enum is
-- not used in the transaction that adds it: nothing below names
-- 'listenbrainz'.

ALTER TYPE listen_source ADD VALUE IF NOT EXISTS 'listenbrainz';

DO $$ BEGIN
    CREATE TYPE listenbrainz_export_state AS ENUM ('waiting', 'in_progress', 'completed', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

ALTER TABLE pending_scrobbles ADD COLUMN IF NOT EXISTS source listen_source NOT NULL DEFAULT 'lastfm';
ALTER TABLE pending_scrobbles ADD COLUMN IF NOT EXISTS recording_mbid UUID;

CREATE TABLE IF NOT EXISTS listenbrainz_import (
    username       TEXT PRIMARY KEY,
    watermark_at   TIMESTAMPTZ,
    export_id      BIGINT,
    export_state   listenbrainz_export_state,
    export_top_at  TIMESTAMPTZ,
    export_asked   INTEGER NOT NULL DEFAULT 0,
    walk_top_at    TIMESTAMPTZ,
    walk_cursor_at TIMESTAMPTZ,
    walk_fetched   INTEGER NOT NULL DEFAULT 0,
    last_sync_at   TIMESTAMPTZ,
    last_error     TEXT,
    reading_since  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS listenbrainz_outbox (
    listened_at    TIMESTAMPTZ PRIMARY KEY,
    artist         TEXT NOT NULL,
    title          TEXT NOT NULL,
    release        TEXT,
    recording_mbid UUID,
    release_mbid   UUID,
    artist_mbids   UUID[] NOT NULL DEFAULT '{}',
    duration_ms    INTEGER CHECK (duration_ms > 0),
    queued_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The imported listens' index, for both imports (every reader says
-- source <> 'sautium', or names one import)
DROP INDEX IF EXISTS idx_listening_history_imported;
CREATE INDEX IF NOT EXISTS idx_listening_imported ON listening_history(source, started_at) WHERE source <> 'sautium';
