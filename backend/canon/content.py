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
import logging
import re

import psycopg2.extras
from sqlalchemy import text as _sql

import mb_backend as mb
from database import SessionLocal
from album_identity import dir_disc as _dir_disc
from db_pool import db_execute, db_query, db_query_one, get_conn
from discography import release_match_key, title_residual
import mb_answers
from canon import confirm
from canon.match import _candidates, _exact_mbids, match_whole_gids, _name_exact_gids
from canon.identity import _update_album_uuid, _update_track_uuid, recanonicalize_album_variants, recanonicalize_artist
from canon.split import normalize_compound_artist
from record_sig import MATCHER_VERSION
from release_groups import release_group_cluster, simplify_edition_name
from uuid_utils import album_uuid, artist_uuid, normalize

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

# Cascade passes (cheap→specialised), each re-tried only on the prior residue:
#   (label, exact_dur_tol, fuzzy_dur_tol, fuzzy_sim, min_matched, coverage_frac, cap_min_to_ntracks)
# cap=True lets a single tight (title+duration) match verify a 1-track album
# (min(minm, ntracks)); cap=False keeps minm as a hard floor so the loosest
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


def _norm(col: str) -> str:
    # Unicode-safe: keep alnum (incl Cyrillic/accented); punctuation → space so
    # "Part 1-5" → "part 1 5" (not "15"); then collapse + trim.
    return f"btrim(regexp_replace(lower(btrim({col})),'[^[:alnum:]]+',' ','g'))"


# Materialise the candidate artist(s)' recordings into a session temp table once.
_RECS_SQL = f"""
CREATE TEMP TABLE _recs AS
WITH cand AS (SELECT id, gid FROM mb_artist WHERE gid = ANY(%(cands)s::uuid[])),
cand_credit AS (
    SELECT DISTINCT acn.artist_credit, c.gid::text AS artist_mbid
    FROM cand c JOIN mb_artist_credit_name acn ON acn.artist = c.id
)
SELECT rec.id, rec.gid::text AS rec_mbid, cc.artist_mbid,
       {_norm('rec.name')} AS rname, rec.length, title_numbers(rec.name) AS nums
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
       {_norm('mt.name')}, coalesce(mt.length, rec.length), title_numbers(mt.name)
FROM mb_track mt
JOIN cand_credit cc ON cc.artist_credit = mt.artist_credit
JOIN mb_recording rec ON rec.id = mt.recording
WHERE {_norm('mt.name')} <> {_norm('rec.name')}
   OR (mt.length IS NOT NULL AND (rec.length IS NULL OR abs(mt.length - rec.length) >= 1000))
   OR NOT EXISTS (SELECT 1 FROM cand_credit c2 WHERE c2.artist_credit = rec.artist_credit)
"""

# The album group's own tracks — the rule "a copy MusicBrainz grouped takes its
# group's recordings before any other" (CANON-COST-2 §3.2–§3.3), whatever the
# recording's credit. One producer and one fit for the cascade's re-pick (which
# materialises the producer once per album into _gtracks, indexed as _recs is)
# and the track layer's per-file stamp: every track of the group's releases but
# bootlegs and pseudo-releases, with its name as the cascade compares names, its
# numbers, its length (the track's, else the recording's), its position and both
# credits. `{rg}` is the group's MBID.
_GROUP_TRACKS_SQL = f"""
    SELECT rec.id AS rid, rec.gid::text AS rec_mbid, {_norm('mt.name')} AS nt,
           title_numbers(mt.name) AS nums, coalesce(mt.length, rec.length) AS len,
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
# the session's threshold) within {ftol} whose numbers agree. A group track with
# no length fits by its title alone, as a lengthless _recs row does.
_GROUP_FIT = {
    "exact": "{g}.nt = {o}.ntitle AND ({g}.len IS NULL OR abs({g}.len / 1000.0 - {o}.dur) <= {tol})",
    "close": ("{g}.nt %% {o}.ntitle AND ({g}.len IS NULL OR abs({g}.len / 1000.0 - {o}.dur) <= {ftol})"
              " AND NOT title_numbers_disagree({g}.nums, {o}.nums)"),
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
# not "… No. 1: II. Largo"); among fuzzy hits the closer title wins first.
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
           {_norm('t.title')} AS ntitle, title_numbers(t.title) AS nums, mf.duration_seconds::float AS dur
    FROM albums a
    JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary'
        AND aa.artist_id=%(artist)s::uuid
    JOIN album_variants av ON av.album_id=a.id
    JOIN owned_files mf ON mf.album_variant_id=av.id
    JOIN tracks t ON t.id=mf.track_id
    JOIN track_artists ta2 ON ta2.track_id=t.id AND ta2.role='primary'
        AND ta2.artist_id=%(artist)s::uuid
    WHERE a.id = ANY(%(albums)s::uuid[])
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
    UNION ALL
    SELECT o.album_id, o.track_id, r.id, r.rec_mbid, r.artist_mbid, FALSE,
           abs(r.length/1000.0 - o.dur), similarity(r.rname, o.ntitle), FALSE
    FROM owned o JOIN _recs r ON r.rname %% o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= %(fdurtol)s)
        AND NOT title_numbers_disagree(r.nums, o.nums)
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
SELECT DISTINCT ON (c.album_id, c.track_id) c.album_id, c.track_id, c.rec_mbid, c.artist_mbid,
       c.dd IS NOT NULL AS timed
FROM cand c LEFT JOIN grp ON grp.album_id = c.album_id AND grp.recording = c.rid
ORDER BY c.album_id, c.track_id, c.exact DESC, (grp.recording IS NULL), c.at_pos DESC, (c.dd IS NULL),
         c.sim DESC, c.dd,
         c.rec_mbid   -- equal on every key (MusicBrainz's duplicates, lengthless twins): the MBID, not the plan
"""


# A file of a copy the positional pass bound here (canon.positional): its
# position chose its recording, and the track layer's title match is no
# evidence over it. Another copy of the album is the track layer's as before.
_NOT_POSITIONAL = """
    AND NOT EXISTS (SELECT 1 FROM album_variants pv
                     WHERE pv.id = {f}.album_variant_id AND pv.positional_bound)"""

# Track-centric match — the layer for artists owning TRACKS but no albums (a
# single or two on a compilation owned by someone else). They are invisible to
# the album-centric resolve, which walks album_artists. Same trust chain (name
# candidates → content verification) and the same _recs scoping; grouping is per
# track instead of per album. Single-edit suffixes that MB recordings never
# carry ("(Original Mix)", "(Radio Edit)") are stripped before normalization.
_TRACK_DURTOL = 10     # seconds, exact or close title alike
_TRACK_STRIP = (r"\s*[\(\[](original mix|extended mix|radio edit|club mix|"
                r"original version|album version|original|"
                r"remaster(ed)?( \d{4})?)[\)\]]\s*$")
_TRACK_MATCH_SQL = f"""
WITH owned AS (
    SELECT t.id::text AS track_id,
           {_norm("regexp_replace(t.title, %(strip)s, '', 'i')")} AS ntitle,
           title_numbers(t.title) AS nums, min(mf.duration_seconds::float) AS dur
    FROM tracks t
    JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
        AND ta.artist_id = %(artist)s::uuid
    JOIN owned_files mf ON mf.track_id = t.id
    WHERE TRUE{_NOT_POSITIONAL.format(f='mf')}
    GROUP BY t.id, t.title
),
cand AS (
    SELECT o.track_id, r.rec_mbid, r.artist_mbid, TRUE AS exact,
           abs(r.length/1000.0 - o.dur) AS dd, 1.0::real AS sim
    FROM owned o JOIN _recs r ON r.rname = o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= %(durtol)s)
    UNION ALL
    SELECT o.track_id, r.rec_mbid, r.artist_mbid, FALSE,
           abs(r.length/1000.0 - o.dur), similarity(r.rname, o.ntitle)
    FROM owned o JOIN _recs r ON r.rname %% o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= %(durtol)s)
        AND NOT title_numbers_disagree(r.nums, o.nums)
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
)
SELECT DISTINCT ON (track_id) track_id, rec_mbid, artist_mbid, exact, dd IS NOT NULL AS timed
FROM cand ORDER BY track_id, exact DESC, (dd IS NULL), sim DESC, dd, rec_mbid
"""


# The track layer stamps per file (CANON-COST-2 §3.3): a file of a copy whose
# album MusicBrainz grouped takes the group's own recording for its track's title
# and its own length (_GROUP_FIT, the layer's 10 s), the one at the file's own
# position first; any other file the hit's recording. A best-of's file is the
# best-of's recording, not whichever take of the title came closest. The group
# track must be credited to the artist the layer decided (its track's or its
# recording's credit: a compilation of standards holds another singer's song of
# the title within the gate), and a close title never displaces an exact hit
# (D2's ranking: "Part 2" is no group pick for an exact "Part 8").
_TRACK_STAMP_SQL = {table: f"""
UPDATE {table} f SET recording_mbid = coalesce((
    SELECT g.rec_mbid::uuid
      FROM (SELECT al.musicbrainz_id AS rg,
                   {_norm("regexp_replace(t.title, %(strip)s, '', 'i')")} AS ntitle,
                   title_numbers(t.title) AS nums, f.duration_seconds::float AS dur
              FROM album_variants av
              JOIN albums al ON al.id = av.album_id
              JOIN tracks t ON t.id = f.track_id
             WHERE av.id = f.album_variant_id AND al.musicbrainz_id IS NOT NULL) o
     CROSS JOIN LATERAL ({_GROUP_TRACKS_SQL.format(rg="o.rg")}) g
     WHERE (({_group_fit("exact", "g", "o", tol="%(durtol)s")})
            OR (NOT %(hit_exact)s AND {_group_fit("close", "g", "o", ftol="%(durtol)s")}))
       AND EXISTS (SELECT 1 FROM mb_artist_credit_name acn JOIN mb_artist a ON a.id = acn.artist
                    WHERE acn.artist_credit IN (g.tac, g.rac) AND a.gid = %(dom)s::uuid)
     ORDER BY g.nt = o.ntitle DESC,
              coalesce(coalesce(f.disc_number, 1) = g.disc AND f.track_number = g.pos, FALSE) DESC,
              (g.len IS NULL), similarity(g.nt, o.ntitle) DESC, abs(g.len / 1000.0 - o.dur), g.rec_mbid
     LIMIT 1), %(rec)s::uuid)
 WHERE f.track_id = %(track)s::uuid{_NOT_POSITIONAL.format(f="f")}""" for table in ("media_files", "hqp_library_files")}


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
_RG_MIN_CONTENT = 3      # the content-only path needs this many matched tracks — 1-2 track fragments
                         # trivially "cover" any release holding that track, so they must match by name
