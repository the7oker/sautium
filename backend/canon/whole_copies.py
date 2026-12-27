"""A copy that stands whole at an edition of its album's release group takes
that edition's recordings (CANON-WHOLE-1, B-301).

The matcher (canon.content) picks each file's recording alone, by its title
and its length: of a song the group holds in several takes a file gets the
take whose title reads closest, though the album it is on is one edition,
whose own take is as near. Where every file of a copy lies at its place of one
edition at that edition's length, the edition says which recording each file
is, whatever the titles.

The rule:
  - asked: a copy of an album whose release group is known — not the AI
    canon's (a judgment, never the source of a recording), nor a copy the
    positional tier bound, nor loose tracks — of MIN_FILES files at least,
    each with a number, a length and a place of its own. A file that is gone
    (absent_since) and has another here at its place, or come in its place
    under another disc number (card_names._in_their_place), is none of the
    copy's: a tagger that renames files leaves the old names beside the new;
  - an edition it stands whole at: a release of the group (Bootleg and
    Pseudo-Release excluded) whose discs of the copy's numbers hold the copy's
    places and no other (data tracks are no place), every length within
    TRACK_LENGTH_FIT_S of the file's. A copy of one disc may be any medium of
    a release of several;
  - of several: those with the fewest tracks of a version their files are not
    (canon.versions: an instrumental lasts as long as its song), the discs of
    the copy's own number, those as near in length as the nearest (WITHIN_S a
    file) where that one is the copy's to EXACT_S a file, of those the ones
    that print the most of the copy's titles, and then the one whose
    recordings the most releases of the group carry: a "clean" and an
    "explicit" edition are as long and print the same, and the matcher, asked
    song by song, made such a copy of both. Of editions none of which is
    exact the nearest says nothing: "Purple Rain", half a second a file off
    the album 466 releases carry, a third off its Dolby Atmos mix. A place
    editions carried alike answer differently is the matcher's: no coin is
    tossed;
  - and so is a place whose track is of another version than the file, or whose
    file's title names another song of the edition (two files' tags traded).

A function of the files, the album's group and MusicBrainz's rows alone: never
of what a file was bound to before, so a pass that finds the same says the
same, whichever artist's it is. The matcher's writers (content.apply_artist,
content.canonicalize_trackonly) leave the files it answers to it, and
`settle` puts it on the copies no plan of theirs holds.
"""
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Set, Tuple

import psycopg2.extras

from canon import versions
from canon.content import _PRUNE_STALE_BINDINGS, _bind, _norm
from canon.occurrence import TRACK_LENGTH_FIT_S
from db_pool import db_query, transaction

MIN_FILES = 3
# Measured on a real library's 2,070 whole copies (2026-12-27): 1,084 lie
# within 0.02 s a file of their nearest edition, 121 between that and 0.1; the
# lengths people typed in, to the second, begin after it
EXACT_S = 0.1
WITHIN_S = 0.02
COPIES_AT_ONCE = 100        # their groups' editions, read for one statement
_TABLES = ("media_files", "hqp_library_files")


def _song(col: str) -> str:
    """A title without what its brackets say of the take."""
    return _norm(rf"regexp_replace({col}, '\s*[\(\[][^\(\)\[\]]*[\)\]]', ' ', 'g')")


def _files(table: str) -> str:
    gone = "" if table != "media_files" else f"""
     WHERE x.absent_since IS NULL OR NOT EXISTS (
           SELECT 1 FROM media_files y
            WHERE y.album_variant_id = x.album_variant_id AND y.absent_since IS NULL AND y.track_number = x.track_number
              AND (coalesce(y.disc_number, 1) = coalesce(x.disc_number, 1)
                   OR y.created_at >= x.absent_since
                      AND abs(y.duration_seconds - x.duration_seconds) <= {TRACK_LENGTH_FIT_S}))"""
    return f"""
    SELECT a.v, '{table}' AS tbl, x.id, x.track_id, coalesce(x.disc_number, 1) AS d, x.track_number AS n,
           x.duration_seconds::float AS dur, coalesce(nullif(x.raw_track_name, ''), t.title) AS title
      FROM asked a JOIN {table} x ON x.album_variant_id = a.v JOIN tracks t ON t.id = x.track_id{gone}"""


