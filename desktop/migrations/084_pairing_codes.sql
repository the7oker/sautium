-- 084 — SEC-LOWS-1 (2026-12-01): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- pairing_codes: the pairing codes this node minted, by digest — a wrong code
-- among them is the owner's older link, not a guess (device_auth.issue_pin).
-- Kept across a restart: in the process alone, a restart forgot them (B-161).

CREATE TABLE IF NOT EXISTS pairing_codes (
    digest BYTEA PRIMARY KEY,
    seq BIGINT GENERATED ALWAYS AS IDENTITY,
    minted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
