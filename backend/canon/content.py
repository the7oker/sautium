"""Album-centric MB normalization (Ф3) — recording-centric, SQL-pushed, cascaded.

Per artist, in essentially ONE Postgres query per pass: match owned tracks → MB
**recordings** (the release-independent song identity = exactly our `tracks`
notion) by EXACT normalized-title+duration (a hash join — fast bulk) then FUZZY
only for the leftover. From the matched recordings we derive each album's
release-group (album canon) and the artist's MBID(s); the recording gid is the
track-norm (sync win). Content-based → resolves freely-named (vinyl) albums.

**Progressive distillation (cascade):** a strict cheap pass runs on everything;
each later pass re-matches only the unverified RESIDUE with looser parameters,
each targeting a failure mode (short ambient/EP vs the min gate; live/remaster
duration drift; title-only). The expensive passes touch only what's left. Floor =
"not in MB" (demos/bootlegs) — distilled toward, not broken.

The artist's candidate recordings are materialised ONCE into a session TEMP TABLE
(`_recs`) so the cascade's passes reuse them instead of re-scanning mb_recording
(39M) each time. Heavy matching runs in SQL, never Python (CLAUDE.md). Local-only.
Read-only `resolve_artist`; apply is separate. Indexes: `mb_recording(artist_credit)`,
`mb_recording(gid)`, `mb_track(recording)`, `mb_artist(lower(name))`.
"""
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

import psycopg2.extras
from sqlalchemy import text as _sql

import mb_backend as mb
from database import SessionLocal
from album_identity import dir_disc as _dir_disc
from db_pool import db_execute, db_query, db_query_one, get_conn, transaction
from discography import base_title, fold_group_rows
import mb_answers
from canon import confirm, versions
from canon.genres import materialize_artists_genres
from canon.occurrence import TRACK_LENGTH_FIT_S
from canon.match import (ANOTHERS_SONGS, SPECIAL_PURPOSE_ARTISTS, _candidates, _exact_mbids, bearers, match_whole_gids,
                         _name_exact_gids, _own_spellings, names_nobody, part_mbids, registered_whole, respelt_whole)
from desktop.p2p.mb_slice_queries import name_spellings
from canon.identity import AUTHORED_ELSEWHERE, recanonicalize_artist
from canon.split import normalize_compound_artist
from record_sig import MATCHER_VERSION
from release_groups import edition_clusters, release_group_cluster
from transliterate import latinize
from uuid_utils import artist_uuid, normalize

logger = logging.getLogger(__name__)

_NO_DUR = 9999     # duration tolerance that effectively ignores duration (title-only)

# A recording bound from this node's own files outranks a different binding
# a peer's seal brought (track_mbids.imported): first-writer-wins let any
# sealed claim hold a recording for good. The seal guard clears the peer's
# seal as the row changes hands; this node signs its own binding later. An
# imported row that says the same is left as it came. This node's own row of
# an older matcher is the current matcher's to restate (record_sig.
# MATCHER_VERSION): the canon's re-derive moves it, and the guard sheds its seal.
_LOCAL_BINDING_WINS = """
    ON CONFLICT (recording_mbid) DO UPDATE SET
        track_id = EXCLUDED.track_id, confidence = EXCLUDED.confidence,
        matcher_version = EXCLUDED.matcher_version, imported = FALSE
    WHERE (track_mbids.imported OR track_mbids.matcher_version < EXCLUDED.matcher_version)
      AND (track_mbids.track_id, track_mbids.confidence, track_mbids.matcher_version)
          IS DISTINCT FROM (EXCLUDED.track_id, EXCLUDED.confidence, EXCLUDED.matcher_version)"""

# What bind_owned_recordings, which binds from what the files already carry,
# may replace: a peer's binding, never this node's own — the files' recording
# says nothing of which matcher stamped it, so restating an own row would
# relabel an older matcher's binding as the current one's.
_FILES_BINDING_WINS = """
    ON CONFLICT (recording_mbid) DO UPDATE SET
        track_id = EXCLUDED.track_id, confidence = EXCLUDED.confidence,
        matcher_version = EXCLUDED.matcher_version, imported = FALSE
    WHERE track_mbids.imported
      AND (track_mbids.track_id, track_mbids.confidence, track_mbids.matcher_version)
          IS DISTINCT FROM (EXCLUDED.track_id, EXCLUDED.confidence, EXCLUDED.matcher_version)"""

# This node's own bindings of the tracks an apply just bound that no file of
# the track carries any more (CANON-CLASSICAL-DESIGN §5.2): an earlier pass's
# binding a later one moved. A track two files bind to two recordings keeps
# both; an away copy's file still counts.
_PRUNE_STALE_BINDINGS = """
    DELETE FROM track_mbids tm
     WHERE tm.track_id = ANY(%(tracks)s::uuid[]) AND NOT tm.imported
       AND NOT EXISTS (SELECT 1 FROM media_files f
                        WHERE f.track_id = tm.track_id AND f.recording_mbid = tm.recording_mbid)
       AND NOT EXISTS (SELECT 1 FROM hqp_library_files f
                        WHERE f.track_id = tm.track_id AND f.recording_mbid = tm.recording_mbid)"""

# A cascade binding of this node's of an older matcher that its artist's pass
# under this release's matcher did not state again (_LOCAL_BINDING_WINS
# restates every one it confirms): no word of the current matcher, so it and
# its files' stamps go, and the file's identity is its tag's reading
# (canon.occurrence.file_identity) — the cascade of the artist its tag names
# asks it afresh (CANON-SYNC-1 Q3: Get Lucky, bound by matcher 1 to a cover,
# goes back to Daft Punk). The positional pass's bindings are its own
# methodology's and are asked again by their own inputs (positional_asked).
# An MBID the canon writes onto a row is taken from the row holding it only
# where that row names no owned file any more: two rows that both still do
# are the file identity's to tell apart (its reading moves the files, and
# occurrence._hand_on_facts the MBIDs with them), never the canon's to
# swap back and forth on every pass.
_HOLDER_NAMES_NO_FILE = """
     WHERE NOT EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                        WHERE ta.artist_id = artist_mbids.artist_id AND ta.role = 'primary')"""

_UNCONFIRMED_BINDINGS = """
    WITH gone AS (
        DELETE FROM track_mbids tm
         WHERE NOT tm.imported AND tm.confidence = 'overlap_verified'
           AND tm.matcher_version < %(mv)s
           AND tm.track_id IN (SELECT ta.track_id FROM track_artists ta
                                WHERE ta.role = 'primary' AND ta.artist_id = ANY(%(ids)s::uuid[]))
           -- only what the pass's plan weighed: an album the positional tier
           -- bound, or one left to a later pass as still arriving, keeps its own
           AND NOT EXISTS (SELECT 1 FROM owned_files f JOIN album_variants av ON av.id = f.album_variant_id
                            WHERE f.track_id = tm.track_id
                              AND (av.positional_bound OR av.album_id = ANY(%(held)s::uuid[])))
           -- as does a file that carries it on another's album (a compilation, a
           -- guest's song): the cascade weighs an artist's own albums, and only
           -- the track layer every file of his
           AND (%(every_file)s OR NOT EXISTS (
                SELECT 1 FROM owned_files f JOIN album_variants av ON av.id = f.album_variant_id
                  JOIN albums al ON al.id = av.album_id AND NOT al.loose
                 WHERE f.track_id = tm.track_id AND f.recording_mbid = tm.recording_mbid
                   AND NOT EXISTS (SELECT 1 FROM album_artists aa JOIN track_artists o
                                       ON o.artist_id = aa.artist_id AND o.role = 'primary' AND o.track_id = f.track_id
                                    WHERE aa.album_id = al.id AND aa.role = 'primary')))
        RETURNING tm.recording_mbid, tm.track_id),
    m AS (UPDATE media_files f SET recording_mbid = NULL FROM gone g
           WHERE f.track_id = g.track_id AND f.recording_mbid = g.recording_mbid RETURNING 1),
    h AS (UPDATE hqp_library_files f SET recording_mbid = NULL FROM gone g
           WHERE f.track_id = g.track_id AND f.recording_mbid = g.recording_mbid RETURNING 1)
    SELECT (SELECT count(*) FROM gone) AS bindings,
           (SELECT count(*) FROM m) + (SELECT count(*) FROM h) AS files"""

# Cascade passes (cheap→specialised), each re-tried only on the prior residue:
#   (label, exact_dur_tol, fuzzy_dur_tol, fuzzy_sim, min_matched, coverage_frac, cap_min_to_ntracks)
# cap=True lets a single tight (title+duration) match verify a 1-track album
# (min(minm, ntracks); on a title merely alike only for who the artist is
# already: _verify); cap=False keeps minm as a hard floor so the loosest
# title-only pass never verifies a 1-track album on one unanchored match.
# Exact and fuzzy carry SEPARATE duration tolerances — "weaker name ⇒ tighter
# timing" (Valerii): an exact title plus edition/remaster drift is safe at ±25,
# a fuzzy title is not; duration tolerances serve CLEAN material (edition drift,
# MB's own length imprecision — measured: only 89% of accepted matches sit
# within ±2s), never vinyl.
_CASCADE = [
    ("strict",   8,       8,       0.50, 3, 0.60, True),   # bulk: exact-ish title + tight duration
    ("short",    8,       8,       0.50, 2, 0.60, True),   # short ambient/EP vs the min-3 gate (reuses strict)
    ("wide-dur", 25,      10,      0.45, 2, 0.55, True),   # edition/remaster drift: exact ±25, fuzzy ±10
    ("title",    _NO_DUR, _NO_DUR, 0.58, 2, 0.55, False),  # title-only → need >=2 (no 1-track on one loose match)
    # guest-heavy: OSTs/splits where vocal cuts are credited to OTHER artists in
    # MB while the tags credit the composer — his coverage ceiling sits below the
    # fracs above (Terminator: 6 scoreable of 11 = 0.545). Low frac, but a HARD
    # min of 4 duration-anchored matches (cap=False) — never verifies small albums.
    ("guest-heavy", 10,   10,      0.50, 4, 0.40, False),
]


# The widest a timed pass lets a file's length be from its recording's, on an
# exact title and on a close one: what a file is stamped with, whichever pass
# verified its album. The title pass proves who the artist is; which take of
# the song the file holds, a title does not say.
_STAMP_TOL, _STAMP_FTOL = next((dur, fdur) for label, dur, fdur, *_rest in _CASCADE if label == "wide-dur")


def _norm(col: str) -> str:
    # Unicode-safe: keep alnum (incl Cyrillic/accented); punctuation → space so
    # "Part 1-5" → "part 1 5" (not "15"); then collapse + trim. Composed first
    # (NFC, as uuid_utils.normalize_key): a tag taken from a Mac's file name
    # holds its accents as marks of their own, which are no alnum, and Hangul
    # as single letters. A title of marks alone holds no word to compare: it is
    # itself ("?" is "?", never "*").
    return (f"coalesce(nullif(btrim(regexp_replace(lower(btrim(normalize({col}, NFC))),'[^[:alnum:]]+',' ','g')), ''),"
            f" btrim(normalize({col}, NFC)), '')")


# The mix a title names in brackets, without the word for it: "paul oakenfold"
# of "Song (Kilnworks Remix)", NULL where none is named ("Song (Remix)").
_MIX_WORDS = r"re-?mix|re-?mixed|rmx|mix|dub|re-?edit|edit|re-?work|re-?worked|vip|bootleg"
_MIX_DRIFT_S = 2     # how far two cuts named otherwise may be apart and still be one


def _mix(col: str) -> str:
    named = rf"substring(lower({col}) from '[\(\[]([^()\[\]]*\m(?:{_MIX_WORDS})\M[^()\[\]]*)[\)\]]')"
    whose = rf"regexp_replace({named}, '\m(?:{_MIX_WORDS}|by)\M', ' ', 'g')"
    return f"nullif({_norm(whose)}, '')"


def _other_mix(a: str, b: str, apart: str) -> str:
    """Two titles that each name a mix, and different ones, are two
    recordings of one song however alike they read ("(A Remix)", "(B
    Remix)"), unless they last alike (L5). `apart` is the seconds between
    them, NULL where MusicBrainz has no length: then the names alone say."""
    return (f"({a} IS NOT NULL AND {b} IS NOT NULL AND similarity({a}, {b}) < 0.4 "
            f"AND position({a} in {b}) = 0 AND position({b} in {a}) = 0 "
            f"AND coalesce({apart} > {_MIX_DRIFT_S}, TRUE))")


# Which of the tracks whose files carry a recording has its binding, which is
# one track's. Whatever came first: two nodes with the same files must agree.
# The track whose artist holds an MBID the recording is credited to, by more
# than a name near it; then the one titled as the recording is, then as one of
# its releases prints it; the one nearest to its length; the least id. Over a
# track `t` and an mb_recording `m`.
_CLAIM_ORDER = f"""
    EXISTS (SELECT 1 FROM track_artists ta
              JOIN artist_mbids am ON am.artist_id = ta.artist_id AND am.confidence <> 'name_fuzzy'
              JOIN mb_artist ma ON ma.gid = am.mbid
              JOIN mb_artist_credit_name cn ON cn.artist = ma.id AND cn.artist_credit = m.artist_credit
             WHERE ta.track_id = t.id AND ta.role = 'primary') DESC,
    coalesce({_norm('t.title')} = {_norm('m.name')}, FALSE) DESC,
    EXISTS (SELECT 1 FROM mb_track mt WHERE mt.recording = m.id AND {_norm('mt.name')} = {_norm('t.title')}) DESC,
    (SELECT min(abs(f.duration_seconds - m.length / 1000.0)) FROM owned_files f
      WHERE f.track_id = t.id AND f.recording_mbid = m.gid) NULLS LAST,
    t.id"""

# The bindings a pass states ([(recording, track)], the files stamped), under
# this release's matcher: over a peer's and this node's own of an older one, as
# _LOCAL_BINDING_WINS; beside one this matcher made, _CLAIM_ORDER says whose.
_BIND_SQL = f"""
WITH claim AS (SELECT DISTINCT c.rec, c.track FROM unnest(%(recs)s::uuid[], %(tracks)s::uuid[]) AS c(rec, track)),
rival AS (
    SELECT rec, track FROM claim
    UNION
    SELECT tm.recording_mbid, tm.track_id FROM claim c JOIN track_mbids tm ON tm.recording_mbid = c.rec
     WHERE NOT tm.imported AND tm.matcher_version >= %(mv)s),
held_by AS (
    SELECT DISTINCT ON (r.rec) r.rec, r.track
      FROM (SELECT rec, track, count(*) OVER (PARTITION BY rec) > 1 AS contested FROM rival) r
      JOIN tracks t ON t.id = r.track
      LEFT JOIN mb_recording m ON r.contested AND m.gid = r.rec
     ORDER BY r.rec, {_CLAIM_ORDER})
INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version)
SELECT rec, track, 'overlap_verified', %(mv)s FROM held_by
    ON CONFLICT (recording_mbid) DO UPDATE SET
        track_id = EXCLUDED.track_id, confidence = EXCLUDED.confidence,
        matcher_version = EXCLUDED.matcher_version, imported = FALSE
    WHERE (track_mbids.imported OR track_mbids.matcher_version < EXCLUDED.matcher_version
           OR track_mbids.confidence = 'overlap_verified')
      AND (track_mbids.track_id, track_mbids.confidence, track_mbids.matcher_version)
          IS DISTINCT FROM (EXCLUDED.track_id, EXCLUDED.confidence, EXCLUDED.matcher_version)"""


def _numbers(col: str) -> str:
    """title_numbers of a title that can hold one: a digit, or a movement's
    numeral with its point. Seven in eight hold neither, and over an artist's
    whole catalogue the function costs what all else of a row does."""
    return f"CASE WHEN lower({col}) ~ '[0-9]|[ivx]\\.' THEN title_numbers({col}) ELSE ARRAY[]::text[] END"


# Materialise the candidate artist(s)' recordings into a session temp table once.
# What MusicBrainz says is read of the versions the files claim alone (_load_recs):
# nothing else of `says` is ever weighed (versions.same), and most files claim none.
_CLAIMED = "%(claimed)s"
_RECS_SQL = f"""
CREATE TEMP TABLE _recs AS
WITH cand AS (SELECT id, gid FROM mb_artist WHERE gid = ANY(%(cands)s::uuid[])),
cand_credit AS (
    SELECT DISTINCT acn.artist_credit, c.gid::text AS artist_mbid
    FROM cand c JOIN mb_artist_credit_name acn ON acn.artist = c.id
),
named AS (
SELECT rec.id, rec.gid::text AS rec_mbid, cc.artist_mbid,
       {_norm('rec.name')} AS rname, rec.length, {_numbers('rec.name')} AS nums, {_mix('rec.name')} AS mix,
       {versions.says("concat_ws(' ', rec.name, rec.comment)", _CLAIMED)} AS says, {versions.claims('rec.name')} AS claims
FROM mb_recording rec JOIN cand_credit cc ON cc.artist_credit = rec.artist_credit
UNION
-- per-release TRACK variants: identity stays the recording, only the matchable
-- NAME or LENGTH comes from the track — a regional/romanized retitle, or a
-- track MusicBrainz times apart from its recording (CANON-CLASSICAL-DESIGN
-- §12.7: Polarity's "The Elder", 405 s as a track and 396.5 s as a recording),
-- so a file fits by either. The differs-filter keeps just the rows that add
-- information: most tracks carry the recording's name, and a length within a
-- second of it changes no pass's verdict. A recording credited to none of the
-- candidates is information however alike the names: the first arm never
-- holds it (CANON-COST-2 §2.3: Nonesuch's "Music for 18 Musicians", its
-- tracks credited to Steve Reich, its recordings to Steve Reich and Musicians)
SELECT rec.id, rec.gid::text, cc.artist_mbid,
       {_norm('mt.name')}, coalesce(mt.length, rec.length), {_numbers('mt.name')}, {_mix('mt.name')},
       {versions.says("concat_ws(' ', rec.name, rec.comment, mt.name)", _CLAIMED)}, {versions.claims('mt.name')}
FROM mb_track mt
JOIN cand_credit cc ON cc.artist_credit = mt.artist_credit
JOIN mb_recording rec ON rec.id = mt.recording
WHERE {_norm('mt.name')} <> {_norm('rec.name')}
   OR (mt.length IS NOT NULL AND (rec.length IS NULL OR abs(mt.length - rec.length) >= 1000))
   OR NOT EXISTS (SELECT 1 FROM cand_credit c2 WHERE c2.artist_credit = rec.artist_credit)
),
on_release AS (   -- what the releases they stand on say of them, where a file claims a version their own names leave out
    SELECT DISTINCT mt.recording, md.release, {versions.says("concat_ws(' ', mt.name, md.name)", _CLAIMED)} AS says
      FROM (SELECT DISTINCT id FROM named WHERE says <> {_CLAIMED}) n
      JOIN mb_track mt ON mt.recording = n.id JOIN mb_medium md ON md.id = mt.medium
     WHERE {_CLAIMED} <> 0
),
releases AS MATERIALIZED (   -- each read once, not for every recording on it
    SELECT rl.id, {versions.release_says(claimed=_CLAIMED)} AS says
      FROM (SELECT DISTINCT release FROM on_release) d
      JOIN mb_release rl ON rl.id = d.release JOIN mb_release_group g ON g.id = rl.release_group
),
heard AS (
    SELECT o.recording, bit_or(o.says | w.says) AS says
      FROM on_release o JOIN releases w ON w.id = o.release
     GROUP BY o.recording
)
SELECT n.id, n.rec_mbid, n.artist_mbid, n.rname, n.length, n.nums, n.mix, n.claims, n.says | coalesce(h.says, 0) AS says
  FROM named n LEFT JOIN heard h ON h.recording = n.id
"""

# The versions the files asked claim (canon.versions), as bits
_CLAIMED_SQL = f"""
SELECT coalesce(bit_or(x.claims), 0) AS bits
  FROM (SELECT {versions.of_file()}
          FROM owned_files f
          JOIN tracks t ON t.id = f.track_id
          JOIN album_variants av ON av.id = f.album_variant_id
          JOIN albums a ON a.id = av.album_id
         WHERE {{asked}}) x"""
_CLAIMED_BY_HIS = _CLAIMED_SQL.format(asked="f.track_id IN (SELECT ta.track_id FROM track_artists ta "
                                            "WHERE ta.artist_id = %(artist)s::uuid AND ta.role = 'primary')")
_CLAIMED_ON_ALBUMS = _CLAIMED_SQL.format(asked="a.id = ANY(%(albums)s::uuid[])")


# What a copy's songs are called on the releases of its own name (versions.mostly)
_CALLED = "coalesce((SELECT c.bits FROM _called c WHERE c.variant = av.id), 0)"
_CALLED_TABLE = "CREATE TEMP TABLE _called (variant int PRIMARY KEY, bits int NOT NULL)"
_RECS_DROP = "DROP TABLE IF EXISTS _recs; DROP TABLE IF EXISTS _called"
_CALLED_SQL = f"""
INSERT INTO _called
WITH tag AS (
    SELECT DISTINCT v.variant, f_unaccent({_norm('v.name')}) AS name
      FROM unnest(%(variants)s::int[], %(names)s::text[]) AS v(variant, name)),
rel AS MATERIALIZED (   -- each name folded once, not for every tag
    SELECT rl.id, f_unaccent({_norm('rl.name')}) AS name, f_unaccent({_norm('g.name')}) AS group_name
      FROM mb_release rl JOIN mb_release_group g ON g.id = rl.release_group
     WHERE rl.id = ANY(%(releases)s::int[]) AND (rl.status IS NULL OR rl.status NOT IN (3, 4)))
SELECT x.variant, bit_or(x.bits)
  FROM (SELECT tag.variant, {versions.mostly(versions.claims('mt.name'))} AS bits
          FROM rel
          JOIN tag ON tag.name IN (rel.name, rel.group_name)
          JOIN mb_medium md ON md.release = rel.id
          JOIN mb_track mt ON mt.medium = md.id
         GROUP BY tag.variant, rel.id) x
 WHERE x.bits <> 0 GROUP BY x.variant"""


def _load_recs(cur, cands: list, artist_id, albums: Optional[list] = None) -> None:
    """The candidates' recordings (_recs) for the artist's files, or, asked for
    some `albums` alone, for every file of theirs, indexed, and what the
    releases his copies are named after call their songs (_called). _recs in
    one statement: rows updated before the indexes are built leave them out of
    use for the rest of the transaction."""
    asked = {"artist": str(artist_id), "albums": albums}
    cur.execute(_CLAIMED_BY_HIS if albums is None else _CLAIMED_ON_ALBUMS, asked)
    claimed = cur.fetchone()["bits"]
    cur.execute(_RECS_DROP)
    cur.execute(_RECS_SQL, {"cands": cands, "claimed": claimed})
    cur.execute("CREATE INDEX ON _recs (rname)")                       # exact (=)
    cur.execute("CREATE INDEX ON _recs USING gin (rname gin_trgm_ops)")  # fuzzy (%)
    cur.execute(_CALLED_TABLE)
    # by their ids: over a join with _recs the planner reads mb_medium and mb_release whole
    cur.execute("SELECT DISTINCT md.release FROM mb_track mt JOIN mb_medium md ON md.id = mt.medium "
                "WHERE mt.recording = ANY(ARRAY(SELECT id FROM _recs WHERE claims <> 0))")
    releases = [r["release"] for r in cur.fetchall()]
    if not releases:
        return
    cur.execute("""SELECT DISTINCT av.id AS variant, coalesce(av.raw_title, a.title) AS tag
                     FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                     JOIN album_variants av ON av.id = f.album_variant_id JOIN albums a ON a.id = av.album_id
                    WHERE ta.artist_id = %(artist)s::uuid AND ta.role = 'primary'
                      AND (%(albums)s::uuid[] IS NULL OR a.id = ANY(%(albums)s::uuid[]))""", asked)
    names = [(r["variant"], n) for r in cur.fetchall() if r["tag"] for n in {r["tag"], base_title(r["tag"])}]
    cur.execute(_CALLED_SQL, {"variants": [v for v, _n in names], "names": [n for _v, n in names], "releases": releases})


# The album group's own tracks — the rule "a copy MusicBrainz grouped takes its
# group's recordings before any other" (CANON-COST-2 §3.2–§3.3), whatever the
# recording's credit. One producer and one fit for the cascade's re-pick (which
# materialises the producer once per album into _gtracks, indexed as _recs is)
# and the track layer's per-file stamp: every track of the group's releases but
# bootlegs and pseudo-releases, with its name as the cascade compares names, its
# numbers, its mix, its length (the track's, else the recording's), its position and both
# credits. `{rg}` is the group's MBID.
_GROUP_TRACKS_SQL = f"""
    SELECT rec.id AS rid, rec.gid::text AS rec_mbid, {_norm('mt.name')} AS nt,
           title_numbers(mt.name) AS nums, {_mix('mt.name')} AS mix, coalesce(mt.length, rec.length) AS len,
           {versions.claims('mt.name')} AS claims,
           {versions.says("concat_ws(' ', rec.name, rec.comment, mt.name, md.name)")} | {versions.release_says()} AS says,
           md.position AS disc, mt.position AS pos, mt.artist_credit AS tac, rec.artist_credit AS rac
      FROM mb_release_group g
      JOIN mb_release rl ON rl.release_group = g.id
       AND (rl.status IS NULL OR rl.status NOT IN (3, 4))
      JOIN mb_medium md ON md.release = rl.id
      JOIN mb_track mt ON mt.medium = md.id
      JOIN mb_recording rec ON rec.id = mt.recording
     WHERE g.gid = {{rg}}"""
# A group track `{g}` fits an owned title `{o}` (ntitle, nums, dur) under the
# asking layer's gate: the exact title within {tol}, a close one (pg_trgm's %%,
# the session's threshold) within {ftol} whose numbers agree and which names no
# other mix. A group track with no length fits by its title alone, as a
# lengthless _recs row does.
_GROUP_FIT = {
    "exact": ("{g}.nt = {o}.ntitle AND ({g}.len IS NULL OR abs({g}.len / 1000.0 - {o}.dur) <= {tol})"
              " AND " + versions.same("{o}", "{g}", "abs({g}.len / 1000.0 - {o}.dur)")),
    "close": ("{g}.nt %% {o}.ntitle AND ({g}.len IS NULL OR abs({g}.len / 1000.0 - {o}.dur) <= {ftol})"
              " AND NOT title_numbers_disagree({g}.nums, {o}.nums)"
              " AND NOT " + _other_mix("{g}.mix", "{o}.mix", "abs({g}.len / 1000.0 - {o}.dur)")
              + " AND " + versions.same("{o}", "{g}", "abs({g}.len / 1000.0 - {o}.dur)")),
}


def _group_fit(kind: str, g: str, o: str, tol: str = "", ftol: str = "") -> str:
    return _GROUP_FIT[kind].format(g=g, o=o, tol=tol, ftol=ftol)


# _agroup: the group the resolve bound each album to, filled for the re-pick;
# _gtracks: those groups' own tracks (_GROUP_TRACKS_SQL). Empty while the cascade
# verifies, so _MATCH_SQL's group arms add nothing there (nor for confirm's single
# release, which makes them too).
_AGROUP_SQL = f"""
CREATE TEMP TABLE _agroup (album_id text PRIMARY KEY, rg uuid NOT NULL);
CREATE TEMP TABLE _gtracks AS
    SELECT NULL::text AS album_id, gt.* FROM ({_GROUP_TRACKS_SQL.format(rg="NULL")}) gt WITH NO DATA;
CREATE INDEX ON _gtracks (album_id, nt);
CREATE INDEX ON _gtracks USING gin (nt gin_trgm_ops)"""
_AGROUP_DROP = "DROP TABLE IF EXISTS _agroup; DROP TABLE IF EXISTS _gtracks"
_GTRACKS_FILL_SQL = f"""
INSERT INTO _gtracks
SELECT DISTINCT ag.album_id, gt.* FROM _agroup ag CROSS JOIN LATERAL ({_GROUP_TRACKS_SQL.format(rg="ag.rg")}) gt"""

# Match owned tracks (scoped to %(albums)s) against the temp _recs.
# ta2: only the artist's own tracks — a mixed directory must not dilute coverage.
# A recording with no length is never duration evidence (CANON-CLASSICAL-DESIGN
# §2.1): its `dd` is NULL, it ranks after every timed candidate, and `timed`
# tells the cascade's duration-anchored passes not to count it. The album's
# own group ranks before that (§12.7): a recording on a release of the group in
# _agroup — the one the resolve bound the album to, when it picks again — is
# never replaced by a timed one off it; the group's own tracks are candidates
# there whatever their recording's credit (_GROUP_TRACKS_SQL: a group that is
# right supplies what _recs does not hold — CANON-COST-2 §3.2), and between two
# of the group's, the one at the file's own position first. A candidate
# whose title disagrees with the file's on a catalogue number, a No. or a
# movement numeral is no candidate in any arm (§2.2: a fuzzy "Spring: I." is
# not "… No. 1: II. Largo"), nor one that names another mix (_other_mix); among
# fuzzy hits the closer title wins first.
# The cascade's grain is (album, track): a group track is at the track's position
# when a file of the track on this album sits there (two "Pulses" of one title,
# CANON-TRACKS-1's occurrences).
_GROUP_AT_POS = """(EXISTS (SELECT 1 FROM media_files pf JOIN album_variants pv ON pv.id = pf.album_variant_id
                     WHERE pv.album_id = o.album_id::uuid AND pf.track_id = o.track_id::uuid
                       AND coalesce(pf.disc_number, 1) = g.disc AND pf.track_number = g.pos)
            OR EXISTS (SELECT 1 FROM hqp_library_files pf JOIN album_variants pv ON pv.id = pf.album_variant_id
                        WHERE pv.album_id = o.album_id::uuid AND pf.track_id = o.track_id::uuid
                          AND coalesce(pf.disc_number, 1) = g.disc AND pf.track_number = g.pos))"""
