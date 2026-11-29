-- 081 — BACKGROUND-COST-1 (2026-11-29): the same DDL as 001_initial.sql's
-- artists, albums and tracks blocks and its index lists, for nodes that ran
-- the earlier files. Idempotent: a no-op on the schema 001 just created.
--
-- uq_mb_recording_gid: the recordings looked up by MBID (the credit-head
-- canon read all 41 M rows of a dump node on every background pass for want
-- of it; 1.2 GB, ~11 s to build on a dump node). Empty on a node without
-- MusicBrainz data.
-- artists.credit_head_asked: the credit-head canon's last abstention, as the
-- digest of what it was asked with.
-- latin_read_rev / alias_read_rev: the reading rule the Latin backfills last
-- read a row under, so a name with no Latin reading is read once.
-- idx_tracks_created_at: the tracks minted since a peer last had nothing new.

CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_recording_gid ON mb_recording(gid);

ALTER TABLE artists ADD COLUMN IF NOT EXISTS credit_head_asked TEXT;
ALTER TABLE artists ADD COLUMN IF NOT EXISTS latin_read_rev SMALLINT;
ALTER TABLE artists ADD COLUMN IF NOT EXISTS alias_read_rev SMALLINT;
ALTER TABLE albums ADD COLUMN IF NOT EXISTS latin_read_rev SMALLINT;
ALTER TABLE tracks ADD COLUMN IF NOT EXISTS latin_read_rev SMALLINT;

CREATE INDEX IF NOT EXISTS idx_tracks_created_at ON tracks(created_at);
