"""
Artist detail endpoint.

Aggregates everything the Artist screen needs in a single roundtrip:
identity, Last.fm bio + tags, the artist's albums in user's library,
popular tracks (by local play count), and similar artists. The photo he
wears is the covers router's to serve; what the page says and offers beside
it — the credit, "Change photo", "Not this photo" — is here (artist_photo).
"""

import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import artist_photo
import mb_answers
from database import get_db_context
from db_pool import db_execute, db_query, db_query_one, in_looks_lane
from discography import (ALBUM_SORT_EXPR, fetch_new_albums, phantom_sort,
                         shelf_waits_for, sync_artist_discography)
from genre_queries import artist_genres
from release_groups import collapse_to_groups
from routers.covers import want_photos
from playback.manager import active_hqp_endpoint
from sql_queries import (ARTIST_LATIN, ARTIST_OWNED, ARTIST_UNPERFORMED, ARTIST_VARIOUS, HERE, album_away,
                         artist_owned_given, best_rip_order, loose_artist, owned_rank)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/artists", tags=["artists"])


# --- The open pages' word: what they wait for arrived --------------------------
# An opened artist or genre page asks for what it lacks — Last.fm's text
# (lastfm.ask_page / ask_genre, LASTFM-LAZY-1), a not-owned artist's list of
# ours (artist_kin.ask_page), his missing albums (sync_discography) — and says
# it is on its way (`bio_pending`, `kin_pending`, `text_pending`,
# `discography_pending`). Each end reaches the open pages over
# /api/events ('artist') with the ids of the pages it answers, an artist's or
# a genre's, or `all` for an end that answers no one page (a kin round's):
# only a page it names reads its snapshot again (ARTIST-PAGE-SPEED-1, B-410:
# a composer's page re-read its seconds-long payload at every other page's
# answer).
_sse_lock = threading.Lock()
_artist_sse_clients: list = []
# Past this many ids the word says `all`, as the `albums` word does
# (routers/settings._ALBUMS_WORD_MAX)
_ARTIST_WORD_MAX = 500


class _EveryPage:
    """wake_artist_clients' word for an end that answers no one page."""


EVERY_PAGE = _EveryPage()


class ArtistStream:
    """One /api/events connection's share of the word: its wake, and the
    page ids owed it since it last said one (`*`: every page)."""

    def __init__(self, evt, loop) -> None:
        self.evt, self.loop, self.owed = evt, loop, set()


def artist_sse_register(evt, loop) -> ArtistStream:
    stream = ArtistStream(evt, loop)
    with _sse_lock:
        _artist_sse_clients.append(stream)
    return stream


def artist_sse_unregister(stream: ArtistStream) -> None:
    with _sse_lock:
        _artist_sse_clients.remove(stream)


def wake_artist_clients(ids) -> None:
    """The open pages of `ids` (artist or genre ids) read their snapshot
    again; EVERY_PAGE, every open page that waits for something."""
    # lower-case, as the pages name them: a URL's id may be in any case
    owed = {"*"} if ids is EVERY_PAGE else {str(i).lower() for i in ids}
    with _sse_lock:
        for stream in _artist_sse_clients:
            stream.owed |= owed
        clients = list(_artist_sse_clients)
    for stream in clients:
        stream.loop.call_soon_threadsafe(stream.evt.set)


def artist_word(stream: ArtistStream) -> Optional[dict]:
    """What the connection is owed of the word, taken: `{"ids": [...]}` or
    `{"all": true}`; None when a wake already said it."""
    with _sse_lock:
        owed, stream.owed = stream.owed, set()
    if not owed:
        return None
    return {"all": True} if "*" in owed or len(owed) > _ARTIST_WORD_MAX else {"ids": sorted(owed)}

# Fetch-on-view gate: the artist screen triggers a missing-album reconcile
# (local MB dump) at most once a day per artist; the monthly background
# sync handles the rest.
_DISCOGRAPHY_VIEW_STALE_HOURS = 24


def _is_discography_stale(last_sync) -> bool:
    """True if the artist's new-album data should be refreshed on view."""
    if last_sync is None:
        return True
    if last_sync.tzinfo is None:
        last_sync = last_sync.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - last_sync > timedelta(
        hours=_DISCOGRAPHY_VIEW_STALE_HOURS
    )


# Supported album-sort modes. Each one corresponds to an ORDER BY
# expression injected below the role_priority grouping, plus a
# metric-line formatter that the tile renders under the title.
_ALBUM_SORTS = {
    "release_year",   # default
    "time_listened",
    "popularity",
    "recently_added",
    "a_z",
}


def _fmt_seconds(total: int) -> str:
    """Compact listening-time label, '12h 4m' / '42m' / '—' for nothing."""
    if total is None or total <= 0:
        return ""
    minutes = int(total) // 60
    if minutes < 1:
        return ""
    if minutes < 60:
        return f"{minutes}m"
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return f"{hours}h"
    return f"{hours}h {rem}m"


def _fmt_plays(count: int) -> str:
    """Human plays — 1.2M / 280k / 850. ListenBrainz listen counts (lower
    bounds — sums over users' top-1000 lists) can be huge; tile space is
    tight, so we compact above 1k."""
    if count is None or count <= 0:
        return ""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M".replace(".0M", "M")
    if count >= 1000:
        return f"{count / 1000:.0f}k"
    return str(count)


def _album_metric(row: dict, sort: str) -> str:
    """The one metric a tile shows under the chosen sort, pre-formatted so
    the UI never mirrors server formatting rules. Empty == unavailable; the
    tile renders it as '—' in the dimmed style."""
    if sort == "time_listened":
        return _fmt_seconds(row["time_listened_seconds"])
    if sort == "popularity":
        return _fmt_plays(row["popularity"])
    if sort == "recently_added":
        return _fmt_added(row["added_at"])
    return str(row["year"]) if row["year"] else ""


def _format_album_tiles(rows: list, sort: str) -> list:
    """Set `metric` and drop the raw metric columns — they are implementation
    detail of the sort; the tile only uses `metric` + the screen-wide sort."""
    for r in rows:
        r["metric"] = _album_metric(r, sort)
        r.pop("time_listened_seconds", None)
        r.pop("popularity", None)
        r.pop("added_at", None)
    return rows


