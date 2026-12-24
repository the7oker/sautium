-- 137 — SCAN-LEFT-1 (2026-12-23, B-572, B-573): the same DDL as
-- 001_initial.sql's block, for nodes that ran the earlier files. Idempotent:
-- a no-op on the schema 001 just created.

-- The files a scan met and did not add, and why (SCAN-LEFT-1, 2026-12-23,
-- B-572, B-573; backend/left_out.py): the walk's word. A row goes once a file
-- of its path is in the library, or is gone from its folder. The folder and
-- the name as media_files.file_path spells them; a byte of a name that is no
-- UTF-8 is written //xE9 (no path holds //). `since`: the scan that put it
-- here, one instant for all it put. Local only: the owner's file names —
-- never synced, shared or seeded, nor in his backup (a scan makes it again).
DO $$ BEGIN
    CREATE TYPE left_out_reason AS ENUM ('no_title', 'no_artist', 'too_long', 'unreadable', 'sheet',
                                         'sheet_empty', 'format', 'name', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
CREATE TABLE IF NOT EXISTS library_left_out (
    folder TEXT NOT NULL,
    name   TEXT NOT NULL,
    reason left_out_reason NOT NULL,
    since  TIMESTAMPTZ NOT NULL,
    -- the path's own hash: a btree entry holds 2,704 bytes, a path 4,096
    path_key UUID GENERATED ALWAYS AS (md5(folder || '/' || name)::uuid) STORED PRIMARY KEY
);
