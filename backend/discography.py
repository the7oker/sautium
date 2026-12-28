"""Missing-album discovery for canonized local artists (Phantom Discovery).

Derives a *canonized* artist's missing albums from the local MusicBrainz
dump: every Album/EP release-group the artist is credited on that the
user doesn't own becomes a **phantom album row** — `albums` +
`album_artists` with a Cover Art Archive `cover_url` and NO
`album_variants`/`media_files`. The artist screen surfaces them in a
"Missing albums" shelf.

Canonized = has a row in `artist_mbids` (set by the MB canonicalization
pass). Non-canonized artists get no shelf — and deliberately no
`last_album_sync` stamp, so the first screen view after canonization
lands syncs immediately.

Each sync is a full **reconcile**, not an append: newly-missing groups
are upserted, rows that stopped being missing (ripped since, MB
reclassified, pre-MB legacy) are unlinked and garbage-collected, and a
stale external cover on an album that became owned is cleared (the
frontend prefers `cover_url` over the local file cover).

Two callers share `sync_artist_discography`:
  - the background enrichment step (monthly per artist), and
  - the fetch-on-view endpoint (daily gate on `artists.last_album_sync`).

Both go through `db_pool` (own connection per call) so neither needs to
thread a session in. With the dump loaded this is pure local-DB work. On
a node whose `mb_*` rows came from other nodes' slices the slice only
nominates: the groups minted are those MusicBrainz's own browse of the
artist lists, under its titles, each with the tracklist of a release it
files under the group (canon.confirm, backend/mb_answers.py) — a decision
whose answers are not here yet waits, unstamped, until they wake it. A
node with neither the dump nor a slice has no source and mints nothing.

The own-check is two-channel: precise release-group MBID equality
(`albums.musicbrainz_id`, set by canonicalization for most owned albums)
plus `release_match_key` title matching for the rest. The deterministic
`album_uuid` can't be the match key: MB titles and local tags differ in
articles, punctuation and edition suffixes, so the same album yields
different UUIDs on each side. The stored UUID stays
`album_uuid(title, artist)` so a later local rip can still collapse onto
it; across artists the rg MBID is the real identity (a collaboration
synced from the other side only gains an `album_artists` link), and a
copy whose album the canon binds to the group under another key takes
the phantom's row into its own (fold_group_rows).
"""

import logging
import re
import threading
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

import mb_answers
import mb_backend as mb  # module-attr access only — refresh() re-reads LOCAL_DUMP
import seed_manifest
from psycopg2.extras import execute_values

from compare_key import compare_key, fold, own_text
from db_pool import db_execute, db_query, db_query_one, get_conn, id_batches
from desktop.p2p import master_node
from desktop.p2p.mb_slice_queries import SHELF_NOT_SECONDARY, SHELF_PRIMARY
from mb_dump_load import MB_LOAD_LOCK_KEY
from sql_queries import ARTIST_VARIOUS
from uuid_utils import album_uuid, artist_uuid, normalize, song_key, track_uuid

logger = logging.getLogger(__name__)

# Cover Art Archive front image by release-group MBID, written verbatim into
# `albums.cover_url`. The CAA image API has no rate limit, so the browser
# resolves it directly (the tile's onerror hides a 404's broken image).
from caa import CAA_FRONT_URL as _CAA_FRONT_URL, fill_held_album_covers

# Edition/reissue markers — same album, different packaging; stripped so
# variants collapse. Deliberately EXCLUDES 'live', 'remix', 'acoustic',
# 'demo', 'instrumental' — those are genuinely distinct releases and must
# survive as separate albums.
_EDITION_WORDS = (
    "deluxe", "remaster", "remastered", "anniversary", "expanded",
    "super deluxe", "bonus", "reissue", "collector", "collectors",
    "edition", "mono", "stereo", "redux",
)
# The brackets a title's mark sits in: a Japanese title's are full-width
_EDITION_BRACKET_RE = re.compile(
    r"\s*[\(\[（［][^\)\]）］]*\b(?:" + "|".join(_EDITION_WORDS) + r")\b[^\)\]）］]*[\)\]）］]",
    re.IGNORECASE,
)
_EDITION_SUFFIX_RE = re.compile(
    r"\s*[-–—:]\s*[^-–—:]*\b(?:" + "|".join(_EDITION_WORDS) + r")\b.*$",
    re.IGNORECASE,
)
# "à" with the article: without its accent it is one, and "À vous" would lose
# its twin "A vous"
_ARTICLE_RE = re.compile(r"^(?:the|[aà]|an)\s+")
# Multi-disc rip suffixes — "disc 1", "(Disc 2)", "cd1", "CD 2", "(LP03)". A
# per-disc directory split is the same album: without this, "Catch a Fire … disc
# 1" never match-keys onto MB's "Catch a Fire" and overlap-verification silently
# misses every multi-disc release. 'disc one' (word) is rarer; digits only. 'lp'
# needs the digit too, so a title ending in "Help" never trips it. «Диск 1»
# is "Disc 1" (the owner's answer of 2026-12-22); «частина» and «часть» are
# not: a part is often a release of its own.
_DISC_RE = re.compile(
    r"\s*[\(\[（［]?\s*\b(?:disc|disk|cd|lp|диск)\s*\.?\s*\d+\s*[\)\]）］]?",
    re.IGNORECASE,
)


def base_title(title: str) -> str:
    """The title without what an edition, a disc or an article adds to it,
    lowered, "&" spelt out: what release_match_key folds, and the canon's
    name gates fold beside MusicBrainz's own spelling (canon.content._norm).

    lowercase + NFKC → drop bracketed/trailing edition markers → drop multi-disc
    suffixes → strip a leading article. 'Live'/'remix'/etc. are not edition
    markers, so they survive and stay distinct.
    """
    s = own_text(title).lower()
    s = _EDITION_BRACKET_RE.sub("", s)
    s = _EDITION_SUFFIX_RE.sub("", s)
    s = _DISC_RE.sub(" ", s)
    # "&" vs "and": dirty tags use "Hunting High & Low", MB stores "… and …".
    # Normalise to the spelled-out form on both sides so they overlap-match.
    s = s.replace("&", " and ")
    return _ARTICLE_RE.sub("", s)


def release_match_key(title: str) -> str:
    """Canonical comparison key for collapsing reissues and for matching
    an MB release-group against an owned album: the base title's words in any
    script (compare_key.fold); of a title that holds no word ("÷"), the title
    itself. "" for a blank title and for one that is an edition's or a disc's
    mark alone ("CD 2"): it names no album, so no reader takes two of them,
    or one of them and anything, for one album.
    """
    return fold(base_title(title)) or ("" if fold(title) else own_text(title))


def _clean_edition(raw: str) -> str:
    """Edition name from a matched bracket/suffix chunk: drop the wrapping
    brackets / leading separator, keep the original case for display."""
    return raw.strip().strip("()[]（）［］").lstrip("-–—: ").strip()


def split_edition(title: str) -> tuple[str, Optional[str]]:
    """Split a dirty album title into ``(canonical_title, edition)``.

    Extracts only a BRACKETED or dash/colon-suffix edition marker, so an inline
    edition word survives ("Hellbilly Deluxe" → no split). Disc suffixes are
    stripped from the canonical part but are NOT an edition (a disc is a
    position, captured by ``media_files.disc_number``) → edition stays None for
    those. Case/spacing of the canonical part is preserved — this is the rename
    target, not the lowercase match-key.

        "Forever Young (Super Deluxe Edition)" -> ("Forever Young", "Super Deluxe Edition")
        "I Am The Night [Remaster]"            -> ("I Am The Night", "Remaster")
        "Quadrophenia (Disc 1)"                -> ("Quadrophenia", None)
        "Hellbilly Deluxe"                     -> ("Hellbilly Deluxe", None)
    """
    s = (title or "").strip()
    edition = None
    m = _EDITION_BRACKET_RE.search(s)
    if m:
        edition = _clean_edition(m.group(0))
        s = _EDITION_BRACKET_RE.sub("", s)
    else:
        m = _EDITION_SUFFIX_RE.search(s)
        if m:
            edition = _clean_edition(m.group(0))
            s = _EDITION_SUFFIX_RE.sub("", s)
    s = _DISC_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -–—:")
    return (s or title.strip()), edition


# Trailing pressing/edition markers split_edition's keyword list misses: a bracketed
# group, then a separator-suffix (separator must be space-padded so "Candy-O" keeps its
# "-O"). Used only with a known canonical name to validate the cut (see title_residual).
_TRAIL_MARKER_RES = (
    re.compile(r"\s*[\(\[（［]([^\)\]）］]+)[\)\]）］]\s*$"),
    re.compile(r"\s*[-–—:]\s+(.+?)\s*$"),
)


def title_residual(dirty: str, canonical: str) -> Optional[str]:
    """The pressing/edition marker a dirty title carries BEYOND its canonical name —
    catalog number, region, format, bare year — the non-keyword cases split_edition
    leaves on the title. Returns the trailing bracket/suffix ONLY when removing it
    leaves exactly the canonical (so a regional retitle or pure typography yields None,
    never a spurious edition): "Animals (2011, 50999 028951 2 3)" vs "Animals" ->
    "2011, 50999 028951 2 3"; "It's a Heartache" vs "Natural Force" -> None."""
    d, name = (dirty or "").strip(), compare_key(canonical)
    if not d or not name or compare_key(d) == name:
        return None
    for rx in _TRAIL_MARKER_RES:
        m = rx.search(d)
        if m and compare_key(rx.sub("", d)) == name:
            return m.group(1).strip()
    return None


def _stamp_sync(artist_id: str) -> None:
    db_execute(
        "UPDATE artists SET last_album_sync = now() WHERE id = %(id)s::uuid",
        {"id": artist_id},
    )


def _mb_load_in_progress() -> bool:
    """True while mb_dump_load.stream_load holds the reload lock (exclusive).
    The reconcile must not run against half-loaded mb_* tables — it would
    read an empty discography and strip the artist's phantom shelf. A SHARED
    probe: canon runs holding the lock shared are readers like us, not a load.
    try-lock + unlock must happen on the SAME pooled connection."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock_shared(%s)", (MB_LOAD_LOCK_KEY,))
            got = cur.fetchone()[0]
            if got:
                cur.execute("SELECT pg_advisory_unlock_shared(%s)", (MB_LOAD_LOCK_KEY,))
            return not got


# The local mb_* tables are authoritative for an artist only when this node
# holds a COMPLETED full dump (user_settings 'musicbrainz.db_version', the
# per-DSN marker mb_dump_load writes — see mb_slice_queries.DB_VERSION_KEY)
# or a peer has answered the artist's NAME through the slice protocol
# (mb_slice_fetches, a zero-match answer included: the slice is a closed
# world per name). A replica's mb_* is otherwise a patchwork of other
# artists' slices: an unfetched artist reads as an empty release-group list,
# which the reconcile would take for "nothing missing" and strip the shelf,
# and the stamp would then park the artist for a month. A node with no mb_*
# rows at all has no source for anyone.
_MB_SOURCE_COVERS_SQL = """
    EXISTS (SELECT 1 FROM user_settings WHERE key = 'musicbrainz.db_version')
    OR EXISTS (SELECT 1 FROM mb_slice_fetches f
               WHERE f.name_key = lower(btrim({name})))
"""


def _mb_source_covers(artist_name: str) -> bool:
    if not mb.LOCAL_DUMP:
        return False
    return db_query_one(
        "SELECT 1 AS x WHERE " + _MB_SOURCE_COVERS_SQL.format(name="%(name)s"),
        {"name": artist_name},
    ) is not None


def shelf_waits_for(artist_id: str, artist_name: str) -> Optional[str]:
    """What the artist's missing albums still wait for: "network" — no node
    gave his slice yet —, "musicbrainz" — its answers for them are on their
    way —, or None. A run of sync_artist_discography that derives his shelf
    ends either and tells his open page; an answer of the network that knows
    nobody by his name derives nothing, and the page says so when read again."""
    if not _mb_source_covers(artist_name):
        return "network"
    return "musicbrainz" if mb_answers.waiting("discography", artist_id) else None


def _artist_mbids(artist_id: str) -> List[str]:
    """All MB artist MBIDs for a library artist (>1 = conflated namesakes;
    their discographies are unioned). Empty = not canonized."""
    return [r["mbid"] for r in db_query(
        "SELECT mbid::text FROM artist_mbids WHERE artist_id = %(id)s::uuid",
        {"id": artist_id},
    )]


# The row that stands for a release group among the rows that hold it: one
# with a copy first, then one another author gave (a seed's, a share's), then
# the master's seed pick, then by id — with several rows the same one every
# time (B-262). The row a mint of the group joins (_upsert_phantom_album) and
# the one the group's other rows fold into (fold_group_rows). Formatted with
# the row's alias.
GROUP_ROW_ORDER = ("EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = {a}.id) DESC, "
                   "{a}.imported DESC, "
                   "EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = {a}.id) DESC, {a}.id")

# This node's own rows of a release group beside the row that stands for it
# (GROUP_ROW_ORDER), which fold into it: a phantom the mint keyed by the
# member whose discography it came from, beside the copy's album the canon
# bound to the group under the files' own credit (B-519: "Train Keeps a
# Rolling", keyed by Brian Auger, beside Jeff Golub's rip); a pair the
# phantom layer's restore of 2026-09-01 left. Only a row with no copy — an
# edition the owner holds is a row of its own (the folder rule's, the
# editions step's) —, none another author gave (its group is its author's
# word, canon.identity.AUTHORED_ELSEWHERE) and no seed pick (the seed's
# export finds a pick by its id, seed_export). Where no row with a copy
# holds the group and two authors' rows do, which one is the group's is not
# this node's to say: the group stays as it is. A row the AI canon grouped
# is none of the group's (its group is a judgment of its own copy).
# `:groups` narrows to those groups, NULL is every one; `:into_copies` false
# leaves the pairs whose keeper has a copy; a group one row holds is read no
# further.
_GROUP_FOLDS_SQL = f"""
    WITH dup AS (
        SELECT musicbrainz_id AS grp FROM albums
         WHERE musicbrainz_id IS NOT NULL AND mb_match_confidence IS DISTINCT FROM 'ai'
           AND (CAST(:groups AS uuid[]) IS NULL OR musicbrainz_id = ANY(CAST(:groups AS uuid[])))
         GROUP BY 1 HAVING count(*) > 1),
    g AS (
        SELECT a.id, a.musicbrainz_id AS grp, a.imported,
               EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id) AS copy,
               EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = a.id) AS pick
          FROM albums a JOIN dup ON dup.grp = a.musicbrainz_id
         WHERE a.mb_match_confidence IS DISTINCT FROM 'ai'),
    r AS (
        SELECT g.*, first_value(g.id) OVER w AS keeper, first_value(g.copy) OVER w AS held,
               count(*) FILTER (WHERE g.imported) OVER (PARTITION BY g.grp) AS authors
          FROM g WINDOW w AS (PARTITION BY g.grp ORDER BY {GROUP_ROW_ORDER.format(a="g")}))
    SELECT id::text AS folded, keeper::text AS keeper, held FROM r
     WHERE id <> keeper AND NOT copy AND NOT imported AND NOT pick AND (held OR authors < 2)
       AND (held IS NOT TRUE OR CAST(:into_copies AS boolean))
     ORDER BY keeper, id
