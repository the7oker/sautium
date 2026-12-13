-- 114 — UPDATE-STAGES-1 (2026-12-12, B-412): the same DDL as 001_initial.sql's
-- host_update_stage and host_requests' update columns, for nodes that ran the
-- earlier files. Idempotent: a no-op on the schema 001 just created.
--
-- The host agent says an update's stage as it enters it, and with its answer
-- what it measured of the update (the database's copy, the rest of the time
-- the node was away): the page says the stage, and the expected length from
-- this database's size and those times — before the update, and while the
-- node is away.
DO $$ BEGIN
    CREATE TYPE host_update_stage AS ENUM ('verify', 'download', 'build', 'stop');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

ALTER TABLE host_requests ADD COLUMN IF NOT EXISTS stage host_update_stage;
ALTER TABLE host_requests ADD COLUMN IF NOT EXISTS stage_at TIMESTAMPTZ;
ALTER TABLE host_requests ADD COLUMN IF NOT EXISTS stage_bytes BIGINT CHECK (stage_bytes > 0);
ALTER TABLE host_requests ADD COLUMN IF NOT EXISTS copied_bytes BIGINT CHECK (copied_bytes >= 0);
ALTER TABLE host_requests ADD COLUMN IF NOT EXISTS copy_seconds REAL CHECK (copy_seconds >= 0);
ALTER TABLE host_requests ADD COLUMN IF NOT EXISTS restart_seconds REAL CHECK (restart_seconds >= 0);