def _fmt_added(added_at) -> str:
    """'3d ago' / '12h ago' / 'today'. The tile prefixes a small `+`
    glyph so the unit (when the album was added) is unambiguous."""
    if added_at is None:
        return ""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    if added_at.tzinfo is None:
        added_at = added_at.replace(tzinfo=timezone.utc)
    delta = now - added_at
    secs = int(delta.total_seconds())
    if secs < 3600:
        return "today"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    days = secs // 86400
    if days < 14:
        return f"{days}d ago"
    if days < 60:
        return f"{days // 7}w ago"
    if days < 365:
        return f"{days // 30}mo ago"
    return f"{days // 365}y ago"




def _gone() -> list:
    """The folders that do not answer now (scanner.gone_prefixes): what an
    album tile's mark reads."""
    from scanner import gone_prefixes
    return gone_prefixes()

# The tiles' artists an owned file names as a performer, read once for the
# row: their track rows hashed against the owned files (`tiles`, the
# query's candidates; artist_owned_given).
_PERFORMS = """performs AS MATERIALIZED (
            SELECT DISTINCT ta.artist_id
              FROM track_artists ta
              JOIN owned_files f ON f.track_id = ta.track_id
             WHERE ta.artist_id IN (SELECT kin_artist_id FROM tiles))"""

# What a page shows of the table's rows: the row is one horizontal scroll,
# the neighbours not owned come after the owned ones, and an artist of fifty
# years has recorded with more people than a row holds. The owned ranked
# neighbours of LIBRARY_KEPT, and the links of each reason of LINKS_KEPT.
PAGE_LIBRARY_TILES = 20
PAGE_LINK_TILES = 6

# Ours for a page (artist_kin): one tile a neighbour. A pair with a stated
# link and a ranked row is one tile under the link's line (the first of its
# links in the enum's order, at that link's place); `group` is where the
# neighbour stands — in the library or not — read here, as everywhere, never
# stored. Owned first; in each group the links, the most attested first, then
# the ranking. A link to a bare name (a compound credit's part with no track
# and no MBID) is no tile: its page would be empty, as Last.fm's list has it.
# `phantoms` false (the place's switch, routers.settings.phantoms_shown): the
# owned neighbours alone.
_KIN_TILES_SQL = f"""
    WITH tiles AS (
        SELECT kin_artist_id, l.reason AS link_reason, l.position AS link_position,
               r.reason AS rank_reason, r.detail, r.position
          FROM (SELECT DISTINCT ON (kin_artist_id) kin_artist_id, reason, position
                  FROM artist_kin
                 WHERE artist_id = %(id)s::uuid AND score IS NULL AND position <= %(links)s
                 ORDER BY kin_artist_id, reason) l
          FULL JOIN (SELECT kin_artist_id, reason, detail, position
                       FROM artist_kin
                      WHERE artist_id = %(id)s::uuid
                        AND (side = 'outward' OR (side = 'library' AND position <= %(top)s))) r
            USING (kin_artist_id)),
    {_PERFORMS}
    SELECT a.id::text AS id,
           a.name,
           {ARTIST_LATIN} AS latin,
           o.owned AS is_owned,
           'ours' AS source,
           CASE WHEN o.owned THEN 'library' ELSE 'outward' END AS "group",
           coalesce(t.link_reason, t.rank_reason)::text AS reason,
           CASE WHEN t.link_reason IS NULL THEN t.detail ELSE '{{}}'::text[] END AS detail,
           t.position
      FROM tiles t
      JOIN artists a ON a.id = t.kin_artist_id
      LEFT JOIN performs p ON p.artist_id = a.id
     CROSS JOIN LATERAL (SELECT {artist_owned_given("p.artist_id IS NOT NULL")} AS owned) o
     WHERE (%(phantoms)s OR o.owned)
       AND (EXISTS (SELECT 1 FROM track_artists ta4 WHERE ta4.artist_id = a.id)
            OR EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id))
     ORDER BY o.owned DESC, t.link_position NULLS LAST, t.link_reason, t.position, a.name"""

# Last.fm's list for a page ours does not answer, whole, by its match score
# (0..1): the row is a horizontal scroll, so the full set lets a person
# explore beyond the obvious top-5 without a separate "see all" screen.
#
# SYMMETRIC read: edges are stored directed (Last.fm getSimilar is a
# per-artist top-20, so A→B often exists while B's own list truncates
# A away — e.g. Submotion Orchestra→Hidden Orchestra at 0.95 with no
# reverse edge). Similarity is mutual, so both screens must surface
# the pair; max(score) wins when both directions exist. Its `is_owned` is
# the performing arm alone, as it always was, and `phantoms` false keeps the
# tiles it calls owned.
_LASTFM_TILES_SQL = f"""
        WITH edges AS (
            SELECT sa.similar_artist_id AS other_id, sa.match_score
            FROM similar_artists sa
            WHERE sa.artist_id = %(id)s::uuid
            UNION ALL
            SELECT sa.artist_id, sa.match_score
            FROM similar_artists sa
            WHERE sa.similar_artist_id = %(id)s::uuid
        ),
        tiles AS (
            SELECT other_id AS kin_artist_id, MAX(match_score) AS match_score
            FROM edges GROUP BY other_id
        ),
        {_PERFORMS}
        SELECT a.id::text AS id,
               a.name,
               {ARTIST_LATIN} AS latin,
               p.artist_id IS NOT NULL AS is_owned,
               'lastfm' AS source, NULL::text AS "group", NULL::text AS reason,
               '{{}}'::text[] AS detail
        FROM tiles e
        JOIN artists a ON a.id = e.kin_artist_id
        LEFT JOIN performs p ON p.artist_id = a.id
        -- Show only owned or phantom-CANONIZED similars; hide bare phantom-
        -- uncanonized rows (no tracks, no MBID — just a Last.fm name).
        WHERE (%(phantoms)s OR p.artist_id IS NOT NULL)
          AND (EXISTS (SELECT 1 FROM track_artists ta4 WHERE ta4.artist_id = a.id)
               OR EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id))
        ORDER BY e.match_score DESC NULLS LAST, a.name
"""


@router.get("/picture-credits")
def picture_credits() -> dict:
    """Settings › Picture credits: every artist picture from Wikimedia Commons
    this node shows, with its author, its licence and its page."""
    with get_db_context() as db:
        return {"pictures": artist_photo.credits(db)}


class _Shown(BaseModel):
    artist: uuid.UUID
    page: bool = False      # his own page shows it, the person's act


class _Missing(BaseModel):
    shown: List[_Shown] = Field(max_length=200)