_MATCH_SQL = f"""
WITH owned AS (
    SELECT a.id::text AS album_id, t.id::text AS track_id,
           {_norm('t.title')} AS ntitle, title_numbers(t.title) AS nums, {_mix('t.title')} AS mix,
           {versions.of_track(called=_CALLED)},
           mf.duration_seconds::float AS dur
    FROM albums a
    JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary'
        AND aa.artist_id=%(artist)s::uuid
    JOIN album_variants av ON av.album_id=a.id
    JOIN owned_files mf ON mf.album_variant_id=av.id
    JOIN tracks t ON t.id=mf.track_id
    JOIN track_artists ta2 ON ta2.track_id=t.id AND ta2.role='primary'
        AND ta2.artist_id=%(artist)s::uuid
    WHERE a.id = ANY(%(albums)s::uuid[])
      AND (%(copy)s::int IS NULL OR av.id = %(copy)s::int)   -- one copy (_loose_copies)
    GROUP BY a.id, t.id, t.title, mf.duration_seconds
),
cand AS (   -- recording candidates per owned track within the pass's duration tolerance;
            -- exact (=) and fuzzy (%%) are separate scans so each uses its _recs(rname)
            -- index. `matched` collapses to the single best pick per track (recording-norm
            -- + coverage gate); RG resolution is a SEPARATE concern (see _RG_SQL).
    SELECT o.album_id, o.track_id, r.id AS rid, r.rec_mbid, r.artist_mbid, TRUE AS exact,
           abs(r.length/1000.0 - o.dur) AS dd, 1.0::real AS sim, FALSE AS at_pos
    FROM owned o JOIN _recs r ON r.rname = o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= %(durtol)s)
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
    UNION ALL
    SELECT o.album_id, o.track_id, r.id, r.rec_mbid, r.artist_mbid, FALSE,
           abs(r.length/1000.0 - o.dur), similarity(r.rname, o.ntitle), FALSE
    FROM owned o JOIN _recs r ON r.rname %% o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= %(fdurtol)s)
        AND NOT title_numbers_disagree(r.nums, o.nums)
        AND NOT {_other_mix('r.mix', 'o.mix', 'abs(r.length/1000.0 - o.dur)')}
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
    UNION ALL
    -- timing arm, BIDIRECTIONAL containment: dirty owned title CONTAINS the
    -- recording's full name ("artist - fever" ⊃ "fever"), or the recording
    -- name contains the owned title — MB names OST cues with the album prefix
    -- ("The Terminator: Tunnel Chase" ⊃ owned "Tunnel Chase"). The weakest
    -- name evidence, so duration corroboration is REQUIRED and tight (never
    -- loosened by the pass durtol — on drifted vinyl rips the arm stays silent)
    SELECT o.album_id, o.track_id, r.id, r.rec_mbid, r.artist_mbid, FALSE,
           abs(r.length/1000.0 - o.dur), 0.0::real, FALSE
    FROM owned o JOIN _recs r ON r.rname <> o.ntitle
        AND ((length(r.rname) >= 10 AND position(r.rname in o.ntitle) > 0)
             OR (length(o.ntitle) >= 10 AND position(o.ntitle in r.rname) > 0))
        AND r.length IS NOT NULL AND o.dur IS NOT NULL
        AND abs(r.length/1000.0 - o.dur) <= 5
        AND NOT title_numbers_disagree(r.nums, o.nums)
        AND NOT {_other_mix('r.mix', 'o.mix', 'abs(r.length/1000.0 - o.dur)')}
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
    UNION ALL
    -- the album group's own tracks (_gtracks: empty while the cascade verifies);
    -- the artist a pick votes for is the candidate its recording reached _recs
    -- under, none when it reached none. Exact and close are separate scans, each
    -- on its index, as the _recs arms are.
    SELECT o.album_id, o.track_id, g.rid, g.rec_mbid,
           (SELECT min(r.artist_mbid) FROM _recs r WHERE r.id = g.rid),
           TRUE, abs(g.len / 1000.0 - o.dur), 1.0::real, {_GROUP_AT_POS}
    FROM owned o JOIN _gtracks g ON g.album_id = o.album_id
        AND {_group_fit("exact", "g", "o", tol="%(durtol)s")}
    UNION ALL
    SELECT o.album_id, o.track_id, g.rid, g.rec_mbid,
           (SELECT min(r.artist_mbid) FROM _recs r WHERE r.id = g.rid),
           FALSE, abs(g.len / 1000.0 - o.dur), similarity(g.nt, o.ntitle), {_GROUP_AT_POS}
    FROM owned o JOIN _gtracks g ON g.album_id = o.album_id AND g.nt <> o.ntitle
        AND {_group_fit("close", "g", "o", ftol="%(fdurtol)s")}
),
grp AS (    -- the recordings of each album's group in _agroup
    SELECT DISTINCT ag.album_id, mt.recording
    FROM _agroup ag
    JOIN mb_release_group g ON g.gid = ag.rg
    JOIN mb_release rl ON rl.release_group = g.id
    JOIN mb_medium md ON md.release = rl.id
    JOIN mb_track mt ON mt.medium = md.id
    WHERE ag.album_id = ANY(%(albums)s::text[])
)
SELECT DISTINCT ON (c.album_id, c.track_id) c.album_id, c.track_id, c.rec_mbid, c.artist_mbid, c.exact,
       c.dd IS NOT NULL AS timed, c.dd
FROM cand c LEFT JOIN grp ON grp.album_id = c.album_id AND grp.recording = c.rid
ORDER BY c.album_id, c.track_id, c.exact DESC, (grp.recording IS NULL), c.at_pos DESC, (c.dd IS NULL),
         c.sim DESC, c.dd,
         c.rec_mbid, c.artist_mbid   -- equal on every key (MusicBrainz's duplicates, lengthless twins): the MBID, not the plan
"""


# A file of a copy the positional pass bound here (canon.positional): its
# position chose its recording, and the track layer's title match is no
# evidence over it. Another copy of the album is the track layer's as before.
_NOT_POSITIONAL = """
    AND NOT EXISTS (SELECT 1 FROM album_variants pv
                     WHERE pv.id = {f}.album_variant_id AND pv.positional_bound)"""

# Track-centric match — the layer for artists owning TRACKS but no release (a
# single or two on a compilation owned by someone else; an artist's loose tracks
# alone, which are no release). The album-centric resolve does not bind them. Same
# trust chain (name candidates → content verification) and the same _recs
# scoping; grouping is per track instead of per album. Single-edit suffixes that
# MB recordings never carry ("(Original Mix)", "(Radio Edit)") are stripped
# before normalization. `{scope}` narrows the files it reads (_LOOSE_MATCH_SQL).
_TRACK_DURTOL = 10     # seconds, exact or close title alike
_TRACK_SIM = 0.55
_TRACK_STRIP = (r"\s*[\(\[](original mix|extended mix|radio edit|club mix|"
                r"original version|album version|original|"
                r"remaster(ed)?( \d{4})?)[\)\]]\s*$")
_TRACK_MATCH = f"""
WITH owned AS (
    SELECT t.id::text AS track_id,
           {_norm("regexp_replace(t.title, %(strip)s, '', 'i')")} AS ntitle,
           title_numbers(t.title) AS nums, {_mix("regexp_replace(t.title, %(strip)s, '', 'i')")} AS mix,
           {versions.of_track(called=_CALLED)},
           min(mf.duration_seconds::float) AS dur
    FROM tracks t
    JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
        AND ta.artist_id = %(artist)s::uuid
    JOIN owned_files mf ON mf.track_id = t.id
    JOIN album_variants av ON av.id = mf.album_variant_id JOIN albums a ON a.id = av.album_id
    WHERE TRUE{_NOT_POSITIONAL.format(f='mf')}{{scope}}
    GROUP BY t.id, t.title
),
cand AS (
    SELECT o.track_id, r.rec_mbid, r.artist_mbid, TRUE AS exact,
           abs(r.length/1000.0 - o.dur) AS dd, 1.0::real AS sim
    FROM owned o JOIN _recs r ON r.rname = o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= %(durtol)s)
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
    UNION ALL
    SELECT o.track_id, r.rec_mbid, r.artist_mbid, FALSE,
           abs(r.length/1000.0 - o.dur), similarity(r.rname, o.ntitle)
    FROM owned o JOIN _recs r ON r.rname %% o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= %(durtol)s)
        AND NOT title_numbers_disagree(r.nums, o.nums)
        AND NOT {_other_mix('r.mix', 'o.mix', 'abs(r.length/1000.0 - o.dur)')}
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
    UNION ALL
    -- timing arm (see _MATCH_SQL): bidirectional containment + REQUIRED tight duration
    SELECT o.track_id, r.rec_mbid, r.artist_mbid, FALSE,
           abs(r.length/1000.0 - o.dur), 0.0::real
    FROM owned o JOIN _recs r ON r.rname <> o.ntitle
        AND ((length(r.rname) >= 10 AND position(r.rname in o.ntitle) > 0)
             OR (length(o.ntitle) >= 10 AND position(o.ntitle in r.rname) > 0))
        AND r.length IS NOT NULL AND o.dur IS NOT NULL
        AND abs(r.length/1000.0 - o.dur) <= 5
        AND NOT title_numbers_disagree(r.nums, o.nums)
        AND NOT {_other_mix('r.mix', 'o.mix', 'abs(r.length/1000.0 - o.dur)')}
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
)
SELECT DISTINCT ON (track_id) track_id, rec_mbid, artist_mbid, exact, dd IS NOT NULL AS timed, dd,
       (SELECT count(*) FROM owned) AS asked
FROM cand ORDER BY track_id, exact DESC, (dd IS NULL), sim DESC, dd, rec_mbid, artist_mbid
"""
_TRACK_MATCH_SQL = _TRACK_MATCH.format(scope="")

# An artist's loose tracks (albums.loose, SINGLES-1) are no release, so the
# cascade's coverage binds their tracks only where a whole bucket verifies.
# What it leaves is the track layer's, one track at a time (LOOSE-MATCH-1,
# B-445): the artist's tracks with a file in a loose copy — his own bucket or
# another artist's (a remix or a feature there) — where the plan binds no
# recording for them in that bucket, read from those copies' files alone. A
# copy the plan lifts is a release, the cascade's: never in it.
_LOOSE_PAIRS_SQL = """
    SELECT DISTINCT av.album_id::text AS album_id, av.id AS variant, f.track_id::text AS track_id
      FROM owned_files f
      JOIN album_variants av ON av.id = f.album_variant_id
      JOIN albums al ON al.id = av.album_id AND al.loose
      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
       AND ta.artist_id = %(artist)s::uuid
     WHERE av.id <> ALL(%(lifted)s::int[])
     ORDER BY 1, 2, 3"""
_LOOSE_MATCH_SQL = _TRACK_MATCH.format(scope="""
      AND (mf.album_variant_id, t.id) IN (SELECT v, tr FROM unnest(%(variants)s::int[], %(tracks)s::uuid[]) r(v, tr))""")


# The track layer stamps per file (CANON-COST-2 §3.3): a file of a copy whose
# album MusicBrainz grouped takes the group's own recording for its track's title
# and its own length (_GROUP_FIT, the layer's 10 s), the one at the file's own
# position first; any other file the hit's recording. A best-of's file is the
# best-of's recording, not whichever take of the title came closest. The group
# track must be credited to the artist the layer decided (its track's or its
# recording's credit: a compilation of standards holds another singer's song of
# the title within the gate), and a close title never displaces an exact hit
# (D2's ranking: "Part 2" is no group pick for an exact "Part 8"). A group the
# AI canon's album tier gave is a judgment, never the source of a recording
# (AI-CANON-ALBUM Q1): its album's files are stamped as an ungrouped album's.
# A file an edition its copy stands whole at answers (canon.whole_copies) is left to it.
_TRACK_STAMP_SQL = {table: f"""
UPDATE {table} f SET recording_mbid = coalesce((
    SELECT g.rec_mbid::uuid
      FROM (SELECT al.musicbrainz_id AS rg,
                   {_norm("regexp_replace(t.title, %(strip)s, '', 'i')")} AS ntitle,
                   title_numbers(t.title) AS nums, {_mix("regexp_replace(t.title, %(strip)s, '', 'i')")} AS mix,
                   {versions.of_file(album='al')},
                   f.duration_seconds::float AS dur
              FROM album_variants av
              JOIN albums al ON al.id = av.album_id
              JOIN tracks t ON t.id = f.track_id
             WHERE av.id = f.album_variant_id AND al.musicbrainz_id IS NOT NULL
               AND al.mb_match_confidence IS DISTINCT FROM 'ai') o
     CROSS JOIN LATERAL ({_GROUP_TRACKS_SQL.format(rg="o.rg")}) g
     WHERE (({_group_fit("exact", "g", "o", tol="%(durtol)s")})
            OR (NOT %(hit_exact)s AND {_group_fit("close", "g", "o", ftol="%(durtol)s")}))
       AND EXISTS (SELECT 1 FROM mb_artist_credit_name acn JOIN mb_artist a ON a.id = acn.artist
                    WHERE acn.artist_credit IN (g.tac, g.rac) AND a.gid = %(dom)s::uuid)
     ORDER BY g.nt = o.ntitle DESC,
              coalesce(coalesce(f.disc_number, 1) = g.disc AND f.track_number = g.pos, FALSE) DESC,
              (g.len IS NULL), similarity(g.nt, o.ntitle) DESC, abs(g.len / 1000.0 - o.dur), g.rec_mbid
     LIMIT 1), %(rec)s::uuid)
 WHERE f.track_id = %(track)s::uuid AND f.id <> ALL(%(whole)s::int[]){_NOT_POSITIONAL.format(f="f")}""" for table in ("media_files", "hqp_library_files")}


# RG resolution, run ONCE post-cascade over the verified albums — decoupled from which pass
# verified them. Title-only candidates (no duration filter): bootlegs are excluded by
# release.status, so studio-vs-live/superset is settled by the BIDIRECTIONAL size check, not
# duration. (Coupling RG to the verifying pass mis-fired on heavily duration-drifted rips that
# verify on a tight pass via non-studio matches and never reach the title-width candidate set.)
_RG_SIM = 0.55
_RG_DURTOL = 120     # generous band: keeps studio/remaster/vinyl drift, cuts long-live-jam blow-up
_RG_OWNED_MIN = 0.5    # hard min owned-coverage (also the perf early-cut on the comp-explosion join)
_RG_OWNED_STRONG = 0.66  # owned-coverage that ALONE proves "owned album = release R" (regional retitles
                         # share no name yet cover ~all of themselves); below it, the name must agree
_RG_NAME_MIN = 0.30      # name-corroboration floor: separates edition-noisy real albums (sim >= .32:
                         # "Blackdance (Remastered 2017)" vs "Blackdance") from comps sampling a studio
                         # album under a different name (sim ~0: "Star Profile" vs "I Am What I Am")
_RG_FAR_S = 10           # this far off its recording's length a file holds another take of the song: a
                         # concert plays the studio album's songs, a best-of another best-of's. A group
                         # whose name is not the album's (_bare) stands on the lengths too (_RG_BY_LENGTHS)
_RG_MIN_CONTENT = 3      # the content-only path needs this many matched tracks — 1-2 track fragments
                         # trivially "cover" any release holding that track, so they must match by name
_RG_PLACED_SHARE = 0.4   # this much of an album at a release's lengths AND at its places in the tracklist is
                         # that release, whatever the rest is off (_RG_BY_LENGTHS). Neither says it alone: two
                         # best-ofs share takes, two evenings of a tour their order. Of 3,043 pairs of records
                         # with names alike and half their songs far apart one reaches it (CANON-MEND-3)
# The lengths' word on a group whose name is not the album's, over a row `n`:
# under a name somewhat alike (a transliteration, "… CDS", another pressing's)
# fewer than half of the songs it covers may be far off, unless enough stand
# `placed` (a bonus disc "In the Mix" has the plain songs' lengths copied onto
# it in MusicBrainz); under one unlike it fewer than a third may, and half of
# them must have a length in MusicBrainz at all
_RG_BY_LENGTHS = (f"(n.so_named OR CASE WHEN n.namesim >= {_RG_NAME_MIN} THEN n.far * 2 < n.owned_cov"
                  f" OR n.placed >= {_RG_MIN_CONTENT} AND n.placed >= {_RG_PLACED_SHARE} * n.owned_cov"
                  " ELSE n.far * 3 < n.owned_cov AND n.unsaid * 2 <= n.owned_cov END)")
# The numbers of an album's song `t` on its files, one copy's or all, of both kinds of copy
_RG_NUMBERS = """ARRAY(SELECT f.track_number FROM album_variants v JOIN (
               SELECT track_id, album_variant_id, track_number FROM media_files UNION ALL
               SELECT track_id, album_variant_id, track_number FROM hqp_library_files) f ON f.album_variant_id = v.id
             WHERE f.track_id = t.id AND v.album_id = a.id AND (%(copy)s::int IS NULL OR v.id = %(copy)s::int))"""
_RG_SQL = f"""
WITH owned AS (
    SELECT a.id::text AS album_id, t.id::text AS track_id, {_norm('t.title')} AS ntitle,
           {versions.of_track(called=_CALLED)},
           mf.duration_seconds::float AS dur, {_RG_NUMBERS} AS numbers
    FROM albums a
    JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary'
        AND aa.artist_id=%(artist)s::uuid
    JOIN album_variants av ON av.album_id=a.id
    JOIN owned_files mf ON mf.album_variant_id=av.id
    JOIN tracks t ON t.id=mf.track_id
    JOIN track_artists ta2 ON ta2.track_id=t.id AND ta2.role='primary'
        AND ta2.artist_id=%(artist)s::uuid
    WHERE a.id = ANY(%(albums)s::uuid[])
      AND (%(copy)s::int IS NULL OR av.id = %(copy)s::int)   -- one copy (_loose_copies)
    GROUP BY a.id, t.id, t.title, mf.duration_seconds
),
nt AS (SELECT album_id, count(DISTINCT track_id) AS total FROM owned GROUP BY album_id),
atitle AS (   -- each name the album is asked by (_abase): atitle, normalized; abase, the
              -- same with edition/disc suffixes stripped (base_title), so "X (Deluxe
              -- Edition)" and "X - Esper Definitive Edition - The Score" still
              -- corroborate RG "X" by name. Accents aside, as a tag often leaves them out
    SELECT album_id, f_unaccent({_norm('title')}) AS atitle, f_unaccent({_norm('base')}) AS abase,
           f_unaccent({_norm('bare')}) AS abare, f_unaccent({_norm('whole')}) AS awhole FROM _abase),
cand AS (   -- title candidates within a GENEROUS duration band (the band is a perf bound on
            -- mega-bootlegged artists, not a correctness lever — studio recordings sit within
            -- seconds of the owned file); exact (=) and fuzzy (%%) each use their _recs index
    SELECT o.album_id, o.track_id, o.dur, o.numbers, r.id AS rec_id, r.length AS rlen
      FROM owned o JOIN _recs r ON r.rname = o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= {_RG_DURTOL})
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
    UNION
    SELECT o.album_id, o.track_id, o.dur, o.numbers, r.id, r.length FROM owned o JOIN _recs r ON r.rname %% o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= {_RG_DURTOL})
        AND {versions.same('o', 'r', 'abs(r.length/1000.0 - o.dur)')}
),
fit AS (   -- per (owned album, owned track, release): how close the release's closest track to
           -- it is, in whole milliseconds (an exact sum: equal tracks tie, and the MBID decides),
           -- by the MB track's length (the recording's where the track has none); one with
           -- neither counts as the band's edge, so a lengthless release never wins the length
           -- tie-break over a timed one that fits
    SELECT c.album_id, c.track_id, md.release AS rel_id,
           min(coalesce(abs(coalesce(mt.length, c.rlen) - round(c.dur * 1000)::int),
                        {_RG_DURTOL} * 1000)) AS d,
           bool_or(coalesce(mt.length, c.rlen) IS NULL) AS unsaid,   -- one of its tracks for it has no length
           bool_or(mt.position = ANY(c.numbers) AND abs(coalesce(mt.length, c.rlen) - round(c.dur * 1000)::int)
                   <= {round(TRACK_LENGTH_FIT_S * 1000)}) AS placed   -- one is of its length and has, on its disc, its number
    FROM cand c
    JOIN mb_track mt ON mt.recording = c.rec_id
    JOIN mb_medium md ON md.id = mt.medium
    GROUP BY c.album_id, c.track_id, md.release
),
rel_cov AS (   -- per (owned album, OFFICIAL release of ANY studio-primary type incl comp/live):
               -- owned tracks covered. Comps are NOT pruned — an owned compilation must be free to
               -- match its OWN comp release (which holds all its tracks, so owned_cov wins) instead
               -- of being forced onto a studio/live album it merely shares songs with. Early-cut to
               -- releases covering >= half the owned album: that is half the bidirectional gate, and
               -- it bounds the "a hit song rides hundreds of comps" join blow-up.
    SELECT album_id, rg_mbid, rel_id, owned_cov, fits, placed, off, far, unsaid, lendiff, total, is_comp, rgn FROM (
        SELECT c.album_id, rg.gid::text AS rg_mbid, r.id AS rel_id, nt.total,
               f_unaccent({_norm('rg.name')}) AS rgn,
               count(*) AS owned_cov, sum(c.d) AS lendiff,
               count(*) FILTER (WHERE c.d <= {round(TRACK_LENGTH_FIT_S * 1000)}) AS fits,
               count(*) FILTER (WHERE c.placed) AS placed,
               count(*) FILTER (WHERE c.d > {round(TRACK_LENGTH_FIT_S * 1000)} AND NOT c.unsaid) AS off,
               count(*) FILTER (WHERE c.d > {_RG_FAR_S * 1000} AND NOT c.unsaid) AS far,
               count(*) FILTER (WHERE c.d > {_RG_FAR_S * 1000} AND c.unsaid) AS unsaid,
               EXISTS (SELECT 1 FROM mb_release_group_secondary_type_join j
                       JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type
                       WHERE j.release_group = rg.id
                         AND st.name IN ('Compilation', 'DJ-mix', 'Mixtape/Street')) AS is_comp
        FROM fit c
        JOIN mb_release r ON r.id = c.rel_id
            AND (r.status IS NULL OR r.status NOT IN (3, 4))  -- drop Bootleg + Pseudo-Release
        JOIN mb_release_group rg ON rg.id = r.release_group
        LEFT JOIN mb_release_group_primary_type pt ON pt.id = rg.type
        -- a group with no primary type (one of MB's in 45; Appassionata's) is an
        -- album as much as one typed Album; 'Other' and 'Broadcast' stay out
        JOIN nt ON nt.album_id = c.album_id
        WHERE rg.type IS NULL OR pt.name IN ('Album', 'EP', 'Single')
        GROUP BY c.album_id, rg.gid, rg.id, r.id, nt.total
    ) q WHERE owned_cov::float >= {_RG_OWNED_MIN} * total
),
rel_total AS (   -- true track count of just the candidate releases (the other half of the
                 -- bidirectional check), scoped to releases that surfaced in rel_cov
    SELECT d.rel_id, count(*) AS n
    FROM (SELECT DISTINCT rel_id FROM rel_cov) d
    JOIN mb_medium md ON md.release = d.rel_id
    JOIN mb_track mt ON mt.medium = md.id
    GROUP BY d.rel_id
),
named AS (   -- the group's name against the album's: how like the likest, and whether one IS it
    SELECT rc.album_id, rc.rg_mbid, rc.rel_id, rc.owned_cov, rc.fits, rc.placed, rc.off, rc.far, rc.unsaid, rc.lendiff,
           rc.total, rc.is_comp,
           rt.n AS rel_total,
           max(GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase))) AS namesim,
           rc.rgn <> '' AND bool_or(rc.rgn IN (at.atitle, at.abase)) AS its_name,
           rc.rgn <> '' AND bool_or(rc.rgn IN (at.atitle, at.abase, at.abare, at.awhole)) AS so_named
    FROM rel_cov rc
    JOIN rel_total rt ON rt.rel_id = rc.rel_id
    JOIN atitle at ON at.album_id = rc.album_id
    GROUP BY rc.album_id, rc.rg_mbid, rc.rel_id, rc.owned_cov, rc.fits, rc.placed, rc.off, rc.far, rc.unsaid, rc.lendiff,
             rc.total, rc.is_comp,
             rt.n, rc.rgn
),
valid AS (   -- candidates passing the FULL bidirectional gate BEFORE ranking, so the name tie-break
             -- picks the best-named VALID release and a high-name-sim near-miss that fails the gate
             -- can't shadow a real lower-named match (which would wrongly NULL the album).
    SELECT n.* FROM named n
    WHERE n.owned_cov::float >= 0.5 * n.rel_total   -- release-half: R is not mostly other tracks (owned-half pre-cut)
      AND ((n.owned_cov::float >= {_RG_OWNED_STRONG} * n.total   -- strong content (>= a few tracks), OR
            AND n.owned_cov >= {_RG_MIN_CONTENT})
           OR n.namesim >= {_RG_NAME_MIN})          -- name agrees (edition-stripped too)
      AND {_RG_BY_LENGTHS}
      AND (NOT n.is_comp                            -- a comp ALSO needs the name (fuzzy tracklists
           OR n.namesim >= {_RG_NAME_MIN})          -- overlap studio albums by content)
      -- an album held in part: a release of its own name holds every owned track and
      -- more than as many again, so it fails the release-half, and a shorter live
      -- album or EP of the same songs passed. No other name is the album's then: what
      -- its lengths say is the positional pass's and the residue's to weigh (M1).
      -- But for a release held whole whose lengths are no worse than that one's: a
      -- single tagged by its A side, whose songs the album of that name has too. And a
      -- single MusicBrainz has no lengths of: two files are seldom by chance just its two
      AND (n.its_name OR NOT EXISTS (
            SELECT 1 FROM named w WHERE w.album_id = n.album_id AND w.its_name
               AND w.owned_cov = w.total AND w.owned_cov::float < 0.5 * w.rel_total
               AND NOT (n.owned_cov = n.total AND n.rel_total = n.total
                        AND (n.off = 0 AND n.total < {_RG_MIN_CONTENT}
                             OR n.lendiff <= w.lendiff + {round(TRACK_LENGTH_FIT_S * 1000)} * n.total))))
)
SELECT album_id, rg_mbid,          -- among content-valid releases: the one the album IS, exactly its tracks at
       (SELECT r.gid::text FROM mb_release r WHERE r.id = x.rel_id) AS rel_mbid
FROM (                            -- their lengths (TRACK_LENGTH_FIT_S), whatever its name, unless one of the
                                  -- album's own name holds every track and no length says otherwise (one
                                  -- MusicBrainz lacks says nothing); one the content proves, or of its
                                  -- name, before one that covers half of it and is let in by a likeness (a
                                  -- hit collection's "Volume 1: The Record"); then the one whose RG NAME is
                                  -- most like the owned title (tie-break, never a gate: a regional retitle with a lone
                                  -- match still wins on content; two sibling comps split by name). Then
                                  -- most covered, closest in size (rejects supersets / medleys), studio;
                                  -- then the closest by length, the MBIDs last: equal-named groups of
                                  -- different performances tie on the four, and the plan's order is no
                                  -- rule — two nodes with the same data, or a re-run, must reach the
                                  -- same group (DESIGN §12.8).
                                  -- rel_mbid: the release that covered the album, the evidence a node
                                  -- without the dump re-checks on MusicBrainz's answer (canon.confirm).
    SELECT v.album_id, v.rg_mbid, v.rel_id,
           row_number() OVER (PARTITION BY v.album_id
               ORDER BY (v.is_it AND NOT v.named_holds) DESC, (v.its_name OR v.strong) DESC,
                        v.namesim DESC, v.owned_cov DESC, abs(v.rel_total - v.total), v.is_comp,
                        v.lendiff, v.rg_mbid, rl.gid) AS rn
    FROM (SELECT *, fits = total AND rel_total = total AS is_it,
                 bool_or(its_name AND owned_cov = total AND off = 0) OVER (PARTITION BY album_id) AS named_holds,
                 owned_cov = total OR (owned_cov::float >= {_RG_OWNED_STRONG} * total
                                       AND owned_cov >= {_RG_MIN_CONTENT}) AS strong
            FROM valid) v JOIN mb_release rl ON rl.id = v.rel_id
) x WHERE x.rn = 1
"""


# The residue (distill_album_residue): an owned album no tier gave a release
# group, under an artist with an MBID, bound by its positions' lengths to a
# group of that artist's recordings (CANON-BIND-2). Every owned position of
# the album counts, whoever its primary artist (a soundtrack's songs by
# others are positions the artist's release does not carry); a position is
# covered by a release when the release's track for it (its exact title, or a
# close one whose numbers agree, among the artist's recordings within the
# _RG_DURTOL band) is within TRACK_LENGTH_FIT_S or _RESIDUE_FIT_SHARE of the
# file's length, whichever is larger — the band only finds candidates, and a
# track with no length covers nothing. A position none of whose primary
# artists is the album's is covered the same way by a track credited on the
# release to the position's artist — only on a release where one of the
# artist's own recordings fits, never one reached through the others' songs
# alone (CANON-COVER-1: the soundtrack Curdled, filed under The Blazers, is
# its other artists' songs as much as the Blazers' one). A release that
# covers half the album is a candidate; a group stands by its best such
# release (most covered, the least summed difference in whole milliseconds,
# the closest in size, the MBID). The rule over the groups is
# decide_residue's.
_RESIDUE_FIT_SHARE = 0.02
_RESIDUE_FIT_MS = round(TRACK_LENGTH_FIT_S * 1000)

# The session's tables for one artist's albums (the caller builds _recs and
# _rtitle — each album's normalized title and its edition-stripped base):
# _rowned, every owned position, its files' lengths and — where the artist
# is none of its primary artists — their MBIDs (`others`; none bound, an
# empty array); _rrows, each candidate release's tracks for them, of the
# album types, no bootleg or pseudo-release: by the artist's recordings
# (_recs), then, on those releases, by the tracks credited to another
# artist's position (`by_credit`, which MusicBrainz's answers must credit
# alike on a node fed by slices).
_RESIDUE_ROWS_SQL = f"""
CREATE TEMP TABLE _rowned AS
SELECT a.id::text AS album_id, t.id::text AS track_id, {_norm('t.title')} AS ntitle,
       title_numbers(t.title) AS nums, mf.duration_seconds::float AS dur,
       {versions.of_track(called=_CALLED)},
       CASE WHEN NOT EXISTS (SELECT 1 FROM track_artists ta
                              WHERE ta.track_id = t.id AND ta.role = 'primary'
                                AND ta.artist_id = %(artist)s::uuid)
            THEN ARRAY(SELECT DISTINCT am.mbid FROM track_artists ta
                         JOIN artist_mbids am ON am.artist_id = ta.artist_id
                        WHERE ta.track_id = t.id AND ta.role = 'primary') END AS others
  FROM albums a
  JOIN album_variants av ON av.album_id = a.id
  JOIN owned_files mf ON mf.album_variant_id = av.id
  JOIN tracks t ON t.id = mf.track_id
 WHERE a.id = ANY(%(albums)s::uuid[])
 GROUP BY a.id, t.id, t.title, mf.duration_seconds;
CREATE TEMP TABLE _rrows AS
WITH cand AS (
    SELECT o.album_id, o.track_id, o.dur, r.id AS rec_id
      FROM _rowned o JOIN _recs r ON r.rname = o.ntitle
       AND (r.length IS NULL OR abs(r.length / 1000.0 - o.dur) <= {_RG_DURTOL})
       AND {versions.same('o', 'r', 'abs(r.length / 1000.0 - o.dur)')}
    UNION
    SELECT o.album_id, o.track_id, o.dur, r.id
      FROM _rowned o JOIN _recs r ON r.rname %% o.ntitle
       AND (r.length IS NULL OR abs(r.length / 1000.0 - o.dur) <= {_RG_DURTOL})
       AND NOT title_numbers_disagree(r.nums, o.nums)
       AND {versions.same('o', 'r', 'abs(r.length / 1000.0 - o.dur)')})
SELECT c.album_id, c.track_id, md.release AS rel_id, r.release_group AS group_id, rc.gid AS rec_gid,
       coalesce(mt.length, rc.length) AS len, round(c.dur * 1000)::int AS dms, FALSE AS by_credit
  FROM cand c
  JOIN mb_recording rc ON rc.id = c.rec_id
  JOIN mb_track mt ON mt.recording = c.rec_id
  JOIN mb_medium md ON md.id = mt.medium
  JOIN mb_release r ON r.id = md.release AND (r.status IS NULL OR r.status NOT IN (3, 4))
  JOIN mb_release_group g ON g.id = r.release_group
  LEFT JOIN mb_release_group_primary_type pt ON pt.id = g.type
 -- a group with no primary type is an album as much as one typed Album
 WHERE g.type IS NULL OR pt.name IN ('Album', 'EP', 'Single');
ANALYZE _rowned;
ANALYZE _rrows;
INSERT INTO _rrows
WITH oa AS (
    SELECT DISTINCT o.album_id, ar.id AS artist, ar.gid
      FROM _rowned o JOIN mb_artist ar ON ar.gid = ANY(o.others)),
np AS (
    SELECT album_id, count(DISTINCT track_id) AS total,
           count(DISTINCT track_id) FILTER (WHERE cardinality(others) > 0) AS others
      FROM _rowned GROUP BY album_id),
-- the releases where one of the artist's own recordings fits and that could
-- still cover half the album with every position of another artist's — the
-- rest the rule never counts
c AS (
    SELECT x.album_id, x.rel_id, x.group_id
      FROM _rrows x JOIN np ON np.album_id = x.album_id AND np.others > 0
     GROUP BY x.album_id, x.rel_id, x.group_id, np.others, np.total
    HAVING count(DISTINCT x.track_id) + np.others >= 0.5 * np.total
       AND bool_or(abs(x.len - x.dms) <= greatest({_RESIDUE_FIT_MS}, {_RESIDUE_FIT_SHARE} * x.dms))),
-- their tracks credited to an artist of another's position, under the
-- track's name and its recording's; each name normalized once
ct AS MATERIALIZED (
    SELECT DISTINCT c.album_id, c.rel_id, c.group_id, oa.gid, rc.gid AS rec_gid,
           coalesce(mt.length, rc.length) AS len, n.name
      FROM c
      JOIN oa ON oa.album_id = c.album_id
      JOIN mb_medium md ON md.release = c.rel_id
      JOIN mb_track mt ON mt.medium = md.id
      JOIN mb_artist_credit_name acn ON acn.artist_credit = mt.artist_credit AND acn.artist = oa.artist
      JOIN mb_recording rc ON rc.id = mt.recording
     CROSS JOIN LATERAL (VALUES (mt.name), (rc.name)) n (name)),
nm AS (
    SELECT n.album_id, n.gid, n.name, {_norm('n.name')} AS nt, title_numbers(n.name) AS nums
      FROM (SELECT DISTINCT album_id, gid, name FROM ct) n),
hit AS (
    SELECT DISTINCT nm.album_id, nm.gid, nm.name, o.track_id, o.dur
      FROM nm JOIN _rowned o ON o.album_id = nm.album_id AND nm.gid = ANY(o.others)
     WHERE nm.nt = o.ntitle OR (nm.nt %% o.ntitle AND NOT title_numbers_disagree(nm.nums, o.nums)))
-- the band on the release's own track (_recs holds a track's length where it
-- is not its recording's)
SELECT DISTINCT h.album_id, h.track_id, ct.rel_id, ct.group_id, ct.rec_gid, ct.len, round(h.dur * 1000)::int,
       TRUE
  FROM hit h JOIN ct ON ct.album_id = h.album_id AND ct.gid = h.gid AND ct.name = h.name
 WHERE ct.len IS NULL OR abs(ct.len / 1000.0 - h.dur) <= {_RG_DURTOL}"""
