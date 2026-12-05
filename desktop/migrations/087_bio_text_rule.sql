-- 087 — P2-CODE-1 (2026-12-05, B-27): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- The rule of the text a bio's chunk was made from
-- (enrichment_embeddings.BIO_TEXT_RULE). Every chunk a node held before is of
-- rule 1, Last.fm's answer whole with its link and licence; the background
-- pass embeds those bios again without them (rule 2), the old chunks searched
-- until the new ones are written. A node with no model keeps them as they are.
ALTER TABLE artist_bio_embeddings ADD COLUMN IF NOT EXISTS text_rule SMALLINT;
UPDATE artist_bio_embeddings SET text_rule = 1 WHERE text_rule IS NULL;
ALTER TABLE artist_bio_embeddings ALTER COLUMN text_rule SET NOT NULL;
