-- 088 — P2-CODE-1 (2026-12-05, B-27): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- The rule of the text a bio's chunk was made from
-- (enrichment_embeddings.BIO_TEXT_RULE). Every chunk a node held before is of
-- rule 1, Last.fm's answer whole with its link and licence; the background
-- pass embeds those bios again without them (rule 2), the old chunks searched
-- until the new ones are written. A node with no model keeps them as they are.
-- A constant default is stored in the catalogue, not written into each row: the
-- table (an HNSW index, an updated_at trigger) is not rewritten at the start.
ALTER TABLE artist_bio_embeddings ADD COLUMN IF NOT EXISTS text_rule SMALLINT NOT NULL DEFAULT 1;
ALTER TABLE artist_bio_embeddings ALTER COLUMN text_rule DROP DEFAULT;

-- A Last.fm row may hold its page and counts with no text: an artist Last.fm
-- knows and has no bio for (lastfm.bio_text). 001 has allowed that since
-- 2026-03-24 with no delta of its own, so a database made before keeps the
-- narrower check, which the store of such an answer and the data step
-- lastfm_bio_stubs_v1 would break. Widened here; the same check either way.
ALTER TABLE artist_bios DROP CONSTRAINT IF EXISTS chk_has_bio;
ALTER TABLE artist_bios ADD CONSTRAINT chk_has_bio
    CHECK (summary IS NOT NULL OR content IS NOT NULL OR listeners IS NOT NULL OR playcount IS NOT NULL);