_RG_SQL = f"""
WITH owned AS (
    SELECT a.id::text AS album_id, t.id::text AS track_id, {_norm('t.title')} AS ntitle,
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
    GROUP BY a.id, t.id, t.title, mf.duration_seconds
),
nt AS (SELECT album_id, count(DISTINCT track_id) AS total FROM owned GROUP BY album_id),
atitle AS (   -- atitle = normalized title; abase = the same with edition/disc suffixes
              -- stripped (release_match_key, built in _abase) so "X (Deluxe Edition)" and
              -- "X - Esper Definitive Edition - The Score" still corroborate RG "X" by name.
    SELECT a.id::text AS album_id, {_norm('a.title')} AS atitle,
           coalesce(ab.base, {_norm('a.title')}) AS abase
    FROM albums a
    LEFT JOIN _abase ab ON ab.album_id = a.id::text
    WHERE a.id = ANY(%(albums)s::uuid[])),
cand AS (   -- title candidates within a GENEROUS duration band (the band is a perf bound on
            -- mega-bootlegged artists, not a correctness lever — studio recordings sit within
            -- seconds of the owned file); exact (=) and fuzzy (%%) each use their _recs index
    SELECT o.album_id, o.track_id, o.dur, r.id AS rec_id, r.length AS rlen
      FROM owned o JOIN _recs r ON r.rname = o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= {_RG_DURTOL})
    UNION
    SELECT o.album_id, o.track_id, o.dur, r.id, r.length FROM owned o JOIN _recs r ON r.rname %% o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= {_RG_DURTOL})
),
fit AS (   -- per (owned album, owned track, release): how close the release's closest track to
           -- it is, in whole milliseconds (an exact sum: equal tracks tie, and the MBID decides),
           -- by the MB track's length (the recording's where the track has none); one with
           -- neither counts as the band's edge, so a lengthless release never wins the length
           -- tie-break over a timed one that fits
    SELECT c.album_id, c.track_id, md.release AS rel_id,
           min(coalesce(abs(coalesce(mt.length, c.rlen) - round(c.dur * 1000)::int),
                        {_RG_DURTOL} * 1000)) AS d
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
    SELECT album_id, rg_mbid, rel_id, owned_cov, lendiff, total, is_comp, rgn FROM (
        SELECT c.album_id, rg.gid::text AS rg_mbid, r.id AS rel_id, nt.total,
               {_norm('rg.name')} AS rgn,
               count(*) AS owned_cov, sum(c.d) AS lendiff,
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
valid AS (   -- candidates passing the FULL bidirectional gate BEFORE ranking, so the name tie-break
             -- picks the best-named VALID release and a high-name-sim near-miss that fails the gate
             -- can't shadow a real lower-named match (which would wrongly NULL the album).
    SELECT rc.album_id, rc.rg_mbid, rc.rel_id, rc.owned_cov, rc.lendiff, rc.total, rt.n AS rel_total,
           GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase)) AS namesim, rc.is_comp
    FROM rel_cov rc
    JOIN rel_total rt ON rt.rel_id = rc.rel_id
    JOIN atitle at ON at.album_id = rc.album_id
    WHERE rc.owned_cov::float >= 0.5 * rt.n   -- release-half: R is not mostly other tracks (owned-half pre-cut)
      AND ((rc.owned_cov::float >= {_RG_OWNED_STRONG} * rc.total   -- strong content (>= a few tracks), OR
            AND rc.owned_cov >= {_RG_MIN_CONTENT})
           OR GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase)) >= {_RG_NAME_MIN})  -- name agrees (edition-stripped too)
      AND (NOT rc.is_comp                                         -- a comp ALSO needs the name (fuzzy tracklists
           OR GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase)) >= {_RG_NAME_MIN})  -- overlap studio albums by content
)
SELECT album_id, rg_mbid,          -- among content-valid releases, the one whose RG NAME is most like the
       (SELECT r.gid::text FROM mb_release r WHERE r.id = x.rel_id) AS rel_mbid
FROM (                            -- owned title (tie-break, never a gate: a regional retitle with a lone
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
               ORDER BY v.namesim DESC, v.owned_cov DESC, abs(v.rel_total - v.total), v.is_comp,
                        v.lendiff, v.rg_mbid, rl.gid) AS rn
    FROM valid v JOIN mb_release rl ON rl.id = v.rel_id
) x WHERE x.rn = 1
"""


# Shared CTE chain for the two residue resolvers below: owned tracks → recording
# candidates (within _RG_DURTOL) → per-(album,release) owned coverage (early-cut to the
# owned-half, also the comp-explosion perf bound) → candidate-release track counts. The
# caller builds _recs (the artist's recordings) and _abase (edition-stripped titles) in
# the session first. distill_album_residue adds a name gate; album_rg_candidates does not.
_RG_BASE_CTES = f"""
owned AS (
    SELECT a.id::text AS album_id, t.id::text AS track_id, {_norm('t.title')} AS ntitle,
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
    GROUP BY a.id, t.id, t.title, mf.duration_seconds
),
nt AS (SELECT album_id, count(DISTINCT track_id) AS total FROM owned GROUP BY album_id),
atitle AS (
    SELECT a.id::text AS album_id, {_norm('a.title')} AS atitle,
           coalesce(ab.base, {_norm('a.title')}) AS abase
    FROM albums a
    LEFT JOIN _abase ab ON ab.album_id = a.id::text
    WHERE a.id = ANY(%(albums)s::uuid[])),
cand AS (
    SELECT o.album_id, o.track_id, r.id AS rec_id FROM owned o JOIN _recs r ON r.rname = o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= {_RG_DURTOL})
    UNION
    SELECT o.album_id, o.track_id, r.id FROM owned o JOIN _recs r ON r.rname %% o.ntitle
        AND (r.length IS NULL OR abs(r.length/1000.0 - o.dur) <= {_RG_DURTOL})
),
rel_cov AS (
    SELECT album_id, rg_mbid, rel_id, owned_cov, total, is_comp, rgn FROM (
        SELECT c.album_id, rg.gid::text AS rg_mbid, r.id AS rel_id, nt.total,
               {_norm('rg.name')} AS rgn,
               count(DISTINCT c.track_id) AS owned_cov,
               EXISTS (SELECT 1 FROM mb_release_group_secondary_type_join j
                       JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type
                       WHERE j.release_group = rg.id
                         AND st.name IN ('Compilation', 'DJ-mix', 'Mixtape/Street')) AS is_comp
        FROM cand c
        JOIN mb_track mt ON mt.recording = c.rec_id
        JOIN mb_medium md ON md.id = mt.medium
        JOIN mb_release r ON r.id = md.release
            AND (r.status IS NULL OR r.status NOT IN (3, 4))
        JOIN mb_release_group rg ON rg.id = r.release_group
        LEFT JOIN mb_release_group_primary_type pt ON pt.id = rg.type
        -- a group with no primary type (one of MB's in 45; Appassionata's) is an
        -- album as much as one typed Album; 'Other' and 'Broadcast' stay out
        JOIN nt ON nt.album_id = c.album_id
        WHERE rg.type IS NULL OR pt.name IN ('Album', 'EP', 'Single')
        GROUP BY c.album_id, rg.gid, rg.id, r.id, nt.total
    ) q WHERE owned_cov::float >= {_RG_OWNED_MIN} * total
),
rel_total AS (
    SELECT d.rel_id, count(*) AS n
    FROM (SELECT DISTINCT rel_id FROM rel_cov) d
    JOIN mb_medium md ON md.release = d.rel_id
    JOIN mb_track mt ON mt.medium = md.id
    GROUP BY d.rel_id
)"""

# Relaxed RG resolution for the NULL-rg owned-album residue (distill_album_residue).
# _RG_SQL gates on a BIDIRECTIONAL size check (the owned album must also cover >=50%
# of the release); that correctly rejects an album merely sharing songs with a comp,
# but it ALSO drops every full album ripped against a deluxe/multi-disc release (12
# owned of a 30-track deluxe = 0.4) and every thin fragment (2 tracks can't cover
# half a 12-track release) — the bulk of the residue. Here the album's artist is
# ALREADY canonized, so an RG *under that artist* whose edition-stripped name
# strongly matches the owned title is corroboration enough on its own: keep the
# owned-half (the album's own tracks are mostly present in the release — the rel_cov
# early-cut) plus a STRONG name gate, and drop the release-half. Single-artist scope
# + high namesim is the safety the size check otherwise provided. rel_total is kept
# only as the closest-size rank tie-break (rejects a box-set superset over the album).
_RG_RESIDUE_NAME_MIN = 0.55
_RG_RESIDUE_COMP_NAME = 0.70   # comps need a STRONGER name: two different comps by one artist
                               # share songs, so a 0.55 match binds "20 Golden Hits" onto "The
                               # Best Of" (10/20 shared) — the name is the only disambiguator.
_RG_RESIDUE_SQL = f"""
WITH {_RG_BASE_CTES},
valid AS (   -- residue gate: STRONG name + release-half KEPT for comps only. The relaxation
             -- (drop release-half) targets studio deluxe/multi-disc bloat, where the owned
             -- album is a legit slice of a bigger Album release. For a compilation/DJ-mix/box
             -- the same drop wrongly binds a 1-track fragment to a 42-track annual or a 13-of-223
             -- box disc — there the album really is "mostly other tracks", so the original
             -- bidirectional check stays. Studio (non-comp): name + owned-half only.
    SELECT rc.album_id, rc.rg_mbid, rc.rgn, rc.owned_cov, rc.total, rt.n AS rel_total, rc.is_comp,
           GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase)) AS namesim
    FROM rel_cov rc
    JOIN rel_total rt ON rt.rel_id = rc.rel_id
    JOIN atitle at ON at.album_id = rc.album_id
    WHERE GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase)) >= %(nmin)s
      AND (NOT rc.is_comp
           OR (rc.owned_cov::float >= 0.5 * rt.n
               AND GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase)) >= {_RG_RESIDUE_COMP_NAME}))
)
SELECT album_id, rg_mbid, rgn, namesim, owned_cov, total, rel_total FROM (
    SELECT album_id, rg_mbid, rgn, namesim, owned_cov, total, rel_total,
           row_number() OVER (PARTITION BY album_id
               ORDER BY namesim DESC, owned_cov DESC, abs(rel_total - total), is_comp) AS rn
    FROM valid
) x WHERE x.rn = 1
"""

# Content-valid RG candidates for the AI album tier (album_rg_candidates): the same
# coverage chain WITHOUT the name gate — the AI provides the name judgment the algo can't
# (reworded / cross-script titles, ambiguous greatest-hits). owned-half (rel_cov early-cut)
# + comp release-half still hold, so every candidate genuinely contains the album's tracks;
# the AI can only pick a content-valid RG, never invent one. All candidates returned (one
# row per RG, best release), the caller ranks and caps.
_RG_CANDIDATES_SQL = f"""
WITH {_RG_BASE_CTES},
valid AS (
    SELECT rc.album_id, rc.rg_mbid, rc.rgn, rc.owned_cov, rc.total, rt.n AS rel_total, rc.is_comp,
           GREATEST(similarity(rc.rgn, at.atitle), similarity(rc.rgn, at.abase)) AS namesim
    FROM rel_cov rc
    JOIN rel_total rt ON rt.rel_id = rc.rel_id
    JOIN atitle at ON at.album_id = rc.album_id
    WHERE (NOT rc.is_comp OR rc.owned_cov::float >= 0.5 * rt.n)
)
SELECT DISTINCT ON (album_id, rg_mbid)
       album_id, rg_mbid, rgn, namesim, owned_cov, total, rel_total, is_comp
FROM valid
ORDER BY album_id, rg_mbid, owned_cov DESC
"""


