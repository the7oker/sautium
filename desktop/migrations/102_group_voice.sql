-- 102 — VOICE-BUILD (2026-12-10; VOICE-GENDER-1 § 6, GENDER-READ-1 § 5.1 F1):
-- the same DDL as 001_initial.sql's voice tables, their indexes and its
-- MusicBrainz artist facts block, for nodes that ran the earlier files, then
-- the data step. Idempotent: a no-op on the schema 001 just created.
--
-- The owner's word (2026-12-10): a group's Gender is its singer's voice — its
-- OWN singers' as MusicBrainz credits them (a guest is not one), a Person's
-- MusicBrainz's gender as before, an Orchestra none; the Discovery chip says
-- "Voice". The Last.fm bio no longer reads a page about several artists of
-- the name, nor "mixed" from "they" (F1), and is never read for a group.

-- The voice facts (VOICE-BUILD, 2026-12-10): who sings on a recording, who is
-- in a band, and the attributes that say lead, background or choir —
-- mb_artist_voice reads a Group's or a Choir's voice from them. Column order
-- mirrors the dump; the loader keeps only the rows the rule reads
-- (mb_dump_load._ROW_FILTERS): links of type 149 (artist–recording "vocal")
-- and 103 ("member of band"), their relations and attributes, and the vocal
-- attribute tree (root 3). A slice carries a matched group's subtree of them
-- (mb_slice_queries.get_slice_one). Empty on a dump loaded before 2026-12-10
-- until the next update adds them.
CREATE TABLE IF NOT EXISTS mb_link (
    id               INTEGER PRIMARY KEY,
    link_type        INTEGER,
    begin_date_year  SMALLINT, begin_date_month SMALLINT, begin_date_day SMALLINT,
    end_date_year    SMALLINT, end_date_month   SMALLINT, end_date_day   SMALLINT,
    attribute_count  INTEGER,
    created          TIMESTAMPTZ,
    ended            BOOLEAN
);

CREATE TABLE IF NOT EXISTS mb_link_attribute (
    link           INTEGER,        -- mb_link.id
    attribute_type INTEGER,        -- mb_link_attribute_type.id
    created        TIMESTAMPTZ,
    PRIMARY KEY (link, attribute_type)
);

