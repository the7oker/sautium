"""
Home screen endpoints.

Each Home section is its own endpoint so the frontend can render
on-readiness instead of waiting for the slowest block to load, and so
"New in my collection" can paginate independently via infinite scroll.

Favourite artists rank by listening time (not play count) — a single
90-minute ambient track should outweigh ten 5-minute pop plays — with
every listen fading over months, because a taste changes over a lifetime.
Artists of the curated seed picks (seed_picks) trail the listened ones
so a fresh install is never an empty shelf.

Recommendations are CLAP-similarity-driven from recent listening
(see _rank_recommendations for the full pipeline), folding to owned AND
phantom albums — a node can live entirely on streamed phantoms. The
ranking is rebuilt when the listening history changes, not per visit
(see _Ranking). Cold start (no listened track with CLAP analysis to seed
from) leads with the seed-pick rotation, then the newest in the collection.

Each shelf has the owner's switch for music beyond his library
(routers.settings.phantoms_shown, PHANTOM-PLACES-1): off, the shelf is his
own albums or artists alone, cut before its limit so it fills from his
library.
"""

import logging
import threading
import time
from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from db_pool import Listener, db_query, db_query_one, db_query_with_ef_search
from playback import substitute
from playback.queue import gone_prefixes
from sql_queries import ARTIST_LATIN, album_away, loose_artist, not_here_why, track_files

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/home", tags=["home"])


# ─── Recommendation tuning ────────────────────────────────────────────────
# Recency decay τ: weight(t) = exp(-hours_before_the_newest_listen / τ).
# 168h → the newest listen's day=1.0, a week before it 0.37, two weeks 0.14.
# Matches "session every week or two" listening rhythm; raise to 336 for
# slower drift, lower to 72 to make recommendations track the latest mood
# more aggressively.
RECENCY_TAU_HOURS = 168
# Hard cap on the listening_history events that may seed the shelf, counted
# back from the newest listen. A play four months before it has a tiny
# exp-weight anyway, but the cap keeps the seed-pool query bounded and skips
# cold-cache reads.
SEED_WINDOW_DAYS = 60
# Seed selection: top release groups by recency-weighted listening — one
# slot per record (see the query), each standing in the kNN as its heaviest
# embedded track — then a diversity prune: a seed is dropped when it sits
# within SEED_DIVERSITY_CEIL cosine of a heavier one, which is also how one
# work under two release groups (a coupling, a compilation) folds to one
# taste. What survives (~5-8 seeds) spans the week's distinct records.
# No centroid: averaging the seeds (means of means) drifts into the manifold
# centre and recommends the grey middle of the library; each taste gets its
# own kNN instead and albums merge across tastes.
SEED_CANDIDATES = 16
SEED_KEPT = 8
SEED_DIVERSITY_CEIL = 0.95
# Per-seed HNSW pull. 8 seeds x 150 ~ 1200 hit rows before album folding.
KNN_PER_SEED = 150
# Session-local hnsw.ef_search override for the kNN LATERALs (pgvector's
# default 40 is "single nearest match" tuning); iterative_scan keeps the
# graph walk going when the self-exclusion filter eats into the first wave.
HNSW_EF_SEARCH = 500
# Tier 1 ("forgotten") threshold: albums whose last play came longer than
# this before the newest listen — eligible to resurface once tier 0 (never
# played) is exhausted.
FORGOTTEN_THRESHOLD_DAYS = 90
# Seed-pick rotation quotas per curation tier (list A bridge gems / list B
# palette / honourable mentions / rotation pool) out of the 20-slot shelf:
# the shelf leads with the bridges yet every tier surfaces daily. Once a
# tier's unplayed pool runs dry the overflow refills from the rest; a
# played pick leaves the rotation for good and competes only organically.
SEED_TIER_QUOTAS = {1: 12, 2: 5, 3: 2, 4: 1}
# The stored ranking's depth: the endpoint's limit ceiling.
RANKING_DEPTH = 50


# ─── Favourite artists tuning ─────────────────────────────────────────────
# The recommendation seeds' recency weight on a slower clock. The seeds
# follow the week's mood; a favourite is who the listener has loved this
# season, so τ = 90 days: last month weighs 0.72, a season ago 0.37, a year
# ago 0.02. A taste the listener has moved on from leaves the shelf within
# about a year, and fifteen years of imported scrobbles no longer pin it to
# the listener of 2010.
FAVOURITE_TAU_DAYS = 90
# Past ~8 τ a listen weighs under 0.03 % of the newest one: like
# SEED_WINDOW_DAYS, the window only bounds the scan.
FAVOURITE_WINDOW_DAYS = 730


# Subqueries shared by the album shelves to fetch the album-tile-row
# contract: {is_owned, artist, cover_url, cover_id, media_file_id, not_here,
# loose_artist_id}. `loose_artist_id`: the artist whose loose tracks the
# album is (sql_queries.loose_artist), whose photo the tile wears.
# A phantom album has no files, so the artist falls back to the album credit
# and its art is the CAA cover_url (the frontend's coverUrl() prefers it).
# `is_owned`: a file of it is the owner's (owned_files: here or in an
# HQPlayer's library) — false draws the tile dimmed as a phantom (B-416).
# `not_here`: why none of the owner's files of the album opens here now —
# 'disk' | 'away', the album payload's own definition (sql_queries.
# album_away; param `gone`) — NULL while one does, and for an album not
# owned: such an album stays on its shelf, marked.
_ALBUM_TILE_SUBQUERIES = f"""
    EXISTS (SELECT 1 FROM album_variants avo
              JOIN owned_files fo ON fo.album_variant_id = avo.id
             WHERE avo.album_id = al.id) AS is_owned,
    {album_away('al.id')} AS not_here,
    COALESCE(
        (SELECT a.name
         FROM artists a
         JOIN track_artists ta ON ta.artist_id = a.id AND ta.role = 'primary'
         JOIN tracks t ON t.id = ta.track_id
         JOIN owned_files mf2 ON mf2.track_id = t.id
         JOIN album_variants av2 ON av2.id = mf2.album_variant_id
         WHERE av2.album_id = al.id
         GROUP BY a.id, a.name
         ORDER BY COUNT(*) DESC
         LIMIT 1),
        (SELECT a.name
         FROM artists a
         JOIN album_artists aa ON aa.artist_id = a.id AND aa.role = 'primary'
         WHERE aa.album_id = al.id
         ORDER BY a.name
         LIMIT 1)
    ) AS artist,
    al.cover_url,
    (SELECT mf3.cover_id::text
     FROM media_files mf3
     JOIN album_variants av3 ON av3.id = mf3.album_variant_id
     WHERE av3.album_id = al.id AND mf3.cover_id IS NOT NULL
     LIMIT 1) AS cover_id,
    (SELECT mf4.id
     FROM media_files mf4
     JOIN album_variants av4 ON av4.id = mf4.album_variant_id
     WHERE av4.album_id = al.id
     ORDER BY mf4.disc_number, mf4.track_number
     LIMIT 1) AS media_file_id,
    {loose_artist('al')} AS loose_artist_id
"""