"""

# A slot of the folded row whose recording one slot of the keeper holds (a
# merged MBID is the same recording, occurrence._SAME_RECORDING_NOT) is that
# slot: its track, held by that slot alone (no file, no other slot), merges
# into the keeper's — dropped, it would leave its listens, analysis and spent
# demo play on a track no album holds. Formatted with the three comparisons.
_SAME_RECORDING_SQL = """
    SELECT f.track_id::text AS old, k.track_id::text AS new
      FROM album_tracks f
      JOIN album_tracks k ON k.album_id = CAST(:keeper AS uuid) AND k.track_id <> f.track_id
                         AND k.recording_mbid IS NOT NULL AND NOT {k_f}
     WHERE f.album_id = CAST(:folded AS uuid) AND f.recording_mbid IS NOT NULL
       AND (SELECT count(*) FROM album_tracks k2 WHERE k2.album_id = k.album_id
                AND k2.recording_mbid IS NOT NULL AND NOT {k2_f}) = 1
       AND (SELECT count(*) FROM album_tracks f2 WHERE f2.album_id = f.album_id
                AND f2.recording_mbid IS NOT NULL AND NOT {f2_f}) = 1
       AND (SELECT count(*) FROM album_tracks o WHERE o.track_id = f.track_id) = 1
       AND NOT EXISTS (SELECT 1 FROM media_files m WHERE m.track_id = f.track_id)
       AND NOT EXISTS (SELECT 1 FROM hqp_library_files h WHERE h.track_id = f.track_id)