CREATE TABLE IF NOT EXISTS mb_link_attribute_type (
    id           INTEGER PRIMARY KEY,
    parent       INTEGER,
    root         INTEGER,
    child_order  INTEGER,
    gid          UUID,
    name         TEXT,
    description  TEXT,
    last_updated TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS mb_l_artist_recording (
    id             INTEGER PRIMARY KEY,
    link           INTEGER,
    entity0        INTEGER,        -- mb_artist.id: the singer
    entity1        INTEGER,        -- mb_recording.id
    edits_pending  INTEGER,
    last_updated   TIMESTAMPTZ,
    link_order     INTEGER,
    entity0_credit TEXT,
    entity1_credit TEXT
);

CREATE TABLE IF NOT EXISTS mb_l_artist_artist (
    id             INTEGER PRIMARY KEY,
    link           INTEGER,
    entity0        INTEGER,        -- mb_artist.id: the member
    entity1        INTEGER,        -- mb_artist.id: the band
    edits_pending  INTEGER,
    last_updated   TIMESTAMPTZ,
    link_order     INTEGER,
    entity0_credit TEXT,
    entity1_credit TEXT
);

CREATE INDEX IF NOT EXISTS idx_mb_l_artist_recording_recording ON mb_l_artist_recording(entity1);
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_recording_artist    ON mb_l_artist_recording(entity0);
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_artist_band         ON mb_l_artist_artist(entity1);
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_artist_member       ON mb_l_artist_artist(entity0);

-- An artist's type and gender as MusicBrainz states them (LASTFM-LAZY-1): read
-- through every MBID the artist holds, a value only where each of them has a
-- row here and they all agree — a name conflating namesakes takes none, nor
-- does one whose other MBID this node holds no row for. Gender only for a
-- Person, and only male or female: MusicBrainz's other values have no
-- honest place in artist_gender. A group's is its singers' voice
-- (mb_artist_voice, VOICE-BUILD). On a dump-less node mb_artist holds the
-- rows the MB slices brought. Before LASTFM-LAZY-1 the gender was read off
-- the Last.fm bio alone, which an artist outside the top set may never have.
CREATE OR REPLACE FUNCTION mb_artist_gender(_artist uuid) RETURNS artist_gender
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(coalesce(m.type = 1 AND m.gender IN (1, 2), FALSE))
                     AND count(DISTINCT m.gender) = 1
                THEN CASE min(m.gender) WHEN 1 THEN 'male' ELSE 'female' END::artist_gender END
      FROM artist_mbids am LEFT JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

-- MusicBrainz's artist type id the artist's MBIDs agree on (1 Person, 2
-- Group, 3 Other, 4 Character, 5 Orchestra, 6 Choir), NULL where one has no
-- row here or they differ.
CREATE OR REPLACE FUNCTION mb_artist_type_id(_artist uuid) RETURNS integer
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(m.type IS NOT NULL) AND count(DISTINCT m.type) = 1 THEN min(m.type) END
      FROM artist_mbids am LEFT JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

CREATE OR REPLACE FUNCTION mb_artist_type(_artist uuid) RETURNS artist_type
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN t IS NULL THEN NULL WHEN t = 1 THEN 'solo' WHEN t = 2 THEN 'band'
                WHEN t = 5 THEN 'orchestra' ELSE 'other' END::artist_type
      FROM (SELECT mb_artist_type_id(_artist) AS t) x
$$;

-- female, male or mixed by the share of recordings whose counted singers are
-- women only (f), men only (m) or both (b, half each way): female at two
-- thirds or more, male at one third or less.
CREATE OR REPLACE FUNCTION mb_voice_share(f bigint, m bigint, b bigint) RETURNS artist_gender
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN 3 * (2 * f + b) >= 4 * (f + m + b) THEN 'female'
                WHEN 3 * (2 * f + b) <= 2 * (f + m + b) THEN 'male'
                ELSE 'mixed' END::artist_gender
$$;

-- A Group's or a Choir's voice: its OWN singers' (the group itself and anyone
-- MusicBrainz names a member of the band, past members included; a guest is
-- never one), as MusicBrainz credits them (VOICE-GENDER-1 § 2.2, the owner's
-- word of 2026-12-10: a group's Gender is its lead singer's voice). MusicBrainz
-- ids it reads, all stable: link types 149 (artist–recording "vocal") and 103
-- ("member of band"); the vocal attribute tree under 3, with its branches 4
-- (lead vocals, the voice types beneath it), 12 (background), 13 (choir) and
-- 461 (other: spoken, whistling).
-- 1. Over the recordings the group's credits name: on each, its own singers'
--    lead credits if it has one, else their credits with no background,
--    choir or other attribute; each recording is female, male or both by the
--    singers' gender. At least 5 such recordings → mb_voice_share.
-- 2. Else its members' own "member of band" attributes: those with lead
--    vocals, then those with plain vocals (attribute 3 alone), Persons with a
--    gender, by mb_voice_share of their number.
-- 3. Else 'unknown': MusicBrainz names no singer of its own (an instrumental
--    act, a producer act with guest singers).
-- NULL while the node holds no voice facts for the artist — the window in
-- which apply_mb_artist_facts keeps the bio's word: on a node with the dump,
-- until its five voice tables are loaded (mb_dump_load.missing_tables); on
-- one without, until every MBID of the artist is a subject of an answered v4
-- slice (its ledger row and that payload's index row: the wipe of the delta
-- that brought these tables left only v4 answers in the ledger).
CREATE OR REPLACE FUNCTION mb_artist_voice(_artist uuid) RETURNS artist_gender
LANGUAGE plpgsql STABLE AS $$
DECLARE
    f bigint; m bigint; b bigint;
    lf bigint; lm bigint; sf bigint; sm bigint;
