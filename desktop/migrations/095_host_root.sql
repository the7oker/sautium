-- 094 — SAUTIUM-WHERE-1 (2026-12-08, B-303): the same DDL as 001_initial.sql's
-- host_requests block, for nodes that ran the earlier files. Idempotent: a
-- no-op on the schema 001 just created.
--
-- root: the checkout the host agent ran from when it answered — every answer
-- says it — so a page says a console command with its folder
-- (`cd /home/<user>/sautium && ./sautium pair`), never bare: the checkout is
-- the folder `sautium` and its script has the same name, so `./sautium` in the
-- home folder is a directory.

ALTER TABLE host_requests ADD COLUMN IF NOT EXISTS root TEXT;