"""


def fold_group_rows(db, groups=None, into_copies: bool = True) -> Dict[str, int]:
    """One release group, one row of this node's own (B-519): each row
    _GROUP_FOLDS_SQL names among `groups` (None: every group) folds into the
    row that stands for its group by the canon's album merge
    (canon.identity._update_album_uuid: its genres, descriptions, sessions,
    the owner's rating, cover and year go along; the group is the same, its
    confidence the keeper's unless the keeper names none — the merge's pair
    rule, B-436), then the tracks of its
    slots nothing refers to any more go (ORPHAN_TRACK_SQL: a heard, analysed
    or queued one stays). Its artist links go along onto a keeper with no
    copy; an owned album's artists are its files', and MusicBrainz's credit
    is its album_credits — as the mint links no member to a group owned
    elsewhere (held_elsewhere), the folded row's links do not land there,
    where a link no file of the album credits would be the album's artist
    to every pick by id. Where the keeper holds a tracklist the folded row's
    slots are dropped, not moved — it may be another release of the group
    (B-267 (a)) —, a slot of a recording one of the keeper's slots holds
    first merging its track into that slot's (_SAME_RECORDING_SQL), whose
    primary credit stays its own (as seed_import._take_places keeps it); else
    they move, and on a keeper with a copy they go onto the copy's tracks
    (canon.occurrence.slots_onto_copies) — the state of a rip that landed on
    its phantom's id. No file's track changes. `into_copies` false leaves
    the pairs whose keeper has a copy (a node fed by slices: its group is
    the editions step's to confirm). Idempotent. The derives' lock first
    (a merge carries credits; the slots and the orphans are theirs too), on
    `db`'s transaction; the caller commits."""
    from sqlalchemy import text
    from canon.identity import ORPHAN_TRACK_SQL, _update_album_uuid, _update_track_uuid
    from canon.occurrence import _SAME_RECORDING_NOT, slots_onto_copies
    from credits import lock_credits
    same = text(_SAME_RECORDING_SQL.format(
        k_f=_SAME_RECORDING_NOT.format(a="k.recording_mbid", b="f.recording_mbid"),
        k2_f=_SAME_RECORDING_NOT.format(a="k2.recording_mbid", b="f.recording_mbid"),
        f2_f=_SAME_RECORDING_NOT.format(a="f2.recording_mbid", b="f.recording_mbid")))
    st = {"pairs": 0, "slots_dropped": 0, "tracks_merged": 0, "tracks_removed": 0}
    gs = None if groups is None else sorted({str(g) for g in groups})
    if gs == []:
        return st
    lock_credits(db)
    pairs = db.execute(text(_GROUP_FOLDS_SQL), {"groups": gs, "into_copies": into_copies}).mappings().all()
    if not pairs:
        return st
    tracks = [r[0] for r in db.execute(text(
        "SELECT DISTINCT track_id::text FROM album_tracks WHERE album_id = ANY(CAST(:f AS uuid[]))"),
        {"f": [p["folded"] for p in pairs]})]
    for p in pairs:
        pair = {"folded": p["folded"], "keeper": p["keeper"]}
        merges = db.execute(same, pair).all()
        st["slots_dropped"] += db.execute(text("""
            DELETE FROM album_tracks f WHERE f.album_id = CAST(:folded AS uuid)
               AND EXISTS (SELECT 1 FROM album_tracks k WHERE k.album_id = CAST(:keeper AS uuid))"""),
            pair).rowcount
        for old, new in merges:         # their slots gone, each track held by nothing
            heads = db.execute(text("SELECT array_agg(artist_id::text) FROM track_artists "
                                    "WHERE track_id = CAST(:t AS uuid) AND role = 'primary'"),
                               {"t": new}).scalar()
            _update_track_uuid(db, old, new)
            if heads:
                db.execute(text("DELETE FROM track_artists WHERE track_id = CAST(:t AS uuid) "
                                "AND role = 'primary' AND NOT artist_id = ANY(CAST(:h AS uuid[]))"),
                           {"t": new, "h": heads})
        st["tracks_merged"] += len(merges)
        if p["held"]:
            db.execute(text("DELETE FROM album_artists WHERE album_id = CAST(:folded AS uuid)"), pair)
        _update_album_uuid(db, p["folded"], p["keeper"])
    st["pairs"] = len(pairs)
    held = sorted({p["keeper"] for p in pairs if p["held"]})
    if held:
        slots_onto_copies(db, held)
    st["tracks_removed"] = db.execute(text(
        f"DELETE FROM tracks t WHERE t.id = ANY(CAST(:t AS uuid[])) AND {ORPHAN_TRACK_SQL.format(t='t')}"),
        {"t": tracks}).rowcount
    logger.info("rows of a release group folded into the row that stands for it: %s", st)
    return st


def wake_group_rows(db) -> int:
    """On a node fed by slices, the pairs fold_group_rows leaves without
    `into_copies`: the primary artists of each keeper with a copy due again
    (`last_mb_sync`), whose pass's editions step confirms the album's group
    on MusicBrainz's answers and folds the group's rows there. Returns the
    artists woken."""
    from sqlalchemy import text
    return db.execute(text(f"""
        UPDATE artists ar SET last_mb_sync = NULL
         WHERE ar.last_mb_sync IS NOT NULL AND ar.id IN (
               SELECT aa.artist_id FROM ({_GROUP_FOLDS_SQL}) p
                 JOIN album_artists aa ON aa.album_id = CAST(p.keeper AS uuid) AND aa.role = 'primary'
                WHERE p.held)"""), {"groups": None, "into_copies": True}).rowcount


def _upsert_phantom_album(artist_id: str, artist_name: str, rg: dict,
                          artist_mbid: str, shelf: list) -> tuple[Optional[str], bool]:
    """Persist one missing release-group as a phantom album + artist link.
    Returns ``(album_id, inserted)``; album_id is None when the UUID
    collided with an owned row, with a row another author gave (its group
    is its author's word, never rebound here), with a row the AI canon
    grouped (a copy gone, its row held by slots), or with a phantom bound to
    another group of `shelf` (the reconcile's missing groups — the guard
    suppressed the upsert).

    A release-group already in the DB under another UUID (a collaboration
    synced from the other member first) only gains the artist link — the
    rg MBID is the real identity, the name-keyed UUID is just the row key.
    The ON CONFLICT guard (`WHERE NOT EXISTS album_variants`) makes the
    upsert a no-op on an owned album, so an owned record's data can never
    be clobbered even if a UUID somehow collides.

    Two groups of one shelf can share the name-keyed UUID (an album and an
    EP both titled after the artist). The row stays the group's that holds
    it: rebound to the other on every reconcile and back, it changed its
    group and year twice in one pass (while the album layer was sealed, its
    seal shed each time and signed again over the same content — the batch
    root it was once stamped under, which stopped the master's notary,
    2026-11-16). A row
    bound to a group the shelf no longer lists is free to be rebound. Not
    one bound to a group of the shelf with no tracklist yet: every upsert
    of a pass runs before its tracklists, so the second group would take
    the first's fresh row and its tracklist would re-key the first's slot
    tracks — listens and analysis with them — into its own (round 2 of the
    review). Which group the row's first mint takes is the caller's: one
    that cannot be given a tracklist never gets there.
    """
    from canon.identity import AUTHORED_ELSEWHERE
    # The row that stands for the group (GROUP_ROW_ORDER). Never a row the AI
    # canon grouped: its group is a judgment of the copy it had, no row of
    # the group's to mint a tracklist on once the copy is gone.
    existing = db_query_one(f"""
        SELECT al.id::text FROM albums al
         WHERE al.musicbrainz_id = %(rg)s::uuid
           AND al.mb_match_confidence IS DISTINCT FROM 'ai'
         ORDER BY {GROUP_ROW_ORDER.format(a="al")}
         LIMIT 1""", {"rg": rg["rg_mbid"]})
    if existing:
        db_execute("""
            INSERT INTO album_artists (album_id, artist_id, role, mbid)
            VALUES (%(al)s::uuid, %(ar)s::uuid, 'primary', %(mbid)s::uuid)
            ON CONFLICT DO NOTHING
        """, {"al": existing["id"], "ar": artist_id, "mbid": artist_mbid})
        # Refresh phantom metadata that arrived after the row was minted —
        # e.g. release years appear only once a dump reload fills
        # mb_release_country. Owned rows stay untouched (same guard), and a
        # row another author gave keeps its year as given.
        db_execute(f"""
            UPDATE albums SET
                release_year = COALESCE(%(year)s, release_year),
                updated_at = now()
            WHERE id = %(al)s::uuid
              AND COALESCE(%(year)s, release_year) IS DISTINCT FROM release_year
              AND NOT {AUTHORED_ELSEWHERE.format(a="albums")}
              AND NOT EXISTS (SELECT 1 FROM album_variants av
                              WHERE av.album_id = albums.id)
        """, {"al": existing["id"], "year": rg.get("first_year")})
        return existing["id"], False

    from transliterate import latinize
    aid = str(album_uuid(rg["title"], artist_name))
    res = db_execute(f"""
        WITH up AS (
            INSERT INTO albums (id, title, title_latin, release_year, musicbrainz_id, cover_url)
            VALUES (%(id)s::uuid, %(title)s, %(title_latin)s, %(year)s, %(rg)s::uuid, %(cover)s)
            ON CONFLICT (id) DO UPDATE
                SET musicbrainz_id = EXCLUDED.musicbrainz_id,
                    cover_url = EXCLUDED.cover_url,
                    release_year = COALESCE(EXCLUDED.release_year, albums.release_year),
                    updated_at = now()
                WHERE NOT EXISTS (
                    SELECT 1 FROM album_variants av WHERE av.album_id = albums.id
                )
                  AND NOT {AUTHORED_ELSEWHERE.format(a="albums")}
                  AND albums.mb_match_confidence IS DISTINCT FROM 'ai'
                  AND (albums.musicbrainz_id IS NULL
                       OR NOT (albums.musicbrainz_id::text = ANY(%(shelf)s)))
            RETURNING id, (xmax = 0) AS inserted
        ),
        link AS (
            INSERT INTO album_artists (album_id, artist_id, role, mbid)
            SELECT id, %(ar)s::uuid, 'primary', %(mbid)s::uuid FROM up
            ON CONFLICT DO NOTHING
        )
        SELECT inserted FROM up
    """, {
        "id": aid,
        "title": rg["title"],
        "title_latin": latinize(rg["title"]),
        "year": rg.get("first_year"),  # None until a dump refresh loads mb_release_country
        "rg": rg["rg_mbid"],
        "cover": _CAA_FRONT_URL.format(rg=rg["rg_mbid"]),
        "ar": artist_id,
        "mbid": artist_mbid,
        "shelf": shelf,
    })
    if not res:
        logger.debug("phantom %s (%s): its id is a row with a copy, another author's or another "
                     "group of the shelf — not minted", aid, rg["rg_mbid"])
        return None, False
    return aid, bool(res.get("inserted"))


# mb_release.status id (MB InsertDefaultRows): 1 = Official.
_MB_RELEASE_STATUS_OFFICIAL = 1
_MB_LANGUAGE_ENGLISH = 120       # MB language id; 3.5M of its ~4.4M releases


def _release_date_key(release: dict) -> tuple:
    """Sortable (year, month, day) for a release, unknown parts and undated
    releases last."""
    date = release.get("release_date") or []
    return tuple((date[i] if i < len(date) and date[i] is not None else 9999)
                 for i in range(3))


def _script_tier(release: dict) -> int:
    """How Latin this tracklist reads: 0 = essentially all, 1 = mixed, 2 = not.

    This is about REACH, not legibility. A provider is searched by the words
    we hold, and `_corroborate` lines a catalog album up against ours by title
    — so a tracklist in katakana matches nothing on a catalog that sells the
    same album in romaji, and the album resolves nowhere at all. Haruomi
    Hosono's "Pacific" is on Deezer as Saigono Rakuen / Coral Reef / Cosmic
    Surfin', second for second the MB romaji edition; against MB's Japanese
    pressing (最後の楽園 / コーラル・リーフ) not one pair would form. Its
    barcode does not rescue it either — the release Deezer's UPC names carries
    Japanese titles in MB, so the tracklist still fails to line up.

    Measured off the TITLES, never MB's `script` field, which is unreliable:
    that same "Pacific" has a script=Latin release titled in katakana, and
    trusting the field moved 26 picks to buy 10 Latin tracklists where reading
    the titles moved 17 to buy 14. Coarse tiers so an accented word never
    moves a pick; a tracklist of pure digits counts as Latin.
    """
    letters = [c for t in release["tracks"] for c in (t["title"] or "") if c.isalpha()]
    if not letters:
        return 0
    share = sum(1 for c in letters if c.isascii()) / len(letters)
    return 0 if share >= 0.9 else (1 if share >= 0.5 else 2)


def _unnamed_tracks(release: dict) -> int:
    """Slots the catalog left without a name. "[untitled]" is MB's marker for
    what a DISC carries and no one titled — a pregap, a hidden track, a data
    session: Menahan Street Band's "Make the Road by Walking" CD ends on an
    8-second [untitled] where the digital edition of the same 11 tracks simply
    ends. Such a slot is an artefact of the medium, not a work: it names
    nothing a provider could resolve and nothing a listener asked for."""
    return sum(1 for t in release["tracks"]
               if (t["title"] or "").strip().lower() in ("", "[untitled]"))


def _pick_canonical_release(releases: List[dict],
                            covering: frozenset = frozenset()) -> Optional[dict]:
    """The release whose tracklist represents the phantom album.

    Official releases only when there are any. Among them the tracklist
    length shared by the MOST releases wins: reissues mirror the original
    edition, deluxe and box editions are the outliers — Master of Puppets
    is 65 official releases of 8 tracks, three of 137 and one box of 196,
    and Kind of Blue is decades of 5-track vinyl, cassette and CD against a
    handful of Legacy editions at 6..21. Until 2026-08-29 the rule was "the
    most complete tracklist", which picked that box.

    A LOCALIZED pressing then loses to an English one. MB records the
    language a release prints its own titles in, and a national edition
    prints them translated: Emahoy Tsegué-Maryam Guèbrou's album is one
    German 1967 pressing ("Der heimatlose Wanderer") against four English
    ones ("The Homeless Wanderer"), and the earliest-date rule alone took
    the German. Translated titles are the wrong ones to hold everywhere at
    once — streaming catalogs index the international spelling, so the
    resolve searches for words no provider carries; an owner whose rip is
    tagged in English never collapses onto the phantom, so P2P keeps two
    identities for one album; and Sautium's audience is not German. English
    is the tie-break, not a filter: a release group with no English edition
    (a Japanese-only pressing) is untouched, and among English editions the
    order below decides as before.

    A tracklist a catalog cannot be searched by then loses to one it can
    (`_script_tier`), and a pressing that leaves slots UNNAMED loses to one
    that names them all. Two editions can share a tracklist length and still not the same
    tracklist: the "Make the Road by Walking" CD spends its 11th slot on an
    8-second [untitled] pregap and merges two works into its 10th, where the
    digital edition of the same 11 names every one. Counting slots cannot
    tell them apart, and the artefact then sits in the album view as a track
    nothing can resolve.

    Ties then go to the earliest-dated release (the original edition), then
    the shorter tracklist, then the lowest gid — deterministic, so a re-sync
    picks the same release. Releases with no tracks never win, and within
    the winning tracklist shape a fully timed release outranks every other
    tie-break; an album whose modal shape has no fully timed edition is not
    minted at all (see _fully_timed).

    `covering` (a seed pick with a copy here): the recordings of the copy's
    files — the release most like it comes first (_pick_order).
    """
    order = _pick_order(releases, covering)
    return order[0] if order and _fully_timed(order[0]) else None


def _pick_order(releases: List[dict], covering: frozenset = frozenset()) -> List[dict]:
    """The releases of a group in _pick_canonical_release's order: official
    ones only when there are any, the modal tracklist shape first, then the
    pick's tie-breaks — the order a node without the dump asks MusicBrainz to
    confirm them in (_confirmed_release).

    With `covering`, the recordings of a seed pick's copy here, a fully timed
    release first, then the one with the most in common with them, before the
    shape: the pick's tracklist is then the edition whose audio the node
    analysed, its slots the copy's recordings, which slots_onto_copies puts on
    the files' tracks (CARRY-BY-ID-1: the modal edition left a remaster's copy
    with no slot of its own, its analysis off the seed). In common and not
    held: a disc of a box beside the album on one card (CARD-NAME-1) would
    else give every node the box's tracklist."""
    pool = [r for r in releases if r.get("tracks")]
    if not pool:
        return []
    official = [r for r in pool if r.get("status") == _MB_RELEASE_STATUS_OFFICIAL]
    pool = official or pool
    votes = Counter(len(r["tracks"]) for r in pool)
    top = max(votes.values())

    def held(r: dict) -> tuple:
        if not covering:
            return ()
        its = {t["recording_mbid"] for t in r["tracks"]}
        return (not _fully_timed(r), -len(covering & its) / len(covering | its))
    return sorted(pool, key=lambda r: (*held(r), votes[len(r["tracks"])] != top,
                                       not _fully_timed(r),
                                       r.get("language") != _MB_LANGUAGE_ENGLISH,
                                       _script_tier(r), _unnamed_tracks(r),
                                       _release_date_key(r), len(r["tracks"]), r["release_mbid"]))


# Releases of a group a node without the dump asks MusicBrainz about for one
# phantom tracklist, in the pick's order, before it declines the album.
_CONFIRM_CANDIDATES = 3


def _answer_track(t: dict) -> dict:
    """A track of MusicBrainz's release answer in mb_local's tracklist shape."""
    credit = t["credit"]
    return {"title": t["title"] or "", "length_ms": t["length_ms"],
            "recording_mbid": t["recording"], "recording_name": t["recording_title"],
            "disc": t["disc"], "position": t["position"],
            "credit": "".join(c["credited_as"] + c["join"] for c in credit),
            "credit_artist_mbid": credit[0]["artist"] if len(credit) == 1 else None,
            "credit_names": [{"name": c["name"], "gid": c["artist"],
                              "credited_as": c["credited_as"], "join": c["join"]}
                             for c in credit]}


def _answered_release(rg_mbid: str, release_mbid: str, asks: mb_answers.Asks) -> object:
    """The release with its tracklist as MusicBrainz answers it — its titles,
    lengths, recordings and credits. False where MusicBrainz does not file it
    under this group (or under the group a merge made of it) or leaves a slot
    untimed; WAIT while an answer is missing (noted in `asks`)."""
    from canon import confirm
    ans = confirm.release(release_mbid, asks)
    if ans is confirm.WAIT:
        return confirm.WAIT
    if not ans.known:
        return False
    same = confirm.same("release_group", rg_mbid,
                        (ans.data.get("group") or {}).get("mbid"), asks)
    if same is confirm.WAIT:
        return confirm.WAIT
    tracks = [_answer_track(t) for t in ans.data["tracks"]]
    if same and tracks and all(t["length_ms"] for t in tracks):
        return {"release_mbid": ans.mbid, "name": ans.data["title"], "tracks": tracks}
    return False


def _confirmed_release(rg_mbid: str, asks, covering: frozenset = frozenset()) -> object:
    """A phantom album's tracklist on a node without the dump: the slice's
    candidates in the pick's order (`covering` as _pick_order's), each asked
    of MusicBrainz in turn, and the first it answers for the group
    (_answered_release) is the one taken: a slice that names another real
    release of the group steers it to a real edition. None when no
    candidate holds; WAIT while an answer is missing (noted in `asks`)."""
    from canon import confirm
    for rel in _pick_order(mb.fetch_release_tracklists(rg_mbid), covering)[:_CONFIRM_CANDIDATES]:
        held = _answered_release(rg_mbid, rel["release_mbid"], asks)
        if held is confirm.WAIT:
            return confirm.WAIT
        if held:
            return held
    return None


def named_edition(rg_mbid: str, release_mbid: str, asks: mb_answers.Asks) -> object:
    """The release a seed pick names (seed_manifest.releases) with its
    tracklist, as MusicBrainz's data here has it: of the pick's group, every
    slot timed. False where it is not here so; WAIT while a node without the
    dump lacks MusicBrainz's answer (noted in `asks`). Never another release
    in its place: what a caller does without it, it says."""
    from canon import confirm
    if confirm.required():
        return _answered_release(rg_mbid, release_mbid, asks)
    return next((r for r in mb.fetch_release_tracklists(rg_mbid)
                 if r["release_mbid"] == release_mbid and r["tracks"] and _fully_timed(r)), False)


def _fully_timed(release: dict) -> bool:
    """Every slot of the release carries a catalog length — the track's own
    or its recording's (mb_local COALESCEs the two; a recording's length is
    MB's datum for the same recording, not a guess). Reliability over
    coverage (2026-09-02): a slot without a length is a slot the streaming
    resolve holds to nothing, so a provider's wrong listing passes, the
    stream enricher then seals analysis of the wrong audio and carry spreads
    it over P2P. A release that leaves one slot blank therefore does not
    represent the album — the pick prefers a fully timed edition of the
    same tracklist shape and declines the album when there is none. This
    replaced borrowing lengths across editions by track title
    (_sibling_lengths) and minting the timed slots of a half-timed release,
    both of which traded exactly that reliability for coverage."""
    return all(t["length_ms"] for t in release["tracks"])


def _carry_rekeyed_slots(album_id: str, slot_rows: list, slot_artists: dict,
                         occurrences: dict) -> int:
    """Slots whose current track is not the one about to claim them: move the
    old track's data onto the new uuid BEFORE the upsert — a rename, or a
    merge when the new uuid already exists (the rip the user made since) —
    so the slot's DO UPDATE is a no-op and nothing analysed, listened to or
    owned is stranded on a row no tracklist points at. The moved track takes
    the MB title and the occurrence its new uuid was derived from and exactly
    the slot's artist as primary (the rename carried the old link along)."""
    current = {(r["disc"], r["position"]): r["track_id"] for r in db_query("""
        SELECT disc, position, track_id::text AS track_id
        FROM album_tracks WHERE album_id = %(al)s::uuid""", {"al": album_id})}
    moves = [(current[(d, pos)], tid, title)
             for (_, tid, d, pos, _, _), title in slot_rows
             if (d, pos) in current and current[(d, pos)] != tid]
    if not moves:
        return 0
    # A copy's file's track is file_identity's, never the mint's to rename (a
    # seed pick's tracklist written over its copy): its slot re-points to the
    # mint's track below, and slots_onto_copies brings it back onto the file's.
    on_copy = {r["track_id"] for r in db_query("""
        SELECT DISTINCT f.track_id::text AS track_id
          FROM owned_files f JOIN album_variants av ON av.id = f.album_variant_id
         WHERE av.album_id = %(al)s::uuid
           AND f.track_id = ANY(CAST(%(olds)s AS uuid[]))""",
        {"al": album_id, "olds": sorted({old for old, _, _ in moves})})}
    moves = [m for m in moves if m[0] not in on_copy]
    if not moves:
        return 0
    # Only a row this album holds ALONE is this album's to rename.
    # _update_track_uuid renames the ROW, and every slot that points at it
    # follows by cascade — so renaming a row that other slots still reference
    # (another album's, an owned album's, or a slot of this album bound for
    # a different uuid) drags all of them onto a uuid derived from THIS
    # slot's credit. That is how the 2026-08-25 "Various Artists" re-mint
    # turned one compilation slot's "Pictures of You" into Joy Electric's
    # uuid and took 112 other recordings — The Cure's own among them — with
    # it. A shared row keeps its data and its other slots; the slot simply
    # re-points to its own row in the upsert below.
    wanted: dict = {}
    for old, new, _ in moves:
        wanted.setdefault(old, set()).add(new)
    refs = {r["track_id"]: r["n"] for r in db_query("""
        SELECT track_id::text AS track_id, count(*) AS n
        FROM album_tracks WHERE track_id = ANY(CAST(%(olds)s AS uuid[]))
        GROUP BY track_id""", {"olds": list(wanted)})}
    leaving = Counter(old for old, _, _ in moves)
    exclusive = {old for old, news in wanted.items()
                 if len(news) == 1 and refs.get(old, 0) == leaving[old]}
    moves = list({(old, new): (old, new, title) for old, new, title in moves
                  if old in exclusive}.values())
    if not moves:
        return 0
    from transliterate import latinize
    from canon.identity import _update_track_uuid
    from database import SessionLocal
    from sqlalchemy import text as _sql
    db = SessionLocal()
    try:
        for old, new, title in moves:
            _update_track_uuid(db, old, new)
            db.execute(_sql("UPDATE tracks SET title = :t, title_latin = :tl "
                            "WHERE id = :id AND title <> :t"),
                       {"t": title, "tl": latinize(title), "id": new})
            db.execute(_sql("UPDATE tracks SET occurrence = :k WHERE id = :id AND occurrence <> :k"),
                       {"k": occurrences[new], "id": new})
            db.execute(_sql("DELETE FROM track_artists WHERE track_id = :id "
                            "AND role = 'primary' AND artist_id <> :ar"),
                       {"id": new, "ar": slot_artists[new]})
        db.commit()
    finally:
        db.close()
    return len(moves)


def album_artist_rows(album_id: str, artist_id: str) -> list:
    """The album's artists and the syncing artist's anchors: who a credit's
    head may be (slot_keys)."""
    return db_query("""
        SELECT a.id::text AS id, a.name, aa.mbid::text AS mbid
        FROM album_artists aa JOIN artists a ON a.id = aa.artist_id
        WHERE aa.album_id = %(al)s::uuid
        UNION
        SELECT a.id::text, a.name, am.mbid::text
        FROM artist_mbids am JOIN artists a ON a.id = am.artist_id
        WHERE am.artist_id = %(ar)s::uuid
    """, {"al": album_id, "ar": artist_id})


def slot_keys(album_id: str, artist_id: str, artist_name: str, tracks: list,
              named: bool = True, album_rows: Optional[list] = None) -> List[dict]:
    """The mint's one keying of a release's tracks as one album's slots — the
    mint itself, and every rule that puts a minted slot back on its key (the
    slot-name step, the file layer's rehome: one rule, B-267 (c)). Each track
    in mb_local's tracklist shape gives a slot keyed by its minted title
    (canon.occurrence.minted_title: the print, spelt as its recording is
    named where the name says what the print says), the PRIMARY artist of
    its own credit, and its place among the release's tracks of that title
    and artist in disc and position order.

    The credit's head is taken from the catalog's structure: MB keeps a
    credit as an ordered list of artists with join phrases and merely renders
    the string, so the first member is the primary whatever phrase follows it
    — "feat.", "&", ";" alike — and the others ride as featured credits. A
    head that is one of the album's artists (same MB gid, or the same name)
    is that artist's row, not the row of whichever artist's discography sync
    happens to be minting: a three-way album credit (Floating Points, Pharoah
    Sanders & the London Symphony Orchestra) minted from the orchestra's
    discography keyed every slot under the orchestra, which then sat as
    primary and featured at once. Any other head — a compilation entry, an
    alias, a guest on a split — is a row of its own name (`head_new`), with
    no MB anchor: an anchor would put it into stale_canonized_artists'
    discography re-derive, the fan-out the engagement rule forbids; the
    anchor arrives the day the user engages with the artist
    (canon.phantom.canonize_engaged_credit_heads). A track with no title is
    no slot. `named` false keys by the print alone, as the mint did before it
    took its recording's name (CANON-SYNC-1C L-c): how a slot minted then
    was keyed.

    This is the canonical form; canon's job is to bring a rip's tag — a
    lossy, composed copy of it — to this form with heuristics, and the mint,
    born from the source, applies none of them. Until 2026-08-29 the slot
    carried the whole printed credit (19k phantom "X feat. Y" artist rows),
    and until 2026-08-25 the album artist, so a "Various Artists" phantom
    could never collapse with a rip (530 same-recording pairs on the master
    under two uuids)."""
    from canon.occurrence import minted_title
    if album_rows is None:
        album_rows = album_artist_rows(album_id, artist_id)
    album_by_mbid = {r["mbid"]: (r["id"], r["name"]) for r in album_rows if r["mbid"]}
    album_by_key = {normalize(r["name"]): (r["id"], r["name"]) for r in album_rows}
    album_by_key.setdefault(normalize(artist_name), (artist_id, artist_name))
    out: List[dict] = []
    # Two slots of the release titled alike are two tracks: the k-th is
    # minted at its place (canon.occurrence), as a copy's files are.
    places: dict = defaultdict(int)
    for tr in sorted(tracks, key=lambda t: (t["disc"] or 1, t["position"])):
        # MB has pathological titles past the column's 500 chars; clamp
        # BEFORE the UUID so identity keys on the stored value.
        printed = (tr["title"] or "").strip()
        title = (minted_title(printed, tr.get("recording_name")) if named else printed)[:500]
        if not title:
            continue
        credit = (tr.get("credit") or "").strip()[:500]
        members = tr.get("credit_names") or []
        if members:
            head = (members[0].get("name") or "").strip()[:500]
            head_gid = members[0].get("gid")
            featured = [n for n in ((m.get("name") or "").strip()[:500]
                                    for m in members[1:]) if n]
        else:
            head, head_gid, featured = credit, tr.get("credit_artist_mbid"), []
        own = (album_by_mbid.get(head_gid) if head_gid else None) \
            or album_by_key.get(normalize(head)) if head else None
        head_new = False
        if not head:
            head_id, head_name = artist_id, artist_name
        elif own:
            head_id, head_name = own
        else:
            head_id, head_name, head_new = str(artist_uuid(head)), head, True
        places[song_key(title, head_name)] += 1
        occurrence = places[song_key(title, head_name)]
        out.append({"disc": tr["disc"] or 1, "position": tr["position"], "title": title,
                    "occurrence": occurrence, "track_id": str(track_uuid(title, head_name, occurrence)),
                    "head_id": head_id, "head": head_name, "head_new": head_new,
                    # a credit that names its head again names one artist
                    "featured": [(fid, n) for fid, n in ((str(artist_uuid(n)), n) for n in featured)
                                 if fid != head_id],
                    "recording_mbid": tr["recording_mbid"], "length_ms": tr["length_ms"]})
    return out


def _persist_phantom_tracklist(album_id: str, artist_id: str, artist_name: str, rg_mbid: str,
                               asks=None, keep_agreeing: bool = False,
                               covering: frozenset = frozenset(), another_record: bool = False,
                               edition: Optional[str] = None) -> Optional[int]:
    """Persist the canonical MB tracklist of one phantom album as
    tracks + track_artists + album_tracks rows — deliberately NO files
    (owned_files is the owned/phantom discriminator; a later rip, or a
    copy in an HQPlayer's library, collapses onto the same `track_uuid`
    row and simply gains files).

    Each slot is keyed by slot_keys: its minted title, the head of the
    track's own credit and its place.

    Idempotent: slot upserts on the (album, disc, position) PK; track rows
    never clobber existing titles. A slot that moves to another uuid (a
    re-mint after a credit or normalization change, an MB retitle) carries
    its analysis, listens and files along instead of orphaning them. Slots
    the picked release does not name are removed — the tracklist is the
    pick's, exactly; a track left with no slot keeps its row if it carries
    analysis (delete_orphan_tracks spares it). Returns slots written.

    On a node without the dump the tracklist is MusicBrainz's answer for the
    release the slice's pick nominates (_confirmed_release): its titles, its
    lengths, its credits. None while that answer is missing — queued in
    `asks`, or in this call's own when the caller keeps none.

    `keep_agreeing` (a seed pick's rule, sync_artist_discography): nothing
    is written where the album's slots already are the release's places
    (_agrees) — 0; the write takes the derives' lock first. `covering`, the
    recordings of its copy here, picks the release (_pick_order); `edition`,
    the release the manifest names for the pick, stands before any picking:
    where it is not here (named_edition) the album keeps the slots it has,
    and the log and the seed's report say so.

    `another_record` (canon.content._unmint): the album's places are another
    record's of its title, not this one's respelt. None of what they gathered
    comes along, and the album takes the group in the one transaction with
    its tracklist: a node stopped between the two would not know them apart.
    """
    from transliterate import latinize
    from canon import confirm
    if edition:
        best = named_edition(rg_mbid, edition, asks)
        if best is confirm.WAIT:
            return None
        if not best:
            logger.error("seed pick %s: the release its manifest names, %s, is not here as a fully timed "
                         "release of its group %s — its tracklist stays as it is", album_id, edition, rg_mbid)
            return 0
    elif confirm.required():
        own = asks is None
        if own:
            asks = mb_answers.Asks("discography", artist_id, mb_answers.PRIORITY_DISCOVERY)
        best = _confirmed_release(rg_mbid, asks, covering)
        if own:
            asks.flush()
        if best is confirm.WAIT:
            return None
        if best is None:
            logger.info("phantom %s (%s): MusicBrainz confirms no fully timed release "
                        "the slice names for the group — not minting", album_id, rg_mbid)
            return 0
    else:
        releases = mb.fetch_release_tracklists(rg_mbid)
        best = _pick_canonical_release(releases, covering)
        if not best:
            if releases:
                logger.info("phantom %s (%s): no fully timed release of the album's "
                            "tracklist shape — not minting", album_id, rg_mbid)
            return 0

    track_rows, artist_rows, credit_rows, slot_rows = [], [], [], []
    slot_artists: dict = {}
    for k in slot_keys(album_id, artist_id, artist_name, best["tracks"]):
        tid = k["track_id"]
        if k["head_new"]:
            credit_rows.append((k["head_id"], k["head"], latinize(k["head"])))
        track_rows.append((tid, k["title"], latinize(k["title"]), k["occurrence"]))
        artist_rows.append((tid, "primary", k["head_id"]))
        for fid, name in k["featured"]:
            credit_rows.append((fid, name, latinize(name)))
            artist_rows.append((tid, "featured", fid))
        slot_artists[tid] = k["head_id"]
        slot_rows.append(((album_id, tid, k["disc"], k["position"],
                           k["recording_mbid"], k["length_ms"]), k["title"]))
    if not slot_rows:
        return 0
    if keep_agreeing and _agrees(album_id, slot_rows):
        return 0
    if not another_record:
        _carry_rekeyed_slots(album_id, slot_rows, slot_artists, {r[0]: r[3] for r in track_rows})

    with get_conn() as conn:
        with conn.cursor() as cur:
            if keep_agreeing or another_record:
                # The album may hold a copy, whose slots the settles move
                # under the derives' lock: taken first, as every writer of
                # those slots takes it (credits.lock_credits).
                from credits import CREDITS_LOCK_KEY
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (CREDITS_LOCK_KEY,))
            if credit_rows:
                execute_values(cur, """
                    INSERT INTO artists (id, name, name_latin) VALUES %s
                    ON CONFLICT (id) DO NOTHING
                """, credit_rows, template="(%s::uuid, %s, %s)")
            execute_values(cur, """
                INSERT INTO tracks (id, title, title_latin, occurrence) VALUES %s
                ON CONFLICT (id) DO NOTHING
            """, track_rows, template="(%s::uuid, %s, %s, %s)")
            execute_values(cur, """
                INSERT INTO track_artists (track_id, role, artist_id) VALUES %s
                ON CONFLICT DO NOTHING
            """, artist_rows, template="(%s::uuid, %s::credit_role, %s::uuid)")
            # The credit is the whole of a slot's featured list: a featured row
            # the catalog no longer names (an earlier mint rule's compound, a
            # retired credit) comes off, or it would outlive every re-mint —
            # but never one an owned file of the track names (source).
            featured_rows = [(t, a) for t, r, a in artist_rows if r == "featured"]
            cur.execute("""
                DELETE FROM track_artists ta
                WHERE ta.role = 'featured' AND ta.source IS NULL
                  AND ta.track_id = ANY(%(tids)s::uuid[])
                  AND NOT EXISTS (
                      SELECT 1 FROM unnest(%(ftids)s::uuid[], %(fids)s::uuid[]) AS f(track_id, artist_id)
                      WHERE f.track_id = ta.track_id AND f.artist_id = ta.artist_id)
            """, {"tids": [r[0] for r in track_rows],
                  "ftids": [t for t, _ in featured_rows],
                  "fids": [a for _, a in featured_rows]})
            execute_values(cur, """
                INSERT INTO album_tracks
                    (album_id, track_id, disc, position, recording_mbid, length_ms)
                VALUES %s
                ON CONFLICT (album_id, disc, position)
                DO UPDATE SET track_id = EXCLUDED.track_id,
                              recording_mbid = EXCLUDED.recording_mbid,
                              length_ms = EXCLUDED.length_ms,
                              updated_at = now()
            """, [row for row, _ in slot_rows],
                template="(%s::uuid, %s::uuid, %s, %s, %s::uuid, %s)")
            cur.execute("""
                DELETE FROM album_tracks atr
                WHERE atr.album_id = %(al)s::uuid
                  AND NOT EXISTS (
                      SELECT 1 FROM unnest(%(discs)s::int[], %(positions)s::int[]) AS s(disc, position)
                      WHERE s.disc = atr.disc AND s.position = atr.position)
            """, {"al": album_id,
                  "discs": [row[2] for row, _ in slot_rows],
                  "positions": [row[3] for row, _ in slot_rows]})
            if another_record:
                cur.execute("UPDATE albums SET musicbrainz_id = %s::uuid, mb_match_confidence = 'overlap_verified' "
                            "WHERE id = %s::uuid", (rg_mbid, album_id))
        conn.commit()
    return len(slot_rows)


