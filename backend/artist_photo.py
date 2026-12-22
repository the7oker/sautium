"""An artist's photo by identifier, re-checked when the library changes
(PHOTO-ID-1, B-484).

Which picture an artist row wears is decided in three steps:

1. **Which MBID wears it** (`decide`): a row of one MBID, that one; a row of
   several (two namesakes folded into one name: "Space" holds the French disco
   group and the Liverpool band), the one his OWNED tracks credit — a
   recording's own artist credit (the dump, a slice), else the album's
   namesake the canon kept (`album_artists.mbid`), the most owned seconds
   first, as the artist page ranks namesakes — then the one his completed
   listens' recordings credit. The phantom layer never decides it: a row of
   several MBIDs he neither owns nor heard has none decided.
2. **Which provider artist that is** (`artist_photo_bindings`, naming its
   matcher): MusicBrainz's URL relationship to the MBID's Deezer artist page
   (`mb_link`, exact) — the dump's `mb_url` on a node that holds it, the web
   service's answer (`mbws_artist_urls`, asked through the one queue; no pick
   waits for it) on a node of slices — else the search's namesake whose
   catalogue holds his albums (`catalogue_overlap`, deezer_photos' tiers:
   owned, then listened, then the rest). A row with no MBID decided is bound by the overlap alone,
   keyed to its row. Where no album matches, the name alone or the most
   followers choose the search's namesake — worn on a row of one MBID, never
   bound; on a row of several, decided or not, no one (B-507): the row shows
   initials rather than, likely, another namesake's face. A search that
   finds no namesake wears only what the albums he owns or heard choose,
   and on a row of several MBIDs no one (B-543); where it finds no one for a
   name in another script, his Latin name is asked too (`_latin_name`: ሙላቱ
   አስታጥቄ is Deezer's Mulatu Astatke), and only a namesake whose catalogue
   holds an album of his is worn, bound by that overlap.
3. **The picture** (`plan`, then `pick` — the database's reads, then
   Deezer's): that artist's, replacing the photo the row wore; where the
   provider has none, the photo stays — a photo is replaced, never removed —
   but for the silhouette, which is none, and another namesake's face: on a
   row of namesakes only the picture of the artist the evidence names now,
   and on any row none that MusicBrainz's link contradicts.

No pick waits for MusicBrainz (B-554, 2026-12-22: it answered "busy" on a
fresh node, and every artist shown wore initials for an hour). A pick made
before the MBID's links are known goes on without them — by the name, or on a
row of namesakes by the albums alone — and keeps that they were unknown
(`linked_ids` NULL). Their arrival (`answered`) compares ids, asking Deezer
nothing: a link to the page he wears is adopted as the binding, any other
marks the pick, picked again at once for an artist a page showed.

None is no last word: an empty list is asked for twice before it is believed
(`Outcome.UNSURE`), and a pick settled on none is made again at a showing a
week later (`NONE_KEPT`), which is also how one an empty list settled before
2026-12-22 comes back. Each says its reason in the log.

A photo is an address, never bytes (B-328, 2026-12-21: Deezer's terms forbid
any local copy of its content, photographs among it): the pick keeps the
Deezer artist and the MD5 its image store files the picture under
(`artist_photo_picks.picture`), and routers/covers sends the browser to
Deezer's CDN for it. A picture is read here once — in memory, for the
silhouette's test (`_no_face`), and dropped.

What decided a pick is stored with it (`artist_photo_picks`): the row's MBIDs
his owned tracks credit, the Deezer pages MusicBrainz linked its MBID to and,
for a search, his owned albums. The library's
word that it changed — a scan's end, files removed, a canon run's end, a dump
load — compares them for every settled pick and marks those whose input moved
(`recheck`), and on what is a row of namesakes now a face no binding names;
a marked pick, and a row with no pick, is picked again lazily once a page
shows it (routers/covers: one worker, at the one pace and under the source's
cooldown). Nothing walks the photos. Once, the faces a search chose for a name the key before
B-543 misread (`drop_misread_faces`, db_migrate's `artist_photo_fold_v1`)
gave way at a start, to be picked again; and once the photos the node kept
before B-328 went (db_migrate's `artist_photo_live_v1`): a pick that names
its Deezer artist kept it, its address asked at its next showing
(`readdress`, no search), and a row that wore a photo with no artist named
is picked again.

Local only: the picture is Deezer's and the pick ours — neither table is
synced, sealed, carried, shared or seeded; the node's backup holds the
pointers, never a picture.
"""

import enum
import logging
import re
from datetime import timedelta
from typing import Dict, List, NamedTuple, Optional, Tuple

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

import api_cooldown
import deezer_photos
from covers import perceptual_hash
from desktop import tls_trust
from photo_fetch import RateLimitError, TransientFetchError
from streaming.base import norm_key

logger = logging.getLogger(__name__)

# Deezer's silhouette: its perceptual hash (covers.perceptual_hash) and the
# radius of its encodes, as the photos the master kept until B-328 measured
# it — two, at 0 and 6 bits, the nearest real photo at 14.
SILHOUETTE_PHASH = -2191389992265815671
SILHOUETTE_RADIUS = 8
_BITS64 = (1 << 64) - 1

