-- 091 — AI-CANON-2 (2026-12-06): the same DDL as 001_initial.sql's blocks,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.

-- A residue name of a node fed by slices waits for MusicBrainz's answers
-- about its candidates (canon.ai_canon._answered_candidates)
ALTER TYPE mbws_subject ADD VALUE IF NOT EXISTS 'ai_canon';

-- The AI canon's confidence in a pick, and what became of a name it did not
-- decide (ai_artist_abstentions)
DO $$ BEGIN
    CREATE TYPE ai_conf AS ENUM ('high', 'med', 'low');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE ai_abstention AS ENUM ('skip', 'unsure', 'guard', 'binding');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The AI canon's memo of the names it did not decide (AI-CANON-2,
-- 2026-12-06): a name of its residue (keyed as ai_artist_verdicts is) the
-- model SKIPped, picked an artist the name guard refused, or picked at a
-- confidence the run did not apply (`unsure`: the artist in `mbid`, `conf`
-- its level — a run including names it was not sure of applies med), or
-- picked an artist other than the one the row is already linked to by
-- another source (`binding`: held for the owner's eye, never applied while
-- the two disagree). The
-- name is asked again only when `digest` — what the model would be shown of
-- it, under the mark of the MB rows — changes (canon.ai_canon._digest).
-- Derived and local: no seal, no sync; a verdict on the name removes its row.
CREATE TABLE IF NOT EXISTS ai_artist_abstentions (
    name     TEXT PRIMARY KEY,
    digest   TEXT NOT NULL,
    kind     ai_abstention NOT NULL,
    conf     ai_conf NOT NULL,
    mbid     UUID,                 -- the pick of a guarded or unsure answer
    proposal TEXT,                 -- the name the model proposed (no candidate), as it wrote it
    why      TEXT NOT NULL DEFAULT '',
    asked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A name the AI canon proposed on a node fed by slices counts as one
-- MusicBrainz artist only once that name's own slice is here (a closed
-- world: every artist of the name): until then the name's slice is asked
-- (desktop/p2p/mb_slice_queries.pending_slice_names) and the residue artist
-- that proposed it waits; the slice's arrival wakes its run
-- (canon.ai_canon.wake_slices). Local, no seal, no sync.
CREATE TABLE IF NOT EXISTS ai_slice_asks (
    name_key  TEXT NOT NULL,      -- the slice's key (mb_slice_queries.name_key)
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    asked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name_key, artist_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_slice_asks_artist ON ai_slice_asks(artist_id);

-- The AI canon's candidates held by an alias's sort name (canon/ai_canon._SORT_SQL).
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_sortname_lower ON mb_artist_alias(lower(sort_name));
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_sortname_unaccent ON mb_artist_alias(f_unaccent(sort_name));