def _agrees(album_id: str, slot_rows: list) -> bool:
    """The album's slots are the release's places already: the same
    (disc, position, recording, length) each, and none beside. Never their
    tracks — on an album with a copy slots_onto_copies puts a slot on its
    file's track, so the mint's track ids never agree there, and a rule
    that compared them would write the tracklist again on every pass, for
    slots_onto_copies to move back."""
    held = {(r["disc"], r["position"], r["rec"], r["length_ms"]) for r in db_query("""
        SELECT disc, position, recording_mbid::text AS rec, length_ms
          FROM album_tracks WHERE album_id = %(al)s::uuid""", {"al": album_id})}
    return held == {(row[2], row[3], row[4], row[5]) for row, _ in slot_rows}


def held_slot_keys(album_id: str, db=None) -> Optional[Dict[Tuple[int, int], dict]]:
    """The mint's keys (slot_keys) of an album's slots, read off the release
    they were minted from among the MusicBrainz rows this node holds — none
    asked: a dump node's catalogue (mb_local's tracklists of the album's
    group), on a node fed by slices the release answers it holds of that
    group. The release is one whose titled tracks are the album's places,
    more than half of them the slot's recording at the slot's position (a
    recording MusicBrainz moved or merged since the mint leaves its place
    keyless: that slot stays as it is); of several such, the one with the
    most, then — pressings of one group often hold the same recordings and
    print them apart (a national edition's translated titles, a credit
    printed otherwise) — the one whose keys the slots' tracks bear most:
    its keys before the mint took its recordings' names first (every slot
    of a node that never ran L-c's step bears them), then its keys now; the
    first in the held order on a tie. The keys are those of the places whose
    recording is the slot's. The syncing artist is the album's first primary by id (as
    remint_tracklists takes it). The album's slots are read on `db` (a
    session whose transaction may have moved them already) where given. None
    when the node holds no such release (a dump reloaded since the mint, an
    answer never had, a release MusicBrainz files under a group merged into
    the album's)."""
    from sqlalchemy import text
    from canon import confirm
    al = db_query_one("""
        SELECT al.musicbrainz_id::text AS rg, a.id::text AS artist_id, a.name AS artist_name
          FROM albums al
          JOIN album_artists aa ON aa.album_id = al.id AND aa.role = 'primary'
          JOIN artists a ON a.id = aa.artist_id
         WHERE al.id = %(al)s::uuid AND al.musicbrainz_id IS NOT NULL
         ORDER BY aa.artist_id LIMIT 1""", {"al": album_id})
    if al is None:
        return None
    sql = """SELECT disc, position, recording_mbid::text AS rec, track_id::text AS t
               FROM album_tracks WHERE album_id = CAST(:al AS uuid)"""
    rows = (db.execute(text(sql), {"al": album_id}).mappings().all() if db is not None
            else db_query(sql.replace(":al", "%(al)s"), {"al": album_id}))
    slots = {(r["disc"], r["position"]): r["rec"] for r in rows}
    now = {(r["disc"], r["position"]): r["t"] for r in rows}
    if confirm.required():
        releases = []
        for r in db_query("SELECT mbid::text AS mbid FROM mbws_releases WHERE release_group = %(rg)s::uuid "
                          "ORDER BY mbid", {"rg": al["rg"]}):
            data = mb_answers.release(r["mbid"])
            if data is not None:
                releases.append({"tracks": [_answer_track(t) for t in data["tracks"]]})
    else:
        releases = mb.fetch_release_tracklists(al["rg"])
        # a slot minted before MusicBrainz merged its recording holds the
        # merged MBID; the dump's tracklists name the recording it went into
        merged = {r["gid"]: r["now"] for r in db_query("""
            SELECT g.gid::text AS gid, r.gid::text AS now
              FROM mb_recording_gid_redirect g JOIN mb_recording r ON r.id = g.new_id
             WHERE g.gid = ANY(%(g)s::uuid[])""", {"g": sorted({v for v in slots.values() if v})})}
        slots = {p: merged.get(v, v) for p, v in slots.items()}
    best, best_score = None, None
    artists = album_artist_rows(album_id, al["artist_id"])

    def bears(keys) -> int:
        return sum(k["track_id"] == now.get((k["disc"], k["position"])) for k in keys)

    for rel in releases:
        titled = {(t["disc"] or 1, t["position"]): t["recording_mbid"]
                  for t in rel["tracks"] if (t["title"] or "").strip()}
        if titled.keys() != slots.keys():
            continue
        same = {p for p, rec in slots.items() if rec and titled[p] == rec}
        if 2 * len(same) <= len(slots):
            continue
        keys = slot_keys(album_id, al["artist_id"], al["artist_name"], rel["tracks"], album_rows=artists)
        score = (len(same),
                 bears(slot_keys(album_id, al["artist_id"], al["artist_name"], rel["tracks"], named=False,
                                 album_rows=artists)),
                 bears(keys))
        if best_score is None or score > best_score:
            best = {(k["disc"], k["position"]): k for k in keys if (k["disc"], k["position"]) in same}
            best_score = score
    return best