_STANDING_SQL = f"""
WITH asked AS MATERIALIZED (
    SELECT av.id AS v, coalesce(q.rg, al.musicbrainz_id) AS rg
      FROM (SELECT id FROM album_variants WHERE id = ANY(%(copies)s::int[])
            UNION SELECT id FROM album_variants WHERE album_id = ANY(%(albums)s::uuid[])) it
      JOIN album_variants av ON av.id = it.id AND NOT av.positional_bound
      JOIN albums al ON al.id = av.album_id AND NOT al.loose
      LEFT JOIN unnest(%(albums)s::uuid[], %(groups)s::uuid[]) q(album, rg) ON q.album = al.id
     WHERE q.rg IS NOT NULL
        OR (al.musicbrainz_id IS NOT NULL AND al.mb_match_confidence IS DISTINCT FROM 'ai')),
f AS MATERIALIZED ({" UNION ALL ".join(map(_files, _TABLES))}),
c AS MATERIALIZED (
    SELECT f.v, a.rg, count(*) AS n, count(DISTINCT f.d) = 1 AS one_disc, min(f.d) AS d, array_agg(DISTINCT f.d) AS discs
      FROM f JOIN asked a ON a.v = f.v GROUP BY f.v, a.rg
    HAVING count(*) >= {MIN_FILES} AND count(*) = count(DISTINCT (f.d, f.n))
       AND bool_and(f.n IS NOT NULL AND f.dur IS NOT NULL)),
g AS MATERIALIZED (
    SELECT rg.gid AS rg, rl.id AS rel, md.id AS med, md.position AS d, mt.position AS n, mt.id AS track,
           mt.recording, coalesce(mt.length, rec.length) / 1000.0 AS len
      FROM (SELECT DISTINCT rg FROM c) x JOIN mb_release_group rg ON rg.gid = x.rg
      JOIN mb_release rl ON rl.release_group = rg.id AND (rl.status IS NULL OR rl.status NOT IN (3, 4))
      JOIN mb_medium md ON md.release = rl.id
      JOIN mb_track mt ON mt.medium = md.id AND NOT coalesce(mt.is_data_track, FALSE)
      LEFT JOIN mb_recording rec ON rec.id = mt.recording),   -- one a slice did not bring is a place, and no fit
carried AS MATERIALIZED (SELECT rg, recording, count(DISTINCT rel) AS releases FROM g GROUP BY rg, recording),
e AS MATERIALIZED (
    SELECT c.v, c.n, g.rel, CASE WHEN c.one_disc THEN g.med END AS med, bool_and(NOT c.one_disc OR g.d = c.d) AS own,
           sum(abs(g.len - f.dur)) AS off
      FROM c JOIN g ON g.rg = c.rg AND (c.one_disc OR g.d = ANY(c.discs))
      LEFT JOIN f ON f.v = c.v AND f.n = g.n AND (c.one_disc OR f.d = g.d)
       AND abs(g.len - f.dur) <= {TRACK_LENGTH_FIT_S}
     GROUP BY c.v, c.n, g.rel, CASE WHEN c.one_disc THEN g.med END
    HAVING count(*) = c.n AND count(f.id) = c.n),
p AS MATERIALIZED (
    SELECT e.v, e.rel, e.med, f.tbl, f.id, f.track_id, rec.gid AS recording, k.releases, {_song('f.title')} AS song,
           {_song('mt.name')} AS printed, {_song('rec.name')} AS named,
           ({_norm('f.title')} IN ({_norm('mt.name')}, {_norm('rec.name')})) AS so_titled,
           {versions.same('o', 'r', 'abs(g.len - f.dur)')} AS same_version
      FROM e JOIN g ON g.rel = e.rel AND (e.med IS NULL OR g.med = e.med)
      JOIN c ON c.v = e.v AND (c.one_disc OR g.d = ANY(c.discs))
      JOIN f ON f.v = e.v AND f.n = g.n AND (c.one_disc OR f.d = g.d)
      JOIN carried k ON k.rg = g.rg AND k.recording = g.recording
      JOIN mb_track mt ON mt.id = g.track JOIN mb_medium md ON md.id = g.med
      JOIN mb_recording rec ON rec.id = g.recording
      JOIN mb_release rl ON rl.id = g.rel JOIN mb_release_group rg ON rg.id = rl.release_group
      JOIN album_variants av ON av.id = e.v JOIN albums al ON al.id = av.album_id
     CROSS JOIN LATERAL (SELECT f.title) t(title)
     CROSS JOIN LATERAL (SELECT {versions.of_file(album='al')} OFFSET 0) o
     CROSS JOIN LATERAL (SELECT {versions.claims('mt.name')} AS claims,
                                {versions.says("concat_ws(' ', rec.name, rec.comment, mt.name, md.name)")}
                                | {versions.release_says('rl', 'rg')} AS says OFFSET 0) r),
its AS (    -- of the editions with the fewest tracks of another version, those of the copy's own disc number
    SELECT * FROM (
        SELECT x.*, rank() OVER (PARTITION BY x.v ORDER BY x.others, NOT x.own) AS r FROM (
            SELECT e.*, count(*) FILTER (WHERE p.so_titled) AS titled, sum(p.releases) AS carried,
                   count(*) FILTER (WHERE NOT p.same_version) AS others
              FROM e JOIN p ON p.v = e.v AND p.rel = e.rel AND p.med IS NOT DISTINCT FROM e.med
             GROUP BY e.v, e.n, e.rel, e.med, e.own, e.off) x) y WHERE r = 1),
best AS (
    SELECT * FROM (SELECT x.*, rank() OVER (PARTITION BY v ORDER BY titled DESC, carried DESC) AS t
                     FROM (SELECT its.*, min(off) OVER (PARTITION BY v) AS least FROM its) x
                    WHERE least > {EXACT_S} * n OR off <= least + {WITHIN_S} * n) y WHERE t = 1)
SELECT p.v AS copy, (SELECT album_id::text FROM album_variants WHERE id = p.v) AS album, p.tbl, p.id, p.track_id::text AS track, min(p.recording::text) AS recording
  FROM best b JOIN p ON p.v = b.v AND p.rel = b.rel AND p.med IS NOT DISTINCT FROM b.med
 GROUP BY p.v, p.tbl, p.id, p.track_id
HAVING count(DISTINCT p.recording) = 1 AND bool_and(p.same_version)
   AND NOT bool_or(p.song NOT IN (p.printed, p.named) AND EXISTS (
           SELECT 1 FROM p x WHERE x.v = p.v AND x.rel = p.rel AND x.med IS NOT DISTINCT FROM p.med
              AND x.id <> p.id AND p.song IN (x.printed, x.named)))
 ORDER BY p.v, p.tbl, p.id"""