def arriving_albums(album_ids) -> set:
    """The albums whose own files say they are still arriving: a copy —
    with the sibling disc folders it spans (`Album/CD1`, `Album/CD2`) —
    whose files declare positions that are not all here (a track total,
    `n/N`, a disc total). The canon makes no decision about such an album
    until the declared positions are here or an explicit scan takes it as
    it is (canonicalize_pending's `take_arriving`): a partial album bound to
    the same-titled single it fills half of, then folded into the owned
    single as its twin, was permanent (LIBRARY-WATCH-DESIGN §3.5). Only the
    album's own declaration of what is missing makes it wait — never a
    count: a two-track album declaring 2/2, or nothing, is complete."""
    from album_identity import dir_disc
    ids = [str(a) for a in album_ids]
    if not ids:
        return set()
    rows = db_query("""
        SELECT av.album_id::text AS album, av.directory_path AS d, COALESCE(mf.disc_number, 1) AS disc,
               mf.track_number AS track, mf.track_total, mf.disc_total
          FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
         WHERE av.album_id = ANY(%(ids)s::uuid[])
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
        if declared_discs and len(set(discs) & set(range(1, declared_discs + 1))) < declared_discs:
            out.add(album)
            continue
        for disc_files in discs.values():
            total = max((f["track_total"] or 0) for f in disc_files)
            present = {f["track"] for f in disc_files}
            if total and len(present & set(range(1, total + 1))) < total:
                out.add(album)
                break
    return out


def _owned_counts(artist_id):
    # Count only THIS artist's tracks (ta2): a shared/mixed album directory
    # otherwise inflates the denominator and the coverage gates become
    # unpassable — Alanis' 18 tracks inside a 38-file dir = 0.47 < every frac.
    rows = db_query("""
        SELECT a.id::text AS album_id, a.title, count(DISTINCT t.id) AS ntracks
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
    return {r["album_id"]: (r["title"], r["ntracks"]) for r in rows}


def _group(rows):
    by_album: dict = {}
    for r in rows:
        m = by_album.setdefault(r["album_id"], {"recs": {}, "amb": {}, "timed": 0})
        m["recs"][r["track_id"]] = r["rec_mbid"]
        m["timed"] += r["timed"]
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


def resolve_artist(artist_id, name: str, take_arriving: bool = True) -> dict:
    """Read-only cascaded recording-centric resolve. Materialises the candidate
    recordings once (TEMP _recs), then each cascade pass re-matches only the
    unverified residue with looser parameters; the pass that verifies wins.
    Without `take_arriving`, an album still arriving by its own files' words
    (arriving_albums) is left out of the plan."""
    cands = _unrefuted(artist_id, _candidates(name))
    owned = _owned_counts(artist_id)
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
    if cands and owned:
        pending = set(owned)
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("DROP TABLE IF EXISTS _recs")
            cur.execute(_RECS_SQL, {"cands": cands})
            cur.execute("CREATE INDEX ON _recs (rname)")                       # exact (=)
            cur.execute("CREATE INDEX ON _recs USING gin (rname gin_trgm_ops)")  # fuzzy (%)
            cur.execute("CREATE INDEX ON _recs (id)")    # the re-pick's group arm: whose vote
            cur.execute("ANALYZE _recs")
            cur.execute(_AGROUP_DROP)
            cur.execute(_AGROUP_SQL)
            try:
                cache: dict = {}
                for label, dur, fdur, sim, minm, frac, cap in _CASCADE:
                    if not pending:
                        break
                    key = (dur, fdur, sim)
                    if key not in cache:
                        cur.execute("SET pg_trgm.similarity_threshold = %s", (sim,))
                        cur.execute(_MATCH_SQL, {"artist": str(artist_id),
                                                 "albums": list(pending),
                                                 "durtol": dur, "fdurtol": fdur})
                        cache[key] = _group(cur.fetchall())
                    for aid in list(pending):
                        m = cache[key].get(aid)
                        ntr = owned[aid][1]
                        # only the title pass is title-only by design: in every
                        # other pass a lengthless match anchors nothing (§2.1)
                        nm = (len(m["recs"]) if label == "title" else m["timed"]) if m else 0
                        floor = min(minm, ntr) if cap else minm
                        if m and nm >= floor and nm / ntr >= frac:
                            resolved[aid] = {**m, "matched": nm, "pass": label, "key": key}
                            pending.discard(aid)
                # RG once over the verified albums — decoupled from the verifying pass
                if resolved:
                    # edition-stripped titles for the RG name gate (single source of
                    # truth = release_match_key; SQL can't strip the edition word list)
                    cur.execute("DROP TABLE IF EXISTS _abase")
                    cur.execute("CREATE TEMP TABLE _abase (album_id text PRIMARY KEY, base text)")
                    psycopg2.extras.execute_values(cur,
                        "INSERT INTO _abase (album_id, base) VALUES %s",
                        [(aid, release_match_key(owned[aid][0])) for aid in resolved])
                    cur.execute("SET pg_trgm.similarity_threshold = %s", (_RG_SIM,))
                    cur.execute(_RG_SQL, {"artist": str(artist_id), "albums": list(resolved)})
                    rg = {r["album_id"]: (r["rg_mbid"], r["rel_mbid"]) for r in cur.fetchall()}
                    for aid, r in resolved.items():
                        r["rg"], r["rel"] = rg.get(aid, (None, None))
                    # The recordings again, the album's group first (§12.7), under
                    # the tolerances of the pass that verified it: which of a
                    # track's candidates is picked moves, and the group's own
                    # tracks are candidates too (CANON-COST-2 §3.2) — a track no
                    # recording of the artist's fitted may take its group's.
                    grouped = {aid: r for aid, r in resolved.items() if r["rg"]}
                    if grouped:
                        psycopg2.extras.execute_values(cur, "INSERT INTO _agroup VALUES %s",
                                                       [(aid, r["rg"]) for aid, r in grouped.items()])
                        cur.execute(_GTRACKS_FILL_SQL)
                        cur.execute("ANALYZE _gtracks")
                        for key in {r["key"] for r in grouped.values()}:
                            dur, fdur, sim = key
                            albums = [aid for aid, r in grouped.items() if r["key"] == key]
                            cur.execute("SET pg_trgm.similarity_threshold = %s", (sim,))
                            cur.execute(_MATCH_SQL, {"artist": str(artist_id), "albums": albums,
                                                     "durtol": dur, "fdurtol": fdur})
                            for aid, m in _group(cur.fetchall()).items():
                                grouped[aid].update(recs=m["recs"], amb=m["amb"])
            finally:
                cur.execute("RESET pg_trgm.similarity_threshold")  # don't leak to the pool
                cur.execute("DROP TABLE IF EXISTS _recs")
                cur.execute("DROP TABLE IF EXISTS _abase")
                cur.execute(_AGROUP_DROP)

    albums = []
    for aid, (title, ntr) in owned.items():
        r = resolved.get(aid)
        albums.append({
            "album_id": aid, "title": title, "ntracks": ntr,
            "matched": r["matched"] if r else 0,
            "rg_mbid": r["rg"] if r else None,
            "release_mbid": r["rel"] if r else None,
            "artist_mbid": max(r["amb"], key=r["amb"].get) if (r and r["amb"]) else None,
            "recordings": r["recs"] if r else {},
            "verified": bool(r), "pass": r["pass"] if r else None,
        })
    artist_mbids = sorted({a["artist_mbid"] for a in albums if a["artist_mbid"]})
    return {"artist_id": str(artist_id), "name": name,
            "albums": albums, "artist_mbids": artist_mbids}


def apply_artist(artist_id, name: str, plan: dict = None) -> dict:
    """Persist a resolve plan (materialize, increment 1): albums.musicbrainz_id (RG)
    + album_artists.mbid + media_files.recording_mbid + artist_mbids + track_mbids.
    Atomic per artist, idempotent (overwrites / ON CONFLICT DO NOTHING). Unique-PK
    collisions (an MBID already held by another artist/song) are SKIPPED here —
    they are the merge worklist for the structural pass (increment 2: merge +
    rename to MB-canonical). No rename/merge in this pass."""
    plan = plan or resolve_artist(artist_id, name)
    aid = str(artist_id)
    checked = confirm.required()
    st = {"albums": 0, "album_artists": 0, "files": 0, "artist_mbids": 0, "track_mbids": 0}
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                for a in plan["albums"]:
                    if not a["verified"]:
                        continue
                    # always set (incl NULL) so re-apply clears a wrong/comp RG
                    cur.execute("UPDATE albums SET musicbrainz_id=%s, mb_match_confidence=%s "
                                "WHERE id=%s",
                                (a["rg_mbid"],
                                 'overlap_verified' if a["rg_mbid"] else None,
                                 a["album_id"]))
                    if a["rg_mbid"]:
                        st["albums"] += cur.rowcount
                    if a["release_mbid"] and checked:
                        # The release that covered the album: kept on every copy
                        # of it that names no release of this group yet — the
                        # evidence a node without the dump re-checks.
                        cur.execute("""UPDATE album_variants av SET release_mbid = %(rel)s
                                       WHERE av.album_id = %(al)s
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
                        for table in ("media_files", "hqp_library_files"):
                            cur.execute(f"UPDATE {table} f SET recording_mbid=%s "
                                        "FROM album_variants av WHERE f.album_variant_id=av.id "
                                        "AND av.album_id=%s AND f.track_id=%s",
                                        (rec, a["album_id"], tid))
                            st["files"] += cur.rowcount
                        cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, "
                                    "confidence, matcher_version) VALUES (%s,%s,'overlap_verified',%s) "
                                    + _LOCAL_BINDING_WINS, (rec, tid, MATCHER_VERSION))
                        st["track_mbids"] += cur.rowcount
                bound = [t for a in plan["albums"] if a["verified"] for t in a["recordings"]]
                if bound:
                    cur.execute(_PRUNE_STALE_BINDINGS, {"tracks": bound})
                    st["track_mbids_pruned"] = cur.rowcount
                for mbid in plan["artist_mbids"]:
                    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                                "VALUES (%s,%s,'overlap_verified') "
                                "ON CONFLICT (mbid) DO NOTHING", (mbid, aid))
                    st["artist_mbids"] += cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    return st


def canonicalize_trackonly(artist_id, name: str) -> dict:
    """Track-centric canon — resolve + materialize for an artist with no owned
    albums. Oracle-validated on the legacy set (17/17 correct when assigned, 0
    wrong). Gates: dominant artist must carry >=60% of the matched tracks, and a
    single lone match counts only when it is an EXACT title hit (a lone fuzzy hit
    proves nothing). Materializes artist_mbids + media_files.recording_mbid +
    track_mbids for the dominant artist's tracks; albums/RG don't apply here."""
    cand_mbids = _unrefuted(artist_id, _candidates(name))
    st = {"total": 0, "matched": 0, "artist_mbid": None, "files": 0}
    if not cand_mbids:
        return st
    aid = str(artist_id)
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("DROP TABLE IF EXISTS _recs")
                cur.execute(_RECS_SQL, {"cands": cand_mbids})
                cur.execute("CREATE INDEX ON _recs (rname)")
                cur.execute("CREATE INDEX ON _recs USING gin (rname gin_trgm_ops)")
                cur.execute("SET pg_trgm.similarity_threshold = 0.55")
                cur.execute(_TRACK_MATCH_SQL,
                            {"artist": aid, "strip": _TRACK_STRIP, "durtol": _TRACK_DURTOL})
                hits = cur.fetchall()
                cur.execute("""
                    SELECT count(DISTINCT ta.track_id) AS n FROM track_artists ta
                    WHERE ta.artist_id = %s::uuid AND ta.role = 'primary'
                """, (aid,))
                st["total"] = cur.fetchone()["n"]
                st["matched"] = len(hits)

                counts: dict = {}
                for h in hits:
                    counts[h["artist_mbid"]] = counts.get(h["artist_mbid"], 0) + 1
                dom = max(counts, key=counts.get) if counts else None
                dom_hits = [h for h in hits if h["artist_mbid"] == dom]
                ok = (dom is not None
                      and len(dom_hits) * 10 >= 6 * len(hits)        # >=60% dominance
                      and (len(dom_hits) > 1 or dom_hits[0]["exact"]))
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
                    # of a grouped album its group's own (_TRACK_STAMP_SQL)
                    for h in dom_hits:
                        for table in ("media_files", "hqp_library_files"):
                            cur.execute(_TRACK_STAMP_SQL[table],
                                        {"rec": h["rec_mbid"], "track": h["track_id"],
                                         "hit_exact": h["exact"], "dom": dom,
                                         "strip": _TRACK_STRIP, "durtol": _TRACK_DURTOL})
                            st["files"] += cur.rowcount
                    # this node's bindings the stamps just moved away from
                    # (CANON-CLASSICAL-DESIGN §5.2, as apply_artist prunes)
                    cur.execute(_PRUNE_STALE_BINDINGS, {"tracks": [h["track_id"] for h in dom_hits]})
                    st["track_mbids_pruned"] = cur.rowcount
                    # and binds what its files now carry under this matcher —
                    # restating its own rows of an older one, as apply_artist
                    # does (bind_owned_recordings never restates the node's own)
                    for table in ("media_files", "hqp_library_files"):
                        cur.execute(f"""
                            INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version)
                            SELECT DISTINCT ON (f.recording_mbid) f.recording_mbid, f.track_id,
                                   'overlap_verified', %(mv)s
                              FROM {table} f
                             WHERE f.track_id = ANY(%(tracks)s::uuid[]) AND f.recording_mbid IS NOT NULL
                               {_NOT_POSITIONAL.format(f="f")}
                             ORDER BY f.recording_mbid, f.track_id""" + _LOCAL_BINDING_WINS,
                                    {"tracks": [h["track_id"] for h in dom_hits], "mv": MATCHER_VERSION})
                # inside the txn on purpose: commit clears them; a rollback
                # reverts the SET and the temp table along with the work
                cur.execute("RESET pg_trgm.similarity_threshold")
                cur.execute("DROP TABLE IF EXISTS _recs")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    if not st["artist_mbid"]:
        return st

    # Identity step. The mbid PK is one-MB-entity-one-artist: if another local row
    # already holds dom (a name-variant of the same entity — "UR" vs "Underground
    # Resistance"), plain INSERT silently no-ops and the artist stays orphaned. So
    # converge onto the MB-canonical name: rename (or merge into the holder, which
    # recanonicalize does when the canonical UUID exists) and re-point the mbid.
    canonical = (confirm.mb_name(st["artist_mbid"]) if confirm.required() else
                 db_query("SELECT name FROM mb_artist WHERE gid = %(g)s",
                          {"g": st["artist_mbid"]})[0]["name"])
    db = SessionLocal()
    try:
        canon_id = aid
        if str(artist_uuid(canonical)) != aid:
            canon_id = recanonicalize_artist(db, aid, canonical)
            st["canonical"] = canonical
        db.execute(_sql(
            "INSERT INTO artist_mbids (mbid, artist_id, confidence) "
            "VALUES (:m, :a, 'overlap_verified') "
            "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id"),
            {"m": st["artist_mbid"], "a": canon_id})
        db.commit()
    finally:
        db.close()
    # track_mbids re-derived from the stamped files: track UUIDs may have just
    # moved in the rename/merge, the files' track_id followed by CASCADE.
    bind_owned_recordings(canon_id)
    return st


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
    its row twice in one statement, which PostgreSQL refuses."""
    db_execute("""
        INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version)
        SELECT DISTINCT ON (mf.recording_mbid)
               mf.recording_mbid, mf.track_id, 'overlap_verified'::mb_match_confidence, %(mv)s
        FROM owned_files mf
        JOIN track_artists ta ON ta.track_id = mf.track_id AND ta.role = 'primary'
        WHERE ta.artist_id = %(a)s::uuid AND mf.recording_mbid IS NOT NULL
        ORDER BY mf.recording_mbid, mf.track_id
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
            # preserve every involved artist's MBIDs (namesake MBIDs survive the merge)
            keep = [r[0] for r in db.execute(_sql(
                "SELECT DISTINCT mbid::text FROM artist_mbids WHERE artist_id::text = ANY(:ids)"),
                {"ids": ids}).fetchall()]
            for aid in ids:
                recanonicalize_artist(db, aid, canonical)
            canon_id = str(artist_uuid(canonical))
            for m in (set(keep) | {target}) - ({mbid} if target != mbid else set()):
                db.execute(_sql("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                                "VALUES (:m, :a, 'overlap_verified') "
                                "ON CONFLICT (mbid) DO UPDATE SET artist_id = :a"),
                           {"m": m, "a": canon_id})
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
    r"\s*[\(\[]\s*(?:left|right|side\s*[a-d]|disc|disk|cd|lp)\s*\.?\s*\d*\s*[\)\]]\s*$",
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


# Two files of one track read from two copies: the same slot, or the same
# length give or take a lead-in.
_CREDIT_LENGTH_TOLERANCE = 3.0


def fold_credit_duplicates(dry_run: bool = True, artist_ids: list = None) -> dict:
    """Two owned track rows of one album whose titles differ only by a
    featuring credit — "Eyesdown (feat. Andreya Triana)" / "Eyesdown ft.
    Andreya Triana" / "Eyesdown", the tagger's habit MB keeps off the title
    — are one track read from two copies of the album (a rip here and the
    HQPlayer's reading of another, 2026-09-28): fold them into one row.
    _update_track_uuid moves the loser's files, listens, analysis and
    slots. Evidence: the rows never share a variant (a folder holding
    "X (feat. A)" and "X (feat. B)" holds two tracks), and a file of each
    sits at the same slot or within a few seconds of length — a guest
    version of a different length stays its own track. Keeper: the one rule
    of both folds (_keeper) — never which row came first, which differs from
    node to node. Per-album commit; artist_ids scopes to those primary
    artists."""
    st = {"groups": 0, "merged": 0, "vetoed": 0, "unproven": 0}
    scope = ""
    params: dict = {"pat": _FEAT_PATTERN, "tol": _CREDIT_LENGTH_TOLERANCE}
    if artist_ids is not None:
        if not artist_ids:
            return st
        scope = """WHERE av.album_id IN (SELECT aa.album_id FROM album_artists aa
                                      WHERE aa.role = 'primary' AND aa.artist_id::text = ANY(%(ids)s))"""
        params["ids"] = [str(a) for a in artist_ids]
    rows = db_query(f"""
        WITH f AS (
            SELECT av.album_id::text AS album_id, av.id AS variant_id, x.track_id::text AS track_id,
                   x.duration_seconds, x.disc_number, x.track_number, x.location
            FROM (SELECT track_id, album_variant_id, duration_seconds, disc_number, track_number,
                         'local'::text AS location FROM media_files
                  UNION ALL
                  SELECT track_id, album_variant_id, duration_seconds, disc_number, track_number,
                         'hqplayer' FROM hqp_library_files) x
            JOIN album_variants av ON av.id = x.album_variant_id
            {scope}
        ),
        k AS (
            SELECT f.*, t.title, t.created_at,
                   regexp_replace(lower(btrim(t.title)), %(pat)s, '') AS key,
                   EXISTS (SELECT 1 FROM track_mbids tm WHERE tm.track_id = f.track_id::uuid) AS bound
            FROM f JOIN tracks t ON t.id = f.track_id::uuid
        ),
        g AS (SELECT album_id, key FROM k GROUP BY album_id, key HAVING count(DISTINCT track_id) > 1)
        SELECT k.* FROM k JOIN g USING (album_id, key)
        ORDER BY k.album_id, k.key, k.created_at, k.track_id
    """, params)
    groups: dict = {}
    for r in rows:
        groups.setdefault((r["album_id"], r["key"]), []).append(r)
    names = _recording_names(sorted({r["track_id"] for r in rows})) if groups else {}
    db = SessionLocal()
    try:
        for (album_id, key), files in groups.items():
            st["groups"] += 1
            per_variant: dict = {}
            for r in files:
                per_variant.setdefault(r["variant_id"], set()).add(r["track_id"])
            if any(len(s) > 1 for s in per_variant.values()):
                st["vetoed"] += 1
                continue
            tracks: dict = {}
            for r in files:
                tracks.setdefault(r["track_id"], []).append(r)
            keeper = _keeper({t: fs[0]["title"] for t, fs in tracks.items()}, names)
            for loser, lfiles in tracks.items():
                if loser == keeper:
                    continue
                proven = any(
                    (kf["disc_number"], kf["track_number"]) == (lf["disc_number"], lf["track_number"])
                    and kf["track_number"] is not None
                    or (kf["duration_seconds"] and lf["duration_seconds"]
                        and abs(float(kf["duration_seconds"]) - float(lf["duration_seconds"]))
                        <= _CREDIT_LENGTH_TOLERANCE)
                    for kf in tracks[keeper] for lf in lfiles)
                if not proven:
                    st["unproven"] += 1
                    logger.info("credit fold unproven on album %s: %r vs %r", album_id,
                                lfiles[0]["title"], tracks[keeper][0]["title"])
                    continue
                st["merged"] += 1
                if dry_run:
                    logger.info("[dry] track %s %r -> fold into %s %r (album %s)", loser,
                                lfiles[0]["title"], keeper, tracks[keeper][0]["title"], album_id)
                    continue
                logger.info("track %s %r folded into %s %r (album %s)", loser, lfiles[0]["title"],
                            keeper, tracks[keeper][0]["title"], album_id)
                try:
                    _update_track_uuid(db, loser, keeper)
                    db.commit()
                except Exception as e:
                    db.rollback()
                    st["merged"] -= 1
                    logger.error("credit fold failed for track %s: %s", loser, e)
    finally:
        db.close()
    return st


def _recording_names(track_ids) -> dict:
    """{track: MusicBrainz's names of the recordings its files are bound to}
    (the dump's rows or a slice's): what the keeper rule reads, by the
    recordings' MBIDs (uq_mb_recording_gid)."""
    out: dict = {}
    if not track_ids:
        return out
    for r in db_query("""
        WITH g AS (SELECT DISTINCT x.track_id::text AS track_id, x.recording_mbid AS gid
                     FROM (SELECT track_id, recording_mbid FROM media_files
                           UNION ALL SELECT track_id, recording_mbid FROM hqp_library_files) x
                    WHERE x.track_id = ANY(%(t)s::uuid[]) AND x.recording_mbid IS NOT NULL)
        SELECT g.track_id, r.name FROM g JOIN mb_recording r ON r.gid = g.gid""",
            {"t": list(track_ids)}):
        out.setdefault(r["track_id"], set()).add(r["name"])
    return out


def _keeper(titles: dict, names: dict) -> str:
    """Which of tracks folded into one keeps its id ({track id: title},
    {track id: MusicBrainz's names of its recordings}, _recording_names) —
    the one rule of every fold
    (CANON-TRACKS-1 §3.2, F2), the same on every node that holds them: the
    one track whose title is a name of its recording ("Music for 18
    Musicians: Section I" over the box's "Section I"), else, where none is
    or two are, the smallest uuid. Never which row came first: a node's
    created_at is its own."""
    from canon.occurrence import folded
    wanted = {folded(n) for t in titles for n in names.get(t, ())}
    named = [t for t, title in titles.items() if folded(title) in wanted]
    return named[0] if len(named) == 1 else min(titles)


# Two owned tracks are one performance (CANON-TRACKS-1 §3.1, B-134) when a
# file of each is one material with the other (lengths within 2 s, and their
# own prints alike) and a word says they are the same thing: MusicBrainz's —
# a file of each bound to one recording — or the album's — a file of each at
# one position of two copies of one album, their titles alike once folded
# (canon.occurrence.titled_alike). A print alone is no such word: a vocal
# and an instrumental edition of one album are one material at two of their
# positions. Two positions of one copy never fold.
_TWIN_LENGTH_TOLERANCE = 2.0

_TWIN_PAIRS_SQL = """
    WITH f AS MATERIALIZED (
        SELECT x.track_id, x.album_variant_id AS v, av.album_id,
               coalesce(x.disc_number, 1) AS d, x.track_number AS n,
               x.duration_seconds::float AS dur, x.recording_mbid AS rec
          FROM (SELECT track_id, album_variant_id, disc_number, track_number, duration_seconds,
                       recording_mbid FROM media_files
                UNION ALL
                SELECT track_id, album_variant_id, disc_number, track_number, duration_seconds,
                       recording_mbid FROM hqp_library_files) x
          JOIN album_variants av ON av.id = x.album_variant_id
         WHERE av.absent_since IS NULL AND x.duration_seconds IS NOT NULL),
    a AS MATERIALIZED (
        SELECT * FROM f
         WHERE (%(tracks)s::uuid[] IS NULL OR f.track_id = ANY(%(tracks)s::uuid[]))
           AND (%(artists)s::uuid[] IS NULL OR f.track_id IN (
                SELECT ta.track_id FROM track_artists ta
                 WHERE ta.role = 'primary' AND ta.artist_id = ANY(%(artists)s::uuid[])))),
    -- two equi-joins, each its own hash join: one recording, or one place
    p AS (
        SELECT a.track_id AS x, b.track_id AS y, TRUE AS one_recording, FALSE AS one_place
          FROM a JOIN f b ON b.rec = a.rec
         WHERE b.track_id <> a.track_id AND b.v <> a.v AND abs(a.dur - b.dur) <= %(tol)s
        UNION ALL
        SELECT a.track_id, b.track_id, FALSE, TRUE
          FROM a JOIN f b ON b.album_id = a.album_id AND b.d = a.d AND b.n = a.n
         WHERE b.track_id <> a.track_id AND b.v <> a.v AND abs(a.dur - b.dur) <= %(tol)s)
    SELECT least(x, y)::text AS ta, greatest(x, y)::text AS tb,
           bool_or(one_recording) AS one_recording, bool_or(one_place) AS one_place
      FROM p GROUP BY 1, 2
"""


def fold_copy_twins(dry_run: bool = False, artist_ids: list = None, track_ids: list = None) -> dict:
    """Fold the owned tracks that are one performance (above) into one — a
    copy of a box's disc beside its album, a compilation of the same master
    beside the album — by _update_track_uuid (files, listens, slots,
    bindings, the better analysis), the keeper by _keeper. Scoped to the
    tracks of `artist_ids` (the canon's pass) or to `track_ids` (the sonic
    pass that just gave them a print); neither, the whole library (the data
    step). A pair one side of which holds no print of its own waits for its
    analysis; a group that would put two positions of one copy on one track,
    or one title of two places in their tracklists, is left as it is
    (canon.occurrence would undo it). Idempotent: a folded pair is one
    track. Per group commit."""
    from canon.occurrence import copy_root, titled_alike
    from desktop.p2p.material import same_material
    st = {"pairs": 0, "groups": 0, "merged": 0, "apart": 0, "waiting": 0, "vetoed": 0}
    if (artist_ids is not None and not artist_ids) or (track_ids is not None and not track_ids):
        return st
    pairs = db_query(_TWIN_PAIRS_SQL, {
        "tracks": [str(t) for t in track_ids] if track_ids is not None else None,
        "artists": [str(a) for a in artist_ids] if artist_ids is not None else None,
        "tol": _TWIN_LENGTH_TOLERANCE})
    if not pairs:
        return st
    st["pairs"] = len(pairs)
    involved = sorted({p["ta"] for p in pairs} | {p["tb"] for p in pairs})
    rows = db_query("SELECT id::text AS id, title, occurrence FROM tracks WHERE id = ANY(%(t)s::uuid[])",
                    {"t": involved})
    titles = {r["id"]: r["title"] for r in rows}
    occurrence = {r["id"]: r["occurrence"] for r in rows}
    prints: dict = {}
    for r in db_query("""SELECT track_id::text AS track_id, chromaprint, duration_seconds
                           FROM analysis_sources
                          WHERE NOT imported AND track_id = ANY(%(t)s::uuid[])""", {"t": involved}):
        prints.setdefault(r["track_id"], []).append((r["chromaprint"], r["duration_seconds"]))
    # a copy as the occurrence reads one: a folder or its sibling disc folders
    copies: dict = {}
    for r in db_query("""SELECT DISTINCT x.track_id::text AS track_id, av.album_id::text AS album_id,
                                av.directory_path, av.hqp_endpoint_id
                           FROM (SELECT track_id, album_variant_id FROM media_files
                                 UNION ALL SELECT track_id, album_variant_id FROM hqp_library_files) x
                           JOIN album_variants av ON av.id = x.album_variant_id
                          WHERE x.track_id = ANY(%(t)s::uuid[])""", {"t": involved}):
        copies.setdefault(r["track_id"], set()).add(
            (r["album_id"], copy_root(r["directory_path"]), r["hqp_endpoint_id"]))
    root = {t: t for t in involved}

    def find(t):
        while root[t] != t:
            root[t] = root[root[t]]
            t = root[t]
        return t

    for p in pairs:
        a, b = p["ta"], p["tb"]
        if not (p["one_recording"] or (p["one_place"] and titled_alike(titles[a], titles[b]))):
            st["apart"] += 1
            continue
        if a not in prints or b not in prints:
            st["waiting"] += 1
            continue
        if not any(same_material(x[0], x[1], y[0], y[1]) for x in prints[a] for y in prints[b]):
            st["apart"] += 1
            continue
        root[find(a)] = find(b)
    groups: dict = {}
    for t in involved:
        groups.setdefault(find(t), []).append(t)
    folding = [m for m in groups.values() if len(m) > 1]
    names = _recording_names([t for m in folding for t in m])
    db = SessionLocal()
    try:
        for members in folding:
            st["groups"] += 1
            held = [v for t in members for v in copies.get(t, ())]
            places = {}
            for t in members:
                places.setdefault(normalize(titles[t]), set()).add(occurrence[t])
            if len(held) != len(set(held)) or any(len(k) > 1 for k in places.values()):
                # two positions of one copy, or one title at two places (the
                # second "Pulses" of an album and a compilation's first): the
                # occurrence would move one of them off the keeper again
                st["vetoed"] += 1
                logger.info("copy twins %s: two places of one tracklist — left apart", members)
                continue
            keeper = _keeper({t: titles[t] for t in members}, names)
            losers = [t for t in members if t != keeper]
            for loser in losers:
                logger.info("%strack %s %r is one performance with %s %r — folded",
                            "[dry] " if dry_run else "", loser, titles[loser], keeper, titles[keeper])
            if dry_run:
                st["merged"] += len(losers)
                continue
            try:
                for loser in losers:
                    _update_track_uuid(db, loser, keeper)
                db.commit()
                st["merged"] += len(losers)
            except Exception as e:
                db.rollback()
                logger.error("copy twins: the fold of %s into %s failed: %s", losers, keeper, e)
    finally:
        db.close()
    if st["merged"]:
        logger.info("copy twins folded: %s", st)
    return st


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


def _group_editions(variants: list) -> list:
    """Cluster variants into editions: same matched release, OR the same
    tracks (one set of track identities within a release group is one
    edition — the recording stamps of two copies can disagree where MB binds
    a title to several recordings), OR near-identical tracklist (drift /
    different-tag true rips), OR a bare disc/channel marker apart (a
    multi-disc edition). Returns lists of variants."""
    parent = list(range(len(variants)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(variants)):
        for j in range(i + 1, len(variants)):
            a, b = variants[i], variants[j]
            # Identical scan tag = the same edition by the user's own labelling —
            # the decisive signal (matching runs AFTER grouping, so rel isn't known
            # here; this is what folds 3 rips tagged "X (Deluxe)" into one edition).
            same_raw = (a["raw_title"].strip() != ""
                        and a["raw_title"].strip().lower() == b["raw_title"].strip().lower())
            same_tracks = bool(a["tracks"]) and a["tracks"] == b["tracks"]
            # Recordings only when BOTH sides are well stamped (_best_release's
            # rule): one shared stamp on a sparsely stamped variant read as a
            # 1.0 match and folded a single into an album (2026-09-27).
            jac = _jaccard(a["recs"], b["recs"]) if (_well_stamped(a) and _well_stamped(b)) \
                else _jaccard(a["titles"], b["titles"])
            disc = (_disc_base(a["raw_title"]) == _disc_base(b["raw_title"])
                    and (_CHANNEL_DISC_RE.search(a["raw_title"])
                         or _CHANNEL_DISC_RE.search(b["raw_title"])))
            if same_raw or same_tracks or jac >= _EDITION_SAME_MIN or disc:
                parent[find(i)] = find(j)

    groups: dict = {}
    for i, v in enumerate(variants):
        groups.setdefault(find(i), []).append(v)
    return list(groups.values())


def _cluster_rg(album_id: str) -> str:
    """The release-group MBID of any owned sibling edition of this album (its
    cluster), so a scattered NULL-rg edition can attach to the group MB rejected
    on name/status grounds. None when no sibling carries an RG."""
    ids = release_group_cluster(album_id)
    rows = db_query("""
        SELECT musicbrainz_id::text AS mb FROM albums
        WHERE id = ANY(%(i)s::uuid[]) AND musicbrainz_id IS NOT NULL
        LIMIT 1
    """, {"i": ids}) if ids else []
    return rows[0]["mb"] if rows else None


def _album_is_owned(db, album_id: str) -> bool:
    return db.execute(_sql("SELECT 1 FROM album_variants WHERE album_id = :a LIMIT 1"),
                      {"a": album_id}).fetchone() is not None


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


def _same_edition_twin(db, album_id: str, rg: str, bare_id: str, variants: list):
    """Another owned row of this release group that holds the SAME edition
    as this row (_rows_one_edition over the rows' whole content) — the row
    this one is a copy of: a rip tagged a little differently, a per-disc
    split, or the HQPlayer's reading of the same folder's tags (the same
    files over a share, 2026-09-27). Two rows of one edition are one album,
    never "X" and "X (Alt)"; a row with MORE content (a bonus disc) is a
    different edition and stays. Returns (loser, keeper): the row named for
    the release group keeps the identity, else the older row."""
    rows = db.execute(_sql("""
        SELECT a.id::text FROM albums a
        WHERE a.musicbrainz_id = :rg AND a.id <> :a
          AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id)
        ORDER BY a.created_at, a.id
    """), {"rg": rg, "a": album_id}).fetchall()
    mine = _row_fingerprint(variants)
    for (other,) in rows:
        others = _variant_fingerprints(other)
        if not others or not _rows_one_edition(mine, _row_fingerprint(others)):
            continue
        if album_id == bare_id:
            return other, album_id
        if other == bare_id:
            return album_id, other
        older = db.execute(_sql("""
            SELECT id::text FROM albums WHERE id IN (:a, :b) ORDER BY created_at, id LIMIT 1
        """), {"a": album_id, "b": other}).fetchone()[0]
        return (other, album_id) if older == album_id else (album_id, other)
    return None


def _split_album_editions(db, album_id: str, dry_run: bool, st: dict, rel_cache: dict,
                          waiting: set = None) -> None:
    """Resolve one owned album into editions and (unless dry_run) apply the split.

    A single-edition rg'd album just adopts the RG name (the old rename). A
    conflated album splits its differing-tracklist variants onto their own rows.
    A scattered NULL-rg album attaches to its cluster's RG when its content (or
    base title) proves membership. Each non-primary edition is named from its
    matched MB release; the primary (the bare-named release) keeps the RG name.

    On a node without the dump every one of those is re-made on MusicBrainz's
    answers first (_confirmed_group, _confirmed_edition): the album's tracks
    must match a release MusicBrainz files under the group, credited to the
    album's artist, and the titles written are MusicBrainz's. A premise that
    fails changes nothing; one waiting for an answer leaves the album as it is
    and its artist in `waiting`.
    """
    arow = db.execute(_sql("""
        SELECT a.musicbrainz_id::text, a.title, ar.name, ar.id::text
        FROM albums a
        JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary'
        JOIN artists ar ON ar.id = aa.artist_id
        WHERE a.id = :a
        ORDER BY ar.id LIMIT 1
    """), {"a": album_id}).fetchone()
    if not arow:
        return  # no primary artist → album UUID isn't recomputable; leave as-is
    rg, atitle, artist_name, artist_id = arow
    attaching = rg is None
    if attaching:
        rg = _cluster_rg(album_id)
        if not rg:
            return  # standalone album with no release group — nothing to do
    rgrow = db.execute(_sql("SELECT name FROM mb_release_group WHERE gid = :g"),
                       {"g": rg}).fetchone()
    if not rgrow or not rgrow[0]:
        return
    rg_name = rgrow[0]

    variants = _variant_fingerprints(album_id)
    if not variants:
        return
    asks = None
    if confirm.required():
        asks = mb_answers.Asks("owned_artist", artist_id, mb_answers.PRIORITY_OWNED)
        group = _confirmed_group(album_id, rg, artist_id, variants, rel_cache, asks)
        if group is confirm.WAIT or group is False:
            _album_waits(asks, artist_id, waiting, st)
            return
        rg_target, rg_name = group
    editions = _group_editions(variants)   # release-independent (recs / titles / disc)
    multi = len(editions) > 1
    rg_base = release_match_key(rg_name)
    bare_id = str(album_uuid(rg_name, artist_name))   # the standard-edition row
    # A lone edition that is another row's edition folds into it — the copy
    # becomes that album's variant — and the keeper is resolved afresh.
    if not multi and not attaching:
        twin = _same_edition_twin(db, album_id, rg, bare_id, variants)
        if twin and asks is not None:
            other = twin[0] if twin[1] == album_id else twin[1]
            other_artist = db.execute(_sql("""
                SELECT aa.artist_id::text FROM album_artists aa
                 WHERE aa.album_id = :a AND aa.role = 'primary' ORDER BY aa.artist_id LIMIT 1
            """), {"a": other}).scalar() or artist_id
            held = _confirmed_group(other, rg, other_artist, _variant_fingerprints(other),
                                    rel_cache, asks)
            if held is confirm.WAIT or held is False:
                _album_waits(asks, artist_id, waiting, st)
                return
        if twin:
            loser, keeper = twin
            st["merged"] += 1
            if dry_run:
                logger.info("[dry] %s -> fold into %s (same edition of RG %s)", loser, keeper, rg)
                return
            logger.info("album %s folded into %s (same edition of RG %s)", loser, keeper, rg)
            _update_album_uuid(db, loser, keeper)
            # An "Alt" label named a twin row, never a release: it means
            # nothing on a variant of the album it folded into.
            db.execute(_sql("UPDATE album_variants SET edition = NULL "
                            "WHERE album_id = :k AND edition ~ '^Alt( \\d+)?$'"), {"k": keeper})
            _split_album_editions(db, keeper, dry_run, st, rel_cache, waiting)
            return
    # A row needs an edition qualifier when it is NOT the plain standard album:
    # attaching (cluster-borrowed RG), a multi-edition split, OR a lone row whose
    # bare RG name is already owned by another edition (a split edition seen on its
    # own — without this it would rename back to bare and re-merge every run). The
    # qualifier always comes from the matched MB release, so the result is STABLE
    # across re-runs. A true single album takes the bare name and skips the fetch.
    bare_taken = (bare_id != album_id) and _album_is_owned(db, bare_id)
    needs_qualifier = attaching or multi or bare_taken

    if needs_qualifier:
        releases = _prep_releases(rg, rel_cache)
        for v in variants:
            rel, score = _best_release(v, releases)
            v["rel"] = rel if score >= _EDITION_MATCH_MIN else None
            if v["rel"] and asks is not None:
                v["rel"] = _confirmed_edition(v, v["rel"]["release_mbid"], rg_target, asks)
        if asks is not None and asks.waiting:
            _album_waits(asks, artist_id, waiting, st)
            return

    plan = []   # (canon_title, qualifier, variant_ids, release_mbid)
    used: set = set()
    for ed in editions:
        raw = ed[0]["raw_title"]
        matched = next((v["rel"] for v in ed if v["rel"]), None)
        if not needs_qualifier:
            qualifier = None   # true single-edition album → the bare RG name (no churn)
        else:
            # Membership is only uncertain for an attached (cluster-borrowed) RG or a
            # multi-edition variant that could be foreign content mis-tagged into the
            # album — gate those on a content match, the RG base as a title prefix, or
            # a bracket/dash edition suffix; a failing variant is left in place, never
            # minted as a junk edition. An already-rg'd single edition is trusted.
            if attaching or multi:
                rk = release_match_key(raw)
                if not (matched or rk == rg_base or rk.startswith(rg_base + " ")
                        or title_residual(raw, rg_name)):
                    st["anomalies"] += 1
                    logger.warning("edition anomaly on %s: variant %r not part of RG %r",
                                   album_id, raw, rg_name)
                    continue
            qualifier = simplify_edition_name(matched["name"] if matched else raw, rg_name)
        # The primary edition stays bare only when it owns the bare row; if another
        # row already holds it, this is a distinct edition and must keep a qualifier.
        if qualifier is None and bare_taken:
            qualifier = simplify_edition_name(matched["name"] if matched else raw, rg_name) or "Alt"
        canon = rg_name if qualifier is None else f"{rg_name} ({qualifier})"
        if canon in used:   # two distinct editions must not collapse back together
            qualifier = simplify_edition_name(matched["name"] if matched else raw, rg_name) or f"Alt {len(used)}"
            canon = f"{rg_name} ({qualifier})"
        used.add(canon)
        plan.append((canon, qualifier, [v["vid"] for v in ed],
                     matched["release_mbid"] if matched else None))

    # Skip pure no-ops: one edition already titled the RG name (the common case).
    if not plan or not (attaching or len(plan) > 1
                        or any(p[0] != atitle for p in plan)):
        return
    st["albums"] += 1
    if len(plan) > 1:
        st["editions_split"] += 1
    if attaching:
        st["attached"] += 1
    if dry_run:
        for canon, _q, vids, rel in plan:
            logger.info("[dry] %s -> edition %r (%d variants, rel=%s)",
                        album_id, canon, len(vids), rel)
        return

    if attaching:
        db.execute(_sql("UPDATE albums SET musicbrainz_id = :rg, "
                        "mb_match_confidence = 'overlap_verified' "
                        "WHERE id = :a AND musicbrainz_id IS NULL"),
                   {"rg": rg, "a": album_id})
    for canon, qualifier, vids, release_mbid in plan:
        if release_mbid:
            db.execute(_sql("UPDATE album_variants SET release_mbid = :r WHERE id = ANY(:v)"),
                       {"r": release_mbid, "v": vids})
        recanonicalize_album_variants(db, album_id, vids, canon, qualifier)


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
    binding is what is being checked. False when MusicBrainz's answers say
    otherwise, WAIT while they are missing — all of them asked in one round."""
    held = db_query_one("SELECT name FROM artists WHERE id = %(a)s::uuid", {"a": artist_id})
    mbids = [r["m"] for r in db_query("""
        SELECT DISTINCT mbid::text AS m FROM (
            SELECT mbid FROM album_artists WHERE album_id = %(al)s::uuid AND role = 'primary'
                                              AND mbid IS NOT NULL
            UNION SELECT mbid FROM artist_mbids WHERE artist_id = %(ar)s::uuid) x""",
                                      {"al": album_id, "ar": artist_id})]
    if held is None or not mbids or not variants:
        return False
    verdicts = {}
    for m in mbids:
        # A settled verdict is the artist's for the whole pass; a waiting one
        # is asked again so each album's asks name what it waits on.
        key = ("binding", artist_id, m)
        verdict = rel_cache.get(key, confirm.WAIT)
        if verdict is confirm.WAIT:
            verdict = confirm.binding(artist_id, held["name"], m, asks)
            if verdict is not confirm.WAIT:
                rel_cache[key] = verdict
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


def _confirmed_edition(v: dict, release_mbid: str, group_mbid: str, asks) -> object:
    """The release a variant was matched to, as MusicBrainz answers it — its
    own MBID and title — when MusicBrainz files it under the album's group and
    the variant's tracklist matches MusicBrainz's (recordings where the variant
    is well stamped, else titles). None otherwise, and while the answer is
    missing (the ask is then noted in `asks`)."""
    rel = confirm.release(release_mbid, asks)
    if rel is confirm.WAIT or not rel.known:
        return None
    if (rel.data.get("group") or {}).get("mbid") != group_mbid:
        return None
    tracks = rel.data["tracks"]
    score = (_jaccard(v["recs"], {t["recording"] for t in tracks if t["recording"]})
             if _well_stamped(v) else
             _jaccard(v["titles"], {_title_key(t["title"]) for t in tracks if t["title"]}))
    if score < _EDITION_MATCH_MIN:
        return None
    return {"name": rel.data["title"], "release_mbid": rel.mbid}


def apply_editions(dry_run: bool = True, artist_ids: list = None, waiting: set = None,
                   take_arriving: bool = True) -> dict:
    """APPLY increment 2b — resolve owned albums into editions.

    Supersedes the flat rename-to-RG: differing-tracklist variants wrongly
    collapsed as one album split onto their own rows (sharing the RG), scattered
    NULL-rg editions attach to their cluster's RG, and each edition is named from
    its matched MB release (the primary keeps the bare RG name) — while true rips
    (one tracklist) stay folded as the variants of an edition. Per-album commit
    (isolation: one pathological album can't abort the batch); reversible via
    album_variants.raw_title; local-only. artist_ids scopes to those primary
    artists; None = whole library. dry_run logs the plan without mutating."""
    db = SessionLocal()
    st = {"albums": 0, "editions_split": 0, "attached": 0, "anomalies": 0, "merged": 0}
    rel_cache: dict = {}
    try:
        sql = """
            SELECT DISTINCT a.id::text
            FROM albums a
            JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary'
            WHERE EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id)
        """
        params = {}
        if artist_ids is not None:
            if not artist_ids:
                return st
            sql += " AND aa.artist_id::text = ANY(:ids)"
            params["ids"] = [str(a) for a in artist_ids]
        album_ids = [r[0] for r in db.execute(_sql(sql), params).fetchall()]
        if not take_arriving:
            arriving = arriving_albums(album_ids)
            album_ids = [a for a in album_ids if a not in arriving]
        for album_id in album_ids:
            try:
                _split_album_editions(db, album_id, dry_run, st, rel_cache, waiting)
                db.commit() if not dry_run else db.rollback()
            except Exception as e:
                db.rollback()
                st["anomalies"] += 1
                logger.error("apply_editions failed for album %s: %s", album_id, e)
    finally:
        db.close()
    return st


def distill_album_residue(limit: int = None, dry_run: bool = True,
                          name_min: float = _RG_RESIDUE_NAME_MIN, take_arriving: bool = True) -> dict:
    """Algorithmic catcher for the NULL-rg owned-album residue.

    The main matcher (resolve_artist→_RG_SQL) leaves ~855 owned albums unbound:
    full albums ripped against a deluxe/multi-disc release (fail the bidirectional
    release-half gate) and thin fragments (too few tracks to cover half a release).
    Their artist is already canonized, so per artist we re-match each NULL-rg owned
    album against that artist's MB recordings (TEMP _recs, same scope as the main
    matcher) and bind the release-group whose edition-stripped name strongly matches
    the owned title — keeping owned-half coverage, dropping the release-half (the
    strong name + single-artist scope is the safety). Runs over ALL residue albums,
    not just cascade-verified ones, so albums the cascade never reached are caught
    too. Idempotent (residue-scoped UPDATE); dry_run reports without mutating."""
    arts = db_query("""
        SELECT DISTINCT aa.artist_id::text AS aid, ar.name
        FROM albums a
        JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary'
        JOIN artists ar ON ar.id=aa.artist_id
        WHERE a.musicbrainz_id IS NULL
          AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id=a.id)
          AND EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id=aa.artist_id)
        ORDER BY ar.name
    """)
    st = {"artists": 0, "residue": 0, "bound": 0, "examples": []}
    for art in arts:
        if limit and st["bound"] >= limit:
            break
        aid = art["aid"]
        mbids = [r["mbid"] for r in db_query(
            "SELECT mbid::text AS mbid FROM artist_mbids WHERE artist_id=%(a)s::uuid", {"a": aid})]
        resid = db_query("""
            SELECT a.id::text AS id, a.title FROM albums a
            JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary' AND aa.artist_id=%(a)s::uuid
            WHERE a.musicbrainz_id IS NULL
              AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id=a.id)
        """, {"a": aid})
        if not take_arriving:
            arriving = arriving_albums([r["id"] for r in resid])
            resid = [r for r in resid if r["id"] not in arriving]
        if not mbids or not resid:
            continue
        st["artists"] += 1
        st["residue"] += len(resid)
        title_by_id = {r["id"]: r["title"] for r in resid}
        with get_conn() as conn:
            conn.autocommit = True
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("DROP TABLE IF EXISTS _recs")
                cur.execute(_RECS_SQL, {"cands": mbids})
                cur.execute("CREATE INDEX ON _recs (rname)")
                cur.execute("CREATE INDEX ON _recs USING gin (rname gin_trgm_ops)")
                cur.execute("ANALYZE _recs")
                cur.execute("DROP TABLE IF EXISTS _abase")
                cur.execute("CREATE TEMP TABLE _abase (album_id text PRIMARY KEY, base text)")
                psycopg2.extras.execute_values(cur,
                    "INSERT INTO _abase (album_id, base) VALUES %s",
                    [(r["id"], release_match_key(r["title"])) for r in resid])
                cur.execute("SET pg_trgm.similarity_threshold = %s", (_RG_SIM,))
                cur.execute(_RG_RESIDUE_SQL,
                            {"artist": aid, "albums": list(title_by_id), "nmin": name_min})
                picks = cur.fetchall()
                try:
                    if not dry_run:
                        set_aa = mbids[0] if len(mbids) == 1 else None
                        for p in picks:
                            cur.execute("UPDATE albums SET musicbrainz_id=%s, "
                                        "mb_match_confidence='overlap_verified' "
                                        "WHERE id=%s AND musicbrainz_id IS NULL",
                                        (p["rg_mbid"], p["album_id"]))
                            if set_aa:
                                cur.execute("UPDATE album_artists SET mbid=%s WHERE album_id=%s "
                                            "AND artist_id=%s AND role='primary' AND mbid IS NULL",
                                            (set_aa, p["album_id"], aid))
                finally:
                    cur.execute("RESET pg_trgm.similarity_threshold")
                    cur.execute("DROP TABLE IF EXISTS _recs")
                    cur.execute("DROP TABLE IF EXISTS _abase")
        for p in picks:
            st["bound"] += 1
            if len(st["examples"]) < 80:
                st["examples"].append("%s — %r -> %r (sim=%.2f cov=%d/%d rel=%d)" % (
                    art["name"], title_by_id.get(p["album_id"], "?"), p["rgn"],
                    p["namesim"], p["owned_cov"], p["total"], p["rel_total"]))
    logger.info("distill_album_residue: %s",
                {k: v for k, v in st.items() if k != "examples"})
    return st


def album_rg_candidates(artist_id, album_ids, mbids=None, max_per_album: int = 12) -> dict:
    """Content-valid MB release-group candidates per owned album of a canonized artist —
    the RGs whose recordings overlap the album (owned-half; comps also pass the release-half),
    WITHOUT a name gate. Feeds the AI album tier, which picks the right RG among these when
    the algo's name gate couldn't (reworded / cross-script titles, ambiguous greatest-hits);
    the coverage filter is the safety, so a pick is always content-valid. Returns
    {album_id: [{rg_mbid, rgn, namesim, owned_cov, total, rel_total, is_comp}, ...]} ranked
    by coverage then name, capped at max_per_album."""
    aid = str(artist_id)
    if mbids is None:
        mbids = [r["mbid"] for r in db_query(
            "SELECT mbid::text AS mbid FROM artist_mbids WHERE artist_id=%(a)s::uuid", {"a": aid})]
    album_ids = [str(a) for a in album_ids]
    if not mbids or not album_ids:
        return {}
    titles = db_query("SELECT id::text AS id, title FROM albums WHERE id = ANY(%(i)s::uuid[])",
                      {"i": album_ids})
    out: dict = {}
    with get_conn() as conn:
        conn.autocommit = True
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("DROP TABLE IF EXISTS _recs")
            cur.execute(_RECS_SQL, {"cands": mbids})
            cur.execute("CREATE INDEX ON _recs (rname)")
            cur.execute("CREATE INDEX ON _recs USING gin (rname gin_trgm_ops)")
            cur.execute("ANALYZE _recs")
            cur.execute("DROP TABLE IF EXISTS _abase")
            cur.execute("CREATE TEMP TABLE _abase (album_id text PRIMARY KEY, base text)")
            psycopg2.extras.execute_values(cur,
                "INSERT INTO _abase (album_id, base) VALUES %s",
                [(t["id"], release_match_key(t["title"])) for t in titles])
            cur.execute("SET pg_trgm.similarity_threshold = %s", (_RG_SIM,))
            cur.execute(_RG_CANDIDATES_SQL, {"artist": aid, "albums": album_ids})
            rows = cur.fetchall()
            cur.execute("RESET pg_trgm.similarity_threshold")
            cur.execute("DROP TABLE IF EXISTS _recs")
            cur.execute("DROP TABLE IF EXISTS _abase")
    for r in rows:
        out.setdefault(r["album_id"], []).append(dict(r))
    for a in out:
        out[a].sort(key=lambda c: (-c["owned_cov"], -c["namesim"]))
        out[a] = out[a][:max_per_album]
    return out


def distill_album_coverage(limit: int = None, dry_run: bool = True,
                           take_arriving: bool = True) -> dict:
    """Content-only residue pass: bind the NULL-rg owned album that maps UNAMBIGUOUSLY to
    one studio release-group by tracklist alone — no name match needed. distill_album_residue
    needs an edition-stripped NAME match; this catches the cross-script / reworded studio
    albums it can't name (NIN 'Halo 28' = 'Hesitation Marks', Cyrillic titles), but ONLY on
    unambiguous evidence: a single dominant non-comp candidate that the owned album BOTH
    mostly-IS (owned_cov/total >= 0.8) and mostly-COVERS (owned_cov >= 0.5*rel_total, so the
    release isn't >2x the album), with no rival of equal coverage. That high bidirectional
    bar + non-comp + uniqueness is the safety the name gate otherwise gave: it rejects best-ofs
    binding onto one studio album (Freddie 'The Very Best' -> 'Mr Bad Guy', 10/18 = 0.56) and
    thin slices (a 4-track 'Two EPs' onto an 11-track debut). Idempotent; runs after the name
    pass, on what it left. Compilations and no-candidate albums (DJ-mix podcasts, not-in-MB)
    are the irreducible floor — left as residue."""
    arts = db_query("""
        SELECT DISTINCT aa.artist_id::text AS aid
        FROM albums a
        JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary'
        WHERE a.musicbrainz_id IS NULL
          AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id=a.id)
          AND EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id=aa.artist_id)
    """)
    st = {"artists": 0, "bound": 0, "examples": []}
    for art in arts:
        if limit and st["bound"] >= limit:
            break
        aid = art["aid"]
        albums = [r["id"] for r in db_query("""
            SELECT a.id::text AS id FROM albums a
            JOIN album_artists aa ON aa.album_id=a.id AND aa.role='primary' AND aa.artist_id=%(a)s::uuid
            WHERE a.musicbrainz_id IS NULL
              AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id=a.id)
        """, {"a": aid})]
        if not take_arriving:
            arriving = arriving_albums(albums)
            albums = [a for a in albums if a not in arriving]
        cands = album_rg_candidates(aid, albums) if albums else {}
        picks = {}   # album_id -> top candidate
        for alb, cs in cands.items():
            top = cs[0]   # already ranked by owned_cov, then name
            if top["is_comp"]:
                continue
            if top["owned_cov"] < 0.80 * top["total"]:            # owned-side: the album is mostly THIS release
                continue
            if top["owned_cov"] < 0.5 * top["rel_total"]:         # release-side: not a slice of a bigger thing
                continue
            # A content-ONLY bind (no name signal) needs enough matched tracks to be
            # unambiguous: 18/18 can't be coincidence, but 2 tracks coincidentally sit on
            # many releases, so a thin album with a different name ('Ride (Remixes)' -> 'New
            # Noise', sim 0) is unsafe. NOT a completeness gate (short albums are natural —
            # those with a matching name are already bound by the name pass); this is match
            # confidence under zero name corroboration. Thin albums bind only with some name.
            if top["owned_cov"] < 6 and top["namesim"] < 0.40:
                continue
            if len(cs) > 1 and cs[1]["owned_cov"] >= top["owned_cov"]:   # a rival ties → ambiguous, skip
                continue
            picks[alb] = top
        if not picks:
            continue
        st["artists"] += 1
        if not dry_run:
            mbids = [r["mbid"] for r in db_query(
                "SELECT mbid::text AS mbid FROM artist_mbids WHERE artist_id=%(a)s::uuid", {"a": aid})]
            set_aa = mbids[0] if len(mbids) == 1 else None
            with get_conn() as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    for alb, top in picks.items():
                        cur.execute("UPDATE albums SET musicbrainz_id=%s, "
                                    "mb_match_confidence='overlap_verified' "
                                    "WHERE id=%s AND musicbrainz_id IS NULL", (top["rg_mbid"], alb))
                        if set_aa:
                            cur.execute("UPDATE album_artists SET mbid=%s WHERE album_id=%s "
                                        "AND artist_id=%s AND role='primary' AND mbid IS NULL",
                                        (set_aa, alb, aid))
        for alb, top in picks.items():
            st["bound"] += 1
            if len(st["examples"]) < 80:
                t = db_query("SELECT title FROM albums WHERE id=%(i)s::uuid", {"i": alb})[0]["title"]
                st["examples"].append("%r -> %r (cov%d/%d rel=%d sim%.2f)" % (
                    t, top["rgn"], top["owned_cov"], top["total"], top["rel_total"], top["namesim"]))
    logger.info("distill_album_coverage: %s", {k: v for k, v in st.items() if k != "examples"})
    return st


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
              AND am.confidence <> 'name_exact'   -- name-only evidence never renames
              AND (SELECT count(*) FROM artist_mbids x WHERE x.artist_id = a.id) = 1
              {scope}
        """), params).fetchall()
        if checked:
            rows = _confirmed_renames(rows, waiting, dry_run)
        for aid, cur, canonical, _mbid in rows:
            # Skip case/normalize-only differences ("SATeN" -> "Saten"): normalize()
            # already collapses them to the same UUID, so there's nothing to converge
            # and recanonicalize would no-op anyway.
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
    recs = [r for alb in plan["albums"] for r in alb["recordings"].values()]
    top = db_query("""
        SELECT rec.artist_credit AS cid, ac.artist_count AS n
        FROM mb_recording rec JOIN mb_artist_credit ac ON ac.id = rec.artist_credit
        WHERE rec.gid = ANY(%(recs)s::uuid[])
          AND EXISTS (SELECT 1 FROM mb_artist_credit_name acn JOIN mb_artist a ON a.id = acn.artist
                       WHERE acn.artist_credit = rec.artist_credit AND a.gid = ANY(%(voted)s::uuid[]))
        GROUP BY rec.artist_credit, ac.artist_count
        ORDER BY count(*) DESC LIMIT 1
    """, {"recs": recs, "voted": plan["artist_mbids"]}) if recs else []
    if top:
        if top[0]["n"] >= 2:
            if confirm.required():
                tracks = {r: t for alb in plan["albums"] for t, r in alb["recordings"].items()}
                return _confirmed_credit_members(artist_id, name, top[0]["cid"], tracks)
            return [(m["name"], m["mbid"]) for m in db_query("""
                SELECT mba.name AS name, mba.gid::text AS mbid
                FROM mb_artist_credit_name acn JOIN mb_artist mba ON mba.id = acn.artist
                WHERE acn.artist_credit = %(c)s ORDER BY acn.position
            """, {"c": top[0]["cid"]})]
        return []   # content spoke and said single-artist credit → not a collab

    # Name fallback — no recordings matched that testify (tracks not in MB / on unmatched
    # compilations), so the credit can't testify. Deterministic name evidence
    # instead: the whole is NOT an mb_artist (guard above) AND every separator
    # part IS one (exact name/alias). Then the parts are the members, source
    # order = credit order (position 0 = primary). A part whose exact name is
    # ambiguous (several MB namesakes) still splits but gets NO mbid — identity
    # by name stays deterministic, the MBID waits for content evidence.
    # `; ` is MusicBrainz's own separator of a classical release's performer
    # list, and no band name carries one (CANON-CLASSICAL-DESIGN §4.1, D3)
    parts = [p.strip() for p in re.split(r' & | and | with | / |,|;', name) if p.strip()]
    if len(parts) < 2:
        return []
    # "Kaji, Meiko" is a REORDERED person ("Meiko Kaji"), not a collaboration —
    # a comma-only 2-part name whose swap is an MB artist OR ALIAS must not be
    # split (梶芽衣子 carries "Meiko Kaji" only as an alias, not the name).
    if (len(parts) == 2 and "," in name
            and not re.search(r" & | and | with | / |;", name)
            and db_query("""
                SELECT 1 FROM mb_artist WHERE lower(name) = lower(%(s)s)
                UNION ALL
                SELECT 1 FROM mb_artist_alias WHERE lower(name) = lower(%(s)s)
                LIMIT 1""", {"s": f"{parts[1]} {parts[0]}"})):
        return []
    members = []
    for p in parts:
        gids = sorted({r["gid"] for r in db_query("""
            SELECT a.gid::text AS gid FROM mb_artist a WHERE lower(a.name) = lower(%(p)s)
            UNION
            SELECT a.gid::text FROM mb_artist a
            JOIN mb_artist_alias al ON al.artist = a.id WHERE lower(al.name) = lower(%(p)s)
        """, {"p": p})})
        if not gids:
            return []   # any unknown part → don't split on name evidence
        members.append((p, gids))
    if confirm.required():
        return _confirmed_name_members(artist_id, members)
    return [(p, gids[0] if len(gids) == 1 else None) for p, gids in members]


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
    one artist MusicBrainz names by that part — its namesakes in the slice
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
    return [(part, next(iter(named))) for part, named in found]


