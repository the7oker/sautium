-- 089 — DATA-RACES-1 (2026-12-05, B-146): the same DDL as 001_initial.sql's
-- block, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created.
--
-- The canon's word that a track's uuid became another's, kept in the
-- rewrite's own transaction: a streamed listen is written on the track its
-- uuid is now, and the stored queue is re-pointed at the backend's start,
-- which drops every row that re-point read (playback.manager.
-- repoint_stored_queue). No data: the map begins with the next rewrite.
CREATE TABLE IF NOT EXISTS track_rewrites (
    old_id UUID PRIMARY KEY,
    new_id UUID NOT NULL,
    rewritten_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
