#!/usr/bin/env python3
"""
MCP Server for the Sautium AI assistant: library search + playback.

Exposes library search (metadata, semantic, lyrics), playback on whichever
output the user selected (HQPlayer, DLNA, local device, browser), the
MusicBrainz-catalog tools, and — while HQPlayer is the selected output —
that device's own transport/DSP controls (the hqplayer_* tools).

Architecture:
  - FastAPI Backend: httpx → localhost:8000 (ML-heavy semantic search, and
    everything HQPlayer: its transport, its DSP changes and every read —
    the backend's link to HQPlayer is the one connection this node keeps
    to it, so this process keeps none: one of its own would send into a
    build's silence, beside the node's own requests)
  - PostgreSQL: psycopg2 direct → localhost (Docker port-forwarded)

All logging goes to stderr (stdout is reserved for STDIO MCP transport).
"""

import hashlib
import hmac
import inspect
import json
import logging
import os
import secrets
import sys
import time
import urllib.parse
from typing import Annotated

import httpx
import psycopg2
import psycopg2.extras
from mcp.server.fastmcp import FastMCP
from pydantic import Field

# -- Shared assistant queries (stdlib only, safe to import from backend) ------
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
backend_path = os.environ.get("BACKEND_PATH", os.path.join(_REPO_ROOT, "backend"))
sys.path.insert(0, backend_path)
# The backend's modules read `desktop` for what both runtimes say alike: beside
# backend/ in a checkout, inside it in the image. Last on the path, as nothing
# else of the root is asked for.
sys.path.append(_REPO_ROOT)
import assistant_queries as aq
import hqp_assistant
import hqp_atlas

logger = logging.getLogger("hqplayer-mcp")

# -- Configuration from environment -------------------------------------------
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "musicai")
DB_PASSWORD = os.getenv("DB_PASSWORD", "supervisor")
DB_NAME = os.getenv("DB_NAME", "music_ai")
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
# A route that starts HQPlayer waits out the start's build — up to the build
# limit, ten minutes (playback.hqp_benchmark.BUILD_LIMIT_S): its answer is
# waited for as long as that.
_START_WAIT_S = 660.0


# -- Signed backend HTTP -------------------------------------------------------
# The backend requires HMAC-SHA256 request signatures (backend/auth_hmac.py).
# Reimplemented stdlib-only: importing auth_hmac would drag starlette into the
# MCP environment. The secret sits beside the node's identity — same resolution
# the backend uses (config.p2p_identity_dir), reached through the environment
# rather than an import for the same reason.

_API_SECRET: bytes | None = None


def _api_secret() -> bytes:
    global _API_SECRET
    if _API_SECRET is None:
        identity_dir = os.environ.get("P2P_IDENTITY_DIR") or os.path.join(
            backend_path, "data", "node_identity")
        with open(os.path.join(identity_dir, ".api_secret"), encoding="ascii") as f:
            _API_SECRET = f.read().strip().encode("ascii")
    return _API_SECRET


def _backend_get(path: str, params: dict, timeout: float = 30.0) -> dict:
    """Signed GET to the FastAPI backend. The query string is built explicitly
    so the signature covers the exact URL httpx sends (param order matters)."""
    clean = {k: v for k, v in params.items() if v not in (None, "", [], ())}
    qs = urllib.parse.urlencode(clean, doseq=True)
    path_q = f"{path}?{qs}" if qs else path
    with httpx.Client(base_url=BACKEND_URL, timeout=timeout, trust_env=False) as client:
        resp = client.get(path_q, headers=_signed("GET", path_q, b""))
        resp.raise_for_status()
        return resp.json()


def _signed(method: str, path_q: str, payload: bytes) -> dict:
    """The signature headers (the canonical string of backend/auth_hmac.py),
    with a nonce drawn for this request."""
    ts = str(int(time.time()))
    nonce = secrets.token_hex(16)
    digest = hashlib.sha256(payload).hexdigest()
    canonical = f"{method}\n{path_q}\n{ts}\n{nonce}\n{digest}"
    sig = hmac.new(_api_secret(), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {"x-sautium-ts": ts, "x-sautium-nonce": nonce, "x-sautium-body-sha256": digest,
            "x-sautium-sig": sig}


class QueuedNotPlaying(Exception):
    """A play route's new queue was made, its output not answering
    (assistant_queries.queued_not_playing): the play tool's whole answer."""


class BackendRefused(RuntimeError):
    """A POST the backend answered with an error: its status, its reason."""

    def __init__(self, status: int, detail=None):
        super().__init__(detail or f"backend returned {status}")
        self.status = status


def _backend_post(path: str, body: dict, timeout: float = 30.0) -> dict:
    """Signed POST to the FastAPI backend (JSON body covered by the signature)."""
    payload = json.dumps(body).encode("utf-8")
    with httpx.Client(base_url=BACKEND_URL, timeout=timeout, trust_env=False) as client:
        resp = client.post(path, content=payload,
                           headers={**_signed("POST", path, payload),
                                    "content-type": "application/json"})
        if resp.status_code >= 400:
            # Surface the backend's own reason. raise_for_status() reports the
            # status and the URL, which tells an agent nothing it can act on —
            # "No track IDs provided" does.
            try:
                detail = resp.json().get("detail")
            except Exception:
                detail = None
            queued = aq.queued_not_playing(detail)
            if queued:
                raise QueuedNotPlaying(queued)
            if isinstance(detail, dict):            # a structured refusal: its sentence
                detail = detail.get("message") or str(detail)
            raise BackendRefused(resp.status_code, detail)
        return resp.json()


def _discovery(target: str, **params) -> list[dict]:
    """One composite discovery-engine query → one target's results. Same engine
    as the Web UI's Discovery search (routers/discovery.py /api/discovery/search)."""
    return _discovery_noted(target, **params)[0]


# A search the assistant makes waits for the models it needs to load (wait=1):
# it has no page to run the search again once they are in. The slowest cold
# load measured is the development machine's whole full set (a laptop with an
# RTX 4090), ~8 s with the imports
# (MODELS-ON-DEMAND-1 §1.2); the Pi's E1 measures its own, and this bound is
# set from it with a margin (MASTER-PI E1).
SEARCH_LOAD_TIMEOUT_S = 120.0


def _discovery_noted(target: str, **params) -> tuple:
    """(results, the engine's state in words): a model-backed search on a
    node where no model runs, or whose model did not load, says so instead
    of "(0 results)"."""
    if "limit" in params:
        params["limit"] = min(int(params["limit"]), 30)
    # place: the owner's switch for the assistant narrows the corpus there
    data = _backend_get("/api/discovery/search",
                        {"target": target, "wait": 1, "place": "assistant", **params},
                        timeout=SEARCH_LOAD_TIMEOUT_S)
    return data.get("results", []), aq.search_note(data)
# -- MCP Server ---------------------------------------------------------------
mcp = FastMCP(
    "Sautium Assistant",
    instructions="Search the music library and control playback on the "
                 "user's selected output.",
)

# -- Lazy singletons ----------------------------------------------------------
_db_conn: psycopg2.extensions.connection | None = None


def _output_prefs() -> dict:
    """Which output the node is playing through, and what it is lent to
    meanwhile (the HQPlayer benchmark), per the backend."""
    try:
        return _backend_get("/api/settings/output", {}) or {}
    except Exception:
        return {}          # backend unreachable: don't block on a guess


def _hqp_gate(*, commands: bool = True) -> dict:
    """Refuses when HQPlayer is not the chosen output and while it is lent
    to the benchmark; a transport or DSP tool (`commands`) also while its
    link refuses people — a build, one it did not finish, a silence — in the
    backend's own words (`busy`); a reading tool goes on. Every other
    HQPlayer tool comes through here, so this is the one place the rule has
    to exist for them; the six filter and modulator tools read through one
    route, which keeps it (routers.hqplayer._assistant_read). It exists
    because the tools are named for what they do and an agent will reach
    for one: asking to change a filter, or to skip a track,
    while the sound is going to a phone over DLNA would reconfigure — or
    start — a device in another room, with the canonical queue none the
    wiser. Returns the output as the backend said it."""
    prefs = _output_prefs()
    # unset is this device, never "HQPlayer may have it"
    active = prefs.get("type") or "browser"
    if active != "hqplayer":
        raise ConnectionError(
            f"HQPlayer is not the active audio output (currently: {active}). "
            "Its transport and DSP controls are unavailable. Use play_track / "
            "play_album / play_similar / add_to_queue, which play through "
            "whatever output the user has chosen."
        )
    if prefs.get("held"):
        raise ConnectionError(
            f"HQPlayer is busy: {prefs['held']}. Its transport and DSP controls "
            "come back when it finishes; the user can cancel it on the HQPlayer "
            "screen."
        )
    if commands and prefs.get("busy"):
        raise ConnectionError(f"{prefs['busy']}. Its transport and DSP controls are refused "
                              "meanwhile.")
    return prefs


def _hqp_state(*, commands: bool = False) -> dict:
    """What HQPlayer says of itself and its lists, read by the backend on its
    link (GET /api/hqplayer/state; _hqp_gate first, as a reading — a DSP
    setter's, `commands`, through the command gate: refused at once while
    the link refuses people) — this process asks HQPlayer nothing itself.
    Nothing to read while HQPlayer builds: the backend says so (`busy`)."""
    _hqp_gate(commands=commands)
    state = _backend_get("/api/hqplayer/state", {}) or {}
    if state.get("busy"):
        raise ConnectionError(f"{state['busy']}. Its transport and DSP controls are refused "
                              "meanwhile.")
    if state.get("held"):
        raise ConnectionError(
            f"HQPlayer is busy: {state['held']}. Its controls come back when it finishes.")
    if not state.get("connected"):
        raise ConnectionError(
            f"HQPlayer is not answering ({state.get('error') or 'no answer to GetInfo'}). "
            "Make sure HQPlayer is running (an HQPlayer Embedded in trial mode stops "
            "every 30 minutes and must be restarted).")
    return state


def _get_db() -> psycopg2.extensions.connection:
    """Get or create PostgreSQL connection (lazy, auto-reconnect)."""
    global _db_conn
    if _db_conn is None or _db_conn.closed:
        _db_conn = psycopg2.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            dbname=DB_NAME,
        )
        _db_conn.autocommit = True
    return _db_conn


