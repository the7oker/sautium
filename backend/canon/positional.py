"""The positional release tier (CANON-CLASSICAL-DESIGN §3, §12.5–§12.6): an
owned copy the cascade left without a release group is bound by its positions
and their lengths to the release of an artist already bound on it.

A pass of its own over the unbound copies, after the cascade
(canon.content.canonicalize_pending), never inside resolve_artist: the
copy's candidate artists are the bound artists of its tracks (primary or
featured) and of its album's credit — an ensemble's album whose tracks credit
its leader (the owner's Polarity, §12.1) is seen from both. MusicBrainz's
special-purpose artists are never candidates (Q14: an album bound only to
Various Artists stays with the cascade).

The rule (§3.1, the tolerances of §12.6 Q15):
  - candidates: the releases whose credit names a candidate artist, Bootleg
    and Pseudo-Release excluded, with the copy's position count (data tracks
    are no position) — and each medium of such a release of several media,
    with that count (§12.7: a copy of one disc of a box fits the box's group
    as well as a one-disc release of the same recordings, and so abstains);
  - fit: every position has a length (the track's, else the recording's) and
    it agrees with the file's within the medium's tolerance — Digital Media
    to 0.5 s where MusicBrainz keeps the length to the millisecond, and in
    [−0.5, 1.5) s where it keeps whole seconds (a store's length is the floor
    of the file's); every other medium within 2 s;
  - the fitting releases in one release group bind it; under three
    positions only with a second witness (the group's name like the album's
    title, or the barcode or catalogue number); across groups only when the
    barcode or the catalogue number names exactly one — a witness never
    makes a candidate and never binds alone; a witness naming a candidate
    release that does not fit, while another group's release does, is a
    contradiction and abstains (§3.3, §12.9);
  - an album whose copies fit different groups is bound to none (§3.1.6), and
    so is one its files call otherwise where the group has too few of all its
    songs (canon.card_names.of_another_name, CANON-FLOOR-2).

What it binds: the group (`mb_match_confidence = 'positional'`), the copy's
release, each position's recording on its file and in track_mbids. No artist
binding (§3.1.5). An album it bound is not the cascade's to re-decide
(resolve_artist leaves it out). A group the AI canon gave ('ai') is no
group to it: a sure fit replaces it, an abstention leaves it.

Idempotent and resumable: a bound copy leaves the unbound set; a copy it
abstained on keeps what it was asked with (`album_variants.positional_asked`,
a digest of the rule's version, MusicBrainz's data here — the dump's version,
the slices' last change —, its candidate artists, the positions' lengths,
the witnesses, the album's group and its other unbound copies) and is asked
again only when that changes; then the album's other unbound copies are asked with it, so the
one-group rule sees every copy. An album still arriving by its own files'
words waits for them unless the scan was explicit (canon.content.
arriving_albums). A copy of an album this tier bound that is still unbound
(a later copy, or one that waited) binds to that group or not at all. On a
node without the dump the bind waits for MusicBrainz's answer for the
release (canon.confirm), whose tracklist must still fit.
"""
import hashlib
import logging

import psycopg2.extras

import mb_answers
import mb_backend
from canon import confirm, versions
from canon.match import SPECIAL_PURPOSE_ARTISTS
from db_pool import db_execute, db_query, db_query_one, get_conn
from discography import base_title
from record_sig import MATCHER_VERSION

logger = logging.getLogger(__name__)

# Q15's starting values for the artist-led tier (DESIGN §12.6); the replay
# of the harness decides between them and 2 s (CANON-CLASSICAL-PROPOSAL).
# MusicBrainz's medium_format id of Digital Media: a slice carries
# mb_medium.format but not the formats' names, and the ids are MusicBrainz's
# own, the same in every dump.
DIGITAL_MEDIA = 12
DIGITAL_MS_TOL = 0.5
DIGITAL_WHOLE_LO, DIGITAL_WHOLE_HI = -0.5, 1.5
OTHER_TOL = 2.0
WITNESS_UNDER = 3        # _RG_MIN_CONTENT's three: fewer positions need a second witness
NAME_MIN = 0.30          # _RG_NAME_MIN: the group's name like the album's title