def _split_collab(artist_id, name: str, members: list) -> tuple:
    """Split a collaboration into its MB credit members (primary = position 0),
    each stamped with its own MBID. Reuses the deterministic compound-split
    primitive (tracks move to the primary, members recorded in artist_members).
    Returns (primary_id, primary_name) so the caller re-resolves the primary's
    albums; the featured members carry no primary album, only their MBID."""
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
            db.execute(_sql("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                            "VALUES (:m, :a, 'overlap_verified') "
                            "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id"),
                       {"m": mmbid, "a": str(artist_uuid(mname))})
        db.commit()
        return str(artist_uuid(parts[0])), parts[0]
    finally:
        db.close()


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
        WHERE (a.name ~ ' & ' OR a.name ~ ', ' OR a.name ~ ' and '
               OR a.name ~ ' with ' OR a.name ~ ' / ' OR a.name ~ '; ')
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
                pid, pname = _split_collab(r["id"], r["name"], members)
                apply_artist(pid, pname)   # materialize the primary member's albums/MBID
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
        for r in rows:
            if r["id"] != canon_id:
                recanonicalize_artist(db, r["id"], canonical)   # merge + watermark
            else:
                db.execute(_sql("UPDATE artists SET last_mb_sync = now() WHERE id = :i"),
                           {"i": canon_id})
        db.execute(_sql(
            "INSERT INTO artist_mbids (mbid, artist_id, confidence) "
            "VALUES (:m, :a, 'name_exact') "
            "ON CONFLICT (mbid) DO UPDATE SET artist_id = EXCLUDED.artist_id"),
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
    artist holds (DO NOTHING) — name-only evidence stays humble. The uniqueness
    guard is the safety net against the legacy experiments' failure mode: a namesake
    collision (or an accent-collapse onto two entities) is skipped, not guessed."""
    if not artist_ids:
        return 0
    rows = db_query(f"""
        SELECT a.id::text AS id, a.name FROM artists a
        WHERE a.id::text = ANY(%(ids)s)
          AND NOT EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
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
                "ON CONFLICT (mbid) DO NOTHING RETURNING 1",
                {"m": gids[0], "a": r["id"]})
            n += len(ins)
    return n