def _db_query(sql: str, params: dict | tuple | None = None) -> list[dict]:
    """Execute SQL query and return list of dicts."""
    conn = _get_db()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def _db_query_one(sql: str, params: dict | None = None) -> dict | None:
    """Execute SQL query and return single dict or None."""
    rows = _db_query(sql, params)
    return rows[0] if rows else None


# -- Canonical identity --------------------------------------------------------
# Every tool speaks the track/album UUID, never media_files.id: the UUID is the
# one identity an owned file and a not-owned (streamable) row both carry, so a
# search result can always be fed straight into a play/queue tool. Which of the
# two it is only decides HOW the backend reaches the audio — never whether the
# assistant may name it. The queries and formatters are shared with the
# API-provider tool surface (backend/assistant_queries.py).


def _valid_uuids(ids: list) -> list[str]:
    return aq.valid_uuids(ids)




def _format_track_list(rows: list[dict], header: str = "") -> str:
    return aq.format_track_list(rows, header)


# =============================================================================
# PLAYBACK CONTROL (6 tools)
# =============================================================================

def _hqp_transport(command: str, body: dict | None = None, **values) -> str:
    """A transport command the way the Web UI sends it (/api/player): the
    backend's link to HQPlayer — the one its build watch hears —, the play
    press's resume spot, the playback trace; refused in HQPlayer's words
    when it did not take it. One that may start HQPlayer is waited for as
    long as its start may build."""
    try:
        _hqp_gate()
        wait = _START_WAIT_S if command in ("play", "next", "previous") else 30.0
        return aq.hqp_transport_text(
            command, _backend_post(f"/api/player/{command}", body or {}, timeout=wait), **values)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def hqplayer_play() -> str:
    """Start or resume HQPlayer playback."""
    return _hqp_transport("play")


@mcp.tool()
def hqplayer_pause() -> str:
    """Pause HQPlayer playback."""
    return _hqp_transport("pause")


@mcp.tool()
def hqplayer_stop() -> str:
    """Stop HQPlayer playback."""
    return _hqp_transport("stop")


@mcp.tool()
def hqplayer_next() -> str:
    """Skip to the next track in HQPlayer."""
    return _hqp_transport("next")


@mcp.tool()
def hqplayer_previous() -> str:
    """Go back: past the first 3 seconds it restarts the track; within them, the track before."""
    return _hqp_transport("previous")


@mcp.tool()
def hqplayer_get_status() -> str:
    """Get current HQPlayer status: track info, position, state, volume."""
    try:
        prefs = _hqp_gate(commands=False)
        # The node's own status, the one Now Playing shows: the track named
        # from the canonical queue — HQPlayer's tags are authoritative only
        # for a file it opened itself; a track it streams over http is 'HTTP
        # stream' to it — and what HQPlayer is doing meanwhile, in its link's
        # own words while it refuses commands (a build, one it did not
        # finish, a silence).
        now = _backend_get("/api/player/status", {}) or {}
        state = now.get("state") or "unknown"
        lines = [f"State: {state.capitalize()}"]
        if prefs.get("busy"):
            lines.append(prefs["busy"])
        elif now.get("building"):
            lines.append("HQPlayer is building the filter (it answers meanwhile)")
        if now.get("artist") or now.get("song"):
            lines.append(f"Track: {now.get('artist', '')} - {now.get('song', '')}")
        if now.get("album"):
            lines.append(f"Album: {now['album']}")
        if now.get("genre"):
            lines.append(f"Genre: {now['genre']}")
        if state != "disconnected":
            lines.append(f"Position: {now.get('position_formatted', '0:00')} / "
                         f"{now.get('length_formatted', '0:00')}")
            lines.append(f"Volume: {now.get('volume')}")
            lines.append(f"Track index: {now.get('track_index')}")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


# =============================================================================
# VOLUME CONTROL (3 tools)
# =============================================================================

@mcp.tool()
def hqplayer_volume_up() -> str:
    """Increase HQPlayer volume by one step."""
    return _hqp_transport("volume/up")


@mcp.tool()
def hqplayer_volume_down() -> str:
    """Decrease HQPlayer volume by one step."""
    return _hqp_transport("volume/down")


@mcp.tool()
def hqplayer_set_volume(level: float) -> str:
    """Set HQPlayer volume to an exact level in dB (0 is full level, lower is quieter).

    HQPlayer has no percentage: asked for one, or for a bare number like 30,
    ask the user which level in dB they mean.

    Args:
        level: Volume level in dB (e.g. -10.0)
    """
    return _hqp_transport("volume", {"level": level}, level=level)


# =============================================================================
# LIBRARY SEARCH (4 tools)
# =============================================================================