_RESIDUE_DROP = "DROP TABLE IF EXISTS _rowned; DROP TABLE IF EXISTS _rrows; DROP TABLE IF EXISTS _rtitle"

_RESIDUE_NAMESIM = ("GREATEST(similarity({n}, at.atitle), similarity({n}, at.abase))"
                    .format(n=_norm('g.name')))

# Each album's candidate groups, by their best release: what it covers (the
# positions, their recordings and differences), its size, how many of the
# album's positions it carries at all (within the band, timed or not), the
# group's name against the album's and its official releases.
_RESIDUE_GROUPS_SQL = f"""
WITH nt AS (SELECT album_id, count(DISTINCT track_id) AS total FROM _rowned GROUP BY album_id),
fit AS (
    SELECT DISTINCT ON (album_id, rel_id, track_id)
           album_id, rel_id, group_id, track_id, rec_gid, abs(len - dms) AS d, by_credit
      FROM _rrows
     WHERE len IS NOT NULL AND abs(len - dms) <= greatest({_RESIDUE_FIT_MS}, {_RESIDUE_FIT_SHARE} * dms)
     ORDER BY album_id, rel_id, track_id, abs(len - dms), rec_gid, by_credit),
rel AS (
    SELECT f.album_id, f.rel_id, f.group_id, count(*) AS cov, sum(f.d) AS d_sum, nt.total
      FROM fit f JOIN nt ON nt.album_id = f.album_id
     GROUP BY f.album_id, f.rel_id, f.group_id, nt.total
    HAVING count(*) >= 0.5 * nt.total),
rel_total AS (
    SELECT d.rel_id, count(*) AS n
      FROM (SELECT DISTINCT rel_id FROM rel) d
      JOIN mb_medium md ON md.release = d.rel_id
      JOIN mb_track mt ON mt.medium = md.id
     GROUP BY d.rel_id),
best AS (
    SELECT DISTINCT ON (r.album_id, r.group_id)
           r.album_id, r.rel_id, r.group_id, r.cov, r.d_sum, r.total, rt.n AS rel_total, rl.gid AS rel_gid
      FROM rel r JOIN rel_total rt ON rt.rel_id = r.rel_id JOIN mb_release rl ON rl.id = r.rel_id
     ORDER BY r.album_id, r.group_id, r.cov DESC, r.d_sum, abs(rt.n - r.total), rl.gid)
SELECT b.album_id, g.gid::text AS rg, b.rel_gid::text AS rel, g.name AS rg_name, b.cov,
       b.d_sum AS dsum, b.total, b.rel_total,
       (SELECT count(DISTINCT x.track_id) FROM _rrows x
         WHERE x.album_id = b.album_id AND x.rel_id = b.rel_id) AS carried,
       EXISTS (SELECT 1 FROM mb_release_group_secondary_type_join j
                 JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type
                WHERE j.release_group = g.id
                  AND st.name IN ('Compilation', 'DJ-mix', 'Mixtape/Street')) AS is_comp,
       (SELECT count(*) FROM mb_release r2 WHERE r2.release_group = g.id AND r2.status = 1) AS n_off,
       {_RESIDUE_NAMESIM} AS namesim,
       ARRAY(SELECT f.track_id FROM fit f WHERE f.album_id = b.album_id AND f.rel_id = b.rel_id
              ORDER BY f.track_id) AS tracks,
       ARRAY(SELECT f.rec_gid::text FROM fit f WHERE f.album_id = b.album_id AND f.rel_id = b.rel_id
              ORDER BY f.track_id) AS recs,
       ARRAY(SELECT f.d FROM fit f WHERE f.album_id = b.album_id AND f.rel_id = b.rel_id
              ORDER BY f.track_id) AS ds,
       ARRAY(SELECT f.by_credit FROM fit f WHERE f.album_id = b.album_id AND f.rel_id = b.rel_id
              ORDER BY f.track_id) AS by_credit
  FROM best b
  JOIN mb_release_group g ON g.id = b.group_id
  JOIN _rtitle at ON at.album_id = b.album_id"""

# Each album: its positions; whether any release carries half of them within
# the band at all (else nothing of the artist's is a candidate); whether a
# group named like it carries any of them (the rule defers to it); its
# positions of other artists, with their MBIDs (what MusicBrainz's answers
# must credit there).
_RESIDUE_ALBUMS_SQL = f"""
WITH nt AS (SELECT album_id, count(DISTINCT track_id) AS total FROM _rowned GROUP BY album_id)
SELECT nt.album_id, nt.total,
       (SELECT jsonb_object_agg(o.track_id, o.others) FROM _rowned o
         WHERE o.album_id = nt.album_id AND o.others IS NOT NULL) AS others,
       EXISTS (SELECT 1 FROM _rrows x WHERE x.album_id = nt.album_id
                GROUP BY x.rel_id HAVING count(DISTINCT x.track_id) >= 0.5 * nt.total) AS band,
       EXISTS (SELECT 1 FROM (SELECT DISTINCT group_id FROM _rrows x WHERE x.album_id = nt.album_id) x
                 JOIN mb_release_group g ON g.id = x.group_id
                 JOIN _rtitle at ON at.album_id = nt.album_id
                WHERE {_RESIDUE_NAMESIM} >= %(nmin)s) AS titled
  FROM nt"""


def _tracks_in_all(discs: dict, total: int) -> bool:
    """Whether `total` counts a copy's tracks through its discs ("1 of 22" on
    a disc of 13 beside one of 9) and they are all here: the discs that say
    it, and any that say no total, hold that many together, each one's
    numbers in a run from 1 or on from the disc before."""
    before = 0
    for _disc, files in sorted(discs.items()):
        if max((f["track_total"] or 0) for f in files) not in (0, total):
            continue
        here = {f["track"] for f in files if f["track"]}
        if here not in (set(range(1, len(here) + 1)), set(range(before + 1, before + len(here) + 1))):
            return False
        before += len(here)
    return before == total


def arriving_albums(album_ids) -> set:
    """The albums whose own files say they are still arriving: a copy —
    with the sibling disc folders it spans (`Album/CD1`, `Album/CD2`) —
    whose files declare positions that are not all here (a track total,
    `n/N`, of the disc's own or counted through the discs, a disc total).
    The canon makes no decision about such an album
    until the declared positions are here or an explicit scan takes it as
    it is (canonicalize_pending's `take_arriving`): a partial album bound to
    the same-titled single it fills half of, then folded into the owned
    single as its twin, was permanent (LIBRARY-WATCH-DESIGN §3.5). Only the
    album's own declaration of what is missing makes it wait — never a
    count: a two-track album declaring 2/2, or nothing, is complete. An
    artist's loose tracks never arrive: their files' totals name the
    releases they came from (SINGLES-1)."""
    from album_identity import dir_disc
    ids = [str(a) for a in album_ids]
    if not ids:
        return set()
    rows = db_query("""
        SELECT av.album_id::text AS album, av.directory_path AS d, COALESCE(mf.disc_number, 1) AS disc,
               mf.track_number AS track, mf.track_total, mf.disc_total
          FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
         WHERE av.album_id = ANY(%(ids)s::uuid[])
           AND NOT EXISTS (SELECT 1 FROM albums l WHERE l.id = av.album_id AND l.loose)
           AND EXISTS (SELECT 1 FROM album_variants y JOIN media_files x ON x.album_variant_id = y.id
                        WHERE y.album_id = av.album_id
                          AND (x.track_total IS NOT NULL OR x.disc_total IS NOT NULL))
    """, {"ids": ids})
    copies: dict = {}
    for r in rows:
        d = r["d"].rstrip("/")
        group = d.rpartition("/")[0] if dir_disc(d) else d
        copies.setdefault((r["album"], group), []).append(r)
    out = set()
    for (album, _g), files in copies.items():
        discs: dict = {}
        for f in files:
            discs.setdefault(f["disc"], []).append(f)
        declared_discs = max((f["disc_total"] or 0) for f in files)
        if sum(1 <= d <= declared_discs for d in discs) < declared_discs:
            out.add(album)
            continue
        for disc_files in discs.values():
            total = max((f["track_total"] or 0) for f in disc_files)
            present = {f["track"] for f in disc_files}
            if sum(1 <= t <= total for t in present if t) < total and not _tracks_in_all(discs, total):
                out.add(album)
                break
    return out


# The names an album (`a`, its copies `av` that hold files) goes by: its files'
# album tags, kept on the copies — never albums.title, which the canon writes:
# asked by that, a group it once chose is its own best witness (M1).
_TAGGED_AS = "coalesce(array_agg(DISTINCT av.raw_title) FILTER (WHERE av.raw_title IS NOT NULL), ARRAY[a.title])"


def _owned_counts(artist_id):
    """{album id: (its title, its tracks of the artist's, its files' album
    tags)}, the artist's owned albums."""
    # Count only THIS artist's tracks (ta2): a shared/mixed album directory
    # otherwise inflates the denominator and the coverage gates become
    # unpassable — Alanis' 18 tracks inside a 38-file dir = 0.47 < every frac.
    rows = db_query(f"""
        SELECT a.id::text AS album_id, a.title, count(DISTINCT t.id) AS ntracks, {_TAGGED_AS} AS tags
        FROM albums a
        JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary'
            AND aa.artist_id=%(id)s::uuid
        JOIN album_variants av ON av.album_id=a.id
        JOIN owned_files mf ON mf.album_variant_id=av.id
        JOIN tracks t ON t.id=mf.track_id
        JOIN track_artists ta2 ON ta2.track_id=t.id AND ta2.role='primary'
            AND ta2.artist_id=%(id)s::uuid
        GROUP BY a.id, a.title
    """, {"id": str(artist_id)})
    return {r["album_id"]: (r["title"], r["ntracks"], r["tags"]) for r in rows}


def _fits(hit: dict) -> bool:
    return hit["timed"] and hit["dd"] <= TRACK_LENGTH_FIT_S


def _group(rows):
    """{album: its match}: `hits` tracks matched, `timed` of them by a length,
    `fit` within TRACK_LENGTH_FIT_S of it, `exact` by title; `recs`, what its
    files are stamped with (_STAMP_TOL); `amb`, the artists' votes."""
    by_album: dict = {}
    for r in rows:
        m = by_album.setdefault(r["album_id"], {"recs": {}, "amb": {}, "hits": 0, "timed": 0, "fit": 0, "exact": 0})
        m["hits"] += 1
        m["fit"] += _fits(r)
        if not r["timed"] or r["dd"] <= (_STAMP_TOL if r["exact"] else _STAMP_FTOL):
            m["recs"][r["track_id"]] = r["rec_mbid"]
        m["timed"] += r["timed"]
        m["exact"] += r["exact"]
        if r["artist_mbid"]:
            m["amb"][r["artist_mbid"]] = m["amb"].get(r["artist_mbid"], 0) + 1
    return by_album


def _unrefuted(artist_id, mbids: list) -> list:
    """The candidates MusicBrainz's answers never refuted for this artist: a
    refuted one would only stamp its slice's pointers on the files again, and
    those then stand as evidence against the artist's true binding."""
    if not mbids:
        return mbids
    refuted = {r["m"] for r in db_query(
        "SELECT mbid::text AS m FROM mb_refuted_bindings WHERE artist_id = %(a)s::uuid",
        {"a": str(artist_id)})}
    return [m for m in mbids if m not in refuted]


def _whom(artist_id, name: str) -> tuple:
    """(the candidates for an artist, those of them only near in name:
    _borne_out)."""
    cands = _unrefuted(artist_id, _candidates(name))
    near = frozenset(cands) - bearers(name, cands) if cands else frozenset()
    if near and ANOTHERS_SONGS.search(name):
        cands = [c for c in cands if c not in near]
    return cands, near


def _loose_copies(artist_id, albums: list) -> list:
    """The copies of the artist's loose tracks among `albums`, each a
    candidate release of its own (SINGLES-1 §9): its folder, where it is
    held, the title it would take lifted (album_identity.lifted_title) and
    its tracks, which the cascade's fractions count. A lift moves the whole
    folder, so only a copy every track of which is the artist's is asked:
    one that holds another artist's (the remixes and features of Q3) is no
    release of his, whatever of his it holds."""
    from album_identity import lifted_title
    rows = db_query("""
        SELECT av.id AS variant, av.album_id::text AS album_id, av.directory_path,
               av.raw_artist, av.location::text AS location, av.hqp_endpoint_id,
               count(DISTINCT mf.track_id) AS ntracks
          FROM albums a
          JOIN album_variants av ON av.album_id = a.id
          JOIN owned_files mf ON mf.album_variant_id = av.id
         WHERE a.id = ANY(%(albums)s::uuid[]) AND a.loose
         GROUP BY av.id
        HAVING bool_and(EXISTS (SELECT 1 FROM track_artists ta2 WHERE ta2.track_id = mf.track_id
                                   AND ta2.role = 'primary' AND ta2.artist_id = %(id)s::uuid))
         ORDER BY av.id""", {"id": str(artist_id), "albums": albums})
    return [{**r, "title": lifted_title(r["directory_path"])} for r in rows]


def _dominant(m: dict) -> str:
    """The artist most of an album's matched recordings vote for."""
    return max(m["amb"], key=m["amb"].get) if m["amb"] else None


def _his_mbids(name: str, resolved: dict) -> set:
    """Whom a one-track album's lone hit may stand for on a title merely
    alike: the one artist MusicBrainz has under this very name, and those the
    artist's albums name by more than one hit."""
    alone = _name_exact_gids(name)
    return ({alone[0]} if len(alone) == 1 else set()) | {
        _dominant(r) for r in resolved.values() if r["matched"] > 1 and r["amb"]}


# The share of what was asked an artist only near in name must have, and the
# share of what MusicBrainz times that must last as long (_borne_out). A song's
# title is everybody's, its length to two seconds one take's: a tribute act
# plays the songs, and not at their lengths.
_NEAR_SHARE = 0.6


def _borne_out(hits: int, timed: int, fit: int, asked: int) -> bool:
    """Whether the files are by an artist whose name theirs is only near
    (canon.match.candidates): he has most of what was `asked`, and most of
    the `timed` hits `fit` their recordings' lengths. One he has no length of
    says nothing for him: with none, it takes as many hits as a group's
    content alone does."""
    return hits >= _NEAR_SHARE * asked and fit >= _NEAR_SHARE * timed and (fit > 0 or hits >= _RG_MIN_CONTENT)


def _verify(cur, artist_id, name: str, ntracks: dict, copy: int = None, albums: dict = None,
            near: frozenset = frozenset()) -> dict:
    """The cascade's passes over the albums of `ntracks` ({album id: its
    tracks of the artist's}), each pass re-matching only what the earlier
    left unverified, the pass that verifies winning; `copy` asks one copy
    of its album alone. The session's _recs and _agroup must stand.

    A one-track album has a lone hit for its evidence, which proves something
    on an exact title, as in the track layer (_track_layer_pick). On one
    merely alike ("Angel", "Angels", 6 s apart) it stands only for an artist
    who is this one already (_his_mbids, with `albums`, what the artist's
    other albums verified): never for a namesake, nor for the nearest name of
    one MusicBrainz does not have (L5)."""
    resolved: dict = {}
    alike: dict = {}     # {one-track album: its first lone hit on an alike title}
    pending = set(ntracks)
    cache: dict = {}
    for label, dur, fdur, sim, minm, frac, cap in _CASCADE:
        if not pending:
            break
        key = (dur, fdur, sim)
        if key not in cache:
            cur.execute("SET pg_trgm.similarity_threshold = %s", (sim,))
            cur.execute(_MATCH_SQL, {"artist": str(artist_id), "albums": list(pending),
                                     "durtol": dur, "fdurtol": fdur, "copy": copy})
            cache[key] = _group(cur.fetchall())
        for aid in list(pending):
            m = cache[key].get(aid)
            ntr = ntracks[aid]
            # only the title pass is title-only by design: in every
            # other pass a lengthless match anchors nothing (§2.1)
            nm = (m["hits"] if label == "title" else m["timed"]) if m else 0
            floor = min(minm, ntr) if cap else minm
            if m and nm >= floor and nm / ntr >= frac:
                found = {**m, "matched": nm, "pass": label,
                         "key": (min(dur, _STAMP_TOL), min(fdur, _STAMP_FTOL), sim)}
                if ntr == 1 and not m["exact"]:
                    alike.setdefault(aid, found)
                else:
                    resolved[aid] = found
                    pending.discard(aid)
    alike = {aid: m for aid, m in alike.items() if aid not in resolved}
    if alike:
        his = _his_mbids(name, {**(albums or {}), **resolved})
        resolved.update((aid, m) for aid, m in alike.items() if _dominant(m) in his)
    for aid in [aid for aid, m in resolved.items() if _dominant(m) in near]:
        m = resolved[aid]
        m["proved"] = m["fit"] >= _NEAR_SHARE * ntracks[aid]
        if not _borne_out(m["hits"], m["timed"], m["fit"], ntracks[aid]):
            del resolved[aid]
    return resolved


_BRACKETED = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])")
_ANOTHER_RECORD = re.compile(
    rf"\b(?:{versions.ANY}|{_MIX_WORDS}|remixes|remixed|sessions?|tour|rehearsals?|covers?|tribute)\b", re.I)


def _bare(title: str, artist: str) -> str:
    """The album's own name in its tag: without what a shop's or a ripper's
    brackets add ("(Vinyl, ZL 37.391)") — never a bracket that names another
    record of the songs —, the artist's name before it ("Cerrone VI") or its
    number in a series ("Halo 12: Closure")."""
    was, name = None, title
    while name != was:
        was, name = name, _BRACKETED.sub(lambda m: m[0] if _ANOTHER_RECORD.search(m[0]) else "", name).strip()
    name = re.sub(rf"^{re.escape(artist)}\b[\s:,–—-]*(?=\w)", "", name, flags=re.I)
    name = re.sub(r"^[^:]*\d\s*:\s+(?=\w)", "", name)
    return name or title


def _release_groups(cur, artist_id, name: str, names: dict, copy: int = None) -> dict:
    """{album id: (group, release)} for the verified albums of `names`
    ({album id: the names it goes by}) of the artist `name` by _RG_SQL's bidirectional gate;
    `copy` asks one copy of its album alone."""
    # edition-stripped titles for the RG name gate (single source of
    # truth = base_title; SQL can't strip the edition word list), folded by
    # the query as the group's name is: one fold on both sides
    cur.execute("DROP TABLE IF EXISTS _abase")
    cur.execute("CREATE TEMP TABLE _abase (album_id text, base text, title text, bare text, whole text)")
    psycopg2.extras.execute_values(cur, "INSERT INTO _abase (album_id, base, title, bare, whole) VALUES %s",
                                   [(aid, base_title(t), t, _bare(t, name), f"{name} {t}") for aid, titles in names.items() for t in titles])
    cur.execute("SET pg_trgm.similarity_threshold = %s", (_RG_SIM,))
    cur.execute(_RG_SQL, {"artist": str(artist_id), "albums": list(names), "copy": copy})
    return {r["album_id"]: (r["rg_mbid"], r["rel_mbid"]) for r in cur.fetchall()}


def group_of_a_copy(artist_id: str, name: str, album_id: str, copy: int, tag: str) -> Optional[str]:
    """The release group the cascade gives a copy of the artist's album asked
    alone, by its own tag (canon.misnamed)."""
    cands, _near = _whom(artist_id, name)
    if not cands:
        return None
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        _load_recs(cur, cands, artist_id)
        cur.execute("ANALYZE _recs")
        try:
            return _release_groups(cur, artist_id, name, {album_id: [tag]}, copy=copy).get(album_id, (None, None))[0]
        finally:
            cur.execute("RESET pg_trgm.similarity_threshold")  # don't leak to the pool


def resolve_artist(artist_id, name: str, take_arriving: bool = True) -> dict:
    """Read-only cascaded recording-centric resolve. Materialises the candidate
    recordings once (TEMP _recs), then each cascade pass re-matches only the
    unverified residue with looser parameters; the pass that verifies wins.
    Without `take_arriving`, an album still arriving by its own files' words
    (arriving_albums) is left out of the plan.

    An artist's loose tracks (albums.loose) are no release: the cascade binds
    their tracks' recordings as any album's, and never asks for a group. Each
    of their copies that is the artist's alone (_loose_copies) is asked
    alone instead — the cascade's passes over the
    copy's own tracks, then the group's bidirectional gate, named by the
    title it would take (SINGLES-1 §9): a copy that verifies against ONE
    release group is `lifts`, which apply_artist moves out of the loose
    tracks as that album. What the cascade leaves of the artist's tracks in
    loose copies — his own or another artist's — is matched one track at a
    time by the track layer's own match and gates (_loose_residue), under an
    MBID the plan binds the artist to: `loose`, which apply_artist binds.
    A group that may not name an album or a lift (card_names.of_another_name)
    is none of theirs here, and the recordings are what they are without it.
    An album's `whole`: its copies' files an edition of its group answers
    (canon.whole_copies), over what `recordings` says of their tracks.
    `no_release`: every album he owns is loose tracks, of which the plan
    verifies and lifts nothing — the track layer's (canonicalize_pending)."""
    from canon import whole_copies
    from canon.card_names import of_another_name
    cands, near = _whom(artist_id, name)
    owned = _owned_counts(artist_id)
    loose = {r["id"] for r in db_query("SELECT id::text AS id FROM albums "
                                       "WHERE id = ANY(%(a)s::uuid[]) AND loose", {"a": list(owned)})}
    # read before the positional tier's and the arriving albums leave the
    # plan: an artist who owns one of them owns a release
    loose_only = set(owned) <= loose
    # an album the positional tier bound here is not the cascade's to
    # re-decide: a copy's positions chose the group (canon.positional). An
    # album only labelled so (a seed's, a share's) is this node's to decide.
    for row in db_query("SELECT DISTINCT album_id::text AS id FROM album_variants "
                        "WHERE album_id = ANY(%(a)s::uuid[]) AND positional_bound", {"a": list(owned)}):
        owned.pop(row["id"])
    if not take_arriving:
        for album in arriving_albums(owned):
            owned.pop(album)

    resolved: dict = {}
    lifts: list = []
    artist_mbids: set = set()
    residue = None
    if cands and owned:
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            _load_recs(cur, cands, artist_id)
            cur.execute("CREATE INDEX ON _recs (id)")    # the re-pick's group arm: whose vote
            cur.execute("ANALYZE _recs")
            cur.execute(_AGROUP_DROP)
            cur.execute(_AGROUP_SQL)
            try:
                resolved = _verify(cur, artist_id, name, {aid: ntr for aid, (_t, ntr, _tags) in owned.items()},
                                   near=near)
                # each copy of the loose tracks alone, while _agroup is empty
                for c in _loose_copies(artist_id, sorted(loose)):
                    got = _verify(cur, artist_id, name, {c["album_id"]: c["ntracks"]}, copy=c["variant"],
                                  albums=resolved, near=near)
                    if not got or not got[c["album_id"]].get("proved", True):
                        continue
                    rg, rel = _release_groups(cur, artist_id, name, {c["album_id"]: [c["title"]]},
                                              copy=c["variant"]).get(c["album_id"], (None, None))
                    m = got[c["album_id"]]
                    if rg and not of_another_name({c["album_id"]: (rg, m["recs"])}, c["variant"], c["title"]):
                        lifts.append({**c, "rg_mbid": rg, "release_mbid": rel, "recordings": m["recs"],
                                      "artist_mbid": _dominant(m)})
                # RG once over the verified albums — decoupled from the verifying pass
                # — but of one whose artist is only near in name, by its lengths alone
                grouped_ids = [aid for aid, r in resolved.items() if aid not in loose and r.get("proved", True)]
                rg = _release_groups(cur, artist_id, name, {aid: owned[aid][2] for aid in grouped_ids}) \
                    if grouped_ids else {}
                for aid, r in resolved.items():
                    r["rg"], r["rel"] = rg.get(aid, (None, None))
                    r["held"], r["whole"] = None, []
                if resolved:
                    # A group apply_artist leaves as it is stays the album's
                    # whatever this plan finds (B-299): the mint's, whose
                    # tracklist the album holds, the person's, one another
                    # author gave — the copy is read against it. The AI
                    # canon's is no evidence here: never read.
                    cur.execute(_HELD_GROUP_SQL, {"albums": list(resolved)})
                    for row in cur.fetchall():
                        resolved[row["album_id"]]["held"] = row["rg"]
                    # but the mint's of another record of the same title (his
                    # two self-titled albums are one row here): the plan
                    # verified a group, and none of the copy's recordings is
                    # of the held one
                    cur.execute(_ANOTHER_RECORDS_GROUP_SQL, {
                        "albums": [aid for aid, r in resolved.items()
                                   if r["held"] and r["rg"] and r["held"] != r["rg"] and r["recs"]],
                        "pairs": psycopg2.extras.Json([[aid, rec] for aid, r in resolved.items()
                                                       if r["held"] and r["rg"] for rec in r["recs"].values()])})
                    for row in cur.fetchall():
                        resolved[row["album_id"]].update(held=None, unmint=True)
                    groupless = {aid: (r["recs"], r["amb"]) for aid, r in resolved.items()}
                    # The recordings again, the album's group first (§12.7), under
                    # the tolerances of the pass that verified it: which of a
                    # track's candidates is picked moves, and the group's own
                    # tracks are candidates too (CANON-COST-2 §3.2) — a track no
                    # recording of the artist's fitted may take its group's.
                    grouped = {aid: r for aid, r in resolved.items() if r["held"] or r["rg"]}
                    if grouped:
                        psycopg2.extras.execute_values(cur, "INSERT INTO _agroup VALUES %s",
                                                       [(aid, r["held"] or r["rg"])
                                                        for aid, r in grouped.items()])
                        cur.execute(_GTRACKS_FILL_SQL)
                        cur.execute("ANALYZE _gtracks")
                        for key in {r["key"] for r in grouped.values()}:
                            dur, fdur, sim = key
                            albums = [aid for aid, r in grouped.items() if r["key"] == key]
                            cur.execute("SET pg_trgm.similarity_threshold = %s", (sim,))
                            cur.execute(_MATCH_SQL, {"artist": str(artist_id), "albums": albums,
                                                     "durtol": dur, "fdurtol": fdur, "copy": None})
                            for aid, m in _group(cur.fetchall()).items():
                                r = grouped[aid]
                                r["recs"] = m["recs"]
                                # of namesakes the group's one — but not by the few songs near a
                                # length where the title pass verified, any length good enough
                                if 2 * sum(m["amb"].values()) >= sum(r["amb"].values()):
                                    r["amb"] = m["amb"]
                    for w in whole_copies.standing(
                            cur, albums={aid: r["held"] or r["rg"] for aid, r in resolved.items()}):
                        resolved[w["album"]]["whole"].append(w)
                    # with the recordings the group gives them, which the files
                    # will have when their card is dealt
                    for aid in of_another_name({
                            aid: (r["rg"], {**r["recs"], **{w["track"]: w["recording"] for w in r["whole"]}})
                            for aid, r in resolved.items() if r["rg"] and not r["held"]}):
                        r = resolved[aid]
                        r.update(rg=None, rel=None, unmint=False, whole=[])
                        r["recs"], r["amb"] = groupless[aid]
                # with neither a group nor a recording nothing of the album's
                # would bear out whom its titles were found under
                for r in resolved.values():
                    if not (r["recs"] or r["rg"] or r["held"]):
                        r["amb"] = {}
                artist_mbids = ({_dominant(r) for r in resolved.values() if r["amb"]}
                                | {c["artist_mbid"] for c in lifts if c["artist_mbid"]})
                residue = _loose_residue(cur, artist_id, resolved, artist_mbids,
                                         [c["variant"] for c in lifts])
            finally:
                cur.execute("RESET pg_trgm.similarity_threshold")  # don't leak to the pool
                cur.execute(_RECS_DROP)
                cur.execute("DROP TABLE IF EXISTS _abase")
                cur.execute(_AGROUP_DROP)

    albums = []
    for aid, (title, ntr, _tags) in owned.items():
        r = resolved.get(aid)
        albums.append({
            "album_id": aid, "title": title, "ntracks": ntr,
            "matched": r["matched"] if r else 0,
            "rg_mbid": r["rg"] if r else None,
            "held_rg": r["held"] if r else None, "unmint": bool(r) and r.get("unmint", False),
            "release_mbid": r["rel"] if r else None,
            "artist_mbid": _dominant(r) if r and r.get("proved", True) else None,
            "recordings": r["recs"] if r else {}, "whole": r["whole"] if r else [],
            "verified": bool(r), "pass": r["pass"] if r else None,
        })
    return {"artist_id": str(artist_id), "name": name, "albums": albums,
            "artist_mbids": sorted(artist_mbids), "lifts": lifts, "loose": residue, "near": sorted(near),
            "no_release": loose_only and not resolved and not lifts}


