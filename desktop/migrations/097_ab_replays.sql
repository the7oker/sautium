-- 097 — AB-3 (2026-12-08, B-319): the same DDL as 001_initial.sql's, for nodes
-- that ran the earlier files. Idempotent: a no-op on the schema 001 just
-- created.
--
-- A comparison by ear reads a filter's speed itself (a 'sitting' sample), plays
-- a side again on demand and keeps the silence each side was heard after. A
-- value added to an enum is not used in the transaction that adds it: the
-- CHECK below names 'listen' alone.

ALTER TYPE hqp_sample_source ADD VALUE IF NOT EXISTS 'sitting';

ALTER TABLE hqp_dsp_samples DROP CONSTRAINT IF EXISTS chk_hqp_dsp_samples_benchmark;
ALTER TABLE hqp_dsp_samples ADD CONSTRAINT chk_hqp_dsp_samples_benchmark CHECK (
    source <> 'listen'
    OR (run_id IS NULL AND dropout IS NULL AND settled IS NULL
        AND init_s IS NULL AND settle_s IS NULL AND speed_lo IS NULL AND speed_hi IS NULL));

ALTER TABLE hqp_ab_duels ADD COLUMN IF NOT EXISTS replays_first SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE hqp_ab_duels ADD COLUMN IF NOT EXISTS replays_second SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE hqp_ab_duels ADD COLUMN IF NOT EXISTS gap_first_s NUMERIC(5,2);
ALTER TABLE hqp_ab_duels ADD COLUMN IF NOT EXISTS gap_second_s NUMERIC(5,2);