@mcp.tool()
def search_tracks(
    query: str = "",
    artist: str = "",
    composer: str = "",
    album: str = "",
    genre: str = "",
    limit: int = 20,
    corpus: str = "owned",
) -> str:
    """Search the catalog by metadata (artist, composer, album, genre, or free text query).

    All parameters are optional. The query field searches across artist, album, and title.
    Tolerant to typos and misspellings (uses fuzzy trigram matching), and to script:
    a Latin query finds Cyrillic/CJK names. A whole word of a name is enough
    ("Mozart" finds Wolfgang Amadeus Mozart).

    Args:
        query: Free text search across artist, album, and track title
        artist: Filter by the PERFORMING artist's name (fuzzy match, typo-tolerant)
        composer: Filter by who WROTE the music, as the files' composer tags name
            them (fuzzy match). In classical music "music by Bach" means
            composer='Bach' — the performer is the orchestra or the soloist
        album: Filter by album name (fuzzy match, typo-tolerant)
        genre: Filter by genre (partial match)
        limit: Maximum number of results (default 20)
        corpus: 'owned' (default, files on disk) | 'all' (adds not-owned tracks,
            which play by streaming — same tools, same IDs)
    """
    try:
        if not any([query, artist, composer, album, genre]):
            return "Provide at least one of query / artist / composer / album / genre."
        # the owner's switch keeping the assistant to his library narrows
        # what was asked, as the engine's searches are (place=assistant)
        if not _backend_get("/api/settings/phantoms/places", {})["shown"]["assistant"]:
            corpus = "owned"
        rows = aq.search_tracks(_db_query, query=query, artist=artist, composer=composer,
                                album=album, genre=genre, limit=limit, corpus=corpus)
        scope = "" if corpus == "all" else " in the library"
        return _format_track_list(rows, f"Search results{scope} ({len(rows)} tracks):")
    except Exception as e:
        return f"Error searching tracks: {e}"


@mcp.tool()
def search_similar(
    track_id: str,
    limit: int = 15,
    vocalist: str = "",
    gender: str = "",
    genres: list[str] = [],
    instruments: list[str] = [],
    year_from: int | None = None,
    year_to: int | None = None,
    quality: str = "",
    corpus: str = "owned",
) -> str:
    """Find tracks similar in sound to a given track (CLAP audio embeddings),
    optionally narrowed by hard filters — one composite engine query
    ("more like this, but instrumental / only Trip-Hop / only by this artist's
    genre").

    Args:
        track_id: Track UUID of the source track (owned or not-owned — either
            works, the seed only needs to be analysed)
        limit: Maximum number of similar tracks (default 15)
        vocalist: 'vocal' | 'instrumental' (optional)
        gender: 'female' | 'male' | 'mixed' (optional): a person's gender, a group's singers' voice
        genres: Genre names to require, OR within the list (optional)
        instruments: Broad instrument names to require (optional)
        year_from: Earliest album release year (optional)
        year_to: Latest album release year (optional)
        quality: 'lossy' | 'lossless' (lossless or hi-res) | 'hi-res' — the
            best copy owned, here or at the HQPlayer; a not-owned track has
            none, so this keeps to owned tracks (optional)
        corpus: 'owned' (default, files on disk) | 'all' (adds not-owned tracks,
            which play by streaming)
    """
    try:
        seed = _valid_uuids([track_id])
        if not seed:
            return f"'{track_id}' is not a track UUID. Search first, then pass the ID it returned."
        track_row = _db_query_one("""
            SELECT t.id::text AS tid, t.title, a.name AS artist,
                   EXISTS (SELECT 1 FROM embeddings e WHERE e.track_id = t.id) AS analysed
            FROM tracks t
            JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
            JOIN artists a ON a.id = ta.artist_id
            WHERE t.id = %(track_id)s::uuid
        """, {"track_id": seed[0]})
        if not track_row:
            return f"Track {track_id} not found."
        if not track_row["analysed"]:
            return (f"{track_row['artist']} - {track_row['title']} has no audio analysis yet, "
                    "so nothing can be matched against it. Use search_semantic instead.")

        rows = _discovery("track", seed_track_id=track_row["tid"], limit=limit,
                          vocalist=vocalist, gender=gender, genres=genres,
                          instruments=instruments, year_from=year_from,
                          year_to=year_to, quality=quality or None, corpus=corpus)
        header = f"Tracks similar to: {track_row['artist']} - {track_row['title']}"
        return _format_track_list(rows, f"{header} ({len(rows)} results):")
    except Exception as e:
        return f"Error finding similar tracks: {e}"


@mcp.tool()
def search_semantic(
    query: str,
    limit: int = 15,
    vocalist: str = "",
    gender: str = "",
    genres: list[str] = [],
    instruments: list[str] = [],
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    quality: str = "",
    corpus: str = "owned",
) -> str:
    """Search tracks by a SOUND description (CLAP text→audio), optionally with
    hard filters — one discovery-engine query (the same engine as the Web UI's
    "Sound · AI" scope).

    The query describes how the music SOUNDS ("dark ambient with rain",
    "energetic rock with guitar solos") — it is NOT a name/title search (use
    search_tracks for names) and NOT a lyrics search (use search_lyrics).
    Every filter is AND-composed. Example: query='romantic saxophone',
    gender='female', vocalist='vocal'.

    Args:
        query: Natural language SOUND description ("energetic rock", "calm piano")
        limit: Maximum number of results (default 15)
        vocalist: 'vocal' | 'instrumental' (optional)
        gender: 'female' | 'male' | 'mixed' (optional): a person's gender, a group's singers' voice
        genres: Genre names to require, OR within the list (optional)
        instruments: Broad instrument names ("saxophone", "piano") (optional)
        bpm_min: Lower BPM bound (optional)
        bpm_max: Upper BPM bound (optional)
        year_from: Earliest album release year (optional)
        year_to: Latest album release year (optional)
        quality: 'lossy' | 'lossless' (lossless or hi-res) | 'hi-res' — the
            best copy owned, here or at the HQPlayer; a not-owned track has
            none, so this keeps to owned tracks (optional)
        corpus: 'owned' (default, playable files) | 'all' (adds phantom discography)
    """
    try:
        rows, note = _discovery_noted(
            "track", sound=query, limit=limit, vocalist=vocalist,
            gender=gender, genres=genres, instruments=instruments,
            bpm_min=bpm_min, bpm_max=bpm_max, year_from=year_from,
            year_to=year_to, quality=quality or None, corpus=corpus)
        return aq.with_note(_format_track_list(
            rows, f"Semantic search for '{query}' ({len(rows)} results):"), note)
    except httpx.ConnectError:
        return (
            "Error: Cannot connect to FastAPI backend at "
            f"{BACKEND_URL}. Make sure the Docker backend is running."
        )
    except Exception as e:
        return f"Error in semantic search: {e}"


@mcp.tool()
def search_lyrics(query: str, limit: int = 15) -> str:
    """Search tracks by lyrics content using AI semantic understanding.

    Finds songs whose lyrics match a description.
    E.g. 'songs about love', 'rain and sadness', 'protest and freedom', 'dancing in the moonlight'.

    Args:
        query: Description of lyrical content to search for
        limit: Maximum number of results (default 15)
    """
    try:
        rows, note = _discovery_noted("track", lyrics=query, limit=limit)
        return aq.with_note(_format_track_list(
            rows, f"Lyrics search for '{query}' ({len(rows)} results):"), note)
    except httpx.ConnectError:
        return "Error: Cannot connect to backend for lyrics search."
    except Exception as e:
        return f"Error in lyrics search: {e}"