BEGIN
    IF EXISTS (SELECT 1 FROM user_settings WHERE key = 'musicbrainz.db_version') THEN
        IF NOT (EXISTS (SELECT 1 FROM mb_link) AND EXISTS (SELECT 1 FROM mb_link_attribute)
                AND EXISTS (SELECT 1 FROM mb_link_attribute_type)
                AND EXISTS (SELECT 1 FROM mb_l_artist_artist)
                AND EXISTS (SELECT 1 FROM mb_l_artist_recording)) THEN
            RETURN NULL;
        END IF;
    ELSIF EXISTS (SELECT 1 FROM artist_mbids am
                   WHERE am.artist_id = _artist AND NOT EXISTS (
                         SELECT 1 FROM slice_index i
                           JOIN mb_slice_fetches sf ON sf.name_key = i.key AND NOT sf.void
                                                   AND sf.payload_sha256 = i.payload_sha256
                          WHERE i.family = 'mb' AND i.subject_artists @> ARRAY[am.mbid])) THEN
        RETURN NULL;
    END IF;

    WITH g AS (
        SELECT m.id FROM artist_mbids am JOIN mb_artist m ON m.gid = am.mbid
         WHERE am.artist_id = _artist
    ), own AS (
        SELECT g.id AS grp, g.id AS singer FROM g
        UNION
        SELECT g.id, aa.entity0 FROM g
          JOIN mb_l_artist_artist aa ON aa.entity1 = g.id
          JOIN mb_link l ON l.id = aa.link AND l.link_type = 103
    ), rec AS (
        SELECT DISTINCT g.id AS grp, r.id AS rec FROM g
          JOIN mb_artist_credit_name acn ON acn.artist = g.id
          JOIN mb_recording r ON r.artist_credit = acn.artist_credit
    ), counted AS (
        SELECT rec.grp, rec.rec, v.entity0 AS singer, coalesce(k.lead, FALSE) AS lead
          FROM rec
          JOIN mb_l_artist_recording v ON v.entity1 = rec.rec
          JOIN own o ON o.grp = rec.grp AND o.singer = v.entity0
          JOIN mb_link l ON l.id = v.link AND l.link_type = 149
          CROSS JOIN LATERAL (
                SELECT bool_or(4 IN (t.id, t.parent)) AS lead,
                       bool_or(t.id IN (12, 13, 461) OR coalesce(t.parent, 0) IN (12, 13, 461)) AS aside
                  FROM mb_link_attribute la JOIN mb_link_attribute_type t ON t.id = la.attribute_type
                 WHERE la.link = v.link) k
         WHERE coalesce(k.lead, FALSE) OR NOT coalesce(k.aside, FALSE)
    ), voiced AS (
        SELECT c.grp, c.rec, bool_or(s.gender = 2) AS f, bool_or(s.gender = 1) AS m
          FROM counted c JOIN mb_artist s ON s.id = c.singer
         WHERE c.lead OR NOT EXISTS (SELECT 1 FROM counted c2
                                      WHERE c2.grp = c.grp AND c2.rec = c.rec AND c2.lead)
         GROUP BY c.grp, c.rec
    )
    SELECT count(*) FILTER (WHERE voiced.f AND NOT voiced.m),
           count(*) FILTER (WHERE voiced.m AND NOT voiced.f),
           count(*) FILTER (WHERE voiced.f AND voiced.m)
      INTO f, m, b FROM voiced;
    IF f + m + b >= 5 THEN
        RETURN mb_voice_share(f, m, b);
    END IF;

    SELECT count(DISTINCT x.member) FILTER (WHERE x.lead AND x.gender = 2),
           count(DISTINCT x.member) FILTER (WHERE x.lead AND x.gender = 1),
           count(DISTINCT x.member) FILTER (WHERE (x.lead OR x.plain) AND x.gender = 2),
           count(DISTINCT x.member) FILTER (WHERE (x.lead OR x.plain) AND x.gender = 1)
      INTO lf, lm, sf, sm
      FROM (SELECT aa.entity0 AS member, s.gender, coalesce(k.lead, FALSE) AS lead,
                   coalesce(k.vocal AND NOT k.aside, FALSE) AS plain
              FROM artist_mbids am
              JOIN mb_artist g ON g.gid = am.mbid
              JOIN mb_l_artist_artist aa ON aa.entity1 = g.id
              JOIN mb_link l ON l.id = aa.link AND l.link_type = 103
              JOIN mb_artist s ON s.id = aa.entity0 AND s.type = 1 AND s.gender IN (1, 2)
              CROSS JOIN LATERAL (
                    SELECT bool_or(4 IN (t.id, t.parent)) AS lead,
                           bool_or(t.id IN (12, 13, 461) OR coalesce(t.parent, 0) IN (12, 13, 461)) AS aside,
                           bool_or(t.id = 3) AS vocal
                      FROM mb_link_attribute la JOIN mb_link_attribute_type t ON t.id = la.attribute_type
                     WHERE la.link = aa.link) k
             WHERE am.artist_id = _artist) x;
    IF lf + lm > 0 THEN
        RETURN mb_voice_share(lf, lm, 0);
    ELSIF sf + sm > 0 THEN
        RETURN mb_voice_share(sf, sm, 0);
    END IF;
    RETURN 'unknown';
END;
$$;

