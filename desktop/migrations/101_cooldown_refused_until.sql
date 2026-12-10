-- 101 — LASTFM-LEDGER-1 (2026-12-10, B-341): the same DDL as 001_initial.sql's
-- external_api_cooldown block, for nodes that ran the earlier files.
-- Idempotent: a no-op on the schema 001 just created.
--
-- An attempt that never reached Last.fm now arms its cooldown (30 minutes,
-- no strike), and that window is no instruction of Last.fm's: the person's
-- scrobbles and now-playing wait for a refusal alone. A refusal's deadline
-- gets a column of its own, beside the window an outage may stretch.

-- The last refusal's own deadline (LASTFM-LEDGER-1, 2026-12-10): an outage's
-- window may outlast it or end before it, and what heeds only the source's
-- word — Last.fm's scrobbles and now-playing (api_cooldown.refusing) — waits
-- for this one alone. Null until a refusal since the last success.
ALTER TABLE external_api_cooldown ADD COLUMN IF NOT EXISTS refused_until TIMESTAMP WITH TIME ZONE;

-- Before this file every arm was a refusal's (or, for MusicBrainz, counted as
-- one): a row standing now holds its window as the refusal's. Only a row with
-- no refusal recorded yet, so the file runs again as a no-op.
UPDATE external_api_cooldown SET refused_until = cooldown_until
 WHERE refused_until IS NULL AND strikes > 0;
