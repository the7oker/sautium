-- 108 — ANALYSED-SET-1 (B-389, 2026-12-11; QUERY-AUDIT-1 § 3.5): each
-- bundle's seal state, kept by triggers on embedding_segments, so the rules
-- that read "held", "first-hand sealed" and "owed a seal" stop counting the
-- segments on every call. The same DDL as 001_initial.sql's
-- "Each bundle's seal state" block, whose comment says why; idempotent: a
-- no-op on the schema 001 just created.
--
-- The backfill (embedding_seals_recount) counts every bundle once, in this
-- file's transaction: the triggers exist before it, and CREATE TRIGGER
-- (then the recount's own lock) holds embedding_segments SHARE ROW
-- EXCLUSIVE until the commit — writers wait, readers do not — so no
-- segment is written between the count and the triggers. One sequential
-- read of embedding_segments (a library of ~42 k analysed tracks: 510 k
-- segments, 138 k pages, 1.1 GB; 0.86 s warm on an x86 desktop, a few
-- seconds on a Pi) and ~42 k small rows, analysed at once so the readers'
-- first plans have their statistics.

-- The notary's records owed a seal, by their partial indexes (001 beside
-- idx_audio_features_unstamped and idx_track_instruments_unstamped).
CREATE INDEX IF NOT EXISTS idx_audio_features_unsigned
    ON audio_features (track_id) WHERE signature IS NULL;
CREATE INDEX IF NOT EXISTS idx_track_instruments_unsigned
    ON track_instruments (track_id) WHERE signature IS NULL;

CREATE TABLE IF NOT EXISTS embedding_seals (
    -- no foreign key, on purpose: a cascade of its own would race the one
    -- through embedding_segments, in whichever order a restore re-created
    -- them, and could deadlock a notary's statement against an embedding's
    -- delete. The row goes by the statement trigger on embeddings below,
    -- which runs after every row's cascade: the delete waits at the
    -- notary's segment rows and holds none of these.
    embedding_id INTEGER PRIMARY KEY,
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
-- is drift, and the CHECK says so) — and making one waits at a row another
-- open statement moved while holding none of this table — then locked in
-- embedding_id order, so two statements over overlapping bundles wait for
-- each other rather than deadlock (a statement firing one of these
-- triggers: an upsert, a MERGE or a writing CTE fires two, each ordered on
-- its own — no writer of segments has that shape); then moved by their deltas. A row whose
-- segments all went stays at zero until its embedding goes: taken from
-- under a statement that saw it, its delta would be lost. The row couples what never waited before:
-- two transactions writing disjoint segments of one bundle (the notary's
-- unsigned, a shed's signed) now hold it until commit, and two that meet
-- in opposite orders across bundles or tables deadlock — rare, and the
-- detector ends one.
CREATE OR REPLACE FUNCTION embedding_seals_shift() RETURNS trigger AS $$
DECLARE
    delta embedding_seals[];
    drifted integer;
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
    -- a bundle whose embedding this transaction deleted has no row to move:
    -- in a cascade this trigger fires after the one on embeddings
    INSERT INTO embedding_seals (embedding_id, segments, unsigned, stamped)
    SELECT d.embedding_id, 0, 0, 0 FROM unnest(delta) d
     WHERE EXISTS (SELECT 1 FROM embeddings e WHERE e.id = d.embedding_id)
     ORDER BY d.embedding_id
    ON CONFLICT (embedding_id) DO NOTHING;
    PERFORM 1 FROM embedding_seals z
     WHERE z.embedding_id IN (SELECT d.embedding_id FROM unnest(delta) d)
     ORDER BY z.embedding_id
       FOR NO KEY UPDATE;
    SELECT min(z.embedding_id) INTO drifted
      FROM embedding_seals z JOIN unnest(delta) d ON d.embedding_id = z.embedding_id
     WHERE z.unsigned + d.unsigned < 0 OR z.stamped + d.stamped < 0
        OR z.unsigned + d.unsigned + z.stamped + d.stamped > z.segments + d.segments;
    IF drifted IS NOT NULL THEN
        RAISE EXCEPTION 'embedding_seals: the counts of bundle % would leave its segments', drifted
            USING ERRCODE = 'check_violation',
                  HINT = 'they drifted (a write with the triggers off?): SELECT embedding_seals_recount()';
    END IF;
    UPDATE embedding_seals z
       SET segments = z.segments + d.segments,
           unsigned = z.unsigned + d.unsigned,
           stamped  = z.stamped + d.stamped
      FROM unnest(delta) d
     WHERE z.embedding_id = d.embedding_id;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

-- An embedding's delete takes its row. It fires after every row's
-- foreign-key action — so after the cascade has waited at, and taken, the
-- segment rows any notary held — and before the segments' own statement
-- trigger, which then finds the embedding gone and moves nothing. No
-- writer can add a segment to an embedding under delete (the key's lock).
CREATE OR REPLACE FUNCTION embedding_seals_drop() RETURNS trigger AS $$
BEGIN
    DELETE FROM embedding_seals z USING old_rows o WHERE z.embedding_id = o.id;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_embeddings_seals_del ON embeddings;
CREATE TRIGGER trg_embeddings_seals_del
AFTER DELETE ON embeddings
REFERENCING OLD TABLE AS old_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_drop();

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

-- The one recount: the delta's backfill, and the repair after anything
-- that wrote segments with the triggers off (session_replication_role =
-- replica, ALTER TABLE … DISABLE TRIGGER — a hand backfill's speed-up):
-- such a write moves no count, and only this puts them right. Writers and
-- another recount wait for it (SHARE ROW EXCLUSIVE), readers do not.
CREATE OR REPLACE FUNCTION embedding_seals_recount() RETURNS void AS $$
BEGIN
    -- a snapshot older than the lock would miss what committed while it waited
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'embedding_seals_recount() counts under READ COMMITTED only, not %',
            current_setting('transaction_isolation');
    END IF;
    LOCK TABLE embedding_segments IN SHARE ROW EXCLUSIVE MODE;
    DELETE FROM embedding_seals;
    INSERT INTO embedding_seals (embedding_id, segments, unsigned, stamped)
    SELECT es.embedding_id, count(*),
           count(*) FILTER (WHERE es.signature IS NULL),
           count(*) FILTER (WHERE es.signature IS NOT NULL AND es.batch_root IS NOT NULL)
      FROM embedding_segments es
      JOIN embeddings e ON e.id = es.embedding_id   -- orphans a replica-mode delete left get no row
     GROUP BY es.embedding_id;
END $$ LANGUAGE plpgsql;

-- The notary's wake reads the bundles owing a seal, and none of the rest.
CREATE INDEX IF NOT EXISTS idx_embedding_seals_unsigned
    ON embedding_seals (embedding_id) WHERE unsigned > 0;

SELECT embedding_seals_recount();
ANALYZE embedding_seals;