def promote_name_exact() -> dict:
    """name_exact lifecycle (the other end of assign_name_exact): a name-derived
    MBID is upgraded to 'overlap_verified' once the artist's OWN tracks carry a
    recording_mbid credited to that same MBID — content has caught up with the name
    guess (later track stamps, or matches below the resolve coverage gate). This
    promotes a humble name-only mapping to the re-verifiable tier P2P trusts,
    without re-running the full resolve. Idempotent; runs each canon pass, so a
    name_exact mapping strengthens automatically as content accrues."""
    with get_conn() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            # From the artists' own files to their recordings by MBID
            # (uq_mb_recording_gid), never from the MBID to every recording its
            # credits name: read that way a pass walked every name_exact
            # artist's whole MusicBrainz catalogue (14 s, 1 GB on a dump node)
            # to promote nothing.
            cur.execute("""
                WITH owned AS MATERIALIZED (
                    SELECT DISTINCT am.artist_id, am.mbid, mf.recording_mbid
                      FROM artist_mbids am
                      JOIN track_artists ta ON ta.artist_id = am.artist_id
                      JOIN owned_files mf ON mf.track_id = ta.track_id
                     WHERE am.confidence = 'name_exact' AND mf.recording_mbid IS NOT NULL)
                UPDATE artist_mbids am SET confidence = 'overlap_verified'
                  FROM (SELECT DISTINCT o.artist_id, o.mbid
                          FROM owned o
                          JOIN mb_recording rec ON rec.gid = o.recording_mbid
                          JOIN mb_artist_credit_name acn ON acn.artist_credit = rec.artist_credit
                          JOIN mb_artist m ON m.id = acn.artist AND m.gid = o.mbid) p
                 WHERE am.artist_id = p.artist_id AND am.mbid = p.mbid
                   AND am.confidence = 'name_exact'
            """)
            return {"promoted": cur.rowcount}