@router.get("/empty")
def why_empty() -> dict[str, Any]:
    """What an empty Home says of itself.

    `own`, the owner's music: "here" (New in my collection would show some),
    "reading" (a scan runs, or one waits in the queue: the start's, or that of
    a folder just added), "none" (no folder), "unread" (a folder no scan has
    read, and none will by itself), "nothing" (read, no music in it).
    `curated`, the curated albums: seed_import.standing, and None too where
    neither shelf shows music beyond the library.

    Each asks whether its work is under way before it asks what it brought:
    the other way round, work that ended between the two would read as
    finished with nothing."""
    import library_root
    import main
    import seed_import
    from routers.settings import _read, folder_coming, phantom_places, phantoms_shown
    given = library_root.given()
    reading = folder_coming.locked() or main._scan_pending is not None or main._scan_state["running"]
    places = phantom_places()
    beyond = any(phantoms_shown(p, places) for p in ("favourite_artists", "recommendations"))
    return {
        "own": ("here" if db_query_one("SELECT 1 FROM album_variants LIMIT 1")
                else "none" if not given
                else "reading" if reading
                else "nothing" if _read("library.last_scan_at") else "unread"),
        "curated": seed_import.standing() if beyond else None,
    }


@router.get("/favourite-artists")
def get_favourite_artists(
    limit: int = Query(100, ge=1, le=200),
) -> dict[str, list[dict[str, Any]]]:
    """Primary artists by recency-weighted listening time, then the
    seed-pick artists not heard in the window at the tail — the owned ones
    alone while the place's switch keeps it to the library."""
    from routers.settings import phantoms_shown

    # A completed listen weighs its duration × exp(-age / FAVOURITE_TAU_DAYS)
    # and counts only for the primary artist of its track — a featured row
    # in track_artists would otherwise hoist a guest into Favourites (a
    # composer is no track_artists row at all: track_credits), but
    # the artist page lists albums only where they are primary, so the tile
    # would lead to an empty detail screen. The co-primary artists of a duet
    # share every weight; the id orders their tie stably.
    #
    # Age runs from the newest completed listen, not NOW(): an exponential
    # orders the same from any anchor (moving it multiplies every weight by
    # one factor), so the anchor only places the window — and a history that
    # went quiet, an imported Last.fm account nobody scrobbles to any more,
    # keeps its last era instead of leaving only the seed picks. The anchor
    # is read first and handed in as a value: behind a subquery the planner
    # cannot see it, prices the window at a third of all history and hashes
    # the whole of track_artists instead of probing it (211 → 50 ms).
    #
    # Bucket 1 is the curated seed layer's artists with no listen in the
    # window, ordered by curation tier/rank. One completed listen promotes an
    # artist into bucket 0 naturally (listening_history keys on track_id, so
    # streamed phantom plays count); past the limit on a mature node the tail
    # falls off by ranking, which is the designed behavior, not hiding.
    #
    # The names and is_owned (the phantom tile styling) are read after the
    # cut: in the select list of the ranking query the planner hashes the
    # ownership of every artist in the catalogue instead of probing the
    # emitted ones. The place's switch off keeps the shelf to the artists
    # is_owned calls his, before the cut so his own fill it: a literal
    # `true` folds the gate away.
    newest = db_query_one(
        "SELECT MAX(started_at) AS at FROM listening_history WHERE completed")["at"]
    artists = db_query(f"""
        WITH played AS (
            SELECT lh.track_id,
                   SUM(lh.duration_listened *
                       EXP(-EXTRACT(EPOCH FROM (%(newest)s::timestamptz - lh.started_at))
                           / %(tau_sec)s)) AS weight
            FROM listening_history lh
            WHERE lh.started_at >= %(newest)s::timestamptz - INTERVAL '{FAVOURITE_WINDOW_DAYS} days'
              AND lh.completed AND lh.duration_listened > 0
            GROUP BY lh.track_id
        ),
        listened AS (
            SELECT ta.artist_id AS id, SUM(p.weight) AS weight
            FROM played p
            JOIN track_artists ta ON ta.track_id = p.track_id AND ta.role = 'primary'
            GROUP BY ta.artist_id
        ),
        seed_tail AS (
            SELECT DISTINCT ON (aa.artist_id) aa.artist_id AS id, sp.tier, sp.rank
            FROM seed_picks sp
            JOIN album_artists aa ON aa.album_id = sp.album_id AND aa.role = 'primary'
            WHERE NOT EXISTS (SELECT 1 FROM listened l WHERE l.id = aa.artist_id)
            ORDER BY aa.artist_id, sp.tier, sp.rank
        ),
        shelf AS (
            SELECT u.id,
                   ROW_NUMBER() OVER (ORDER BY u.bucket, u.weight DESC,
                                               u.tier, u.rank, u.id) AS pos
            FROM (
                SELECT id, weight, 0 AS bucket, 0 AS tier, 0 AS rank
                FROM listened
                UNION ALL
                SELECT id, 0, 1, tier, rank
                FROM seed_tail
            ) u
            WHERE %(phantoms)s OR EXISTS (SELECT 1 FROM track_artists ta
                                          JOIN owned_files mf ON mf.track_id = ta.track_id
                                          WHERE ta.artist_id = u.id)
            ORDER BY pos
            LIMIT %(limit)s
        )
        SELECT s.id::text AS id, a.name, {ARTIST_LATIN} AS latin,
               EXISTS (SELECT 1 FROM track_artists ta
                       JOIN owned_files mf ON mf.track_id = ta.track_id
                       WHERE ta.artist_id = s.id) AS is_owned
        FROM shelf s
        JOIN artists a ON a.id = s.id
        ORDER BY s.pos
    """, {"newest": newest, "tau_sec": FAVOURITE_TAU_DAYS * 86400, "limit": limit,
          "phantoms": phantoms_shown("favourite_artists")})

    return {"artists": artists}


