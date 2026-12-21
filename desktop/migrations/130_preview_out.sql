-- 130 — PREVIEW-OUT-1 (2026-12-21): the host serves no excerpt (streaming/
-- base.py, contract 4) and the core's 30 s excerpt provider is gone, so a
-- provider's manifest no longer says `excerpt` here, and the row that
-- provider left behind goes — where no analysis names it, which none can:
-- the enricher refused every excerpt from the day the provider came. The
-- same DDL as 001_initial.sql's block, for nodes that ran the earlier files.
-- Idempotent: a no-op on the schema 001 just created. What the stored queue
-- and the covers kept of the excerpts is db_migrate's data step
-- preview_out_v1.

ALTER TABLE stream_providers DROP COLUMN IF EXISTS excerpt;

DELETE FROM stream_providers sp
 WHERE sp.id = 'deezer_preview'
   AND NOT EXISTS (SELECT 1 FROM analysis_sources a WHERE a.provider_id = sp.id);