_FIT = f"""CASE WHEN p.format = {DIGITAL_MEDIA} AND p.len % 1000 <> 0
               THEN abs(c.dur - p.len / 1000.0) <= {DIGITAL_MS_TOL}
           WHEN p.format = {DIGITAL_MEDIA}
               THEN c.dur - p.len / 1000.0 >= {DIGITAL_WHOLE_LO} AND c.dur - p.len / 1000.0 < {DIGITAL_WHOLE_HI}
           ELSE abs(c.dur - p.len / 1000.0) <= {OTHER_TOL} END"""


def _norm(col: str) -> str:
    from canon.content import _norm as norm
    return norm(col)


# The copies of albums no release group holds whose files (here or at an
# HQPlayer) give each position once: (disc, track) numbered on every file.
# A group the AI canon gave holds none: a judgment, which a sure fit
# replaces (`musicbrainz_id` is this tier's own group alone). An artist's
# loose tracks are no release: never a copy of this tier's (SINGLES-1).
_COPIES_SQL = f"""
WITH al AS (
    SELECT id, CASE WHEN mb_match_confidence = 'positional' THEN musicbrainz_id END AS musicbrainz_id
      FROM albums
     WHERE (musicbrainz_id IS NULL OR mb_match_confidence IN ('positional', 'ai')) AND NOT loose),
f AS (
    SELECT av.id AS v, av.album_id, 'media_files' AS tbl, mf.id AS fid, mf.track_id,
           coalesce(mf.disc_number, 1) AS dn, mf.track_number AS tn,
           mf.duration_seconds::float AS dur, mf.barcode
      FROM album_variants av JOIN al ON al.id = av.album_id
       AND (al.musicbrainz_id IS NULL OR NOT av.positional_bound)
      JOIN media_files mf ON mf.album_variant_id = av.id
    UNION ALL
    SELECT av.id, av.album_id, 'hqp_library_files', hf.id, hf.track_id,
           coalesce(hf.disc_number, 1), hf.track_number, hf.duration_seconds::float, NULL
      FROM album_variants av JOIN al ON al.id = av.album_id
       AND (al.musicbrainz_id IS NULL OR NOT av.positional_bound)
      JOIN hqp_library_files hf ON hf.album_variant_id = av.id),
ok AS (
    SELECT v FROM f GROUP BY v
    HAVING count(*) FILTER (WHERE tn IS NULL OR dur IS NULL) = 0
       AND count(*) = count(DISTINCT (dn, tn))),
va AS (
    SELECT DISTINCT f.v, ta.artist_id FROM f JOIN ok ON ok.v = f.v
      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role IN ('primary', 'featured')
    UNION
    SELECT DISTINCT f.v, aa.artist_id FROM f JOIN ok ON ok.v = f.v
      JOIN album_artists aa ON aa.album_id = f.album_id),
who AS (
    SELECT va.v,
           array_agg(DISTINCT am.mbid::text ORDER BY am.mbid::text)
               FILTER (WHERE am.mbid IS NOT NULL AND am.mbid::text <> ALL(%(special)s)) AS cands
      FROM va LEFT JOIN artist_mbids am ON am.artist_id = va.artist_id
     GROUP BY va.v),
prim AS (
    SELECT f.v, min(ta.artist_id::text) AS artist FROM f JOIN ok ON ok.v = f.v
      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
     GROUP BY f.v)
SELECT f.v, f.album_id::text AS album_id, a.title, a.catalog_number, av.positional_asked,
       al.musicbrainz_id::text AS album_rg,
       array_agg(f.dur ORDER BY f.dn, f.tn) AS durs,
       array_agg(f.tbl ORDER BY f.dn, f.tn) AS tbls,
       array_agg(f.fid ORDER BY f.dn, f.tn) AS fids,
       array_agg(f.track_id::text ORDER BY f.dn, f.tn) AS tracks,
       CASE WHEN count(DISTINCT f.barcode) = 1
             AND count(*) FILTER (WHERE f.barcode IS NULL AND f.tbl = 'media_files') = 0
            THEN min(f.barcode) END AS barcode,
       who.cands, prim.artist, {versions.of_track()}
  FROM f JOIN ok ON ok.v = f.v JOIN tracks t ON t.id = f.track_id
  JOIN al ON al.id = f.album_id JOIN albums a ON a.id = f.album_id JOIN album_variants av ON av.id = f.v
  JOIN who ON who.v = f.v LEFT JOIN prim ON prim.v = f.v
 GROUP BY f.v, f.album_id, a.title, a.catalog_number, av.positional_asked, al.musicbrainz_id,
          who.cands, prim.artist
"""