# An album's group the cascade's apply may write (B-299): its own
# ('overlap_verified'), the AI canon's album tier's ('ai', since 2026-12-14:
# a judgment the cascade's own verified group outranks), or none anyone set
# — and only with a group the plan verified, never NULL. The mint's (no
# confidence: the album holds its tracklist), the positional tier's, the
# person's and one another node gave stay as they are, even where the plan
# agrees.
_APPLY_OWNS_GROUP = ("((coalesce({a}.mb_match_confidence IN ('overlap_verified', 'ai'), FALSE)"
                     " OR ({a}.musicbrainz_id IS NULL AND {a}.mb_match_confidence IS NULL))"
                     f" AND NOT {AUTHORED_ELSEWHERE})")
_HELD_GROUP_SQL = f"""
    SELECT a.id::text AS album_id, a.musicbrainz_id::text AS rg FROM albums a
     WHERE a.id = ANY(%(albums)s::uuid[]) AND a.musicbrainz_id IS NOT NULL
       AND NOT {_APPLY_OWNS_GROUP.format(a='a')}"""

# The mint's group: set by no tier, by no other node, on no pick of the seed's
_MINTS_GROUP = (f"({{a}}.musicbrainz_id IS NOT NULL AND {{a}}.mb_match_confidence IS NULL AND NOT {AUTHORED_ELSEWHERE}"
                " AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = {a}.id))")
# Of `albums`, those whose minted tracklist, or any release of its group,
# holds none of the recordings the plan gives the copy (`pairs`). One whose
# tracklist this node does not know says nothing.
_ANOTHER_RECORDS_GROUP_SQL = f"""
    WITH held AS (
        SELECT a.id::text AS album_id, atr.recording_mbid AS rec
          FROM albums a JOIN album_tracks atr ON atr.album_id = a.id
         WHERE a.id = ANY(%(albums)s::uuid[]) AND {_MINTS_GROUP.format(a='a')} AND atr.recording_mbid IS NOT NULL
        UNION
        SELECT a.id::text, rec.gid
          FROM albums a
          JOIN mb_release_group g ON g.gid = a.musicbrainz_id
          JOIN mb_release rl ON rl.release_group = g.id
          JOIN mb_medium md ON md.release = rl.id
          JOIN mb_track mt ON mt.medium = md.id
          JOIN mb_recording rec ON rec.id = mt.recording
         WHERE a.id = ANY(%(albums)s::uuid[]) AND {_MINTS_GROUP.format(a='a')})
    SELECT h.album_id FROM held h
      LEFT JOIN jsonb_array_elements(%(pairs)s::jsonb) p ON p->>0 = h.album_id AND (p->>1)::uuid = h.rec
     GROUP BY h.album_id HAVING count(p) = 0"""


# A lift whose copy an import changed while the lift waited for it: its
# artist is asked again (canonicalize_pending leaves it due)
ASK_AGAIN = "ask again"

# The copy still as _loose_copies asked it: in its artist's loose tracks,
# every track it holds the artist's, as many as then, the ones the cascade
# matched among them
_STILL_ASKED = """
    SELECT al.loose
           AND bool_and(EXISTS (SELECT 1 FROM track_artists ta
                                 WHERE ta.track_id = mf.track_id AND ta.role = 'primary'
                                   AND ta.artist_id = CAST(:artist AS uuid)))
           AND count(DISTINCT mf.track_id) = :ntracks
           AND CAST(:matched AS uuid[]) <@ array_agg(mf.track_id)
      FROM album_variants av JOIN albums al ON al.id = av.album_id
      JOIN owned_files mf ON mf.album_variant_id = av.id
     WHERE av.id = :v
     GROUP BY al.loose"""


def _lift(artist_id, c: dict) -> str:
    """One copy of an artist's loose tracks out of them, as the release the
    cascade bound it to (the plan's `lifts`; SINGLES-1 §9, the canon's last
    word): the folder rule's own assignment of a copy the canon bound — its
    lifted title and credit — through the one mover (scanner.move_albums),
    and the group on the album it lands in, in ONE transaction, so no
    re-read of the folder sees the copy out without the verdict that keeps
    it out. The album it lands in takes the group as the cascade's apply
    would — one holding none, the AI canon's — and one the mint gave it of
    the same group takes the cascade's word on it. Unless the album then
    holds the group as a verdict the folder rule reads (scanner.CANON_BOUND;
    another group held, one another author gave), nothing is written: the
    copy stays, as the folder rule would send it back. Returns the album,
    None when the copy stays.

    The transaction's first statement takes the copy's folder stripe
    (scanner.folder_stripes), holding nothing while it waits: an import
    deciding the folder ends first, and one that comes later reads the
    verdict, so a file it adds goes with the lifted copy (album_identity.
    assign_dir_albums' `bound`). The lift moves the copy the cascade asked,
    as it asked it: one an import changed while the lift waited (a file
    added, gone, read as another track or another artist's, the copy out of
    the loose tracks) stays where it is, ASK_AGAIN — its artist's next pass
    asks it as it is now."""
    from scanner import (CANON_BOUND, FOLDER_LOCK_CLASS, LOCAL_FILES, FileSink, _Albums,
                         derive_filetag_genres, folder_stripe, move_albums)
    sink = LOCAL_FILES if c["location"] == "local" else FileSink("hqplayer", c["hqp_endpoint_id"])
    with SessionLocal() as db:
        db.execute(_sql("SELECT pg_advisory_xact_lock(:k, :s)"),
                   {"k": FOLDER_LOCK_CLASS, "s": folder_stripe(sink, c["directory_path"])})
        if not db.execute(_sql(_STILL_ASKED), {"v": c["variant"], "artist": str(artist_id),
                                               "ntracks": c["ntracks"],
                                               "matched": list(c["recordings"])}).scalar():
            logger.info("canon: %s changed while its lift waited — its artist is asked again",
                        c["directory_path"])
            return ASK_AGAIN
        files = db.execute(_sql(f"SELECT id, disc_number FROM {sink.files_table} "
                                "WHERE album_variant_id = :v"), {"v": c["variant"]}).fetchall()
        target, _minted = _Albums(db, sink).resolve(c["directory_path"], c["title"], c["raw_artist"],
                                                      {f.disc_number or 1 for f in files},
                                                      exclude_variant=c["variant"])
        touched: set = set()
        move_albums({c["variant"]: [(f.id, c["title"], c["raw_artist"], f.disc_number) for f in files]},
                    sink, touched, db=db)
        db.execute(_sql(f"""UPDATE albums a SET musicbrainz_id = :rg, mb_match_confidence = 'overlap_verified'
                             WHERE a.id = :a AND NOT {AUTHORED_ELSEWHERE.format(a='a')}
                               AND (a.musicbrainz_id IS NULL OR a.mb_match_confidence = 'ai'
                                    OR (a.musicbrainz_id = :rg AND a.mb_match_confidence IS NULL))"""),
                   {"rg": c["rg_mbid"], "a": target})
        if not db.execute(_sql(f"SELECT {CANON_BOUND.format(al='al')} AND al.musicbrainz_id = :rg "
                               "FROM albums al WHERE al.id = :a"), {"rg": c["rg_mbid"], "a": target}).scalar():
            logger.info("canon: %s stays in its artist's loose tracks — %s holds another group",
                        c["directory_path"], target)
            return None
        derive_filetag_genres(db, touched)
        db.commit()
    logger.info("canon: %s left its artist's loose tracks as %s (group %s)",
                c["directory_path"], target, c["rg_mbid"])
    return target


def _unmint(album: dict, artist_id: str, name: str) -> bool:
    """The minted tracklist of another record off an album, and the group the
    plan verified with its tracklist in its place (the plan's `unmint`), in one
    transaction (discography._persist_phantom_tracklist, `another_record`). A
    group no release of which can be minted leaves the album its files alone.
    False while MusicBrainz's answer for the new one is missing (a node without
    the dump): the album stays as it is."""
    from credits import CREDITS_LOCK_KEY
    from discography import _persist_phantom_tracklist
    asks = mb_answers.Asks("owned_artist", artist_id, mb_answers.PRIORITY_OWNED) if confirm.required() else None
    slots = _persist_phantom_tracklist(album["album_id"], artist_id, name, album["rg_mbid"], asks,
                                       covering=frozenset(album["recordings"].values()), another_record=True)
    if asks:
        asks.flush()
    if slots is None:
        return False
    if not slots:
        with transaction() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (CREDITS_LOCK_KEY,))
            cur.execute("DELETE FROM album_tracks WHERE album_id = %s::uuid", (album["album_id"],))
            cur.execute("UPDATE albums SET musicbrainz_id = %s::uuid, mb_match_confidence = 'overlap_verified' "
                        "WHERE id = %s::uuid", (album["rg_mbid"], album["album_id"]))
    return True


def _bind(cur, claims: list) -> int:
    """_BIND_SQL over [(recording, track)]. Returns the rows written."""
    if not claims:
        return 0
    cur.execute(_BIND_SQL, {"recs": [r for r, _t in claims], "tracks": [t for _r, t in claims],
                            "mv": MATCHER_VERSION})
    return cur.rowcount


def _name_by_content(cur, artist_id: str, mbids: list, near: set, st: dict) -> None:
    """The artist's links to the MBIDs his files bore out. Those of them his
    name is only `near` at 'name_fuzzy', taken from nobody and raising only a
    guess of the same pair: the artist who bears the name takes the MBID as
    his files come, a tribute act's or a misspelling's until then. The others
    at 'overlap_verified', over what a name alone gave another."""
    if near:
        # a verified link of before 2026-12-25 was written without this distinction
        cur.execute("UPDATE artist_mbids SET confidence = 'name_fuzzy' WHERE artist_id = %s::uuid "
                    "AND mbid = ANY(%s::uuid[]) AND confidence = 'overlap_verified'", (artist_id, sorted(near)))
        for mbid in near.intersection(mbids):
            cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_fuzzy') "
                        "ON CONFLICT (mbid) DO UPDATE SET confidence = EXCLUDED.confidence "
                        "WHERE artist_mbids.confidence IN ('ai', 'phantom') "
                        "AND artist_mbids.artist_id = EXCLUDED.artist_id", (mbid, artist_id))
            st["artist_mbids"] += cur.rowcount
    his = [m for m in mbids if m not in near]
    _weaken_near(cur, his, artist_id)
    for mbid in his:
        # the plan's verification raises a guess of the same pair — the AI
        # canon's judgment, or the phantom canon's name and genres, written
        # while the artist had no file (B-487): never another's. What a name
        # gave it takes from any artist: that tier takes what the content
        # left, and asked before this artist's files came, or in an earlier
        # batch, it could not know
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                    "VALUES (%s,%s,'overlap_verified') "
                    "ON CONFLICT (mbid) DO UPDATE SET confidence = EXCLUDED.confidence, "
                    "artist_id = EXCLUDED.artist_id "
                    "WHERE artist_mbids.confidence IN ('name_exact', 'name_fuzzy') "
                    "OR artist_mbids.confidence IN ('ai', 'phantom') "
                    "AND artist_mbids.artist_id = EXCLUDED.artist_id", (mbid, artist_id))
        st["artist_mbids"] += cur.rowcount


def _weaken_near(cur, mbids: list, artist_id: str) -> None:
    """The verified links another artist than this one holds to `mbids` by a
    name only near theirs, written before 2026-12-25: at the tier they are
    of, so this one, who bears the name, takes them."""
    cur.execute("SELECT am.mbid::text, ar.name FROM artist_mbids am JOIN artists ar ON ar.id = am.artist_id "
                "WHERE am.mbid = ANY(%s::uuid[]) AND am.artist_id <> %s::uuid "
                "AND am.confidence = 'overlap_verified'", (list(mbids), artist_id))
    near = [mbid for mbid, holder in cur.fetchall() if not bearers(holder, [mbid])]
    if near:
        cur.execute("UPDATE artist_mbids SET confidence = 'name_fuzzy' WHERE mbid = ANY(%s::uuid[])", (near,))


def apply_artist(artist_id, name: str, plan: dict = None) -> dict:
    """Persist a resolve plan (materialize, increment 1): albums.musicbrainz_id (RG)
    + album_artists.mbid + media_files.recording_mbid + artist_mbids + track_mbids.
    Atomic per artist, idempotent (overwrites / ON CONFLICT DO NOTHING; an
    MBID the artist holds at the AI canon's 'ai' or the phantom canon's
    'phantom' is raised to the plan's 'overlap_verified'). Unique-PK
    collisions (an MBID already held by another artist/song) are SKIPPED here —
    they are the merge worklist for the structural pass (increment 2: merge +
    rename to MB-canonical). No rename/merge in this pass. The plan's `lifts`
    leave the artist's loose tracks first (_lift), each a transaction of its
    own, and are then applied as the albums they became; `ask_again` counts
    those an import changed while they waited.

    The plan's `loose` (LOOSE-MATCH-1) binds in the same transaction, after
    the lifts: each hit's files in the residue's copies take its recording,
    and the track the binding, as the track layer binds; a copy the plan
    lifts is in no residue, its recordings the cascade's. On a
    node without the dump the layer's own verdict decides it first
    (_trackonly_verdict, by MBID through mb_answers); while an answer is
    missing nothing of it is bound and `waiting` says so.

    A file the plan's `whole` answers takes that recording, another artist's
    on the same copy too, and its track's pick stays the other files' alone."""
    from canon import whole_copies
    plan = plan or resolve_artist(artist_id, name)
    aid = str(artist_id)
    checked = confirm.required()
    st = {"albums": 0, "album_artists": 0, "files": 0, "artist_mbids": 0, "track_mbids": 0,
          "held_groups_kept": 0, "lifted": 0, "ask_again": 0, "loose_files": 0, "loose_track_mbids": 0}
    albums = list(plan["albums"])
    for c in plan.get("lifts") or ():
        target = _lift(aid, c)
        if target == ASK_AGAIN:
            st["ask_again"] += 1
        elif target:
            st["lifted"] += 1
            albums.append({"album_id": target, "verified": True, "rg_mbid": c["rg_mbid"], "held_rg": None,
                           "release_mbid": c["release_mbid"], "artist_mbid": c["artist_mbid"],
                           "recordings": c["recordings"]})
    loose = plan.get("loose")
    if loose and checked:
        verdict, _target = _trackonly_verdict(aid, loose.get("name", name), loose["artist_mbid"], loose["hits"])
        if verdict is confirm.WAIT:
            st["waiting"] = True
        if verdict is not True:
            loose = None
    for a in albums:
        if a.get("unmint"):
            if _unmint(a, aid, name):
                st["albums"] += 1
            else:
                st["waiting"] = True
    stands = [w for a in albums if a["verified"] for w in a.get("whole") or ()]
    left = whole_copies.answered(stands)
    bound: list = []
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                for a in albums:
                    if not a["verified"]:
                        continue
                    # The group as the plan verifies it, over its own alone
                    # (B-299) — and never NULL over a group: a plan that
                    # finds none is no evidence against the one the album
                    # holds (a copy whose tags matched nothing), which stays,
                    # counted; a verified other group replaces its own. The
                    # AI canon's group the plan verifies becomes the plan's
                    # own: the track layer reads it from then on.
                    if a["rg_mbid"]:
                        cur.execute(f"""UPDATE albums a SET musicbrainz_id = %(rg)s::uuid,
                                               mb_match_confidence = 'overlap_verified'
                                         WHERE a.id = %(al)s::uuid
                                           AND {_APPLY_OWNS_GROUP.format(a='a')}
                                           AND (a.musicbrainz_id IS DISTINCT FROM %(rg)s::uuid
                                                OR a.mb_match_confidence = 'ai')""",
                                    {"rg": a["rg_mbid"], "al": a["album_id"]})
                        st["albums"] += cur.rowcount
                        kept = bool(a["held_rg"]) and a["held_rg"] != a["rg_mbid"]
                    else:
                        cur.execute("SELECT 1 FROM albums WHERE id = %s::uuid AND musicbrainz_id IS NOT NULL",
                                    (a["album_id"],))
                        kept = bool(cur.rowcount)
                    if kept:
                        st["held_groups_kept"] += 1
                        logger.debug("canon: %s keeps its group, the plan's is %s",
                                     a["album_id"], a["rg_mbid"])
                    if a["release_mbid"] and checked:
                        # The release that covered the album: kept on every copy
                        # of it that names no release of this group yet — the
                        # evidence a node without the dump re-checks. Only where
                        # the album holds that group (one another tier set stays).
                        cur.execute("""UPDATE album_variants av SET release_mbid = %(rel)s
                                       WHERE av.album_id = %(al)s
                                         AND EXISTS (SELECT 1 FROM albums al WHERE al.id = av.album_id
                                                        AND al.musicbrainz_id = %(rg)s::uuid)
                                         AND (av.release_mbid IS NULL OR NOT EXISTS (
                                             SELECT 1 FROM mb_release r
                                               JOIN mb_release_group g ON g.id = r.release_group
                                              WHERE r.gid = av.release_mbid AND g.gid = %(rg)s))""",
                                    {"rel": a["release_mbid"], "al": a["album_id"],
                                     "rg": a["rg_mbid"]})
                    if a["artist_mbid"]:
                        # A pair MusicBrainz's answers refuted stays unattributed
                        # (canon.confirm.withdraw), as artist_mbids' trigger keeps it.
                        cur.execute("UPDATE album_artists SET mbid=%s WHERE album_id=%s "
                                    "AND artist_id=%s AND role='primary' "
                                    "AND NOT EXISTS (SELECT 1 FROM mb_refuted_bindings r "
                                    "WHERE r.artist_id = %s::uuid AND r.mbid = %s::uuid)",
                                    (a["artist_mbid"], a["album_id"], aid, aid, a["artist_mbid"]))
                        st["album_artists"] += cur.rowcount
                    for tid, rec in a["recordings"].items():
                        took = 0
                        for table in ("media_files", "hqp_library_files"):
                            cur.execute(f"UPDATE {table} f SET recording_mbid=%s "
                                        "FROM album_variants av WHERE f.album_variant_id=av.id "
                                        "AND av.album_id=%s AND f.track_id=%s AND f.id <> ALL(%s)",
                                        (rec, a["album_id"], tid, left[table]))
                            took += cur.rowcount
                        st["files"] += took
                        if took:
                            bound.append((rec, tid))
                # the residue's copies while they are loose tracks: one an
                # import moved since the resolve is no residue of this plan
                strays = []
                for h in loose["hits"] if loose else ():
                    args = {"rec": h["rec_mbid"], "track": h["track_id"], "variants": h["variants"]}
                    for table in ("media_files", "hqp_library_files"):
                        cur.execute(f"""UPDATE {table} f SET recording_mbid = %(rec)s::uuid
                                          FROM album_variants av JOIN albums al ON al.id = av.album_id AND al.loose
                                         WHERE f.album_variant_id = av.id AND av.id = ANY(%(variants)s::int[])
                                           AND f.track_id = %(track)s::uuid
                                           AND f.recording_mbid IS DISTINCT FROM %(rec)s::uuid""", args)
                        st["loose_files"] += cur.rowcount
                    cur.execute("""SELECT 1 FROM owned_files f
                                     JOIN album_variants av ON av.id = f.album_variant_id
                                     JOIN albums al ON al.id = av.album_id AND al.loose
                                    WHERE av.id = ANY(%(variants)s::int[]) AND f.track_id = %(track)s::uuid
                                      AND f.recording_mbid = %(rec)s::uuid LIMIT 1""", args)
                    if cur.fetchone():
                        strays.append((h["rec_mbid"], h["track_id"]))
                _name_by_content(cur, aid, plan["artist_mbids"], set(plan.get("near") or ()), st)
                st["whole"] = whole_copies.write(cur, stands)[0]
                if bound or strays:
                    # first: a binding its files have moved from is no rival's
                    cur.execute(_PRUNE_STALE_BINDINGS, {"tracks": [t for _rec, t in bound + strays]})
                    st["track_mbids_pruned"] = cur.rowcount
                st["track_mbids"] = _bind(cur, bound)
                st["loose_track_mbids"] = _bind(cur, strays)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    return st


def _track_layer_pick(hits: list, near: frozenset = frozenset()) -> tuple:
    """The track layer's gates over its hits (one per track): the dominant
    artist MBID must carry >=60% of them, and a lone hit counts only when it
    is an EXACT title hit (a lone fuzzy hit proves nothing). An artist only
    `near` in name must be borne out by all the tracks asked for, those that
    found nothing too (_borne_out). Returns (that
    MBID, its hits), or (None, []) when the gates fail."""
    counts: dict = {}
    for h in hits:
        counts[h["artist_mbid"]] = counts.get(h["artist_mbid"], 0) + 1
    dom = max(counts, key=counts.get) if counts else None
    dom_hits = [h for h in hits if h["artist_mbid"] == dom]
    if (dom is not None and len(dom_hits) * 10 >= 6 * len(hits)
            and (len(dom_hits) > 1 or dom_hits[0]["exact"])
            and (dom not in near or _borne_out(len(dom_hits), sum(h["timed"] for h in dom_hits),
                                               sum(map(_fits, dom_hits)), hits[0]["asked"]))):
        return dom, dom_hits
    return None, []


def _loose_residue(cur, artist_id, resolved: dict, mbids: set, lifted: list) -> dict:
    """The artist's loose tracks the plan binds no recording for, matched one
    track at a time (LOOSE-MATCH-1): the track layer's match over the
    residue's files (_LOOSE_MATCH_SQL) and its gates (_track_layer_pick), and
    the dominant MBID one the plan binds the artist to (`mbids`) — loose
    tracks that say the artist is someone his albums say he is not bind
    nothing. `lifted`: the copies the plan lifts. The session's _recs must
    stand. Returns {"artist_mbid", "hits": [{track, recording, exact, the
    residue's copies holding it}]}, or None."""
    if not mbids:
        return None
    cur.execute(_LOOSE_PAIRS_SQL, {"artist": str(artist_id), "lifted": lifted})
    pairs = [(r["variant"], r["track_id"]) for r in cur.fetchall()
             if r["track_id"] not in resolved.get(r["album_id"], {}).get("recs", ())]
    if not pairs:
        return None
    cur.execute("SET pg_trgm.similarity_threshold = %s", (_TRACK_SIM,))
    cur.execute(_LOOSE_MATCH_SQL, {"artist": str(artist_id), "strip": _TRACK_STRIP, "durtol": _TRACK_DURTOL,
                                   "variants": [v for v, _t in pairs], "tracks": [t for _v, t in pairs]})
    dom, hits = _track_layer_pick(cur.fetchall())
    if dom not in mbids:
        return None
    copies: dict = {}
    for variant, track in pairs:
        copies.setdefault(track, []).append(variant)
    return {"artist_mbid": dom, "hits": [{**h, "variants": copies[h["track_id"]]} for h in hits]}


def canonicalize_trackonly(artist_id, name: str) -> dict:
    """Track-centric canon — resolve + materialize for an artist with no
    release: no owned album, or only loose tracks (albums.loose) no pass of
    the cascade verified (canonicalize_pending routes him here). Oracle-
    validated on the legacy set (17/17 correct when assigned, 0 wrong). Its
    gates are _track_layer_pick's. Materializes artist_mbids +
    media_files.recording_mbid + track_mbids for the dominant artist's
    tracks; albums/RG don't apply here."""
    from canon import whole_copies
    cand_mbids, near = _whom(artist_id, name)
    st = {"total": 0, "matched": 0, "artist_mbid": None, "files": 0, "artist_mbids": 0, "again": set()}
    if not cand_mbids:
        return st
    aid = str(artist_id)
    carried: list = []
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                _load_recs(cur, cand_mbids, artist_id)
                cur.execute("SET pg_trgm.similarity_threshold = %s", (_TRACK_SIM,))
                cur.execute(_TRACK_MATCH_SQL,
                            {"artist": aid, "strip": _TRACK_STRIP, "durtol": _TRACK_DURTOL})
                hits = cur.fetchall()
                cur.execute("""
                    SELECT count(DISTINCT ta.track_id) AS n FROM track_artists ta
                    WHERE ta.artist_id = %s::uuid AND ta.role = 'primary'
                """, (aid,))
                st["total"] = cur.fetchone()["n"]
                st["matched"] = len(hits)

                dom, dom_hits = _track_layer_pick(hits, near)
                ok, only_near = dom is not None, dom in near
                if ok and confirm.required():
                    verdict, target = _trackonly_verdict(aid, name, dom, dom_hits)
                    ok = verdict is True
                    if verdict is confirm.WAIT:
                        st["waiting"] = True
                    elif ok:
                        dom = target
                if ok:
                    st["artist_mbid"] = dom
                    # Stamp files FIRST (before any rename/merge): recording_mbid
                    # rides the file row (here or at the HQPlayer), which
                    # survives a track-UUID move.
                    # never a file of a copy the positional pass bound: its
                    # position chose that recording (canon.positional); a file
                    # of a grouped album its group's own (_TRACK_STAMP_SQL), of
                    # a copy that stands whole its edition's (canon.whole_copies)
                    tracks = [h["track_id"] for h in dom_hits]
                    cur.execute("SELECT DISTINCT album_variant_id AS v FROM owned_files "
                                "WHERE track_id = ANY(%s::uuid[])", (tracks,))
                    stands = whole_copies.standing(cur, [r["v"] for r in cur.fetchall()])
                    left = whole_copies.answered(stands)
                    st["again"] = whole_copies.write(cur, stands)[1]
                    for h in dom_hits:
                        for table in ("media_files", "hqp_library_files"):
                            cur.execute(_TRACK_STAMP_SQL[table],
                                        {"rec": h["rec_mbid"], "track": h["track_id"],
                                         "hit_exact": h["exact"], "dom": dom, "whole": left[table],
                                         "strip": _TRACK_STRIP, "durtol": _TRACK_DURTOL})
                            st["files"] += cur.rowcount
                    # this node's bindings the stamps just moved away from
                    # (CANON-CLASSICAL-DESIGN §5.2, as apply_artist prunes)
                    cur.execute(_PRUNE_STALE_BINDINGS, {"tracks": tracks})
                    st["track_mbids_pruned"] = cur.rowcount
                    cur.execute(f"""SELECT DISTINCT f.recording_mbid::text AS rec FROM owned_files f
                                     WHERE f.track_id = ANY(%s::uuid[]) AND f.recording_mbid IS NOT NULL
                                       {_NOT_POSITIONAL.format(f="f")}""", (tracks,))
                    carried = [r["rec"] for r in cur.fetchall()]
                # inside the txn on purpose: commit clears them; a rollback
                # reverts the SET and the temp table along with the work
                cur.execute("RESET pg_trgm.similarity_threshold")
                cur.execute(_RECS_DROP)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    if not st["artist_mbid"]:
        return st

    if only_near:
        # a name near the artist's does not say he is he: no rename onto his
        with transaction() as cur:
            _name_by_content(cur, aid, [dom], {dom}, st)
        _bind_carried(aid, carried)
        return st

    # Identity step. The mbid PK is one-MB-entity-one-artist: if another local row
    # already holds dom (a name-variant of the same entity — "UR" vs "Underground
    # Resistance"), plain INSERT silently no-ops and the artist stays orphaned. So
    # converge onto the MB-canonical name: rename (or merge into the holder, which
    # recanonicalize does when the canonical UUID exists) and re-point the mbid.
    canonical = (confirm.mb_name(st["artist_mbid"]) if confirm.required() else
                 db_query("SELECT name FROM mb_artist WHERE gid = %(g)s",
                          {"g": st["artist_mbid"]})[0]["name"])
    with transaction() as cur:
        _weaken_near(cur, [st["artist_mbid"]], aid)
    db = SessionLocal()
    try:
        canon_id = aid
        if str(artist_uuid(canonical)) != aid:
            canon_id = recanonicalize_artist(db, aid, canonical)
            st["canonical"] = canonical
        db.execute(_sql(
            "INSERT INTO artist_mbids (mbid, artist_id, confidence) "
            "VALUES (:m, :a, 'overlap_verified') "
            "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id" + _HOLDER_NAMES_NO_FILE
            # what a name gave, as apply_artist takes it
            + " OR artist_mbids.confidence IN ('name_exact', 'name_fuzzy')"),
            {"m": st["artist_mbid"], "a": canon_id})
        # verified: a guess of the same pair (the AI canon's, the phantom
        # canon's, the name tier's) is raised, as apply_artist raises it
        db.execute(_sql("UPDATE artist_mbids SET confidence = 'overlap_verified' "
                        "WHERE mbid = :m AND artist_id = :a AND confidence IN ('ai', 'phantom', 'name_exact', 'name_fuzzy')"),
                   {"m": st["artist_mbid"], "a": canon_id})
        db.commit()
    finally:
        db.close()
    _bind_carried(canon_id, carried)
    return st


def _bind_carried(artist_id: str, recordings: list) -> None:
    """The track layer's bindings: of the `recordings` its hits' files carry,
    each to the artist's track that carries it — read off the files, for a
    track's uuid may have moved in the rename or merge, and after the
    artist's link, which says whose a contested one is (_CLAIM_ORDER). Then
    what his other files carry and no track is bound to."""
    with transaction() as cur:
        cur.execute(f"""SELECT DISTINCT f.recording_mbid::text, f.track_id::text FROM owned_files f
                          JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                         WHERE ta.artist_id = %s::uuid AND f.recording_mbid = ANY(%s::uuid[])
                           {_NOT_POSITIONAL.format(f="f")}""", (artist_id, recordings))
        _bind(cur, cur.fetchall())
    bind_owned_recordings(artist_id)


def _trackonly_verdict(artist_id: str, name: str, dom: str, hits: list) -> tuple:
    """The track-only plan re-made on MusicBrainz's answers: the dominant MBID
    is an artist MusicBrainz names `name` by (refuted, and remembered, when it
    does not), and enough of the hits — two, or the one exact hit the plan
    stood on — are its recordings, titled and timed like the owned files.
    Returns (verdict, the MBID to bind: a merged one's target)."""
    if confirm.refuted(artist_id, dom):
        return False, None
    asks = mb_answers.Asks("owned_artist", artist_id, mb_answers.PRIORITY_OWNED)
    a = confirm.artist(dom, asks)
    if a is confirm.WAIT:
        asks.flush()
        return confirm.WAIT, None
    if not a.known or not confirm.name_premise(name, a.data):
        confirm.withdraw(artist_id, dom)
        return False, None
    need = 1 if len(hits) == 1 else 2
    mbids = {dom, a.mbid}
    confirmed = pending = 0
    for h in sorted(hits, key=lambda h: (not h["exact"], h["track_id"])):
        if confirmed + pending >= need:
            break
        rec = confirm.recording(h["rec_mbid"], asks)
        if rec is confirm.WAIT:
            pending += 1
        elif rec.known and confirm.recording_premise(h["track_id"], rec.data, mbids):
            confirmed += 1
    if confirmed >= need:
        return True, a.mbid
    if pending:
        asks.flush()
        return confirm.WAIT, None
    # Recordings MusicBrainz does not bear out void the slice's evidence, not
    # the artist: nothing is bound, and nothing is remembered against it.
    return False, None


def bind_owned_recordings(artist_id: str) -> None:
    """track_mbids from the recordings stamped on an artist's owned files —
    one track per recording, as the table holds it: two tracks that carry
    one recording ("Song", "Song (Remastered)") would have the update reach
    its row twice in one statement, which PostgreSQL refuses. Which of them,
    _CLAIM_ORDER says."""
    db_execute(f"""
        INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version)
        SELECT DISTINCT ON (c.rec) c.rec, c.track, 'overlap_verified'::mb_match_confidence, %(mv)s
          FROM (SELECT rec, track, count(*) OVER (PARTITION BY rec) > 1 AS contested
                  FROM (SELECT DISTINCT f.recording_mbid AS rec, f.track_id AS track FROM owned_files f
                          JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                         WHERE ta.artist_id = %(a)s::uuid AND f.recording_mbid IS NOT NULL) d) c
          JOIN tracks t ON t.id = c.track
          LEFT JOIN mb_recording m ON c.contested AND m.gid = c.rec
         ORDER BY c.rec, {_CLAIM_ORDER}
    """ + _FILES_BINDING_WINS, {"a": artist_id, "mv": MATCHER_VERSION})