# An album is as new as its newest copy: among its copies here, else among
# those in an HQPlayer's library (a copy of an album on disk is not news to
# the collection), the one that entered last — entered_at, the start of the
# scan round or sync that made it — and within one round the one whose files
# came onto the disk last (arrived_at; the round's start where it has none).
# Correlated against an `album_variants` row aliased av: true for that copy
# alone. Ordered by NEWEST_ORDER, which is idx_album_variants_entered_desc's
# own key, so a page reads a page of the index.
NEWEST_COPY = """NOT EXISTS (
            SELECT 1 FROM album_variants o
             WHERE o.album_id = av.album_id AND o.id <> av.id
               AND ((o.location = 'local'), o.entered_at, COALESCE(o.arrived_at, o.entered_at), o.id)
                 > ((av.location = 'local'), av.entered_at, COALESCE(av.arrived_at, av.entered_at), av.id))"""
NEWEST_ORDER = "av.entered_at DESC, COALESCE(av.arrived_at, av.entered_at) DESC, av.album_id DESC"


@router.get("/new-in-library")
def get_new_in_library(
    limit: int = Query(20, ge=1, le=50),
    before: str | None = None,
    before_arrived: str | None = None,
    before_id: str | None = None,
) -> dict[str, Any]:
    """Albums by when they entered the library, newest first, cursor-paginated
    (NEWEST_COPY): what was scanned later is newer, whatever its files say of
    themselves; the files' birth time orders the copies one scan made. Until
    2026-11-24 the birth time alone ordered the shelf, and a stick whose file
    system keeps the day it was filled sorted two days before one scanned
    sixteen minutes earlier."""

    cursor = (before, before_arrived, before_id)
    if any(v is None for v in cursor) and any(v is not None for v in cursor):
        raise HTTPException(
            status_code=400,
            detail="before, before_arrived and before_id must be provided together",
        )

    cursor_ts: list[datetime | None] = [None, None]
    for i, (name, value) in enumerate((("before", before), ("before_arrived", before_arrived))):
        if value is not None:
            try:
                cursor_ts[i] = datetime.fromisoformat(value)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=f"invalid {name} timestamp: {exc}"
                )

    # The cursor is the last row's whole key (entered, arrived, album_id), so
    # the many copies one round made — one entered instant, and one arrival
    # where the file system keeps no birth time — page without a duplicate
    # or a gap.
    rows = db_query(f"""
        WITH album_keys AS (
            SELECT av.album_id,
                   av.entered_at AS entered,
                   COALESCE(av.arrived_at, av.entered_at) AS arrived,
                   -- where the album's files are: a copy that only the
                   -- HQPlayer's library holds wears a badge on its tile
                   av.location::text AS location,
                   -- why none of its files opens here now (NULL: one does).
                   -- Of the album, never of this key copy: the newest copy
                   -- may be out while an older one plays
                   {album_away('av.album_id')} AS not_here
            FROM album_variants av
            WHERE {NEWEST_COPY}
              AND (%(before)s::timestamptz IS NULL
                   OR (av.entered_at, COALESCE(av.arrived_at, av.entered_at), av.album_id)
                      < (%(before)s::timestamptz, %(before_arrived)s::timestamptz, %(before_id)s::uuid))
            ORDER BY {NEWEST_ORDER}
            LIMIT %(limit)s
        )
        SELECT ak.album_id::text AS id,
               al.title,
               al.release_year AS year,
               ak.entered,
               ak.arrived,
               ak.location,
               ak.not_here,
               ak.album_id AS _album_uuid,
               COALESCE(
                (SELECT a.name
                 FROM artists a
                 JOIN track_artists ta ON ta.artist_id = a.id AND ta.role = 'primary'
                 JOIN tracks t ON t.id = ta.track_id
                 JOIN owned_files f2 ON f2.track_id = t.id
                 JOIN album_variants av2 ON av2.id = f2.album_variant_id
                 WHERE av2.album_id = ak.album_id
                 GROUP BY a.id, a.name
                 ORDER BY COUNT(*) DESC
                 LIMIT 1),
                (SELECT a.name
                 FROM artists a
                 JOIN album_artists aa ON aa.artist_id = a.id AND aa.role = 'primary'
                 WHERE aa.album_id = ak.album_id
                 ORDER BY a.name
                 LIMIT 1)) AS artist,
               -- the external cover only where no file here carries one
               (SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM media_files mfc
                                             JOIN album_variants avc ON avc.id = mfc.album_variant_id
                                             WHERE avc.album_id = ak.album_id AND mfc.cover_id IS NOT NULL)
                            THEN al.cover_url END) AS cover_url,
               (SELECT mf3.cover_id::text
                FROM media_files mf3
                JOIN album_variants av3 ON av3.id = mf3.album_variant_id
                WHERE av3.album_id = ak.album_id AND mf3.cover_id IS NOT NULL
                LIMIT 1) AS cover_id,
               (SELECT mf4.id
                FROM media_files mf4
                JOIN album_variants av4 ON av4.id = mf4.album_variant_id
                WHERE av4.album_id = ak.album_id
                ORDER BY mf4.disc_number, mf4.track_number
                LIMIT 1) AS media_file_id,
               {loose_artist('al')} AS loose_artist_id
        FROM album_keys ak
        JOIN albums al ON al.id = ak.album_id
        ORDER BY ak.entered DESC, ak.arrived DESC, ak.album_id DESC
    """, {
        "limit": limit,
        "before": cursor_ts[0],
        "before_arrived": cursor_ts[1],
        "before_id": before_id,
        "gone": gone_prefixes(),
    })

    next_cursor: dict[str, str] | None = None
    if len(rows) == limit:
        last = rows[-1]
        next_cursor = {
            "before": last["entered"].isoformat(),
            "before_arrived": last["arrived"].isoformat(),
            "before_id": str(last["_album_uuid"]),
        }

    albums = [
        {k: v for k, v in row.items() if k not in {"entered", "arrived", "_album_uuid"}}
        for row in rows
    ]

    return {"albums": albums, "next_cursor": next_cursor}