# How long a pick settled on no photo stands: Deezer gains artists and
# pictures, and its search answers nobody for artists it has (B-554). A week:
# few calls for the artists it truly lacks.
NONE_KEPT = timedelta(days=7)

# The rows a decision is made for: an array of artist ids, or (recheck) every
# settled pick
_FOR_IDS = "SELECT unnest(CAST(:ids AS uuid[])) AS artist_id"
_FOR_SETTLED = "SELECT artist_id FROM artist_photo_picks WHERE NOT moved"

# For each row: the MBID that wears its photo (NULL: none decided), the row's
# MBIDs his owned tracks credit and his owned albums' groups, both sorted.
_DECISION = """
WITH a AS ({rows}),
row_mbids AS (
    SELECT am.artist_id, am.mbid, count(*) OVER (PARTITION BY am.artist_id) AS n
      FROM artist_mbids am JOIN a USING (artist_id)
),
owned AS (
    -- one row per owned track: a rip here and a copy at the HQPlayer are one
    SELECT DISTINCT ON (ta.artist_id, f.track_id)
           ta.artist_id, f.track_id, f.recording_mbid, av.album_id,
           COALESCE(f.duration_seconds, 0) AS secs
      FROM a JOIN track_artists ta ON ta.artist_id = a.artist_id
      JOIN owned_files f ON f.track_id = ta.track_id
      JOIN album_variants av ON av.id = f.album_variant_id
     ORDER BY ta.artist_id, f.track_id, f.location
),
credited AS (
    -- the row's MBIDs each owned track credits: a row of one, that one; of
    -- several, its recording's own credit (a merged recording's through its
    -- redirect), else its album's namesake as the canon kept it
    SELECT DISTINCT o.artist_id, o.track_id, o.secs, m.mbid
      FROM owned o
      JOIN (SELECT artist_id, max(n) AS n, array_agg(mbid) AS mbids
              FROM row_mbids GROUP BY artist_id) r ON r.artist_id = o.artist_id
      LEFT JOIN LATERAL (
          -- the recording by its id first (its gid, else its redirect's), so
          -- one credit's names are read, never the namesakes' recordings
          SELECT array_agg(DISTINCT ma.gid) AS mbids
            FROM mb_recording rec
            JOIN mb_artist_credit_name acn ON acn.artist_credit = rec.artist_credit
            JOIN mb_artist ma ON ma.id = acn.artist
           WHERE r.n > 1
             AND rec.id = COALESCE((SELECT x.id FROM mb_recording x WHERE x.gid = o.recording_mbid),
                                   (SELECT g.new_id FROM mb_recording_gid_redirect g
                                     WHERE g.gid = o.recording_mbid))
             AND ma.gid = ANY(r.mbids)) rc ON true
      LEFT JOIN album_artists aa
             ON r.n > 1 AND aa.album_id = o.album_id AND aa.artist_id = o.artist_id
            AND aa.mbid = ANY(r.mbids)
     CROSS JOIN LATERAL unnest(CASE WHEN r.n = 1 THEN r.mbids
                                    ELSE COALESCE(rc.mbids, ARRAY[aa.mbid]) END) AS m(mbid)
     WHERE m.mbid IS NOT NULL
),
by_owned AS (
    SELECT artist_id, array_agg(mbid ORDER BY mbid) AS owned_mbids,
           (array_agg(mbid ORDER BY secs DESC, tracks DESC, mbid))[1] AS mbid
      FROM (SELECT artist_id, mbid, sum(secs) AS secs, count(*) AS tracks
              FROM credited GROUP BY 1, 2) w
     GROUP BY artist_id
),
by_listens AS (
    -- a row of several MBIDs he owns none of: the one his completed listens'
    -- recordings credit
    SELECT artist_id, (array_agg(mbid ORDER BY plays DESC, mbid))[1] AS mbid
      FROM (SELECT ta.artist_id, rm.mbid, count(DISTINCT lh.id) AS plays
              FROM a JOIN track_artists ta ON ta.artist_id = a.artist_id
              JOIN listening_history lh ON lh.track_id = ta.track_id
                                       AND lh.completed AND NOT lh.skipped
              JOIN track_mbids tm ON tm.track_id = lh.track_id
              JOIN mb_recording rec ON rec.gid = tm.recording_mbid
              JOIN mb_artist_credit_name acn ON acn.artist_credit = rec.artist_credit
              JOIN mb_artist ma ON ma.id = acn.artist
              JOIN row_mbids rm ON rm.artist_id = ta.artist_id AND rm.mbid = ma.gid AND rm.n > 1
             GROUP BY 1, 2) h
     GROUP BY artist_id
),
owned_groups AS (
    SELECT o.artist_id,
           array_agg(DISTINCT COALESCE(al.musicbrainz_id, al.id)
                     ORDER BY COALESCE(al.musicbrainz_id, al.id)) AS owned_albums
      FROM owned o JOIN albums al ON al.id = o.album_id
     WHERE NOT al.loose
     GROUP BY o.artist_id
),
decided AS (
    SELECT a.artist_id,
           COALESCE((SELECT rm.mbid FROM row_mbids rm WHERE rm.artist_id = a.artist_id AND rm.n = 1),
                    bo.mbid, bl.mbid) AS mbid,
           COALESCE(bo.owned_mbids, '{{}}'::uuid[]) AS owned_mbids,
           COALESCE(og.owned_albums, '{{}}'::uuid[]) AS owned_albums
      FROM a
      LEFT JOIN by_owned bo USING (artist_id)
      LEFT JOIN by_listens bl USING (artist_id)
      LEFT JOIN owned_groups og USING (artist_id)
)
"""

