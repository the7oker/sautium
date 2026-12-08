-- 094 — SEED-MEM-1 (2026-12-08): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- The seed import's attempt, one row per bundle version: written open before
-- the bundle is read, closed at its end. A start that finds it open does not
-- run the import again (a node killed for memory in it would restart into the
-- same kill for ever): it says it, and the owner's Load again or the first
-- start under another release runs it (backend/seed_import.py).

DO $$ BEGIN
    CREATE TYPE seed_attempt_outcome AS ENUM ('complete', 'incomplete');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS seed_attempts (
    version SMALLINT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    outcome seed_attempt_outcome,
    attempts SMALLINT NOT NULL,
    release TEXT,
    memory_mib INTEGER,
    by_owner BOOLEAN NOT NULL,
    CONSTRAINT chk_seed_attempt_closed CHECK ((ended_at IS NULL) = (outcome IS NULL))
);