@router.get("/recommendations")
def get_recommendations(
    limit: int = Query(20, ge=1, le=RANKING_DEPTH),
) -> dict[str, list[dict[str, Any]]]:
    """The stored ranking's first `limit` albums, the shortfall filled with
    unplayed seed picks, then random owned albums. A cold start leads with
    the seed-pick rotation, then the newest in the collection.

    The tiles are read now, not stored with the ranking: names and covers
    stay current, and an album that left the catalog since the rebuild
    gives its place to the next one in line. While the place's switch keeps
    it to the library, every step is his own albums alone."""
    from routers.settings import phantoms_shown
    phantoms = phantoms_shown("recommendations")
    ranking = _ranking.album_ids(phantoms)
    if ranking is None:
        albums = _seed_fill(limit, exclude=set(), phantoms=phantoms)
        if len(albums) < limit:
            albums.extend(_cold_start_albums(
                limit - len(albums), exclude={a["id"] for a in albums}))
        return {"albums": albums}

    albums = db_query(f"""
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               {_ALBUM_TILE_SUBQUERIES}
        FROM unnest(%(ranking)s::uuid[]) WITH ORDINALITY AS r(album_id, pos)
        JOIN albums al ON al.id = r.album_id
        ORDER BY r.pos
        LIMIT %(limit)s
    """, {"ranking": ranking, "limit": limit, "gone": gone_prefixes()})

    if len(albums) < limit:
        existing = {a["id"] for a in albums}
        albums.extend(_seed_fill(limit - len(albums), exclude=existing, phantoms=phantoms))
    if len(albums) < limit:
        existing = {a["id"] for a in albums}
        albums.extend(_random_fill(limit - len(albums), exclude=existing))

    return {"albums": albums}