# The Deezer artist ids MusicBrainz links an MBID ({m}) to, sorted — '{}' for
# none — or NULL where this node cannot know them: the dump's url relations
# when its url tables were read under the current filter (:dump_known), else
# the web service's answer kept for the MBID (its target's, a merged MBID's)
# when there is one. One expression for the pick and the re-check, so the two
# never read the links apart.
_LINKED_IDS = """
CASE WHEN :dump_known THEN ARRAY(
         SELECT DISTINCT (regexp_match(u.url, :deezer, 'i'))[1]::bigint
           FROM mb_artist ma
           JOIN mb_l_artist_url l ON l.entity0 = ma.id
           JOIN mb_url u ON u.id = l.entity1
          WHERE ma.gid = {m} AND u.url ~* :deezer ORDER BY 1)
     WHEN EXISTS (SELECT 1 FROM mbws_answers ans WHERE ans.kind = 'artist' AND ans.mbid = {m}) THEN ARRAY(
         SELECT DISTINCT (regexp_match(au.url, :deezer, 'i'))[1]::bigint
           FROM mbws_answers ans
           JOIN mbws_artist_urls au ON au.artist = COALESCE(ans.target, ans.mbid)
          WHERE ans.kind = 'artist' AND ans.mbid = {m} AND au.url ~* :deezer ORDER BY 1)
END"""


def _link_params(db: Session) -> dict:
    import mb_dump_load
    from desktop.p2p import mb_asks
    rev = db.execute(text(f"SELECT (SELECT value::int FROM user_settings WHERE key = :k) "
                          f"FROM ({mb_asks.DUMP_HELD_SQL}) held"),
                     {"k": mb_dump_load.URL_FILTER_KEY}).first()
    return {"deezer": deezer_photos.DEEZER_ARTIST_PAGE,
            "dump_known": rev is not None and (rev[0] or 1) >= mb_dump_load.URL_FILTER_REV}


class Decision(NamedTuple):
    mbid: Optional[str]
    owned_mbids: List[str]
    owned_albums: List[str]


def decide(db: Session, artist_ids: List[str]) -> Dict[str, Decision]:
    """Each row's decision (see the module docstring), by artist id."""
    rows = db.execute(text(_DECISION.format(rows=_FOR_IDS) + """
        SELECT artist_id::text, mbid::text, owned_mbids::text[], owned_albums::text[]
          FROM decided"""), {"ids": list(artist_ids)}).fetchall()
    return {r[0]: Decision(r[1], list(r[2]), list(r[3])) for r in rows}


def photo_mbid(db: Session, artist_id: str) -> Optional[str]:
    """The MBID whose photo the row shows — on a namesake split, the page of
    that namesake shows it (routers/artists, `wears_photo`): its settled
    pick's; while none is settled, the one its next showing picks for."""
    row = db.execute(text("SELECT mbid::text, moved FROM artist_photo_picks WHERE artist_id = :id"),
                     {"id": artist_id}).first()
    if row is not None and not row[1]:
        return row[0]
    from canon import _dump_lock_held
    with _dump_lock_held() as got:
        if got:
            return decide(db, [artist_id])[artist_id].mbid
    return row[0] if row else None


# ── the links ────────────────────────────────────────────────────────────────

def _linked_ids(db: Session, mbid: str, priority: int) -> Tuple[Optional[List[int]], bool]:
    """The Deezer artist ids MusicBrainz links the MBID to (_LINKED_IDS), None
    where this node does not know them, and whether MusicBrainz is asked: on a
    node of slices with no fresh answer the MBID is queued at `priority`, and
    what is known now is returned — `answered` compares what comes."""
    import mb_answers
    from desktop.p2p import mb_asks
    asked = False
    if db.execute(text(mb_asks.DUMP_HELD_SQL)).first() is None and mb_answers.required():
        answer = mb_answers.answer("artist", mbid)
        if answer is None or not answer.fresh:
            mb_answers.enqueue([("artist", mbid)], priority)
            asked = True
    return db.execute(text("SELECT " + _LINKED_IDS.format(m="CAST(:mbid AS uuid)")),
                      {"mbid": mbid, **_link_params(db)}).scalar(), asked


# The settled picks for an MBID and the pages it is linked to as this node
# knows them now ({one}: of one MBID alone)
_LINKS = """links AS (
    SELECT p.artist_id, """ + _LINKED_IDS.format(m="p.mbid") + """ AS ids
      FROM artist_photo_picks p WHERE NOT p.moved AND p.mbid IS NOT NULL{one}
)"""


