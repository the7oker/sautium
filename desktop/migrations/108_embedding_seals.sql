-- 108 — ANALYSED-SET-1 (B-389, 2026-12-11; QUERY-AUDIT-1 § 3.5): each
-- bundle's seal state, kept by triggers on embedding_segments, so the rules
-- that read "held", "first-hand sealed" and "owed a seal" stop counting the
-- segments on every call. The same DDL as 001_initial.sql's
-- "Each bundle's seal state" block, whose comment says why; idempotent: a
-- no-op on the schema 001 just created.
--
-- The backfill counts every bundle once, in this file's transaction: the
-- triggers exist before it and CREATE TRIGGER holds embedding_segments
-- against writers until the commit, so no segment is written between the
-- count and the triggers. One sequential read of embedding_segments (the
-- master's copy of 2026-12-11: 510 k segments, 138 k pages, 1.1 GB; 0.86 s
-- warm on Legion, a few seconds on the Pi) and ~42 k small rows.

-- The notary's records owed a seal, by their partial indexes (001 beside
-- idx_audio_features_unstamped and idx_track_instruments_unstamped).
CREATE INDEX IF NOT EXISTS idx_audio_features_unsigned
    ON audio_features (track_id) WHERE signature IS NULL;
CREATE INDEX IF NOT EXISTS idx_track_instruments_unsigned
    ON track_instruments (track_id) WHERE signature IS NULL;

CREATE TABLE IF NOT EXISTS embedding_seals (
    embedding_id INTEGER PRIMARY KEY REFERENCES embeddings(id) ON DELETE CASCADE,
    segments INTEGER NOT NULL,
    unsigned INTEGER NOT NULL,
    stamped  INTEGER NOT NULL,
    -- a count that would go negative or past its bundle is drift: loud
    CONSTRAINT chk_embedding_seals_counts CHECK (
        unsigned >= 0 AND stamped >= 0 AND unsigned + stamped <= segments)
);

-- One recount per statement from its transition tables, never per row: a
-- seed import or a peer pull writes segments by the hundred thousand. The
-- rows are made first (a bundle's first segments; a row a delete would miss
-- is drift, and the CHECK says so), then locked in embedding_id order, so
-- two statements over overlapping bundles wait for each other and never
-- deadlock, then moved by their deltas. A bundle whose embedding is gone
-- (the cascade from embeddings) has no row to move.
CREATE OR REPLACE FUNCTION embedding_seals_shift() RETURNS trigger AS $$
DECLARE
    delta embedding_seals[];
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        DELETE FROM embedding_seals;
        RETURN NULL;
    END IF;
    IF TG_OP = 'INSERT' THEN
        delta := ARRAY(
            SELECT ROW(n.embedding_id, count(*),
                       count(*) FILTER (WHERE n.signature IS NULL),
                       count(*) FILTER (WHERE n.signature IS NOT NULL
                                          AND n.batch_root IS NOT NULL))::embedding_seals
              FROM new_rows n GROUP BY n.embedding_id);
    ELSIF TG_OP = 'DELETE' THEN
        delta := ARRAY(
            SELECT ROW(o.embedding_id, -count(*),
                       -count(*) FILTER (WHERE o.signature IS NULL),
                       -count(*) FILTER (WHERE o.signature IS NOT NULL
                                           AND o.batch_root IS NOT NULL))::embedding_seals
              FROM old_rows o GROUP BY o.embedding_id);
    ELSE
        delta := ARRAY(
            SELECT ROW(x.embedding_id, sum(x.n), sum(x.u), sum(x.s))::embedding_seals
              FROM (SELECT n.embedding_id, 1 AS n, (n.signature IS NULL)::int AS u,
                           (n.signature IS NOT NULL AND n.batch_root IS NOT NULL)::int AS s
                      FROM new_rows n
                    UNION ALL
                    SELECT o.embedding_id, -1, -(o.signature IS NULL)::int,
                           -(o.signature IS NOT NULL AND o.batch_root IS NOT NULL)::int
                      FROM old_rows o) x
             GROUP BY x.embedding_id
            HAVING sum(x.n) <> 0 OR sum(x.u) <> 0 OR sum(x.s) <> 0);
    END IF;
    IF cardinality(delta) = 0 THEN
        RETURN NULL;
    END IF;
    INSERT INTO embedding_seals (embedding_id, segments, unsigned, stamped)
    SELECT d.embedding_id, 0, 0, 0 FROM unnest(delta) d
     WHERE EXISTS (SELECT 1 FROM embeddings e WHERE e.id = d.embedding_id)
     ORDER BY d.embedding_id
    ON CONFLICT (embedding_id) DO NOTHING;
    PERFORM 1 FROM embedding_seals z
     WHERE z.embedding_id IN (SELECT d.embedding_id FROM unnest(delta) d)
     ORDER BY z.embedding_id
       FOR NO KEY UPDATE;
    UPDATE embedding_seals z
       SET segments = z.segments + d.segments,
           unsigned = z.unsigned + d.unsigned,
           stamped  = z.stamped + d.stamped
      FROM unnest(delta) d
     WHERE z.embedding_id = d.embedding_id;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_ins ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_ins
AFTER INSERT ON embedding_segments
REFERENCING NEW TABLE AS new_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_upd ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_upd
AFTER UPDATE ON embedding_segments
REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_del ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_del
AFTER DELETE ON embedding_segments
REFERENCING OLD TABLE AS old_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_trunc ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_trunc
AFTER TRUNCATE ON embedding_segments
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

INSERT INTO embedding_seals (embedding_id, segments, unsigned, stamped)
SELECT embedding_id, count(*),
       count(*) FILTER (WHERE signature IS NULL),
       count(*) FILTER (WHERE signature IS NOT NULL AND batch_root IS NOT NULL)
  FROM embedding_segments
 GROUP BY embedding_id
ON CONFLICT (embedding_id) DO NOTHING;