def merge_collisions(dry_run: bool = True, waiting: set = None, artist_ids: list = None) -> list:
    """APPLY increment 2 — merge-on-collision. Sautium artists that resolved to the
    SAME MBID are un-merged name-variants (diacritics/typos/articles/sort-order/
    transliteration/homoglyph — content-proven the same artist). For each colliding
    MBID, recanonicalize every involved artist onto the MB-canonical name (merging
    tracks/albums, preserving history) and re-point all their MBIDs to the survivor.
    dry_run=True returns the plan without mutating. Returns
    [{mbid, canonical, artists:[names]}].

    On a node without the dump the merge is re-made on MusicBrainz's answers
    (_confirmed_collision): only the involved artists whose binding holds merge,
    under MusicBrainz's name — a merged MBID's under its target's — the others'
    bindings are withdrawn, and a collision waits while an answer is missing.
    `artist_ids` limits it to the collisions those artists are in."""
    checked = confirm.required()
    db = SessionLocal()
    plan = []
    scope = ("""AND (am.artist_id::text = ANY(:ids) OR EXISTS (
                    SELECT 1 FROM album_artists aa2 WHERE aa2.mbid = am.mbid
                       AND aa2.role = 'primary' AND aa2.artist_id::text = ANY(:ids)))"""
             if artist_ids is not None else "")
    try:
        cols = db.execute(_sql(f"""
            SELECT DISTINCT am.mbid::text AS mbid, {'NULL' if checked else 'mba.name'} AS canonical
            FROM artist_mbids am
            {'' if checked else 'JOIN mb_artist mba ON mba.gid = am.mbid'}
            WHERE EXISTS (SELECT 1 FROM album_artists aa
                WHERE aa.mbid = am.mbid AND aa.role = 'primary'
                  AND aa.artist_id != am.artist_id)
              {scope}
        """), {"ids": [str(a) for a in artist_ids or ()]}).fetchall()
        # One transaction per collision: each is judged on what is committed —
        # its verdicts read, and its withdrawals write, through other
        # connections — before it writes anything itself.
        db.rollback()
        for mbid, canonical in cols:
            inv = db.execute(_sql("""
                SELECT ar.id::text, ar.name FROM artists ar WHERE ar.id IN (
                    SELECT artist_id FROM artist_mbids WHERE mbid = :m
                    UNION
                    SELECT artist_id FROM album_artists WHERE mbid = :m AND role = 'primary'
                )
            """), {"m": mbid}).fetchall()
            if checked:
                # MusicBrainz merged `mbid` into an MBID another local artist
                # holds: that artist is judged with the others, for the
                # merge would take the MBID from it.
                fwd = mb_answers.answer("artist", mbid)
                if fwd is not None and fwd.known and fwd.target != mbid:
                    holder = db.execute(_sql("""
                        SELECT ar.id::text, ar.name FROM artists ar
                          JOIN artist_mbids am ON am.artist_id = ar.id
                         WHERE am.mbid = CAST(:t AS uuid)"""), {"t": fwd.target}).fetchone()
                    if holder and holder[0] not in {r[0] for r in inv}:
                        inv = list(inv) + [tuple(holder)]
                inv, canonical, target = _confirmed_collision(mbid, inv, waiting, dry_run)
                if canonical is None:
                    db.rollback()
                    continue
            else:
                target = mbid
            ids = [r[0] for r in inv]
            plan.append({"mbid": mbid, "canonical": canonical, "artists": [r[1] for r in inv]})
            if dry_run or len(ids) < 2:
                db.rollback()
                continue
            # preserve every involved artist's MBIDs (namesake MBIDs survive
            # the merge), each at its own tier: a move verifies nothing, and
            # until 2026-12-14 (B-433) every one came back 'overlap_verified',
            # an 'ai' or 'phantom' link laundered into a verified one
            keep = dict(db.execute(_sql(
                "SELECT mbid::text, confidence::text FROM artist_mbids WHERE artist_id::text = ANY(:ids)"),
                {"ids": ids}).fetchall())
            # a row a file's identity names stays (CANON-SYNC-1 Q10): the
            # MBIDs go to the canonical row where the merge made one, else to
            # the first row that stayed
            kept_ids = [recanonicalize_artist(db, aid, canonical) for aid in ids]
            canon_id = str(artist_uuid(canonical))
            if canon_id not in kept_ids:
                canon_id = min(kept_ids)
            # MusicBrainz's forward takes the tier of the MBID it replaces
            keep.setdefault(target, keep.get(mbid, "overlap_verified"))
            for m in set(keep) - ({mbid} if target != mbid else set()):
                db.execute(_sql("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                                "VALUES (:m, :a, CAST(:c AS mb_match_confidence)) "
                                "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id"
                                + _HOLDER_NAMES_NO_FILE),
                           {"m": m, "a": canon_id, "c": keep[m]})
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    return plan


def _confirmed_collision(mbid: str, involved: list, waiting: set = None,
                         dry_run: bool = False) -> tuple:
    """(the involved artists whose binding to `mbid` holds on MusicBrainz's
    answers, MusicBrainz's name for the merge, the MBID to keep: a merged one's
    target). The name is None when the collision waits for an answer, or for
    a decision of an involved artist that waits: a merge re-keys the artist,
    and the answers it waits on are keyed by its id. An artist with nothing
    owned to weigh (UNPROVEN) keeps its binding and stays out of the merge."""
    if any(_decisions_wait(aid, waiting) for aid, _ in involved):
        return involved, None, None
    verdicts = {}
    for aid, name in involved:
        asks = mb_answers.Asks("owned_artist", aid, mb_answers.PRIORITY_OWNED)
        verdicts[aid] = confirm.binding(aid, name, mbid, asks, need_content=True)
        asks.flush()
    if any(v is confirm.WAIT for v in verdicts.values()):
        if waiting is not None:
            waiting.update(aid for aid, _ in involved)
        return involved, None, None
    if not dry_run:
        for aid, v in verdicts.items():
            if v is False:
                confirm.withdraw(aid, mbid)
    holders = [(aid, name) for aid, name in involved if verdicts[aid] is True]
    a = mb_answers.answer("artist", mbid)
    target = a.target if a is not None and a.known else None
    if not holders or target is None:
        return holders, None, None
    return holders, confirm.mb_name(target), target


def _decisions_wait(artist_id: str, waiting: set = None) -> bool:
    """A decision of the artist waits for MusicBrainz's answers — in this
    pass, or queued before it. Its identity must not change meanwhile: the
    waiters are keyed by its id, and a renamed or merged artist would never
    be woken by them."""
    return (waiting is not None and artist_id in waiting) or mb_answers.waiting("owned_artist", artist_id)


# Edition-grouping knobs.
_EDITION_MATCH_MIN = 0.5    # min Jaccard for a variant to claim a specific MB release
_EDITION_SAME_MIN = 0.8     # tracklist Jaccard above which two variants are ONE edition (drift)
# Trailing bracketed disc/channel marker — a per-disc rip of one edition ("The
# Fragile (Right)" = disc 2, "(LP03)"). Local to edition-folding: only ever
# compared between two siblings of the same album, so unlike the global
# release_match_key it can safely strip bare "left"/"right".
_CHANNEL_DISC_RE = re.compile(
    r"\s*[\(\[（［]\s*(?:left|right|side\s*[a-d]|disc|disk|cd|lp|диск)\s*\.?\s*\d*\s*[\)\]）］]\s*$",
    re.IGNORECASE)


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if (a and b) else 0.0


def _disc_base(raw_title: str) -> str:
    return _CHANNEL_DISC_RE.sub("", (raw_title or "").strip()).strip().lower()


# A featuring credit inside a track title — "Eyesdown (feat. Andreya Triana)",
# "Eyesdown ft. Andreya Triana" — is the tagger's habit, not the tracklist:
# MB titles the track "Eyesdown" and credits the guest on the artist. The
# edition fingerprint compares titles without it, or two rips of one album
# read as different tracklists (a title Jaccard of 0.47 for Migration).
# One pattern for Python and PostgreSQL (both read the lookbehind).
_FEAT_PATTERN = r"(?<=\S)\s*[\(\[]?\s*(?:feat\.?|ft\.?|featuring)\s+[^\)\]]*[\)\]]?\s*$"
_FEAT_RE = re.compile(_FEAT_PATTERN, re.IGNORECASE)


def _title_key(title: str) -> str:
    """A track title as the edition fingerprint compares it: the featuring
    credit off, then the identity's own typography fold (apostrophes,
    punctuation, case — normalize), so two rips tagged "Let's" and "Let’s"
    read as one tracklist."""
    return normalize(_FEAT_RE.sub("", title or ""))


# A per-disc folder name — "CD2 - Green", "Disc 2", "LP4", "CD-1", "Side B" —
# names the disc where the files' tags do not (a local rip's disc_number
# stays 1 when only the folder says CD3).


def _variant_fingerprints(album_id: str) -> list:
    """Per variant: its recording-MBID set (the name-independent tracklist
    fingerprint, stamped by apply_artist), normalized track-title set (fallback
    when recordings are sparse; featuring credits stripped), its track-id set,
    raw_title and track count."""
    rows = db_query("""
        SELECT av.id AS vid, av.raw_title, av.directory_path,
               array_remove(array_agg(DISTINCT mf.recording_mbid::text), NULL) AS recs,
               array_agg(DISTINCT lower(btrim(t.title))) AS titles,
               array_agg(DISTINCT mf.track_id::text) AS tracks,
               count(DISTINCT mf.track_id) AS ntracks
        FROM album_variants av
        JOIN owned_files mf ON mf.album_variant_id = av.id
        JOIN tracks t ON t.id = mf.track_id
        WHERE av.album_id = %(a)s::uuid
        GROUP BY av.id, av.raw_title, av.directory_path
        ORDER BY av.raw_title, av.directory_path, av.id
    """, {"a": str(album_id)})
    return [{"vid": r["vid"], "raw_title": r["raw_title"] or "",
             "dir_disc": _dir_disc(r["directory_path"]),
             "recs": set(r["recs"] or []),
             "titles": {_title_key(t) for t in (r["titles"] or []) if _title_key(t)},
             "tracks": set(r["tracks"] or []),
             "ntracks": r["ntracks"], "rel": None} for r in rows]


def _prep_releases(rg_mbid: str, cache: dict) -> list:
    """All releases of the RG (bootlegs included — that is how a "Deck Art" /
    "Esper" edition gets its clean MB name), each with its recording-MBID and
    normalized-title sets precomputed for variant matching. Memoized per run."""
    if rg_mbid not in cache:
        rels = mb.fetch_release_tracklists(rg_mbid)
        for rel in rels:
            rel["recset"] = {t["recording_mbid"] for t in rel["tracks"] if t["recording_mbid"]}
            rel["titleset"] = {(t["title"] or "").strip().lower()
                               for t in rel["tracks"] if t["title"]}
        cache[rg_mbid] = rels
    return cache[rg_mbid]


def _well_stamped(v: dict) -> bool:
    """At least half of the variant's tracks carry a recording MBID — enough
    for its recording set to stand for its tracklist."""
    return len(v["recs"]) >= max(1, v["ntracks"] // 2)


def _best_release(v: dict, releases: list) -> tuple:
    """The RG release whose tracklist best matches variant ``v`` — recording-MBID
    Jaccard when the variant is well-canonized, else track-title Jaccard.
    Returns (release | None, score)."""
    use_recs = _well_stamped(v)
    best, bscore = None, 0.0
    for rel in releases:
        score = _jaccard(v["recs"], rel["recset"]) if use_recs \
            else _jaccard(v["titles"], rel["titleset"])
        if score > bscore:
            best, bscore = rel, score
    return best, bscore


def _cluster_rg(album_id: str) -> str:
    """The release-group MBID of any owned sibling edition of this album (its
    cluster), so a scattered NULL-rg edition can attach to the group MB rejected
    on name/status grounds: the primary's first, for siblings of one name can
    hold two groups. None when no sibling carries an RG. A group the AI canon
    gave is its judgment of that sibling alone: never one to attach to (the
    attach is the cascade's own, 'overlap_verified')."""
    ids = release_group_cluster(album_id)
    rows = db_query("""
        SELECT musicbrainz_id::text AS mb FROM albums
        WHERE id = ANY(%(i)s::uuid[]) AND musicbrainz_id IS NOT NULL
          AND mb_match_confidence IS DISTINCT FROM 'ai'
        ORDER BY array_position(%(i)s::uuid[], id) LIMIT 1
    """, {"i": ids}) if ids else []
    return rows[0]["mb"] if rows else None


def _row_fingerprint(variants: list) -> dict:
    """An album row's content as one fingerprint over all its variants."""
    tracks = set().union(*[v["tracks"] for v in variants])
    return {"raws": {v["raw_title"].strip().lower() for v in variants if v["raw_title"].strip()},
            "bases": {_disc_base(v["raw_title"]) for v in variants},
            "marked": any(_CHANNEL_DISC_RE.search(v["raw_title"]) for v in variants),
            "dir_discs": {v["dir_disc"] for v in variants},
            "recs": set().union(*[v["recs"] for v in variants]),
            "titles": set().union(*[v["titles"] for v in variants]),
            "tracks": tracks, "ntracks": len(tracks)}


def _rows_one_edition(a: dict, b: dict) -> bool:
    """Two album rows hold ONE edition: the same track identities; one scan
    tag on every variant of both, corroborated by content (a folder
    mis-tagged with another album's name shares its tag and nothing else)
    or by per-disc folders holding different discs (a box ripped as
    CD1/CD2/CD3 under one tag); a tracklist past the drift threshold
    (recordings only where both rows are well stamped — MB binds one
    tracklist to other recordings on another release); or one disc marker
    apart in the tag (a per-disc split)."""
    same_tracks = bool(a["tracks"]) and a["tracks"] == b["tracks"]
    title_jac = _jaccard(a["titles"], b["titles"])
    one_tag = len(a["raws"]) == 1 and a["raws"] == b["raws"]
    disc_folders = (None not in a["dir_discs"] | b["dir_discs"]
                    and a["dir_discs"].isdisjoint(b["dir_discs"])
                    and not (a["tracks"] & b["tracks"]))
    same_raw = one_tag and (same_tracks or title_jac >= _EDITION_MATCH_MIN or disc_folders)
    well = _well_stamped(a) and _well_stamped(b)
    jac = _jaccard(a["recs"], b["recs"]) if well else title_jac
    disc = (len(a["bases"] | b["bases"]) == 1 and (a["marked"] or b["marked"]))
    return same_raw or same_tracks or jac >= _EDITION_SAME_MIN or disc


def _another_version(titles: list, rg: str) -> bool:
    """Whether a title names a version of the album no release of the group is
    ("Tidewater (Live)" beside "Tidewater"): another record, no edition."""
    return db_query_one(f"""
        SELECT coalesce(bit_or({versions.album_claims('v.title')}), 0) & ~coalesce((
                   SELECT bit_or({versions.release_says()} | {versions.says("concat_ws(' ', md.name)")}) FROM mb_release_group g
                     JOIN mb_release rl ON rl.release_group = g.id LEFT JOIN mb_medium md ON md.release = rl.id
                    WHERE g.gid = %(rg)s::uuid), 0) <> 0 AS x
          FROM unnest(CAST(%(titles)s AS text[])) AS v(title)""", {"rg": rg, "titles": titles})["x"]


def _attach_to_group(db, album_id: str, dry_run: bool, st: dict, rel_cache: dict, waiting: set = None) -> None:
    """An owned album no tier gave a group takes the one an album beside it
    holds (_cluster_rg): where half of its songs are the group's, or its tag
    says which edition of it it is (canon.card_names.is_of_the_group). A title
    alone proves nothing, for two records have one; nor is it an edition where
    it names a version the group has none of (_another_version), or another of
    the artist's groups, which has more of its songs. On a node
    without the dump the group is re-made on MusicBrainz's answers
    (_confirmed_group); one waiting for an answer leaves the album as it is
    and its artist in `waiting`."""
    from canon import card_names
    from canon.positional import OWED
    rg = _cluster_rg(album_id)
    group = db.execute(_sql("SELECT name FROM mb_release_group WHERE gid = :g"), {"g": rg}).scalar() if rg else None
    artist = db.execute(_sql("""SELECT artist_id::text FROM album_artists
                                 WHERE album_id = :a AND role = 'primary' ORDER BY artist_id LIMIT 1"""),
                        {"a": album_id}).scalar()
    variants = _variant_fingerprints(album_id)
    if not group or artist is None or not variants or _another_version([v["raw_title"] for v in variants], rg):
        return
    if confirm.required():
        asks = mb_answers.Asks("owned_artist", artist, mb_answers.PRIORITY_OWNED)
        if not _confirmed_group(album_id, rg, artist, variants, rel_cache, asks):
            _album_waits(asks, artist, waiting, st)
            return
    elif not card_names.is_of_the_group(db, album_id, rg):
        st["anomalies"] += 1
        logger.info("album %s is not taken for an edition of %r: neither its songs nor its tag %r say it is",
                    album_id, group, variants[0]["raw_title"])
        return
    st["attached"] += 1
    if dry_run:
        logger.info("[dry] %s -> an edition of %r", album_id, group)
        return
    db.execute(_sql("UPDATE albums SET musicbrainz_id = :rg, mb_match_confidence = 'overlap_verified' "
                    "WHERE id = :a AND musicbrainz_id IS NULL"), {"rg": rg, "a": album_id})
    # their settle, which reads the group: the pass's debt (canon.positional.owed)
    db.execute(_sql("UPDATE album_variants SET positional_asked = :owed WHERE album_id = :a"),
               {"owed": OWED, "a": album_id})


def _album_waits(asks, artist_id: str, waiting: set, st: dict) -> None:
    """An album whose premise is not confirmed: asked for when answers are
    missing (its artist then waits), counted when MusicBrainz refuted it."""
    if asks.waiting:
        asks.flush()
        if waiting is not None:
            waiting.add(artist_id)
    else:
        st["unconfirmed"] = st.get("unconfirmed", 0) + 1


def _confirmed_group(album_id: str, rg: str, artist_id: str, variants: list,
                     rel_cache: dict, asks) -> object:
    """(the group's MBID, its title) as MusicBrainz answers them, when the
    album is MusicBrainz's release of that group: the release that covered it
    (or, without one on record, the slice's best match among the group's
    releases) is filed under the group — or under the group a merge made of it —
    credited to the album's artist, and the album's tracks match its tracklist
    (canon.confirm.release_premise). "The album's artist" is only a binding
    MusicBrainz's answers confirm (canon.confirm.binding): the slice's own
    binding is what is being checked — for a collaboration its split
    recorded (_split_collab), whose row holds no MBID of its own, each
    member's binding, weighed for the member's row. False when MusicBrainz's
    answers say otherwise, WAIT while they are missing — all of them asked
    in one round."""
    # (the row a binding is weighed for, its name, the MBID)
    binds = [(r["a"], r["name"], r["m"]) for r in db_query("""
        SELECT DISTINCT x.a::text AS a, ar.name, x.m::text AS m FROM (
            SELECT %(ar)s::uuid AS a, mbid AS m FROM album_artists
             WHERE album_id = %(al)s::uuid AND role = 'primary' AND mbid IS NOT NULL
            UNION SELECT artist_id, mbid FROM artist_mbids WHERE artist_id = %(ar)s::uuid
            UNION SELECT am.member_artist_id, m.mbid FROM artist_members am
                    JOIN artist_mbids m ON m.artist_id = am.member_artist_id
                   WHERE am.compound_artist_id = %(ar)s::uuid) x
          JOIN artists ar ON ar.id = x.a""", {"al": album_id, "ar": artist_id})]
    if not binds or not variants:
        return False
    verdicts = {}
    for a, name, m in binds:
        # A settled verdict is the row's for the whole pass; a waiting one
        # is asked again so each album's asks name what it waits on.
        key = ("binding", a, m)
        verdict = rel_cache.get(key, confirm.WAIT)
        if verdict is confirm.WAIT:
            verdict = confirm.binding(a, name, m, asks)
            if verdict is not confirm.WAIT:
                rel_cache[key] = verdict
        # an MBID two rows weigh is bound if either binds it, waits while one may
        held = verdicts.get(m)
        if held is not True and (held is not confirm.WAIT or verdict is True):
            verdicts[m] = verdict
    row = db_query("""SELECT release_mbid::text AS r FROM album_variants
                       WHERE album_id = %(a)s::uuid AND release_mbid IS NOT NULL
                       ORDER BY id LIMIT 1""", {"a": album_id})
    rel_mbid = row[0]["r"] if row else None
    if rel_mbid is None:
        whole = {"recs": set().union(*[v["recs"] for v in variants]),
                 "titles": set().union(*[v["titles"] for v in variants]),
                 "ntracks": sum(v["ntracks"] for v in variants)}
        best, score = _best_release(whole, _prep_releases(rg, rel_cache))
        rel_mbid = best["release_mbid"] if best and score >= _EDITION_MATCH_MIN else None
    rel = confirm.release(rel_mbid, asks) if rel_mbid else False
    if rel is confirm.WAIT or any(v is confirm.WAIT for v in verdicts.values()):
        return confirm.WAIT
    bound = [m for m, v in verdicts.items() if v is True]
    if rel is False or not bound:
        return False
    group = rel.data.get("group") if rel.known else None
    if not group:
        return False
    same = confirm.same("release_group", rg, group["mbid"], asks)
    if same is confirm.WAIT:
        return confirm.WAIT
    if not same or not confirm.release_premise(album_id, artist_id, bound, rel.data):
        return False
    return group["mbid"], group["title"]


def _bare_beside_a_group(artist_ids: list) -> list:
    """The owned albums without a group beside an edition of theirs that has
    one (_cluster_rg's own reading), among the albums of these artists and of
    those they share an album with: each as the artists it is so under."""
    rows = db_query("""
        SELECT aa.artist_id::text AS artist, a.id::text AS id, a.title, a.musicbrainz_id::text AS mbid, a.loose,
               a.mb_match_confidence IS NOT DISTINCT FROM 'ai' AS ai
          FROM albums a
          JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary'
         WHERE EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id)
           AND aa.artist_id IN (
               SELECT beside.artist_id FROM album_artists mine
                 JOIN album_variants held ON held.album_id = mine.album_id
                 JOIN album_artists beside ON beside.album_id = mine.album_id AND beside.role = 'primary'
                 JOIN album_artists ba ON ba.artist_id = beside.artist_id AND ba.role = 'primary'
                 JOIN albums b ON b.id = ba.album_id AND b.musicbrainz_id IS NULL AND NOT b.loose
                WHERE mine.artist_id = ANY(%(ids)s::uuid[]) AND mine.role = 'primary'
                  AND EXISTS (SELECT 1 FROM album_variants v JOIN owned_files f ON f.album_variant_id = v.id
                               WHERE v.album_id = b.id))""", {"ids": artist_ids})
    by_artist: dict = {}
    for r in rows:
        by_artist.setdefault(r["artist"], []).append(r)
    judged = {r["id"] for r in rows if r["ai"]}     # no group to attach to (_cluster_rg)
    out: dict = {}
    for artist, albums in by_artist.items():
        for edition in edition_clusters([{**a, "arts": [artist]} for a in albums]):
            if any(a["mbid"] and a["id"] not in judged for a in edition):
                for a in edition:
                    if not a["mbid"] and not a["loose"]:
                        out.setdefault(a["id"], set()).add(artist)
    return list(out.values())


def apply_editions(dry_run: bool = True, artist_ids: list = None, waiting: set = None,
                   take_arriving: bool = True, attach: bool = True) -> dict:
    """APPLY increment 2b — what the artists' owned albums are called, and
    which copies are one (canon.card_names): an album with no group beside an
    edition of it first takes the group (_attach_to_group; not without
    `attach`: a canon pass's batches, whose _positional_layer gives it one).
    One album is one transaction there, one artist here, so a pathological one
    cannot abort the batch. artist_ids scopes to those primary artists; None =
    whole library. dry_run logs the plan without mutating.
    Then each group those albums hold — on a node without the dump, as
    MusicBrainz confirms it — keeps one row of this node's own beside its
    editions (discography.fold_group_rows, `folded`). `failed` names the
    albums whose editions raised, `regrouped` the artists an album of whose
    left its group."""
    from canon import card_names
    st = {"albums": 0, "editions_split": 0, "attached": 0, "anomalies": 0, "merged": 0, "folded": 0, "failed": []}
    ids = None if artist_ids is None else sorted({str(a) for a in artist_ids})
    if ids == []:
        return st
    db = SessionLocal()
    try:
        if attach:
            bare = db.execute(_sql("""
                SELECT DISTINCT a.id::text AS id FROM albums a
                  JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary'
                 WHERE a.musicbrainz_id IS NULL AND NOT a.loose
                   AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id)
                   AND (CAST(:ids AS uuid[]) IS NULL OR aa.artist_id = ANY(CAST(:ids AS uuid[])))
                 ORDER BY 1"""), {"ids": ids}).scalars().all()
            if not take_arriving:
                arriving = arriving_albums(bare)
                bare = [a for a in bare if a not in arriving]
            rel_cache: dict = {}
            for album_id in bare:
                try:
                    _attach_to_group(db, album_id, dry_run, st, rel_cache, waiting)
                    db.commit() if not dry_run else db.rollback()
                except Exception as e:
                    db.rollback()
                    st["anomalies"] += 1
                    st["failed"].append(album_id)
                    logger.error("apply_editions failed for album %s: %s", album_id, e)
        named = card_names.run(ids, waiting, take_arriving, dry_run=dry_run)
        groups = named.pop("groups")
        for k, v in named.items():
            st[k] = st[k] + v if k in st else v
        st["anomalies"] += len(named["failed"])
        if not dry_run and groups:
            # One release group, one row: the group's other rows of this
            # node's own fold into the album these artists hold of it, under
            # whatever key each was minted (B-519)
            try:
                st["folded"] = fold_group_rows(db, groups)["pairs"]
                db.commit()
            except Exception as e:
                db.rollback()
                st["anomalies"] += 1
                logger.error("apply_editions: the groups' rows failed to fold: %s", e, exc_info=True)
    finally:
        db.close()
    return st


# The residue rule's own version, in every abstention's digest: a change to
# the fit, the tiers, the margin or what covers a position asks every album
# it abstained on again. Bump it with any such change (2: another artist's
# position covered by its own credit, CANON-COVER-1; 3: a version named on one
# side alone another recording, CANON-MEND-3).
RESIDUE_RULE_VERSION = 3
_RESIDUE_NAME_MIN = 0.55       # the named tier: a group whose name is like the album's title
_RESIDUE_COMP_NAME = 0.70      # … a compilation needs a stronger name and to be mostly the album
                               # (two comps by one artist share songs: 10 of "20 Golden Hits"
                               # are "The Best Of", and only the name tells them apart)
_RESIDUE_CONTENT_SHARE = 0.8   # the content tier (no group named like the album): a studio group
_RESIDUE_CONTENT_THIN = 6      # the album mostly is and mostly covers; under six positions only
_RESIDUE_CONTENT_THIN_NAME = 0.40   # with some of the name ('Ride (Remixes)' is no 'New Noise')
# The margin (CANON-BIND-2-PROPOSAL §4): on the positions where the pick and
# a rival carrying other recordings differ, the rival covers none the pick
# does not, and where both cover one the pick is closer by a second a
# position on average and by half its difference — MusicBrainz keeps many
# lengths to the whole second, so a lead within that is no evidence.
_RESIDUE_MARGIN_MS = 1000
_RESIDUE_MARGIN_RATIO = 0.5


def _residue_group(row: dict) -> dict:
    g = dict(row)
    g["best"] = {t: (d, r) for t, r, d in zip(row["tracks"], row["recs"], row["ds"])}
    g["pairs"] = frozenset((t, r) for t, r in zip(row["tracks"], row["recs"]))
    g["by_credit"] = frozenset(t for t, c in zip(row["tracks"], row["by_credit"]) if c)
    return g


def _residue_whole(g: dict, total: int) -> bool:
    return g["carried"] == total and g["rel_total"] == total


def _residue_named(g: dict) -> bool:
    if g["namesim"] < _RESIDUE_NAME_MIN:
        return False
    return not g["is_comp"] or (g["cov"] >= 0.5 * g["rel_total"] and g["namesim"] >= _RESIDUE_COMP_NAME)


def _residue_content(g: dict, total: int) -> bool:
    return (not g["is_comp"] and g["cov"] >= _RESIDUE_CONTENT_SHARE * total
            and g["cov"] >= 0.5 * g["rel_total"]
            and (g["cov"] >= _RESIDUE_CONTENT_THIN or g["namesim"] >= _RESIDUE_CONTENT_THIN_NAME))


def _residue_content_key(g: dict):
    return (-g["cov"], g["dsum"], -g["namesim"], -g["n_off"], g["rg"])


def _residue_near(best: dict, rival: dict) -> bool:
    """The pick is not clearly ahead of `rival` (the margin above)."""
    bt, rt = best["best"], rival["best"]
    differ = [t for t in bt.keys() | rt.keys() if (bt.get(t) or (0, None))[1] != (rt.get(t) or (0, None))[1]]
    if any(t not in bt for t in differ):
        return True
    both = [t for t in differ if t in rt]
    if not both:
        return False
    theirs, ours = sum(rt[t][0] for t in both), sum(bt[t][0] for t in both)
    return theirs - ours < _RESIDUE_MARGIN_MS * len(both) or ours > _RESIDUE_MARGIN_RATIO * theirs


def decide_residue(groups: list, total: int, titled: bool, band: bool) -> dict:
    """The residue's rule for one album (CANON-BIND-2-PROPOSAL §3): its
    candidate groups (_RESIDUE_GROUPS_SQL), its positions, whether a group
    named like it carries any of them, whether any release carries half of
    them within the band. {"reason": None, "pick", "rivals", "tier"} to bind,
    else the reason it abstains, with the group it would have taken and the
    one it could not tell apart from it.

    A group named like the album binds first (the most alike, then the most
    covered, the closest by length, the closest in size, studio, the more
    official releases, the MBID); a compilation only when it carries the album
    whole. Without one, a studio group the album mostly is and mostly covers
    binds by its content alone — unless a group named like the album carries
    some of it, which the residue then leaves to a later tier. Either binds
    only clearly ahead of every rival carrying other recordings
    (_residue_near): a group carrying the pick's own recordings is a
    duplicate, never a rival, and of the duplicates that pass the tier's own
    gate the one with more official releases, then the closest in size,
    studio, the MBID."""
    named = [g for g in groups if _residue_named(g)]
    if named:
        tier = "named"
        ranked = sorted(named, key=lambda g: (-g["namesim"], -g["cov"], g["dsum"], abs(g["rel_total"] - total),
                                              g["is_comp"], -g["n_off"], g["rg"]))
        best = ranked[0]
        if best["is_comp"] and not _residue_whole(best, total):
            return {"reason": "comp_partial", "pick": best, "rival": None}
        names = {g["rg"] for g in named}
        pool = ranked + sorted((g for g in groups if g["rg"] not in names and _residue_content(g, total)),
                               key=_residue_content_key)
    else:
        tier = "content"
        cands = [g for g in groups if not g["is_comp"] or g["cov"] >= 0.5 * g["rel_total"]]
        if titled:
            return {"reason": "titled_group" if cands else "no_fit", "pick": None, "rival": None}
        if not cands:
            return {"reason": "no_fit" if band else "no_candidate", "pick": None, "rival": None}
        ranked = pool = sorted(cands, key=_residue_content_key)
        best = ranked[0]
        if not _residue_content(best, total):
            return {"reason": "weak_content", "pick": best, "rival": None}
    rivals = [g for g in pool if g is not best and not g["pairs"] <= best["pairs"]]
    for rival in rivals:
        if _residue_near(best, rival):
            return {"reason": "near_tie", "pick": best, "rival": rival}
    dups = [g for g in ranked if g["pairs"] == best["pairs"] and g["namesim"] == best["namesim"]
            and (not g["is_comp"] or _residue_whole(g, total))
            and (tier == "named" or _residue_content(g, total))]
    pick = min(dups, key=lambda g: (-g["n_off"], abs(g["rel_total"] - total), g["is_comp"], g["rg"]))
    return {"reason": None, "pick": pick, "rival": None, "rivals": rivals, "tier": tier}


# The albums the residue asks: owned, no group or the AI canon's (`ai`: a
# judgment its sure verdict replaces), under an artist with an MBID,
# not waiting for MusicBrainz's answers, whose inputs changed since it last
# abstained (album_residue_asked) — the rule's version, MusicBrainz's data
# here, the album's title, its primary artists and their MBIDs, its files'
# tracks, titles and lengths and each track's primary artists with their
# MBIDs (an artist of another's position bound later may cover it). One row
# per primary artist. `{scope}`: none, or the artists and albums a wake names.
_RESIDUE_TODO_SQL = f"""
WITH res AS (
    SELECT DISTINCT a.id AS album_id, a.title, a.mb_match_confidence IS NOT DISTINCT FROM 'ai' AS ai
      FROM albums a
      JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary'
     WHERE (a.musicbrainz_id IS NULL OR a.mb_match_confidence = 'ai') AND NOT a.loose
       AND EXISTS (SELECT 1 FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
                    WHERE av.album_id = a.id)
       AND EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = aa.artist_id
                                                   AND am.mbid <> ALL(%(special)s::uuid[]))
       AND NOT {mb_answers.WAITING_SQL.format(subject='album_residue', key='a.id::text')}
       {{scope}}),
dg AS (
    SELECT res.album_id, res.title, res.ai,
           encode(sha256(convert_to(concat_ws('|', %(rule)s::text, %(mark)s::text, res.title,
               (SELECT string_agg(aa.artist_id::text || ':' || coalesce(m.mbids, ''), ','
                                  ORDER BY aa.artist_id)
                  FROM album_artists aa
                  LEFT JOIN LATERAL (SELECT string_agg(am.mbid::text, ',' ORDER BY am.mbid) AS mbids
                                       FROM artist_mbids am WHERE am.artist_id = aa.artist_id) m ON TRUE
                 WHERE aa.album_id = res.album_id AND aa.role = 'primary'),
               (SELECT string_agg(f.track_id::text || ':' || t.title || ':'
                                  || coalesce(f.duration_seconds::text, '') || ':' || coalesce(p.artists, ''), ','
                                  ORDER BY f.track_id, f.duration_seconds)
                  FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
                  JOIN tracks t ON t.id = f.track_id
                  LEFT JOIN LATERAL (
                      SELECT string_agg(ta.artist_id::text || '=' || coalesce(
                                 (SELECT string_agg(am.mbid::text, ' ' ORDER BY am.mbid)
                                    FROM artist_mbids am WHERE am.artist_id = ta.artist_id), ''),
                                 ' ' ORDER BY ta.artist_id) AS artists
                        FROM track_artists ta WHERE ta.track_id = f.track_id AND ta.role = 'primary') p ON TRUE
                 WHERE av.album_id = res.album_id)), 'UTF8')), 'hex') AS digest
      FROM res)
SELECT dg.album_id::text AS album_id, dg.title, dg.ai, dg.digest, aa.artist_id::text AS artist_id,
       ar.name AS artist
  FROM dg
  JOIN album_artists aa ON aa.album_id = dg.album_id AND aa.role = 'primary'
  JOIN artists ar ON ar.id = aa.artist_id
  LEFT JOIN album_residue_asked w ON w.album_id = dg.album_id
 WHERE w.digest IS DISTINCT FROM dg.digest
   AND EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = aa.artist_id
                                               AND am.mbid <> ALL(%(special)s::uuid[]))
 ORDER BY ar.name, aa.artist_id, dg.title"""
_RESIDUE_SCOPE = "AND (aa.artist_id = ANY(%(artists)s::uuid[]) OR a.id = ANY(%(albums)s::uuid[]))"

# An album of two primary artists is asked under each: what one bound, the
# other's abstention leaves alone.
_RESIDUE_ABSTAIN_SQL = """
    INSERT INTO album_residue_asked (album_id, digest, reason, best_group, rival_group)
    SELECT %(album)s, %(digest)s, %(reason)s, %(best)s, %(rival)s
     WHERE EXISTS (SELECT 1 FROM albums WHERE id = %(album)s
                    AND (musicbrainz_id IS NULL OR mb_match_confidence = 'ai'))
    ON CONFLICT (album_id) DO UPDATE SET digest = EXCLUDED.digest, reason = EXCLUDED.reason,
        best_group = EXCLUDED.best_group, rival_group = EXCLUDED.rival_group, asked_at = now()"""


def _ids_to_artists(copies: list) -> int:
    from canon.occurrence import ids_follow_artists
    with SessionLocal() as db:
        rekeyed, _due = ids_follow_artists(db, copies)
        db.commit()
    return rekeyed


def distill_album_residue(dry_run: bool = True, take_arriving: bool = True,
                          artist_ids=None, album_ids=None) -> dict:
    """The residue tier (CANON-BIND-2): an owned album no other tier gave a
    release group, under an artist with an MBID of his own (none of MusicBrainz's
    special-purpose artists': their recordings are strangers' music), bound by its positions'
    lengths to a group of the artist's recordings (_RESIDUE_GROUPS_SQL,
    decide_residue) — a full album ripped against a deluxe or several-disc
    release, a fragment, a vinyl rip of a reworded title. It binds only what
    the rule is sure of: an album it abstains on keeps the reason and what it
    was asked with (album_residue_asked, the list the AI canon's album tier
    reads: `abstained_albums`, those without a group written now, wake it —
    canon.ai_album.wake) and is asked again only when that changes. It never
    replaces a group an album holds but the AI canon's, which its sure verdict
    replaces and its abstention leaves (the AI's bind keeps the album's row:
    an unchanged album costs nothing). On a node without the dump the pick is re-made on MusicBrainz's
    answers first (_residue_confirmed); one waiting for them is skipped until
    they wake it (mb_answers subject 'album_residue').

    `artist_ids`/`album_ids` scope it to those artists' albums and those
    albums (a wake); none, the whole residue. Without `take_arriving` an album
    still arriving by its own files' words is left to a later pass, as in the
    cascade. `dry_run` decides and writes nothing."""
    scoped = artist_ids is not None or album_ids is not None
    mark = db_query_one(mb.MB_DATA_MARK_SQL)["v"]
    todo = db_query(_RESIDUE_TODO_SQL.format(scope=_RESIDUE_SCOPE if scoped else ""),
                    {"rule": RESIDUE_RULE_VERSION, "mark": mark, "special": list(SPECIAL_PURPOSE_ARTISTS),
                     "artists": [str(a) for a in artist_ids or ()],
                     "albums": [str(a) for a in album_ids or ()]})
    if todo and not take_arriving:
        arriving = arriving_albums({r["album_id"] for r in todo})
        todo = [r for r in todo if r["album_id"] not in arriving]
    by_artist: dict = {}
    for r in todo:
        by_artist.setdefault((r["artist_id"], r["artist"]), []).append(r)
    st = {"artists": 0, "asked": len({r["album_id"] for r in todo}), "bound": 0, "waiting": 0,
          "failed": 0, "folded": 0, "abstained": Counter(), "examples": [], "abstained_albums": []}
    checked = confirm.required()
    cache: dict = {}
    if not dry_run:
        # the list holds only albums still without a group or with the AI's
        db_execute("DELETE FROM album_residue_asked w USING albums a "
                   "WHERE a.id = w.album_id AND a.musicbrainz_id IS NOT NULL "
                   "AND a.mb_match_confidence IS DISTINCT FROM 'ai'")
    for (aid, name), albums in by_artist.items():
        try:
            _residue_artist(aid, name, albums, dry_run, checked, cache, st)
        except Exception:
            st["failed"] += 1
            logger.error("album residue: the pass over %s failed — asked again next pass", name,
                         exc_info=True)
    if st["bound"] and not dry_run:
        # An album has its group's name and genres in the pass that gave it the
        # group; a phantom of the group minted under another key folds into it
        # (B-519), and it goes into the row that has its artist's id. The rest
        # of what its recordings say is his next pass's, which it left him due
        try:
            bound = [r["id"] for r in db_query("""
                SELECT DISTINCT aa.artist_id::text AS id FROM albums a
                  JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary'
                 WHERE a.id = ANY(%(ids)s::uuid[]) AND a.musicbrainz_id IS NOT NULL
                   AND a.mb_match_confidence IS DISTINCT FROM 'ai'""", {"ids": sorted({r["album_id"] for r in todo})})]
            copies = [r["id"] for r in db_query("SELECT id FROM album_variants WHERE album_id = ANY(%(ids)s::uuid[])",
                                                {"ids": sorted({r["album_id"] for r in todo})})]
            named = apply_editions(dry_run=False, artist_ids=bound, take_arriving=take_arriving, attach=False)
            st["folded"], st["failed"] = named["folded"], st["failed"] + named["anomalies"]
            st["rekeyed"] = _ids_to_artists(copies)
            materialize_artists_genres(bound)
        except Exception:
            st["failed"] += 1
            logger.error("album residue: the bound albums' names or genres failed", exc_info=True)
    if not dry_run:
        # behind the last tier that can find a file to be an MBID's
        try:
            st["silent_mbids"] = drop_silent_mbids(artist_ids if scoped else None, take_arriving)
        except Exception:
            st["failed"] += 1
            logger.error("canon: the MBIDs nothing says were not looked for", exc_info=True)
    st["abstained"] = dict(st["abstained"])
    logger.info("distill_album_residue: %s",
                {k: v for k, v in st.items() if k not in ("examples", "abstained_albums")})
    return st


def residue_tables(cur, aid: str, mbids: list, albums: list) -> tuple:
    """The rule's view of one artist's albums (`albums`: album_id, title), in
    the cursor's transaction: the session's tables (_recs, _rtitle, _rowned,
    _rrows — left for the caller to read and drop with residue_drop) and
    ({album: [candidate group]}, {album: its facts}) — what decide_residue
    weighs, and the candidates the AI canon's album tier is shown and held
    to (canon.ai_album)."""
    residue_drop(cur)
    _load_recs(cur, mbids, aid, [a["album_id"] for a in albums])
    cur.execute("ANALYZE _recs")
    cur.execute("CREATE TEMP TABLE _rtitle (album_id text PRIMARY KEY, atitle text, abase text)")
    psycopg2.extras.execute_values(cur, "INSERT INTO _rtitle VALUES %s",
                                   [(a["album_id"], a["title"] or "", base_title(a["title"] or ""))
                                    for a in albums])
    cur.execute(f"UPDATE _rtitle SET atitle = {_norm('atitle')}, "
                f"abase = coalesce(nullif({_norm('abase')}, ''), {_norm('atitle')})")
    cur.execute("SET LOCAL pg_trgm.similarity_threshold = %s", (_RG_SIM,))
    cur.execute(_RESIDUE_ROWS_SQL, {"albums": [a["album_id"] for a in albums], "artist": aid})
    cur.execute(_RESIDUE_GROUPS_SQL)
    groups: dict = {}
    for r in cur.fetchall():
        groups.setdefault(r["album_id"], []).append(_residue_group(r))
    cur.execute(_RESIDUE_ALBUMS_SQL, {"nmin": _RESIDUE_NAME_MIN})
    return groups, {r["album_id"]: r for r in cur.fetchall()}


def residue_drop(cur) -> None:
    cur.execute(_RECS_DROP)
    cur.execute(_RESIDUE_DROP)


def _residue_artist(aid: str, name: str, albums: list, dry_run: bool, checked: bool,
                    cache: dict, st: dict) -> None:
    mbids = [r["mbid"] for r in db_query(
        "SELECT mbid::text AS mbid FROM artist_mbids WHERE artist_id = %(a)s::uuid "
        "AND mbid <> ALL(%(special)s::uuid[]) ORDER BY mbid",
        {"a": aid, "special": list(SPECIAL_PURPOSE_ARTISTS)})]
    st["artists"] += 1
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                groups, facts = residue_tables(cur, aid, mbids, albums)
                for a in albums:
                    cur.execute("SAVEPOINT residue_album")
                    try:
                        _residue_album(cur, a, facts, groups, aid, name, mbids, dry_run, checked, cache, st)
                    except Exception:
                        cur.execute("ROLLBACK TO SAVEPOINT residue_album")
                        st["failed"] += 1
                        logger.error("album residue: %s — %r failed — asked again next pass", name,
                                     a["title"], exc_info=True)
                residue_drop(cur)
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True


def _residue_album(cur, a: dict, facts: dict, groups: dict, aid: str, name: str, mbids: list,
                   dry_run: bool, checked: bool, cache: dict, st: dict) -> None:
    from canon.card_names import of_another_name
    album = a["album_id"]
    f = facts.get(album) or {"total": 0, "titled": False, "band": False}
    d = decide_residue(groups.get(album, []), f["total"], f["titled"], f["band"])
    if d["reason"] is None and of_another_name({album: (d["pick"]["rg"], {})}):
        # (an album it bound has no digest here, so one the cards' names take
        # that group from is asked again: the rule's version stands)
        d = {"reason": "weak_content", "pick": d["pick"], "rival": None}
    release = d["pick"]["rel"] if d["pick"] else None
    if d["reason"] is None and checked:
        asks = mb_answers.Asks("album_residue", album, mb_answers.PRIORITY_OWNED)
        release = _residue_confirmed(a, aid, name, mbids, d, f["total"], f["others"] or {}, asks, cache)
        if release is confirm.WAIT:
            if not dry_run:
                asks.flush()
            st["waiting"] += 1
            return
        if not release:
            d = {"reason": "unconfirmed", "pick": d["pick"], "rival": None}
    if d["reason"] is not None:
        cur.execute(_RESIDUE_ABSTAIN_SQL, {
            "album": album, "digest": a["digest"], "reason": d["reason"],
            "best": d["pick"]["rg"] if d["pick"] else None,
            "rival": d["rival"]["rg"] if d["rival"] else None})
        if cur.rowcount:
            st["abstained"][d["reason"]] += 1
            if not a["ai"]:
                st["abstained_albums"].append(album)
        return
    pick = d["pick"]
    cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' "
                "WHERE id = %s AND (musicbrainz_id IS NULL OR mb_match_confidence = 'ai')", (pick["rg"], album))
    if not cur.rowcount:
        return
    if len(mbids) == 1:
        cur.execute("UPDATE album_artists SET mbid = %s WHERE album_id = %s AND artist_id = %s "
                    "AND role = 'primary' AND mbid IS NULL", (mbids[0], album, aid))
    if checked:
        # the release that covered it, as MusicBrainz names it now: the
        # evidence the editions re-check (apply_artist)
        cur.execute("UPDATE album_variants SET release_mbid = %s "
                    "WHERE album_id = %s AND release_mbid IS NULL", (release, album))
    cur.execute("DELETE FROM album_residue_asked WHERE album_id = %s", (album,))
    # the group's name comes behind the last artist (distill_album_residue): due
    # again, or an album that failed there kept its tag's name until he had
    # news of his own
    cur.execute("UPDATE artists SET last_mb_sync = NULL WHERE id = %s", (aid,))
    st["bound"] += 1
    if len(st["examples"]) < 80:
        st["examples"].append("%s — %r -> %r (%s, sim=%.2f cov=%d/%d rel=%d)" % (
            name, a["title"], pick["rg_name"], d["tier"], pick["namesim"], pick["cov"],
            f["total"], pick["rel_total"]))