def standing(cur, copies: Iterable[int] = (), albums: Optional[Dict[str, Optional[str]]] = None) -> List[dict]:
    """The files an edition answers, of the `copies` and of every copy of the
    `albums` ({album: the group a plan found it, None where it is to be read
    against the one it holds}): [{copy, album, tbl, id, track, recording}]."""
    albums = albums or {}
    copies = sorted(copies)
    if not copies and not albums:
        return []
    cur.execute(_STANDING_SQL, {"copies": copies, "albums": list(albums), "groups": list(albums.values())})
    return cur.fetchall()


def answered(rows: Iterable[dict]) -> Dict[str, List[int]]:
    """{table: its files among `rows`}: those the matcher's writers leave."""
    out: Dict[str, List[int]] = {table: [] for table in _TABLES}
    for r in rows:
        out[r["tbl"]].append(r["id"])
    return out


def write(cur, rows: List[dict]) -> Tuple[dict, Set[str]]:
    """The recordings of `rows` (standing) on their files, and the bindings of
    the tracks they are on, this node's of what no file carries any more gone.
    Returns its counts and the artists of the files it wrote; nothing is
    written where all of it stands."""
    st: Counter = Counter()
    moved: set = set()
    by_table: Dict[str, list] = defaultdict(list)
    for r in rows:
        by_table[r["tbl"]].append((r["id"], r["recording"]))
    for table, files in by_table.items():
        cur.execute(f"""UPDATE {table} f SET recording_mbid = x.rec
                          FROM unnest(%(ids)s::int[], %(recs)s::uuid[]) x(id, rec)
                         WHERE f.id = x.id AND f.recording_mbid IS DISTINCT FROM x.rec
                        RETURNING f.track_id::text AS track_id""",
                    {"ids": [i for i, _r in files], "recs": [r for _i, r in files]})
        st["files"] += cur.rowcount
        moved.update(r["track_id"] if isinstance(r, dict) else r[0] for r in cur.fetchall())
    artists: Set[str] = set()
    if moved:
        cur.execute(_PRUNE_STALE_BINDINGS, {"tracks": sorted(moved)})
        st["pruned"] += cur.rowcount
        cur.execute("SELECT DISTINCT artist_id::text AS id FROM track_artists "
                    "WHERE track_id = ANY(%s::uuid[]) AND role = 'primary'", (sorted(moved),))
        artists = {r["id"] if isinstance(r, dict) else r[0] for r in cur.fetchall()}
    st["bound"] += _bind(cur, [(r["recording"], r["track"]) for r in rows])
    return dict(st), artists