@mcp.tool()
def search_artists(query: str, limit: int = 10, by_bio: bool = False) -> str:
    """Search artists by NAME (default) or by biography description. Returns
    artists, not tracks.

    by_bio=False: fuzzy name/alias match — 'Madonna', 'мадонна', 'Floex'.
    by_bio=True: AI search in biographies — 'British rock band from the 70s',
    'female jazz vocalist', 'German electronic producer'.

    Args:
        query: Artist name, or (with by_bio=True) a description of the artist
        limit: Maximum number of artists (default 10)
        by_bio: Search biographies instead of names (default False)
    """
    try:
        params = {"scope": "bio"} if by_bio else {}
        rows, note = _discovery_noted("artist", q=query, limit=limit, **params)
        return aq.with_note(aq.format_artist_list(
            rows, f"Artist search for '{query}' ({len(rows)} results):"), note)
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except Exception as e:
        return f"Error in artist search: {e}"


@mcp.tool()
def search_albums(query: str, limit: int = 10) -> str:
    """Search albums by description. Returns albums, not tracks.

    Use for queries about album concept, style, or context.
    E.g. 'concept album about war', 'live recording', 'debut album with orchestral arrangements'.

    Args:
        query: Description to search for in album descriptions
        limit: Maximum number of albums (default 10)
    """
    try:
        rows = _discovery("album", q=query, limit=limit)
        return aq.format_album_list(
            rows, f"Album search for '{query}' ({len(rows)} results):")
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except Exception as e:
        return f"Error in album search: {e}"


@mcp.tool()
def search_genres(query: str, limit: int = 10) -> str:
    """Search genres by description. Returns genres, not tracks.

    Use for queries about music characteristics or style.
    E.g. 'heavy distorted guitars', 'African rhythms', 'minimalist repetitive compositions'.

    Args:
        query: Description to search for in genre descriptions
        limit: Maximum number of genres (default 10)
    """
    try:
        rows = _discovery("genre", q=query, limit=limit)
        return aq.format_genre_list(
            rows, f"Genre search for '{query}' ({len(rows)} results):")
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except Exception as e:
        return f"Error in genre search: {e}"


# -- MusicBrainz dump (beyond-library resolution) ------------------------------

@mcp.tool()
def mb_resolve(artist_name: str, album_title: str = "") -> str:
    """Resolve an artist that is NOT in the library (neither owned nor phantom)
    against the full MusicBrainz catalog and materialize them as streamable
    phantom entities. On dump-less nodes that know MB peers this transparently
    searches the PEER NETWORK and fetches the artist's signed catalog slice
    before minting — same path the Discovery screen uses. Returns JSON:
      status "ok"       -> artist_id (+ album_id when album_title matched) —
                           real UUIDs for your SAUTIUM_BLOCKS artist/album cards.
                           source "peer_network" = resolved via P2P, not a
                           local dump.
      status "not_found"-> the catalog knows no artist by this name or an
                           alias; do not tile it. "similar", when given,
                           holds the nearest names: where one is plainly the
                           artist meant (a slip of spelling), call again
                           with that name; else say it was not found.
      status "rate_limited" -> peer search is cooling down; retry_in_s says
                           when — tell the user to ask again, do NOT claim
                           the artist is missing.
      status "peer_search_in_progress" -> the node is still discovering MB
                           peers on the network (the pulsing MusicBrainz
                           chip in Discovery) — usually settles within a
                           minute or two of node start. Say the lookup is
                           warming up and offer to retry; do NOT offer the
                           dump download and do NOT claim the artist is
                           missing.
      status "network_off" -> the owner turned P2P sharing off, so the node
                           asks no other node about artists. Say so; the
                           owner can turn sharing on in Settings or load
                           the MusicBrainz database. Do NOT claim the
                           artist is missing.
      status "no_dump"  -> no local dump AND peer discovery found nothing;
                           payload carries the disk budget and obstacle, as
                           mb_dump_status does, for quoting the user before
                           any download.
      status "kept_to_library" -> the owner keeps the assistant to his own
                           library (his switch, More › Beyond your library):
                           nothing beyond it is looked up. Say so; never
                           claim the artist is missing.

    Costs seconds per artist (mints the whole discography; a peer slice fetch
    adds more) — call it for at most ~3 artists per reply, only after library
    SQL found nothing. When the dump is absent it returns instantly, so it is
    always a safe first probe: call it and report facts — never ask the user
    whether the catalog "is supported" and never ask permission to check.

    Args:
        artist_name: Artist to resolve (any script; his name or an alias)
        album_title: Optionally pin one specific album of that artist
    """
    q = (artist_name or "").strip()
    if not q:
        return json.dumps({"status": "error", "detail": "artist_name required"})
    try:
        try:
            data = _backend_get("/api/discovery/mb-search",
                                {"q": q, "limit": 5, "place": "assistant"})
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 409:
                raise
            return json.dumps({"status": "kept_to_library", "note": e.response.json()["detail"]})
        if data.get("cooldown"):
            # Every known peer is inside its burst budget — a retry-later,
            # not a miss. Collapsing this into not_found made the agent
            # tell users an artist "isn't in the catalog".
            return json.dumps({
                "status": "rate_limited",
                "retry_in_s": data["cooldown"],
            })
        if not data.get("available"):
            # Same state machine the Discovery chip renders: 'searching'
            # (the pulsing button) = P2P is up but the first peer-probe
            # round hasn't completed — a retry-later, not "no catalog".
            mb_state = (_backend_get("/api/discovery/mb-status", {"place": "assistant"})
                        or {}).get("state")
            if mb_state == "off":
                return json.dumps({
                    "status": "network_off",
                    "note": ("P2P sharing is off on this node, so it asks no "
                             "other node about artists; the owner can turn it "
                             "on in More → Network, or load the MusicBrainz "
                             "database in More → Offline databases"),
                })
            if mb_state == "searching":
                return json.dumps({
                    "status": "peer_search_in_progress",
                    "note": ("MB peer discovery is still running; it "
                             "usually settles within a minute or two of "
                             "node start — suggest retrying shortly"),
                })
            st = _backend_get("/api/settings/musicbrainz/status", {})
            upd = st.get("update", {})
            if upd.get("running"):
                # Mid-operation the disk budget is decision-data for a
                # decision already made — and misleading (a fully-downloaded
                # archive reads as "0.1 GB left", which one model turned
                # into "small, should be quick"). Report progress only.
                return json.dumps({
                    "status": "no_dump",
                    "dump_running": True,
                    "dump_progress": upd.get("progress"),
                    "pct": upd.get("pct"),
                    "note": ("download+load already in progress; the "
                             "database-load phase after the download alone "
                             "takes tens of minutes — report the progress, "
                             "NEVER promise it will finish quickly"),
                }, ensure_ascii=False)
            disk = st.get("disk", {})
            return json.dumps({
                "status": "no_dump",
                "dump_running": False,
                **{k: disk.get(k) for k in
                   ("download_gb", "required_gb", "free_gb", "kept_gb", "kept_for", "where", "unknown", "can_fit",
                    "obstacle")},
            })
        artists = data.get("artists") or []
        remote = bool(data.get("remote"))
        if not artists:
            return json.dumps({"status": "not_found", "query": q,
                               **({"source": "peer_network"} if remote else {})})
        best = artists[0]
        out = {
            "status": "ok",
            "artist": {"name": best["name"], "comment": best.get("comment"),
                       "release_groups": best.get("rg_count")},
            # Namesake guard: MB disambiguation lines of the runners-up, so a
            # wrong-artist match is visible to the agent before it tiles.
            "alternatives": [{"name": a["name"], "comment": a.get("comment")}
                             for a in artists[1:4]],
        }
        if remote:
            out["source"] = "peer_network"
        rg_gid = None
        if album_title.strip():
            if remote:
                # Peer search is artist-only by design — album pinning needs
                # the slice imported first. The mint below does exactly that,
                # and the post-mint lookup further down fills album_id from
                # the freshly minted local rows, so the agent still gets a
                # tileable album card in one tool call.
                pass
            else:
                alb = _backend_get("/api/discovery/mb-search",
                                   {"q": album_title.strip(), "limit": 10, "place": "assistant"})
                match = next((r for r in alb.get("albums") or []
                              if r.get("artist_gid") == best["gid"]), None)
                if match:
                    rg_gid = match["gid"]
                    out["album"] = {"title": match["title"], "year": match.get("year")}
                else:
                    out["album_status"] = "album_not_found"
        # Big discographies stream tracklists for every release group — give
        # the mint far more than the default 30s. artist_name is the P2P
        # slice key: on a dump-less node the backend fetches this artist's
        # signed slice by NAME before minting (same contract the Web UI's
        # mintMbTile uses) — without it a peer-found artist dies with 404
        # unknown_artist.
        # asked_name: what the person asked for — the top result is minted
        # only when MusicBrainz knows it by that name.
        try:
            minted = _backend_post("/api/discovery/mb-mint?place=assistant",
                                   {"artist_gid": best["gid"], "rg_gid": rg_gid,
                                    "artist_name": best["name"], "asked_name": q},
                                   timeout=180.0)
        except BackendRefused as e:
            if e.status != 404:
                raise
            return json.dumps({"status": "not_found", "query": q,
                               "similar": [{"name": a["name"], "comment": a.get("comment")}
                                           for a in artists[:4]],
                               **({"source": "peer_network"} if remote else {})},
                              ensure_ascii=False)
        out["artist_id"] = minted.get("artist_id")
        if rg_gid:
            # None here = canon declined the group; fall back to the artist card.
            out["album_id"] = minted.get("album_id")
        elif remote and album_title.strip() and out.get("artist_id"):
            # Remote path skipped the pre-mint album pin (peer search is
            # artist-only) — the mint just imported the slice and minted
            # the discography, so the album exists locally NOW. Resolve it
            # here so the reply carries a streamable album card instead of
            # a "go query SQL" hint the model may skip.
            row = _db_query_one(
                """
                SELECT a.id, a.title, a.release_year
                FROM albums a
                JOIN album_artists aa ON aa.album_id = a.id
                WHERE aa.artist_id = %(aid)s::uuid
                  AND (lower(a.title) = lower(%(t)s)
                       OR a.title ILIKE '%%' || %(t)s || '%%')
                ORDER BY (lower(a.title) = lower(%(t)s)) DESC
                LIMIT 1
                """,
                {"aid": out["artist_id"], "t": album_title.strip()},
            )
            if row:
                out["album"] = {"title": row["title"],
                                "year": row.get("release_year")}
                out["album_id"] = str(row["id"])
            else:
                out["album_status"] = "album_not_found"
        return json.dumps(out, ensure_ascii=False)
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except Exception as e:
        return f"Error resolving against MusicBrainz: {e}"