# Every owned artist due again (its watermark cleared): what a change of the
# MB facts the canon decided on asks of the whole library — a dump arrived
# (mb_dump_load), the matcher changed (db_migrate's canon_classical_v1).
WAKE_OWNED_SQL = """UPDATE artists ar SET last_mb_sync = NULL
                     WHERE ar.last_mb_sync IS NOT NULL AND EXISTS (
                           SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                            WHERE ta.artist_id = ar.id AND ta.role = 'primary')"""

def canonicalize_pending(limit: int = None, artist_ids: list = None, woken=(),
                         take_arriving: bool = True) -> dict:
    """Incremental canon stage — the post-scan / post-import entry point. For every OWNED
    artist whose content is newer than its last canon (the `artists.last_mb_sync` watermark
    vs `owned_files.content_at` — a file here or one the HQPlayer holds, its import or a read that moved it): resolve + materialize (apply_artist) + scoped rename/edition-
    collapse, then merge any MBID collisions surfaced across the batch.

    MB-OPTIONAL — a NO-OP without the local dump (sync/enrich proceed on tier-3 deterministic
    names; MB never blocks). Idempotent: bumps last_mb_sync so a stable re-scan is free, and a
    crash mid-run leaves un-bumped artists to retry. On a node fed by slices, an artist the
    MB rows here name no candidate for, and whose name no slice has answered yet
    (mb_slice_queries.unanswered_artists), is decided by its files alone (the credit and copy
    folds) and by nothing of MusicBrainz's, and is left due — its watermark cleared if a wake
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
    (an explicit scan, the node's start) takes them as they are — with the
    artists that hold them, whose watermark the earlier pass stamped."""
    if not mb.LOCAL_DUMP:
        mb.refresh()   # the dump may have been loaded since this process started
        if not mb.LOCAL_DUMP:
            return {"skipped": "no local MB dump", "artists": 0}

    va = _canonicalize_va()   # cheapest layer first — drops VA rows out of pending
    if take_arriving and artist_ids is None:
        waiting_albums = arriving_albums(r["id"] for r in db_query("""
            SELECT DISTINCT av.album_id::text AS id FROM album_variants av
              JOIN media_files mf ON mf.album_variant_id = av.id
             WHERE mf.track_total IS NOT NULL OR mf.disc_total IS NOT NULL"""))
        if waiting_albums:
            woken = list(woken) + [r["a"] for r in db_query("""
                SELECT DISTINCT ta.artist_id::text AS a FROM track_artists ta
                  JOIN media_files mf ON mf.track_id = ta.track_id
                  JOIN album_variants av ON av.id = mf.album_variant_id
                 WHERE ta.role = 'primary' AND av.album_id = ANY(%(ids)s::uuid[])""",
                {"ids": list(waiting_albums)})]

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
        -- wakes it again: trg_albums_group_wakes_track_layer)
        ORDER BY NOT EXISTS (SELECT 1 FROM album_artists aa
                               JOIN album_variants av ON av.album_id = aa.album_id
                               JOIN owned_files f ON f.album_variant_id = av.id
                               JOIN track_artists ta2 ON ta2.track_id = f.track_id
                                AND ta2.artist_id = aa.artist_id AND ta2.role = 'primary'
                              WHERE aa.artist_id = ar.id AND aa.role = 'primary'),
                 ar.last_mb_sync NULLS FIRST, ar.name
        LIMIT %(lim)s
    """, {"lim": limit or 1_000_000,
          "ids": [str(a) for a in (artist_ids if artist_ids is not None else woken) or ()]})

    st = {"pending": len(pending), "artists": 0, "track_only": 0, "split": 0,
          "va": va, "errors": 0}
    done = []
    waiting: set = set()
    from desktop.p2p import mb_slice_queries
    with get_conn() as conn:
        unanswered = mb_slice_queries.unanswered_artists(conn, [a["id"] for a in pending])
    skipped = []
    # Worklist (not a flat for): a collaboration is split into its members, and the
    # primary member is re-queued so its albums resolve under the now-split identity.
    worklist = [(a["id"], a["name"]) for a in pending]
    seen = set()
    track_only = []
    while worklist:
        aid, aname = worklist.pop(0)
        if aid in seen:
            continue
        seen.add(aid)
        try:
            if aid in unanswered and not _unrefuted(aid, _candidates(aname)):
                skipped.append(aid)         # its facts are not here yet
                continue
            plan = resolve_artist(aid, aname, take_arriving=take_arriving)
            members = _collab_members(aid, aname, plan)
            if members is confirm.WAIT:
                waiting.add(aid)
                continue
            if members:
                primary = _split_collab(aid, aname, members)   # → (id, name) of pos-0
                st["split"] += 1
                worklist.append(primary)
                continue
            if not plan["albums"]:
                track_only.append((aid, aname))   # the track layer, after this pass's groups
                continue
            apply_artist(aid, aname, plan)   # materialize (reuses the resolve, atomic)
            done.append(aid)
            st["artists"] += 1
        except Exception as e:
            st["errors"] += 1
            logger.error("canon failed for %r: %s", aname, e)
    # After the cascade, over every copy it left unbound (CANON-CLASSICAL-
    # DESIGN §12.6 Q13); before the editions, which then name what it bound.
    # One transaction over every copy: a failure there is the pass's, logged
    # and counted as an artist's is, and never stops the bookkeeping below.
    from canon import positional
    try:
        st["positional"] = positional.run(waiting=waiting, take_arriving=take_arriving)
    except Exception as e:
        st["errors"] += 1
        logger.error("canon: the positional pass failed: %s", e)
    editions_for = list(dict.fromkeys(done + [a for a, _ in track_only]
                                      + st.get("positional", {}).pop("album_artists", [])))
    if editions_for:
        # scoped edition split + RG rename, the positional pass's albums' credit too
        apply_editions(dry_run=False, artist_ids=editions_for, waiting=waiting,
                       take_arriving=take_arriving)
    # The track-centric layer last: its per-file stamp reads the groups this
    # pass's album layer, positional pass and editions just set (CANON-COST-2
    # M2); a group set by a later pass wakes it again
    # (trg_albums_group_wakes_track_layer).
    for aid, aname in track_only:
        try:
            if canonicalize_trackonly(aid, aname).get("waiting"):
                waiting.add(aid)
            else:
                st["track_only"] += 1
            done.append(aid)
            st["artists"] += 1
        except Exception as e:
            st["errors"] += 1
            logger.error("canon failed for %r: %s", aname, e)
    st["unanswered"] = len(skipped)
    if skipped:
        # A skipped artist woken while stamped (its candidates refuted since)
        # is due again, so the slice pool asks its name
        db_execute("UPDATE artists SET last_mb_sync = NULL "
                   "WHERE id::text = ANY(%(ids)s) AND last_mb_sync IS NOT NULL", {"ids": skipped})
    # What the files alone decide is decided for the skipped artists too
    folded = done + skipped
    if folded:
        fold_credit_duplicates(dry_run=False, artist_ids=folded)   # one track read from two copies
        # one performance in two copies (CANON-TRACKS-1 §3): its failure is
        # the pass's, logged and counted, as the positional pass's is
        try:
            st["copy_twins"] = fold_copy_twins(dry_run=False, artist_ids=folded)
        except Exception as e:
            st["errors"] += 1
            logger.error("canon: the copy twins' fold failed: %s", e)
    if done:
        # the done artists' copies, read before a rename re-ids an artist
        copies = [r["v"] for r in db_query("""
            SELECT DISTINCT mf.album_variant_id AS v FROM owned_files mf
              JOIN track_artists ta ON ta.track_id = mf.track_id AND ta.role = 'primary'
             WHERE ta.artist_id = ANY(%(ids)s::uuid[])""", {"ids": done})]
        # watermark BEFORE merge: rename leaves artist ids intact, merge re-ids the rare
        # collision survivors (they simply re-canon next scan — idempotent, cheap)
        db_execute("UPDATE artists SET last_mb_sync = now() WHERE id::text = ANY(%(ids)s)",
                   {"ids": done})
        # cross-artist MBID collisions (a near-instant no-op at 0); a woken run
        # judges only the collisions its artists are in
        merge_collisions(dry_run=False, waiting=waiting, artist_ids=artist_ids)
        # name → MB-canonical for the matched single-MBID artists (re-stamps via
        # recanonicalize), so the artist/track UUIDs are a pure function of the MBID
        # and converge across nodes regardless of how the source tags were spelled.
        st["renamed"] = rename_to_canonical(artist_ids=done, waiting=waiting)["renamed"]
        # slowest tier last — only the residue the content layers left mbid-less
        st["name_exact"] = assign_name_exact(done, waiting=waiting)
        # Last, after every stamp of the pass (the watermark, a rename's): a
        # copy held in part reads the positions it lacks off the medium its
        # files are now bound to (canon.occurrence), and a file that moves to
        # its place wakes its artist's next pass, which binds it on its own
        # evidence.
        from canon.occurrence import settle_copies
        try:
            with SessionLocal() as db:
                st["occurrences"] = settle_copies(db, copies, complete=True)
                db.commit()
        except Exception as e:
            st["errors"] += 1
            logger.error("canon: the copies' places failed: %s", e)
    # A decision that waits for MusicBrainz's answers leaves its artist's
    # watermark unstamped: the answers' arrival wakes the canon, which takes
    # the artist again.
    confirm.unstamp(waiting)
    st["waiting"] = len(waiting)
    return st