# The phantom slots whose recording MusicBrainz names otherwise than their
# track's title — a dump node's own catalogue, or on a node fed by slices the
# names MusicBrainz's release answers carried (mbws_recordings): the names
# the mint now takes, nothing asked for them. `{names}` is the one source.
_SLOT_NAMES_SQL = """
    SELECT DISTINCT atr.album_id::text AS album_id, t.title, rn.name AS recording
      FROM album_tracks atr
      JOIN tracks t ON t.id = atr.track_id
      JOIN {names} rn ON rn.gid = atr.recording_mbid
     WHERE rn.name <> t.title
       AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = atr.album_id)
     ORDER BY 1, 2, 3
"""


def restate_slot_names(db) -> Dict[str, int]:
    """The phantom slots minted before the mint took its recording's name
    (minted_title, CANON-SYNC-1C L-c) put on their keys — every album with no
    copy one slot of which a held name re-titles (an imported one's slots
    too). Each such slot, and
    each slot of its album whose place among its title's it changes (a slot
    titled as the old or the new name), is keyed by the mint's own rule off
    the release it was minted from among the rows the node holds
    (held_slot_keys: the credit's head, places counted by the minted title —
    one rule with the mint, B-267 (c)); the album's other slots stay as their
    author or an earlier mint keyed them. An album whose release the node no
    longer holds stays as it is until a remint (remint_tracklists: the
    reconcile mints only albums with no tracklist). The moves are
    move_slots'. Idempotent; on `db`'s transaction, the caller commits."""
    from sqlalchemy import text
    from canon import confirm
    from canon.occurrence import minted_title
    names = ("(SELECT mbid AS gid, title AS name FROM mbws_recordings)" if confirm.required()
             else "mb_recording")
    st = {"slots": 0, "renamed": 0, "merged": 0, "repointed": 0, "tracks_removed": 0,
          "albums_unheld": 0}
    titles: Dict[str, set] = defaultdict(set)
    for r in db.execute(text(_SLOT_NAMES_SQL.format(names=names))).mappings():
        new = minted_title(r["title"], r["recording"])[:500]
        if normalize(new) != normalize(r["title"]):
            titles[r["album_id"]] |= {normalize(new), normalize(r["title"])}
    moves = []
    for album in sorted(titles):
        keys = held_slot_keys(album, db)
        if keys is None:
            st["albums_unheld"] += 1
            continue
        for r in db.execute(text("""
                SELECT atr.disc, atr.position, atr.track_id::text AS track_id, t.title
                  FROM album_tracks atr JOIN tracks t ON t.id = atr.track_id
                 WHERE atr.album_id = :al ORDER BY atr.disc, atr.position"""), {"al": album}).mappings():
            k = keys.get((r["disc"], r["position"]))
            if k and k["track_id"] != r["track_id"] and (normalize(k["title"]) in titles[album]
                                                   or normalize(r["title"]) in titles[album]):
                moves.append((r["track_id"], album, r["disc"], r["position"], k))
    st.update(move_slots(db, moves))
    logger.info("phantom slots on their keys: %s", st)
    return st


def move_slots(db, moves: list) -> Dict[str, int]:
    """Each phantom slot of `moves` ([(its track, album, disc, position, its
    key — a slot_keys row)]) onto the track its key names. A track the moving
    slots alone hold, with no file, is renamed or merged by
    `_update_track_uuid` (what it carries goes along: listens, analysis); one
    something else holds too — another slot, an owned file — stays as it is,
    and the slot is re-pointed to its own track, made with the key's
    credits where none is. A track is moved before the tracks whose key it
    is: merged into while its own slots were still to leave, it would hand
    their recording's listens and analysis to the other's; a ring of such
    tracks (two spellings swapped) is opened by renaming one to a fresh id
    first. Then the albums' tracklists are settled and the tracks nothing
    refers to dropped. On `db`'s transaction."""
    import uuid as _uuid
    from sqlalchemy import text
    from canon.identity import ORPHAN_TRACK_SQL, _update_track_uuid
    from canon.occurrence import settle_slots
    from credits import lock_credits
    from transliterate import latinize
    st = {"slots": len(moves), "renamed": 0, "merged": 0, "repointed": 0, "tracks_removed": 0}
    if not moves:
        return st
    # a merge carries credits: the order every writer of credits takes
    lock_credits(db)
    pending: Dict[str, list] = defaultdict(list)
    for old, album, disc, position, key in moves:
        pending[old].append((album, disc, position, key))
    swept = set(pending)
    stepped: set = set()            # the ids this loop made: never a ring's again
    albums = {a for slots in pending.values() for a, _, _, _ in slots}

    def holders(t: str) -> int:
        return db.execute(text("""
            SELECT (SELECT count(*) FROM album_tracks a WHERE a.track_id = :t)
                   + (SELECT count(*) FROM media_files f WHERE f.track_id = :t)
                   + (SELECT count(*) FROM hqp_library_files h WHERE h.track_id = :t)"""),
                          {"t": t}).scalar()

    def whole(old: str, slots: list) -> bool:
        """All `old` holds is these slots, and they go to one track."""
        return len({k["track_id"] for _, _, _, k in slots}) == 1 and holders(old) == len(slots)

    while pending:
        # the ids this loop made sort after the others: one order every run
        order = sorted(pending, key=lambda o: (o in stepped, o))
        ready = [o for o in order
                 if not ({k["track_id"] for _, _, _, k in pending[o]} - {o}) & pending.keys()]
        if not ready:
            # a ring: a track its slots alone hold steps aside under a fresh
            # id (what it carries with it); with none such, the slots of one
            # are re-pointed and its track stays
            ring = next((o for o in order if o not in stepped and whole(o, pending[o])), None)
            if ring is not None:
                free = str(_uuid.uuid4())
                _update_track_uuid(db, ring, free)
                pending[free] = pending.pop(ring)
                swept.add(free)
                stepped.add(free)
                continue
            ready = order[:1]
        for old in ready:
            slots = pending.pop(old)
            # read as the loop finds it, never before: an earlier move may
            # have taken or left a holder of this track
            if whole(old, slots):
                key = slots[0][3]
                new = key["track_id"]
                renamed = not db.execute(text("SELECT 1 FROM tracks WHERE id = :id"), {"id": new}).fetchone()
                _update_track_uuid(db, old, new)
                if renamed:
                    db.execute(text("UPDATE tracks SET title = :t, title_latin = :tl, occurrence = :k "
                                    "WHERE id = :id"),
                               {"t": key["title"], "tl": latinize(key["title"]), "k": key["occurrence"],
                                "id": new})
                # the merge copied the old track's credits: its key's head is
                # the one primary (the featured of both stay)
                _credit_slot_track(db, key, featured=renamed)
                st["renamed" if renamed else "merged"] += 1
                continue
            for album, disc, position, key in slots:
                if db.execute(text("""
                        INSERT INTO tracks (id, title, title_latin, occurrence)
                        VALUES (:id, :t, :tl, :k) ON CONFLICT (id) DO NOTHING"""),
                        {"id": key["track_id"], "t": key["title"], "tl": latinize(key["title"]),
                         "k": key["occurrence"]}).rowcount:
                    _credit_slot_track(db, key)
                db.execute(text("""
                    UPDATE album_tracks SET track_id = :new, updated_at = now()
                     WHERE album_id = :al AND disc = :d AND position = :p"""),
                           {"new": key["track_id"], "al": album, "d": disc, "p": position})
                st["repointed"] += 1
    settle_slots(db.connection().connection.driver_connection, sorted(albums))
    # a track goes by its own references: a part at a time lands as one
    # statement over all
    for part in id_batches(sorted(swept)):
        st["tracks_removed"] += db.execute(text(
            f"DELETE FROM tracks t WHERE t.id = ANY(CAST(:t AS uuid[])) AND {ORPHAN_TRACK_SQL.format(t='t')}"),
            {"t": part}).rowcount
    logger.debug("phantom slots on their keys: %s", st)
    return st