@mcp.tool()
def mb_dump_status() -> str:
    """MusicBrainz dump state: loaded/version, live download+load progress
    (phase, pct), and — only while NO operation is running — the disk budget
    (download_gb/required_gb/free_gb/can_fit) for offering mb_dump_download,
    with `kept_gb`: what is already taken off free_gb for those `kept_for`
    names, which still write to that disk: "models", the AI models being
    installed, or the other database being loaded; `where`: null where one disk
    takes the download and the database, else the one of the two disks
    required_gb and free_gb are of, "archive" (the download's) or "database";
    `unknown`: the disks whose free space could not be read, free_gb null where
    neither could — say that it is not known, never that it is 0; and
    `obstacle`: what makes this machine too small for it (its memory, a memory
    card under its database), null where nothing does.
    Use for "how is the download going?" follow-ups. Duration discipline:
    the database-load phase after the download takes tens of minutes; NEVER
    estimate remaining time from download numbers — report phase + pct."""
    try:
        st = _backend_get("/api/settings/musicbrainz/status", {})
        upd = st.get("update") or {}
        out = {
            "loaded": st.get("loaded"),
            "version": st.get("version"),
            "update": upd,
        }
        if upd.get("running"):
            # The budget is decision-data for an offer that's already been
            # accepted — mid-operation it misleads (see mb_resolve).
            out["note"] = ("operation in progress; the load phase takes tens "
                           "of minutes — report progress, never promise "
                           "quick completion")
        else:
            out["disk"] = st.get("disk")
        return json.dumps(out, ensure_ascii=False)
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except Exception as e:
        return f"Error reading dump status: {e}"


@mcp.tool()
def mb_dump_download(confirm: bool = False) -> str:
    """Start the background MusicBrainz dump download+load (~8.4 GB download,
    ~42 GB free disk during the install, ~26 GB kept, tens of minutes).
    Fire-and-forget: returns immediately — NEVER wait for completion in the
    same reply; progress lives in More → Offline databases, or via
    mb_dump_status. Call ONLY with confirm=true, ONLY after the
    user explicitly agreed in this conversation to the quoted size, and never
    when the disk budget said can_fit=false (the backend refuses then anyway)
    or named an obstacle.

    Args:
        confirm: Must be true; the explicit-user-consent latch.
    """
    if not confirm:
        return json.dumps({"status": "refused",
                           "detail": "requires confirm=true after explicit user consent"})
    try:
        said = _backend_post("/api/settings/musicbrainz/update", {})
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except RuntimeError as e:
        # 507 insufficient-disk, with the backend's reason.
        return json.dumps({"status": "error", "detail": str(e)}, ensure_ascii=False)
    return json.dumps({"status": "already running" if said["running"] else "started",
                       "note": "background job; check later via mb_dump_status "
                               "or in More → Offline databases"})


@mcp.tool()
def lb_dump_status() -> str:
    """ListenBrainz listening-statistics dump state: loaded/version, live
    download+load progress (phase, pct), and — only while NO operation is
    running — the disk budget (its keys as in mb_dump_status) for offering
    lb_dump_download. Separate from the MusicBrainz dump: a node without it
    still gets per-artist statistics from the network, so its absence is never
    a reason to offer the download unprompted. Duration discipline: the
    aggregation after the download takes tens of minutes; NEVER estimate
    remaining time from download numbers — report phase + pct."""
    try:
        st = _backend_get("/api/settings/listenbrainz/status", {})
        upd = st.get("update") or {}
        out = {
            "loaded": st.get("loaded"),
            "version": st.get("version"),
            "update": upd,
        }
        if upd.get("running"):
            out["note"] = ("operation in progress; the aggregation phase takes "
                           "tens of minutes — report progress, never promise "
                           "quick completion")
        else:
            out["disk"] = st.get("disk")
        return json.dumps(out, ensure_ascii=False)
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except Exception as e:
        return f"Error reading dump status: {e}"


@mcp.tool()
def lb_dump_download(confirm: bool = False) -> str:
    """Start the background ListenBrainz statistics download+load (~25 GB
    download, ~37 GB free disk during the install, ~1 GB kept, about half an
    hour on a fast line). Fire-and-forget: returns immediately — NEVER wait for
    completion in the same reply; progress lives in More → Offline
    databases, or via lb_dump_status. Call
    ONLY with confirm=true, ONLY after the user explicitly agreed in this
    conversation to the quoted size, and never when the disk budget said
    can_fit=false (the backend refuses then anyway) or named an obstacle.

    Args:
        confirm: Must be true; the explicit-user-consent latch.
    """
    if not confirm:
        return json.dumps({"status": "refused",
                           "detail": "requires confirm=true after explicit user consent"})
    try:
        said = _backend_post("/api/settings/listenbrainz/update", {})
    except httpx.ConnectError:
        return "Error: Cannot connect to backend."
    except RuntimeError as e:
        # 507 insufficient-disk, with the backend's reason.
        return json.dumps({"status": "error", "detail": str(e)}, ensure_ascii=False)
    return json.dumps({"status": "already running" if said["running"] else "started",
                       "note": "background job; check later via lb_dump_status "
                               "or in More → Offline databases"})