def _keep_agreeing(db: Session, mbid: Optional[str] = None) -> int:
    """The settled picks (of one MBID, or all) made with no link known, or
    none given, that the links known now agree with: the page worn is among
    them — the pick is that link's, bound by it, as if it had been known — or
    MusicBrainz links none. Deezer is asked nothing. A pick whose links still
    differ after this is to be made again."""
    return db.execute(text(f"""
        WITH {_LINKS.format(one=" AND p.mbid = CAST(:mbid AS uuid)" if mbid else "")},
        kept AS (
            UPDATE artist_photo_picks p
               SET linked_ids = l.ids,
                   owned_albums = CASE WHEN p.provider_artist_id = ANY(l.ids) THEN NULL ELSE p.owned_albums END
              FROM links l
             WHERE l.artist_id = p.artist_id AND l.ids IS NOT NULL AND p.linked_ids IS DISTINCT FROM l.ids
               AND cardinality(COALESCE(p.linked_ids, '{{}}')) = 0
               AND (p.provider_artist_id = ANY(l.ids) OR cardinality(l.ids) = 0)
            RETURNING p.mbid, p.provider_artist_id, p.provider_artist_id = ANY(l.ids) AS worn
        ), bound AS (
            INSERT INTO artist_photo_bindings (mbid, provider, provider_artist_id, matcher)
            SELECT DISTINCT ON (mbid) mbid, 'deezer', provider_artist_id, 'mb_link' FROM kept WHERE worn
            ON CONFLICT (mbid) DO UPDATE
               SET provider = EXCLUDED.provider, provider_artist_id = EXCLUDED.provider_artist_id,
                   matcher = EXCLUDED.matcher, bound_at = now()
        )
        SELECT count(*) FROM kept"""), {"mbid": mbid, **_link_params(db)}).scalar()


def answered(mbid: str) -> List[str]:
    """MusicBrainz's answer about the MBID may be kept now: its links against
    those the settled picks for it read. A pick made with none known, whose
    page is among them, stands, bound by the link (_keep_agreeing); any other
    whose links are others now is marked, to be picked again. Returns the artists marked. Called as the answer leaves
    MusicBrainz's queue and after a pick made while it was asked, so whichever
    of the two is written last finds the other. Nothing while a dump load
    holds MusicBrainz's tables: its end re-checks every pick."""
    from canon import _dump_lock_held
    from database import get_db_context
    with _dump_lock_held() as got:
        if not got:
            return []
        with get_db_context() as db:
            _keep_agreeing(db, mbid)
            marked = [r[0] for r in db.execute(text(f"""
                WITH {_LINKS.format(one=" AND p.mbid = CAST(:mbid AS uuid)")}
                UPDATE artist_photo_picks p SET moved = TRUE FROM links l
                 WHERE l.artist_id = p.artist_id AND NOT p.moved
                   AND l.ids IS NOT NULL AND p.linked_ids IS DISTINCT FROM l.ids
                RETURNING p.artist_id::text"""), {"mbid": mbid, **_link_params(db)})]
    if marked:
        logger.info("artist photos: MusicBrainz links MBID %s to other Deezer pages than its pick read "
                    "— to be picked again", mbid)
    return marked


# ── the evidence ─────────────────────────────────────────────────────────────

def _evidence(db: Session, artist_id: str, mbid: Optional[str]) -> List[List[str]]:
    """Albums WE credit to this artist, in tiers — owned, listened, the rest —
    as deezer_photos._pick weighs them. Collapsed to the RELEASE GROUP first
    (`musicbrainz_id` is the RG id here): our rows are editions, and seven
    of them are one record — "Blade Runner (Esper Edition MK2)", "(Trilogy,
    25th Anniversary)"... Sending those spends the budget on one album under
    names no catalogue carries; the group's shortest title is the canonical
    one Deezer also uses. Within a tier MB-backed groups rank first, then by
    how much of the artist's work they are. On a row of several MBIDs the
    albums the canon gave another of them stay out: they are another
    artist's evidence.

    Sending MANY costs nothing: a candidate's catalogue is fetched once and
    every title is checked against it — measured on Vangelis, the right
    candidate goes 2 → 15 matches at 6 → 40 titles while both impostors stay
    at zero. An owned album is his evidence through its copy's files, a
    phantom through MusicBrainz's tracklist; a composer's albums are his too
    (track_credits): Deezer files a recording of his work under him."""
    rows = db.execute(text("""
        SELECT (array_agg(al.title ORDER BY length(al.title), al.title))[1] AS title,
               min(att.tier) AS tier
        FROM albums al
        JOIN (SELECT att.album_id,
                     CASE WHEN EXISTS (SELECT 1 FROM listening_history lh
                                        WHERE lh.track_id = att.track_id
                                          AND lh.completed AND NOT lh.skipped)
                          THEN 1 ELSE 2 END AS tier
                FROM album_tracks att
               WHERE att.track_id IN (SELECT track_id FROM track_artists WHERE artist_id = :id
                                      UNION SELECT track_id FROM track_credits WHERE artist_id = :id)
              UNION ALL
              SELECT av.album_id, 0 FROM owned_files f
                JOIN album_variants av ON av.id = f.album_variant_id
               WHERE f.track_id IN (SELECT track_id FROM track_artists WHERE artist_id = :id
                                    UNION SELECT track_id FROM track_credits WHERE artist_id = :id)
             ) att ON att.album_id = al.id
        WHERE NOT al.loose   -- an artist's loose tracks: no title a catalogue carries
          AND NOT EXISTS (SELECT 1 FROM album_artists aa
                           WHERE aa.album_id = al.id AND aa.artist_id = :id
                             AND aa.mbid IS DISTINCT FROM CAST(:mbid AS uuid)
                             AND aa.mbid IN (SELECT am.mbid FROM artist_mbids am
                                              WHERE am.artist_id = :id))
        GROUP BY COALESCE(al.musicbrainz_id::text, al.id::text)
        ORDER BY min(att.tier), bool_or(al.musicbrainz_id IS NOT NULL) DESC, count(*) DESC
        LIMIT 40
    """), {"id": artist_id, "mbid": mbid}).fetchall()
    tiers: List[List[str]] = [[], [], []]
    for title, tier in rows:
        tiers[tier].append(title)
    return tiers


