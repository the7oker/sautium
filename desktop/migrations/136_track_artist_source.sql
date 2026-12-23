-- 136 — TAG-CREDITS-2 (2026-12-23, B-539): the same DDL as 001_initial.sql's
-- block, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created. Nullable with no default: no rewrite.

-- Who says a featured credit of an owned track: 'mb' MusicBrainz's credit of
-- a recording its files are bound to or of a slot it holds, 'tag' only a
-- file's own artist tag or the "(feat. X)" of its title. Set on the rows credits.derive_featured
-- writes, and on no other: NULL on a primary credit, and on the mint's, a
-- share's and an earlier release's featured rows. A 'tag' row is this node's
-- own knowledge: never in the share file or the seed.
ALTER TABLE track_artists ADD COLUMN IF NOT EXISTS source track_credit_source;
