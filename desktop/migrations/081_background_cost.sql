-- 081 — BACKGROUND-COST-1 (2026-11-29): the same DDL as 001_initial.sql's
-- artists, albums and tracks blocks and its index lists, for nodes that ran
-- the earlier files. Idempotent: a no-op on the schema 001 just created.
--
-- uq_mb_recording_gid: the recordings looked up by MBID (the credit-head
-- canon read all 41 M rows of a dump node on every background pass for want
-- of it; 1.2 GB, ~12 s to build on a dump node). A dump never holds one MBID
-- twice; the slices' import judged no recording's MBID under another id, so a
-- node with slices may: such a row is deleted, the lowest id kept (the slice
-- import then skips one by ON CONFLICT), before the index is built again.
-- artists.credit_head_asked: the credit-head canon's last abstention, as the
-- digest of what it was asked with.
-- latin_read_rev / alias_read_rev: the reading rule the Latin backfills last
-- read a row under, so a name with no Latin reading is read once.
-- idx_tracks_updated_at: the tracks written since a peer last had nothing new.
-- mbid_releases and the triggers on artist_mbids: an MBID let go of asks the
-- kept credit-head decisions again.

DO $$ BEGIN
    CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_recording_gid ON mb_recording(gid);
EXCEPTION WHEN unique_violation THEN
    DELETE FROM mb_recording r USING mb_recording o
     WHERE r.gid = o.gid AND r.id > o.id;
    CREATE UNIQUE INDEX uq_mb_recording_gid ON mb_recording(gid);
END $$;

ALTER TABLE artists ADD COLUMN IF NOT EXISTS credit_head_asked TEXT;
ALTER TABLE artists ADD COLUMN IF NOT EXISTS latin_read_rev SMALLINT;
ALTER TABLE artists ADD COLUMN IF NOT EXISTS alias_read_rev SMALLINT;
ALTER TABLE albums ADD COLUMN IF NOT EXISTS latin_read_rev SMALLINT;
ALTER TABLE tracks ADD COLUMN IF NOT EXISTS latin_read_rev SMALLINT;

CREATE INDEX IF NOT EXISTS idx_tracks_updated_at ON tracks(updated_at);

-- An MBID let go of (a binding withdrawn, a merge's re-key, a collab split, a
-- slice rebuild, its artist deleted) may be the one a credit head's anchor
-- was refused for — the head keeps its digest (canon.phantom, "the same
-- inputs meet the same holder"): every release moves this sequence, and the
-- credit-head digest reads its last value, so every kept decision is asked
-- again. A sequence, not a row the triggers update: no lock is taken inside
-- the releasing transaction, and a release between the canon's read and its
-- write is seen by the next read (BACKGROUND-COST-1).
CREATE SEQUENCE IF NOT EXISTS mbid_releases;

CREATE OR REPLACE FUNCTION credit_heads_ask_again() RETURNS trigger AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM released r
                WHERE NOT EXISTS (SELECT 1 FROM kept k
                                   WHERE k.mbid = r.mbid AND k.artist_id = r.artist_id)) THEN
        PERFORM nextval('mbid_releases');
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION credit_heads_ask_again_deleted() RETURNS trigger AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM released) THEN
        PERFORM nextval('mbid_releases');
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_artist_mbids_released_del ON artist_mbids;
CREATE TRIGGER trg_artist_mbids_released_del
AFTER DELETE ON artist_mbids
REFERENCING OLD TABLE AS released
FOR EACH STATEMENT EXECUTE FUNCTION credit_heads_ask_again_deleted();

DROP TRIGGER IF EXISTS trg_artist_mbids_released_upd ON artist_mbids;
CREATE TRIGGER trg_artist_mbids_released_upd
AFTER UPDATE ON artist_mbids
REFERENCING OLD TABLE AS released NEW TABLE AS kept
FOR EACH STATEMENT EXECUTE FUNCTION credit_heads_ask_again();
