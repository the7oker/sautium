-- 128 — SYNC-SEAL-2 (2026-12-21, B-466): the seal guards of the segments and
-- the lyric vectors compare a vector's stored bytes, the form its seal's hash
-- reads, not its floats: pgvector's equality holds -0 = +0, so an UPDATE that
-- changed a zero's sign kept a seal over bytes it no longer covered. The same
-- functions as 001_initial.sql's, for nodes that ran the earlier files (113
-- among them, which a fresh node runs after 001 too). Idempotent: a no-op on
-- the schema 001 just created. No stored seal changes: no writer updates a
-- stored vector in place (a grid and a lyric set are written whole, by DELETE
-- and INSERT).

CREATE OR REPLACE FUNCTION seal_guard_embedding_segments() RETURNS trigger AS $$
BEGIN
    IF (vector_send(NEW.vector) IS DISTINCT FROM vector_send(OLD.vector)
        OR NEW.segment_index IS DISTINCT FROM OLD.segment_index)
       AND NEW.signature IS NOT DISTINCT FROM OLD.signature THEN
        NEW.author_pubkey := NULL;
        NEW.signature     := NULL;
        NEW.batch_root    := NULL;
        NEW.merkle_proof  := NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION seal_guard_lyrics_embeddings() RETURNS trigger AS $$
BEGIN
    -- the track uuid is in the payload: a canon rename or merge sheds it too;
    -- the vector counts as its bytes (seal_guard_embedding_segments)
    IF (halfvec_send(NEW.vector) IS DISTINCT FROM halfvec_send(OLD.vector)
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
