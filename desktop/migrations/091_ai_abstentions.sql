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
    CREATE TYPE ai_abstention AS ENUM ('skip', 'unsure', 'guard');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The AI canon's memo of the names it did not decide (AI-CANON-2,
-- 2026-12-06): a name of its residue (keyed as ai_artist_verdicts is) the
-- model SKIPped, picked an artist the name guard refused, or picked at a
-- confidence the run did not apply (`unsure`: the artist in `mbid`, `conf`
-- its level — a run including names it was not sure of applies med). The
-- name is asked again only when `digest` — what the model would be shown of
-- it, under the mark of the MB rows — changes (canon.ai_canon._digest).
-- Derived and local: no seal, no sync; a verdict on the name removes its row.
CREATE TABLE IF NOT EXISTS ai_artist_abstentions (
    name     TEXT PRIMARY KEY,
    digest   TEXT NOT NULL,
    kind     ai_abstention NOT NULL,
    conf     ai_conf NOT NULL,
    mbid     UUID,                 -- the pick of a guarded or unsure answer
    proposed BOOLEAN NOT NULL DEFAULT FALSE,   -- the model proposed the name, no candidate
    why      TEXT NOT NULL DEFAULT '',
    asked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The AI canon's candidates held by an alias's sort name (canon/ai_canon._SORT_SQL).
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_sortname_lower ON mb_artist_alias(lower(sort_name));
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_sortname_unaccent ON mb_artist_alias(f_unaccent(sort_name));
