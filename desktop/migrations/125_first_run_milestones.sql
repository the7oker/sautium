-- 125 — FIRST-RUN-MILESTONES-1 (2026-12-20, B-512): a new node's first steps
-- reach the support desk — the first music folder added, the first scan
-- finished, the first track played, each once in the node's life
-- (diag_events.reached). The same DDL as 001_initial.sql's block, for nodes
-- that ran the earlier files. Idempotent: a no-op on the schema 001 just
-- created. What such a node already did is marked with no event by
-- db_migrate's first_run_milestones_v1, after this file.

DO $$ BEGIN
    CREATE TYPE first_run_milestone AS ENUM ('folder_added', 'scan_done', 'first_play');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS first_run_milestones (
    milestone first_run_milestone PRIMARY KEY,
    reached_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
