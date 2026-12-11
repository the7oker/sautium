-- 106 — DB-MAINT-1 (2026-12-11; QUERY-AUDIT-1 § 4–§ 6): autovacuum per
-- table for the product tables whose rows churn — the same statements as
-- 001_initial.sql's "Autovacuum per table" block. Idempotent: a no-op on the
-- schema 001 just created. Each takes the lock a vacuum does, never one
-- that holds a read or a write; an anti-wraparound autovacuum under way
-- holds it until its end, so a start can wait for that. (The REINDEX of the
-- character(n) btree indexes is db_migrate's step, run under each server
-- version: a delta runs once.)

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