# The candidates of each copy in _pcopies: a release (`med` NULL), and each
# medium of a release of several (§12.7: a copy of one disc of a box fits the
# box's group too, so a one-disc release carrying the same recordings is no
# longer the only group it fits). A candidate's positions are its non-data
# tracks in (medium, track) order.
_CANDIDATES_SQL = """
CREATE TEMP TABLE _pcand ON COMMIT DROP AS
WITH cr AS (
    SELECT DISTINCT c.v, r.id AS rel
      FROM _pcopies c
      JOIN mb_artist a ON a.gid = ANY(c.cands)
      JOIN mb_artist_credit_name acn ON acn.artist = a.id
      JOIN mb_release r ON r.artist_credit = acn.artist_credit
       AND (r.status IS NULL OR r.status NOT IN (3, 4))
      -- the album types, as _RG_SQL admits them: no primary type is an album,
      -- 'Other' and 'Broadcast' stay out (§3.4)
      JOIN mb_release_group rg ON rg.id = r.release_group
      LEFT JOIN mb_release_group_primary_type pt ON pt.id = rg.type
     WHERE rg.type IS NULL OR pt.name IN ('Album', 'EP', 'Single')),
mn AS (
    SELECT md.release AS rel, md.id AS med, count(*) AS n
      FROM (SELECT DISTINCT rel FROM cr) d JOIN mb_medium md ON md.release = d.rel
      JOIN mb_track mt ON mt.medium = md.id
     WHERE NOT coalesce(mt.is_data_track, false)
     GROUP BY md.release, md.id),
rn AS (SELECT rel, sum(n) AS n, count(*) AS media FROM mn GROUP BY rel)
SELECT cr.v, cr.rel, NULL::int AS med
  FROM cr JOIN rn ON rn.rel = cr.rel JOIN _pcopies c ON c.v = cr.v
 WHERE rn.n = cardinality(c.durs)
UNION ALL
SELECT cr.v, cr.rel, mn.med
  FROM cr JOIN rn ON rn.rel = cr.rel AND rn.media > 1 JOIN mn ON mn.rel = cr.rel
  JOIN _pcopies c ON c.v = cr.v
 WHERE mn.n = cardinality(c.durs)
"""