# The pick's tracks as MusicBrainz answered them, against the album's files:
# each position the slice covered, the answered tracks of its recording
# (`tracks`, `lens`, `titles` — a track's title and its recording's, each a
# row), the closest whose title is the file's (or close and its numbers
# agree) and whose length fits.
_RESIDUE_ANSWER_FIT_SQL = f"""
WITH o AS (
    SELECT t.id::text AS track_id, {_norm('t.title')} AS ntitle, title_numbers(t.title) AS nums,
           round(f.duration_seconds * 1000)::int AS dms
      FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
      JOIN tracks t ON t.id = f.track_id
     WHERE av.album_id = %(album)s::uuid AND f.duration_seconds IS NOT NULL),
a AS (
    SELECT v.track_id, v.len, {_norm('v.title')} AS nt, title_numbers(v.title) AS nums
      FROM unnest(CAST(%(tracks)s AS text[]), CAST(%(lens)s AS int[]), CAST(%(titles)s AS text[]))
           AS v(track_id, len, title))
SELECT o.track_id, min(abs(a.len - o.dms)) AS d
  FROM o JOIN a ON a.track_id = o.track_id
 WHERE a.len IS NOT NULL AND abs(a.len - o.dms) <= greatest({_RESIDUE_FIT_MS}, {_RESIDUE_FIT_SHARE} * o.dms)
   AND (a.nt = o.ntitle OR (similarity(a.nt, o.ntitle) >= %(sim)s AND NOT title_numbers_disagree(a.nums, o.nums)))
 GROUP BY o.track_id"""

_RESIDUE_ANSWER_NAMESIM_SQL = """
    SELECT GREATEST(similarity({g}, {t}), similarity({g}, coalesce(nullif({b}, ''), {t}))) AS s"""


def _residue_confirmed(album: dict, artist_id: str, name: str, mbids: list, d: dict, total: int,
                       others: dict, asks, cache: dict) -> object:
    """On a node without the dump: the residue's pick re-made on MusicBrainz's
    answers (residue_answered), the tier's name gate held on MusicBrainz's
    group title, its content check on MusicBrainz's tracklist, and the
    margin the node's: the answered lengths must still leave the pick
    clearly ahead of every rival the node's rows hold. The release's MBID
    as MusicBrainz answered it (a merge's target) when they bear it out;
    WAIT while an answer is missing; False when they refute it."""
    answered = residue_answered(album, artist_id, name, mbids, d["pick"], others, asks, cache)
    if answered is confirm.WAIT or not answered:
        return answered
    if d["tier"] == "named" and not _residue_named(answered):
        return False
    if d["tier"] == "content" and not _residue_content(answered, total):
        return False
    return False if any(_residue_near(answered, rival) for rival in d["rivals"]) else answered["rel_mbid"]


def residue_answered(album: dict, artist_id: str, name: str, mbids: list, pick: dict,
                     others: dict, asks, cache: dict) -> object:
    """One candidate group of the residue's rule (`pick`, as
    _RESIDUE_GROUPS_SQL found it on the node's rows) re-made on
    MusicBrainz's answers. The artist is MusicBrainz's (canon.confirm.binding);
    the picked release is MusicBrainz's, of the album types, no bootleg or
    pseudo-release, filed under the picked group (or the group a merge made
    of it), a compilation as the slice said and of the slice's size; every
    position the slice covered is a track of its recording (or the recording
    a merge made of it) whose title is the file's and whose length fits — a
    track with no length fits nothing — and a position the node's rows
    covered by another artist's credit (`by_credit`; `others`, its artists'
    MBIDs) a track MusicBrainz credits to that artist. The candidate as
    answered — the group's name against the album's title on MusicBrainz's
    title (`namesim`), the release's size (`rel_total`), each position's
    difference (`best`), the release's MBID as MusicBrainz names it now
    (`rel_mbid`) and its answer (`answer`) — when they bear it out; WAIT
    while an answer is missing; False when they refute it. The rule's tier
    gates and margin are the caller's (_residue_confirmed); the AI canon's
    album tier shows its candidates and guards its pick by it
    (canon.ai_album)."""
    verdicts = {}
    for m in mbids:
        key = ("binding", artist_id, m)
        verdict = cache.get(key, confirm.WAIT)
        if verdict is confirm.WAIT:
            verdict = confirm.binding(artist_id, name, m, asks)
            if verdict is not confirm.WAIT:
                cache[key] = verdict
        verdicts[m] = verdict
    rel = confirm.release(pick["rel"], asks)
    if rel is confirm.WAIT or any(v is confirm.WAIT for v in verdicts.values()):
        return confirm.WAIT
    if not rel.known or not any(v is True for v in verdicts.values()):
        return False
    data, group = rel.data, rel.data.get("group")
    if data.get("status") in ("Bootleg", "Pseudo-Release") or not group \
            or group.get("primary_type") not in ("Album", "EP", "Single", None):
        return False
    same = confirm.same("release_group", pick["rg"], group["mbid"], asks)
    if same is confirm.WAIT:
        return confirm.WAIT
    tracks = data.get("tracks") or []
    is_comp = bool(set(group.get("secondary_types") or ()) & confirm._COMPILATION_TYPES)
    if not same or is_comp != pick["is_comp"] or len(tracks) != pick["rel_total"]:
        return False
    rows = []
    for track, (_d, rec) in pick["best"].items():
        theirs = [t for t in tracks if t["recording"] == rec]
        if not theirs:
            a = asks.need("recording", rec)
            if a is None:
                return confirm.WAIT
            theirs = [t for t in tracks if a.known and t["recording"] == a.target]
        if track in pick["by_credit"]:
            theirs = [t for t in theirs if confirm.credited(t["credit"], others[track])]
        for t in theirs:
            rows += [(track, t["length_ms"], title) for title in {t["title"], t.get("recording_title")} if title]
    title = album["title"] or ""
    g, t, b = (_norm(f"CAST(%({p})s AS text)") for p in ("g", "t", "base"))
    namesim = db_query_one(_RESIDUE_ANSWER_NAMESIM_SQL.format(g=g, t=t, b=b),
                           {"g": group.get("title") or "", "t": title, "base": base_title(title)})["s"] or 0
    fits = {r["track_id"]: r["d"] for r in db_query(_RESIDUE_ANSWER_FIT_SQL, {
        "album": album["album_id"], "tracks": [r[0] for r in rows], "lens": [r[1] for r in rows],
        "titles": [r[2] for r in rows], "sim": _RG_SIM})}
    if set(fits) != set(pick["best"]):
        return False
    return dict(pick, namesim=namesim, rel_total=len(tracks), rel_mbid=rel.mbid, answer=data,
                best={track: (fits[track], rec) for track, (_d, rec) in pick["best"].items()})


def rename_to_canonical(artist_ids: list = None, dry_run: bool = False,
                        waiting: set = None) -> dict:
    """Rename every single-MBID artist to its MB-canonical name (`mb_artist.name`).

    This is what makes MB convergence hold across nodes. `apply_artist` assigns the
    MBID but keeps the SCANNED name; `merge_collisions` renames only when two local
    variants collide on one MBID. So a node that scanned just "Beach Boys" keeps it
    while a node that also had "The Beach Boys" (collision → merge) ends up canonical
    — same MBID, different name, hence a different artist (and track) UUID. Pinning
    the name to the MBID's canonical form makes it a pure function of the MBID, so any
    two nodes that resolve the same artist converge regardless of source-tag spelling.

    Multi-MBID artists (namesakes conflated under one name) are skipped — there's no
    single canonical name; merge_collisions / manual review own those. recanonicalize_
    artist recomputes the artist + its track/album UUIDs and merges if the canonical
    name already exists (history preserved). Idempotent: a name already equal to its
    canonical form is not in the worklist. Pass artist_ids to scope (post-canon batch),
    or None to sweep the whole library (one-shot retrofit of pre-existing matches).
    """
    db = SessionLocal()
    out = {"renamed": 0, "plan": []}
    scope, params = "", {}
    if artist_ids is not None:
        if not artist_ids:
            return out
        scope = "AND a.id::text = ANY(:ids)"
        params["ids"] = list(artist_ids)
    checked = confirm.required()
    try:
        # A node without the dump renames to MusicBrainz's answer, not to the
        # slice's row: every single-MBID artist in scope is a candidate, its
        # name compared once the answer is here (_confirmed_renames).
        rows = db.execute(_sql(f"""
            SELECT a.id::text, a.name, {'NULL' if checked else 'mba.name'} AS canonical,
                   am.mbid::text
            FROM artists a
            JOIN artist_mbids am ON am.artist_id = a.id
            {'' if checked else 'JOIN mb_artist mba ON mba.gid = am.mbid'}
            WHERE {'TRUE' if checked else 'a.name <> mba.name'}
              AND am.confidence NOT IN ('name_exact', 'name_fuzzy')   -- name-only evidence never renames
              AND (SELECT count(*) FROM artist_mbids x WHERE x.artist_id = a.id) = 1
              {scope}
        """), params).fetchall()
        if checked:
            rows = _confirmed_renames(rows, waiting, dry_run)
        for aid, cur, canonical, _mbid in rows:
            # One id already: nothing converges. What the two differ by is capitals,
            # write_mb_capitals' to write, or punctuation, which stays the tag's.
            if artist_uuid(cur) == artist_uuid(canonical):
                continue
            out["plan"].append({"from": cur, "to": canonical})
            if not dry_run:
                # recanonicalize DELETEs the source row, and artist_mbids is ON
                # DELETE CASCADE — carry the rows to the canonical id (the same
                # dance merge_collisions does). Without this the rename orphans
                # the artist from its own MBID, and since recanonicalize stamps
                # last_mb_sync, later canon runs skip it as "done" forever.
                kept = db.execute(_sql(
                    "SELECT mbid::text, confidence::text FROM artist_mbids "
                    "WHERE artist_id::text = :a"), {"a": aid}).fetchall()
                canon_id = recanonicalize_artist(db, aid, canonical)
                for m, conf in kept:
                    # CAST(:c AS ...), not :c::... — SQLAlchemy's bind regex
                    # rejects a parameter immediately followed by '::'
                    db.execute(_sql(
                        "INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                        "VALUES (:m, :a, CAST(:c AS mb_match_confidence)) "
                        "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id"),
                        {"m": m, "a": canon_id, "c": conf})
                out["renamed"] += 1
        db.commit() if not dry_run else db.rollback()
    finally:
        db.close()
    return out


# MusicBrainz's own name of each artist: the dump's rows, or, on a node fed by
# slices, what MusicBrainz answered of the MBID (a merged one's target) — never a
# slice's row, a peer's word for him. Various Artists is asked by no node.
_MB_ARTIST_NAMES = {
    False: "SELECT gid AS mbid, name FROM mb_artist",
    True: """SELECT w.mbid, x.name FROM mbws_answers w JOIN mbws_artists x ON x.mbid = w.target
              WHERE w.kind = 'artist'
             UNION ALL SELECT %(va)s::uuid, %(va_name)s::text""",
}


def write_mb_capitals(artist_ids: list = None) -> int:
    """The artists bound to an MBID whose name differs from MusicBrainz's in
    capitals alone, written as MusicBrainz writes them (ARTIST-CASE-1) — the
    one place that writes them: the id folds the case, so no rename moves such
    a row, and every mint leaves the row it finds as it is. Any other
    difference is none of its business, and an artist nobody bound keeps his
    tag's form.

    A row of several MBIDs keeps a name one of them has. None of theirs his, it
    takes the first by its code points where every one is his but for capitals,
    the same on every node and in every order; where one is another name
    altogether, or not known here yet, the row may hold two people ("Nova", bound
    to a band NOVA and to Nova Reed), and nothing is written.

    One statement finds the rows, so the whole node is read at every pass's end
    (canonicalize_pending) and a name written is found no more; `artist_ids`:
    those a layer has just bound. A row that another transaction holds (a scan's
    or an import's, of a new track of his) is left to the next pass: waiting for
    it here, with the rest locked, is what a deadlock is made of."""
    scope = "WHERE am.artist_id = ANY(%(ids)s::uuid[])" if artist_ids is not None else ""
    with transaction() as cur:
        cur.execute(f"""
            WITH due AS (
                SELECT a.id, a.name AS was, min(m.name COLLATE "C") AS name
                  FROM artist_mbids am JOIN artists a ON a.id = am.artist_id
                  LEFT JOIN ({_MB_ARTIST_NAMES[confirm.required()]}) m ON m.mbid = am.mbid
                 {scope}
                 GROUP BY a.id
                -- folded as the id is (str.lower), whatever the database's locale,
                -- whose own lower() may read a Turkish İ as an I, another id
                HAVING bool_and(coalesce(lower(m.name COLLATE "pg_unicode_fast")
                                         = lower(a.name COLLATE "pg_unicode_fast"), FALSE))
                   AND NOT bool_or(m.name = a.name))
            SELECT a.id::text, due.was, due.name FROM due JOIN artists a ON a.id = due.id AND a.name = due.was
             ORDER BY a.id FOR UPDATE OF a SKIP LOCKED""",
            {"ids": artist_ids, "va": _VA_GID, "va_name": _VA_NAME})
        rows = cur.fetchall()
        if not rows:
            return 0
        psycopg2.extras.execute_values(cur, """
            UPDATE artists a SET name = v.name, name_latin = v.latin, alias_read_rev = NULL
              FROM (VALUES %s) AS v(id, name, latin) WHERE a.id = v.id::uuid""",
            [(aid, name, latinize(name)) for aid, _was, name in rows])
        # what the AI canon and the owner said of a name, kept by its letters
        for memo, key in (("ai_artist_verdicts", ""), ("ai_artist_abstentions", ""),
                          ("ai_artist_refusals", "AND x.mbid = t.mbid")):
            psycopg2.extras.execute_values(cur, f"""
                UPDATE {memo} t SET name = v.name FROM (VALUES %s) AS v(was, name)
                 WHERE t.name = v.was AND NOT EXISTS (SELECT 1 FROM {memo} x WHERE x.name = v.name {key})""",
                [(was, name) for _aid, was, name in rows])
    logger.info("canon: %d artists' names written with MusicBrainz's capitals", len(rows))
    return len(rows)


def _confirmed_renames(rows: list, waiting: set = None, dry_run: bool = False) -> list:
    """The rename worklist re-made on MusicBrainz's answers: an artist is
    renamed only when its binding holds (canon.confirm.binding — the name and
    the owned content, which must be there to weigh), to MusicBrainz's current
    name; a merged MBID's binding follows its target. A refuted binding is
    withdrawn; an artist whose answers are not here yet waits, and one with
    another decision waiting keeps its name until that decision is made."""
    out = []
    for aid, cur, _slice_name, mbid in rows:
        if _decisions_wait(aid, waiting):
            continue
        asks = mb_answers.Asks("owned_artist", aid, mb_answers.PRIORITY_OWNED)
        verdict = confirm.binding(aid, cur, mbid, asks, need_content=True)
        if verdict is confirm.WAIT:
            asks.flush()
            if waiting is not None:
                waiting.add(aid)
            continue
        if verdict is confirm.UNPROVEN:
            continue
        if not verdict:
            if not dry_run:
                confirm.withdraw(aid, mbid)
            continue
        a = mb_answers.answer("artist", mbid)
        if a.target != mbid and not dry_run:
            _follow_merged(aid, mbid, a.target)
        canonical = confirm.mb_name(a.target)
        if canonical and canonical != cur:
            out.append((aid, cur, canonical, a.target))
    return out


