"""
Discovery screen endpoints.

ONE search endpoint backed by the discovery engine (discovery_engine.build).
The frontend fires it once per target block (artist / album / track) in
parallel; the engine composes the SAME matched set for every call — text
sources OR within the tool, filter chips AND across tools — and the target
decides the grain: the atom entity ranks by relevance, higher entities
aggregate (AVG of matched-atom scores + own-level identity matches).

A target below the atom (e.g. tracks for a Gender-only browse) is
structurally absent — the endpoint answers `{"results": []}` and the block
hides. Cold vector models are gracefully skipped (and kick-loaded) inside
the engine, so a search never blocks on a model load; `warming: true`
tells the client the semantic channels weren't all live yet.
"""

import logging
import random
import threading
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from sqlalchemy import text

import model_cache
from database import search_session
from db_pool import Listener, db_query
from discovery_engine import RETRIEVE_K
from sql_queries import SearchTooLong, album_away, loose_artist

logger = logging.getLogger(__name__)

# ── MB-capability wakeups for /api/events ────────────────────────────────
# The launcher's P2PManager NOTIFYs sautium_mb_sources whenever it rewrites
# mb.search_sources (and the dump loader on full-load completion); this
# listener wakes the multiplexed event stream so the Discovery MB chip
# flips live — the one-shot render-time fetch left it dead until a page
# reload (observed on a fresh node, 2026-08-11). Mirrors the gear research
# listener pattern.

_mb_sse_clients: list = []
_mb_sse_lock = threading.Lock()


def mb_sse_register(evt, loop) -> None:
    with _mb_sse_lock:
        _mb_sse_clients.append((evt, loop))


def mb_sse_unregister(evt, loop) -> None:
    with _mb_sse_lock:
        try:
            _mb_sse_clients.remove((evt, loop))
        except ValueError:
            pass


def wake_mb_clients() -> None:
    with _mb_sse_lock:
        clients = list(_mb_sse_clients)
    for evt, loop in clients:
        loop.call_soon_threadsafe(evt.set)


# The ListenBrainz slice cycle's "a slice landed" wake (sautium_lb_done):
# payload-free, the open artist page re-fetches its own snapshot. Rides the
# same listener connection as the mb-sources channel.
_lb_sse_clients: list = []


def lb_sse_register(evt, loop) -> None:
    with _mb_sse_lock:
        _lb_sse_clients.append((evt, loop))


def lb_sse_unregister(evt, loop) -> None:
    with _mb_sse_lock:
        try:
            _lb_sse_clients.remove((evt, loop))
        except ValueError:
            pass


def _wake_lb_clients() -> None:
    with _mb_sse_lock:
        clients = list(_lb_sse_clients)
    for evt, loop in clients:
        loop.call_soon_threadsafe(evt.set)


def _on_mb_notify(notifies: list) -> None:
    fired = {note.channel for note in notifies}
    if "sautium_mb_sources" in fired:
        wake_mb_clients()
    if "sautium_lb_done" in fired:
        _wake_lb_clients()


_mb_listener = Listener("mb-sources-sse", ("sautium_mb_sources", "sautium_lb_done"),
                        _on_mb_notify)


def start_mb_sources_listener() -> None:
    _mb_listener.start()


def stop_mb_sources_listener() -> None:
    _mb_listener.stop()


router = APIRouter(prefix="/api/discovery", tags=["discovery"])


# -- Shuffle (Step 1.5a, kept) ------------------------------------------------

