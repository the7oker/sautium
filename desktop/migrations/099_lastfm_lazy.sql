-- 099 — LASTFM-LAZY-1 (2026-12-09, B-324): the same DDL as 001_initial.sql's
-- lastfm_calls block and its MusicBrainz artist facts block, for nodes that
-- ran the earlier files. Idempotent: a no-op on the schema 001 just created.
--
-- Last.fm's rewritten terms (4.4) cap the whole network, one shipped key, at
-- 50 000 requests a month. A node now fetches ahead only its top set and asks
-- the rest when a person is shown them, within a budget of its own counted
-- here. A bio that is never fetched no longer gives an artist his gender: it
-- comes from MusicBrainz where it states one (male or female, a Person), and
-- the bio's word (now `artists.bio_gender`) stays where it does not. The last
-- statement applies that to the artists already bound to an MBID: a Person's
-- gender read off his bio gives way to MusicBrainz's; a group keeps the bio's.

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

-- The bio's reading of the gender gets a column of its own, so MusicBrainz's
-- word never overwrites it and can be withdrawn. Every gender held so far
-- was a bio's reading (or the seed's copy of one).
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema() AND table_name = 'artists'
                      AND column_name = 'bio_gender') THEN
        ALTER TABLE artists ADD COLUMN bio_gender artist_gender;
        UPDATE artists SET bio_gender = gender WHERE gender <> 'unknown';
    END IF;
END $$;

-- An artist's type and gender as MusicBrainz states them (LASTFM-LAZY-1): read
-- through every MBID the artist holds, a value only where each of them has a
-- row here and they all agree — a name conflating namesakes takes none, nor
-- does one whose other MBID this node holds no row for. Gender only for a
-- Person, and only male or female: MusicBrainz's other values have no
-- honest place in artist_gender, and a group's gender is the bio's word. On
-- a dump-less node mb_artist holds the rows the MB slices brought. Before
-- LASTFM-LAZY-1 the gender was read off the Last.fm bio alone, which an
-- artist outside the top set may never have.
CREATE OR REPLACE FUNCTION mb_artist_gender(_artist uuid) RETURNS artist_gender
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(coalesce(m.type = 1 AND m.gender IN (1, 2), FALSE))
                     AND count(DISTINCT m.gender) = 1
                THEN CASE min(m.gender) WHEN 1 THEN 'male' ELSE 'female' END::artist_gender END
      FROM artist_mbids am LEFT JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

CREATE OR REPLACE FUNCTION mb_artist_type(_artist uuid) RETURNS artist_type
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(m.type IS NOT NULL) AND count(DISTINCT m.type) = 1
                THEN CASE min(m.type) WHEN 1 THEN 'solo' WHEN 2 THEN 'band' WHEN 5 THEN 'orchestra'
                                      ELSE 'other' END::artist_type END
      FROM artist_mbids am LEFT JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

-- A database that ran an earlier draft of this delta (a lab's copy) holds a
-- row trigger of this name.
DROP TRIGGER IF EXISTS apply_mb_artist_facts_trg ON artist_mbids;

-- `artist_type` and `gender` of `_artists`, derived again from their inputs
-- alone — MusicBrainz's word (above), the bio's (`bio_gender`) — never from
-- the value they hold, so a word MusicBrainz withdraws (a namesake bound
-- later, a binding removed, a dump that says otherwise) goes with it. A
-- collaboration (canon.split) keeps its type and the bio's gender: a
-- member's MBID is not the act's. Called where the inputs change: a binding
-- (the triggers below), a dump load or its removal (mb_dump_load), a slice's
-- mb_artist rows (mb_slice_client), the bio's reading
-- (lastfm.LastFmService._update_artist_gender), a split or a demotion
-- (canon.split, canon.migrations). Only the rows whose values move are
-- written, each locked in id order first: two applies over overlapping
-- artists, in transactions of their own, queue instead of deadlocking.
-- Returns the rows changed.
CREATE OR REPLACE FUNCTION apply_mb_artist_facts(_artists uuid[]) RETURNS integer
LANGUAGE sql AS $$
    WITH f AS (
        SELECT x.id,
               CASE WHEN x.artist_type = 'collaboration' THEN x.artist_type
                    ELSE coalesce(mb_artist_type(x.id), 'unknown') END AS artist_type,
               CASE WHEN x.artist_type = 'collaboration' THEN coalesce(x.bio_gender, 'unknown')
                    ELSE coalesce(mb_artist_gender(x.id), x.bio_gender, 'unknown') END AS gender
          FROM artists x
         WHERE x.id = ANY(_artists)
    ), moving AS (
        SELECT a.id
          FROM artists a JOIN f ON f.id = a.id
         WHERE (a.artist_type, a.gender) IS DISTINCT FROM (f.artist_type, f.gender)
         ORDER BY a.id
           FOR NO KEY UPDATE OF a
    ), changed AS (
        UPDATE artists a
           SET artist_type = f.artist_type, gender = f.gender, updated_at = now()
          FROM f JOIN moving m ON m.id = f.id
         WHERE a.id = f.id
        RETURNING 1
    )
    SELECT count(*)::int FROM changed
$$;

-- Every canon tier binds an MBID here, so no insert site can forget it. Once
-- a statement, over the artists whose bindings it changed: a bulk bind (the
-- phantom canon, the seed) makes one apply, not one a row, and a statement
-- that touches no binding's pair (a confidence, a name) makes none.
CREATE OR REPLACE FUNCTION artist_mbids_apply_facts() RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM apply_mb_artist_facts(ARRAY(SELECT DISTINCT artist_id FROM bound));
    ELSIF TG_OP = 'DELETE' THEN
        PERFORM apply_mb_artist_facts(ARRAY(SELECT DISTINCT artist_id FROM unbound));
    ELSE
        PERFORM apply_mb_artist_facts(ARRAY(
            SELECT n.artist_id FROM bound n
             WHERE NOT EXISTS (SELECT 1 FROM unbound o
                                WHERE o.mbid = n.mbid AND o.artist_id = n.artist_id)
            UNION
            SELECT o.artist_id FROM unbound o
             WHERE NOT EXISTS (SELECT 1 FROM bound n
                                WHERE n.mbid = o.mbid AND n.artist_id = o.artist_id)));
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE TRIGGER apply_mb_artist_facts_ins AFTER INSERT ON artist_mbids
    REFERENCING NEW TABLE AS bound
    FOR EACH STATEMENT EXECUTE FUNCTION artist_mbids_apply_facts();
CREATE OR REPLACE TRIGGER apply_mb_artist_facts_upd AFTER UPDATE ON artist_mbids
    REFERENCING OLD TABLE AS unbound NEW TABLE AS bound
    FOR EACH STATEMENT EXECUTE FUNCTION artist_mbids_apply_facts();
CREATE OR REPLACE TRIGGER apply_mb_artist_facts_del AFTER DELETE ON artist_mbids
    REFERENCING OLD TABLE AS unbound
    FOR EACH STATEMENT EXECUTE FUNCTION artist_mbids_apply_facts();

SELECT apply_mb_artist_facts(ARRAY(SELECT DISTINCT artist_id FROM artist_mbids));