def _follow_merged(artist_id: str, mbid: str, target: str) -> None:
    """MusicBrainz merged `mbid` into `target`: the local binding follows the
    target, unless another local artist holds it already (then the two are a
    collision for merge_collisions to judge)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE artist_mbids SET mbid = %(t)s::uuid
                        WHERE artist_id = %(a)s::uuid AND mbid = %(m)s::uuid
                          AND NOT EXISTS (SELECT 1 FROM artist_mbids x WHERE x.mbid = %(t)s::uuid)""",
                    {"a": artist_id, "m": mbid, "t": target})
        cur.execute("""UPDATE album_artists SET mbid = %(t)s::uuid
                        WHERE artist_id = %(a)s::uuid AND mbid = %(m)s::uuid""",
                    {"a": artist_id, "m": mbid, "t": target})


# The separators a compound's parts are read by, in the credit and the name paths
_COLLAB_SEP = r' & | and | with | / |,|;'
# The joining words in any case: a tag title-cases MusicBrainz's " with " and
# " and " ("Jeff Golub With Brian Auger"), and until 2026-12-20 such a name
# was read whole while its lowercase spelling read as its first part
# (CANON-WITH-1, B-516)
_COLLAB_RE = re.compile(_COLLAB_SEP, re.IGNORECASE)


def _cut(name: str) -> tuple:
    """A compound's parts as (start, end) spans of `name`, cut at its
    separators (_COLLAB_RE) and stripped, and every run of two or more of
    them short of the whole that crosses no `;` (a classical performer list's
    own separator, which no band name carries) → its text."""
    bounds = [0] + [x for m in _COLLAB_RE.finditer(name) for x in m.span()] + [len(name)]
    spans = []
    for a, b in zip(bounds[::2], bounds[1::2]):
        piece = name[a:b]
        if piece.strip():
            a += len(piece) - len(piece.lstrip())
            spans.append((a, a + len(piece.strip())))
    n = len(spans)
    runs = {(i, j): name[spans[i][0]:spans[j - 1][1]]
            for i in range(n) for j in range(i + 2, n + 1) if j - i < n}
    return spans, {k: v for k, v in runs.items() if ";" not in v}


def compound_runs(name: str) -> set:
    """The runs of `name`'s parts compound_parts asks MusicBrainz of."""
    return set(_cut(name)[1].values())


def compound_parts(name: str, registered: dict = None) -> list:
    """A compound name's parts [(part, gids)]: cut at its separators
    (_COLLAB_RE), where a run of two or more parts that MusicBrainz
    registers whole is one part, with the MBIDs it is registered under —
    compared as the whole is (match.registered_whole: by name, its joining
    word spelt "&", "and" or "+" in any case, accents and punctuation aside,
    never an alias) — and any other part's gids None. From the head, the
    longest such run; the whole name is never one, for a whole is its
    callers' own rule (match_whole_gids, asked first). "Flowers And Sea Creatures & Da" is the band "Flowers and Sea
    Creatures" and "Da", never "Flowers", though "Flowers", "Sea Creatures"
    and "Da" are artists too (CANON-WITH-2, 2026-12-21: the parts were cut at
    every separator at once, the lowercase ones before 2026-12-20 too).
    `registered`: registered_whole's answer for these runs among others'
    (a caller cutting many names asks once), else asked here."""
    return [(p, gids) for _at, p, gids in compound_parts_at(name, registered)]


def compound_parts_at(name: str, registered: dict = None) -> list:
    """compound_parts with each part's place among the separators' cut
    (_cut): [((i, j), part, gids)], the part being cut pieces i..j-1."""
    spans, runs = _cut(name)
    if registered is None:
        registered = registered_whole(set(runs.values())) if runs else {}
    parts, i = [], 0
    while i < len(spans):
        j = next((j for j in range(len(spans), i + 1, -1) if runs.get((i, j)) in registered), None)
        if j is None:
            parts.append(((i, i + 1), name[spans[i][0]:spans[i][1]], None))
            i += 1
        else:
            parts.append(((i, j), runs[(i, j)], registered[runs[(i, j)]]))
            i = j
    return parts


def _collab_members(artist_id, name: str, plan: dict) -> list:
    """The MB-deterministic 'split this collaboration' signal, or [].

    MB models a collaboration as an `artist_credit` of N entities (Bei Bei [&]
    Shawn Lee), NOT a single artist — while a real band (Simon & Garfunkel) IS a
    single `mb_artist`. So: if the artist's matched recordings predominantly carry
    a multi-artist credit AND no single `mb_artist` bears this name (not a band),
    the credit's ordered members [(name, mbid)] are returned for splitting. This is
    the deterministic, content-verified replacement for the removed Last.fm Pass 2.
    """
    # a real band with this name → keep whole (its recordings may still carry a
    # 2-artist "member & member" credit on some releases; the band wins). Separator-
    # spelling aware: 'Jon & Vangelis' is the registered group 'Jon and Vangelis',
    # not a collaboration to split (see canon.match.match_whole_gids).
    if match_whole_gids(name):
        return []

    # Content path: the matched recordings' dominant credit (strongest evidence —
    # proven by the artist's own audio, immune to name-order differences). Only
    # recordings whose own credit names an MBID the plan voted for testify: a
    # pick reached through a candidate's TRACK whose recording another credit
    # names (CANON-COST-2 D1, D2 — a composer's track, the performers' recording)
    # says who performed, not who this artist is.
    # A multi-artist credit testifies only when it names every part of the
    # compound that is an MB artist (by its name, as credited, or an alias,
    # accents and punctuation aside):
    # "Hans Zimmer and Lisa Gerrard" is not "Lisa Gerrard & Klaus Badelt",
    # however many of Gladiator's recordings that pair carries — the credit
    # most often met would drop Hans Zimmer (CANON-SYNC-1 Q7). The credit
    # count ties on the credit's id, so two nodes pick the same one. A run
    # of parts MusicBrainz registers whole is one part, named as the whole is
    # (by name, its joining word's spellings, never an alias).
    recs = [r for alb in plan["albums"] for r in alb["recordings"].values()]
    parts = compound_parts(name)
    forms = [(i, v, whole is None) for i, (p, whole) in enumerate(parts)
             for v in (_own_spellings(p) if whole is None else name_spellings(p))]
    credits = db_query("""
        WITH c AS (
            SELECT rec.artist_credit AS cid, ac.artist_count AS n, count(*) AS k
            FROM mb_recording rec JOIN mb_artist_credit ac ON ac.id = rec.artist_credit
            WHERE rec.gid = ANY(%(recs)s::uuid[])
              AND EXISTS (SELECT 1 FROM mb_artist_credit_name acn JOIN mb_artist a ON a.id = acn.artist
                           WHERE acn.artist_credit = rec.artist_credit AND a.gid = ANY(%(voted)s::uuid[]))
            GROUP BY rec.artist_credit, ac.artist_count),
        f AS (
            SELECT f.i, f_unaccent(f.p) AS p, f.alias
              FROM unnest(%(idx)s::int[], %(forms)s::text[], %(alias)s::bool[]) f(i, p, alias)),
        known AS (
            SELECT DISTINCT f.i FROM f
             WHERE EXISTS (SELECT 1 FROM mb_artist a WHERE f_unaccent(a.name) = f.p)
                OR (f.alias AND EXISTS (SELECT 1 FROM mb_artist_alias al WHERE f_unaccent(al.name) = f.p)))
        SELECT c.cid, c.n,
               NOT EXISTS (
                   SELECT 1 FROM known
                    WHERE NOT EXISTS (
                        SELECT 1 FROM f JOIN mb_artist_credit_name acn ON acn.artist_credit = c.cid
                          JOIN mb_artist a ON a.id = acn.artist
                         WHERE f.i = known.i
                           AND (f_unaccent(acn.name) = f.p OR f_unaccent(a.name) = f.p
                                OR (f.alias AND EXISTS (SELECT 1 FROM mb_artist_alias al
                                                         WHERE al.artist = a.id AND f_unaccent(al.name) = f.p))))) AS names_parts
        FROM c ORDER BY c.k DESC, c.cid
    """, {"recs": recs, "voted": plan["artist_mbids"], "idx": [i for i, _v, _a in forms],
          "forms": [v for _i, v, _a in forms], "alias": [a for _i, _v, a in forms]}) if recs else []
    if credits:
        if credits[0]["n"] < 2:
            return []   # content spoke and said single-artist credit → not a collab
        top = next((c for c in credits if c["n"] >= 2 and c["names_parts"]), None)
        if top:
            if confirm.required():
                tracks = {r: t for alb in plan["albums"] for t, r in alb["recordings"].items()}
                return _confirmed_credit_members(artist_id, name, top["cid"], tracks)
            return [(m["name"], m["mbid"]) for m in db_query("""
                SELECT mba.name AS name, mba.gid::text AS mbid
                FROM mb_artist_credit_name acn JOIN mb_artist mba ON mba.id = acn.artist
                WHERE acn.artist_credit = %(c)s ORDER BY acn.position
            """, {"c": top["cid"]})]
        # no credit of its recordings is this compound: the name decides

    # Name fallback — no recordings matched that testify (tracks not in MB / on
    # unmatched compilations), so the credit can't testify: the name's parts.
    members = name_parts(name, parts)
    if not members:
        return []
    if confirm.required():
        return _confirmed_name_members(artist_id, members)
    # the one artist a part names, as MusicBrainz names him (the content path
    # does): his MBID stays on that row, never moves to the tag's spelling
    named = {r["gid"]: r["name"] for r in db_query(
        "SELECT gid::text AS gid, name FROM mb_artist WHERE gid = ANY(%(g)s::uuid[])",
        {"g": [gids[0] for _p, gids in members if len(gids) == 1]})}
    return [(named[gids[0]], gids[0]) if len(gids) == 1 else (p, None) for p, gids in members]


def name_parts(name: str, parts: list = None) -> list:
    """A compound's parts by the name alone, each with the MB artists that
    bear it [(part, gids)], or [] — deterministic name evidence: the whole is
    NOT an mb_artist (a caller that reads no recording asks match_whole_gids
    first) AND every part (compound_parts) IS one: a run MusicBrainz
    registers whole, or a part's name or alias (canon.match.part_mbids:
    accents and punctuation aside where none is spelt so). Source order =
    credit order (position 0 = primary). A part whose name is ambiguous
    (several MB namesakes) still splits, its MBID left to content evidence.
    `; ` is MusicBrainz's own separator of a classical release's performer
    list, and no band name carries one (CANON-CLASSICAL-DESIGN §4.1, D3).
    The collaboration split's name path and the file identity's reading of an
    unbound file's artist (canon.occurrence) are this one rule."""
    if parts is None:
        parts = compound_parts(name)
    if len(parts) < 2:
        return []
    # "Kaji, Meiko" is a REORDERED person ("Meiko Kaji"), not a collaboration —
    # a comma-only 2-part name whose swap is an MB artist OR ALIAS must not be
    # split (梶芽衣子 carries "Meiko Kaji" only as an alias, not the name).
    if (len(parts) == 2 and "," in name
            and not re.search(r" & | and | with | / |;", name, re.IGNORECASE)
            and part_mbids(f"{parts[1][0]} {parts[0][0]}")):
        return []
    members = []
    for p, whole in parts:
        gids = whole or part_mbids(p)
        if not gids:
            return []   # any unknown part → don't split on name evidence
        members.append((p, gids))
    if respelt_whole(name, members) and not all(whole or _exact_mbids(p) for p, whole in parts):
        return []
    return members


def _confirmed_credit_members(artist_id, name: str, credit_id: int, tracks: dict) -> list:
    """The content path re-made on MusicBrainz's answers: the recordings that
    carry the slice's dominant credit, asked one by one (up to the three the
    gate needs), must be MusicBrainz's recordings of the owned tracks; the
    members are then MusicBrainz's own credit — no split when that credit is
    one artist, nor when it is not the owned compound `name` (a credit the
    slice hung on the owned titles says nothing about who this artist is).
    WAIT while a recording is not answered."""
    rows = db_query("""
        SELECT rec.gid::text AS rec FROM mb_recording rec
         WHERE rec.gid = ANY(%(r)s::uuid[]) AND rec.artist_credit = %(c)s
         ORDER BY rec.gid LIMIT 3""", {"r": list(tracks), "c": credit_id})
    asks = mb_answers.Asks("owned_artist", str(artist_id), mb_answers.PRIORITY_OWNED)
    members = None
    for r in rows:
        rec = confirm.recording(r["rec"], asks)
        if rec is confirm.WAIT or not rec.known:
            continue
        credit = rec.data["credit"]
        if not confirm.recording_premise(tracks[r["rec"]], rec.data, [c["artist"] for c in credit]):
            continue
        if len(credit) < 2 or not confirm.credit_premise(name, credit):
            return []
        mine = [(c["name"], c["artist"]) for c in credit]
        if members is not None and [m for _, m in mine] != [m for _, m in members]:
            return []
        members = mine
    if asks.waiting:
        asks.flush()
        return confirm.WAIT
    return members or []


# A part with more namesakes than this is not told apart on a node without
# the dump: no split, rather than that many questions for a name.
_NAMESAKES_ASKED = 5


def _confirmed_name_members(artist_id, members: list) -> list:
    """The name path re-made on MusicBrainz's answers: each part is exactly
    one artist MusicBrainz names by that part, the member under his own name — its namesakes in the slice
    asked, a part MusicBrainz leaves ambiguous splits nothing (on a node
    without the dump an unconfirmed part would skip every check below) — and
    no two parts are members of one group (nor one a member of another): a
    band's members are its lineup, not a collaboration. That the whole is no
    MusicBrainz artist stays the slice's word: an MBID proves presence, never
    absence."""
    asks = mb_answers.Asks("owned_artist", str(artist_id), mb_answers.PRIORITY_OWNED)
    found = []
    for part, gids in members:
        if len(gids) > _NAMESAKES_ASKED:
            return []
        named = {}
        for gid in gids:
            a = confirm.artist(gid, asks)
            if a is not confirm.WAIT and a.known and confirm.part_premise(part, a.data):
                named[a.mbid] = a.data
        found.append((part, named))
    if asks.waiting:
        asks.flush()
        return confirm.WAIT
    if any(len(named) != 1 for _, named in found):
        return []
    groups: dict = {}
    for _part, named in found:
        (mbid, data), = named.items()
        groups[mbid] = ({g for m, g in data["members"] if m == mbid}
                        | ({mbid} if any(g == mbid for _, g in data["members"]) else set()))
    if len(groups) < len(found):
        return []   # two parts are one artist
    seen: set = set()
    for gid, in_groups in groups.items():
        if in_groups & seen or in_groups & set(groups) - {gid}:
            return []
        seen |= in_groups
    return [(data["name"], mbid) for _part, named in found for mbid, data in named.items()]


def _split_collab(artist_id, name: str, members: list, plan: dict) -> dict:
    """Split a collaboration into its MB credit members (primary = position 0),
    each stamped with its own MBID. Reuses the deterministic compound-split
    primitive (members recorded in artist_members; a row a file's identity
    names keeps its tracks and albums, CANON-SYNC-1 Q10). A member one of the
    plan's recordings is credited to is heard, 'overlap_verified'; one his
    name alone gave (the name path) is 'name_exact', the name tier's word, and
    takes no MBID from a row that names files: promote_name_anchors raises it
    when his files' recordings bear it out (L6). Returns `plan` as
    the row's albums are applied by: the groups it verified and its files'
    recordings, no artist MBID — those are the members'."""
    heard = {r["m"] for r in db_query("""
        SELECT DISTINCT a.gid::text AS m
          FROM mb_recording rec
          JOIN mb_artist_credit_name acn ON acn.artist_credit = rec.artist_credit
          JOIN mb_artist a ON a.id = acn.artist
         WHERE rec.gid = ANY(%(recs)s::uuid[]) AND a.gid = ANY(%(m)s::uuid[])""",
        {"recs": [r for alb in plan["albums"] for r in alb["recordings"].values()],
         "m": [m for _n, m in members if m]})}
    db = SessionLocal()
    try:
        parts = [m[0] for m in members]
        # 'verified_collab', NOT 'verified_split': the latter marks legacy Pass-1/2
        # splits and is what unsplit_pass2_compounds targets — MB-evidence splits
        # must be distinguishable so a future --unsplit can't destroy them.
        normalize_compound_artist(db, artist_id, name, parts, status='verified_collab')
        # The compound is now just a split marker; its single-member MBID (assigned
        # by an earlier apply_artist) must move OFF it onto the real member — hence
        # DELETE first, then DO UPDATE to re-point any MBID already held elsewhere.
        db.execute(_sql("DELETE FROM artist_mbids WHERE artist_id::text = :c"),
                   {"c": str(artist_id)})
        for mname, mmbid in members:
            if not mmbid:   # name-fallback member with ambiguous MB namesakes
                continue
            by_sound = str(mmbid) in heard
            db.execute(_sql("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                            "VALUES (:m, :a, CAST(:tier AS mb_match_confidence)) "
                            "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id"
                            + ("" if by_sound else _HOLDER_NAMES_NO_FILE)),
                       {"m": mmbid, "a": str(artist_uuid(mname)),
                        "tier": "overlap_verified" if by_sound else "name_exact"})
        db.commit()
    finally:
        db.close()
    # The loose residue binds under the MBID of the member its recordings
    # name: on a node fed by slices MusicBrainz is asked by that member's
    # name, never the row's, which no member's strings bear out (the answer
    # would refute the pair for good)
    member = {str(m): n for n, m in members if m}
    loose = plan.get("loose")
    return {**plan, "artist_mbids": [],
            "albums": [{**a, "artist_mbid": None} for a in plan["albums"]],
            "lifts": [{**c, "artist_mbid": None} for c in plan["lifts"]],
            "loose": ({**loose, "name": member[str(loose["artist_mbid"])]}
                      if loose and str(loose["artist_mbid"]) in member else None)}


def split_collaborations(dry_run: bool = False) -> dict:
    """One-shot retrofit: split every owned collaboration into its MB credit members.

    canonicalize_pending does this inline for freshly-scanned artists; this sweeps
    PRE-EXISTING data (already past their last_mb_sync watermark) without disturbing
    the rename/merge machinery. Scoped to compound-named owned artists (the only
    split candidates) so it resolves a few hundred, not the whole library. Returns
    the plan either way (dry_run shows it without mutating).
    """
    if not mb.LOCAL_DUMP:
        return {"skipped": "no local MB dump", "split": 0, "plan": []}
    owned = db_query("""
        SELECT DISTINCT a.id::text AS id, a.name FROM artists a
        WHERE (a.name ~ ' & ' OR a.name ~ ', ' OR a.name ~* ' and '
               OR a.name ~* ' with ' OR a.name ~ ' / ' OR a.name ~ '; ')
          AND EXISTS (SELECT 1 FROM track_artists ta
                JOIN owned_files mf ON mf.track_id = ta.track_id
                WHERE ta.artist_id = a.id AND ta.role = 'primary')
    """)
    out = {"candidates": len(owned), "split": 0, "errors": 0, "plan": []}
    for r in owned:
        try:
            plan = resolve_artist(r["id"], r["name"])
            members = _collab_members(r["id"], r["name"], plan)
            if not members:
                continue
            out["plan"].append({"from": r["name"], "to": [m[0] for m in members]})
            if not dry_run:
                apply_artist(r["id"], r["name"], _split_collab(r["id"], r["name"], members, plan))
                out["split"] += 1
        except Exception as e:
            out["errors"] += 1
            logger.error("split failed for %r: %s", r["name"], e)
    return out


_VA_GID = "89ad4ac3-39f7-470e-963a-56509c546377"   # MB's special-purpose Various Artists
# Its name is MusicBrainz's constant, never a slice's row: the entity is
# special-purpose, and its name has not changed since MusicBrainz began.
_VA_NAME = "Various Artists"
_VA_NAMES = ["various artists", "various", "va", "various artist"]


def _canonicalize_va() -> int:
    """Cheapest layer: placeholder VA rows ('Various', 'VA', …) ARE MB's official
    Various Artists entity — assign its mbid and merge the placeholders onto the
    canonical name. Deterministic; converges the 'Various'/'Various Artists'
    track-UUID fork across nodes. Per-track attribution of comp tracks to their
    real artists is a separate (timing) layer."""
    canonical = _VA_NAME
    canon_id = str(artist_uuid(canonical))
    rows = db_query("""
        SELECT id::text AS id FROM artists
        WHERE lower(btrim(name)) = ANY(%(names)s)
          AND (last_mb_sync IS NULL
               OR NOT EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = artists.id))
    """, {"names": _VA_NAMES})
    if not rows:
        return 0
    db = SessionLocal()
    try:
        kept_ids = [recanonicalize_artist(db, r["id"], canonical) for r in rows]
        # a placeholder a file's identity names stays (CANON-SYNC-1 Q10)
        if canon_id not in kept_ids:
            canon_id = min(kept_ids)
        db.execute(_sql(
            "INSERT INTO artist_mbids (mbid, artist_id, confidence) "
            "VALUES (:m, :a, 'name_exact') "
            "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id" + _HOLDER_NAMES_NO_FILE),
            {"m": _VA_GID, "a": canon_id})
        db.commit()
    finally:
        db.close()
    return len(rows)


def assign_name_exact(artist_ids: list, waiting: set = None) -> int:
    """Slowest tier, runs LAST on the residue the content layers left mbid-less:
    when the name resolves to exactly ONE MB entity by identity-preserving spelling
    (exact name/alias, MB punctuation, or unaccent fold — _name_exact_gids), assign
    its mbid at confidence 'name_exact'. No rename, no stealing an mbid another
    artist holds, but by a name only near it ('name_fuzzy') — name-only evidence stays humble. The uniqueness
    guard is the safety net against the legacy experiments' failure mode: a namesake
    collision (or an accent-collapse onto two entities) is skipped, not guessed.
    A collaboration whose members a split recorded takes none: its name is often
    an alias MusicBrainz redirects onto a member, and the MBIDs are the members'."""
    if not artist_ids:
        return 0
    rows = db_query(f"""
        SELECT a.id::text AS id, a.name FROM artists a
        WHERE a.id::text = ANY(%(ids)s)
          AND NOT EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
          AND a.verification_status IS DISTINCT FROM 'verified_collab'
          AND NOT {mb_answers.WAITING_SQL.format(subject='owned_artist', key='a.id::text')}
    """, {"ids": [a for a in artist_ids if a not in (waiting or ())]})
    n = 0
    checked = confirm.required()
    for r in rows:
        gids = _name_exact_gids(r["name"])
        if len(gids) == 1 and checked:
            # The name premise re-run on MusicBrainz's strings; that no other
            # namesake exists is not something an MBID can prove.
            asks = mb_answers.Asks("owned_artist", r["id"], mb_answers.PRIORITY_OWNED)
            a = confirm.artist(gids[0], asks)
            if a is confirm.WAIT:
                asks.flush()
                if waiting is not None:
                    waiting.add(r["id"])
                continue
            if not a.known or not confirm.name_premise(r["name"], a.data):
                confirm.withdraw(r["id"], gids[0])
                continue
            if not confirm.exact_premise(r["name"], a.data):
                # This tier's own spelling rule fails where the owned tiers'
                # would not: nothing is bound, and nothing is held against
                # the pair (a content tier may still confirm it).
                continue
            gids = [a.mbid]
        if len(gids) == 1:
            ins = db_query(
                "INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                "VALUES (%(m)s, %(a)s, 'name_exact') "
                "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id, "
                "confidence = EXCLUDED.confidence WHERE artist_mbids.confidence = 'name_fuzzy' RETURNING 1",
                {"m": gids[0], "a": r["id"]})
            n += len(ins)
    return n


def promote_name_anchors() -> dict:
    """The other end of the name tiers: an MBID a name gave — assign_name_exact's
    'name_exact', or the phantom canon's 'phantom' (a name and genres, written
    while the artist had no file: canon.phantom) — is upgraded to
    'overlap_verified' once the artist's OWN tracks carry a recording_mbid
    credited to that same MBID — content has caught up with the name guess
    (later track stamps, matches below the resolve coverage gate, or a cascade
    that verified the pair before it raised a 'phantom' one: until 2026-12-19
    nothing raised that tier, and an artist a similar-artist stub before his
    files came stayed out of the carry, B-487). This promotes a mapping by
    name to the re-verifiable tier P2P trusts, without re-running the full
    resolve. Idempotent; runs each canon pass, so a mapping by name
    strengthens automatically as content accrues. The AI canon's 'ai' is not
    raised here: its group may be what stamped the files."""
    with get_conn() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            # From the artists' own files to their recordings by MBID
            # (uq_mb_recording_gid), never from the MBID to every recording its
            # credits name: read that way a pass walked every name_exact
            # artist's whole MusicBrainz catalogue (14 s, 1 GB on a dump node)
            # to promote nothing. Driven by the owned files, the phantom
            # canon's ~30 k rows add nothing to read (0.18 s on the master's
            # copy, 2026-12-19).
            cur.execute("""
                WITH owned AS MATERIALIZED (
                    SELECT DISTINCT am.artist_id, am.mbid, mf.recording_mbid
                      FROM artist_mbids am
                      JOIN track_artists ta ON ta.artist_id = am.artist_id
                      JOIN owned_files mf ON mf.track_id = ta.track_id
                     WHERE am.confidence IN ('name_exact', 'phantom') AND mf.recording_mbid IS NOT NULL)
                UPDATE artist_mbids am SET confidence = 'overlap_verified'
                  FROM (SELECT DISTINCT o.artist_id, o.mbid
                          FROM owned o
                          JOIN mb_recording rec ON rec.gid = o.recording_mbid
                          JOIN mb_artist_credit_name acn ON acn.artist_credit = rec.artist_credit
                          JOIN mb_artist m ON m.id = acn.artist AND m.gid = o.mbid) p
                 WHERE am.artist_id = p.artist_id AND am.mbid = p.mbid
                   AND am.confidence IN ('name_exact', 'phantom')
            """)
            return {"promoted": cur.rowcount}


# Every owned artist due again (its watermark cleared): what a change of the
# MB facts the canon decided on asks of the whole library — a dump arrived
# (mb_dump_load), the matcher changed (db_migrate's canon_classical_v1).
WAKE_OWNED_SQL = """UPDATE artists ar SET last_mb_sync = NULL
                     WHERE ar.last_mb_sync IS NOT NULL AND EXISTS (
                           SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                            WHERE ta.artist_id = ar.id AND ta.role = 'primary')"""


# An owned album with no group, whose tracklist MusicBrainz wrote is one
# release's whole tracklist — each slot that release's track at its place,
# and the release no other track: the group of that release. `{tracks}` is
# the release tracklists the node holds, (release, disc, position,
# recording, group) — the dump's, or on a node fed by slices the answers'.
_REGROUP_SQL = """
WITH al AS (
    SELECT a.id FROM albums a
     WHERE a.musicbrainz_id IS NULL AND a.mb_match_confidence IS NULL AND NOT a.loose
       AND NOT """ + AUTHORED_ELSEWHERE.format(a="a") + """
       AND EXISTS (SELECT 1 FROM album_artists aa WHERE aa.album_id = a.id AND aa.role = 'primary'
                      AND aa.artist_id = ANY(%(artists)s::uuid[]))
       AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id)),
s AS (SELECT s.album_id, s.disc, s.position, s.recording_mbid
        FROM album_tracks s JOIN al ON al.id = s.album_id),
n AS (SELECT album_id, count(*) AS n FROM s GROUP BY 1 HAVING bool_and(recording_mbid IS NOT NULL)),
hit AS (SELECT s.album_id, t.release, t.grp, count(*) AS n
          FROM s JOIN {tracks} t ON t.recording = s.recording_mbid
           AND t.disc = s.disc AND t.position = s.position
         GROUP BY 1, 2, 3),
whole AS (SELECT h.album_id, h.grp FROM hit h JOIN n ON n.album_id = h.album_id AND h.n = n.n
           WHERE h.n = (SELECT count(*) FROM {tracks} t WHERE t.release = h.release))
SELECT album_id::text AS album_id, min(grp::text) AS rg FROM whole
 GROUP BY 1 HAVING count(DISTINCT grp) = 1"""
_REGROUP_DUMP_TRACKS = """(SELECT md.release, md.position AS disc, mt.position, r.gid AS recording,
                                  g.gid AS grp
                             FROM mb_track mt JOIN mb_medium md ON md.id = mt.medium
                             JOIN mb_recording r ON r.id = mt.recording
                             JOIN mb_release rl ON rl.id = md.release
                             JOIN mb_release_group g ON g.id = rl.release_group)"""
_REGROUP_SLICE_TRACKS = """(SELECT t.release, t.disc, t.position, t.recording, rl.release_group AS grp
                              FROM mbws_tracks t JOIN mbws_releases rl ON rl.mbid = t.release)"""


