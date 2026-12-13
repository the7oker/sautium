-- 113 — LYRICS-VEC-1 (2026-12-12, B-401): the same DDL as 001_initial.sql's
-- lyrics_embeddings, lyrics_precision and terms_accepted, for nodes that ran
-- the earlier files. Idempotent: a no-op on the schema 001 just created.
--
-- A lyric vector becomes a sealed per-track record that travels without its
-- text: halfvec(1024), the chunk count, the text's source and hash, the text
-- rule, the precision, the terms version and the seal. Every row a node holds
-- now is its own (first-hand): their chunk counts and the text rule (1,
-- the one there has been) are set here; their text's source and hash are the data step's
-- (db_migrate `lyrics_text_hashes_v1`, from the text the step would choose),
-- for they need prepare_lyrics_text. chunk_text goes: never read, and never
-- to travel.

DO $$ BEGIN
    CREATE TYPE lyrics_precision AS ENUM ('fp32', 'bf16', 'fp16');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS terms_accepted (
    version SMALLINT PRIMARY KEY CHECK (version > 0),
    text_sha256 CHAR(64) NOT NULL CHECK (text_sha256 ~ '^[0-9a-f]{64}$'),
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The column's type changes once: the HNSW index goes with it and is built
-- again below over halfvec (4 s over a 26k-chunk copy on a desktop, measured
-- 2026-12-12)
DO $$ BEGIN
    IF (SELECT format_type(atttypid, atttypmod) FROM pg_attribute
         WHERE attrelid = 'lyrics_embeddings'::regclass AND attname = 'vector') = 'vector(1024)' THEN
        DROP INDEX IF EXISTS idx_lyrics_embeddings_vector;
        ALTER TABLE lyrics_embeddings
            ALTER COLUMN vector TYPE halfvec(1024) USING vector::halfvec(1024);
    END IF;
END $$;

ALTER TABLE lyrics_embeddings
    ADD COLUMN IF NOT EXISTS chunks SMALLINT,
    ADD COLUMN IF NOT EXISTS text_source VARCHAR(50),
    ADD COLUMN IF NOT EXISTS text_sha256 CHAR(64),
    ADD COLUMN IF NOT EXISTS text_rule SMALLINT NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS precision lyrics_precision,
    ADD COLUMN IF NOT EXISTS terms_version SMALLINT,
    ADD COLUMN IF NOT EXISTS imported BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS author_pubkey CHAR(64),
    ADD COLUMN IF NOT EXISTS signature CHAR(128),
    ADD COLUMN IF NOT EXISTS batch_root CHAR(64) REFERENCES signing_batches(batch_root),
    ADD COLUMN IF NOT EXISTS merkle_proof JSONB,
    DROP COLUMN IF EXISTS chunk_text;

UPDATE lyrics_embeddings le SET chunks = c.n
  FROM (SELECT track_id, model_id, count(*) AS n FROM lyrics_embeddings
         GROUP BY track_id, model_id) c
 WHERE le.chunks IS NULL AND c.track_id = le.track_id AND c.model_id = le.model_id;
ALTER TABLE lyrics_embeddings ALTER COLUMN chunks SET NOT NULL,
                              ALTER COLUMN text_rule DROP DEFAULT;

DO $$ BEGIN
    ALTER TABLE lyrics_embeddings ADD CONSTRAINT chk_le_chunk
        CHECK (chunk_index >= 0 AND chunk_index < chunks);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    ALTER TABLE lyrics_embeddings ADD CONSTRAINT chk_le_text_sha256
        CHECK (text_sha256 ~ '^[0-9a-f]{64}$');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    ALTER TABLE lyrics_embeddings ADD CONSTRAINT chk_le_imported
        CHECK (NOT imported OR (text_sha256 IS NOT NULL AND terms_version IS NOT NULL));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE INDEX IF NOT EXISTS idx_lyrics_embeddings_vector ON lyrics_embeddings
    USING hnsw (vector halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);
CREATE INDEX IF NOT EXISTS idx_lyrics_embeddings_unstamped
    ON lyrics_embeddings (id) INCLUDE (signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE INDEX IF NOT EXISTS idx_lyrics_embeddings_unsigned
    ON lyrics_embeddings (track_id) WHERE signature IS NULL AND NOT imported;

CREATE OR REPLACE FUNCTION seal_guard_lyrics_embeddings() RETURNS trigger AS $$
BEGIN
    -- the track uuid is in the payload: a canon rename or merge sheds it too
    IF (NEW.vector IS DISTINCT FROM OLD.vector
        OR NEW.track_id IS DISTINCT FROM OLD.track_id
        OR NEW.model_id IS DISTINCT FROM OLD.model_id
        OR NEW.chunk_index IS DISTINCT FROM OLD.chunk_index
        OR NEW.chunks IS DISTINCT FROM OLD.chunks
        OR NEW.text_sha256 IS DISTINCT FROM OLD.text_sha256
        OR NEW.text_rule IS DISTINCT FROM OLD.text_rule
        OR NEW.precision IS DISTINCT FROM OLD.precision
        OR NEW.terms_version IS DISTINCT FROM OLD.terms_version)
       AND NEW.signature IS NOT DISTINCT FROM OLD.signature THEN
        NEW.author_pubkey := NULL;
        NEW.signature     := NULL;
        NEW.batch_root    := NULL;
        NEW.merkle_proof  := NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_lyrics_embeddings_seal_guard ON lyrics_embeddings;
CREATE TRIGGER trg_lyrics_embeddings_seal_guard
BEFORE UPDATE ON lyrics_embeddings
FOR EACH ROW EXECUTE FUNCTION seal_guard_lyrics_embeddings();