def _credit_slot_track(db, key: dict, featured: bool = True) -> None:
    """A track a slot's key names, credited as the mint credits it: the
    credit's head its one primary (a row of its own name made where none
    is), the others featured — and, where `featured`, no featured credit
    the key does not name but an owned file's (`source`). A key read off a
    track that stands (canon.occurrence.slots_onto_copies: a copy's file's)
    names all its primaries, and keeps them: a co-credit is the file's, not
    the slot's."""
    from sqlalchemy import text
    from transliterate import latinize
    for aid, name in [(key["head_id"], key["head"])] + key["featured"]:
        db.execute(text("INSERT INTO artists (id, name, name_latin) VALUES (:id, :n, :nl) "
                        "ON CONFLICT (id) DO NOTHING"), {"id": aid, "n": name, "nl": latinize(name)})
    primaries = key.get("primaries") or [key["head_id"]]
    db.execute(text("DELETE FROM track_artists WHERE track_id = :t AND role = 'primary' "
                    "AND NOT artist_id = ANY(CAST(:a AS uuid[]))"),
               {"t": key["track_id"], "a": primaries})
    for aid in primaries:
        db.execute(text("INSERT INTO track_artists (track_id, role, artist_id) VALUES (:t, 'primary', :a) "
                        "ON CONFLICT DO NOTHING"), {"t": key["track_id"], "a": aid})
    if featured:
        db.execute(text("DELETE FROM track_artists WHERE track_id = :t AND role = 'featured' "
                        "AND source IS NULL AND NOT artist_id = ANY(CAST(:f AS uuid[]))"),
                   {"t": key["track_id"], "f": [fid for fid, _ in key["featured"]]})
    for fid, _name in key["featured"]:
        db.execute(text("INSERT INTO track_artists (track_id, role, artist_id) VALUES (:t, 'featured', :a) "
                        "ON CONFLICT DO NOTHING"), {"t": key["track_id"], "a": fid})


