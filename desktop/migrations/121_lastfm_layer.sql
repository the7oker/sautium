-- 121 — LASTFM-WORKER-2 (2026-12-16): the same DDL as 001_initial.sql's
-- blocks, for nodes that ran the earlier files, and the values the rows stored
-- before it lack. Idempotent: a no-op on the schema 001 just created, and each
-- fill touches only the rows it has not filled.

-- How long each of Last.fm's answers may be kept (the Worker's expires_at),
-- and when a person last opened the page (lastfm_layer, the layer's cap)
ALTER TABLE artist_bios ADD COLUMN IF NOT EXISTS info_expires_at TIMESTAMPTZ;
ALTER TABLE artist_bios ADD COLUMN IF NOT EXISTS tags_expires_at TIMESTAMPTZ;
ALTER TABLE artist_bios ADD COLUMN IF NOT EXISTS similar_expires_at TIMESTAMPTZ;
ALTER TABLE artist_bios ADD COLUMN IF NOT EXISTS opened_at TIMESTAMPTZ;
ALTER TABLE genre_descriptions ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;
ALTER TABLE genre_descriptions ADD COLUMN IF NOT EXISTS opened_at TIMESTAMPTZ;

-- An answer stored before the Worker said how long it lives: 30 days from
-- when it was stored (the Worker's longest), so most are due at once — the
-- top set's three calls an artist, once; the rest when a page opens them.
-- One rewrite a row, its updated_at (when the answer was stored, the cap's
-- order among the rest) left as it was
ALTER TABLE artist_bios DISABLE TRIGGER trg_artist_bios_updated_at;
UPDATE artist_bios ab
   SET info_expires_at = ab.updated_at + INTERVAL '30 days',
       tags_expires_at = (SELECT max(t.updated_at) + INTERVAL '30 days' FROM artist_tags t
                           WHERE t.artist_id = ab.artist_id AND t.source = 'lastfm'),
       similar_expires_at = (SELECT a.last_similar_sync + INTERVAL '30 days' FROM artists a
                              WHERE a.id = ab.artist_id)
 WHERE ab.source = 'lastfm' AND ab.info_expires_at IS NULL;
ALTER TABLE artist_bios ENABLE TRIGGER trg_artist_bios_updated_at;
ALTER TABLE genre_descriptions DISABLE TRIGGER trg_genre_descriptions_updated_at;
UPDATE genre_descriptions SET expires_at = updated_at + INTERVAL '30 days'
 WHERE source = 'lastfm' AND expires_at IS NULL;
ALTER TABLE genre_descriptions ENABLE TRIGGER trg_genre_descriptions_updated_at;

-- The digest of the text a bio's or a genre's vectors were made from. Not
-- filled here: rewriting every vector row re-inserts it into the HNSW index
-- (a minute on the reference rig, several on a Pi, before the node serves).
-- A NULL digest reads as the text stored now (enrichment_embeddings.
-- bio_pending_sql), and whatever replaces or removes that text pins it first
-- (enrichment_embeddings.pin_bio_digests, pin_genre_digests)
ALTER TABLE artist_bio_embeddings ADD COLUMN IF NOT EXISTS text_md5 UUID;
ALTER TABLE genre_desc_embeddings ADD COLUMN IF NOT EXISTS text_md5 UUID;

-- A chunk's text is Last.fm's, kept beside its vector and read by nothing:
-- the vectors stay, their text goes (the owner's yes on this slice's numbers)
ALTER TABLE artist_bio_embeddings DROP COLUMN IF EXISTS chunk_text;
ALTER TABLE genre_desc_embeddings DROP COLUMN IF EXISTS chunk_text;

-- A track's text that carried its artist's Last.fm tags: derived from
-- Last.fm. NULL: made before the mark, read as derived by 9.3's step
-- (lastfm_layer.forget_all) — no row is rewritten for it, for the reason
-- above
ALTER TABLE text_embeddings ADD COLUMN IF NOT EXISTS lastfm_tags BOOLEAN;