_FITS_SQL = f"""
WITH p AS (
    SELECT k.v, k.rel, k.med, mt.recording,
           row_number() OVER (PARTITION BY k.v, k.rel, k.med ORDER BY md.position, mt.position) AS pos,
           coalesce(mt.length, rc.length) AS len, md.format, rc.id IS NOT NULL AS has_rec
      FROM _pcand k JOIN mb_medium md ON md.release = k.rel AND (k.med IS NULL OR md.id = k.med)
      JOIN mb_track mt ON mt.medium = md.id AND NOT coalesce(mt.is_data_track, false)
      -- a recording row a slice did not bring is no fit, and never shifts the positions after it
      LEFT JOIN mb_recording rc ON rc.id = mt.recording),
c AS (SELECT v, pos, dur FROM _pcopies, unnest(durs) WITH ORDINALITY AS u(dur, pos)),
fit AS (
    SELECT p.v, p.rel, p.med, array_agg(p.recording ORDER BY p.pos) AS recs,
           round(sum(abs(c.dur::numeric - p.len / 1000.0)), 3) AS err
      FROM p JOIN c ON c.v = p.v AND c.pos = p.pos
     GROUP BY p.v, p.rel, p.med
    HAVING bool_and(p.has_rec AND p.len IS NOT NULL AND {_FIT}))
SELECT fit.v, fit.rel, (SELECT md.position FROM mb_medium md WHERE md.id = fit.med) AS disc,
       r.gid::text AS rel_mbid, rg.gid::text AS rg_mbid, fit.err,
       (SELECT array_agg(rec.gid::text ORDER BY u.i) FROM unnest(fit.recs) WITH ORDINALITY u(id, i)
          JOIN mb_recording rec ON rec.id = u.id) AS recordings,
       regexp_replace(coalesce(r.barcode, ''), '\\D', '', 'g') AS barcode,
       ARRAY(SELECT lower(regexp_replace(rl.catalog_number, '[^[:alnum:]]', '', 'g'))
               FROM mb_release_label rl WHERE rl.release = r.id AND rl.catalog_number IS NOT NULL) AS catnos,
       GREATEST(similarity({_norm('rg.name')}, c.atitle), similarity({_norm('rg.name')}, c.abase)) AS namesim
  FROM fit JOIN mb_release r ON r.id = fit.rel JOIN mb_release_group rg ON rg.id = r.release_group
  JOIN _pcopies c ON c.v = fit.v
  -- an album without its voices lasts as long as the album: what one of the
  -- two says of all its tracks, the other must say somewhere
  JOIN LATERAL (SELECT CASE WHEN {_norm('r.name')} IN (c.atitle, c.abase) THEN 0   -- one name: what it calls its songs the copy says too
                            ELSE bit_and({versions.claims('mt.name')} | {versions.album_claims('r.name')}) END AS claims,
                       bit_or({versions.says("concat_ws(' ', rc.name, rc.comment, mt.name, md.name)")})
                       | {versions.release_says('r', 'rg')} AS says
                  FROM mb_medium md JOIN mb_track mt ON mt.medium = md.id JOIN mb_recording rc ON rc.id = mt.recording
                 WHERE md.release = fit.rel AND (fit.med IS NULL OR md.id = fit.med)
                   AND NOT coalesce(mt.is_data_track, false)) x ON {versions.same('c', 'x', '0')}
"""


def _catno(value):
    return "".join(ch for ch in (value or "").lower() if ch.isalnum()) or None


def load_copies(cur, copies) -> None:
    """The copies asked, as _CANDIDATES_SQL, _FITS_SQL and _NAMED_SQL read
    them (TEMP _pcopies): each copy's lengths, candidate artists, title (with
    the edition-stripped base, as resolve_artist's _abase keeps it),
    witnesses and the versions its files name (canon.versions). `copies`:
    dicts with v, durs, cands, title, barcode, catalog_number, claims and
    says."""
    cur.execute("""CREATE TEMP TABLE _pcopies (v int PRIMARY KEY, durs float8[], cands uuid[], title text,
                                                atitle text, abase text, barcode text, catno text,
                                                claims int, says int)
                   ON COMMIT DROP""")
    psycopg2.extras.execute_values(cur, "INSERT INTO _pcopies VALUES %s", [
        (c["v"], c["durs"], c["cands"], c["title"] or "", None, base_title(c["title"] or ""),
         c["barcode"], _catno(c["catalog_number"]), c["claims"], c["says"]) for c in copies],
        template="(%s, %s, %s::uuid[], %s, %s, %s, %s, %s, %s, %s)")
    cur.execute(f"UPDATE _pcopies SET atitle = {_norm('title')}, "
                f"abase = coalesce(nullif({_norm('abase')}, ''), {_norm('title')})")