@mcp.tool()
def get_lyrics(track_id: str) -> str:
    """Get the full lyrics text for a specific track.

    Use this when the user asks what a song is about, to quote lyrics,
    or to analyze lyrical content of a specific track.

    Args:
        track_id: Track UUID (owned or not-owned — lyrics are keyed on the
            track, not on a file)
    """
    try:
        tid = _valid_uuids([track_id])
        if not tid:
            return f"'{track_id}' is not a track UUID."
        row = aq.track_lyrics(_db_query, tid[0])

        if not row:
            return f"Track {track_id} not found."
        if row.get("instrumental"):
            return f"{row['artist']} - {row['title']}: instrumental track (no lyrics)."
        if not row.get("plain_lyrics"):
            return f"{row['artist']} - {row['title']}: lyrics not available."

        return (
            f"{row['artist']} - {row['title']} [source: {row['source']}]\n\n"
            f"{row['plain_lyrics']}"
        )
    except Exception as e:
        return f"Error getting lyrics: {e}"


@mcp.tool()
def get_track_info(track_id: str) -> str:
    """Get full details about a specific track including audio features.

    Args:
        track_id: Track UUID. Works for a not-owned track too — it has no file
            facts (sample rate, path), but title/album/analysis are the same.
    """
    try:
        tid = _valid_uuids([track_id])
        if not tid:
            return f"'{track_id}' is not a track UUID."
        row = aq.track_info(_db_query, tid[0])
        if not row:
            return f"Track {track_id} not found."
        return aq.format_track_info(row, aq.track_features(_db_query, tid[0]))
    except Exception as e:
        return f"Error getting track info: {e}"


@mcp.tool(description=aq.PLAYER_STATE_DOC)
def get_player_state(queue_offset: int = 0, queue_limit: int = 50) -> str:
    try:
        return aq.player_state(_backend_get("/api/player/status", {}) or {},
                               _backend_get("/api/player/playlist", {}) or {},
                               queue_offset, queue_limit)
    except Exception as e:
        return f"Error reading the player: {e}"


# =============================================================================
# SMART PLAY (7 tools)
# =============================================================================
#
# Everything here takes canonical UUIDs and routes on what the catalog holds:
# a track with a file plays from disk, one without streams from a provider.
# The assistant never has to ask which it is — that question belongs to the
# backend, and asking it here is what used to make not-owned music unplayable.

@mcp.tool()
def play_track(track_id: str) -> str:
    """Play one track on the user's chosen output (replaces the queue).

    Args:
        track_id: Track UUID. The backend picks the copy the output can open
            — a file here, a copy in the HQPlayer's own library when that
            HQPlayer is the output — and streams a track with neither, which
            takes a few seconds longer to start.
    """
    try:
        tid = _valid_uuids([track_id])
        if not tid:
            return f"'{track_id}' is not a track UUID. Search first and pass the ID it returned."
        info = aq.track_info(_db_query, tid[0]) or {}
        r = _backend_post("/api/player/play-entities",
                          {"items": [{"kind": "track", "id": tid[0]}]}, timeout=90.0)
        if not r.get("ok"):
            return f"Could not play track: {r.get('detail') or r}"
        if r.get("not_found"):
            return "No streaming provider has that track, so it cannot be played."
        how = "streaming" if r.get("streaming") else "playing"
        return (f"Now {how}: {info.get('artist')} - {info.get('title')}\n"
                f"Album: {info.get('album')}")
    except QueuedNotPlaying as e:
        return str(e)
    except Exception as e:
        return f"Error playing track: {e}"


@mcp.tool()
def play_album(album: str, artist_name: str = "") -> str:
    """Play a whole album on the user's chosen output (replaces the queue).

    Args:
        album: Album UUID (preferred — the ID search_albums and SQL return), or
            an album title to fuzzy-match. A title only matches OWNED albums;
            for an album that isn't in the library pass its UUID.
        artist_name: Optional artist to disambiguate same-titled albums
    """
    try:
        aid = _valid_uuids([album])
        body = ({"album_id": aid[0]} if aid
                else {"album_name": album, "artist_name": artist_name})
        r = _backend_post("/api/player/play-album", body, timeout=180.0)
        if not r.get("ok"):
            return f"Could not play album: {r.get('detail') or r}"
        if r.get("provider"):            # streamed (not in the library)
            missing = len(r.get("missing") or [])
            tail = f" ({missing} track(s) no provider has)" if missing else ""
            return (f"Now streaming the album via {r['provider']}: "
                    f"{r.get('track_count', '?')} tracks{tail}")
        return (f"Now playing album: {r.get('artist')} - {r.get('album')}"
                f" ({r.get('track_count', '?')} tracks)")
    except QueuedNotPlaying as e:
        return str(e)
    except Exception as e:
        return f"Error playing album: {e}"


@mcp.tool()
def play_similar(track_id: str, limit: int = 10) -> str:
    """Play a station of tracks acoustically similar to the seed, on the user's
    chosen output (replaces the queue). Owned files, and — when the owner's
    switch "Radio and Play similar" is on — not-owned tracks, each
    streamed in full.

    Args:
        track_id: Track UUID of the seed (must be analysed — any owned track is,
            and so is a not-owned one that arrived with analysis)
        limit: How many similar tracks to queue (default 10)
    """
    try:
        tid = _valid_uuids([track_id])
        if not tid:
            return f"'{track_id}' is not a track UUID."
        r = _backend_post("/api/player/play-similar",
                          {"track_id": tid[0], "limit": limit}, timeout=90.0)
        if not r.get("ok"):
            return f"Could not start similar playback: {r.get('detail') or r}"
        tracks = r.get("tracks") or [{}]
        streamed = sum(1 for t in tracks if t.get("is_owned") is False)
        tail = f" ({streamed} of them streamed)" if streamed else ""
        return (f"Now playing: {tracks[0].get('artist')} - {tracks[0].get('title')}\n"
                f"Queued {r.get('count', '?')} tracks by acoustic similarity{tail}.")
    except QueuedNotPlaying as e:
        return str(e)
    except Exception as e:
        return f"Error playing similar tracks: {e}"


def _entity_items(ids: list[str]) -> list[dict] | str:
    """Canonical UUIDs → the {kind, id} list the player endpoints take, or an
    explanatory string when nothing usable is left."""
    valid = _valid_uuids(ids)
    if not valid:
        return "No valid UUIDs given. Pass the IDs the search tools returned."
    kinds = aq.entity_kinds(_db_query, valid)
    items = [{"kind": kinds[i], "id": i} for i in valid if i in kinds]
    return items or "None of those IDs exist in the catalog."


@mcp.tool()
def build_playlist(ids: list[str]) -> str:
    """Assemble a NEW queue from these tracks and/or albums, in the given order,
    and leave it ready — NOTHING starts playing.

    THIS is "put her albums together into one playlist" / "collect X into a
    playlist": the user is curating a set, not asking for sound. The queue that
    was there is archived to the listening history, so the new one is a playlist
    of its own rather than a tail on the old one. Mixed lists are fine: entities
    with no file stream, each in its place from the start.

    Args:
        ids: Track and/or album UUIDs, in play order (max 50)
    """
    try:
        items = _entity_items(ids)
        if isinstance(items, str):
            return items
        r = _backend_post("/api/player/play-entities",
                          {"items": items, "autoplay": False}, timeout=120.0)
        return aq.queue_outcome(r, "New queue ready (not started)")
    except Exception as e:
        return f"Error building the playlist: {e}"