@router.post("/photos", status_code=204)
async def ask_for_photos(body: _Missing) -> None:
    """The artists a page shows with no photo, in its order: what may be had
    for them from Wikimedia Commons is brought (routers/covers.want_photos)
    and said to every page (`photos`)."""
    await want_photos([(str(s.artist), s.page) for s in body.shown])


# A phone's photo is 3–15 MB; what the signature check admits (auth_hmac)
_PHOTO_MAX_BYTES = 20 * 2**20


def _photo_said(artist_id: str) -> dict:
    """The photo as it is after the owner's act, told to every page too."""
    from routers.settings import tell_photos
    with get_db_context() as db:
        now = artist_photo.described(db, artist_id)
    tell_photos({artist_id: now["picture"]})
    return now


def _known_artist(artist_id: str) -> str:
    try:
        artist_id = str(uuid.UUID(artist_id))
    except ValueError:
        artist_id = None
    if artist_id is None or db_query_one("SELECT 1 AS x FROM artists WHERE id = %(id)s::uuid",
                                         {"id": artist_id}) is None:
        raise HTTPException(status_code=404, detail="artist not found")
    return artist_id


@router.get("/{artist_id}/photo")
def get_photo(artist_id: str) -> dict:
    """The photo he wears as the artist page says it (artist_photo.described):
    asked again when a photo came for him while the page was open."""
    with get_db_context() as db:
        return artist_photo.described(db, _known_artist(artist_id))


@router.post("/{artist_id}/photo")
async def set_photo(artist_id: str, request: Request) -> dict:
    """"Change photo": the picture the owner chose, the request's raw body (as
    the profile's: the signer hashes the bytes it sends). Read no further than
    _PHOTO_MAX_BYTES; decoded as a cover is — by its own bytes, whatever the
    request calls it, its size judged before a pixel is — and kept as a WebP
    that holds nothing the camera wrote beside it."""
    artist_id = await run_in_threadpool(_known_artist, artist_id)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > _PHOTO_MAX_BYTES:
            raise HTTPException(status_code=413, detail="The picture is over 20 MB. Choose a smaller one.")

    def keep() -> Optional[str]:
        with get_db_context() as db:
            return artist_photo.set_own(db, artist_id, bytes(data))
    # Encoded where the covers are: as many at once as the lane has threads
    if not data or await in_looks_lane(keep) is None:
        raise HTTPException(status_code=422, detail="This file is not a picture Sautium can read. "
                                                    "Choose a JPEG, PNG or WebP.")
    return await run_in_threadpool(_photo_said, artist_id)


class _Refused(BaseModel):
    picture: str        # the picture the page shows, as /photo named it


@router.post("/{artist_id}/photo/refuse")
def refuse_photo(artist_id: str, body: _Refused) -> dict:
    """"Not this photo". What he wears by now where the page showed another:
    nothing is refused unseen."""
    artist_id = _known_artist(artist_id)
    with get_db_context() as db:
        artist_photo.refuse(db, artist_id, body.picture)
    return _photo_said(artist_id)


@router.post("/{artist_id}/photo/automatic")
def automatic_photo(artist_id: str) -> dict:
    """"Back to automatic"."""
    artist_id = _known_artist(artist_id)
    with get_db_context() as db:
        artist_photo.automatic(db, artist_id)
    return _photo_said(artist_id)