def regroup_minted_tracklists(artist_ids: list) -> int:
    """The group an owned album of `artist_ids` lost while it held the
    tracklist MusicBrainz minted for it, back as the mint wrote it (no
    confidence): until 2026-12-07 the cascade's apply cleared any group its
    plan found none for, a minted one too (B-299 — a copy whose titles only
    the timing arm matched left a pick of the seed without its group). A
    state over what the node holds, nothing asked; one release's whole
    tracklist names one group, else the album stays as it is. Before the
    resolve, which then reads the copy against it. Returns the albums."""
    if not artist_ids:
        return 0
    tracks = _REGROUP_SLICE_TRACKS if confirm.required() else _REGROUP_DUMP_TRACKS
    with transaction(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(f"""UPDATE albums a SET musicbrainz_id = r.rg::uuid
                          FROM ({_REGROUP_SQL.format(tracks=tracks)}) r
                         WHERE a.id = r.album_id::uuid
                           AND a.musicbrainz_id IS NULL AND a.mb_match_confidence IS NULL
                        RETURNING a.id::text AS album_id, r.rg""", {"artists": [str(a) for a in artist_ids]})
        rows = cur.fetchall()
    for r in rows:
        logger.debug("canon: %s takes back its tracklist's group %s", r["album_id"], r["rg"])
    if rows:
        logger.info("canon: %d albums took back the group of the tracklist they hold", len(rows))
    return len(rows)


# A pass takes its due artists so many at a time, each batch whole: matched,
# named, merged, settled, and only then marked done. A cut costs the batch it
# fell in, never the pass (the first canon of 42,000 files took 39 minutes and
# remembered nothing before its last artist: M4), and the settle reads a
# batch's copies, not the library's.
CANON_BATCH = 200

# The watermark of an artist a batch holds: due to every reader of it, and not
# NULL, which is a wake's word. The batch's mark is written over this alone, so
# what woke the artist meanwhile (a group set, a file the settle moved, a
# slice) is never marked away.
_HELD = "'epoch'::timestamptz"

# The time a batch's marks say, read before the batch reads its artists' files:
# a file that comes later is newer than the mark. An import's files carry the
# time its transaction began (content_at) and are seen only when it commits, so
# a transaction still open counts from its start.
_CANON_CLOCK_SQL = """
    SELECT least(now(), min(xact_start)) - interval '1 microsecond' AS since
      FROM pg_stat_activity
     WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()"""

# What the last whole pass that took the arriving albums as they stood wrote of
# itself (user_settings): `since`, the clock it began at, `mb_data`,
# MusicBrainz's rows then (mb_backend.MB_DATA_MARK_SQL), and `stood`, those
# albums as they stood (_AS_THEY_STAND_SQL)
ARRIVING_ASKED_KEY = "canon.arriving_asked"

# How many files each copy of an album holds: a file that went leaves nothing
# newer behind. By its copies, for an album's id is a name, which the pass that
# asks it may change. Of the albums that arrive, and of those of `copies`, which
# did: a disc begun and taken back leaves a whole one
_AS_THEY_STAND_SQL = """
    SELECT album_id::text AS id, jsonb_object_agg(copy, files) AS stands
      FROM (SELECT av.album_id, av.id AS copy, count(*) AS files
              FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
             WHERE av.album_id = ANY(%(albums)s::uuid[])
                OR av.album_id IN (SELECT was.album_id FROM album_variants was WHERE was.id = ANY(%(copies)s::int[]))
             GROUP BY av.id) c
     GROUP BY album_id"""

# The artists of the albums that arrive (`albums`) who are to be asked again: of
# an album that holds fewer files than it did, or did not arrive then (`fewer`),
# or a file of which came or changed since that pass, and those a pass has
# marked since — one that leaves such albums (a watcher's, the trigger's),
# whatever woke him for it. Every one where MusicBrainz's rows are others now
# (`anew`)
_AGAIN_FOR_THE_ARRIVING_SQL = """
    WITH f AS (
        SELECT av.album_id, mf.track_id, max(mf.content_at) OVER (PARTITION BY av.album_id) AS came
          FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
         WHERE av.album_id = ANY(%(albums)s::uuid[])),
    his AS (
        SELECT ta.artist_id, max(f.came) AS came, bool_or(f.album_id = ANY(%(fewer)s::uuid[])) AS fewer
          FROM f JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
         GROUP BY ta.artist_id)
    SELECT ar.id::text AS id FROM artists ar JOIN his ON his.artist_id = ar.id
     WHERE ar.last_mb_sync IS NOT NULL
       AND (%(anew)s OR his.fewer OR greatest(his.came, ar.last_mb_sync) >= %(since)s::timestamptz)"""


def _ask_the_arriving() -> datetime:
    """The artists of the albums still arriving (arriving_albums) that are not
    asked yet as they stand: their marks cleared. Returns the time every mark
    of the pass that calls it will say, a moment before the clock it leaves
    for the next.

    An album that never becomes whole is asked as it stands once, and again
    when that changed: a file of it came or changed (content_at), it holds
    fewer than that pass found (what takes files away writes no mark: it would
    wait for a pass that holds one, or be overtaken by it), MusicBrainz's rows
    here are others, or a pass that leaves such albums has decided its artist
    since. That a scan ended is no cause (until 2026-12-26 it was: each press
    took every such artist, B-670).

    The marks are cleared one by one, so that none is held while another is
    waited for, and before the clock is written: a pass cut there clears them
    again, and one cut later leaves whom it did not reach due by his own mark,
    to whichever pass is next; where that one leaves the album, its mark is no
    older than the clock, and the next that takes such albums takes this one."""
    began = db_query_one(_CANON_CLOCK_SQL)["since"]
    albums = arriving_albums(r["id"] for r in db_query("""
        SELECT DISTINCT av.album_id::text AS id FROM album_variants av
          JOIN media_files mf ON mf.album_variant_id = av.id
         WHERE mf.track_total IS NOT NULL OR mf.disc_total IS NOT NULL"""))
    mb_data = db_query_one(mb.MB_DATA_MARK_SQL)["v"]
    last = (db_query_one("SELECT value FROM user_settings WHERE key = %s", (ARRIVING_ASKED_KEY,)) or {}).get("value")
    # each copy with the files of the whole album it was of: a pass may have made one of two since
    stood = {copy: (n, sum(album.values())) for n, album in enumerate(last["stood"] if last else ()) for copy in album}
    stand = {r["id"]: r["stands"] for r in db_query(_AS_THEY_STAND_SQL, {"albums": sorted(albums),
                                                                        "copies": [int(copy) for copy in stood]})}
    fewer = set()
    for album, now in stand.items():
        had = {stood[copy] for copy in now if copy in stood}
        if not had or sum(now.values()) < sum(files for _n, files in had):
            fewer.add(album)
    for artist in db_query(_AGAIN_FOR_THE_ARRIVING_SQL, {
            "albums": sorted(albums | fewer), "fewer": sorted(fewer), "since": last and last["since"],
            "anew": last is None or last["mb_data"] != mb_data}):
        db_execute("UPDATE artists SET last_mb_sync = NULL WHERE id = %s::uuid", (artist["id"],))
    db_execute("""INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
                  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP""",
               (ARRIVING_ASKED_KEY, json.dumps({"since": began.isoformat(), "mb_data": mb_data,
                                                "stood": [stand[a] for a in sorted(albums & stand.keys())]})))
    return began - timedelta(microseconds=1)


# The copies of the artists' tracks …
_COPIES_OF_SQL = """
    SELECT DISTINCT f.album_variant_id AS v FROM owned_files f
      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
     WHERE ta.artist_id = ANY(%(ids)s::uuid[]) AND f.album_variant_id IS NOT NULL"""
# … and with copies, every other that holds a file of a track of theirs: the
# settle moves a track whole, its listens with it, where every file it reads
# goes one way, so it must read them all
_COPIES_BESIDE_SQL = """
    SELECT DISTINCT b.album_variant_id AS v FROM owned_files f JOIN owned_files b ON b.track_id = f.track_id
     WHERE f.album_variant_id = ANY(CAST(%(v)s AS int[])) AND b.album_variant_id IS NOT NULL"""


@dataclass
class _Pass:
    """What a canon pass carries over its batches."""
    st: dict
    artist_ids: Optional[list]
    take_arriving: bool
    began: Optional[datetime] = None                # what every mark will say, of a whole pass that takes the arriving
    since: dict = field(default_factory=dict)       # what each artist's mark will say (_hold)
    waiting: set = field(default_factory=set)       # his decisions wait for MusicBrainz's answers
    again: set = field(default_factory=set)         # an import changed a copy his lift waited for (_lift)
    failed: set = field(default_factory=set)        # a step of his batch failed
    unsettled: set = field(default_factory=set)     # the copies whose settle failed
    track_only: list = field(default_factory=list)  # the track layer's artists
    later: set = field(default_factory=set)         # the positional layer has an album of his to see (_editions_later)


def _add(into: dict, counts: dict) -> None:
    for k, n in counts.items():
        if isinstance(n, dict):
            _add(into.setdefault(k, {}), n)
        else:
            into[k] = into.get(k, 0) + n


def _batches(rows: list) -> list:
    return [rows[i:i + CANON_BATCH] for i in range(0, len(rows), CANON_BATCH)]


def _hold(p: _Pass, artists: list, track_layer: bool = False) -> list:
    """The batch's artists that still name a file — a settle before it may
    have moved the last one of an artist's away —, each held (_HELD), and the
    time his mark will say.

    For the track layer, a second time: what woke an artist with no album of
    his own since his cascade batch (a group set on an album his file is on,
    trg_albums_group_wakes_track_layer) is what that layer reads next, so he
    is held anew. One who has an album, or was brought one meanwhile, keeps
    the hold of his batch and any wake that came: the cascade has not seen it.
    So does everyone on a node fed by slices, where one may have come."""
    clock = p.began or db_query_one(_CANON_CLOCK_SQL)["since"]
    rows = db_query(f"""
        WITH here AS (
            SELECT ar.id, EXISTS (SELECT 1 FROM album_artists aa
                                    JOIN album_variants av ON av.album_id = aa.album_id
                                    JOIN owned_files f ON f.album_variant_id = av.id
                                   WHERE aa.artist_id = ar.id AND aa.role = 'primary') AS has_album
              FROM artists ar
             WHERE ar.id = ANY(%(ids)s::uuid[]) AND EXISTS (
                   SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                    WHERE ta.artist_id = ar.id AND ta.role = 'primary')),
        held AS (
            UPDATE artists ar SET last_mb_sync = {_HELD} FROM here
             WHERE ar.id = here.id AND NOT (%(again)s AND (here.has_album OR %(slices)s)) RETURNING ar.id)
        SELECT here.id::text AS id, held.id IS NOT NULL AS held FROM here LEFT JOIN held ON held.id = here.id""",
                    {"ids": [a["id"] for a in artists], "again": track_layer, "slices": confirm.required()})
    p.since.update({r["id"]: clock for r in rows if r["held"]})
    here = {r["id"] for r in rows}
    return [a for a in artists if a["id"] in here]


def _mark(p: _Pass, artists) -> None:
    """The time each was read at, over his batch's hold alone. An artist stays
    due whose decisions wait or were overtaken, whose plan, editions or names
    failed, or who has a file on a copy whose settle did."""
    done = sorted(set(artists) - p.waiting - p.again - p.failed)
    if done:
        db_execute(f"""UPDATE artists ar SET last_mb_sync = m.since
                         FROM unnest(%(ids)s::uuid[], %(since)s::timestamptz[]) AS m(id, since)
                        WHERE ar.id = m.id AND ar.last_mb_sync = {_HELD}
                          AND NOT EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                                           WHERE ta.artist_id = ar.id AND ta.role = 'primary'
                                             AND f.album_variant_id = ANY(%(unsettled)s::int[]))""",
                   {"ids": done, "since": [p.since[a] for a in done], "unsettled": sorted(p.unsettled)})


def _settle(p: _Pass, copies: list) -> None:
    """The recordings of the copies that stand whole at an edition, where no
    plan of the pass wrote them (canon.whole_copies.settle); then every file of the
    copies to the track its identity names (canon.occurrence.file_identity),
    and an album left under its tag's id to its artist's (ids_follow_artists).
    Where it fails, each copy alone, so one costs itself and not its batch."""
    from canon import whole_copies
    from canon.occurrence import ids_follow_artists, settle_copies

    def settle(vs: list) -> None:
        whole, wrote = whole_copies.settle(vs)
        _add(p.st["whole"], whole)
        beside = [r["v"] for r in db_query(_COPIES_BESIDE_SQL, {"v": vs})]
        with SessionLocal() as db:
            credited: set = set()
            got = settle_copies(db, beside, complete=True, credited=credited)
            got["albums_rekeyed"], again = ids_follow_artists(db, beside, credited)
            db.commit()
        _add(p.st["occurrences"], got)
        p.again |= wrote | again

    if not copies:
        return
    p.st.setdefault("whole", {})
    p.st.setdefault("occurrences", {})
    try:
        settle(copies)
        return
    except Exception as e:
        logger.error("canon: the copies' places failed, each copy is settled alone: %s", e)
    for v in copies:
        try:
            settle([v])
        except Exception as e:
            p.st["errors"] += 1
            p.unsettled.add(v)
            logger.error("canon: the places of copy %s failed: %s", v, e)


def _editions(p: _Pass, artists: list, attach: bool = False) -> None:
    """The editions of the artists' albums, then MusicBrainz's genres of the
    groups their albums hold by now. One whose editions fail costs its artists
    another pass, as the genres do."""
    lost = apply_editions(dry_run=False, artist_ids=artists, waiting=p.waiting, take_arriving=p.take_arriving,
                          attach=attach)["failed"]
    if lost:
        p.failed.update(r["id"] for r in db_query("""
            SELECT DISTINCT artist_id::text AS id FROM album_artists
             WHERE role = 'primary' AND album_id = ANY(%(lost)s::uuid[]) AND artist_id = ANY(%(ids)s::uuid[])""",
            {"lost": lost, "ids": artists}))
    try:
        materialize_artists_genres(artists)
    except Exception as e:
        p.st["errors"] += 1
        p.failed.update(artists)
        logger.error("canon: the MusicBrainz genres of a batch's albums failed: %s", e)


# A file's recording by the rows here: MusicBrainz may have merged it since
_RECORDING_OF = """coalesce((SELECT x.id FROM mb_recording x WHERE x.gid = {f}.recording_mbid),
                          (SELECT x.new_id FROM mb_recording_gid_redirect x WHERE x.gid = {f}.recording_mbid))"""
# The artists a recording is credited to, on itself or on a track of it
_CREDITED = """(SELECT c.artist FROM mb_artist_credit_name c WHERE c.artist_credit IN (
                   SELECT cr.artist_credit FROM mb_recording cr WHERE cr.id = {rid}
                   UNION ALL SELECT ct.artist_credit FROM mb_track ct WHERE ct.recording = {rid}))"""
# Whether a recording of the artist's files, or the release group of an album
# of his, is credited to the MusicBrainz artist `mb` (its row's id)
_HEARD = f"""(
    EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
             WHERE ta.artist_id = {{artist}} AND ta.role = 'primary'
               AND {{mb}} IN {_CREDITED.format(rid=_RECORDING_OF.format(f='f'))})
    OR EXISTS (SELECT 1 FROM album_artists aa JOIN albums b ON b.id = aa.album_id
                 JOIN mb_release_group rg ON rg.gid = b.musicbrainz_id
                 JOIN mb_artist_credit_name c ON c.artist_credit = rg.artist_credit
                WHERE aa.artist_id = {{artist}} AND aa.role = 'primary' AND c.artist = {{mb}}
                  AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = b.id)))"""
# … or one of a file he is a guest on, or of a track heard out with no file of
# it here: streamed, or in a history he imported
_SAID = f"""({_HEARD} OR EXISTS (
    SELECT 1 FROM track_artists ta CROSS JOIN LATERAL (
        SELECT f.recording_mbid FROM owned_files f WHERE f.track_id = ta.track_id
        UNION ALL
        SELECT x.recording_mbid FROM (SELECT recording_mbid FROM track_mbids WHERE track_id = ta.track_id
                                      UNION ALL SELECT recording_mbid FROM album_tracks WHERE track_id = ta.track_id) x
         WHERE EXISTS (SELECT 1 FROM listening_history lh
                        WHERE lh.track_id = ta.track_id AND lh.completed AND NOT lh.skipped)) r
     WHERE ta.artist_id = {{artist}} AND {{mb}} IN {_CREDITED.format(rid=_RECORDING_OF.format(f='r'))}))"""
# The MBIDs nothing says of the artists something says another of. One
# MusicBrainz has no row of is not asked, nor one a person or the AI canon gave
_SILENT_MBIDS = f"""
    WITH his AS (
        SELECT am.artist_id, am.mbid, am.confidence, m.name, {_SAID.format(artist='am.artist_id', mb='m.id')} AS said
          FROM artist_mbids am JOIN mb_artist m ON m.gid = am.mbid
         WHERE (%(ids)s::uuid[] IS NULL OR am.artist_id = ANY(%(ids)s::uuid[]))
           AND EXISTS (SELECT 1 FROM artist_mbids o WHERE o.artist_id = am.artist_id AND o.mbid <> am.mbid))
    SELECT h.artist_id::text AS artist, h.mbid::text AS mbid, h.name,
           a.last_mb_sync IS NULL OR a.last_mb_sync = {_HELD} OR EXISTS (
               SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                WHERE ta.artist_id = a.id AND ta.role = 'primary' AND f.content_at > a.last_mb_sync) AS due
      FROM his h JOIN artists a ON a.id = h.artist_id
     WHERE NOT h.said AND h.confidence NOT IN ('user', 'ai')
       AND EXISTS (SELECT 1 FROM his o WHERE o.artist_id = h.artist_id AND o.said)
     ORDER BY h.artist_id, h.mbid"""


def silent_mbids(artist_ids: list = None) -> list:
    """[{artist, mbid, name, due}]: the MBIDs drop_silent_mbids asks of. None
    on a node fed by slices, where a recording's credit may not be here."""
    return [] if confirm.required() else db_query(_SILENT_MBIDS, {"ids": artist_ids})


def drop_silent_mbids(artist_ids: list = None, take_arriving: bool = True) -> int:
    """An artist's MBID goes where nothing says it is his — no recording of a
    file he is on, no album's group, nothing he was heard on — and something
    says another of his MBIDs is (CANON-FLOOR-1): a namesake's, or another
    line-up's, whose records he would be shown as lacking. An artist of two
    bands' records keeps both.

    Asked at the end of a canon run, for the positional tier and the residue
    find an album's songs by the MBIDs its artist has: an MBID that went before
    them took its album's name with it. So an artist whose pass is to come
    keeps his (`due`), and, without `take_arriving`, one with an album still
    arriving. The shelf of the artist it went from is derived anew; no track's
    id hangs on it."""
    gone = [r for r in silent_mbids(artist_ids) if not r["due"]]
    if gone and not take_arriving:
        albums: dict = {}
        for r in db_query("""SELECT DISTINCT ta.artist_id::text AS artist, av.album_id::text AS album
                               FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                               JOIN album_variants av ON av.id = f.album_variant_id
                              WHERE ta.role = 'primary' AND ta.artist_id = ANY(%(ids)s::uuid[])""",
                          {"ids": [r["artist"] for r in gone]}):
            albums.setdefault(r["album"], set()).add(r["artist"])
        wait = {a for album in arriving_albums(albums) for a in albums[album]}
        gone = [r for r in gone if r["artist"] not in wait]
    if not gone:
        return 0
    ids = sorted({r["artist"] for r in gone})
    with transaction() as cur:
        for r in gone:
            cur.execute("DELETE FROM artist_mbids WHERE artist_id = %(artist)s::uuid AND mbid = %(mbid)s::uuid", r)
            cur.execute(f"""UPDATE album_artists aa SET mbid = NULL FROM albums b
                             WHERE b.id = aa.album_id AND aa.artist_id = %(artist)s::uuid AND aa.mbid = %(mbid)s::uuid
                               AND NOT {AUTHORED_ELSEWHERE.format(a='b')}""", r)
            logger.info("canon: artist %s is no longer %r (%s): nothing says he is", r["artist"], r["name"], r["mbid"])
        cur.execute("UPDATE artists SET last_album_sync = NULL WHERE id = ANY(%s::uuid[])", (ids,))
    # the one MBID left may write his name in other capitals
    write_mb_capitals(ids)
    return len(gone)


def _name_batch(p: _Pass, done: list, track_layer: bool = False) -> None:
    """The names of the artists a batch decided, and their bindings no pass
    confirmed."""
    # name → MB-canonical for the matched single-MBID artists, so the artist/track
    # UUIDs are a pure function of the MBID and converge across nodes regardless of
    # how the source tags were spelled.
    p.st["renamed"] += rename_to_canonical(artist_ids=done, waiting=p.waiting)["renamed"]
    # slowest tier last — only the residue the content layers left mbid-less
    p.st["name_exact"] += assign_name_exact(done, waiting=p.waiting)
    settled = [a for a in done if a not in p.waiting]
    if settled:
        held = [] if p.take_arriving else list(arriving_albums(r["id"] for r in db_query("""
            SELECT DISTINCT av.album_id::text AS id FROM owned_files f
              JOIN album_variants av ON av.id = f.album_variant_id
              JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
             WHERE ta.artist_id = ANY(%(ids)s::uuid[])""", {"ids": settled})))
        _add(p.st["stale_bindings"],
             db_execute(_UNCONFIRMED_BINDINGS, {"ids": settled, "mv": MATCHER_VERSION, "held": held,
                                                "every_file": track_layer}))


def _close_batch(p: _Pass, done: list, skipped: list = (), track_layer: bool = False) -> None:
    """What follows a batch's plans: the merges, the names, the bindings no
    pass confirmed, the settle, and last the mark of `done`, the artists it
    decided — but `later`'s, whose mark the positional layer writes. An artist
    whose decisions wait or were left (`skipped`) is due again."""
    # read before a rename re-ids an artist: what their files alone decide is
    # decided for the skipped artists too
    copies = [r["v"] for r in db_query(_COPIES_OF_SQL, {"ids": [*done, *skipped]})]
    if done:
        # cross-artist MBID collisions (a near-instant no-op at 0); a woken run
        # judges only the collisions its artists are in. Any artist's: one
        # that fails is every pass's to try again, and holds no batch
        try:
            merge_collisions(dry_run=False, waiting=p.waiting, artist_ids=p.artist_ids)
        except Exception as e:
            p.st["errors"] += 1
            logger.error("canon: the merge of artists of one MBID failed: %s", e)
        try:
            _name_batch(p, done, track_layer)
        except Exception as e:
            # one costs himself, not his batch: the held come first among the
            # due, so under a limit he would hold up everyone behind him
            logger.error("canon: the names of a batch failed, each artist is named alone: %s", e)
            for a in done:
                try:
                    _name_batch(p, [a], track_layer)
                except Exception as e:
                    p.st["errors"] += 1
                    p.failed.add(a)
                    logger.error("canon: the names of artist %s failed: %s", a, e)
    # After every stamp of the batch (a binding no longer confirmed going): a
    # copy held in part reads the positions it lacks off the medium its files
    # are now bound to, and a file that moves wakes its artists' next pass,
    # which binds it on its own evidence.
    _settle(p, copies)
    # A decision that waits for MusicBrainz's answers leaves its artist
    # without a mark: the answers' arrival wakes the canon, which takes the
    # artist again. So does a lift an import overtook, whose files came since;
    # and a skipped artist, so the slice pool asks its name.
    confirm.unstamp(p.waiting | p.again | set(skipped))
    _mark(p, set(done) - p.later)


def _editions_later(p: _Pass, batch: list) -> None:
    """The batch's artists with an album the positional layer may give its
    neighbour's group (_bare_beside_a_group): it marks them, so a cut before
    it leaves them due. An album under none of the batch's artists, its own
    share an album with them: they are held as well, for the mark they have,
    which that layer gives back. Held, not woken: two such artists would wake
    each other at every pass."""
    ids, others = {a["id"] for a in batch}, set()
    for artists in _bare_beside_a_group(sorted(ids)):
        p.later |= artists
        if not artists & ids:
            others |= artists
    p.since.update({r["id"]: r["mark"] for r in db_query(f"""
        UPDATE artists ar SET last_mb_sync = {_HELD}
          FROM (SELECT id, last_mb_sync AS mark FROM artists WHERE id = ANY(%(ids)s::uuid[]) FOR UPDATE) was
         WHERE ar.id = was.id AND was.mark <> {_HELD}
        RETURNING ar.id::text AS id, was.mark""", {"ids": sorted(others)})})


def _positional_layer(p: _Pass) -> None:
    """The positional pass over every copy the cascade left unbound; then the
    editions of the albums it bound, and an edition no tier could bind takes
    its neighbour's group (`later`): behind the positional pass, never within
    a batch, for a copy's own lengths speak before a neighbour's title does.
    Then the settle of all their copies, owed until it is made
    (positional.owed), so what a cut left is paid by the next pass, and the
    marks held back for it. The positional pass is one transaction over every
    copy: where it fails, all that stands behind it is the next pass's, and
    the marks and the debts stay as they are."""
    from canon import positional
    try:
        p.st["positional"] = positional.run(waiting=p.waiting, take_arriving=p.take_arriving)
    except Exception as e:
        p.failed |= p.later
        p.st["errors"] += 1
        logger.error("canon: the positional pass failed: %s", e)
        return
    _editions(p, sorted(p.later.union(positional.owed()[1])), attach=True)
    copies = positional.owed()[0]
    _settle(p, copies)
    positional.paid([v for v in copies if v not in p.unsettled])
    # a debt's artist a cut left marked is due by his mark alone from here on
    confirm.unstamp(p.waiting | p.failed)
    # the track layer has yet to see its own, and marks them
    _mark(p, (p.later & p.since.keys()) - {a["id"] for a in p.track_only})
    p.later.clear()


def canonicalize_pending(limit: int = None, artist_ids: list = None, woken=(),
                         take_arriving: bool = True) -> dict:
    """Incremental canon stage — the post-scan / post-import entry point. For every OWNED
    artist whose content is newer than its last canon (the `artists.last_mb_sync` watermark
    vs `owned_files.content_at` — a file here or one the HQPlayer holds, its import or a read that moved it): resolve + materialize (apply_artist) + scoped rename/edition-
    collapse, then merge any MBID collisions surfaced across the batch.

    MB-OPTIONAL — a NO-OP without the local dump (sync/enrich proceed on tier-3 deterministic
    names; MB never blocks). Idempotent, in batches (CANON_BATCH), each whole with its settle:
    an artist's mark (last_mb_sync) is a time read before the batch read his files — the
    pass's beginning, where it is whole and takes the arriving albums —, and the
    last thing the batch writes, so a stable re-scan is free, a file that came meanwhile is
    still due, and a cut leaves its batch to retry (L2, M4). On a node fed by slices, an artist the
    MB rows here name no candidate for, and whose name no slice has answered yet
    (mb_slice_queries.unanswered_artists), is decided by its files alone (their identities,
    canon.occurrence.file_identity) and by nothing of MusicBrainz's, and is left due — its watermark cleared if a wake
    took it stamped — so the slice pool asks its name; a pass with one artist's rows decides
    nothing for the others (until 2026-12-01 the first slice's pass stamped every due artist, and they left
    the slice pool). Album renames are reversible (raw_title)
    and local (albums are not synced), so this auto-applies without a review gate.

    `artist_ids` scopes the pass to those artists (the ones MusicBrainz's
    answers just woke); `woken` adds such artists to a whole pass. Every
    other condition still holds.

    `take_arriving` False (a scan a folder watcher started, the canon
    trigger, the background distill) leaves the
    albums still arriving by their own files' words to a later pass; True
    (an explicit scan, the node's start) takes them as they are, and whole —
    `artist_ids` none — asks again for those not asked yet as they stand
    (_ask_the_arriving)."""
    if not mb.LOCAL_DUMP:
        mb.refresh()   # the dump may have been loaded since this process started
        if not mb.LOCAL_DUMP:
            return {"skipped": "no local MB dump", "artists": 0}

    va = _canonicalize_va()   # cheapest layer first
    began = _ask_the_arriving() if take_arriving and artist_ids is None else None

    # Track-owned, not album-owned: an artist whose only presence is a track or
    # two on someone else's compilation has no album_artists row at all, yet is
    # exactly who the track-centric layer exists for. An artist whose decisions
    # wait for MusicBrainz's answers is left out until they wake it.
    # A woken artist is taken whatever its watermark: the answers it waited on
    # just came, whoever queued them (a pass, a CLI run, a crash before the
    # unstamp).
    watermark = "(ar.last_mb_sync IS NULL OR mf.content_at > ar.last_mb_sync)"
    due = ("ar.id::text = ANY(%(ids)s)" if artist_ids is not None
           else f"({watermark} OR ar.id::text = ANY(%(ids)s))")
    pending = db_query(f"""
        SELECT ar.id::text AS id, ar.name
        FROM artists ar
        WHERE EXISTS (
            SELECT 1 FROM track_artists ta
            JOIN owned_files mf ON mf.track_id = ta.track_id
            WHERE ta.artist_id = ar.id AND ta.role = 'primary' AND {due})
          AND NOT {mb_answers.WAITING_SQL.format(subject='owned_artist', key='ar.id::text')}
        -- the artists with an album of their own first: their canon sets the
        -- groups the track layer's per-file stamp reads (a group set later
        -- wakes it again: trg_albums_group_wakes_track_layer; not one with
        -- loose tracks alone, B-451). One a cut left held sorts with those no
        -- pass has marked, so the next pass goes on where it was cut
        ORDER BY NOT EXISTS (SELECT 1 FROM album_artists aa
                               JOIN album_variants av ON av.album_id = aa.album_id
                               JOIN owned_files f ON f.album_variant_id = av.id
                               JOIN track_artists ta2 ON ta2.track_id = f.track_id
                                AND ta2.artist_id = aa.artist_id AND ta2.role = 'primary'
                              WHERE aa.artist_id = ar.id AND aa.role = 'primary'),
                 nullif(ar.last_mb_sync, {_HELD}) NULLS FIRST, ar.name
        LIMIT %(lim)s
    """, {"lim": limit or 1_000_000,
          "ids": [str(a) for a in (artist_ids if artist_ids is not None else woken) or ()]})

    st = {"pending": len(pending), "artists": 0, "track_only": 0, "split": 0, "regrouped": 0, "unanswered": 0,
          "renamed": 0, "name_exact": 0, "stale_bindings": {"bindings": 0, "files": 0},
          "va": va, "errors": 0, "held_groups_kept": 0}
    p = _Pass(st, artist_ids, take_arriving, began)
    from desktop.p2p import mb_slice_queries
    for batch in _batches(pending):
        batch = _hold(p, batch)
        ids = [a["id"] for a in batch]
        # before the resolve, which reads a copy against the group its album holds
        st["regrouped"] += regroup_minted_tracklists(ids)
        with get_conn() as conn:
            unanswered = mb_slice_queries.unanswered_artists(conn, ids)
        done, skipped = [], []
        for a in batch:
            aid, aname = a["id"], a["name"]
            try:
                if aid in unanswered and not names_nobody(aname) and not _unrefuted(aid, _candidates(aname)):
                    skipped.append(aid)         # its facts are not here yet
                    continue
                plan = resolve_artist(aid, aname, take_arriving=take_arriving)
                members = _collab_members(aid, aname, plan)
                if members is confirm.WAIT:
                    p.waiting.add(aid)
                    continue
                if members:
                    # A collaboration's members are facts of the row its files'
                    # identity names (CANON-SYNC-1 Q10): no file leaves it here —
                    # only the reading moves one, at the batch's settle — so its
                    # albums take the groups its plan verified and its files the
                    # recordings, as any artist's, the MBIDs the members'. Never
                    # the track layer's, which would bind the row to a member's
                    # MBID. Until 2026-12-20 the pass went on to the primary
                    # member, who owned none of the files, and the row's albums
                    # were never bound (CANON-WITH-1, B-516).
                    plan = _split_collab(aid, aname, members, plan)
                    st["split"] += 1
                # No release: no album, or only loose tracks (no release either,
                # SINGLES-1) — the track layer's, after every group of the pass
                elif not plan["albums"] or plan["no_release"]:
                    p.track_only.append(a)
                    continue
                # materialize (reuses the resolve, atomic)
                applied = apply_artist(aid, aname, plan)
                st["held_groups_kept"] += applied["held_groups_kept"]
                if applied["ask_again"]:
                    p.again.add(aid)
                if applied.get("waiting"):
                    p.waiting.add(aid)
                done.append(aid)
                st["artists"] += 1
            except Exception as e:
                st["errors"] += 1
                p.failed.add(aid)
                logger.error("canon failed for %r: %s", aname, e)
        # scoped edition split + RG rename
        _editions(p, done)
        _editions_later(p, batch)
        st["unanswered"] += len(skipped)
        _close_batch(p, done, skipped)
    # After the cascade over every due artist, once: it takes the copies the
    # cascade left unbound (CANON-CLASSICAL-DESIGN §12.6 Q13), whoever is due.
    _positional_layer(p)
    # The track-centric layer last: its per-file stamp reads the groups the
    # album layer, the positional pass and their editions set over the whole
    # pass (CANON-COST-2 M2); a group set by a later pass wakes it again
    # (trg_albums_group_wakes_track_layer).
    for batch in _batches(p.track_only):
        batch = _hold(p, batch, track_layer=True)
        _editions(p, [a["id"] for a in batch])
        done = []
        for a in batch:
            try:
                got = canonicalize_trackonly(a["id"], a["name"])
                p.again |= got["again"]
                if got.get("waiting"):
                    p.waiting.add(a["id"])
                else:
                    st["track_only"] += 1
                done.append(a["id"])
                st["artists"] += 1
            except Exception as e:
                st["errors"] += 1
                p.failed.add(a["id"])
                logger.error("canon failed for %r: %s", a["name"], e)
        _close_batch(p, done, track_layer=True)
    st["waiting"] = len(p.waiting)
    if st["held_groups_kept"]:
        logger.info("canon: %d albums kept the group they hold over the plan's", st["held_groups_kept"])
    # last, over every bound artist: the merges and the names above, and whoever
    # was bound with no pass of his own since (an import, a listen's placement)
    st["capitals"] = write_mb_capitals()
    return st