@router.get("/shuffle")
def shuffle_albums(
    limit: int = Query(14, ge=1, le=48),
    seed: int | None = Query(None),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Random album sample for the Discovery shuffle mosaic.

    Pagination uses a per-session seed and an offset so successive
    pages stay consistent with the first one (a fresh ORDER BY RANDOM()
    on each request would reshuffle and duplicate tiles the user has
    already scrolled past). The seed is generated server-side on the
    first call and returned in next_cursor; clients echo it back for
    subsequent pages.
    """

    if seed is None:
        seed = random.randint(0, 2**31 - 1)

    # md5(album_id || seed) is a deterministic pseudo-random ordering
    # over the album set: cheap (no plpgsql call, no setseed transaction
    # state), monotonic for a fixed seed, and uniformly distributed for
    # UUID inputs. Postgres can't index this expression usefully, but a
    # 3.5k-row seq scan + sort costs <50ms and avoids the seed-bleed
    # issues setseed has with pooled connections.
    from scanner import gone_prefixes
    albums = db_query(f"""
        SELECT al.id::text AS id,
               al.title,
               al.release_year AS year,
               al.cover_url,
               (SELECT a.name
                FROM artists a
                JOIN track_artists ta ON ta.artist_id = a.id AND ta.role = 'primary'
                JOIN tracks t ON t.id = ta.track_id
                JOIN owned_files mf2 ON mf2.track_id = t.id
                JOIN album_variants av2 ON av2.id = mf2.album_variant_id
                WHERE av2.album_id = al.id
                GROUP BY a.id, a.name
                ORDER BY COUNT(*) DESC
                LIMIT 1) AS artist,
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
               -- none of its files opens here now: the tile's mark (B-152)
               {album_away('al.id')} AS not_here,
               {loose_artist('al')} AS loose_artist_id
        FROM albums al
        WHERE EXISTS (
            SELECT 1 FROM album_variants av
            JOIN owned_files mf ON mf.album_variant_id = av.id
            WHERE av.album_id = al.id
        )
        ORDER BY md5(al.id::text || %(seed)s::text)
        OFFSET %(offset)s
        LIMIT %(limit)s
    """, {"limit": limit, "seed": seed, "offset": offset, "gone": gone_prefixes()})

    next_cursor = None
    if len(albums) == limit:
        next_cursor = {"seed": seed, "offset": offset + limit}

    return {"albums": albums, "next_cursor": next_cursor}


# -- Unified search -----------------------------------------------------------

def _engine_filters(bpm_min, bpm_max, key, mode, vocalist, gender,
                    danceable, energy, instruments, genres=(),
                    year_from=None, year_to=None, quality=None) -> dict:
    """Map the Discovery filter chips to engine tool values."""
    a: dict = {}
    if genres:
        a["genre"] = list(genres)
    if bpm_min is not None or bpm_max is not None:
        a["bpm"] = (bpm_min if bpm_min is not None else 0.0,
                    bpm_max if bpm_max is not None else 9999.0)
    if year_from is not None or year_to is not None:
        a["year"] = (year_from, year_to)
    if quality:
        a["quality"] = quality
    if key:
        a["key"] = key
    if mode and mode != "any":
        a["mode"] = mode
    if vocalist and vocalist != "any":
        a["vocalist"] = vocalist
    if gender and gender != "any":
        a["gender"] = gender
    if danceable == "yes":
        a["danceable"] = True
    if energy in ("low", "mid", "high"):
        a["energy"] = energy
    if instruments:
        a["instruments"] = instruments
    return a


def _artist_results(rows) -> list:
    return [{
        "artist_id": str(r.id),
        "artist": r.name,
        "latin": r.latin,
        "similarity": round(float(r.score), 4) if r.score is not None else None,
        "gender": r.gender,
        "is_vocalist": r.is_vocalist,
        "is_owned": bool(r.is_owned),
        # owned through a composer credit alone: the tile says "Composer"
        "composer_only": bool(r.composer_only),
        "cover_id": r.cover_id,
        "media_file_id": r.media_file_id,
    } for r in rows]


def _album_results(rows) -> list:
    return [{
        "album_id": str(r.id),
        "album": r.name,
        "artist": r.artist,
        "year": r.year,
        "cover_id": r.cover_id,
        "cover_url": r.cover_url,
        "media_file_id": r.media_file_id,
        "loose_artist_id": r.loose_artist_id,
        "is_owned": bool(r.is_owned),
        "similarity": round(float(r.score), 4) if r.score is not None else None,
    } for r in rows]


def _track_results(rows) -> list:
    return [{
        "id": r.media_file_id,          # owned playback id (None for a phantom track)
        # 'local' | 'hqplayer' | None: a track held only in the HQPlayer's
        # library is owned with no id here — the held-row contract.
        "location": getattr(r, "location", None),
        "track_id": str(r.id),
        "title": r.name,
        "artist": r.artist,
        "album": r.album,
        "year": r.year,
        "duration_seconds": float(r.duration_seconds) if r.duration_seconds else None,
        "cover_id": r.cover_id,
        "cover_url": r.cover_url,       # phantom rows: album art (no media_files)
        "is_owned": bool(r.is_owned),
        "similarity": round(float(r.score), 4) if r.score is not None else None,
    } for r in rows]


def _genre_results(rows) -> list:
    return [{
        "genre_id": str(r.id),
        "genre": r.name,
        "album_count": r.album_count,
        "is_owned": bool(r.is_owned),
        "similarity": round(float(r.score), 4) if r.score is not None else None,
    } for r in rows]


_SHAPERS = {"artist": _artist_results, "album": _album_results,
            "track": _track_results, "genre": _genre_results}


# The two places these routes serve, each with the owner's switch for music
# beyond his library (routers.settings.phantoms_shown, PHANTOM-PLACES-1): the
# Discovery screen, which names none, and the assistant's tools.
Place = Annotated[str, Query(pattern="^(discovery|assistant)$")]
_KEPT_TO_LIBRARY = {
    "discovery": "Discovery searches your library only: turn on Discovery in Beyond your library.",
    "assistant": "The owner keeps the assistant to his library (More › Beyond your library › Assistant).",
}


def _beyond_library(place: str) -> None:
    """MusicBrainz is music beyond his library: refused where the place's
    switch keeps it to the library — the page offers it no more (mb-status's
    `offered`), so only a page drawn before the switch moved asks."""
    from routers.settings import phantoms_shown
    if not phantoms_shown(place):
        raise HTTPException(status_code=409, detail=_KEPT_TO_LIBRARY[place])


def _corpus(place: str, asked: Optional[str]) -> str:
    """What a search runs over: what the caller asked, narrowed to the
    owner's own while the place's switch keeps it to his library — never
    widened; nothing asked, all that the place shows."""
    from routers.settings import phantoms_shown
    return (asked or "all") if phantoms_shown(place) else "owned"


@router.get("/mb-status")
def mb_status(place: Place = "discovery"):
    """Live MB-scope capability: 'local' | 'remote' | 'searching' | 'none'
    (see mb_discovery.state). The UI chip renders enabled / pulsing /
    disabled from it and stays current via {"t": "mb"} events. `offered`:
    whether the place offers it at all — its switch for music beyond the
    library; the page asks again at the switch's word (`phantoms`)."""
    import mb_discovery
    from routers.settings import phantoms_shown
    return {**mb_discovery.state(), "offered": phantoms_shown(place)}


@router.get("/mb-search")
def mb_search(q: str = Query(..., min_length=1, max_length=255),
              limit: int = Query(20, ge=1, le=30), place: Place = "discovery"):
    """MusicBrainz-scope search: artists + release groups from the local
    dump, or — dump-less — artist candidates from a remote dump node
    (rotated; artist-only by design, so albums stay empty). No engine
    involvement — filters don't apply to dump rows."""
    import mb_discovery
    _beyond_library(place)
    if mb_discovery.available():
        return {"available": True, **mb_discovery.search(q.strip(), limit=limit)}
    # A dump holder refuses less (sync_server.handle_mb_search), and its
    # refusal would read here as a node that does not answer
    if len(q.strip()) < 2:
        raise HTTPException(status_code=422, detail="Another node's catalogue is searched by two characters or more")
    res = mb_discovery.remote_search(q.strip(), limit=limit)
    if res["status"] == "sharing_off":
        return {"available": False, "sharing_off": True, "artists": [], "albums": []}
    if res["status"] == "ok":
        return {"available": True, "remote": True,
                "artists": res["artists"], "albums": []}
    if res["status"] == "cooldown":
        return {"available": True, "remote": True, "cooldown": res["retry_in"],
                "artists": [], "albums": []}
    return {"available": False, "artists": [], "albums": []}


_SHARING_OFF = ("P2P sharing is off, so this node asks no other node about artists. "
                "Turn it on in More → Network to add artists from the network.")


@router.post("/mb-mint")
def mb_mint(body: dict = Body(...), place: Place = "discovery"):
    """Mint a clicked MB entity: the artist's whole slice materializes as
    phantom entities (canon pipeline), the response carries local ids to
    navigate to — album_id when an album row was clicked and survived
    canon's type policy, artist_id always. Dump-less nodes acquire the
    artist's rows first via the P2P slice protocol (artist_name is the
    slice key), then run the same pipeline."""
    import mb_discovery
    _beyond_library(place)
    if not (mb_discovery.available() or mb_discovery.remote_available()):
        if mb_discovery.state()["state"] == "off":
            raise HTTPException(status_code=409, detail=_SHARING_OFF)
        raise HTTPException(status_code=503, detail="MusicBrainz dump not loaded")
    artist_gid = str(body.get("artist_gid") or "")
    if not artist_gid:
        raise HTTPException(status_code=422, detail="artist_gid required")
    out = mb_discovery.mint(artist_gid, body.get("rg_gid"),
                            artist_name=str(body.get("artist_name") or "") or None,
                            asked_name=str(body.get("asked_name") or "") or None)
    if out["status"] == "sharing_off":
        raise HTTPException(status_code=409, detail=_SHARING_OFF)
    if out["status"] == "unknown_artist":
        raise HTTPException(status_code=404, detail="artist not in the dump")
    if out["status"] == "rate_limited":
        wait = out.get("retry_after") or 60
        raise HTTPException(
            status_code=503,
            detail=f"The catalog nodes are busy — try again in about {wait} s.",
            headers={"Retry-After": str(wait)})
    return out


@router.get("/instrument-options")
def instrument_options(q: str = Query("", max_length=50), limit: int = Query(8, ge=1, le=20)):
    """Instrument labels present in the corpus (raw AST/PaSST tags) matching a
    substring — the Instruments filter typeahead behind the 10 broad chips. The
    engine's expand passes an unknown label through verbatim, so any suggested
    tag gates correctly. Counts honour the tagger's threshold so a label only
    suggests where the gate would actually match."""
    from ensemble_instruments import DEFAULT_THRESHOLD
    rows = db_query("""
        SELECT e.k AS name, COUNT(*) AS track_count
        FROM track_instruments ti, LATERAL jsonb_each_text(ti.instruments) AS e(k, v)
        WHERE (e.v)::float >= %(thr)s AND e.k ILIKE %(pat)s
        GROUP BY e.k ORDER BY COUNT(*) DESC
        LIMIT %(limit)s
    """, {"thr": DEFAULT_THRESHOLD, "pat": f"%{q}%", "limit": limit})
    return {"instruments": rows}


@router.get("/search")
def discovery_search(
    target: str = Query(..., pattern="^(artist|album|track|genre)$"),
    q: Optional[str] = Query(None),
    scope: str = Query("names", pattern="^(names|bio|sound|lyrics)$"),
    sound: Optional[str] = Query(None),   # semantic-only channels (MCP/AI-chat):
    lyrics: Optional[str] = Query(None),  # CLAP text→audio / lyrics vectors, no lexical arm
    limit: int = Query(10, ge=1, le=30),
    offset: int = Query(0, ge=0, le=RETRIEVE_K),
    bpm_min: Optional[float] = Query(None),
    bpm_max: Optional[float] = Query(None),
    year_from: Optional[int] = Query(None, ge=0, le=9999),
    year_to: Optional[int] = Query(None, ge=0, le=9999),
    quality: Optional[str] = Query(None, pattern="^(lossy|lossless|hi-res)$"),
    key: Optional[str] = Query(None),
    mode: Optional[str] = Query(None),
    vocalist: Optional[str] = Query(None),
    gender: Optional[str] = Query(None),
    danceable: Optional[str] = Query(None),
    energy: Optional[str] = Query(None),
    instruments: list[str] = Query(default_factory=list),
    genres: list[str] = Query(default_factory=list),
    seed_track_id: Optional[str] = Query(None),
    artists: list[str] = Query(default_factory=list),
    corpus: Optional[str] = Query(None, pattern="^(owned|phantom|all)$"),
    place: Place = "discovery",
    wait: bool = Query(False),
):
    """One composite query → one target block. Text + chips build the engine's
    `active` dict; the engine decides whether this target is reachable (atom and
    up) and how it's scored (direct relevance vs roll-up aggregation).

    seed_track_id = the now-playing track's UUID: its CLAP vector becomes a
    relevance source, so every block answers "similar to this" — AND-composable
    with the gates. `artists` = typeahead-picked artist UUIDs (hard filter).

    `quality` is the best copy's tier, "lossless" meaning lossless or better;
    a phantom track has none (sql_queries.QUALITY_GATE). `year_from`/`year_to`
    bound the album's release year, either end open.

    `offset` walks the block deeper (the client echoes next_cursor back with the
    same query + chips). A title query saturates — 72 tracks named "Casanova" all
    score 1.0 — so a block cut at its first page is not "the matches", it is an
    arbitrary tenth of them.

    `wait=1` (the assistant's MCP tools): the query's models load before it
    answers, instead of `warming` (run_search).

    `corpus` (owned | phantom | all) is narrowed by the `place`'s switch
    (_corpus); none asked, the place's whole reach — the Discovery screen
    sends none.
    """
    return run_search(
        target=target, q=q, scope=scope, sound=sound, lyrics=lyrics, limit=limit,
        offset=offset, bpm_min=bpm_min, bpm_max=bpm_max, year_from=year_from,
        year_to=year_to, quality=quality, key=key, mode=mode,
        vocalist=vocalist, gender=gender, danceable=danceable, energy=energy,
        instruments=instruments, genres=genres, seed_track_id=seed_track_id,
        artists=artists, corpus=corpus, place=place, wait=wait)


def run_search(
    target: str,
    q: Optional[str] = None,
    scope: str = "names",
    sound: Optional[str] = None,
    lyrics: Optional[str] = None,
    limit: int = 10,
    offset: int = 0,
    bpm_min: Optional[float] = None,
    bpm_max: Optional[float] = None,
    year_from: Optional[int] = None,
    year_to: Optional[int] = None,
    quality: Optional[str] = None,
    key: Optional[str] = None,
    mode: Optional[str] = None,
    vocalist: Optional[str] = None,
    gender: Optional[str] = None,
    danceable: Optional[str] = None,
    energy: Optional[str] = None,
    instruments: Optional[list] = None,
    genres: Optional[list] = None,
    seed_track_id: Optional[str] = None,
    artists: Optional[list] = None,
    corpus: Optional[str] = None,
    place: str = "discovery",
    wait: bool = False,
) -> dict[str, Any]:
    """The search itself, callable in-process. The assistant's tool surface runs
    the SAME engine query the Discovery screen does instead of private SQL of its
    own — two search implementations is how one of them goes stale (the API-
    provider tools spent months calling /search/* endpoints that no longer
    existed).

    `wait`: the models the query needs are loaded before it answers, never
    answered `warming` — the assistant's tools, which have no page to run
    the search again when the model is in (`warming_for` names what a page
    waits for; `failed`, a load that did not succeed). `place`: whose
    switch narrows `corpus` (_corpus) — the screen's, or the assistant's."""
    corpus = _corpus(place, corpus)
    instruments = list(instruments or [])
    genres = list(genres or [])
    artists = list(artists or [])
    active: dict = {}
    if q and q.strip():
        # `scope` routes q to exactly ONE relevance tool: names (lexical
        # trigram, the default — zero model deps), bio, sound, or lyrics.
        active["text" if scope == "names" else scope] = q.strip()[:255]
    if sound and sound.strip():          # explicit MCP params override the scope
        active["sound"] = sound.strip()[:255]
    if lyrics and lyrics.strip():
        active["lyrics"] = lyrics.strip()[:255]
    if seed_track_id:
        active["seed"] = seed_track_id
    if artists:
        active["artist"] = artists
    active.update(_engine_filters(bpm_min, bpm_max, key, mode, vocalist,
                                  gender, danceable, energy, instruments, genres,
                                  year_from, year_to, quality))
    # Warming is scope-aware: the default names scope needs no model at all.
    # It is also computed against PROFILE-AVAILABLE models only — on a
    # profile that never ships the translator, "warming" would otherwise
    # promise an improvement that never comes; those queries get the
    # distinct `limited` flag instead (HARDWARE-TIERS sound-scope policy).
    # And on a node where no model ever loads (its models off or absent),
    # the three model-backed scopes are `unavailable`, never warming —
    # `coming` where a launcher's model stack is still on its way in.
    from discovery_engine import search_models
    from hardware_profile import resolve as _hw
    # enrichment serves genre_desc; a sound query is translated (MADLAD,
    # input language inferred — English passes as identity) only when it
    # needs it: ASCII goes to CLAP directly.
    needed, limited = search_models(active, str(active.get("sound", "")).isascii())
    # (asked before the profile: an attach between the two is no "none runs")
    import ml_stack
    coming = bool(needed) and ml_stack.coming()
    unavailable = bool(needed) and not _hw().ml_available
    if unavailable:
        limited = False
        needed = set()
    # The query holds its models from before build() to its last row: none
    # is given back between the SQL's assembly and its binds
    # (discovery_engine._clap_servable). A query during an assistant turn
    # holds them to the turn's end, and a page's search session holds them
    # across its queries (routers.settings.put_stream_models).
    models = {model_cache.MODEL_OF[k] for k in needed}
    with model_cache.held(models, "a search"):
        if models:
            from routers.chat import hold_for_turns
            hold_for_turns(models)
        failed = wait and not _load_now(needed)
        cold = [] if failed else sorted(k for k in needed if not model_cache.is_loaded(k))
        state = {"warming": bool(cold), "warming_for": cold, "failed": failed,
                 "limited": limited, "unavailable": unavailable, "coming": coming and unavailable}
        return _answer(target, active, corpus, limit, offset, state)


def _load_now(needed: set) -> bool:
    """The search's models loaded before it answers (`wait`: the assistant's
    tools, which would otherwise be told to search again later): the load is
    the query's own wait. False when one did not load — said in the log, and
    to the caller as `failed`."""
    import model_cache
    for key in sorted(needed):
        try:
            model_cache.get_model(key, model_cache.LOADERS[key])
        except Exception:
            logger.exception("The %s model did not load for a search", key)
            return False
    return True


def _answer(target: str, active: dict, corpus: str, limit: int, offset: int,
            state: dict) -> dict:
    from discovery_engine import build
    from sql_queries import WORD_ARM_MIN
    if not active:
        return {"status": "ok", "results": [], **state, "next_cursor": None}

    built = build(active, {}, corpus=corpus, limit=limit, offset=offset)
    if target not in built:                    # target below the atom — structurally absent
        return {"status": "ok", "results": [], **state, "next_cursor": None}
    sql, params = built[target]
    try:
        with search_session() as db:
            # The knn retrieve branches overscan to 1000 rows (a seed's means 600; see Source.knn):
            # ef_search covers the LIMIT, and iterative_scan (pgvector 0.8+) walks
            # the graph on past the rows the gates and the corpus refuse inside the
            # KNN (discovery_engine._retrieve_branch) — the exact ORDER BY in the
            # branch re-sorts relaxed_order's stream anyway. SET LOCAL: the
            # session's commit ends them, before its connection goes back.
            db.execute(text("SET LOCAL hnsw.ef_search = 1000"))
            db.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
            db.execute(text("SET LOCAL pg_trgm.strict_word_similarity_threshold = :t"),
                       {"t": WORD_ARM_MIN})
            rows = db.execute(text(sql), params).fetchall()
    except SearchTooLong as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    # A short page IS the end of the block: the engine bounds the candidate pool at
    # its retrieve horizon and the dominance cut trims the junk tail, so there is no
    # total to count against — and counting one would cost a second pass over the
    # same vector laterals. The cursor carries the offset only; the client already
    # holds the query + chips (and rebuilds list params like instruments correctly,
    # which a flattened server-side echo could not).
    nxt = offset + limit
    return {"status": "ok", "results": _SHAPERS[target](rows), **state,
            "next_cursor": {"offset": nxt} if len(rows) == limit and nxt <= RETRIEVE_K else None}
