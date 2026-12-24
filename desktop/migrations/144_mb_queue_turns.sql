-- The queue of questions to MusicBrainz is read in the order its consumer
-- takes them (backend/mb_answers._NEXT_SQL): the next one was found by
-- sorting the whole queue, about once a second — 232 ms at 100,000 waiting.
CREATE INDEX IF NOT EXISTS idx_mbws_queue_turns
    ON mbws_queue (priority, (coalesce(author, '')), queued_at, kind, mbid);
DROP INDEX IF EXISTS idx_mbws_queue_order;
