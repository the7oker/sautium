-- 123 — AI-CANON-UNSURE-1 (2026-12-19, B-486): the AI canon's picks it was
-- not sure of, applied or refused by the owner one by one on the AI screen's
-- "Not sure" list. The same DDL as 001_initial.sql's blocks, for nodes that
-- ran the earlier files. Idempotent: a no-op on the schema 001 just created.

-- A pick the owner said a name is not, named again
ALTER TYPE ai_abstention ADD VALUE IF NOT EXISTS 'refused';

-- Who decided an AI canon verdict
DO $$ BEGIN
    CREATE TYPE ai_decider AS ENUM ('model', 'owner');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

ALTER TABLE ai_artist_verdicts ADD COLUMN IF NOT EXISTS decided_by ai_decider NOT NULL DEFAULT 'model';

-- The owner applied the pick: waiting, it lands at the run MusicBrainz's
-- answers wake; landed, the row stays as what he applied
ALTER TABLE ai_artist_abstentions ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;
ALTER TABLE ai_album_abstentions ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;

-- The picks the owner said a residue name is not
CREATE TABLE IF NOT EXISTS ai_artist_refusals (
    name       TEXT NOT NULL,
    mbid       UUID NOT NULL,
    refused_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- the asked_at of the memo row it took off the list: its Undo puts back
    -- that row alone, never one a run wrote since
    turned     TIMESTAMPTZ,
    PRIMARY KEY (name, mbid)
);

-- The groups the owner said an album is not
CREATE TABLE IF NOT EXISTS ai_album_refusals (
    album_id   UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    mbid       UUID NOT NULL,
    refused_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    turned     TIMESTAMPTZ,   -- as ai_artist_refusals.turned
    PRIMARY KEY (album_id, mbid)
);
