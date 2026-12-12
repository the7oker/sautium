-- 112 — KIN-IDLE-1 (2026-12-12, B-419): artist_kin_seeds as 001_initial.sql
-- holds it, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created.
--
-- A seed's mark per part of its rows — the library list, the outward list,
-- the links, the sittings — each the digest of that part's own inputs, in
-- place of the two marks that moved with any input of any part (every MBID
-- the phantom canon bound computed every library list again). The new marks
-- are empty: the first round computes every part once.

ALTER TABLE artist_kin_seeds ADD COLUMN IF NOT EXISTS library_mark BYTEA;
ALTER TABLE artist_kin_seeds ADD COLUMN IF NOT EXISTS outward_mark BYTEA;
ALTER TABLE artist_kin_seeds ADD COLUMN IF NOT EXISTS links_mark BYTEA;
ALTER TABLE artist_kin_seeds ADD COLUMN IF NOT EXISTS sittings_mark BYTEA;
ALTER TABLE artist_kin_seeds DROP COLUMN IF EXISTS scored_mark;
ALTER TABLE artist_kin_seeds DROP COLUMN IF EXISTS edges_mark;
