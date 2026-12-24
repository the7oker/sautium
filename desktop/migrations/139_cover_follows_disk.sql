-- 139 — DOORS-1 (2026-12-23): a cover follows its disk (backend/covers.py). The
-- schema 001_initial.sql has, for nodes that ran the earlier files. Idempotent:
-- a no-op where the column is gone, as on the schema 001 just created.
--
-- Until now a disk that did not answer while a page asked for a cover was read
-- as one that has none, and that was kept for good; so was the cover of a file
-- that changed. Here those alone are marked as to look for: the look itself is
-- at the album's next showing, one album at a time.
--   * "none" (the sentinel), whatever it was said of;
--   * the Cover Art Archive's front, which was asked for where the disk gave
--     nothing: the file may have a picture of its own. The front stays in
--     `covers` and is worn again without asking where it has none;
--   * a file written after its picture was kept;
--   * the picture embedded in a file that is another by its time now, on every
--     file that wears it.
-- cover_processed_at says nothing of it: no look ever filled it in. A sleeve
-- that changed in its folder is seen by the first scan to hand the sleeves in
-- (folder_pictures.SEEN_REV).
--
-- And the album images Last.fm gave until 2026-12-09 go, their files to look
-- for as well (ON DELETE SET NULL): its terms exclude images (4.1, 5.1.8), and
-- nothing asks it for one since. The owner's yes to this step: 2026-12-24.
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'media_files'
                  AND column_name = 'cover_processed_at') THEN
        WITH moved AS MATERIALIZED (
            SELECT DISTINCT c.id FROM covers c
              JOIN media_files src ON src.file_path = regexp_replace(c.source_path, '^[^:]*:(.*)#0$', '\1')
             WHERE c.source_type = 'embedded'
               AND abs(extract(epoch FROM c.source_mtime) - src.stat_mtime_ns / 1e9) > 0.001)
        UPDATE media_files mf SET cover_id = NULL
          FROM covers c
         WHERE c.id = mf.cover_id
           AND (c.source_type = 'sentinel' OR starts_with(c.source_path, 'caa:')
                OR to_timestamp(mf.stat_mtime_ns / 1e9) > c.created_at
                OR c.id IN (SELECT id FROM moved));
    END IF;
END $$;

DROP INDEX IF EXISTS idx_media_files_cover_pending;
ALTER TABLE media_files DROP COLUMN IF EXISTS cover_processed_at;

DELETE FROM covers WHERE starts_with(source_path, 'lastfm:');