def _latin_name(db: Session, artist_id: str, name: str, mbid: Optional[str]) -> Optional[str]:
    """The name in Latin letters of a row whose own is not in them
    (deezer_photos.latin), for a second search where Deezer finds no one by the first: MusicBrainz's
    English alias of the MBID, else its sort name turned round ("Yamashita,
    Tatsuro") — the dump's, a slice's or the web service's answer —, else our
    transliteration (`artists.name_latin`: it reads a Japanese name in kanji
    as Chinese, so it comes last). Whom it finds is worn on evidence alone:
    a transliteration is shared by more names than a name is."""
    if deezer_photos.latin(name):
        return None
    names = db.execute(text(r"""
        SELECT n FROM (
            SELECT al.name AS n, 0 AS source, al.primary_for_locale IS NOT TRUE AS other, al.id AS ord
              FROM mb_artist ma JOIN mb_artist_alias al ON al.artist = ma.id
             WHERE ma.gid = CAST(:mbid AS uuid) AND al.locale LIKE 'en%'
            UNION ALL
            SELECT al.name, 0, TRUE, al.ord
              FROM mbws_answers ans JOIN mbws_artist_aliases al ON al.artist = COALESCE(ans.target, ans.mbid)
             WHERE ans.kind = 'artist' AND ans.mbid = CAST(:mbid AS uuid) AND al.locale LIKE 'en%'
            UNION ALL
            SELECT regexp_replace(s.sort_name, '^([^,]+), ([^,]+)$', '\2 \1'), 1, FALSE, 0
              FROM (SELECT sort_name FROM mb_artist WHERE gid = CAST(:mbid AS uuid)
                    UNION ALL
                    SELECT ma.sort_name FROM mbws_answers ans
                      JOIN mbws_artists ma ON ma.mbid = COALESCE(ans.target, ans.mbid)
                     WHERE ans.kind = 'artist' AND ans.mbid = CAST(:mbid AS uuid)) s
            UNION ALL
            SELECT name_latin, 2, FALSE, 0 FROM artists WHERE id = :id
        ) x WHERE n <> '' ORDER BY source, other, ord"""), {"id": artist_id, "mbid": mbid}).scalars()
    return next((n for n in names if deezer_photos.latin(n)), None)


# ── the picture ──────────────────────────────────────────────────────────────

def _picture_bytes(url: str) -> bytes:
    """The picture's bytes, held by the caller for one test; a failure is
    transient — the pick is left as it was and asked again at a later
    request, never pinned as none."""
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True,
                          verify=tls_trust.context()) as client:
            resp = client.get(url)
    except httpx.HTTPError as e:
        raise TransientFetchError(f"picture {url}: {e}") from e
    if resp.status_code == 429:
        raise RateLimitError(f"picture {url}: HTTP 429")
    if resp.status_code != 200 or not resp.content:
        raise TransientFetchError(f"picture {url}: HTTP {resp.status_code}")
    return resp.content


def _no_face(md5: str) -> Optional[str]:
    """Why the picture at this address is no face, or None for one: Deezer's
    silhouette, which it serves under a picture's own address too (on the
    master's copy one linked page of 53 read), or no picture at all. Its
    bytes are read for this test alone and dropped: the node keeps no copy
    (B-328)."""
    phash = perceptual_hash(_picture_bytes(deezer_photos.picture_url(md5)))
    if phash is None:
        return "is no image that decodes"
    if ((phash ^ SILHOUETTE_PHASH) & _BITS64).bit_count() <= SILHOUETTE_RADIUS:
        return "is the silhouette"
    return None


def needs_pick(picked: bool, moved: bool, none_lapsed: bool) -> bool:
    """A showing has it picked: no pick yet, a pick whose input moved, or one
    settled on none longer than NONE_KEPT ago."""
    return not picked or moved or none_lapsed


def owes_address(picked: bool, moved: bool, provider_artist_id, picture) -> bool:
    """A settled pick that names its Deezer artist and not yet his picture's
    address: one db_migrate's `artist_photo_live_v1` kept. Its next showing
    has the address alone asked (`readdress`)."""
    return picked and not moved and provider_artist_id is not None and picture is None


class Plan(NamedTuple):
    """What a pick reads of the database before it asks Deezer anything."""
    name: str
    picture: Optional[str]          # the MD5 of the picture the row wears
    worn_id: Optional[int]          # its pick's provider artist
    picked: bool                    # a pick stands
    prev_mbid: Optional[str]        # the MBID that pick was for
    several: bool                   # the row holds several MBIDs: namesakes
    decision: Decision
    linked: Optional[List[int]]
    asked: bool                     # MusicBrainz is asked for the links: `answered` compares them
    tiers: List[List[str]]
    latin: Optional[str]            # his Latin name, where his own is in another script