# The candidate releases a copy's own witness names, whatever their positions
# (§3.3 as §12.9 reads it): the releases of its candidate artists, of the
# album types, whose barcode is the copy's or one of whose catalogue numbers
# is. One that does not fit while another group's release does is a
# contradiction.
_NAMED_SQL = """
SELECT DISTINCT c.v, r.id AS rel, rg.gid::text AS rg_mbid
  FROM (SELECT * FROM _pcopies WHERE barcode IS NOT NULL OR catno IS NOT NULL) c
  JOIN mb_artist a ON a.gid = ANY(c.cands)
  JOIN mb_artist_credit_name acn ON acn.artist = a.id
  JOIN mb_release r ON r.artist_credit = acn.artist_credit
   AND (r.status IS NULL OR r.status NOT IN (3, 4))
  JOIN mb_release_group rg ON rg.id = r.release_group
  LEFT JOIN mb_release_group_primary_type pt ON pt.id = rg.type
 WHERE (rg.type IS NULL OR pt.name IN ('Album', 'EP', 'Single'))
   AND ((c.barcode IS NOT NULL AND regexp_replace(coalesce(r.barcode, ''), '\\D', '', 'g') = c.barcode)
        OR (c.catno IS NOT NULL AND EXISTS (
            SELECT 1 FROM mb_release_label rl WHERE rl.release = r.id
               AND lower(regexp_replace(rl.catalog_number, '[^[:alnum:]]', '', 'g')) = c.catno)))
"""


def named_releases(cur) -> dict:
    """{copy: [(release id, its group's MBID)]} that the copy's witnesses name (_NAMED_SQL)."""
    cur.execute(_NAMED_SQL)
    out: dict = {}
    for r in cur.fetchall():
        out.setdefault(r["v"], []).append((r["rel"], r["rg_mbid"]))
    return out


# The rule's own version, in every digest: a change to the tolerances or to
# decide asks every copy it abstained on again. Bump it with any such change.
RULE_VERSION = 2


def _digest(copy: dict, mb_data: str, siblings: list) -> str:
    parts = [str(RULE_VERSION), mb_data, ",".join(copy["cands"]), ",".join(f"{d:.2f}" for d in copy["durs"]),
             copy["barcode"] or "", _catno(copy["catalog_number"]) or "", copy["title"] or "",
             copy["album_rg"] or "", f"{copy['claims']}/{copy['says']}", ",".join(map(str, siblings))]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def decide(copy: dict, fits: list, named=()):
    """(release row, why) for one copy's fitting releases, or (None, why).
    `named`: the candidate releases its witnesses name (named_releases), as
    (release id, group MBID) — when they name one that does not fit and none
    that does, while a release of another group fits, that is a
    contradiction (§3.3, §12.9 Q18). A smaller error among fitting releases
    is no preference: every fit is inside the tolerance."""
    if not fits:
        return None, "none_fit"
    # a witness that also names a fitting release points at it, not away
    # (one barcode on two releases of the artist's, one of them a fit)
    fitting = {f["rel"] for f in fits}
    if not any(rel in fitting for rel, _rg in named) \
            and any(rel not in fitting and any(f["rg_mbid"] != rg for f in fits) for rel, rg in named):
        return None, "contradiction"
    groups = {f["rg_mbid"] for f in fits}
    barcode, catno = copy["barcode"], _catno(copy["catalog_number"])

    def named(f):
        return bool((barcode and f["barcode"] == barcode) or (catno and catno in (f["catnos"] or [])))

    by_witness = [f for f in fits if named(f)]
    if len(groups) > 1:
        witnessed = {f["rg_mbid"] for f in by_witness}
        if len(witnessed) != 1:
            return None, "several_groups"
        fits = [f for f in fits if f["rg_mbid"] in witnessed]
        by_witness = [f for f in fits if named(f)]
    elif len(copy["durs"]) < WITNESS_UNDER and not by_witness \
            and max(f["namesim"] or 0 for f in fits) < NAME_MIN:
        return None, "no_second_witness"
    pick = min(by_witness or fits, key=lambda f: (f["err"], f["rel"], f["disc"] or 0))
    return pick, "bound"


