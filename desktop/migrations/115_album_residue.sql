-- 115 — CANON-BIND-2 (2026-12-13): the same DDL as 001_initial.sql's blocks,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.

-- An owned album of a node fed by slices waits for MusicBrainz's answers
-- about the residue tier's pick (canon.content._residue_confirmed)
ALTER TYPE mbws_subject ADD VALUE IF NOT EXISTS 'album_residue';

-- Why the album residue tier left an owned album unbound (album_residue_asked)
DO $$ BEGIN
    CREATE TYPE album_residue_reason AS ENUM ('no_candidate', 'no_fit', 'weak_content', 'titled_group',
                                              'comp_partial', 'near_tie', 'unconfirmed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The album residue tier's abstentions (canon.content.distill_album_residue):
-- the reason, the group it would have taken and its rival, asked again only
-- when `digest` changes. Derived and local: no seal, no sync.
CREATE TABLE IF NOT EXISTS album_residue_asked (
    album_id    UUID PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    digest      TEXT NOT NULL,
    reason      album_residue_reason NOT NULL,
    best_group  UUID,
    rival_group UUID,
    asked_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
