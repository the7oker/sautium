-- 103 — HQP-FOLLOW-1 (B-357, 2026-12-10): a file leaving an HQPlayer's
-- library wakes the backend, as a media_files row's leaving does (032).
-- Mirrors the 001 baseline.
--
-- The queue stores a slot held at an HQPlayer (`hqp`: a path in its own
-- library) across starts (STOP-KEEP-1). A rescan that forgets the path, or
-- a forgotten endpoint, left the slot handing HQPlayer a path it no longer
-- holds. Every deleter of hqp_library_files rows — hqp_library._forget, a
-- cascade from its variant — now announces itself, whichever process runs
-- it; the playback manager re-binds such slots to another copy of their
-- track (backend/playback/queue.py, rebind_origins), reading each slot's file
-- by its path (the index). The trigger function is 032's. Idempotent.

CREATE INDEX IF NOT EXISTS idx_hqp_library_files_path ON hqp_library_files(hqp_path);

DO $$ BEGIN
    CREATE TRIGGER trg_hqp_library_files_removed_notify
    AFTER DELETE ON hqp_library_files
    REFERENCING OLD TABLE AS gone
    FOR EACH STATEMENT EXECUTE FUNCTION notify_files_removed();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