def run(waiting: set = None, take_arriving: bool = True) -> dict:
    """The pass over every unbound copy. Returns its counts. Without
    `take_arriving` (a scan a folder watcher started) an album still arriving
    by its own files' words waits for them, as in the cascade."""
    from canon.content import arriving_albums
    st = {"copies": 0, "asked": 0, "bound_albums": 0, "bound_copies": 0, "abstained": 0,
          "album_conflict": 0, "waiting": 0}
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(_COPIES_SQL, {"special": list(SPECIAL_PURPOSE_ARTISTS)})
                copies = {r["v"]: r for r in cur.fetchall() if r["cands"]}
                if copies and not take_arriving:
                    arriving = arriving_albums({c["album_id"] for c in copies.values()})
                    copies = {v: c for v, c in copies.items() if c["album_id"] not in arriving}
                st["copies"] = len(copies)
                if not copies:
                    conn.commit()
                    return st
                cur.execute(mb_backend.MB_DATA_MARK_SQL)
                mb_data = cur.fetchone()["v"]
                # the album's unbound copies are in each digest: one gone asks the rest again
                siblings: dict = {}
                for v, c in copies.items():
                    siblings.setdefault(c["album_id"], []).append(v)
                digests = {v: _digest(c, mb_data, sorted(siblings[c["album_id"]])) for v, c in copies.items()}
                # a changed copy is asked with every unbound copy of its album:
                # the one-group rule (§3.1.6) is the album's, not the copy's
                changed = {c["album_id"] for v, c in copies.items() if c["positional_asked"] != digests[v]}
                ask = sorted(v for v, c in copies.items() if c["album_id"] in changed)
                st["asked"] = len(ask)
                if not ask:
                    conn.commit()
                    return st
                load_copies(cur, [copies[v] for v in ask])
                named = named_releases(cur)
                cur.execute(_CANDIDATES_SQL)
                cur.execute(_FITS_SQL)
                fits: dict = {}
                for r in cur.fetchall():
                    fits.setdefault(r["v"], []).append(r)
                # a copy of an album this tier bound is decided among that
                # group's releases alone: another group's fit is no tie
                decisions = {v: decide(copies[v], [f for f in fits.get(v, []) if not copies[v]["album_rg"]
                                                   or f["rg_mbid"] == copies[v]["album_rg"]], named.get(v, ()))
                             for v in ask}
                st.update(_apply(cur, copies, decisions, digests, waiting))
            conn.commit()
        except BaseException:           # a stop too: the line below is refused within a transaction, and hides it
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    logger.info("positional tier: %s", st)
    return st


# What a copy that took its group here, or from an edition beside it
# (canon.content._attach_to_group), still owes the pass, in the column that
# says what an unbound one was asked with: written with the group, so a cut
# before it is paid leaves it to the next pass (canon.content._positional_layer).
OWED = "owed"


def owed() -> tuple:
    """(the copies that owe their settle, the primary artists of their albums'
    credit — an ensemble's album whose tracks credit its leader is no pass's
    artist)."""
    rows = db_query("""SELECT av.id AS v, array_agg(aa.artist_id::text) FILTER (WHERE aa.artist_id IS NOT NULL) AS artists
                         FROM album_variants av
                         LEFT JOIN album_artists aa ON aa.album_id = av.album_id AND aa.role = 'primary'
                        WHERE av.positional_asked = %(owed)s
                        GROUP BY av.id ORDER BY av.id""", {"owed": OWED})
    return [r["v"] for r in rows], sorted({a for r in rows for a in r["artists"] or ()})


def paid(copies: list) -> None:
    if copies:
        db_execute("UPDATE album_variants SET positional_asked = NULL WHERE id = ANY(%(v)s::int[]) "
                   "AND positional_asked = %(owed)s", {"v": copies, "owed": OWED})


