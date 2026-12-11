-- 106 — DB-MAINT-1 (2026-12-11; QUERY-AUDIT-1 § 4–§ 6): autovacuum per
-- table for the product tables whose rows churn — the same statements as
-- 001_initial.sql's "Autovacuum per table" block — and a REINDEX of the
-- character(n) btree indexes built before PostgreSQL rescinded bpchar
-- deduplication. Idempotent: a no-op on the schema 001 just created.

-- Autovacuum per table. PostgreSQL's defaults vacuum a table once a fifth of
-- its rows is dead (analyze: a tenth): on the master's copy (2026-12-11)
-- that was 671 k–794 k dead rows for the three multi-million tables, seven
-- to twelve times the churn they took between the crash of 2026-11-29 and
-- the copy (65 k–102 k inserted, updated or deleted rows; 0.3.5 → 0.3.8's
-- migrations among them). A crash recovery starts
-- that count again from zero, and the master is cut hard often (B-361), so
-- they were never vacuumed: 23–46 % of their pages all-visible, and one
-- VACUUM made the reads that lean on visibility 15–61 % faster.
-- - the three multi-million tables: 1 % (analyze ½ %), ~35 k–40 k rows on
--   the master — one to three vacuums over that churn; insert-driven too,
--   since phantom tracklists arrive as inserts and their pages stay
--   not-all-visible until a vacuum;
-- - the mid-sized and small ones: 5 % (analyze 2 %), 2 k–25 k rows; each
--   vacuums in seconds, media_files (128 k updates over 43 k rows) most
--   often;
-- - embedding_segments: 10 % (analyze 5 %), ~51 k rows — its HNSW index
--   makes it the dearest vacuum (93 of the copy's 140 s) and its
--   similarity reads go to the heap whatever the visibility map says.
ALTER TABLE track_artists SET (autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_insert_scale_factor = 0.01, autovacuum_analyze_scale_factor = 0.005);
ALTER TABLE tracks SET (autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_insert_scale_factor = 0.01, autovacuum_analyze_scale_factor = 0.005);
ALTER TABLE album_tracks SET (autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_insert_scale_factor = 0.01, autovacuum_analyze_scale_factor = 0.005);
ALTER TABLE albums SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE album_genres SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE media_files SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE embeddings SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE listening_history SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE embedding_segments SET (autovacuum_vacuum_scale_factor = 0.1,
    autovacuum_vacuum_insert_scale_factor = 0.1, autovacuum_analyze_scale_factor = 0.05);

-- PostgreSQL's 2026 minors rescinded btree deduplication for bpchar: an index
-- with a character(n) key built under an earlier minor still says in its
-- metapage that deduplication is safe, and amcheck flags it (QUERY-AUDIT-1
-- § 5: the eleven below on the master's copy, on 18.7). The fixed-width hex
-- values they hold have one image each, so no answer was wrong; a rebuild
-- under the running minor writes the metapage PostgreSQL asks for. Every
-- btree index with a character(n) key and no INCLUDE columns: the twelfth,
-- sync_refusals_pkey (082, 2026-12-01), passed on the copy because it was
-- built after the minor there, and a node that built it before has it
-- flagged too. 8 kB each on the copy, signing_batches_pkey 56 kB:
-- milliseconds, under a lock that holds each table's writes until this file
-- commits. One built on a fresh node has the right metapage already, and
-- its rebuild costs as little.
REINDEX INDEX signing_batches_pkey;
REINDEX INDEX sync_refusals_pkey;
REINDEX INDEX idx_slice_index_author;
REINDEX INDEX idx_slice_index_relay;
REINDEX INDEX idx_slice_index_payload;
REINDEX INDEX uq_slice_evidence_event;
REINDEX INDEX idx_slice_evidence_author;
REINDEX INDEX idx_slice_evidence_relay;
REINDEX INDEX slice_tally_pkey;
REINDEX INDEX slice_penalties_pkey;
REINDEX INDEX slice_clashes_pkey;
REINDEX INDEX slice_clash_wins_pkey;