def remint_tracklists(artist_name: Optional[str] = None,
                      limit: Optional[int] = None,
                      album_ids: Optional[List[str]] = None) -> Dict[str, int]:
    """Re-derive the tracklist of every phantom album — optionally only one
    album artist's ("Various Artists" is the case that motivated it), or an
    explicit set of albums — under the current mint rules, carrying analysis
    across re-keyed slots, then drop the old rows nothing points at any
    more. The one-off that follows a mint-rule or normalization change: the
    incremental path never revisits an album that already has a tracklist.
    Per-album isolation, resumable.

    An album the current rules DECLINE (no fully timed release of its
    tracklist shape, see _fully_timed) is retired the way the discography
    reconcile retires a trackless phantom: its stale tracklist goes, the
    album is unlinked and garbage-collected, and tracks carrying analysis
    or listens survive as track rows (delete_orphan_tracks spares them).
    Leaving the old partial tracklist in place would keep offering rows
    the rules no longer admit. Seed picks are spared like everywhere else
    — a pick the rules decline shows up in seed_export --report instead."""
    from canon.identity import delete_orphan_tracks
    from database import SessionLocal
    rows = db_query(f"""
        SELECT DISTINCT ON (al.id)
               al.id::text AS album_id, aa.artist_id::text AS artist_id,
               a.name AS artist_name, al.musicbrainz_id::text AS rg_mbid
        FROM albums al
        JOIN album_artists aa ON aa.album_id = al.id AND aa.role = 'primary'
        JOIN artists a ON a.id = aa.artist_id
        WHERE al.musicbrainz_id IS NOT NULL AND al.mb_match_confidence IS DISTINCT FROM 'ai'
          AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
          {"AND a.name = %(name)s" if artist_name else ""}
          {"AND al.id = ANY(CAST(%(ids)s AS uuid[]))" if album_ids is not None else ""}
        ORDER BY al.id, aa.artist_id
        {f"LIMIT {int(limit)}" if limit else ""}
    """, {"name": artist_name, "ids": list(album_ids or [])})
    totals = {"albums": len(rows), "processed": 0, "slots": 0, "errors": 0,
              "declined": 0, "retired": 0, "waiting": 0}
    logger.info(f"remint_tracklists: {len(rows)} phantom albums"
                f"{' of ' + artist_name if artist_name else ''}")
    declined: List[str] = []
    for row in rows:
        try:
            slots = _persist_phantom_tracklist(
                row["album_id"], row["artist_id"], row["artist_name"], row["rg_mbid"])
            if slots is None:
                # MusicBrainz's answer for its release is queued: the album
                # stays as it is, re-derived by the next run.
                totals["waiting"] += 1
            elif not slots:
                declined.append(row["album_id"])
            totals["slots"] += slots or 0
        except Exception as e:
            totals["errors"] += 1
            logger.error(f"remint failed for album {row['album_id']} "
                         f"({row['artist_name']}, rg {row['rg_mbid']}): {e}")
        totals["processed"] += 1
        if totals["processed"] % 1000 == 0:
            logger.info(f"remint_tracklists: {totals['processed']}/{len(rows)} albums, "
                        f"{totals['slots']} slots, {totals['errors']} errors")
    totals["declined"] = len(declined)
    if declined:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM album_tracks atr
                    WHERE atr.album_id = ANY(%(ids)s::uuid[])
                      AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = atr.album_id)
                """, {"ids": declined})
                cur.execute("""
                    DELETE FROM album_artists aa
                    USING albums al
                    WHERE al.id = aa.album_id
                      AND al.id = ANY(%(ids)s::uuid[])
                      AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
                      AND NOT EXISTS (SELECT 1 FROM album_tracks at2 WHERE at2.album_id = al.id)
                      AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id)
                """, {"ids": declined})
                cur.execute(f"""
                    DELETE FROM albums al
                    WHERE al.id = ANY(%(ids)s::uuid[]) AND {ALBUM_UNLINKED}
                """, {"ids": declined})
                totals["retired"] = cur.rowcount
            conn.commit()
    db = SessionLocal()
    try:
        totals["orphans_deleted"] = delete_orphan_tracks(db)
        db.commit()
    finally:
        db.close()
    logger.info(f"remint_tracklists done: {totals}")
    return totals


# A phantom album its artists were unlinked from: no copy of it, nobody it is
# by, and no pick of the seed's (an `albums` row aliased al).
ALBUM_UNLINKED = """NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
          AND NOT EXISTS (SELECT 1 FROM album_artists aa WHERE aa.album_id = al.id)
          AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id)"""


def _reconcile_phantoms(artist_id: str, missing_rgs: List[str]) -> None:
    """Drop this artist's phantom links that no longer correspond to a
    missing release-group (ripped since the last sync, MB reclassified,
    pre-MB legacy), garbage-collect phantom albums nobody links to, and
    clear a stale external cover on albums that became owned — the
    frontend prefers `cover_url` over the local file cover.

    A phantom that carries analysis is ALWAYS spared — whether the node
    streamed-then-enriched it itself or a CGNAT peer push-seeded its
    segments here (carry). Both are analysis someone spent GPU time on,
    the track cascade would take analysis_sources and embeddings with
    it, and neither can be re-derived without the audio. This guard used
    to be opt-in (lite prune only), which left the discography hot path
    free to delete carried rows the moment their artist got canonized.

    A card of no release whose every song the owner has on other cards goes
    into them first (canon.identity.fold_left_cards): the analysis on it is
    of those files and stays with them."""
    from canon.identity import ORPHAN_TRACK_SQL, fold_left_cards
    from credits import lock_credits
    from database import get_db_context
    with get_db_context() as db:
        lock_credits(db)        # first, before any row: a card's slots and credits go
        fold_left_cards(db, artist=artist_id)
        db.commit()

    # Streaming-minted phantoms are OUTSIDE the MB source-of-truth: the user
    # clicked a provider tile (explicit intent), the album has no rg MBID, and
    # this reconcile used to nuke it on the very first artist-page view.
    # A curated seed pick is spared on the same footing: it is product
    # intent, not an MB-derived guess, so MB reclassifying its release group
    # (a compilation flag, a namesake merge) or a replica that holds no
    # facts for the artist yet must never strip it. The explicit prune
    # empties seed_picks before reconciling, so that path still removes it.
    analyzed_guard = """
              AND NOT EXISTS (SELECT 1 FROM album_tracks at
                              JOIN embeddings e ON e.track_id = at.track_id
                              WHERE at.album_id = al.id)
              AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id)
    """
    if missing_rgs:
        db_execute(f"""
            DELETE FROM album_artists aa
            USING albums al
            WHERE al.id = aa.album_id
              AND aa.artist_id = %(id)s::uuid
              AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
              {analyzed_guard}
              AND (al.musicbrainz_id IS NULL
                   OR NOT (al.musicbrainz_id::text = ANY(%(rgs)s)))
        """, {"id": artist_id, "rgs": missing_rgs})
    else:
        db_execute(f"""
            DELETE FROM album_artists aa
            USING albums al
            WHERE al.id = aa.album_id
              AND aa.artist_id = %(id)s::uuid
              AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
              {analyzed_guard}
        """, {"id": artist_id})

    # A phantom with no tracklist at all — MB timed none of its tracks, so the
    # mint declined to write one (see _persist_phantom_tracklist). Unlink it:
    # nothing about it can be streamed, enriched or verified, and it would sit
    # in the artist's shelf as an album that plays nothing.
    db_execute(f"""
        DELETE FROM album_artists aa
        USING albums al
        WHERE al.id = aa.album_id
          AND aa.artist_id = %(id)s::uuid
          AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
          AND NOT EXISTS (SELECT 1 FROM album_tracks at WHERE at.album_id = al.id)
          {analyzed_guard}
    """, {"id": artist_id})

    db_execute(f"DELETE FROM albums al WHERE {ALBUM_UNLINKED}")

    # The external cover belongs to an album no file here carries art for —
    # a phantom, or a copy held only in an HQPlayer's library; once a file
    # with a cover arrives the art comes from it.
    db_execute("""
        UPDATE albums al
        SET cover_url = NULL, updated_at = now()
        WHERE al.cover_url IS NOT NULL
          AND EXISTS (SELECT 1 FROM album_variants av
                      JOIN media_files mf ON mf.album_variant_id = av.id
                      WHERE av.album_id = al.id AND mf.cover_id IS NOT NULL)
          AND EXISTS (SELECT 1 FROM album_artists aa
                      WHERE aa.album_id = al.id AND aa.artist_id = %(id)s::uuid)
    """, {"id": artist_id})
    fill_held_album_covers(artist_id)

    # Orphan phantom tracks of this artist: their album was GC'd above and
    # nothing else holds them (canon.identity.ORPHAN_TRACK_SQL). A track the
    # owner listened to outlives its album — the listen is not re-derivable
    # from MB, and it cascades with the track.
    db_execute(f"""
        DELETE FROM tracks t
        USING track_artists ta
        WHERE ta.track_id = t.id
          AND ta.artist_id = %(id)s::uuid
          AND {ORPHAN_TRACK_SQL.format(t='t')}
    """, {"id": artist_id})


def prune_phantom_layer(cancel_flag=None, progress_cb=None) -> Dict[str, Any]:
    """Delete the MB-derived phantom album/track layer. This is the owner's
    explicit "Remove phantom layer" action (Settings › Library) and nothing
    else starts it — a hardware profile governs compute, never retention.
    ~3.1M phantom track rows + album_tracks cost ~3.6 GB of heap+index on
    the reference library.

    Spares: owned rows, streaming mints (explicit user intent),
    analysis-carrying phantoms (the node's own streamed-enrichment
    contribution) and the tracks of the owner's life data — a listened
    phantom loses its album, never its listens. Similar-artist stubs stay —
    `similar_artists` edges hang off them. Everything deleted is re-derivable
    from the MB dump / Last.fm, at the cost of hours. Per-artist commits: resumable and error-isolated.
    `progress_cb(done, total)` fires every 250 artists and at the end; the
    planner statistics are refreshed afterwards so the Settings footprint
    row reads the new size at once."""
    # Un-pin the curated seed layer first: with the pick rows gone the
    # albums follow the ordinary reconcile rules (analysis-carrying ones are
    # spared like any other phantom), and "remove the phantom layer" also
    # means "stop showcasing it on Home" — the favourites tail, cold-start
    # rotation and filler all key on this table.
    unpinned = db_execute(
        "WITH d AS (DELETE FROM seed_picks RETURNING 1) SELECT COUNT(*) AS n FROM d")
    artists = db_query("""
        SELECT DISTINCT aa.artist_id
        FROM album_artists aa
        JOIN albums al ON al.id = aa.album_id
        WHERE NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
    """)
    total = len(artists)
    stats = {"artists": 0, "total": total, "cancelled": False,
             "seed_picks_unpinned": int(unpinned["n"]) if unpinned else 0}
    for row in artists:
        if cancel_flag and cancel_flag():
            stats["cancelled"] = True
            break
        _reconcile_phantoms(str(row["artist_id"]), [])
        stats["artists"] += 1
        if progress_cb and (stats["artists"] % 250 == 0 or stats["artists"] == total):
            progress_cb(stats["artists"], total)
    if stats["artists"]:
        db_execute("ANALYZE tracks, albums, album_tracks")
    logger.info("phantom prune: reconciled %d/%d artists%s", stats["artists"], total,
                " (cancelled)" if stats["cancelled"] else "")
    return stats


def _not_canonized(artist_id: str, stats: dict) -> dict:
    """No shelf. Self-heal a revoked canonization — phantom rows minted under
    a former MBID must not linger."""
    if db_query_one("""
        SELECT 1 FROM album_artists aa
        WHERE aa.artist_id = %(id)s::uuid
          AND NOT EXISTS (SELECT 1 FROM album_variants av
                          WHERE av.album_id = aa.album_id)
        LIMIT 1
    """, {"id": artist_id}):
        _reconcile_phantoms(artist_id, [])
    stats["status"] = "not_canonized"
    return stats


def _first_year(date: Optional[str]) -> Optional[int]:
    return int(date[:4]) if date and len(date) >= 4 and date[:4].isdigit() else None


def _confirmed_groups(artist_id: str, artist_name: str, mbids: List[str],
                      asks) -> Optional[Dict[str, tuple]]:
    """The candidate groups of a node without the dump, from MusicBrainz's
    answers: for each binding that holds (canon.confirm.binding — a refuted one
    is withdrawn, an unproven one mints nothing), every group MusicBrainz's
    browse credits to the artist, of
    the shelf's types, under its own title and first-release year. The slice
    lends only what can veto a mint — its titles for the group and its
    releases (_is_owned). None while an answer is missing (noted in `asks`);
    confirm.UNPROVEN when no binding holds and one is unproven — nothing may
    rest on it, a reconcile that would empty the shelf included."""
    from canon import confirm
    held, unproven = [], False
    for mbid in mbids:
        verdict = confirm.binding(artist_id, artist_name, mbid, asks)
        if verdict is confirm.WAIT:
            continue
        if verdict is confirm.UNPROVEN:
            unproven = True
            continue
        if not verdict:
            confirm.withdraw(artist_id, mbid)
            continue
        held.append((mbid, mb_answers.answer("artist", mbid).target))
    if asks.waiting:
        return None
    if not held and unproven:
        return confirm.UNPROVEN
    candidates: Dict[str, tuple] = {}
    for mbid, target in held:
        groups = confirm.release_groups(target, asks)
        if groups is confirm.WAIT:
            continue
        vetoes = {r["rg_mbid"]: [r["title"], *r["release_titles"]]
                  for r in mb.fetch_album_release_groups(mbid)}
        for g in groups:
            if g["primary_type"] not in SHELF_PRIMARY or not g["title"]:
                continue
            if set(g["secondary_types"]) & SHELF_NOT_SECONDARY:
                continue
            candidates.setdefault(g["mbid"], ({
                "rg_mbid": g["mbid"], "title": g["title"][:500],
                "primary_type": g["primary_type"], "secondary_types": g["secondary_types"],
                "release_titles": [t for t in vetoes.get(g["mbid"], []) if t],
                "first_year": _first_year(g["first_release_date"]),
            }, mbid))
    return None if asks.waiting else candidates


def _with_tracklist(rg_mbids: List[str]) -> set:
    """Of `rg_mbids`, the groups an album row with a tracklist already
    names: read for the artist's whole missing set at once, never per group
    (Various Artists' 40 000 groups were as many round trips; B-410)."""
    listed = set()
    for batch in id_batches(rg_mbids):
        listed.update(r["rg"] for r in db_query("""
            SELECT DISTINCT al.musicbrainz_id::text AS rg FROM albums al
            WHERE al.musicbrainz_id = ANY(%(rgs)s::uuid[])
              AND EXISTS (SELECT 1 FROM album_tracks t WHERE t.album_id = al.id)""",
            {"rgs": batch}))
    return listed


# The shelves a person's own act asked for that wait for MusicBrainz's answers
# (artist id → the name each was asked by): go_on takes one up the moment its
# answers are in, where the bulk step would take it in its turn of every
# canonized artist, and not while music plays here. A restart forgets them,
# and the step has them all.
_opened: Dict[str, str] = {}
_opened_lock = threading.Lock()


def _wait_for(asks: mb_answers.Asks, artist_name: str) -> None:
    """Queue what the shelf lacks. Noted as a person's before it is queued: an
    answer that came meanwhile wakes it at once."""
    if asks.priority == mb_answers.PRIORITY_PERSON:
        with _opened_lock:
            _opened[asks.key] = artist_name
    asks.flush()


def go_on(artist_ids: Iterable[str]) -> List[str]:
    """Of the artists whose shelf's answers have just come, those a person
    asked for: each shelf is derived now, on a thread of its own (a person's
    wait), and they are returned."""
    with _opened_lock:
        mine = {a: _opened.pop(a) for a in map(str, artist_ids) if a in _opened}

    def run() -> None:
        for artist_id, name in mine.items():
            try:
                sync_artist_discography(artist_id, name, priority=mb_answers.PRIORITY_PERSON)
            except Exception:
                # Unstamped, it is the bulk step's, which tells the page in turn
                logger.exception("Discography of the opened artist %s failed", artist_id)

    if mine:
        threading.Thread(target=run, daemon=True, name="opened-shelf").start()
    return list(mine)


def sync_artist_discography(artist_id, artist_name: str,
                            priority: int = mb_answers.PRIORITY_DISCOVERY) -> Dict[str, int]:
    """Derive `artist_name`'s missing albums from the MB dump and reconcile
    the phantom rows. Canonized artists only; idempotent; stamps
    `last_album_sync`.

    Returns a stats dict: ``{status, found, new, skipped_owned, tracks,
    picks}`` — `picks` the seed picks whose tracklist this run wrote.
    `status` is success / no_shelf (Various Artists, sql_queries
    .ARTIST_VARIOUS — never shelved, not stamped) / not_canonized (no
    `artist_mbids` row — gate, not stamped) / mb_loading (dump reload in flight — skipped, not stamped) /
    no_source (no MB facts for this artist here yet: a slice replica before
    its slice, or a node with neither dump nor slices — skipped, not
    stamped; see _mb_source_covers) / waiting (a node without the dump:
    MusicBrainz's answers the shelf rests on are asked at `priority` and not
    here yet — not stamped, their arrival wakes the background DB steps, or
    the scrobble canon for an imported history's artist: main._wake_shelves).
    """
    from canon import confirm
    artist_id = str(artist_id)
    stats = {"status": "success", "found": 0, "new": 0, "skipped_owned": 0,
             "tracks": 0, "picks": 0}

    from routers.settings import _read as _read_setting
    if not bool(_read_setting("discovery.phantom_layer")):
        # The owner switched the phantom layer off: nothing new is minted
        # and what exists stays until they remove it — the shelf shows
        # owned albums only.
        stats["status"] = "disabled"
        return stats

    if db_query_one(f"SELECT 1 AS x FROM artists a WHERE a.id = %(id)s::uuid AND {ARTIST_VARIOUS}",
                    {"id": artist_id}):
        # Various Artists' discography is every compilation there is: never
        # shelved, and what an earlier sync left stays as it is (B-410)
        stats["status"] = "no_shelf"
        return stats

    mbids = _artist_mbids(artist_id)
    if not mbids:
        return _not_canonized(artist_id, stats)

    if _mb_load_in_progress():
        # Dump reload in flight — candidates would come from half-loaded
        # tables. Not stamped: retried on the next view/batch.
        stats["status"] = "mb_loading"
        return stats

    if not _mb_source_covers(artist_name):
        # No MB truth for this artist here yet. Not stamped: the slice queue
        # lists exactly these artists (mb_slice_queries.pending_slice_names)
        # and the first batch after the slice lands mints the shelf.
        stats["status"] = "no_source"
        return stats

    _derive_shelf(artist_id, artist_name, mbids, priority, stats)
    if stats["status"] != "waiting":
        # His open page may say the albums are on their way. A page that asks
        # again at this word finds the artist stamped or no longer canonized:
        # its ask runs nothing, and says no other.
        from routers.artists import wake_artist_clients
        wake_artist_clients([artist_id])
    return stats


def _derive_shelf(artist_id: str, artist_name: str, mbids: List[str], priority: int,
                  stats: Dict[str, int]) -> None:
    """The shelf of an artist this node has MusicBrainz's facts of
    (sync_artist_discography), its outcome into `stats`."""
    from canon import confirm
    asks = None
    if confirm.required():
        asks = mb_answers.Asks("discography", artist_id, priority)
        candidates = _confirmed_groups(artist_id, artist_name, mbids, asks)
        if candidates is None:
            _wait_for(asks, artist_name)
            stats["status"] = "waiting"
            return
        if candidates is confirm.UNPROVEN:
            # The shelf stays as it is: nothing minted, nothing reconciled
            # away. Stamped all the same, so the batch moves on (an unstamped
            # artist would head every batch); the artist page's daily fetch
            # and the staleness re-check it.
            _stamp_sync(artist_id)
            stats["status"] = "unproven"
            return
        if not _artist_mbids(artist_id):
            _not_canonized(artist_id, stats)
            return
    else:
        candidates = {}
        for mbid in mbids:
            for rg in mb.fetch_album_release_groups(mbid):
                if rg["primary_type"] not in SHELF_PRIMARY:
                    continue
                if set(rg["secondary_types"]) & SHELF_NOT_SECONDARY:
                    continue
                if not rg["title"]:
                    continue
                # same 500-char clamp as tracks: identity keys on the
                # stored value (albums.title is VARCHAR(500))
                rg["title"] = rg["title"][:500]
                candidates.setdefault(rg["rg_mbid"], (rg, mbid))

    owned = db_query("""
        SELECT DISTINCT al.title, al.musicbrainz_id::text AS rg_mbid, rg.name
        FROM albums al
        JOIN album_variants av ON av.album_id = al.id
        JOIN owned_files mf ON mf.album_variant_id = av.id
        JOIN track_artists ta ON ta.track_id = mf.track_id
        LEFT JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
        WHERE ta.artist_id = %(id)s::uuid
    """, {"id": artist_id})
    owned_rg = {r["rg_mbid"] for r in owned if r["rg_mbid"]}
    # by the group's name too: his editions may each be named after itself alone
    owned_keys = {release_match_key(t or "") for r in owned for t in (r["title"], r["name"])} - {""}

    def _is_owned(rg: dict) -> bool:
        if rg["rg_mbid"] in owned_rg:
            return True
        if release_match_key(rg["title"]) in owned_keys:
            return True
        # A dirty owned tag often matches a regional/alternate RELEASE
        # title, not the RG's canonical name.
        return any(release_match_key(rt) in owned_keys
                   for rt in rg["release_titles"])

    missing = {}
    for rg_mbid, (rg, mbid) in candidates.items():
        if _is_owned(rg):
            stats["skipped_owned"] += 1
        else:
            missing[rg_mbid] = (rg, mbid)

    # Cross-artist ownership: a collaboration album owned through the other
    # member's credit carries the same rg MBID on its owned row.
    held_elsewhere = []
    if missing:
        rows = [r for batch in id_batches(list(missing.keys())) for r in db_query("""
            SELECT musicbrainz_id::text AS rg_mbid
            FROM albums
            WHERE musicbrainz_id = ANY(%(rgs)s::uuid[])
              AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = albums.id)
        """, {"rgs": batch})]
        for r in rows:
            missing.pop(r["rg_mbid"], None)
            held_elsewhere.append(r["rg_mbid"])
            stats["skipped_owned"] += 1

    stats["found"] = len(missing)
    # The seed's picks among the artist's groups, owned or not, on the master
    # alone: a pick's tracklist is MusicBrainz's as the master derives it. A
    # receiver takes it whole from the seed (seed_import._clear_pick_places)
    # and never re-mints it — its own derivation (its copy's edition, its dump)
    # would differ, re-key the author's tracks and shed the seals of their
    # imported analysis (B-262; review rounds 1–3: an `imported` mark on the
    # rows is not enough, a 0.3.6 settle having cleared it on a copy's).
    picks = {r["album_id"]: r["rg_mbid"] for r in db_query("""
        SELECT sp.album_id::text AS album_id, al.musicbrainz_id::text AS rg_mbid
          FROM seed_picks sp JOIN albums al ON al.id = sp.album_id
         WHERE al.musicbrainz_id = ANY(CAST(%(rgs)s AS uuid[]))""",
        {"rgs": sorted(candidates)})} if candidates and master_node.is_master() else {}
    phantoms: List[tuple] = []  # (album_id, rg_mbid)
    listed = _with_tracklist(list(missing))
    for rg, mbid in missing.values():
        if rg["rg_mbid"] not in listed:
            # Minted only with a tracklist it can be given — MusicBrainz's
            # confirmed one, or the dump's fully timed pick — so the
            # reconcile's "no tracklist" rule never unlinks it in between,
            # and a group that cannot mint never takes the name-keyed uuid
            # from one of the same name that can.
            if asks is not None:
                confirmed = _confirmed_release(rg["rg_mbid"], asks)
                if confirmed is confirm.WAIT or confirmed is None:
                    continue
            elif _pick_canonical_release(mb.fetch_release_tracklists(rg["rg_mbid"])) is None:
                continue
        album_id, inserted = _upsert_phantom_album(artist_id, artist_name, rg, mbid,
                                                   list(missing))
        if inserted:
            stats["new"] += 1
        if album_id:
            phantoms.append((album_id, rg["rg_mbid"]))

    # Tracklists — only for phantom albums that don't have one yet, so a
    # monthly re-sync doesn't re-read tens of releases per album.
    if phantoms:
        have = {r["album_id"] for r in db_query("""
            SELECT DISTINCT album_id::text AS album_id FROM album_tracks
            WHERE album_id = ANY(%(ids)s::uuid[])
        """, {"ids": [a for a, _ in phantoms]})}
        for album_id, rg_mbid in phantoms:
            if album_id not in have and album_id not in picks:
                stats["tracks"] += _persist_phantom_tracklist(
                    album_id, artist_id, artist_name, rg_mbid, asks) or 0
        # Genres for the freshly-minted shelf (release_group_tag) — so a new
        # phantom album carries genres at creation, not only after a dump
        # reload runs the full refresh_album_mb_genres sweep.
        from canon.genres import materialize_album_genres
        materialize_album_genres([a for a, _ in phantoms])

    # A seed pick's tracklist is MusicBrainz's, written whole (CARRY-BY-ID-1),
    # over the rows this node wrote — its own mint of another release, the
    # tags of a copy of before: what the seed gives every node, and on a pick
    # with a copy here MusicBrainz's places for slots_onto_copies to put on
    # the copy's tracks (the owned page stays its files'). Every pass of the
    # artist's, so a later release pick, a copy's arrival or its files'
    # bindings (the edition: `covering`) are followed at the artist's next
    # run — no event of theirs wakes it; nothing is written where the rows
    # agree, and a pick whose answer is still asked for keeps the rows it
    # has until the answer wakes this run. The release the manifest names for
    # a pick (seed_manifest) stands before the likeness to its copy.
    editions = seed_manifest.releases() if picks else {}
    copies: Dict[str, set] = defaultdict(set)
    for r in db_query("""
        SELECT av.album_id::text AS album_id, f.recording_mbid::text AS rec
          FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
         WHERE av.album_id = ANY(CAST(%(al)s AS uuid[])) AND f.recording_mbid IS NOT NULL""",
            {"al": sorted(picks)}) if picks else []:
        copies[r["album_id"]].add(r["rec"])
    written = []
    for album_id, rg_mbid in sorted(picks.items()):
        n = _persist_phantom_tracklist(album_id, artist_id, artist_name, rg_mbid, asks,
                                       keep_agreeing=True, covering=frozenset(copies[album_id]),
                                       edition=editions.get(album_id))
        if n:
            stats["tracks"] += n
            written.append(album_id)
    stats["picks"] = len(written)
    if written:
        from canon.occurrence import slots_onto_copies
        from database import SessionLocal
        db = SessionLocal()
        try:
            slots_onto_copies(db, written)
            db.commit()
        finally:
            db.close()

    # The missing set is the complete answer, groups whose tracklist still
    # waits included: their links stay while their answers come. On a node
    # without the dump another artist's album names its group on a slice's
    # word alone: it keeps this shelf from minting the group, never unlinks
    # this artist's phantom album of it.
    _reconcile_phantoms(artist_id, list(missing.keys())
                        + (held_elsewhere if asks is not None else []))
    import library_counts
    library_counts.moved()          # Beyond your library's figures
    if asks is not None and asks.waiting:
        _wait_for(asks, artist_name)
        stats["status"] = "waiting"
    else:
        _stamp_sync(artist_id)
    if stats["tracks"]:
        # New slots can place imported scrobbles waiting for this artist.
        from canon import scrobbles
        scrobbles.wake(artist_ids=[artist_id])


# The artist page's album sorts — ONE map for the owned shelf
# (routers/artists.py) and the Missing-albums shelf below, so the user's
# pick orders both. The expressions name the metric columns both queries
# compute (`time_listened_seconds`, `popularity`) and `al.*` of the album row.
ALBUM_SORT_EXPR = {
    "release_year":   "al.release_year DESC NULLS LAST, al.title",
    "time_listened":  "time_listened_seconds DESC NULLS LAST, al.title",
    "popularity":     "popularity DESC NULLS LAST, al.title",
    "recently_added": "al.created_at DESC NULLS LAST, al.title",
    "a_z":            ("regexp_replace(LOWER(al.title), "
                       "'^(the|a|an)\\s+', '', 'i')"),
}
# "Added" is the moment a file landed in the library — a phantom album has
# no such moment (its row appears when the discography is minted, which says
# nothing the user did), so the Missing shelf orders by release year instead.
PHANTOM_SORT_FALLBACK = {"recently_added": "release_year"}


def phantom_sort(sort: str) -> str:
    return PHANTOM_SORT_FALLBACK.get(sort, sort)


def fetch_new_albums(artist_id, mbid=None, include_unattributed=False,
                     sort: str = "release_year") -> List[dict]:
    """The phantom albums for an artist — those linked via `album_artists`
    with no local files — in the user's album order (`sort`, one of
    ALBUM_SORT_EXPR; `recently_added` falls back to release year). Tile shape
    for the artist screen plus the raw metric columns the router formats.

    The metrics are the owned shelf's, computed over the phantom tracklist:
    listening time from the streamed plays (play tracking is keyed on the
    track, so a phantom listen counts like an owned one) and popularity from
    the ListenBrainz counts of the tracklist's recordings.

    `mbid` scopes to one namesake (album_artists.mbid) when a display name maps
    to several MB artists; `include_unattributed` also folds NULL-mbid residue
    under it (used for the dominant namesake so nothing is orphaned).
    """
    scope = ""
    params = {"id": str(artist_id)}
    if mbid is not None:
        scope = ("AND (aa.mbid = %(mbid)s::uuid OR aa.mbid IS NULL)"
                 if include_unattributed else "AND aa.mbid = %(mbid)s::uuid")
        params["mbid"] = str(mbid)
    order = ALBUM_SORT_EXPR[phantom_sort(sort)]
    return db_query(f"""
        WITH shelf AS (
            SELECT al.id, al.title, al.release_year, al.cover_url
            FROM albums al
            JOIN album_artists aa ON aa.album_id = al.id
            WHERE aa.artist_id = %(id)s::uuid
              {scope}
              AND NOT EXISTS (
                  SELECT 1 FROM album_variants av WHERE av.album_id = al.id
              )
              -- Various Artists has no shelf (sql_queries.ARTIST_VARIOUS)
              AND NOT EXISTS (SELECT 1 FROM artists a
                               WHERE a.id = %(id)s::uuid AND {ARTIST_VARIOUS})
        ),
        listened AS (
            SELECT at.album_id, SUM(lh.duration_listened)::bigint AS seconds
            FROM album_tracks at
            JOIN shelf s ON s.id = at.album_id
            JOIN listening_history lh ON lh.track_id = at.track_id
            GROUP BY at.album_id
        ),
        popular AS (
            SELECT at.album_id, SUM(lr.listen_count)::bigint AS listens
            FROM album_tracks at
            JOIN shelf s ON s.id = at.album_id
            JOIN lb_recording lr ON lr.recording_mbid = at.recording_mbid
            GROUP BY at.album_id
        )
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               al.cover_url,
               COALESCE(l.seconds, 0)::bigint AS time_listened_seconds,
               COALESCE(p.listens, 0)::bigint AS popularity
        FROM shelf al
        LEFT JOIN listened l ON l.album_id = al.id
        LEFT JOIN popular p ON p.album_id = al.id
        ORDER BY {order}
    """, params)


# Listening recency window that defines "artists I listen to" for the
# update priority (same 6 months the Deezer-era step used).
_LISTENED_MONTHS = 6


def stale_canonized_artists(limit: Optional[int] = None,
                            stale_days: int = 30) -> List[dict]:
    """Canonized artists whose new-album data is missing or older than
    `stale_days`, in update-priority order:

      tier 0 — artists actually listened to in the last 6 months,
      tier 1 — artists of the cold-start seed picks: what a fresh node's
               Home shows first, so their shelves must exist before the
               user opens them (a node with listens outgrows this tier),
      tier 2 — artists similar to the listened ones (both edge directions —
               Last.fm similarity is stored directed, see the artist-screen
               note),
      tier 3 — the rest (so a post-dump-refresh re-derive eventually
               covers everyone, relevant shelves first).

    Within a tier: oldest data first. Shared by the background step and
    the CLI backfill — one source of truth for the priority.

    An artist whose MB facts are not here yet (a slice replica, see
    _mb_source_covers; any artist on a node with no mb_* rows) is left out
    rather than returned: the sync would answer no_source without stamping,
    so it would sit at the head of every batch and starve the artists that
    can be shelved. So is one whose sync waits for MusicBrainz's answers:
    their arrival wakes the step for it (main._wake_shelves).
    """
    covered = "FALSE" if not mb.LOCAL_DUMP else \
        "(" + _MB_SOURCE_COVERS_SQL.format(name="a.name") + ")"
    sql = f"""
        WITH listened AS (
            SELECT DISTINCT ta.artist_id
            FROM track_artists ta
            JOIN listening_history lh ON lh.track_id = ta.track_id
            WHERE ta.role = 'primary'
              AND lh.started_at > now() - interval '{_LISTENED_MONTHS} months'
        ),
        seeded AS (
            SELECT ta.artist_id
            FROM seed_picks sp
            JOIN album_tracks at ON at.album_id = sp.album_id
            JOIN track_artists ta ON ta.track_id = at.track_id
            UNION
            SELECT aa.artist_id
            FROM seed_picks sp
            JOIN album_artists aa ON aa.album_id = sp.album_id
        ),
        similar_of_listened AS (
            SELECT sa.similar_artist_id AS artist_id
            FROM similar_artists sa JOIN listened l ON l.artist_id = sa.artist_id
            UNION
            SELECT sa.artist_id
            FROM similar_artists sa JOIN listened l ON l.artist_id = sa.similar_artist_id
        )
        SELECT a.id::text AS id, a.name,
               CASE WHEN a.id IN (SELECT artist_id FROM listened) THEN 0
                    WHEN a.id IN (SELECT artist_id FROM seeded) THEN 1
                    WHEN a.id IN (SELECT artist_id FROM similar_of_listened) THEN 2
                    ELSE 3 END AS tier
        FROM artists a
        WHERE EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
          AND NOT {ARTIST_VARIOUS}
          AND (a.last_album_sync IS NULL
               OR a.last_album_sync < now() - make_interval(days => %(days)s))
          AND {covered}
          AND NOT {mb_answers.WAITING_SQL.format(subject='discography', key='a.id::text')}
        ORDER BY tier,
          a.last_album_sync ASC NULLS FIRST,
          a.name
    """
    params: Dict = {"days": stale_days}
    if limit:
        sql += " LIMIT %(lim)s"
        params["lim"] = int(limit)
    return db_query(sql, params)


def run_backfill(limit: Optional[int] = None, stale_days: int = 30) -> Dict[str, int]:
    """One-shot sweep: reconcile every canonized artist whose new-album data
    is missing or older than `stale_days`, listened-first. Pure local-DB
    work with the dump loaded; on a node with slices, what waits for
    MusicBrainz's answers is counted and queued. Returns aggregate stats."""
    rows = stale_canonized_artists(limit=limit, stale_days=stale_days)

    totals = {"processed": 0, "found": 0, "new": 0, "skipped_owned": 0,
              "waiting": 0}
    for row in rows:
        result = sync_artist_discography(row["id"], row["name"])
        totals["processed"] += 1
        if result["status"] == "mb_loading":
            logger.warning("Backfill: a dump load holds the tables — stopping early")
            break
        if result["status"] == "waiting":
            totals["waiting"] += 1
        totals["found"] += result["found"]
        totals["new"] += result["new"]
        totals["skipped_owned"] += result["skipped_owned"]
        if totals["processed"] % 200 == 0:
            logger.info(f"Backfill: {totals['processed']}/{len(rows)} artists, "
                        f"{totals['new']} phantom albums so far")
    logger.info(f"Backfill done: {totals}")
    return totals


def backfill_tracklists(limit: Optional[int] = None) -> Dict[str, int]:
    """One-shot sweep: persist tracklists for phantom albums that lack one
    (albums created before Stage B, or whose fetch failed). The track-UUID
    namespace keys on the album's first-linked artist name — the same
    artist whose sync minted the album row for non-collabs."""
    if _mb_load_in_progress():
        logger.warning("Tracklist backfill: dump reload in flight — aborting")
        return {"processed": 0, "tracks": 0}

    rows = db_query(f"""
        SELECT al.id::text AS album_id, al.musicbrainz_id::text AS rg_mbid,
               a.id::text AS artist_id, a.name AS artist_name
        FROM albums al
        JOIN LATERAL (
            SELECT ar.id, ar.name
            FROM album_artists aa
            JOIN artists ar ON ar.id = aa.artist_id
            WHERE aa.album_id = al.id
            ORDER BY ar.name
            LIMIT 1
        ) a ON true
        WHERE al.musicbrainz_id IS NOT NULL AND al.mb_match_confidence IS DISTINCT FROM 'ai'
          AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
          AND NOT EXISTS (SELECT 1 FROM album_tracks at WHERE at.album_id = al.id)
        ORDER BY al.id
        {f"LIMIT {int(limit)}" if limit else ""}
    """)

    totals = {"processed": 0, "tracks": 0, "errors": 0}
    for row in rows:
        try:
            totals["tracks"] += _persist_phantom_tracklist(
                row["album_id"], row["artist_id"], row["artist_name"], row["rg_mbid"]) or 0
        except Exception as e:
            # per-album isolation (enrichment convention): one pathological
            # tracklist must not kill the remaining tens of thousands
            totals["errors"] += 1
            logger.error(f"Tracklist backfill failed for album {row['album_id']} "
                         f"({row['artist_name']}, rg {row['rg_mbid']}): {e}")
        totals["processed"] += 1
        if totals["processed"] % 2000 == 0:
            logger.info(f"Tracklist backfill: {totals['processed']}/{len(rows)} albums, "
                        f"{totals['tracks']} tracks")
    logger.info(f"Tracklist backfill done: {totals}")
    return totals


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        description="Backfill missing-album discovery for canonized artists")
    parser.add_argument("--limit", type=int, default=None,
                        help="max artists/albums to process (default: all)")
    parser.add_argument("--stale-days", type=int, default=30,
                        help="re-sync artists older than this (default 30)")
    parser.add_argument("--tracklists", action="store_true",
                        help="persist tracklists for phantom albums lacking one")
    parser.add_argument("--remint-tracklists", action="store_true",
                        help="re-derive EVERY phantom tracklist under the current "
                             "mint rules (one-off after a rule change)")
    parser.add_argument("--artist", default=None,
                        help="with --remint-tracklists: only albums of this album "
                             "artist, e.g. 'Various Artists'")
    args = parser.parse_args()
    from config import settings
    from p2p_identity import master_refusal
    refusal = master_refusal(settings)  # this process's role, as a start decides it
    if refusal:
        raise SystemExit(refusal)
    if args.remint_tracklists:
        print(remint_tracklists(artist_name=args.artist, limit=args.limit))
    elif args.tracklists:
        print(backfill_tracklists(limit=args.limit))
    else:
        print(run_backfill(limit=args.limit, stale_days=args.stale_days))