def _confirmed(copy: dict, pick: dict, asks) -> object:
    """On a node without the dump: the release as MusicBrainz answers it —
    filed under the group the slice said, credited to a candidate artist, and
    its tracklist (the picked medium's, for a medium; data tracks are no
    positions) still fitting the copy within 2 s, and neither without the
    voices the other has (canon.versions). WAIT while the answer is
    missing; False when it refutes the slice."""
    rel = confirm.release(pick["rel_mbid"], asks)
    if rel is confirm.WAIT:
        return confirm.WAIT
    if not rel or not rel.known or not rel.data.get("group") \
            or rel.data["group"].get("primary_type") not in ("Album", "EP", "Single", None):
        return False
    same = confirm.same("release_group", pick["rg_mbid"], rel.data["group"]["mbid"], asks)
    if same is confirm.WAIT:
        return confirm.WAIT
    tracks = [t for t in rel.data.get("tracks") or []
              if not t.get("is_data") and (pick["disc"] is None or t["disc"] == pick["disc"])]
    if not same or not confirm.credited(rel.data.get("credit") or [], copy["cands"]) \
            or len(tracks) != len(copy["durs"]):
        return False
    if any(t.get("length_ms") is None or abs(t["length_ms"] / 1000.0 - d) > OTHER_TOL
           for t, d in zip(tracks, copy["durs"])):
        return False
    if not db_query_one(f"""
            SELECT {versions.same('c', 'x', '0')} AS ok
              FROM (SELECT CAST(%(claims)s AS int) AS claims, CAST(%(says)s AS int) AS says) c,
                   (SELECT CASE WHEN %(named)s THEN 0
                                ELSE bit_and({versions.claims('v.title')} | {versions.album_claims('CAST(%(release)s AS text)')}) END AS claims,
                           bit_or({versions.says("concat_ws(' ', v.title, v.recording_title)")}
                                  | {versions.heard_of('CAST(v.recording AS uuid)')})
                           | {versions.says('CAST(%(about)s AS text)')} AS says
                      FROM unnest(CAST(%(titles)s AS text[]), CAST(%(names)s AS text[]), CAST(%(recs)s AS text[]))
                           AS v(title, recording_title, recording)) x""",
                        {"claims": copy["claims"], "says": copy["says"], "release": rel.data.get("title") or "",
                         "named": bool(confirm.named_as(rel.data, [copy["title"]])),
                         "about": confirm.release_words(rel.data), "titles": [t["title"] or "" for t in tracks],
                         "names": [t.get("recording_title") for t in tracks],
                         "recs": [t["recording"] for t in tracks]})["ok"]:
        return False
    return [t["recording"] for t in tracks]


# An artist whose last album the cascade could decide this tier has bound is the
# track layer's from now on, with his files on other artists' albums: his own
# pass, which came before, never asked it for him. Due again, as a group set
# later wakes the track layer's artists (trg_albums_group_wakes_track_layer).
_WAKE_THE_TRACK_LAYER_SQL = """
    UPDATE artists ar SET last_mb_sync = NULL
     WHERE ar.id IN (SELECT aa.artist_id FROM album_artists aa
                      WHERE aa.album_id = ANY(%(albums)s::uuid[]) AND aa.role = 'primary')
       AND EXISTS (SELECT 1 FROM track_artists ta
                     JOIN owned_files f ON f.track_id = ta.track_id
                     LEFT JOIN album_variants av ON av.id = f.album_variant_id
                    WHERE ta.artist_id = ar.id AND ta.role = 'primary'
                      AND f.recording_mbid IS NULL AND av.positional_bound IS NOT TRUE)
       AND NOT EXISTS (SELECT 1 FROM album_artists aa
                         JOIN albums al ON al.id = aa.album_id AND NOT al.loose
                         JOIN album_variants av ON av.album_id = al.id
                         JOIN owned_files f ON f.album_variant_id = av.id
                         JOIN track_artists ta ON ta.track_id = f.track_id
                          AND ta.artist_id = aa.artist_id AND ta.role = 'primary'
                        WHERE aa.artist_id = ar.id AND aa.role = 'primary'
                          AND NOT EXISTS (SELECT 1 FROM album_variants b
                                           WHERE b.album_id = al.id AND b.positional_bound))"""


