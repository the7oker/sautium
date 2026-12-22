-- 135 — WRONG-REC-1 (2026-12-23, B-561): the same DDL as 001_initial.sql's
-- blocks, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created. The columns are nullable with no default (no
-- rewrite); the check is validated in one scan of analysis_sources.

-- The provider's own id of the item it served (a video's) and the revision of
-- the matcher that chose it (ProviderManifest.matcher_rev), so a later matcher
-- can judge what an earlier one took. NULL where the provider names neither,
-- and on every stream before 2026-12-23. This node's own knowledge, as
-- provider_id is: never on the wire, in the share file, the seed or a support
-- bundle.
ALTER TABLE analysis_sources ADD COLUMN IF NOT EXISTS provider_ref TEXT;
ALTER TABLE analysis_sources ADD COLUMN IF NOT EXISTS matcher_rev SMALLINT;
ALTER TABLE analysis_sources DROP CONSTRAINT IF EXISTS chk_asrc_ref_streamed;
ALTER TABLE analysis_sources ADD CONSTRAINT chk_asrc_ref_streamed
    CHECK (provider_id IS NOT NULL OR (provider_ref IS NULL AND matcher_rev IS NULL));

-- A stream found to be another title's audio (since 2026-12-23, WRONG-REC-1):
-- its print is that of a source held here under another track of the same
-- artist, whose own length it fits better (backend/provenance.py
-- _anothers_audio), so it was not analysed under this one. By the item the
-- provider served: the same item is not decoded and compared again for this
-- track. heard_source_id is the source it was found to be, and the refusal
-- goes with it: what is withdrawn or merged away refuses nothing. This
-- node's own state, never synced.
CREATE TABLE IF NOT EXISTS stream_refusals (
    track_id        UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    provider_id     VARCHAR(32) NOT NULL REFERENCES stream_providers(id),
    provider_ref    TEXT NOT NULL,
    heard_source_id INTEGER NOT NULL REFERENCES analysis_sources(id) ON DELETE CASCADE,
    refused_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (track_id, provider_id, provider_ref)
);
CREATE INDEX IF NOT EXISTS idx_stream_refusals_heard ON stream_refusals(heard_source_id);
