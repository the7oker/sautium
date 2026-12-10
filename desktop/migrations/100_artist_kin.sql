-- 100 — ARTIST-KIN-1 (2026-12-09): the same DDL as 001_initial.sql's artist_kin
-- block, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created.
--
-- Our own similar artists (ARTIST-KIN-1, 2026-12-09): for a seed artist, the
-- artists this node finds close to it, computed here from what the node holds
-- (backend/artist_kin.py) and read by radio's kin arm, Discovery's seed_kin
-- and the artist page ahead of Last.fm's similar_artists. A SCORED row
-- (score and position set) is one of the seed's ranked neighbours on a side:
-- 'library' among the owned artists (sound, MusicBrainz release-group tags,
-- release language, era, mood), 'outward' among the artists this node has a
-- row for (MusicBrainz genres, era, language) — those it does not own for an
-- owned seed, all of them for a seed asked for by its page; its reason is
-- the signal the pair shares most, its detail the words that line names (tags,
-- a language, a decade, instruments). An EDGE row (score NULL) is a stated
-- link of its own, never a score term and of no side: a shared MusicBrainz
-- credit, a membership, a composer played, artists played in the same
-- sittings; its position is its place among the seed's links of that reason,
-- the most attested first. Whether a neighbour is owned is read at the read,
-- never stored. One pair holds at most one scored row and any number of edge
-- rows. Derived and
-- node-local: never signed, synced, carried, in a share file or in the seed;
-- no Last.fm row is read to make it. artist_kin_seeds holds, per seed, the
-- digest of the inputs its rows were computed from (a seed whose mark is the
-- node's current one is skipped) and whether a person asked for a not-owned
-- seed by opening its page.
DO $$ BEGIN
    CREATE TYPE artist_kin_side AS ENUM ('library', 'outward');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE artist_kin_reason AS ENUM (
        'sound', 'genres', 'language', 'era', 'mood', 'instruments',
        'recorded_with', 'member', 'member_of', 'plays_songs_by',
        'songs_played_by', 'played_together');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS artist_kin (
    artist_id     UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    kin_artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    reason        artist_kin_reason NOT NULL,
    side          artist_kin_side,   -- the formula that made a scored row; NULL on an edge row
    score         REAL,              -- NULL on an edge row
    position      SMALLINT NOT NULL, -- place in the seed's list of that side, or among its links of that reason
    detail        TEXT[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (artist_id, kin_artist_id, reason),
    CONSTRAINT chk_artist_kin_not_self CHECK (artist_id <> kin_artist_id),
    CONSTRAINT chk_artist_kin_scored CHECK (
        (score IS NULL) = (side IS NULL)
        AND (score IS NULL) = (reason IN ('recorded_with', 'member', 'member_of', 'plays_songs_by',
                                          'songs_played_by', 'played_together')))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_artist_kin_scored
    ON artist_kin (artist_id, kin_artist_id) WHERE score IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artist_kin_kin ON artist_kin (kin_artist_id);

CREATE TABLE IF NOT EXISTS artist_kin_seeds (
    artist_id   UUID PRIMARY KEY REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    scored_mark BYTEA,
    edges_mark  BYTEA,
    asked       BOOLEAN NOT NULL DEFAULT FALSE,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
