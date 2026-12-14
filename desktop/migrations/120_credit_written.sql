-- 120 — COMPOSER-SORT-1 (2026-12-14): the same DDL as 001_initial.sql's
-- block, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created.

-- The name a 'tag' credit was derived from (credits._plan, the one writer):
-- a derive keeps the credit's artist while the name it is written from
-- stands, whatever the canon renamed or merged that artist into since — raw
-- against raw, as a re-read keeps a file's links. NULL on a row derived
-- before it; its next derive writes it.
ALTER TABLE track_credits ADD COLUMN IF NOT EXISTS written TEXT;