def settle(copies: List[int]) -> Tuple[dict, Set[str]]:
    """The rule over `copies`, against the groups their albums hold: what no
    plan of the matcher's writes — a copy of an album it did not verify, or of
    another artist's (a compilation), and one a later tier gave its group.
    Returns its counts and the artists of the files it wrote, who are due
    again: the editions of their albums and the deal of their cards read the
    recordings before it."""
    st: Counter = Counter()
    artists: Set[str] = set()
    for i in range(0, len(copies), COPIES_AT_ONCE):
        with transaction(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            got, whose = write(cur, standing(cur, copies[i:i + COPIES_AT_ONCE]))
        st.update(got)
        artists |= whose
    return dict(st), artists


def wake() -> dict:
    """The artists of the files an edition says are other recordings than they
    are bound to, due again: their pass writes them, with all that follows a
    recording. {copies: those with such a file, artists: those made due}."""
    copies = [r["id"] for r in db_query("SELECT id FROM album_variants WHERE NOT positional_bound ORDER BY id")]
    st: Counter = Counter()
    for i in range(0, len(copies), COPIES_AT_ONCE):
        with transaction(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            rows = standing(cur, copies[i:i + COPIES_AT_ONCE])
            for table in _TABLES:
                its = [r for r in rows if r["tbl"] == table]
                cur.execute(f"""
                    WITH other AS (
                        SELECT f.track_id, f.album_variant_id FROM unnest(%(ids)s::int[], %(recs)s::uuid[]) x(id, rec)
                          JOIN {table} f ON f.id = x.id AND f.recording_mbid IS DISTINCT FROM x.rec),
                    due AS (
                        UPDATE artists ar SET last_mb_sync = NULL
                         WHERE ar.last_mb_sync IS NOT NULL AND ar.id IN (
                               SELECT ta.artist_id FROM other JOIN track_artists ta
                                   ON ta.track_id = other.track_id AND ta.role = 'primary') RETURNING 1)
                    SELECT (SELECT count(DISTINCT album_variant_id) FROM other) AS copies,
                           (SELECT count(*) FROM due) AS artists""",
                            {"ids": [r["id"] for r in its], "recs": [r["recording"] for r in its]})
                st.update(cur.fetchone())
    return dict(st)