class Outcome(enum.Enum):
    SETTLED = "settled"     # the pick is stored
    FAILED = "failed"       # a rate limit (which arms the cooldown) or a transient failure
    UNSURE = "unsure"       # it rests on an empty list of Deezer's: asked once more, then believed


def plan(db: Session, artist_id: str, priority: int) -> Optional[Plan]:
    """The pick's premises (the module docstring's first two steps' reads),
    the MBID's links asked of MusicBrainz at `priority` where this node has
    still to hear them; or None where nothing is picked now: the row is gone,
    or a dump load holds MusicBrainz's tables."""
    from canon import _dump_lock_held
    with _dump_lock_held() as got:
        if not got:
            return None
        row = db.execute(text("""
            SELECT a.name, encode(p.picture, 'hex'), p.provider_artist_id, p.artist_id IS NOT NULL,
                   p.mbid::text, (SELECT count(*) FROM artist_mbids am WHERE am.artist_id = a.id) > 1
              FROM artists a LEFT JOIN artist_photo_picks p ON p.artist_id = a.id
             WHERE a.id = :id"""), {"id": artist_id}).first()
        if row is None:
            return None
        d = decide(db, [artist_id])[artist_id]
        linked, asked = _linked_ids(db, d.mbid, priority) if d.mbid is not None else (None, False)
        return Plan(*row, d, linked, asked, _evidence(db, artist_id, d.mbid),
                    _latin_name(db, artist_id, row[0], d.mbid))


def _search(p: Plan) -> deezer_photos.Found:
    """Whom Deezer's search chooses for the row. Where no album matches, the
    name alone or his followers choose among namesakes: worn on a row of one
    MBID, never bound (with no namesake found, only his owned or heard
    albums: B-543). On a row of namesakes only evidence chooses (B-507: Era,
    the Japanese band, would wear eRa's face) — with none to weigh nothing is
    searched, and a lone namesake is weighed too. Where the name finds no one
    his Latin name is searched, on a row of one MBID, and evidence alone
    chooses there too."""
    evidence = any(p.tiers)
    if p.several and not evidence:
        return deezer_photos.Found(None, why="a row of namesakes, and no album to tell them apart by")
    found = deezer_photos.search_pick(p.name, p.tiers, weigh_lone=p.several)
    if p.several and found.artist is not None and not found.by_albums:
        return found._replace(artist=None, why="a row of namesakes, and no namesake's catalogue on Deezer "
                                               "holds an album of his")
    if found.artist is None and p.latin and evidence and not p.several:
        latin = deezer_photos.search_pick(p.latin, p.tiers, weigh_lone=True)
        if latin.by_albums:
            return latin
        return found._replace(why=f"{found.why}; as {p.latin!r}, "
                                  f"{latin.why or 'no namesake whose catalogue holds an album of his'}",
                              unsure=found.unsure or latin.unsure)
    return found