@mcp.tool()
def play_all(ids: list[str]) -> str:
    """Start a NEW queue from these tracks and/or albums, in the given order,
    and PLAY it. Use this when the user asked to put something on ("play her
    albums", "start this set"); if they only asked to assemble or collect a
    playlist, use build_playlist and leave the sound alone.

    The queue that was there is archived to the listening history, not extended.

    Args:
        ids: Track and/or album UUIDs, in play order (max 50)
    """
    try:
        items = _entity_items(ids)
        if isinstance(items, str):
            return items
        r = _backend_post("/api/player/play-entities", {"items": items}, timeout=120.0)
        return aq.queue_outcome(r, "Playing a new queue")
    except QueuedNotPlaying as e:
        return str(e)
    except Exception as e:
        return f"Error starting playback: {e}"


@mcp.tool()
def add_to_queue(ids: list[str]) -> str:
    """Append tracks and/or albums to the CURRENT queue, in the given order,
    without clearing what is already there — for "add these too". When the user
    asked for a playlist, use build_playlist (or play_all to start it): this
    tool leaves whatever is already queued in front of them, which buries a
    freshly assembled set behind the old one.

    Args:
        ids: Track and/or album UUIDs, in the order to append (max 50)
    """
    try:
        items = _entity_items(ids)
        if isinstance(items, str):
            return items
        r = _backend_post("/api/player/queue-entities", {"items": items}, timeout=60.0)
        return aq.queue_outcome(r, "Queued")
    except Exception as e:
        return f"Error adding to queue: {e}"


@mcp.tool()
def hqplayer_get_settings() -> str:
    """Get current HQPlayer DSP settings: filters, dither/shapers, output mode, sample rate."""
    try:
        state = _hqp_state()
        refused = state.get("refused") or {}
        lines = []
        info = state.get("info") or {}
        if info:
            lines.append(f"HQPlayer: {info.get('product', '')} v{info.get('version', '')}")
            lines.append(f"Engine: {info.get('engine', '')}")
            lines.append("")

        for title, name, line in (
                ("Available filters", "filters",
                 lambda f: f"  [{f['index']}] {f['name']}"
                           + (f" — {f['description']}" if f.get("description") else "")),
                ("\nAvailable dither/shapers", "shapers", lambda s: f"  [{s['index']}] {s['name']}"),
                ("\nOutput modes", "modes", lambda m: f"  [{m['index']}] {m['name']}"),
                ("\nSample rates", "rates",
                 lambda r: f"  [{r['index']}] {hqp_atlas.rate_name(r['rate']) if r['rate'] else 'Auto'}")):
            aq.hqp_list(lines, title, state.get(name), refused.get(name, ""), line)

        return "\n".join(lines)
    except Exception as e:
        return f"Error getting settings: {e}"


@mcp.tool()
def hqplayer_set_filter(filter_name: str, slot: str = "") -> str:
    """Set HQPlayer upsampling filter by name, in the filter slot the track
    playing uses unless a slot is asked; the answer says which slot it set.

    Use hqplayer_get_settings first to see available filter names.

    Args:
        filter_name: Name of the filter to set (e.g. 'poly-sinc-gauss-xla')
        slot: HQPlayer's filter slot: '1x' (44.1 and 48 kHz sources), 'nx'
            (88.2 kHz and above) or 'both'; omitted, the slot the track
            playing uses — the next track's while nothing plays, both with an
            empty queue
    """
    try:
        aimed, said = aq.hqp_slot(slot)
        if said is not None:
            return said
        state = _hqp_state(commands=True)
        match, said = aq.hqp_pick("filter", state.get("filters"), filter_name,
                                  (state.get("refused") or {}).get("filters", ""),
                                  key=lambda f: f["name"])
        if match is None:
            return said
        # The HQPlayer screen's own path — the slot asked, else the one in
        # use, the other slot sent as HQPlayer reports it; the build it may
        # set off is watched there
        outcome = _backend_post("/api/hqplayer/filter", {"name": match["name"], "slot": aimed})
        return aq.hqp_filter_text(outcome, match["name"], match.get("description", ""))
    except Exception as e:
        return f"Error setting filter: {e}"


@mcp.tool()
def hqplayer_set_shaper(shaper_name: str) -> str:
    """Set HQPlayer dither/noise shaper by name.

    Use hqplayer_get_settings first to see available shaper names.

    Args:
        shaper_name: Name of the dither/shaper to set (e.g. 'NS9')
    """
    try:
        state = _hqp_state(commands=True)
        match, said = aq.hqp_pick("shaper", state.get("shapers"), shaper_name,
                                  (state.get("refused") or {}).get("shapers", ""),
                                  key=lambda s: s["name"])
        if match is None:
            return said
        outcome = _backend_post("/api/hqplayer/config", {"shaper": match["name"]})
        return aq.hqp_change_text(outcome, f"the dither/shaper {match['name']}",
                                  f"Dither/shaper set to: {match['name']}")
    except Exception as e:
        return f"Error setting shaper: {e}"


# =============================================================================
# CONVOLUTION & MATRIX PROFILE TOOLS
# =============================================================================

@mcp.tool()
def hqplayer_set_convolution(enabled: bool) -> str:
    """Enable or disable HQPlayer convolution engine.

    Convolution must be pre-configured in HQPlayer GUI with impulse response files.
    This tool only toggles convolution on/off during playback.

    Args:
        enabled: True to enable convolution, False to disable
    """
    try:
        _hqp_gate()
        outcome = _backend_post("/api/hqplayer/config", {"convolution": enabled})
        state = "enabled" if enabled else "disabled"
        return aq.hqp_change_text(outcome, f"convolution {'on' if enabled else 'off'}",
                                  f"Convolution {state}.")
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def hqplayer_list_matrix_profiles() -> str:
    """List all saved HQPlayer Matrix Processor profiles.

    Matrix profiles contain EQ, convolution, and channel routing settings.
    """
    try:
        state = _hqp_state()
        profiles = state.get("matrix_profiles")
        if profiles is None:
            return ("HQPlayer did not list its matrix profiles "
                    f"({(state.get('refused') or {}).get('matrix_profiles', '')}).")
        if not profiles:
            return "No matrix profiles found. Create profiles in HQPlayer GUI (Settings → Matrix → save profile name)."
        lines = [f"Available matrix profiles ({len(profiles)}):"]
        for p in profiles:
            lines.append(f"  - {p}")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def hqplayer_get_matrix_profile() -> str:
    """Get the currently active HQPlayer Matrix Processor profile name."""
    try:
        profile = (_hqp_state().get("state") or {}).get("matrix_profile")
        if profile is None:
            return "Could not get current matrix profile."
        return f"Current matrix profile: '{profile}'" if profile else "No matrix profile active (using default)."
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def hqplayer_set_matrix_profile(profile_name: str) -> str:
    """Set HQPlayer Matrix Processor profile by name.

    Use hqplayer_list_matrix_profiles first to see available profiles.
    Matrix profiles contain EQ settings, convolution filters, and channel routing.

    Args:
        profile_name: Name of the matrix profile to activate
    """
    try:
        state = _hqp_state(commands=True)
        match, said = aq.hqp_pick("profile", state.get("matrix_profiles"), profile_name,
                                  (state.get("refused") or {}).get("matrix_profiles", ""))
        if match is None:
            return said
        profile_name = match
        outcome = _backend_post("/api/hqplayer/config", {"matrix_profile": profile_name})
        return aq.hqp_change_text(outcome, f"the matrix profile '{profile_name}'",
                                  f"Matrix profile set to: '{profile_name}'")
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def hqplayer_get_dsp_state() -> str:
    """Get current HQPlayer DSP processing state.

    Returns the filter index set, shaper index, mode, convolution on/off,
    and current matrix profile. Complements hqplayer_get_settings which lists
    available options.
    """
    try:
        read = _hqp_state()
        state = read.get("state")
        if not state:
            return "Could not get DSP state from HQPlayer."

        filters = read.get("filters")
        active_filter = None if filters is None else next(
            (f for f in filters if f["index"] == state["filterNx"]), None
        )
        # The filter HQPlayer reports set (its Nx slot); State's `filter` is
        # the one its engine still runs for a moment after a change
        filter_line = f"  Filter index: {state['filterNx']}"
        if filters is None:
            filter_line += (" (its name unknown: HQPlayer did not list its filters — "
                            f"{(read.get('refused') or {}).get('filters', '')})")
        elif active_filter:
            filter_line += f" ({active_filter['name']})"
            if active_filter.get("description"):
                filter_line += f" — {active_filter['description']}"
        if filters is not None and state["filter1x"] not in (-1, state["filterNx"]):
            # The two slots apart: a 44.1/48 kHz source plays the 1x slot
            one_x = next((f["name"] for f in filters if f["index"] == state["filter1x"]), "?")
            filter_line += f"; 1x slot (44.1/48 kHz sources): {state['filter1x']} ({one_x})"

        lines = ["Current DSP state:"]
        lines.append(f"  Convolution: {'ON' if state['convolution'] else 'OFF'}")
        lines.append(f"  Matrix profile: '{state['matrix_profile']}'" if state['matrix_profile'] else "  Matrix profile: (none)")
        lines.append(filter_line)
        lines.append(f"  Active shaper index: {state['shaper']}")
        lines.append(f"  Active mode index: {state['mode']}")
        lines.append(f"  Active rate index: {state['rate']}")
        lines.append(f"  Phase invert: {'ON' if state['invert'] else 'OFF'}")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


