-- 099 — LASTFM-LAZY-1 (2026-12-09, B-324): the same DDL as 001_initial.sql's
-- lastfm_calls block and its MusicBrainz artist facts block, for nodes that
-- ran the earlier files. Idempotent: a no-op on the schema 001 just created.
--
-- Last.fm's rewritten terms (4.4) cap the whole network, one shipped key, at
-- 50 000 requests a month. A node now fetches ahead only its top set and asks
-- the rest when a person is shown them, within a budget of its own counted
-- here. A bio that is never fetched no longer gives an artist his gender: it
-- comes from MusicBrainz where it states one (male or female, a Person), and
-- the bio's word stays where it does not. The last statement applies that to
-- the artists already bound to an MBID: a Person's gender read off his bio
-- gives way to MusicBrainz's; a group keeps the bio's.

-- The node's own Last.fm budget (LASTFM-LAZY-1, 2026-12-09): its requests
-- under the shipped key, per calendar month (UTC) and lane, written by the one
-- pace at each request it lets through (backend/lastfm._count) and read by it
-- against lastfm.MONTHLY_BUDGET. The person's own listening reported to
-- Last.fm (scrobbles, now-playing) is not counted. Node-local, never synced.
DO $$ BEGIN
    CREATE TYPE lastfm_lane AS ENUM ('person', 'background');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS lastfm_calls (
    month  DATE        NOT NULL,          -- the month's first day, UTC
    lane   lastfm_lane NOT NULL,
    calls  INTEGER     NOT NULL DEFAULT 0 CHECK (calls >= 0),
    PRIMARY KEY (month, lane)
);

-- An artist's type and gender as MusicBrainz states them (LASTFM-LAZY-1): read
-- through every MBID the artist holds, a value only where they all agree — a
-- name conflating namesakes takes none. Gender only for a Person, and only
-- male or female: MusicBrainz's other values have no honest place in
-- artist_gender, and a group's gender is the bio's word. On a dump-less node
-- mb_artist holds the rows the MB slices brought. Before LASTFM-LAZY-1 the
-- gender was read off the Last.fm bio alone, which an artist outside the top
-- set may never have; the bio is still read where MusicBrainz gives none
-- (lastfm.LastFmService._update_artist_gender).
CREATE OR REPLACE FUNCTION mb_artist_gender(_artist uuid) RETURNS artist_gender
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(m.type = 1 AND m.gender IN (1, 2)) AND count(DISTINCT m.gender) = 1
                THEN CASE min(m.gender) WHEN 1 THEN 'male' ELSE 'female' END::artist_gender END
      FROM artist_mbids am JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

CREATE OR REPLACE FUNCTION mb_artist_type(_artist uuid) RETURNS artist_type
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(m.type IS NOT NULL) AND count(DISTINCT m.type) = 1
                THEN CASE min(m.type) WHEN 1 THEN 'solo' WHEN 2 THEN 'band' WHEN 5 THEN 'orchestra'
                                      ELSE 'other' END::artist_type END
      FROM artist_mbids am JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

-- Written where an MBID is bound — every canon tier inserts there, so no
-- insert site can forget it. A collaboration (canon.split) keeps its type.
CREATE OR REPLACE FUNCTION apply_mb_artist_facts() RETURNS TRIGGER AS $$
BEGIN
    UPDATE artists a
       SET artist_type = f.artist_type, gender = f.gender, updated_at = now()
      FROM (SELECT CASE WHEN x.artist_type = 'collaboration' THEN x.artist_type
                        ELSE coalesce(mb_artist_type(x.id), x.artist_type) END AS artist_type,
                   coalesce(mb_artist_gender(x.id), x.gender) AS gender
              FROM artists x WHERE x.id = NEW.artist_id) f
     WHERE a.id = NEW.artist_id
       AND (a.artist_type, a.gender) IS DISTINCT FROM (f.artist_type, f.gender);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DO $$ BEGIN CREATE TRIGGER apply_mb_artist_facts_trg
    AFTER INSERT OR UPDATE OF mbid, artist_id ON artist_mbids
    FOR EACH ROW EXECUTE FUNCTION apply_mb_artist_facts();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

UPDATE artists a
   SET artist_type = f.artist_type, gender = f.gender, updated_at = now()
  FROM (SELECT x.id,
               CASE WHEN x.artist_type = 'collaboration' THEN x.artist_type
                    ELSE coalesce(mb_artist_type(x.id), x.artist_type) END AS artist_type,
               coalesce(mb_artist_gender(x.id), x.gender) AS gender
          FROM artists x
         WHERE x.id IN (SELECT artist_id FROM artist_mbids)) f
 WHERE a.id = f.id
   AND (a.artist_type, a.gender) IS DISTINCT FROM (f.artist_type, f.gender);