def pick(db: Session, artist_id: str, p: Plan, again: bool = False) -> Outcome:
    """Pick the row's photo by its plan (the third step), store the binding
    and the pick (SETTLED). FAILED leaves the row as it was, and a later
    showing picks; so does UNSURE — no one chosen, or a namesake by his
    followers, on an empty list — unless `again`: the second empty list is
    believed. Deezer is asked here: by routers/covers' worker, at its
    pace, for an artist a page showed."""
    d = p.decision
    matcher = None
    why = None                      # no picture: the reason
    try:
        chosen = None
        if p.linked:
            chosen = deezer_photos.pick_linked(p.linked)
            if chosen is not None:
                matcher = "mb_link"
        searched = matcher is None
        if searched:
            found = _search(p)
            if found.unsure and not found.by_albums and not again:
                api_cooldown.clear("deezer")
                logger.info("artist photo of %r: Deezer answered with an empty list — asked once more "
                            "before it is believed", p.name)
                return Outcome.UNSURE
            chosen, why = found.artist, found.why
            matcher = "catalogue_overlap" if found.by_albums else None
        picture = deezer_photos.picture(chosen) if chosen else None
        if chosen and picture is None:
            why = f"Deezer artist {chosen['id']} has no picture"
        if picture is not None and picture != p.picture:
            no_face = _no_face(picture)
            if no_face:
                picture, why = None, f"Deezer artist {chosen['id']}'s picture {no_face}"
        api_cooldown.clear("deezer")   # a clean response clears any prior cooldown
    except RateLimitError as e:
        logger.warning("artist photo rate-limited via Deezer for %r: %s", p.name, e)
        api_cooldown.arm("deezer", str(e))
        return Outcome.FAILED
    except TransientFetchError as e:
        logger.warning("artist photo transient via Deezer for %r: %s", p.name, e)
        return Outcome.FAILED

    # The photo worn is this MBID's on a row of one MBID: picked for it — no
    # namesake's face to mistake it for, unless MusicBrainz links the MBID to
    # other pages than the one it is of: the name chose it before the link
    # was known (B-554). On a row of namesakes only the
    # picture of the artist the evidence names now is: a face a search chose
    # with no evidence, or one an earlier pick matched where the evidence
    # names another page now, gives way (B-507)
    its_own = (not p.several and p.prev_mbid == d.mbid
               and (matcher != "mb_link" or p.worn_id in p.linked))
    if picture is not None:
        wears, worn = picture, int(chosen["id"])
    elif p.picture is not None and its_own:
        # The provider has no picture of this artist: the photo stays —
        # replaced, never removed
        wears, worn = p.picture, p.worn_id
    else:
        wears, worn = None, None

    if matcher is None:
        db.execute(text("DELETE FROM artist_photo_bindings WHERE artist_id = :id OR mbid = CAST(:mbid AS uuid)"),
                   {"id": artist_id, "mbid": d.mbid})
    else:
        key = "mbid" if d.mbid is not None else "artist_id"
        db.execute(text(f"""
            INSERT INTO artist_photo_bindings ({key}, provider, provider_artist_id, matcher)
            VALUES (:k, 'deezer', :p, CAST(:m AS photo_matcher))
            ON CONFLICT ({key}) DO UPDATE
               SET provider = EXCLUDED.provider, provider_artist_id = EXCLUDED.provider_artist_id,
                   matcher = EXCLUDED.matcher, bound_at = now()"""),
            {"k": d.mbid if d.mbid is not None else artist_id, "p": int(chosen["id"]), "m": matcher})
        if d.mbid is not None:
            # a row bound by its own overlap until an MBID was decided for it
            db.execute(text("DELETE FROM artist_photo_bindings WHERE artist_id = :id"), {"id": artist_id})
    db.execute(text("""
        INSERT INTO artist_photo_picks (artist_id, mbid, provider_artist_id, picture,
                                        owned_mbids, owned_albums, linked_ids)
        VALUES (:id, CAST(:mbid AS uuid), :worn, decode(:pic, 'hex'),
                CAST(:om AS uuid[]), CAST(:oa AS uuid[]), CAST(:li AS bigint[]))
        ON CONFLICT (artist_id) DO UPDATE
           SET mbid = EXCLUDED.mbid, provider_artist_id = EXCLUDED.provider_artist_id,
               picture = EXCLUDED.picture,
               owned_mbids = EXCLUDED.owned_mbids, owned_albums = EXCLUDED.owned_albums,
               linked_ids = EXCLUDED.linked_ids, moved = FALSE, picked_at = now()"""),
        {"id": artist_id, "mbid": d.mbid, "worn": worn, "pic": wears, "om": d.owned_mbids,
         "oa": d.owned_albums if searched else None, "li": p.linked})
    of = f" for MBID {d.mbid}" if d.mbid else ""
    if wears is None:
        logger.info("artist photo of %r%s: none — %s", p.name, of, why)
    elif wears != p.picture:
        logger.info("artist photo of %r: Deezer artist %s by %s%s", p.name, worn, matcher or "name", of)
    return Outcome.SETTLED


def readdress(db: Session, artist_id: str, provider_artist_id: int) -> bool:
    """The address of the picture a kept pick's Deezer artist wears (a pick
    `owes_address`, as db_migrate's `artist_photo_live_v1` left it): one
    `artist/{id}`, no search, the picture read once for
    the silhouette's test. Where Deezer has no such artist now, or no picture
    of him, the pick is marked, to be picked again whole.
    False on a rate limit (which arms the cooldown) or a transient failure:
    the pick is left as it was and a later showing asks again. Called by
    routers/covers' worker, as `pick`."""
    try:
        try:
            artist = deezer_photos.artist(provider_artist_id)
        except deezer_photos.NoData:
            artist = None
        picture = deezer_photos.picture(artist) if artist else None
        if picture is not None and _no_face(picture):
            picture = None
        api_cooldown.clear("deezer")
    except RateLimitError as e:
        logger.warning("artist photo's address rate-limited via Deezer for artist id=%s: %s",
                       provider_artist_id, e)
        api_cooldown.arm("deezer", str(e))
        return False
    except TransientFetchError as e:
        logger.warning("artist photo's address transient via Deezer for artist id=%s: %s",
                       provider_artist_id, e)
        return False
    # The pick as the request read it: a re-check that marked it meanwhile wins
    kept = db.execute(text("""
        UPDATE artist_photo_picks SET picture = decode(:pic, 'hex'), moved = :pic IS NULL
         WHERE artist_id = :id AND provider_artist_id = :p AND picture IS NULL AND NOT moved"""),
        {"pic": picture, "id": artist_id, "p": provider_artist_id}).rowcount
    if kept:
        logger.info("artist photo of %s: Deezer artist %s's %s", artist_id, provider_artist_id,
                    "address kept" if picture else "picture gone, to be picked again")
    return True


# ── the re-check ─────────────────────────────────────────────────────────────