class _Ranking:
    """The organic Recommendations ranking — album ids best first, or None on
    a cold start — rebuilt when the listening history changes and read by
    every Home visit.

    Every clock of the ranking runs from the newest listen, so nothing but
    listening_history moves it, and that table's statement trigger NOTIFYs
    sautium_listens on every write, whoever makes it: the play tracker, the
    scrobble canon, a Last.fm history removal, a life-data merge run from the
    CLI. Computed per visit, Home ran eight HNSW walks each time it opened,
    and the first visit after a background pass paid their cold index reads
    (~1 s on the master). One build runs at a time; a visit that comes before
    the first one builds it itself.

    It is built under the place's switch (`phantoms`: whether it folds to
    albums he does not own), and kept with the value it was built under: a
    visit under the other value builds it first, as a first visit does, and
    the switch's move (PLACE_CHANNEL) starts that build without one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (the switch's value it was built under, its album ids), one
        # assignment so a visit reads the pair a build left whole
        self._said: tuple[bool, list[str] | None] | None = None

    def rebuild(self) -> None:
        from routers.settings import phantoms_shown
        with self._lock:
            self._build(phantoms_shown("recommendations"))

    def album_ids(self, phantoms: bool) -> list[str] | None:
        said = self._said
        if said is None or said[0] != phantoms:
            with self._lock:
                said = self._said
                if said is None or said[0] != phantoms:    # else: the build this visit waited on
                    said = self._build(phantoms)
        return said[1]

    def _build(self, phantoms: bool) -> tuple[bool, list[str] | None]:
        started = time.monotonic()
        album_ids = _rank_recommendations(phantoms)
        took = time.monotonic() - started
        # Every listen rebuilds it, and a listen is any write of the history
        # (a two-second tone is one): news is the first build, the ranking
        # leaving or reaching a cold start, the switch's move, and a build
        # that took over a second
        before = self._said
        news = (before is None or (album_ids is None) != (before[1] is None)
                or before[0] != phantoms or took > 1.0)
        self._said = (phantoms, album_ids)
        logger.log(logging.INFO if news else logging.DEBUG,
                   "Recommendations ranking rebuilt in %.0f ms (%s): %s", took * 1000,
                   "with music beyond the library" if phantoms else "the library alone",
                   "cold start" if album_ids is None else f"{len(album_ids)} albums")
        return self._said


_ranking = _Ranking()


def _listens_written(_notifies) -> None:
    """Every completed listen writes the history, so a listen through
    HQPlayer here would rebuild the ranking (pgvector walks, ~2 s on the
    master) while the next track plays: the listener's thread waits for the
    stop instead, and the listens that came meanwhile are one rebuild
    (LISTEN-YIELD-1). A Home visit meanwhile reads the ranking built
    before — or, the place's switch moved (PLACE_CHANNEL), builds the one
    under its new value itself."""
    from desktop.p2p import load_meter
    load_meter.listening.hold(stop=lambda: _stopping.is_set())
    if not _stopping.is_set():
        _ranking.rebuild()


# The owner moved the Recommendations place's switch, or Discover new
# (routers.settings.put_phantom_prefs): the ranking under the new value.
PLACE_CHANNEL = "sautium_recommendations_place"

# Rebuilds the ranking on sautium_listens, on the place's switch and on every
# (re)connect. A burst — the scrobble canon places thousands of listens —
# folds into few rebuilds.
_listener = Listener("recommendations-listener", ("sautium_listens", PLACE_CHANNEL),
                     on_notify=_listens_written, on_connect=_ranking.rebuild)


def start_recommendations_listener() -> None:
    _stopping.clear()
    _listener.start()


_stopping = threading.Event()


def stop_recommendations_listener() -> None:
    from desktop.p2p import load_meter
    _stopping.set()
    load_meter.listening.interrupt()        # a rebuild waiting for the music ends
    _listener.stop()


def _rank_recommendations(phantoms: bool) -> list[str] | None:
    """
    CLAP multi-seed ranking from recent listening — one SQL pass; None on a
    cold start (no completed listen of an embedded track in the window).

    Pipeline (all in the query, no Python vector math):
      1. Seed candidates: completed listens within SEED_WINDOW_DAYS of the
         newest one, weight = duration x exp(-hours_before_it /
         RECENCY_TAU_HOURS), summed per RELEASE GROUP — one seed slot per
         record, its heaviest embedded track as the vector.
      2. Diversity prune: drop a seed within SEED_DIVERSITY_CEIL cosine of a
         heavier one — the survivors span the week's distinct tastes.
      3. Per-seed HNSW kNN (parameterized LATERAL) — NO centroid: averaging
         the seeds lands between tastes and recommends neither.
      4. Album fold: score = SUM(seed_weight x sim) / (hits + 3) — an album
         similar to SEVERAL of the week's tastes outranks a one-hit match;
         the +3 is the same Bayesian shrink the search engine's roll-ups use.
         Folds to owned albums (via owned_files) AND phantom albums (via
         album_tracks) — a node can live entirely on streamed phantoms.
         `phantoms` false (the place's switch, or Discover new, off): the kNN
         walks his own tracks alone — the gate inside the scan, which
         hnsw.iterative_scan walks on past (track_similarity's
         _SERVED_RECALL), never a filter after the LIMIT — and the fold
         takes his albums alone.
      5. Two-tier ordering — never-played (tier 0) before forgotten albums
         whose last play came FORGOTTEN_THRESHOLD_DAYS or more before the
         newest listen (tier 1) — then one edition per release group and one
         record per credited artist.

    Every clock above runs from the newest completed listen, not NOW(): the
    exponential ranks the same from any anchor, so an active listener sees
    no difference, while a node whose owner went quiet — or whose imported
    Last.fm history ended long ago — keeps the shelf it had instead of
    falling back to the cold start.
    """
    newest = db_query_one(f"""
        SELECT n.at
        FROM (SELECT MAX(started_at) AS at FROM listening_history
              WHERE completed) n
        WHERE EXISTS (SELECT 1 FROM listening_history lh
                      JOIN embeddings e ON e.track_id = lh.track_id
                      WHERE lh.completed
                        AND lh.started_at >= n.at - INTERVAL '{SEED_WINDOW_DAYS} days')
    """)
    if not newest:
        return None

    rows = db_query_with_ef_search(
        f"""
        WITH played AS (
            SELECT lh.track_id,
                   SUM(
                       lh.duration_listened *
                       EXP(-EXTRACT(EPOCH FROM (%(newest)s - lh.started_at))
                           / %(tau_sec)s)
                   ) AS weight
            FROM listening_history lh
            WHERE lh.started_at >= %(newest)s - INTERVAL '{SEED_WINDOW_DAYS} days'
              AND lh.completed
            GROUP BY lh.track_id
        ),
        -- A taste is a listening EVENT, and for a collector that is the
        -- record: seed slots are allotted per release group, never per
        -- track. Per-track slots let the weight's unit pick the seeds — by
        -- seconds a 22-minute post-rock track outweighs a whole streamed
        -- album of four-minute songs, by plays one album streamed front to
        -- back fills half the slots — and the shelf froze on the week's few
        -- heaviest tracks. Membership is track identity (files ∪ tracklist),
        -- the rule album_state uses; editions fold on the release group
        -- like the shelf's own dedup; a played track on no album at all (a
        -- phantom without a tracklist) is its own group, so every completed
        -- play stays eligible.
        played_groups AS (
            SELECT DISTINCT p.track_id, p.weight,
                   COALESCE(al.musicbrainz_id::text, al.id::text,
                            p.track_id::text) AS rg,
                   EXISTS (SELECT 1 FROM embeddings e
                           WHERE e.track_id = p.track_id) AS embedded
            FROM played p
            LEFT JOIN LATERAL (
                SELECT av.album_id
                FROM owned_files mf
                JOIN album_variants av ON av.id = mf.album_variant_id
                WHERE mf.track_id = p.track_id
                UNION
                SELECT at2.album_id
                FROM album_tracks at2
                WHERE at2.track_id = p.track_id
            ) x ON true
            LEFT JOIN albums al ON al.id = x.album_id
        ),
        raw_seeds AS (
            SELECT rg, SUM(weight) AS weight
            FROM played_groups
            GROUP BY rg
            HAVING bool_or(embedded)
            ORDER BY weight DESC
            LIMIT {SEED_CANDIDATES}
        ),
        -- The group's heaviest embedded track stands for it in the kNN: a
        -- real point on the manifold (no within-record centroid — a mean of
        -- the v2 means drifts to the centre of the space) and the track the
        -- listener dwelt on most. The weight is the whole group's.
        cand_seeds AS (
            SELECT rep.track_id, rep.weight, e.vector,
                   ROW_NUMBER() OVER (ORDER BY rep.weight DESC) AS rk
            FROM (
                SELECT DISTINCT ON (pg.rg) pg.track_id, rs.weight
                FROM raw_seeds rs
                JOIN played_groups pg ON pg.rg = rs.rg AND pg.embedded
                ORDER BY pg.rg, pg.weight DESC
            ) rep
            JOIN embeddings e ON e.track_id = rep.track_id
        ),
        seeds AS (
            -- Diversity prune against every HEAVIER candidate (not only kept
            -- ones): a chain of near-dupes over-prunes slightly, which is fine.
            SELECT cs.track_id, cs.vector,
                   cs.weight / SUM(cs.weight) OVER () AS w
            FROM cand_seeds cs
            WHERE NOT EXISTS (
                SELECT 1 FROM cand_seeds h
                WHERE h.rk < cs.rk
                  AND 1 - (h.vector <=> cs.vector) > {SEED_DIVERSITY_CEIL}
            )
            ORDER BY cs.rk
            LIMIT {SEED_KEPT}
        ),
        hits AS (
            SELECT s.w, nn.track_id, nn.sim
            FROM seeds s
            CROSS JOIN LATERAL (
                SELECT e.track_id, 1 - (e.vector <=> s.vector) AS sim
                FROM embeddings e
                WHERE e.track_id <> s.track_id
                  AND (%(phantoms)s OR EXISTS (SELECT 1 FROM owned_files own
                                               WHERE own.track_id = e.track_id))
                ORDER BY e.vector <=> s.vector
                LIMIT {KNN_PER_SEED}
            ) nn
        ),
        candidate_albums AS (
            -- DISTINCT folds multi-edition variants of one album; the same
            -- track hit from TWO seeds keeps two rows — cross-taste evidence.
            -- Two fold arms: owned albums via owned_files, phantom albums via
            -- album_tracks. Both are indexed joins driven by the ≤1200 hit
            -- rows — the phantom layer's size never enters the cost. UNION
            -- also dedups an owned album that carries a canonized tracklist.
            SELECT DISTINCT av.album_id, h.w, h.track_id, h.sim
            FROM hits h
            JOIN owned_files mf ON mf.track_id = h.track_id
            JOIN album_variants av ON av.id = mf.album_variant_id
            UNION
            SELECT at2.album_id, h.w, h.track_id, h.sim
            FROM hits h
            JOIN album_tracks at2 ON at2.track_id = h.track_id
            WHERE %(phantoms)s
        ),
        -- Tier state derives from the SAME source as the seed
        -- (listening_history, completed plays) so an album that seeds the
        -- shelf also counts as "played" and leaves it. Reading play state
        -- from local_play_stats here would split the source of truth.
        -- Membership is judged by TRACK identity (files ∪ tracklist):
        -- phantom plays land with media_file_id NULL and would otherwise
        -- never mark their album as played. Driven FROM the candidate
        -- albums' member tracks as set joins (~11k rows on the master): the
        -- hits bound that side, while the history grows without bound — an
        -- imported Last.fm account (74k listens over 14.5k tracks) made
        -- mapping every played track to its albums the larger side
        -- (210 → 113 ms). A NULL last_touch is an album never played.
        album_state AS (
            SELECT ct.album_id, MAX(lh.started_at) AS last_touch
            FROM (
                SELECT av.album_id, mf.track_id
                FROM album_variants av
                JOIN owned_files mf ON mf.album_variant_id = av.id
                WHERE av.album_id IN (SELECT album_id FROM candidate_albums)
                UNION
                SELECT at2.album_id, at2.track_id
                FROM album_tracks at2
                WHERE at2.album_id IN (SELECT album_id FROM candidate_albums)
            ) ct
            LEFT JOIN listening_history lh
                   ON lh.track_id = ct.track_id AND lh.completed
            GROUP BY ct.album_id
        ),
        scored AS (
            SELECT ca.album_id,
                   SUM(ca.w * ca.sim) / (COUNT(*) + 3.0) AS score,
                   CASE
                       WHEN als.last_touch IS NULL THEN 0
                       WHEN als.last_touch < %(newest)s - INTERVAL '{FORGOTTEN_THRESHOLD_DAYS} days' THEN 1
                       ELSE 2
                   END AS tier
            FROM candidate_albums ca
            JOIN album_state als ON als.album_id = ca.album_id
            GROUP BY ca.album_id, als.last_touch
        ),
        -- One edition per release group: with phantoms in the fold, a hit
        -- track can sit on several near-identical editions/compilations of
        -- one record.
        editions AS (
            SELECT DISTINCT ON (COALESCE(al2.musicbrainz_id::text, al2.id::text))
                   s.album_id, s.tier, s.score
            FROM scored s
            JOIN albums al2 ON al2.id = s.album_id
            WHERE s.tier <= 1
            ORDER BY COALESCE(al2.musicbrainz_id::text, al2.id::text),
                     s.tier ASC, s.score DESC
        ),
        -- One record per credited artist: a seed pulls a whole discography
        -- of one voice (four Godspeed records, three Kevin Kern) and a
        -- 20-tile shelf would spend itself on it. The key is the album's
        -- primary credit, name-ordered for a stable pick on multi-artist
        -- credits; a credit-less album keys on itself. Both dedups run on
        -- slim rows; the tiles are read per visit (get_recommendations).
        shelf AS (
            SELECT DISTINCT ON (artist_key) album_id, tier, score
            FROM (
                SELECT ed.album_id, ed.tier, ed.score,
                       COALESCE((SELECT aa.artist_id
                                 FROM album_artists aa
                                 JOIN artists a ON a.id = aa.artist_id
                                 WHERE aa.album_id = ed.album_id
                                   AND aa.role = 'primary'
                                 ORDER BY a.name
                                 LIMIT 1), ed.album_id) AS artist_key
                FROM editions ed
            ) keyed
            ORDER BY artist_key, tier ASC, score DESC
        )
        SELECT album_id::text AS id
        FROM shelf
        ORDER BY tier ASC, score DESC
        LIMIT {RANKING_DEPTH}
        """,
        {"newest": newest["at"], "tau_sec": RECENCY_TAU_HOURS * 3600, "phantoms": phantoms},
        ef_search=HNSW_EF_SEARCH,
    )
    return [r["id"] for r in rows]


@router.get("/listening-history")
def get_listening_history(
    limit: int = Query(20, ge=1, le=50),
    before: datetime | None = None,
    before_id: UUID | None = None,
) -> dict[str, Any]:
    """Listening sessions (queue-lifetime snapshots) by their last listening,
    newest first — when each stopped being the live queue: one list is live
    at a time and a listen is only ever of it, so the order of their ends is
    the order of their last listens —, with consecutive replays of one queue
    collapsed into a single card,
    paged by a keyset cursor (B-270): `next_cursor` is `{before, before_id}`,
    the (ended_at, id) of the last card's OLDEST member, or null at the end.
    Sessions arrive at the head, so an offset would shift under the row; the
    cards an import rebuilds (playback.sessions.rebuild_imported_sessions)
    or a life merge brings land at their own time, below a cursor too, and
    a row paged across one may miss or repeat such a card until Home is
    drawn again.

    Completed sessions, and on the first page the session live now when a
    Play from here went on with it (B-503): its card rose to the top, and
    stays there while it plays (its slots are those it had; the queue joins
    them at its archive). A list started now has no slots before its archive
    — it lives in Now Playing / Queue, not here. The card (title, subtitle,
    cover) is denormalised onto the
    session row; the live facts are counted over the slots (a PK-prefix scan
    per card): album_count flags a snapshot that spans several albums, and
    the content key — the ordered track ids — is what makes two sessions
    "the same queue", so a run of consecutive ones collapses into its newest
    card, which carries the run's length as repeat_count. A session whose
    slots are gone (its tracks left the catalog) has nothing to open, so it
    stays off the shelf and splits no run.

    The page is a walk, one session a step from the cursor (an index probe
    on idx_listening_sessions_archived and the session's content key), that
    stops at the first session of the run past the page: every run is
    counted whole however long it is, and none is split at a page edge.
    """
    if (before is None) != (before_id is None):
        raise HTTPException(status_code=400, detail="before and before_id must be provided together")

    rows = db_query(f"""
        WITH RECURSIVE walk(id, ended_at, content_key, run_key, run_no) AS (
            -- where the page starts: past the cursor, or above every session
            -- (a row comparison decided by its first pair never reads the
            -- NULL id) — on the first page at the session live now that
            -- holds slots, a member of the first run, as if it ended last
            (SELECT id, at, content_key, content_key, (content_key IS NOT NULL)::int
             FROM (SELECT ls.id, 'infinity'::timestamptz AS at, k.content_key
                   FROM listening_sessions ls,
                   LATERAL (SELECT md5(string_agg(st.track_id::text, ',' ORDER BY st.position)) AS content_key
                            FROM session_tracks st WHERE st.session_id = ls.id) k
                   WHERE %(before)s::timestamptz IS NULL AND ls.ended_at IS NULL
                     AND k.content_key IS NOT NULL
                   UNION ALL
                   SELECT %(before_id)s::uuid, COALESCE(%(before)s::timestamptz, 'infinity'), NULL::text) start
             ORDER BY content_key IS NULL
             LIMIT 1)
            UNION ALL
            -- run_key is the content of the run the walk is in; a session with
            -- no slots carries it on, so it neither starts nor ends a run
            SELECT nx.id, nx.ended_at, k.content_key, COALESCE(k.content_key, w.run_key),
                   w.run_no + (k.content_key IS NOT NULL
                               AND k.content_key IS DISTINCT FROM w.run_key)::int
            FROM walk w,
            LATERAL (SELECT ls.id, ls.ended_at FROM listening_sessions ls
                     WHERE ls.ended_at IS NOT NULL
                       AND (ls.ended_at, ls.id) < (w.ended_at, w.id)
                     ORDER BY ls.ended_at DESC, ls.id DESC
                     LIMIT 1) nx,
            LATERAL (SELECT md5(string_agg(st.track_id::text, ',' ORDER BY st.position)) AS content_key
                     FROM session_tracks st WHERE st.session_id = nx.id) k
            WHERE w.run_no <= %(limit)s
        ),
        members AS (
            SELECT * FROM walk WHERE content_key IS NOT NULL AND run_no <= %(limit)s
        ),
        cards AS (
            SELECT DISTINCT ON (run_no) run_no, id,
                   count(*) OVER (PARTITION BY run_no) AS repeat_count
            FROM members
            ORDER BY run_no, ended_at DESC, id DESC
        ),
        -- the walk reached a run past the page: the next page starts after
        -- the last card's whole run, at its oldest member
        next_page AS (
            SELECT m.ended_at, m.id FROM members m
            WHERE EXISTS (SELECT 1 FROM walk WHERE run_no > %(limit)s)
            ORDER BY m.ended_at, m.id
            LIMIT 1
        ),
        shown AS (
            SELECT c.run_no, c.repeat_count, ls.*,
                   (SELECT count(DISTINCT st.album_id) FROM session_tracks st
                    WHERE st.session_id = ls.id AND st.album_id IS NOT NULL) AS album_count,
                   (SELECT st.album_id FROM session_tracks st
                    WHERE st.session_id = ls.id AND st.album_id IS NOT NULL
                    ORDER BY st.position LIMIT 1) AS first_album
            FROM cards c JOIN listening_sessions ls ON ls.id = c.id
        )
        SELECT s.id::text AS id,
               s.title,
               s.subtitle,
               s.cover_id::text AS cover_id,
               s.cover_url,
               s.origin,
               s.track_count,
               s.started_at,
               s.album_count,
               s.repeat_count,
               s.source,
               -- a card of one album (not a station's) is that album: its mark
               -- when none of its files opens here now (B-152), and the id the
               -- shelf asks the mark by when what opens changes
               CASE WHEN s.album_count = 1 AND s.origin IS DISTINCT FROM 'radio'
                    THEN s.first_album::text END AS album_id,
               CASE WHEN s.album_count = 1 AND s.origin IS DISTINCT FROM 'radio'
                    THEN {album_away('s.first_album')} END AS not_here,
               np.ended_at AS next_before,
               np.id::text AS next_before_id
        FROM shown s
        LEFT JOIN next_page np ON true
        ORDER BY s.run_no
    """, {"limit": limit, "before": before, "before_id": str(before_id) if before_id else None,
          "gone": gone_prefixes()})

    next_cursor: dict[str, str] | None = None
    if rows and rows[0]["next_before"] is not None:
        next_cursor = {"before": rows[0]["next_before"].isoformat(),
                       "before_id": rows[0]["next_before_id"]}
    sessions = [{k: v for k, v in row.items() if k not in {"next_before", "next_before_id"}}
                for row in rows]
    return {"sessions": sessions, "next_cursor": next_cursor}


@router.get("/listening-history/{session_id}")
def get_listening_session(session_id: str) -> dict[str, Any]:
    """Session header, the artists the snapshot spans, and its ordered slots
    for the session-detail view — of the session live now too, which a Play
    from Listening history went on with (B-503): the slots it had, the
    queue joining them at its archive.

    The context is derived from the CONTENT, not the origin: `artists` is
    every primary artist in the snapshot by share (the screen links each),
    and every slot names the album it was queued from, which is what groups
    the tracklist and links a single-album session to its album. Per-slot
    duration and art prefer that album's listing over any other edition.
    Each slot names its `position` (what a replay's start names) and the
    session its `stop` — where its listen stopped."""

    session = db_query_one("""
        SELECT id::text AS id,
               title,
               subtitle,
               cover_id::text AS cover_id,
               cover_url,
               origin,
               origin_album_id::text AS origin_album_id,
               source,
               track_count,
               started_at,
               ended_at
        FROM listening_sessions
        WHERE id = %(id)s::uuid
    """, {"id": session_id})
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    session["artists"] = db_query("""
        SELECT a.id::text AS id,
               a.name,
               count(*) AS track_count
        FROM session_tracks st
        JOIN track_artists ta ON ta.track_id = st.track_id AND ta.role = 'primary'
        JOIN artists a ON a.id = ta.artist_id
        WHERE st.session_id = %(id)s::uuid
        GROUP BY a.id, a.name
        ORDER BY track_count DESC, min(st.position)
    """, {"id": session_id})

    # `here` / `why`: the album page's rule for each of his tracks — the
    # track's best copy across every copy opens now, or why not (NULL both
    # for a track he never owned); `streams` whether this node streams one
    # that does not meanwhile, as the album payload says.
    session["tracks"] = db_query(f"""
        SELECT st.position,
               st.media_file_id,
               st.track_id::text AS track_id,
               st.album_id::text AS album_id,
               al.title AS album_title,
               al.release_year AS album_year,
               t.title,
               pa.id::text AS artist_id,
               pa.name AS artist,
               COALESCE(
                   mf.duration_seconds,
                   (SELECT atk.length_ms / 1000.0 FROM album_tracks atk
                    WHERE atk.track_id = t.id AND atk.length_ms IS NOT NULL
                    ORDER BY (atk.album_id = st.album_id) DESC NULLS LAST
                    LIMIT 1)
               )::float AS duration_seconds,
               mf.cover_id::text AS cover_id,
               (SELECT al2.cover_url FROM album_tracks atk
                JOIN albums al2 ON al2.id = atk.album_id
                WHERE atk.track_id = t.id AND al2.cover_url IS NOT NULL
                ORDER BY (al2.id = st.album_id) DESC NULLS LAST
                LIMIT 1) AS cover_url,
               NOT EXISTS (SELECT 1 FROM owned_files f
                           WHERE f.track_id = st.track_id) AS is_phantom,
               reach.here,
               reach.why,
               af.key,
               af.mode,
               af.bpm::float AS bpm,
               st.stop_seconds::float AS stop_seconds
        FROM session_tracks st
        JOIN tracks t ON t.id = st.track_id
        LEFT JOIN albums al ON al.id = st.album_id
        LEFT JOIN media_files mf ON mf.id = st.media_file_id
        LEFT JOIN LATERAL (
            SELECT f.here, {not_here_why('f')} AS why
            FROM ({track_files('st.track_id')}) f
            ORDER BY f.here DESC, (f.absent_since IS NOT NULL)
            LIMIT 1
        ) reach ON TRUE
        LEFT JOIN LATERAL (
            SELECT a.id, a.name
            FROM track_artists ta
            JOIN artists a ON a.id = ta.artist_id
            WHERE ta.track_id = t.id AND ta.role = 'primary'
            ORDER BY a.name
            LIMIT 1
        ) pa ON TRUE
        LEFT JOIN audio_features af ON af.track_id = t.id
        WHERE st.session_id = %(id)s::uuid
        ORDER BY st.position
    """, {"id": session_id, "gone": gone_prefixes()})
    session["streams"] = substitute.streams()

    session["total_duration"] = sum(
        t["duration_seconds"] or 0 for t in session["tracks"]
    )
    # Where its listen stopped (B-158): the slot and its second, or None —
    # heard to its end, never played, or archived before the stop was kept
    session["stop"] = next(({"position": t["position"], "seconds": t["stop_seconds"]}
                            for t in session["tracks"] if t["stop_seconds"] is not None), None)
    if session["source"] == "lastfm":
        # A card generated from the owner's Last.fm history credits it (the
        # Last.fm API terms, 2.7) by linking the library it came from.
        from urllib.parse import quote
        import lastfm_auth
        user = lastfm_auth.username()
        session["lastfm_url"] = f"https://www.last.fm/user/{quote(user)}/library" if user else None
    elif session["source"] == "listenbrainz":
        # ... and one from the ListenBrainz history its account's listens
        from urllib.parse import quote
        import listenbrainz_auth
        user = listenbrainz_auth.user()
        session["listenbrainz_url"] = f"https://listenbrainz.org/user/{quote(user)}/" if user else None

    return session






def _seed_fill(needed: int, exclude: set[str], phantoms: bool) -> list[dict[str, Any]]:
    """Curated-pick filler: unplayed seed albums in a deterministic daily
    rotation, tier-weighted by SEED_TIER_QUOTAS with overflow refill — his
    own picks alone when `phantoms` is false (the place's switch).

    md5(album_id || current_date) is the rotation primitive — stable within
    a day, different tomorrow (hashtext is internal API, md5 is documented).
    A pick with any completed listen (by track identity, so streamed
    phantom plays count — a track of its tracklist or of its copy's files)
    leaves the pool for good: from then on it competes only organically
    through the similarity fold."""

    if needed <= 0:
        return []

    quota_case = (f"CASE tier WHEN 1 THEN {SEED_TIER_QUOTAS[1]} "
                  f"WHEN 2 THEN {SEED_TIER_QUOTAS[2]} "
                  f"WHEN 3 THEN {SEED_TIER_QUOTAS[3]} "
                  f"ELSE {SEED_TIER_QUOTAS[4]} END")
    return db_query(
        f"""
        WITH pool AS (
            SELECT sp.album_id, sp.tier,
                   md5(sp.album_id::text || current_date::text) AS shuffle
            FROM seed_picks sp
            WHERE sp.album_id::text != ALL(%(exclude)s::text[])
              AND NOT EXISTS (
                  SELECT 1 FROM (SELECT at2.track_id FROM album_tracks at2
                                  WHERE at2.album_id = sp.album_id
                                 UNION ALL
                                 SELECT f.track_id FROM album_variants av
                                   JOIN owned_files f ON f.album_variant_id = av.id
                                  WHERE av.album_id = sp.album_id) x
                  JOIN listening_history lh
                       ON lh.track_id = x.track_id AND lh.completed)
              AND (%(phantoms)s OR EXISTS (SELECT 1 FROM album_variants avo
                                           JOIN owned_files fo ON fo.album_variant_id = avo.id
                                           WHERE avo.album_id = sp.album_id))
        ),
        ranked AS (
            SELECT album_id, tier, shuffle,
                   ROW_NUMBER() OVER (PARTITION BY tier ORDER BY shuffle) AS rn,
                   {quota_case} AS cap
            FROM pool
        )
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               {_ALBUM_TILE_SUBQUERIES}
        FROM ranked r
        JOIN albums al ON al.id = r.album_id
        ORDER BY (r.rn > r.cap), r.tier, r.shuffle
        LIMIT %(needed)s
        """,
        {"exclude": list(exclude), "needed": needed, "gone": gone_prefixes(),
         "phantoms": phantoms},
    )


def _random_fill(needed: int, exclude: set[str]) -> list[dict[str, Any]]:
    """Tier-2 fallback: random albums from the whole library, minus exclude."""

    if needed <= 0:
        return []

    return db_query(
        f"""
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               {_ALBUM_TILE_SUBQUERIES}
        FROM albums al
        WHERE al.id::text != ALL(%(exclude)s::text[])
          -- owned only: phantom rows (MB missing-album discovery) have no
          -- variants/files and would fill the shelf with dead tiles
          AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
        ORDER BY RANDOM()
        LIMIT %(needed)s
        """,
        {"exclude": list(exclude), "needed": needed, "gone": gone_prefixes()},
    )


def _cold_start_albums(limit: int, exclude: set[str] = frozenset()) -> list[dict[str, Any]]:
    """No listening history yet — newest imports first, in the order of
    "New in my collection" (NEWEST_COPY), after the seed rotation (exclude
    covers owned pick albums already emitted by it)."""

    return db_query(
        f"""
        WITH album_keys AS (
            SELECT av.album_id,
                   av.entered_at AS entered,
                   COALESCE(av.arrived_at, av.entered_at) AS arrived
            FROM album_variants av
            WHERE {NEWEST_COPY}
              AND av.album_id::text != ALL(%(exclude)s::text[])
            ORDER BY {NEWEST_ORDER}
            LIMIT %(limit)s
        )
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               {_ALBUM_TILE_SUBQUERIES}
        FROM album_keys ak
        JOIN albums al ON al.id = ak.album_id
        ORDER BY ak.entered DESC, ak.arrived DESC, ak.album_id DESC
        """,
        {"limit": limit, "exclude": list(exclude), "gone": gone_prefixes()},
    )


class AlbumsShown(BaseModel):
    ids: list[UUID] = Field(..., max_length=1000)


@router.post("/albums-away")
def albums_away(req: AlbumsShown) -> dict:
    """Which of the albums a shelf shows has no file that opens here now,
    and why — the tiles' mark, by its one definition (album_away), for the
    tiles on the page whatever page brought them: asked when what is
    reachable changes, and set in place."""
    rows = db_query(
        f"SELECT a.id::text AS id, {album_away('a.id')} AS why "
        "FROM unnest(%(ids)s::uuid[]) AS a(id)",
        {"ids": [str(i) for i in req.ids], "gone": gone_prefixes()})
    return {"not_here": {r["id"]: r["why"] for r in rows if r["why"]}}
