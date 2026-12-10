-- 103 — LASTFM-WORKER-1 (2026-12-10): the same DDL as 001_initial.sql's
-- Last.fm blocks, for nodes that ran the earlier files. Idempotent: a no-op on
-- the schema 001 just created.
--
-- A node no longer holds a Last.fm key: it asks the network's Worker
-- (worker/lastfm.js), which holds the key, the network's budget and the pace.
-- The Worker's word on this node's share of each of its lanes is kept in
-- lastfm_shares; lastfm_calls stays as the node's statistics, with a lane for
-- the history, the scrobbles and the now-playing; the scrobbles wait in an
-- outbox of their own; the history import's walk keeps how many listens the
-- Worker's bound left on Last.fm.

-- ADD VALUE inside the runner's transaction is allowed (PostgreSQL 12+) as
-- long as nothing in it uses the new values, and nothing here does.
ALTER TYPE lastfm_lane ADD VALUE IF NOT EXISTS 'history';
ALTER TYPE lastfm_lane ADD VALUE IF NOT EXISTS 'scrobble';
ALTER TYPE lastfm_lane ADD VALUE IF NOT EXISTS 'nowplaying';

DO $$ BEGIN
    CREATE TYPE lastfm_share_lane AS ENUM ('lookup', 'history', 'scrobble', 'connect', 'nowplaying');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS lastfm_shares (
    lane        lastfm_share_lane NOT NULL,
    node_pubkey TEXT        NOT NULL,
    spent       INTEGER     NOT NULL CHECK (spent >= 0),
    share       INTEGER     CHECK (share >= 0),
    renews_at   TIMESTAMPTZ,
    moves_at    TIMESTAMPTZ,
    frees_at    TIMESTAMPTZ,
    refused_own BOOLEAN,
    called_at   TIMESTAMPTZ,
    PRIMARY KEY (lane, node_pubkey)
);

CREATE TABLE IF NOT EXISTS lastfm_outbox (
    listened_at TIMESTAMPTZ PRIMARY KEY,
    username    TEXT NOT NULL,
    artist      TEXT NOT NULL,
    title       TEXT NOT NULL,
    album       TEXT,
    duration_s  INTEGER CHECK (duration_s BETWEEN 1 AND 86400),
    queued_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    next_try    TIMESTAMPTZ
);

ALTER TABLE lastfm_import ADD COLUMN IF NOT EXISTS older_left INTEGER CHECK (older_left > 0);

-- The last refusal's own deadline (delta 101) was read by the scrobbles
-- alone, which wait for the Worker's word since (backend/lastfm_scrobbles).
ALTER TABLE external_api_cooldown DROP COLUMN IF EXISTS refused_until;
