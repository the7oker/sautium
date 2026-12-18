-- 122 — PHOTO-ID-1 (2026-12-18): an artist's photo by identifier. The same
-- DDL as 001_initial.sql's blocks, for nodes that ran the earlier files, and
-- the one data step the widened answers need. Idempotent: a no-op on the
-- schema 001 just created, and the step leaves an answer it aged as it is.

DO $$ BEGIN
    CREATE TYPE photo_provider AS ENUM ('deezer');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE photo_matcher AS ENUM ('mb_link', 'catalogue_overlap');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS artist_photo_bindings (
    mbid               UUID UNIQUE,
    artist_id          UUID UNIQUE REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    provider           photo_provider NOT NULL,
    provider_artist_id BIGINT NOT NULL,
    matcher            photo_matcher NOT NULL,
    bound_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT artist_photo_bindings_one_key CHECK ((mbid IS NULL) <> (artist_id IS NULL)),
    CONSTRAINT artist_photo_bindings_row_by_overlap CHECK (mbid IS NOT NULL OR matcher = 'catalogue_overlap')
);

CREATE TABLE IF NOT EXISTS artist_photo_picks (
    artist_id          UUID PRIMARY KEY REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    mbid               UUID,
    provider_artist_id BIGINT,
    owned_mbids        UUID[] NOT NULL,
    owned_albums       UUID[],
    linked_ids         BIGINT[],
    moved              BOOLEAN NOT NULL DEFAULT FALSE,
    picked_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- An artist's answer kept before the web service's Deezer pages were kept
-- beside its Bandcamp ones (mb_answers._put_artist) holds none of them: no
-- longer fresh (mb_answers.FRESH, 30 days), it is asked again when a
-- decision or a photo needs it, and only then — nothing walks them.
UPDATE mbws_answers
   SET answered_at = now() - INTERVAL '31 days'
 WHERE kind = 'artist' AND answered_at > now() - INTERVAL '31 days';