@router.get("/{artist_id}")
def get_artist(
    artist_id: str,
    sort: Optional[str] = Query(default=None),
    mbid: Optional[str] = Query(default=None),
) -> dict:
    # The page names no sort: the person's last pick is read here, not asked
    # by a request of its own before this one (B-410)
    if sort is None:
        from routers.settings import saved_albums_sort
        sort = saved_albums_sort()
    elif sort not in _ALBUM_SORTS:
        sort = "release_year"
    artist = db_query_one(f"""
        SELECT a.id::text AS id,
               a.name,
               {ARTIST_LATIN} AS latin,
               a.last_album_sync,
               {ARTIST_OWNED} AS page_owned,
               {ARTIST_VARIOUS} AS various
        FROM artists a
        WHERE a.id = %(id)s::uuid
    """, {"id": artist_id})

    if not artist:
        raise HTTPException(status_code=404, detail="artist not found")
    page_owned = artist.pop("page_owned")
    # Music beyond his library on this page, by each place's switch
    # (PHANTOM-PLACES-1): a page of an artist he does not own is what he
    # opened, so its discography and its popular tracks show whole; only
    # its neighbours follow their switch
    from routers.settings import phantom_places, phantoms_shown
    said = phantom_places()
    beyond = {place: phantoms_shown(place, said) or (place != "similar_artists" and not page_owned)
              for place in ("similar_artists", "missing_albums", "popular_tracks")}
    # Various Artists' page is its owned compilations: no shelf of
    # MusicBrainz's, no neighbours (sql_queries.ARTIST_VARIOUS)
    various = artist.pop("various")

    # last_album_sync drives the fetch-on-view refresh decision; it's not
    # part of the response shape the screen consumes.
    last_album_sync = artist.pop("last_album_sync", None)

    # The on-demand lane of the ListenBrainz slice cycle: an artist whose
    # MBIDs the ledger does not vouch for yet, opened on a node without the
    # statistics dump, is asked of the network now — the durable row is the
    # request (the cycle serves it first), the NOTIFY only the wake — of a
    # new request alone: the cycle asks a page's artist at once the first
    # time, outside its pace, and the page opened again while its request
    # waits (a re-read after each batch the cycle imports) is no new one.
    # Version upgrades are the cycle's job, not this page's. With P2P sharing
    # off no request is made: a row kept for later would ask, the day sharing
    # comes back, about every page opened meanwhile.
    from routers.sync import sharing_enabled
    if sharing_enabled() and db_execute("""
            INSERT INTO lb_slice_requests (artist_id)
            SELECT %(id)s::uuid
             WHERE EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = %(id)s::uuid)
               AND NOT EXISTS (SELECT 1 FROM user_settings WHERE key = 'listenbrainz.db_version')
               AND NOT EXISTS (SELECT 1 FROM lb_slice_fetches f
                               JOIN artist_mbids am ON am.mbid = f.artist_mbid
                               WHERE am.artist_id = %(id)s::uuid)
            ON CONFLICT (artist_id) DO NOTHING
            RETURNING artist_id""", {"id": artist_id}):
        db_execute("NOTIFY sautium_lb_request")
    artist["lb_pending"] = db_query_one(
        "SELECT 1 AS x FROM lb_slice_requests WHERE artist_id = %(id)s::uuid",
        {"id": artist_id}) is not None
    # Last.fm's answer for what this page shows, asked now if it is due
    # (lastfm.ask_page); while the node's share of the network's lookups is
    # spent the page says it comes later instead
    import lastfm
    asked = lastfm.ask_page(artist_id, artist["name"])
    artist["bio_pending"] = asked == "pending"

    # --- Namesake disambiguation ------------------------------------------
    # One display name can map to several real MB artists (e.g. two bands
    # called "Enigma"); they collapse to a single name-UUID but album_artists
    # .mbid attributes each album to the right one. When >=2 namesakes have
    # OWNED tracks we split the page: the dominant (most owned listening time —
    # total duration, not track count) is the landing, the others get their
    # own lean page reached via a pointer. Every content block below is scoped
    # to the selected namesake's albums; the dominant also absorbs NULL-mbid
    # residue so nothing owned is ever orphaned.
    namesakes = db_query("""
        WITH ns AS (
            SELECT DISTINCT aa.mbid, aa.album_id
            FROM album_artists aa
            WHERE aa.artist_id = %(id)s::uuid AND aa.mbid IS NOT NULL
        ),
        owned AS (
            -- one row per owned track: a rip here and a copy at the
            -- HQPlayer are the same track, not two
            SELECT mbid,
                   COUNT(*) AS owned_tracks,
                   COALESCE(SUM(duration_seconds), 0)::bigint AS owned_seconds,
                   COUNT(DISTINCT album_id) AS owned_albums
            FROM (SELECT DISTINCT ON (ns.mbid, mf.track_id)
                         ns.mbid, av.album_id, mf.duration_seconds
                  FROM ns
                  JOIN album_variants av ON av.album_id = ns.album_id
                  JOIN owned_files mf ON mf.album_variant_id = av.id
                  ORDER BY ns.mbid, mf.track_id, mf.location) x
            GROUP BY mbid
        )
        SELECT am.mbid::text AS mbid,
               am.about,
               am.name AS mb_name,
               o.owned_tracks,
               o.owned_seconds,
               o.owned_albums,
               (SELECT mf2.cover_id::text
                FROM album_artists aa2
                JOIN album_variants av2 ON av2.album_id = aa2.album_id
                JOIN media_files mf2 ON mf2.album_variant_id = av2.id
                WHERE aa2.artist_id = am.artist_id AND aa2.mbid = am.mbid
                  AND mf2.cover_id IS NOT NULL
                LIMIT 1) AS cover_id
        FROM artist_mbids am
        JOIN owned o ON o.mbid = am.mbid
        WHERE am.artist_id = %(id)s::uuid AND o.owned_tracks > 0
        ORDER BY o.owned_seconds DESC, o.owned_tracks DESC, am.mbid
    """, {"id": artist_id})

    split = len(namesakes) >= 2
    selected = None
    selected_mbid = None
    is_dominant = is_external = wears_photo = False
    album_ids = None
    album_filter_al = album_filter_av = album_filter_at = ""
    if split:
        selected = next((n for n in namesakes if n["mbid"] == mbid), namesakes[0])
        selected_mbid = selected["mbid"]
        is_dominant = selected_mbid == namesakes[0]["mbid"]

        lf = db_query_one(
            "SELECT lastfm_mbid::text AS m FROM artists WHERE id = %(id)s::uuid",
            {"id": artist_id},
        )
        lastfm_mbid = lf["m"] if lf else None
        # Last.fm's similar artists are of the MBID Last.fm describes; the
        # photo is of the MBID it was picked for (artist_photo)
        is_external = lastfm_mbid is not None and selected_mbid == lastfm_mbid
        with get_db_context() as db:
            wears_photo = artist_photo.photo_mbid(db, artist_id) == selected_mbid

        # An album MusicBrainz credits to him names its namesake by MBID too;
        # one naming none of the owned namesakes is the dominant's
        album_ids = [r["album_id"] for r in db_query("""
            SELECT aa.album_id::text AS album_id
            FROM album_artists aa
            WHERE aa.artist_id = %(id)s::uuid
              AND (aa.mbid = %(sel)s::uuid OR (%(dom)s AND aa.mbid IS NULL))
            UNION
            SELECT ac.album_id::text
            FROM album_credits ac
            JOIN albums cal ON cal.id = ac.album_id AND cal.musicbrainz_id = ac.release_group
            WHERE ac.artist_id = %(id)s::uuid
              AND (ac.mbid = %(sel)s::uuid OR (%(dom)s AND ac.mbid <> ALL(CAST(%(ns)s AS uuid[]))))
        """, {"id": artist_id, "sel": selected_mbid, "dom": is_dominant,
              "ns": [n["mbid"] for n in namesakes]})]
        album_filter_al = "AND al.id = ANY(%(album_ids)s::uuid[])"
        album_filter_av = "AND av.album_id = ANY(%(album_ids)s::uuid[])"
        album_filter_at = "AND at.album_id = ANY(%(album_ids)s::uuid[])"

    bio_row = db_query_one("""
        SELECT content, summary, url
        FROM artist_bios
        WHERE artist_id = %(id)s::uuid
    """, {"id": artist_id})
    artist["bio"] = bio_row["content"] if bio_row else None
    artist["bio_summary"] = bio_row["summary"] if bio_row else None
    # The node's share of the network's Last.fm lookups is spent (the
    # Worker's word) and there is no text to show yet
    artist["bio_later"] = (asked == "later"
                           and not (artist["bio"] or artist["bio_summary"]))
    # The Last.fm page this artist's bio, tags, stats and similars came from —
    # the credit link clause 2.7 of the API terms requires. Name-keyed, so it
    # survives the namesake nulling below: every namesake of the name shares it.
    artist["lastfm_url"] = bio_row["url"] if bio_row else None

    # The Last.fm bio is the merged "there is more than one artist named X"
    # blob describing ALL namesakes, so it belongs only on the dominant landing.
    if split and not is_dominant:
        artist["bio"] = None
        artist["bio_summary"] = None
    # Last.fm's notices under the bio: its link back, the CC BY-SA licence, a
    # Wikipedia article's (its terms' 4.2.4, the text's own licence)
    artist["bio_notice"] = lastfm.bio_notice(artist["bio_summary"], artist["bio"]) or None

    # Genres for this artist — same evidence rule as the genre detail
    # page (so artist-X-on-genre-Y and genre-Y-on-artist-X stay in
    # sync). An artist is "in" a genre if either the Last.fm artist-
    # tag for it carries weight >= 10 OR the artist has at least 5
    # primary tracks on albums tagged with that genre (album_genres).
    # Last.fm weight wins on sort; track count is the supplementary
    # signal that surfaces niche artists whose Last.fm tagging is
    # weak but whose tracks are clearly genre-tagged in the library.
    # The non-alphanumeric-strip lets "nu-jazz" resolve to "Nu Jazz".
    artist["tags"] = artist_genres(artist_id)

    # In split mode the artist-level Last.fm tags above can't be attributed to
    # one namesake, so the chips come purely from the album-grain genres of the
    # selected namesake's own albums (no min-track threshold — a namesake may
    # own only one or two albums).
    if split:
        # MB release-group genres are authoritative; the owner's file tags are
        # noisy (the disco "Ska' Chou Chou" compilation is filetag-tagged
        # "New Age", which reads as the OTHER namesake, Cretu). Prefer MB and
        # fall back to file tags only when the namesake has no MB genre at all.
        artist["tags"] = db_query("""
            WITH g AS (
                SELECT ag.genre_id, ag.source, ag.count
                FROM album_genres ag
                WHERE ag.album_id = ANY(%(album_ids)s::uuid[])
            )
            SELECT ge.id::text AS genre_id, ge.name,
                   0::int AS weight,
                   SUM(g.count)::int AS track_count
            FROM g
            JOIN genres ge ON ge.id = g.genre_id
            WHERE g.source = 'mb'
               OR NOT EXISTS (SELECT 1 FROM g g2 WHERE g2.source = 'mb')
            GROUP BY ge.id, ge.name
            ORDER BY track_count DESC, ge.name
            LIMIT 12
        """, {"album_ids": album_ids})

    # Discography: every album where the artist appears in any role, and
    # every one MusicBrainz credits to him (album_credits, B-278).
    # role_priority sorts the list so genuine solo records lead, true
    # collabs (multiple primary artists) follow, and featured-only
    # appearances close out the grid. is_primary feeds a small
    # "feat." badge on tiles where the artist isn't the headline.
    #
    # Per-album metrics (listening time, scrobble count, added-at) are
    # always computed so the UI can switch sort without an extra
    # round-trip. role_priority is the primary ORDER BY column for
    # every sort — solo work stays grouped, feat. credits stay in
    # their own block — and the user-picked column controls the order
    # within each group.
    sort_expr = ALBUM_SORT_EXPR[sort]

    rows = db_query(f"""
        WITH mine AS (
            -- the albums he performs on, and those MusicBrainz credits to him
            -- (album_credits, the album's current group) that he did not
            -- compose: a credited composer's album stands on Composed alone
            SELECT av2.album_id
              FROM album_variants av2
              JOIN owned_files mf2 ON mf2.album_variant_id = av2.id
              JOIN track_artists ta2 ON ta2.track_id = mf2.track_id
             WHERE ta2.artist_id = %(id)s::uuid
            UNION
            SELECT ac.album_id
              FROM album_credits ac
              JOIN albums cal ON cal.id = ac.album_id AND cal.musicbrainz_id = ac.release_group
             WHERE ac.artist_id = %(id)s::uuid
               AND EXISTS (SELECT 1 FROM album_variants cav JOIN owned_files cf ON cf.album_variant_id = cav.id
                            WHERE cav.album_id = ac.album_id)
               AND NOT EXISTS (SELECT 1 FROM album_variants cav
                                 JOIN owned_files cf ON cf.album_variant_id = cav.id
                                 JOIN track_credits tc ON tc.track_id = cf.track_id
                                WHERE cav.album_id = ac.album_id AND tc.artist_id = %(id)s::uuid
                                  AND tc.role = 'composer')
        ),
        credited AS (
            SELECT ac.album_id FROM album_credits ac
              JOIN albums cal ON cal.id = ac.album_id AND cal.musicbrainz_id = ac.release_group
             WHERE ac.artist_id = %(id)s::uuid
        ),
        album_pop AS (
            -- ListenBrainz listens per album of his, over its DISTINCT
            -- tracks, apart from the listening history join below — joined
            -- there it multiplied by listens. A track binds to every
            -- recording of the song, so the recordings' counts sum. His
            -- albums' tracks alone: summed for the whole library, this was
            -- most of the page's buffers (B-410).
            SELECT x.album_id, SUM(lr.listen_count)::bigint AS popularity
            FROM (SELECT DISTINCT av.album_id, mf.track_id
                  FROM album_variants av
                  JOIN owned_files mf ON mf.album_variant_id = av.id
                  WHERE av.album_id IN (SELECT album_id FROM mine)) x
            JOIN track_mbids tm ON tm.track_id = x.track_id
            JOIN lb_recording lr ON lr.recording_mbid = tm.recording_mbid
            GROUP BY x.album_id
        ),
        metrics AS (
            SELECT al.id AS album_id,
                   COALESCE(SUM(lh.duration_listened), 0)::bigint
                       AS time_listened_seconds,
                   COALESCE(MAX(ap.popularity), 0)::bigint
                       AS popularity
            FROM albums al
            JOIN album_variants av ON av.album_id = al.id
            JOIN owned_files mf ON mf.album_variant_id = av.id
            JOIN tracks t ON t.id = mf.track_id
            LEFT JOIN listening_history lh ON lh.track_id = t.id
            LEFT JOIN album_pop ap ON ap.album_id = al.id
            WHERE al.id IN (
                SELECT album_id FROM mine)
            {album_filter_al}
            GROUP BY al.id
        )
        SELECT al.id::text AS id,
               al.title,
               al.musicbrainz_id::text AS musicbrainz_id,
               al.release_year AS year,
               al.created_at AS added_at,
               -- where the album's files are: a copy only the HQPlayer's
               -- library holds wears a badge on its tile
               CASE WHEN bool_or(av.location = 'local') THEN 'local' ELSE 'hqplayer' END AS location,
               -- the external cover only where no file here carries one
               CASE WHEN NOT EXISTS (SELECT 1 FROM media_files mfc
                                     JOIN album_variants avc ON avc.id = mfc.album_variant_id
                                     WHERE avc.album_id = al.id AND mfc.cover_id IS NOT NULL)
                    THEN al.cover_url END AS cover_url,
               (SELECT mf.cover_id::text
                FROM media_files mf
                JOIN album_variants av ON av.id = mf.album_variant_id
                WHERE av.album_id = al.id AND mf.cover_id IS NOT NULL
                LIMIT 1) AS cover_id,
               (SELECT mf2.id
                FROM media_files mf2
                JOIN album_variants av2 ON av2.id = mf2.album_variant_id
                WHERE av2.album_id = al.id
                ORDER BY mf2.disc_number, mf2.track_number
                LIMIT 1) AS media_file_id,
               -- headlining: a primary artist of a track, or a name of the
               -- album's MusicBrainz credit (on "Stalker" both of its two)
               BOOL_OR(ta.role = 'primary' AND ta.artist_id = %(id)s::uuid)
                   OR al.id IN (SELECT album_id FROM credited) AS is_primary,
               CASE
                 WHEN BOOL_OR(ta.role = 'primary' AND ta.artist_id = %(id)s::uuid)
                      AND NOT BOOL_OR(ta.role = 'primary' AND ta.artist_id <> %(id)s::uuid)
                   THEN 1
                 WHEN BOOL_OR(ta.role = 'primary' AND ta.artist_id = %(id)s::uuid)
                      OR al.id IN (SELECT album_id FROM credited)
                   THEN 2
                 ELSE 3
               END AS role_priority,
               m.time_listened_seconds,
               m.popularity,
               -- his album none of whose files opens here now: the tile's mark (B-152)
               {album_away('al.id')} AS not_here,
               {loose_artist('al')} AS loose_artist_id
        FROM albums al
        JOIN album_variants av ON av.album_id = al.id
        JOIN owned_files mf ON mf.album_variant_id = av.id
        JOIN tracks t ON t.id = mf.track_id
        JOIN track_artists ta ON ta.track_id = t.id
        JOIN metrics m ON m.album_id = al.id
        WHERE al.id IN (SELECT album_id FROM mine)
        {album_filter_al}
        GROUP BY al.id, al.title, al.musicbrainz_id, al.release_year, al.created_at,
                 al.cover_url, m.time_listened_seconds, m.popularity
        -- an artist's loose tracks close the list, after every release (SINGLES-1)
        ORDER BY al.loose, role_priority, {sort_expr}
    """, {"id": artist_id, "album_ids": album_ids, "gone": _gone()})

    # Whether ListenBrainz ranked anything here — read before the raw
    # metric columns are dropped below; feeds the credit line.
    album_pop_used = any(int(r.get("popularity") or 0) > 0 for r in rows)

    _format_album_tiles(rows, sort)

    # Collapse multi-edition release groups to one tile (the primary edition),
    # tagged with edition_count + group_id so the UI routes a group through the
    # release-group screen and a single album straight to the album.
    artist["albums"] = collapse_to_groups(rows, artist_id=str(artist_id))
    artist["albums_sort"] = sort

    # Composed (CREDITS-1-DESIGN §3.3): the owned albums this artist wrote a
    # held track of and performs on nowhere — a singer-songwriter's own
    # records are his Albums already, and no album stands on both shelves.
    # Heading one is no exclusion: Albums is built from performing credits,
    # so a classical album whose ALBUMARTIST is its composer would stand on
    # neither. A credit has no namesake (no MBID), so the shelf is the
    # dominant's.
    composed = [] if split and not is_dominant else db_query(f"""
        WITH comp AS (
            SELECT DISTINCT av.album_id
              FROM track_credits tc
              JOIN owned_files f ON f.track_id = tc.track_id
              JOIN album_variants av ON av.id = f.album_variant_id
             WHERE tc.artist_id = %(id)s::uuid AND tc.role = 'composer'
            EXCEPT
            SELECT av.album_id
              FROM track_artists ta
              JOIN owned_files f ON f.track_id = ta.track_id
              JOIN album_variants av ON av.id = f.album_variant_id
             WHERE ta.artist_id = %(id)s::uuid),
        held AS (
            SELECT DISTINCT av.album_id, f.track_id
              FROM comp JOIN album_variants av ON av.album_id = comp.album_id
              JOIN owned_files f ON f.album_variant_id = av.id),
        listened AS (
            SELECT held.album_id, SUM(lh.duration_listened)::bigint AS seconds
              FROM held JOIN listening_history lh ON lh.track_id = held.track_id
             GROUP BY held.album_id),
        pop AS (
            SELECT held.album_id, SUM(lr.listen_count)::bigint AS listens
              FROM held JOIN track_mbids tm ON tm.track_id = held.track_id
              JOIN lb_recording lr ON lr.recording_mbid = tm.recording_mbid
             GROUP BY held.album_id)
        SELECT al.id::text AS id,
               al.title,
               al.musicbrainz_id::text AS musicbrainz_id,
               al.release_year AS year,
               al.created_at AS added_at,
               CASE WHEN EXISTS (SELECT 1 FROM album_variants v
                                  WHERE v.album_id = al.id AND v.location = 'local')
                    THEN 'local' ELSE 'hqplayer' END AS location,
               CASE WHEN NOT EXISTS (SELECT 1 FROM media_files mfc
                                     JOIN album_variants avc ON avc.id = mfc.album_variant_id
                                     WHERE avc.album_id = al.id AND mfc.cover_id IS NOT NULL)
                    THEN al.cover_url END AS cover_url,
               (SELECT mf.cover_id::text FROM media_files mf
                  JOIN album_variants av ON av.id = mf.album_variant_id
                 WHERE av.album_id = al.id AND mf.cover_id IS NOT NULL LIMIT 1) AS cover_id,
               (SELECT mf2.id FROM media_files mf2
                  JOIN album_variants av2 ON av2.id = mf2.album_variant_id
                 WHERE av2.album_id = al.id
                 ORDER BY mf2.disc_number, mf2.track_number LIMIT 1) AS media_file_id,
               COALESCE(listened.seconds, 0) AS time_listened_seconds,
               COALESCE(pop.listens, 0) AS popularity,
               -- his album none of whose files opens here now: the tile's mark (B-152)
               {album_away('al.id')} AS not_here,
               {loose_artist('al')} AS loose_artist_id
          FROM comp
          JOIN albums al ON al.id = comp.album_id
          LEFT JOIN listened ON listened.album_id = al.id
          LEFT JOIN pop ON pop.album_id = al.id
         ORDER BY al.loose, {sort_expr}
    """, {"id": artist_id, "gone": _gone()})
    _format_album_tiles(composed, sort)
    artist["composed"] = collapse_to_groups(composed)

    # Popular tracks — hybrid rank:
    #   1. Tracks ListenBrainz knows come first, ordered by their
    #      listen count (a track binds to every recording of the song,
    #      so the recordings' counts sum). This is the "general /
    #      cultural" rank — what the world considers the artist's hits,
    #      useful when the user hasn't streamed this artist yet. Lower
    #      bounds by construction (sums over LB users' top-1000 lists):
    #      a rank, never a figure to quote.
    #   2. Tracks with no ListenBrainz data but local plays > 0 fall
    #      back after, ordered by personal play_count. Keeps the block
    #      useful for niche library-only material the user has
    #      actually listened to.
    #   3. Tracks with neither signal are dropped — a tile under a
    #      "Popular" header that is actually random would lie about
    #      the data. If the filter empties the list, the section
    #      hides entirely (see renderArtist on the frontend).
    #
    # Two arms: OWNED tracks (one row per track id, its best rip) and
    # NOT-OWNED ones off the phantom tracklists — an artist
    # page on a node that holds only the discography and its ListenBrainz
    # counts still names the hits, and they stream like any phantom row
    # (media_file_id NULL, the album as play context). Tier ordering and
    # the 5-row cap happen entirely in SQL.
    from scanner import gone_prefixes
    hqp_id = active_hqp_endpoint()
    artist["popular_tracks"] = db_query(f"""
        WITH track_pop AS (
            -- his tracks alone (B-410), the only ones the arms below join
            SELECT tm.track_id, SUM(lr.listen_count) AS listens
            FROM track_mbids tm
            JOIN lb_recording lr ON lr.recording_mbid = tm.recording_mbid
            WHERE tm.track_id IN (SELECT ta.track_id FROM track_artists ta
                                   WHERE ta.artist_id = %(id)s::uuid)
            GROUP BY tm.track_id
        ),
        owned AS (
            -- the copy the ACTIVE output opens natively first (params
            -- hqp_id): a local rip plays by its file, a copy
            -- held at the HQPlayer by track uuid (`location`)
            SELECT DISTINCT ON (t.id)
                   t.id::text AS track_id,
                   CASE WHEN f.location = 'local' THEN f.id END AS media_file_id,
                   f.location::text AS location,
                   t.title,
                   al.title AS album,
                   al.id::text AS album_id,
                   f.duration_seconds AS duration,
                   COALESCE(lps.play_count, 0)::int AS local_plays,
                   COALESCE(tp.listens, 0)::bigint AS lb_listens
            FROM tracks t
            JOIN track_artists ta ON ta.track_id = t.id
            JOIN LATERAL (
                SELECT f.id, f.location, f.album_variant_id, f.duration_seconds
                FROM (
                    SELECT mf.id, av.location, av.hqp_endpoint_id, {HERE} AS here,
                           mf.album_variant_id, mf.duration_seconds,
                           mf.is_lossless, mf.sample_rate, mf.bit_depth
                    FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                    WHERE mf.track_id = t.id
                    UNION ALL
                    SELECT hf.id, av.location, av.hqp_endpoint_id, true,
                           hf.album_variant_id, hf.duration_seconds,
                           hf.is_lossless, hf.sample_rate, hf.bit_depth
                    FROM hqp_library_files hf JOIN album_variants av ON av.id = hf.album_variant_id
                    WHERE hf.track_id = t.id
                ) f
                ORDER BY {owned_rank('f')}, {best_rip_order('f')}
                LIMIT 1) f ON true
            JOIN album_variants av ON av.id = f.album_variant_id
            JOIN albums al ON al.id = av.album_id
            LEFT JOIN local_play_stats lps ON lps.track_id = t.id
            LEFT JOIN track_pop tp ON tp.track_id = t.id
            WHERE ta.artist_id = %(id)s::uuid
            {album_filter_av}
            ORDER BY t.id
        ),
        phantom AS (
            SELECT DISTINCT ON (t.id)
                   t.id::text AS track_id,
                   NULL::int AS media_file_id,
                   NULL::text AS location,
                   t.title,
                   al.title AS album,
                   al.id::text AS album_id,
                   (at.length_ms / 1000)::int AS duration,
                   COALESCE(lps.play_count, 0)::int AS local_plays,
                   COALESCE(tp.listens, 0)::bigint AS lb_listens
            FROM album_tracks at
            JOIN tracks t ON t.id = at.track_id
            JOIN albums al ON al.id = at.album_id
            JOIN track_artists ta ON ta.track_id = t.id
            LEFT JOIN local_play_stats lps ON lps.track_id = t.id
            LEFT JOIN track_pop tp ON tp.track_id = t.id
            WHERE %(phantoms)s AND ta.artist_id = %(id)s::uuid
              AND NOT EXISTS (SELECT 1 FROM owned_files mf WHERE mf.track_id = t.id)
            {album_filter_at}
            ORDER BY t.id, COALESCE(tp.listens, 0) DESC,
                           COALESCE(lps.play_count, 0) DESC
        ),
        candidates AS (
            SELECT * FROM owned UNION ALL SELECT * FROM phantom
        )
        SELECT track_id, media_file_id, location, title, album, album_id, duration,
               lb_listens > 0 AS from_listenbrainz
        FROM candidates
        WHERE lb_listens > 0 OR local_plays > 0
        ORDER BY
            CASE WHEN lb_listens > 0 THEN 0 ELSE 1 END,
            lb_listens DESC,
            local_plays DESC,
            title
        LIMIT 5
    """, {"id": artist_id, "album_ids": album_ids, "hqp_id": hqp_id, "gone": gone_prefixes(),
          "phantoms": beyond["popular_tracks"]})
    # The credit line names ListenBrainz only where its numbers actually
    # ranked something on this page (the Popularity sort counts too).
    artist["listenbrainz_used"] = (
        any(t.pop("from_listenbrainz", False) for t in artist["popular_tracks"])
        or album_pop_used)

    # Ours first (artist_kin, ARTIST-KIN-1): the stated links, then the
    # ranked neighbours, the owned ones ahead of those not in the library.
    # Last.fm's list fills only a page ours has no ranked row for — the kin
    # arm's rule (artist_kin.KIN_SQL) — and is never mixed into a ranking of
    # ours. A name several owned namesakes share has a profile mixed of
    # them all: its pages show none of ours, and Last.fm's name-based list
    # only on the namesake it describes (artists.lastfm_mbid) — the others
    # get no similar block rather than a misattributed one.
    ours = [] if split or various else db_query(_KIN_TILES_SQL, {"id": artist_id, "top": PAGE_LIBRARY_TILES,
                                                       "links": PAGE_LINK_TILES,
                                                       "phantoms": beyond["similar_artists"]})
    ranked = any([t.pop("position") is not None for t in ours])
    if not ranked:
        # the two groups are the ranking's; a page with links alone, and
        # Last.fm's list after them in its own order, has no such divide
        for t in ours:
            t["group"] = None
    lastfm_similar = ([] if ranked or various or (split and not is_external)
                      else db_query(_LASTFM_TILES_SQL, {"id": artist_id,
                                                        "phantoms": beyond["similar_artists"]}))
    named = {t["id"] for t in ours}
    artist["similar_artists"] = ours + [t for t in lastfm_similar if t["id"] not in named]
    # A not-owned artist's first list is computed when its page is first
    # opened (artist_kin.ask_page); the page shows without it meanwhile
    import artist_kin
    artist["kin_pending"] = (not split and not various and not page_owned
                             and artist_kin.ask_page(artist_id))

    # New albums the user doesn't own — phantom albums derived from the
    # MB-dump discography (canonized artists only), in the same order the
    # user picked for the owned shelf (recently-added falls back to release
    # year: a phantom album was never "added"). `stale` lets the screen fire
    # a fetch-on-view refresh (once a day) after rendering what's cached.
    # The place's switch keeping his own artist's page to his library: no
    # shelf, so no fetch and no note on a card that is not drawn.
    shelved = beyond["missing_albums"]
    if not shelved:
        artist["new_albums"] = []
    elif split:
        artist["new_albums"] = fetch_new_albums(
            artist_id, mbid=selected_mbid, include_unattributed=is_dominant, sort=sort)
    else:
        artist["new_albums"] = fetch_new_albums(artist_id, sort=sort)
    artist["new_albums_sort"] = phantom_sort(sort)
    _format_album_tiles(artist["new_albums"], artist["new_albums_sort"])
    artist["new_albums_stale"] = shelved and not various and _is_discography_stale(last_album_sync)
    # The shelf still to come, and what for: the card says so instead of
    # looking broken.
    artist["discography_pending"] = _shelf_waits(artist_id, artist["name"]) if shelved and not various else None

    # Namesake split metadata for the screen: the selected namesake's caption +
    # flags (dominant landing? wears the artist's photo?), plus the
    # OTHER owned namesakes for the "another artist with this name" pointer.
    artist["is_namesake_split"] = split
    if split:
        artist["namesake"] = {
            "mbid": selected_mbid,
            "about": selected["about"],
            "name": selected["mb_name"],
            "is_dominant": is_dominant,
            "wears_photo": wears_photo,
        }
        artist["other_namesakes"] = [
            {"mbid": n["mbid"], "about": n["about"], "name": n["mb_name"],
             "owned_albums": n["owned_albums"], "cover_id": n["cover_id"],
             "is_dominant": n["mbid"] == namesakes[0]["mbid"]}
            for n in namesakes if n["mbid"] != selected_mbid
        ]
    else:
        artist["namesake"] = None
        artist["other_namesakes"] = []
    # The photo's credit and controls stand where the photo shows
    if not split or wears_photo:
        with get_db_context() as db:
            artist["photo"] = artist_photo.described(db, artist["id"])
    else:
        artist["photo"] = None

    return artist


