-- 124 — HISTORY-RESUME-1 (2026-12-20, B-503): a Play from Listening history
-- goes on with the session it plays — the active one again, its snapshot
-- grown at its archive — so a session may have been the live queue more
-- than once: the spans of time it was. The same DDL as 001_initial.sql's
-- block, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created. NULL for a session never continued (every
-- session before this file): its one span is started_at to ended_at.

ALTER TABLE listening_sessions ADD COLUMN IF NOT EXISTS live_spans TSTZMULTIRANGE;