-- MusicBrainz's word on an artist's gender, by the type its MBIDs agree on: a
-- Person's gender (mb_artist_gender), a Group's or a Choir's voice
-- (mb_artist_voice), none for an Orchestra, an Other or a Character
-- ('unknown'); NULL where it gives none (no agreed type, a Person without a
-- gender, a group whose voice facts are not held yet). CC0, so it alone of an
-- artist's gender travels in the seed and the share export.
CREATE OR REPLACE FUNCTION mb_artist_word(_artist uuid) RETURNS artist_gender
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN t = 1 THEN mb_artist_gender(_artist)
                WHEN t IN (2, 6) THEN mb_artist_voice(_artist)
                WHEN t IS NOT NULL THEN 'unknown'::artist_gender END
      FROM (SELECT mb_artist_type_id(_artist) AS t) x
$$;

-- The Last.fm bio's reading of a gender (F1, GENDER-READ-1 § 5.1; the one
-- rule, LastFmService._update_artist_gender writes it): she/her against
-- he/his, a clear lead only. NULL for a page about several artists of the
-- name (Last.fm's disambiguation forms: "There are…", "1)…", "X is the name
-- of at least…") and for a text under 200 characters; never 'mixed' — "they"
-- says a group, a type MusicBrainz states. Never read for a Group or a Choir:
-- their gender is their singers' voice.
CREATE OR REPLACE FUNCTION bio_gender_reading(_content text) RETURNS artist_gender
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN _content IS NULL OR length(_content) < 200 THEN NULL
                WHEN h ~ '^\W*(1\s*[\).:\]]|\(1\)|\[1\])'
                  OR h ~ '^\W*(\*?note:\s*)?(there (are|is|were|have been|''s)|the are|they are|several|many|multiple|at least|more than one)\M.{0,60}\m(artists?|bands?|acts?|musicians?|groups?|projects?|djs?|producers?|people|entities)\M'
                  OR h ~ '\m(more than one|several|multiple|many|a couple of|at least \w+|two|three|four|five|six|seven|eight|nine|ten|\d+)\s+(different\s+)?(music\s+)?(artists?|bands?|acts?|musicians?|groups?|projects?|djs?|producers?|people|entities)\M.{0,40}(\m(this|the|same|that) name\M|\mnamed\M|\mcalled\M|\mshare\M|\msharing\M|\mgo(es)? by\M)'
                  OR h ~ '\mname of (at least \w+|several|multiple|many|two|three|\d+) '
                THEN NULL
                WHEN fe >= 2 AND fe > ma * 2 AND (ma = 0 OR fe - ma >= 4) THEN 'female'
                WHEN ma >= 2 AND ma > fe * 2 AND (fe = 0 OR ma - fe >= 4) THEN 'male'
                ELSE 'unknown' END::artist_gender
      FROM (SELECT lower(left(regexp_replace(_content, '\s+', ' ', 'g'), 300)) AS h,
                   regexp_count(lower(_content), '\y(she|her)\y') AS fe,
                   regexp_count(lower(_content), '\y(he|his)\y') AS ma) x
$$;

-- `artist_type` and `gender` of `_artists`, derived again from their inputs
-- alone — MusicBrainz's word (mb_artist_word), the bio's (`bio_gender`) —
-- never from the value they hold, so a word MusicBrainz withdraws (a namesake
-- bound later, a binding removed, a dump that says otherwise) goes with it. A
-- collaboration (canon.split) keeps its type and the bio's gender: a
-- member's MBID is not the act's. A Group or a Choir whose voice facts are
-- held loses its bio's word for good (`bio_gender` NULL): the bio's reading
-- of a group's story was never its voice, and no old reading outlives the
-- window. Called where the inputs change: a binding (the triggers below), a
-- dump load or its removal (mb_dump_load), a slice's rows (mb_slice_client,
-- slice_rebuild), the bio's reading (lastfm.LastFmService.
-- _update_artist_gender), a split or a demotion (canon.split,
-- canon.migrations). Its artists' rows are locked first, in id order, and
-- their values derived after, by a statement of its own: under READ
-- COMMITTED that statement reads what a writer it waited for committed (a
-- bio's reading, a binding), never a snapshot from before the wait; two
-- applies over overlapping artists queue instead of deadlocking. Only the
-- rows whose values move are written. Returns the rows changed.
CREATE OR REPLACE FUNCTION apply_mb_artist_facts(_artists uuid[]) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    n integer;
BEGIN
    PERFORM 1 FROM artists WHERE id = ANY(_artists) ORDER BY id FOR NO KEY UPDATE;
    WITH x AS (
        SELECT a.id, a.artist_type IS NOT DISTINCT FROM 'collaboration' AS collab, a.bio_gender,
               mb_artist_type_id(a.id) AS t, mb_artist_word(a.id) AS word
          FROM artists a
         WHERE a.id = ANY(_artists)
    ), f AS (
        SELECT x.id,
               CASE WHEN x.collab THEN 'collaboration'::artist_type
                    ELSE coalesce(mb_artist_type(x.id), 'unknown') END AS artist_type,
               CASE WHEN x.collab THEN coalesce(x.bio_gender, 'unknown')
                    ELSE coalesce(x.word, x.bio_gender, 'unknown') END AS gender,
               CASE WHEN NOT x.collab AND x.t IN (2, 6) AND x.word IS NOT NULL THEN NULL
                    ELSE x.bio_gender END AS bio_gender
          FROM x
    ), changed AS (
        UPDATE artists a
           SET artist_type = f.artist_type, gender = f.gender, bio_gender = f.bio_gender,
               updated_at = now()
          FROM f
         WHERE a.id = f.id
           AND (a.artist_type, a.gender, a.bio_gender)
               IS DISTINCT FROM (f.artist_type, f.gender, f.bio_gender)
        RETURNING 1
    )
    SELECT count(*)::int INTO n FROM changed;
    RETURN n;
END;
$$;

-- A slice check's question about a group's voice (slice_checks): a
-- recording's vocal credits as MusicBrainz's web service states them.
ALTER TYPE mbws_kind ADD VALUE IF NOT EXISTS 'recording_vocals';

-- A recording's vocal credits as MusicBrainz's web service states them (kind
-- 'recording_vocals', its artist-rels): the singer and the names of the
-- relation's attributes ("lead vocals", "soprano vocals"…, none for plain
-- "vocals"). A slice check sets a group's vocal credits against them
-- (slice_checks, VOICE-BUILD). Kept under the MBID MusicBrainz answered with.
CREATE TABLE IF NOT EXISTS mbws_recording_vocals (
    recording  UUID   NOT NULL,
    singer     UUID   NOT NULL,
    attributes TEXT[] NOT NULL,
    PRIMARY KEY (recording, singer, attributes)
);