def _hqp_assistant(tool: hqp_assistant.Tool):
    """One of hqp_assistant's six filter and modulator tools, from its table:
    the backend's route (GET /api/hqplayer/assistant/{tool}), the path the
    in-process tools take too — this process reads no atlas and asks
    HQPlayer nothing."""
    short = tool.name.removeprefix("hqplayer_")

    def call(**args) -> str:
        try:
            return _backend_get(f"/api/hqplayer/assistant/{short}", args)["text"]
        except Exception as e:
            return f"Error: {e}"
    call.__name__ = tool.name
    call.__signature__ = inspect.Signature(
        [inspect.Parameter(p.name, inspect.Parameter.KEYWORD_ONLY,
                           default=inspect.Parameter.empty if p.required else "",
                           annotation=Annotated[str, Field(description=p.description)])
         for p in tool.params], return_annotation=str)
    return call


for _tool in hqp_assistant.TOOLS:
    mcp.add_tool(_hqp_assistant(_tool), name=_tool.name, description=_tool.description)


@mcp.tool()
def generate_eq_preset(name: str, filters_json: str, description: str = "") -> str:
    """Make a parametric EQ for HQPlayer's Matrix Processor: the text the user
    pastes into its Process field, with the steps to load it.

    Use this when the user asks for EQ adjustments (de-essing, warmth, bass boost, etc.)
    that HQPlayer cannot do natively through its filter/shaper settings.

    Args:
        name: Preset name (e.g. "de-ess", "warm-vocal", "bass-boost")
        filters_json: JSON array of filter objects. Each filter has:
            - type: "peak", "lshelf", "hshelf", "hp", "lp", "notch", "ap" (all-pass), "bp" (band-pass)
            - freq: Frequency in Hz
            - gain: Gain in dB (for peak and shelf types)
            - q: Q factor (higher = narrower band). Default 0.707
            Example: [{"type":"peak","freq":6500,"gain":-3,"q":4},{"type":"hshelf","freq":9000,"gain":-2,"q":0.7}]
        description: Human-readable description of what this EQ does
    """
    from eq_generator import eq_preset              # the backend's, on sys.path
    try:
        return eq_preset(name, filters_json, description)
    except ValueError as e:
        return f"Error: {e}"


# =============================================================================
# GEAR ADVISOR (3 tools)
# =============================================================================

@mcp.tool()
def gear_advisor_report() -> str:
    """The user's audio-gear upgrade advisor report: listening axes from
    their library, plateau diagnosis of owned electronics (where money is
    measurably dead), and researched candidate transducers with delta rows
    vs owned gear. THIS is the source of truth for gear advice — never
    advise purchases from general knowledge when this data exists."""
    try:
        import json as _json
        return _json.dumps(_backend_get("/api/profile/gear/advisor", {}), ensure_ascii=False)
    except Exception as e:
        return f"Error fetching advisor report: {e}"


@mcp.tool()
def gear_system_report() -> str:
    """Deterministic pair-compatibility matrix over the user's gear park:
    SPL headroom, damping, gain staging, measured caveats and community
    pair-synergy notes, each with provenance tiers."""
    try:
        import json as _json
        return _json.dumps(_backend_get("/api/profile/gear/system", {}), ensure_ascii=False)
    except Exception as e:
        return f"Error fetching system report: {e}"


@mcp.tool()
def gear_add_candidate(brand: str, model: str, category: str) -> str:
    """Add a gear model to the user's wishlist (status 'want') and kick off
    background research: specs, community sentiment, measured caveats, and
    pair-synergy notes against the user's owned sources. The answer says
    whether the research runs now (a few minutes a model) or what it waits
    for; results appear in the Upgrade advisor and via gear_advisor_report.
    Use when the user asks to consider/compare gear
    that is not in the catalog yet. category is one of: headphones, iems,
    dac, amp, player, streamer, speakers, power_amp, preamp,
    integrated_amp, turntable, cartridge, phono_stage (cables and power
    products are not tracked — no analyzable physics). Vinyl: a low-output
    MC cartridge (Lyra-class) needs a phono stage with an MC input — add
    them together, like electrostats with energizers. For electrostatic headphones
    ALWAYS also add the energizer/amp candidates — conventional amps cannot
    drive them, and the pair research will surface which energizers the
    community actually rates for that model."""
    try:
        res = _backend_post("/api/profile/gear", {
            "brand": brand, "model": model, "category": category, "status": "want",
        })
        added = (f"{brand} {model} ({category}) is on the wishlist as 'want' "
                 f"(gear_model_id {res['gear_model_id']}). ")
        if res["research_state"] == "cached":
            return added + "It is researched already: gear_advisor_report has it."
        if res["research_state"] == "failed":
            return added + ("Its last research failed: the user can start it again with Retry on "
                            "its card. Until then there is no verdict to give on it.")
        if res["research_waits"]:
            return added + (f"Its research is queued and waits: {res['research_waits']['line']} "
                            "Tell the user what it waits for, and give no verdict on this model "
                            "until gear_advisor_report has it.")
        return added + ("Its research is under way or next in line — specs, sentiment and "
                        "pair-synergy vs the user's sources, a few minutes a model. Tell the user "
                        "the results will appear in the Upgrade advisor, and re-check "
                        "gear_advisor_report before giving verdicts on this model.")
    except Exception as e:
        return f"Error adding candidate: {e}"


# =============================================================================
# ENTRY POINT
# =============================================================================

def main():
    # stderr, never stdout: stdout is the STDIO transport. force: FastMCP set
    # a handler of its own when `mcp` was made
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, force=True,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