def _apply(cur, copies: dict, decisions: dict, digests: dict, waiting) -> dict:
    from canon.card_names import of_another_name
    from canon.content import _LOCAL_BINDING_WINS, _PRUNE_STALE_BINDINGS
    st = {"bound_albums": 0, "bound_copies": 0, "abstained": 0, "album_conflict": 0, "waiting": 0}
    by_album: dict = {}
    bound = []
    for v, (pick, _why) in decisions.items():
        by_album.setdefault(copies[v]["album_id"], []).append(v)
    for album, vs in by_album.items():
        picks = {v: decisions[v][0] for v in vs if decisions[v][0] is not None}
        held = copies[vs[0]]["album_rg"]     # the group this tier bound the album to before
        if held:
            # a copy of it binds to that group or not at all: the album keeps one
            picks = {v: p for v, p in picks.items() if p["rg_mbid"] == held}
        groups = {p["rg_mbid"] for p in picks.values()} | ({held} if held else set())
        if len(groups) > 1:
            st["album_conflict"] += 1
            picks = {}
        elif picks and not held and of_another_name({album: (next(iter(groups)), {
                track: rec for v, p in picks.items() for track, rec in zip(copies[v]["tracks"], p["recordings"])})}):
            # every position of a copy is the release's; its album has the songs beside it
            picks = {}
        recordings, waits = {}, set()
        for v, pick in list(picks.items()):
            if confirm.required():
                asks = mb_answers.Asks("owned_artist", copies[v]["artist"], mb_answers.PRIORITY_OWNED)
                got = _confirmed(copies[v], pick, asks)
                if got is confirm.WAIT:
                    asks.flush()
                    waits.add(v)
                    st["waiting"] += 1
                    if waiting is not None and copies[v]["artist"]:
                        waiting.add(copies[v]["artist"])
                    del picks[v]
                    continue
                if got is False:
                    del picks[v]
                    continue
                recordings[v] = got
            else:
                recordings[v] = pick["recordings"]
        for v in vs:
            # an abstention keeps what it was asked with; a wait is asked again
            if v not in picks and v not in waits:
                cur.execute("UPDATE album_variants SET positional_asked = %s WHERE id = %s",
                            (digests[v], v))
                st["abstained"] += 1
        if not picks:
            continue
        if not held:
            cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'positional' "
                        "WHERE id = %s::uuid AND (musicbrainz_id IS NULL OR mb_match_confidence = 'ai')",
                        (next(iter(groups)), album))
            if not cur.rowcount:
                continue
            st["bound_albums"] += 1
        bound_tracks = []
        for v, pick in picks.items():
            c = copies[v]
            cur.execute("UPDATE album_variants SET release_mbid = %s, positional_asked = %s, "
                        "positional_bound = TRUE WHERE id = %s", (pick["rel_mbid"], OWED, v))
            for tbl, fid, track, rec in zip(c["tbls"], c["fids"], c["tracks"], recordings[v]):
                cur.execute(f"UPDATE {tbl} SET recording_mbid = %s WHERE id = %s", (rec, fid))
                cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version) "
                            "VALUES (%s, %s, 'positional', %s)" + _LOCAL_BINDING_WINS,
                            (rec, track, MATCHER_VERSION))
                bound_tracks.append(track)
            st["bound_copies"] += 1
        cur.execute(_PRUNE_STALE_BINDINGS, {"tracks": bound_tracks})
        bound.append(album)
    if bound:
        cur.execute(_WAKE_THE_TRACK_LAYER_SQL, {"albums": bound})
    return st