-- F1 over what is stored: every Last.fm bio read again by the one rule, but a
-- Group's or a Choir's, whose stored reading stays its value until the node
-- holds its voice facts (the window: mb_artist_voice NULL). An artist with no
-- bio here keeps what it holds, but a 'mixed': only the old rule's "they"
-- ever wrote one (a seed's copy of it included).
WITH r AS (
    SELECT a.id, bio_gender_reading(b.content) AS reading
      FROM artists a JOIN artist_bios b ON b.artist_id = a.id AND b.source = 'lastfm'
     WHERE coalesce(mb_artist_type_id(a.id), 0) NOT IN (2, 6)
)
UPDATE artists a SET bio_gender = r.reading
  FROM r
 WHERE a.id = r.id AND a.bio_gender IS DISTINCT FROM r.reading;
UPDATE artists a SET bio_gender = NULL
 WHERE a.bio_gender = 'mixed' AND coalesce(mb_artist_type_id(a.id), 0) NOT IN (2, 6)
   AND NOT EXISTS (SELECT 1 FROM artist_bios b WHERE b.artist_id = a.id AND b.source = 'lastfm');

-- The facts again over every artist whose value can move: each bound one
-- (an Orchestra, an Other, a Character now none; a Person as before) and
-- each unbound one whose shown gender is not its bio's word now.
SELECT apply_mb_artist_facts(ARRAY(
    SELECT a.id FROM artists a
     WHERE EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
        OR a.gender IS DISTINCT FROM coalesce(a.bio_gender, 'unknown')));

-- The slice wire format grew (mb_slice_queries.RECEIPT_CONTEXT v4): a v4
-- blob carries a matched group's voice subtree, and every blob signed before
-- this delta lacks it — a signed hole would close a name for good. 016's
-- pattern on EVERY node: a dump node rebuilds its cache on demand, a
-- replica's inventory refills from its own re-fetch, and a requester's
-- ledger re-opens every name so pending_slice_names asks again; the rows
-- already imported stay (ON CONFLICT DO NOTHING), only the voice rows are new.
-- What waited on the old blobs (their checks' draws, their clashes) goes with
-- them; the subject index stays — it is evidence of who said what.
DELETE FROM slice_check_plans WHERE family = 'mb';
DELETE FROM slice_clashes WHERE family = 'mb';
DELETE FROM mb_slice_blobs;
DELETE FROM mb_slice_fetches;