def recheck() -> int:
    """Mark every settled pick whose input moved: the MBID decided now is
    another, the row's MBIDs his owned tracks credit are others, the Deezer
    pages MusicBrainz links its MBID to are others than it read (where this
    node knows them now, and but for a first link to the page worn, which
    _keep_agreeing adopts), or — a pick the search made — his owned albums are
    others, or on a row of namesakes it wears a face no binding names
    (B-507). One statement over the settled picks; a marked pick is
    picked again at its next showing. Called at the library's word (a scan's
    end, files removed, the listener's connect — library_counts), a canon
    run's end and a MusicBrainz load's; while a load holds MusicBrainz's
    tables it is skipped (the load's end calls it). A failure is logged here,
    never the listener's to end on. Returns how many it marked."""
    from canon import _dump_lock_held
    from database import get_db_context
    try:
        with _dump_lock_held() as got:
            if not got:
                return 0
            with get_db_context() as db:
                _keep_agreeing(db)
                marked = db.execute(text(_DECISION.format(rows=_FOR_SETTLED) + f""",
                    {_LINKS.format(one="")}
                    UPDATE artist_photo_picks p SET moved = TRUE
                      FROM decided d LEFT JOIN links l ON l.artist_id = d.artist_id
                     WHERE p.artist_id = d.artist_id AND NOT p.moved
                       AND (p.mbid IS DISTINCT FROM d.mbid
                            OR p.owned_mbids IS DISTINCT FROM d.owned_mbids
                            OR (p.owned_albums IS NOT NULL AND p.owned_albums IS DISTINCT FROM d.owned_albums)
                            -- what _keep_agreeing left: another page is linked
                            OR (l.ids IS NOT NULL AND p.linked_ids IS DISTINCT FROM l.ids)
                            -- on a row of namesakes, a face no binding names: a
                            -- search's with no evidence, or one kept where the
                            -- evidence named another page (picked before B-507,
                            -- or the row has gained a namesake since)
                            OR (EXISTS (SELECT 1 FROM row_mbids rm
                                         WHERE rm.artist_id = p.artist_id AND rm.n > 1)
                                AND p.provider_artist_id IS NOT NULL
                                AND NOT EXISTS (SELECT 1 FROM artist_photo_bindings b
                                                 WHERE (b.mbid = p.mbid OR b.artist_id = p.artist_id)
                                                   AND b.provider_artist_id = p.provider_artist_id)))"""),
                    _link_params(db)).rowcount
    except Exception as e:
        logger.error("artist photos: the re-check failed: %s", e, exc_info=True)
        return 0
    if marked:
        logger.info("artist photos: %d pick(s) whose input moved, picked again when next shown", marked)
    return marked


# ── the name key's repair (B-543) ────────────────────────────────────────────

# The key namesakes were compared by until 2026-12-21: a-z0-9 alone, so a name
# in another script read as "" and every other such name was its namesake
_OLD_KEY = re.compile(r"[^a-z0-9]+")


def _misread(name: str) -> bool:
    """A name the old key could confuse with another artist's: one holding a
    letter or digit still outside ASCII under the name key (CJK, Cyrillic,
    Greek, Hebrew, Arabic; ø, ł), or one the old key read as nothing ("!!!",
    full-width Latin). Plain accented Latin ("Björk") kept its Latin skeleton
    under the old key, and a false namesake needed the same skeleton."""
    return not norm_key(name).isascii() or not _OLD_KEY.sub("", name.lower())


def drop_misread_faces(db: Session) -> dict:
    """The faces a search chose under the old key for a name it misread give
    way, once (db_migrate's `artist_photo_fold_v1`, B-543): 巫娜 wore 陈悦's.
    A face is a derived value — this removes no row — and its next showing
    picks it again under the name key, the right ones back at one search and
    one picture each. Every face such a row's pick names but one an
    `mb_link` binding names — a search's, one kept from an earlier search —
    is cleared, its Deezer artist and its address; that pick and every other
    pick a search made for such a name is marked. Nothing else is touched,
    and a second run finds nothing. Returns the counts."""
    rows = db.execute(text("""
        SELECT a.id::text, a.name FROM artists a JOIN artist_photo_picks p ON p.artist_id = a.id
         WHERE (octet_length(a.name) <> char_length(a.name) OR a.name !~ '[A-Za-z0-9]')
           AND (p.provider_artist_id IS NOT NULL OR (p.owned_albums IS NOT NULL AND NOT p.moved))""")
                      ).fetchall()
    ids = [i for i, name in rows if _misread(name)]
    voided = [r[0] for r in db.execute(text("""
        SELECT p.artist_id::text FROM artist_photo_picks p
         WHERE p.artist_id = ANY(CAST(:ids AS uuid[])) AND p.provider_artist_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM artist_photo_bindings b
                            WHERE b.matcher = 'mb_link' AND b.mbid = p.mbid
                              AND b.provider_artist_id = p.provider_artist_id)"""), {"ids": ids})]
    picks = db.execute(text("""
        UPDATE artist_photo_picks
           SET moved = TRUE,
               provider_artist_id = CASE WHEN artist_id = ANY(CAST(:voided AS uuid[])) THEN NULL
                                         ELSE provider_artist_id END,
               picture = CASE WHEN artist_id = ANY(CAST(:voided AS uuid[])) THEN NULL ELSE picture END
         WHERE artist_id = ANY(CAST(:voided AS uuid[]))
            OR (artist_id = ANY(CAST(:ids AS uuid[])) AND owned_albums IS NOT NULL AND NOT moved)"""),
        {"voided": voided, "ids": ids}).rowcount
    return {"faces": len(voided), "picks": picks}