def _shelf_waits(artist_id: str, name: str) -> Optional[str]:
    """What the artist's missing albums wait for (discography.shelf_waits_for).
    An artist on no owned track — he composes, or an album's credit names
    him — engages nothing, so no slice of his name is ever asked for: he waits
    for none, and his card promises nothing it will not get."""
    waits = shelf_waits_for(artist_id, name)
    if waits == "network" and db_query_one(
            f"SELECT {ARTIST_UNPERFORMED} AS x FROM artists a WHERE a.id = %(id)s::uuid",
            {"id": artist_id})["x"]:
        return None
    return waits


@router.post("/{artist_id}/sync-discography")
def sync_discography(artist_id: str,
                     sort: str = Query(default="release_year")) -> dict:
    """Fetch-on-view refresh of an artist's new-album discovery.

    Gated to once a day per artist (`last_album_sync`): if fresh, returns
    the cached phantom albums as-is. Otherwise runs the MB-dump reconcile
    inline — pure local-DB work, a few indexed joins — and returns the
    refreshed list for an in-place shelf update on the client (no full
    re-render). Non-canonized artists reconcile to an empty shelf and stay
    unstamped, so the first view after canonization syncs immediately.
    His own artist's page while the place's switch keeps it to his library
    has no shelf (get_artist): a page drawn before the switch moved is
    answered an empty one, and nothing is fetched."""
    row = db_query_one(f"""
        SELECT a.name, a.last_album_sync, {ARTIST_OWNED} AS owned
        FROM artists a
        WHERE a.id = %(id)s::uuid
    """, {"id": artist_id})
    if not row:
        raise HTTPException(status_code=404, detail="artist not found")

    if sort not in _ALBUM_SORTS:
        sort = "release_year"
    shelf_sort = phantom_sort(sort)
    from routers.settings import phantoms_shown
    if row["owned"] and not phantoms_shown("missing_albums"):
        return {"new_albums": [], "new_albums_sort": shelf_sort, "synced": False,
                "discography_pending": None}

    def _shelf() -> list:
        return _format_album_tiles(fetch_new_albums(artist_id, sort=sort), shelf_sort)

    if not _is_discography_stale(row["last_album_sync"]):
        return {"new_albums": _shelf(), "new_albums_sort": shelf_sort, "synced": False,
                "discography_pending": _shelf_waits(artist_id, row["name"])}

    # The person opened the page: their own act, asked first.
    result = sync_artist_discography(artist_id, row["name"], priority=mb_answers.PRIORITY_PERSON)
    if result.get("new"):
        # New phantom albums are new gaps — ask the launcher's P2P sync now
        # rather than at the interval (no listener on a Docker node: harmless).
        db_execute("NOTIFY sautium_sync_request")
    return {
        "new_albums": _shelf(),
        "new_albums_sort": shelf_sort,
        "synced": result.get("status") == "success",
        "status": result.get("status"),
        "discography_pending": _shelf_waits(artist_id, row["name"]),
    }
