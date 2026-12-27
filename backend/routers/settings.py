"""
Settings endpoints — single-roundtrip read of everything the Settings
screen needs (library stats + scan state, AI provider/model/auth/usage,
sync & P2P preferences, HQPlayer connection summary), plus PUT/POST
endpoints to mutate the user-controlled bits.

Preferences live in user_settings (JSONB K/V) so the values survive
across backend restarts and are sync-able through P2P in the future.
The scan/enrich actions are thin wrappers around the existing top-
level /scan/* and /enrich/* endpoints so the Settings UI does not
need to know about them directly.
"""

import asyncio
import json
import logging
import os
import secrets
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text

import claude_code
import codex_cli
import device_auth
import diag_node
import agent_install
import gear_research_worker
import host_channel
import library_counts
import library_watch
import model_cache
from backup import MAKING_CHANNEL
from config import settings as app_settings
from database import get_db_context
from db_pool import (Listener, AheadLock, db_execute, db_query, db_query_one, get_conn, listeners_stopped,
                     on_listen_stopped, transaction)
from desktop.node_backup import SETTLED_REPORT
from desktop.p2p import load_meter
from routers.auth import EmptyPayload, act_as_signer, boxed, signed_by
from sql_queries import ARTIST_OWNED_SET

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings", tags=["settings"])


# ============================================================
# The Library's words, carried on the page's one stream
# ============================================================
#
# Every page hears them on its /api/events connection (routers/player.py
# events_stream, player.js), as {"t": "library", "d": {"event", "data"}}
# (app-shell.js libraryWake). Until 2026-12-01 they were a stream of their
# own, /api/settings/library/stream, held by every tab beside /api/events:
# three tabs of a node held six connections — all a browser keeps to a host
# over HTTP/1.1, and the Web UI is plain HTTP (CLAUDE.md rule 8) — and every
# other request of those tabs waited in the browser, signed as it was made,
# until a stream ended; the node then refused it as stale (WEB-STREAMS-1,
# B-224). The words:
#
#   `wake` — workers (scan / enrich) mutate _scan_state / _enrich_state in
#     main.py and call notify_library_subscribers() at a meaningful
#     checkpoint; the page re-fetches what its open screen shows. A wake,
#     not a payload queue, so workers don't pay serialization cost on every
#     progress tick. Said at connect too: a page that reconnects reads what
#     it may have missed.
#   `stream` — the connection's name, {"id"}, once, at connect: what the
#     page quotes to say what this connection shows (the load, the models
#     below).
#   `guidance` — the guidance trail, at connect and whenever its set
#     of tasks changes (_GuidanceTrail).
#   `load` — the node's load as its meter published it (NOTIFY
#     sautium_load), sent only to a connection whose page said it shows the
#     load (PUT …/library/stream/load, by the name `stream` gave the
#     connection): the Sync screen, while it is open. A connection that
#     drops takes its interest with it.
#   `models` — the search models loaded and loading now
#     (model_cache.state), sent only to a connection whose page said it
#     shows an AI search (PUT …/library/stream/models): at the word, and at
#     every load's start and end and every give-back. The same word is the
#     page's search session: the scope's models are held from it to the
#     page's next word or the connection's end (MODELS-ON-DEMAND-1).
#   `claude`, `codex`, `canonization` — the AI assistant screen's words: a
#     CLI agent's install, sign-in or verdict moved, a batch of the AI
#     canonization ran. Payload-free; the screen reads GET /ai and the
#     agent's state again. Each was a stream of its own until 2026-11-30
#     (WEB-FIXES-1, B-218).
#   `hqplayer_here` — HQPlayer on this machine moved (hqp_here): a host
#     agent's answer to an HQPlayer verb, its request left, its DAC heard
#     leaving or coming back. Payload-free; the HQPlayer screen and the
#     Output picker read GET /api/host/hqplayer again (HQP-SERVICE-1).
#   `backup` — a backup's maker took the making's lock or let it go
#     (backup.MAKING_CHANNEL, any maker: the Web UI's, the weekly task, a
#     console's). Payload-free; This machine reads the host answer again,
#     whose `machine.busy` disables Stop Sautium, Restart and Turn off
#     while one is made (PI-POWER-1).
#   `console` — what the node is and the checkout the host agent said
#     last, {"kind", "folder"} (routers/host.console_place; the folder None
#     where no agent said one): at connect, and when an answer says another
#     folder. The page says a console step by it (`Sautium.consoleCommand`,
#     B-303, B-318); only a paired page hears it.
#   `phantoms` — the switches of music beyond the library (phantom_places:
#     Discover new, radio's, each place's own), whole: at connect, and when
#     the owner moves one (put_phantom_prefs). A page showing a place whose
#     value moved asks it again, redrawn only where the answer differs
#     (app-shell.js followPlaces; PHANTOM-PLACES-1, B-425).
#   `owned` — the owner's files changed: the library's own word for it
#     (library_counts.OWNED_CHANGED — the scan queue's end, its canon's
#     included; files removed; and the listener's sweep at its (re)connect;
#     FILES_ADDED — a scan under way, at its first save and each time what it
#     saved has doubled; never the canon's word that a track is now another,
#     library_counts.files_word), as a key {"key"} a page compares: at
#     connect, and at each such word — never per file of a scan. A page showing his library (Home's shelves, Discovery's
#     empty shuffle, an album or artist page) asks it again on a key it did
#     not hold, redrawn only where the answer differs (app-shell.js
#     followOwned; HOME-SCAN-1, B-542: Home showed a first scan's albums only
#     after a reload).
#   `photos` — artists wear another photo than a page was shown (routers/covers'
#     worker brought one, the owner chose, the library changed),
#     {<artist id>: <the picture's name>, or null where he wears none now}, what
#     came since the connection's last such word together. A page with an <img>
#     of one of them loads it again (app-shell.js fillPhoto) — the name in its
#     address — or, for "sleeve", what stands in for his photo.
#     Never a miss of an artist who wore none; an empty {} says that
#     more may be had than before (Commons' list came), and nothing is said at
#     connect: a page asks for what it lacks as it connects (PHOTO-FILL-1,
#     2026-12-22).
#   `outputs` — the Output scan's state (routers/player.py scan_said: the
#     scan under way, its phase and the addresses asked of the total; the
#     last one's end): at its start, each step of its count, each phase and
#     its end, whole each time — the picker draws it in place (OUTPUT-SCAN-1,
#     B-222).
#
# A page opens no stream of its own for a screen's word: it rides here by
# name, and a named word is no wake — a page acts on one only where it
# subscribed to it by name. Until 2026-11-24 every NOTIFY on
# sautium_identity and sautium_notices woke the Library too, the load meter
# said its band changes on sautium_identity, and the page asked
# GET /guidance at every wake: under any activity, a request every two
# seconds from every open page (B-138).


class _LibraryStream:
    """One connection's share of the Library's words: what it is owed, said
    from any thread (a worker, a listener), read on its own loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.evt = asyncio.Event()
        self._owed: set = set()         # the loop's alone
        self.id = secrets.token_hex(8)  # the connection's name, said to its page at connect
        self.shows_load = False         # its page's word (put_stream_load), under _library_sse_lock
        self.load_seq = 0               # ... and the number of that word: two in flight apply in order
        self.models_hold = None         # its page's search session (put_stream_models), under the same lock
        self.models_seq = 0
        self.guidance_sent = None       # the tasks of the last `guidance` said to it (the loop's alone)
        self.albums_owed: set = set()   # the albums and artists `albums` is owed for (the loop's alone)
        self.photos_owed: Dict[str, Optional[str]] = {}   # the photos `photos` is owed for (the loop's alone)

    def owe(self, kind: str) -> None:
        self.loop.call_soon_threadsafe(self._owe, kind)

    def _owe(self, kind: str) -> None:
        self._owed.add(kind)
        self.evt.set()

    def owe_albums(self, ids: set) -> None:
        self.loop.call_soon_threadsafe(self._owe_albums, ids)

    def _owe_albums(self, ids: set) -> None:
        self.albums_owed |= ids
        self._owe("albums")

    def owe_photos(self, photos: Dict[str, Optional[str]]) -> None:
        self.loop.call_soon_threadsafe(self._owe_photos, photos)

    def _owe_photos(self, photos: Dict[str, Optional[str]]) -> None:
        for artist_id, picture in photos.items():
            if picture == SLEEVE:
                self.photos_owed.setdefault(artist_id, picture)     # a photo not told of yet is more
            else:
                self.photos_owed[artist_id] = picture
        self._owe("photos")

    def take(self) -> set:
        owed, self._owed = self._owed, set()
        self.evt.clear()
        return owed


_library_streams: List[_LibraryStream] = []
_library_sse_lock = threading.Lock()


def _tell_library_streams(kind: str) -> None:
    with _library_sse_lock:
        # the load and the models are sent to the connections that asked for
        # them, no others
        streams = [s for s in _library_streams
                   if (kind != "load" or s.shows_load)
                   and (kind != "models" or s.models_hold is not None)]
    for stream in streams:
        try:
            stream.owe(kind)
        except RuntimeError:
            # Loop closed; the stream leaves the list in its generator's
            # finally block.
            continue

# What the last `models_stage` word said (tell_models_stage): made by the
# thread that moved the stage, so a page's stream reads it on the event loop
# without touching the disk or nvidia-smi
_models_stage_said: Optional[dict] = None


def tell_models_stage(said: dict) -> None:
    """A launcher's model stack moved on its way in (ml_stack): every page
    and the launcher's window are told where it is (`models_stage`). Where it
    began, ended or failed, so did what the other answers say of the models
    to come (ml_stack.coming: the Library's Analyse, Network's Pass on, the
    text rows): the Library's wake too."""
    global _models_stage_said
    before, _models_stage_said = _models_stage_said, said
    _tell_library_streams("models_stage")
    if _stage_stands(before) != _stage_stands(said):
        notify_library_subscribers()


def _stage_stands(said: Optional[dict]) -> str:
    phase = (said or {}).get("phase", "idle")
    return phase if phase == "failed" else "still" if phase in ("idle", "done") else "moving"


# What the last `console` word said (tell_console): a connect reads the
# node itself, so this is only what changed after a stream was there
_console_said: Optional[dict] = None


def tell_console(place) -> None:
    """An answer of the host agent said another checkout: every page is told
    the place its console steps are said in (`console`)."""
    global _console_said
    with _library_sse_lock:
        _console_said = place._asdict()
    _tell_library_streams("console")


# What the last `phantoms` word said (_tell_phantoms): a connect reads the
# switches themselves, so this is only what changed after a stream was there
_phantoms_said: Optional[dict] = None
_phantoms_telling = threading.Lock()


def _tell_phantoms() -> None:
    """The owner moved a switch of music beyond his library (put_phantom_prefs):
    every page is told the switches (`phantoms`), and a page showing a place
    whose value moved asks it again. The switches are read at the telling, one
    telling at a time: of two moves that overlap (two devices), the last word
    said holds both."""
    global _phantoms_said
    with _phantoms_telling:
        said = phantom_places()
        with _library_sse_lock:
            _phantoms_said = said
        _tell_library_streams("phantoms")


# How often the owner's files changed in this process (_tell_owned). The
# `owned` word's key is this process's run and that count: a page whose
# connection was down for a word hears another key at its next connect, and
# so does every page of a node started again.
_owned_run = secrets.token_hex(4)
_owned_seq = 0


def _tell_owned() -> None:
    """The library's own word that the owner's files changed
    (library_counts.OWNED_CHANGED and files_word) or that a scan under way has
    saved more of them (FILES_ADDED), on its listener's thread:
    every page is told the new key (`owned`)."""
    global _owned_seq
    with _library_sse_lock:
        _owned_seq += 1
    _tell_library_streams("owned")


def _owned_word() -> Dict[str, str]:
    return {"key": f"{_owned_run}.{_owned_seq}"}


# Past this many ids `albums` says "every one": a dump job's or a first
# sweep's round would send every page the whole library's ids.
_ALBUMS_WORD_MAX = 500


def tell_albums(ids: set) -> None:
    """The albums whose MusicBrainz credit was derived again, and the artists
    their credit named before or after (credits.AlbumCredits): each page's
    connection is sent `albums` with the ids — or `all`, past
    _ALBUMS_WORD_MAX — and an open album or artist page among them asks its
    payload again."""
    ids = set(ids) if len(ids) <= _ALBUMS_WORD_MAX else {"*"}
    with _library_sse_lock:
        streams = list(_library_streams)
    for stream in streams:
        try:
            stream.owe_albums(set(ids))
        except RuntimeError:
            # Loop closed; the stream leaves the list in its generator's
            # finally block.
            continue


# In a photo's name's place among `photos`: no photo came, but the sleeve that
# stands in for one (routers/covers' own-album), which was not here when asked
SLEEVE = "sleeve"


def tell_photos(photos: Dict[str, Optional[str]]) -> None:
    """Artists' photos that are others now (artist id -> the picture's name,
    artist_photo.name_of; None: he wears none): every page's connection is sent
    `photos`. {}: the pages ask again for the ones they miss."""
    with _library_sse_lock:
        streams = list(_library_streams)
    for stream in streams:
        try:
            stream.owe_photos(photos)
        except RuntimeError:
            # Loop closed; the stream leaves the list in its generator's
            # finally block.
            continue


# AI-canonization run: a background thread resolves the residue, its batch
# progress and the AI's reasoning said to the More→AI screen as the Library
# stream's `canonization`. Single-flight (one run at a time); state is read
# via GET /ai.
_aicanon: Dict[str, Any] = {
    "running": False, "total": 0, "processed": 0, "canonized": 0,
    "skipped": 0, "unsure": 0, "guard_rejected": 0, "errors": 0, "model": None, "items": [],
    "stopped": None,     # why a run ended before its residue did, in words
    "held": None,        # why a run waits now: the music's or the quiet hours' line (B-296)
}
_aicanon_lock = threading.Lock()


class _AiCanonAsks:
    """What was asked of the AI canon and not run yet, merged — a request is
    never lost to a run in progress or to the algorithmic canon: a run over
    the whole residue, the earliest `since` of the new-file runs, the artists
    MusicBrainz's answers woke; each with whether the owner asked for it
    (`forced`: it runs whatever the tier's switch). A run the algorithmic
    canon preempted puts its own ask back."""

    def __init__(self) -> None:
        self.full: Optional[bool] = None
        self.since: Optional[Tuple[Any, bool]] = None
        self.artists: Dict[str, bool] = {}

    def add(self, since=None, artists=None, forced=False) -> None:
        if artists:
            for a in artists:
                self.artists[a] = self.artists.get(a, False) or forced
        elif since is not None:
            if self.since is not None:
                since, forced = min(self.since[0], since), forced or self.since[1]
            self.since = (since, forced)
        else:
            self.full = bool(self.full) or forced

    def pending(self) -> bool:
        return self.full is not None or self.since is not None or bool(self.artists)

    def take(self, gate_open: bool):
        """(since, artists, forced) of the next run, or None. With the tier's
        gate closed the asks the owner did not make are dropped (their names
        stay in the residue). A run over the whole residue takes the artists
        and new files whose run would be no more the owner's than it."""
        if not gate_open:
            self.full = self.full or None
            self.since = self.since if self.since and self.since[1] else None
            self.artists = {a: f for a, f in self.artists.items() if f}
        if self.full is not None:
            forced, self.full = self.full, None
            if self.since is not None and self.since[1] <= forced:
                self.since = None
            self.artists = {a: f for a, f in self.artists.items() if f > forced}
            return None, None, forced
        if self.since is not None:
            (since, forced), self.since = self.since, None
            return since, None, forced
        for forced in sorted(set(self.artists.values()), reverse=True):
            ids = sorted(a for a, f in self.artists.items() if f == forced)
            for a in ids:
                del self.artists[a]
            return None, ids, forced
        return None


_aicanon_asks = _AiCanonAsks()
# Names an owner's run left waiting for MusicBrainz's answers: their arrival
# runs them as that run would have, whatever the tier's switch (written as
# each name goes waiting, in memory: after a restart such a name is the
# residue's again, for the next run). A pick the owner applied that waits
# lands whatever the switch, with no model (_owner_picks_spawn), read off the
# memo (canon.ai_canon.approved_artists), restarts and all.
_aicanon_owed: set = set()


def resume_deferred_aicanon() -> None:
    """The algorithmic canon let go (canon.on_algo_released), on its
    caller's thread: what was asked meanwhile runs — the gate is read off
    that thread."""
    with _aicanon_lock:
        if _aicanon["running"] or not _aicanon_asks.pending():
            return
    threading.Thread(target=_aicanon_next, daemon=True).start()


def _aicanon_next() -> bool:
    """Start the next asked run when none goes and the algorithmic canon
    does not hold; True if one started."""
    from canon import ai_should_yield
    gate = _aicanon_gate()
    with _aicanon_lock:
        # Under the lock the release's callback takes: the algorithmic
        # canon letting go after this read finds the asks here
        if _aicanon["running"] or ai_should_yield():
            return False
        nxt = _aicanon_asks.take(gate)
        if nxt is None:
            return False
        _aicanon_started()
    _aicanon_spawn(nxt)
    return True


def _aicanon_gate() -> bool:
    """The tier's gate for the asks queued: read only when there are any (an
    ask made after this read passed the gate when it was made)."""
    with _aicanon_lock:
        if not _aicanon_asks.pending():
            return True
    return _aicanon_should_run()


def _aicanon_should_run() -> bool:
    """Whether an event trigger (dump load / scan) may auto-start AI canon: a
    provider is authed AND the tier is enabled (free default On, paid Off unless
    the user opted in). The dump presence is enforced inside ai_canonize_stream."""
    st = _ai_state(picks=False)
    c = st.get("canonization") or {}
    # also defer to a dump op's data phases (mb_load_active) — AI must not read a
    # half-loaded dump (the dump's own post-load AI trigger fires in its
    # 'canonicalizing' phase, where mb_load_active is already False).
    return bool(c.get("available")) and bool(c.get("enabled")) and not mb_load_active()


def start_aicanon_job(since=None, *, force: bool = False, artists=None) -> bool:
    """Ask for an AI-canon run: `since` scopes to new-file artists
    (post-scan), `artists` to the ids MusicBrainz's answers woke
    (main._register_mb_wakers), neither the whole residue. `force` bypasses
    the enabled/provider gate (the UI 'Run now'); event triggers pass
    force=False so a paid/disabled tier stays quiet, but the names an
    owner's run left waiting run as it would have, and the picks he applied
    that wait on `artists` land with no model (a run lands them first where
    the tier runs). Single-flight: asked while a run goes or the
    algorithmic canon holds, it is merged into what runs next
    (_AiCanonAsks). Returns True if a run was started now."""
    from canon.ai_canon import approved_artists
    with _aicanon_lock:
        owed = {a for a in (artists or ()) if a in _aicanon_owed}
        _aicanon_owed.difference_update(owed)
    if not force and not _aicanon_should_run():
        if artists:
            # The waiters are gone either way: the count on screen changes
            _tell_library_streams("canonization")
            land = approved_artists(artists)
            if land:
                _owner_picks_spawn(land)
        if not owed:
            return False
        artists = sorted(owed)
    with _aicanon_lock:
        if artists:
            for a in artists:
                _aicanon_asks.add(artists=[a], forced=force or a in owed)
        else:
            _aicanon_asks.add(since=since, forced=force)
    if _aicanon_next():
        return True
    _tell_library_streams("canonization")
    return False


def _land_owner_picks(artists: list) -> None:
    """The picks the owner applied that wait on `artists`, landed with no
    model and no run (canon.ai_canon.land_approved): the tier's switch is
    off, his word is not."""
    from canon.ai_canon import land_approved
    try:
        if land_approved(artists):
            library_counts.moved()
    except Exception:
        logger.exception("ai_canon: the owner's applied picks did not land")
    finally:
        _tell_library_streams("canonization")


def _owner_picks_spawn(artists: list) -> None:
    threading.Thread(target=_land_owner_picks, args=(artists,), daemon=True).start()


def _aicanon_started() -> None:
    """Under _aicanon_lock: a run starts, its counts at zero (the reasoning
    log carries on: a woken run never wipes the owner's)."""
    _aicanon.update(running=True, total=0, processed=0, canonized=0, skipped=0, unsure=0,
                    guard_rejected=0, errors=0, stopped=None)


def _aicanon_spawn(run) -> None:
    threading.Thread(target=_aicanon_worker, args=run, daemon=True).start()
    _tell_library_streams("canonization")


def _aicanon_worker(since=None, artists=None, forced: bool = False) -> None:
    from canon import ai_should_yield
    from canon.ai_canon import ai_canonize_stream, land_approved
    log = logging.getLogger(__name__)

    def owe(artist_id: str) -> None:
        with _aicanon_lock:
            _aicanon_owed.add(artist_id)

    def held(line: Optional[str]) -> None:
        # The run's hold began, changed its reason or ended: the strip says it
        with _aicanon_lock:
            _aicanon["held"] = line
        _tell_library_streams("canonization")

    ended = False
    try:
        while True:
            try:
                # The owner's applied picks first: his word needs no model
                if land_approved(artists):
                    library_counts.moved()
                    _tell_library_streams("canonization")
                for ev in ai_canonize_stream(dry_run=False, since=since, artists=artists,
                                             on_wait=owe if forced else None, said=held):
                    with _aicanon_lock:
                        if ev["event"] == "start":
                            _aicanon.update(running=True, total=ev["total"], model=ev.get("model"))
                        elif ev["event"] == "batch":
                            library_counts.moved()
                            _aicanon.update(processed=ev["processed"], canonized=ev["canonized"],
                                            skipped=ev["skipped"], unsure=ev["unsure"],
                                            guard_rejected=ev["guard_rejected"], errors=ev["errors"])
                            # newest first, keep a bounded reasoning log for the UI
                            _aicanon["items"] = (ev["items"] + _aicanon["items"])[:80]
                        elif ev["event"] == "done":
                            _aicanon["stopped"] = ev.get("stopped") or ev.get("skipped")
                            if ev.get("yielded"):
                                # Asked again when the algorithmic canon lets go
                                _aicanon_asks.add(since=since, artists=artists, forced=forced)
                                _aicanon["stopped"] = ("the algorithmic canon came first; "
                                                       "the run goes on when it ends")
                    _tell_library_streams("canonization")
            except Exception:
                log.exception("ai_canon run failed")
                with _aicanon_lock:
                    _aicanon["stopped"] = "the run failed; the node's log says why"
            # The run ends under the lock an ask and the algorithmic canon's
            # release take: whatever is asked after this read starts a run of
            # its own, never one left to a worker already past it.
            gate = _aicanon_gate()
            with _aicanon_lock:
                nxt = None if ai_should_yield() else _aicanon_asks.take(gate)
                if nxt is None:
                    _aicanon["running"] = False
                    ended = True
                    break
                _aicanon_started()
            _tell_library_streams("canonization")
            since, artists, forced = nxt
    finally:
        if not ended:
            with _aicanon_lock:
                _aicanon["running"] = False
        _tell_library_streams("canonization")


# /api/events subscribers waiting for a fresh notices snapshot. Registered
# by the multiplexed stream in routers/player.py; woken by the
# sautium_notices NOTIFY (api_cooldown arm/clear, the launcher's slice
# cycle, the music folder's state changing) through the sync listener above.
_notice_sse_clients: List[Tuple[asyncio.Event, asyncio.AbstractEventLoop]] = []
_notice_sse_lock = threading.Lock()


def notices_sse_register(evt, loop) -> None:
    with _notice_sse_lock:
        _notice_sse_clients.append((evt, loop))


def notices_sse_unregister(evt, loop) -> None:
    with _notice_sse_lock:
        try:
            _notice_sse_clients.remove((evt, loop))
        except ValueError:
            pass


def notify_notice_subscribers() -> None:
    with _notice_sse_lock:
        for evt, loop in list(_notice_sse_clients):
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                continue


# /api/events subscribers of this node's identity state (the worker's
# p2p.identity; NOTIFY sautium_identity): Friends and every chat header say
# why nothing connects while the node has no identity it can use.
_identity_sse_clients: List[Tuple[asyncio.Event, asyncio.AbstractEventLoop]] = []
_identity_sse_lock = threading.Lock()


def identity_sse_register(evt, loop) -> None:
    with _identity_sse_lock:
        _identity_sse_clients.append((evt, loop))


def identity_sse_unregister(evt, loop) -> None:
    with _identity_sse_lock:
        try:
            _identity_sse_clients.remove((evt, loop))
        except ValueError:
            pass


def notify_identity_subscribers() -> None:
    with _identity_sse_lock:
        for evt, loop in list(_identity_sse_clients):
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                continue


def identity_event() -> Dict[str, Any]:
    """This node's identity as the worker, or the making of its key before
    it (device_auth._publish_birth, _say_key_made), last published it:
    its status and detail, the lottery's progress, the time its key takes
    while one is being made (`expected_s`), and whether the account's
    email is verified — the other way to an identity, offered beside a proof
    that is still being mined or waits for memory. No status while
    nothing was ever published (no account yet). `support_known`: what a
    node with no identity can still reach (routers.p2p.support_known)."""
    from routers.p2p import support_known
    state = _read("p2p.identity") or {}
    row = db_query_one("SELECT email_verified FROM user_profile WHERE id = 1")
    return {"status": state.get("status"), "detail": state.get("detail"),
            "attempts": state.get("attempts"), "p_done": state.get("p_done"),
            "expected_s": state.get("expected_s"),
            "email_verified": bool(row and row.get("email_verified")),
            "support_known": support_known()}


def _identity_row() -> Dict[str, Any]:
    """The worker's state as Network's Identity row shows it."""
    from routers.p2p import support_known
    return {**(_read("p2p.identity") or {}), "support_known": support_known()}


def notify_library_subscribers() -> None:
    """Thread-safe Library wake of every page's stream.
    Workers call this after start / phase transition / completion. What
    moved may be something the guidance trail reads: it is computed again."""
    _tell_library_streams("wake")
    _guidance.moved()


class _GuidanceTrail:
    """The guidance trail (_guidance_state) as the pages hear it (the Library's words).

    One thread computes it, once for every stream, whenever something it
    reads moved — a Library wake, the node's identity, the notices, a
    listener's stop (db_pool.listen_stopped, said in-process) — and the
    streams are told only when the set of tasks changed. With no page open
    nothing is computed; the first connection after such a gap moves it
    (open_library_stream), and a connect is told what it said last (a
    process's first page computes). The routes that answer with the trail
    compute it through here too, under the same lock: computations never overlap, so a later one
    read later state, and `seq` orders every answer a page gets — on its
    stream, to its first read, to a "seen" — whichever arrives first. `run`
    names this process: a node started again counts from one."""

    # Workers report in bursts (an enrichment's first second holds a dozen
    # progress wakes, a scan several a second): one computation serves a
    # burst — the page's own 200 ms fan-out did this while it asked.
    PACE_S = 0.2

    def __init__(self) -> None:
        self._lock = AheadLock(threading.Lock())     # the player's stream opens with an answer
        self._moved = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._id = secrets.token_hex(4)
        self._seq = 0
        self.said: Optional[Dict[str, Any]] = None      # the answer of the last change

    def moved(self) -> None:
        self._moved.set()

    def compute(self) -> Dict[str, Any]:
        with self._lock:
            tasks = _guidance_state()["tasks"]
            self._seq += 1
            answer = {"tasks": tasks, "faults": [t for t in tasks if t in _GUIDANCE_FAULTS],
                      "seq": self._seq, "run": self._id}
            if self.said is None or self.said["tasks"] != tasks:
                self.said = answer
                _tell_library_streams("guidance")
            return answer

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="guidance-trail")
        self._thread.start()

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is None:
            return
        self._stop.set()
        self._moved.set()
        thread.join(2.0)

    def _run(self) -> None:
        while True:
            self._moved.wait()
            if self._stop.is_set():
                return
            self._moved.clear()
            with _library_sse_lock:
                listened = bool(_library_streams)
            # With no page open nobody is told: the next connection moves it
            if listened:
                try:
                    self.compute()
                except Exception:
                    logger.exception("The guidance trail was not computed; the next wake computes it")
            if self._stop.wait(self.PACE_S):
                return


_guidance = _GuidanceTrail()


def _claude_signin_changed(signed_in: bool) -> None:
    """The Claude Code verdict flipped — a refused call, a completed
    sign-in, a look: the AI screen, the notices set and the guidance
    trail (woken with the notices) all read it."""
    _tell_library_streams("claude")
    db_execute("NOTIFY sautium_notices")


def _codex_signin_changed(signed_in: bool) -> None:
    """The Codex verdict flipped — same readers as Claude Code's."""
    _tell_library_streams("codex")
    db_execute("NOTIFY sautium_notices")


def _claude_fetch_moved() -> None:
    """The image's fetch of Claude Code began, went on or ended: the AI
    screen shows it, and at its end the gear queue has someone to ask."""
    _tell_library_streams("claude")
    if not agent_install.snapshot()["installing"]:
        gear_research_worker.assistant_changed()


claude_code.auth.on_change(_claude_signin_changed)
codex_cli.auth.on_change(_codex_signin_changed)
agent_install.on_change(_claude_fetch_moved)


def _version_refused(agent: str):
    def report(refusal: dict) -> None:
        """Support diagnostics: the onset of a vendor's refusal of a CLI's
        version — the CLI and two version numbers, nothing of the call."""
        from desktop.p2p import diag_events
        with get_conn() as conn:
            diag_events.record(conn, "agent.version_refused",
                               {"agent": agent, "version": refusal["version"],
                                "minimum": refusal["minimum"]})
    return report


claude_code.auth.on_version_refused(_version_refused("claude"))
codex_cli.auth.on_version_refused(_version_refused("codex"))


# Sync DB listener: bridge between what another process says (the
# launcher's P2PManager, a CLI) or another thread of this one, and the
# pages. Each channel wakes the readers of what changed, and no others:
#
#   (a sync's end, sautium_sync_done, and an import's records,
#   sautium_library, are library_counts' words: its listener marks the
#   Library's figures moved, then wakes the Library)
#   sautium_identity — the node's network state for its pages (identity
#     proof progress, the reachability verdict, what Support knows, the
#     Support row's moments, the account's email verified): the identity
#     subscribers of /api/events.
#   sautium_notices — a condition began or ended: the notices subscribers
#     of /api/events.
#   sautium_load — the load meter's band change, with its snapshot
#     (desktop/p2p/load_meter.message): the Library's word `load`, to the
#     connections whose page shows the load.
#   sautium_hours — the person's quiet hours or wait after the music moved
#     outside this process (a life merge): resolved again (quiet_changed).
#
# The guidance trail reads the identity state and the notices, so those two
# also have it computed again; a page hears of it only when its set changed.
# Same NOTIFY pattern used by chat (routers/p2p.py); no polling.

_load_said: Optional[Dict[str, Any]] = None     # the snapshot last heard (or read, _load_now)
_load_lock = threading.Lock()


def _load_now() -> Dict[str, Any]:
    """The node's load as last said — and, while no band change was heard
    yet (a node at rest since this start), as its meter stored it."""
    global _load_said
    with _load_lock:
        if _load_said is None:
            _load_said = {"load": _read("p2p.load"), "gate": _gate_snapshot()}
        return _load_said


def _on_sync_notify(notifies: list) -> None:
    global _load_said
    channels = {note.channel for note in notifies}
    if "sautium_notices" in channels:
        notify_notice_subscribers()
        _guidance.moved()
    if "sautium_identity" in channels:
        notify_identity_subscribers()
        _guidance.moved()
    if "sautium_internet" in channels:
        # Launcher mode: what its P2P hears of the internet (p2p_manager)
        import seed_import
        seed_import.internet_answers()
    if load_meter.HOURS_CHANNEL in channels:
        quiet_changed()
    if MAKING_CHANNEL in channels:
        _tell_library_streams("backup")
    loads = [note.payload for note in notifies if note.channel == load_meter.CHANNEL]
    if loads:
        said = json.loads(loads[-1])
        with _load_lock:
            _load_said = said
        _tell_library_streams("load")


# A sync's end and an import's records wake the pages through library_counts'
# listener, which marks the Library's figures moved first
_sync_listener = Listener("sync-sse-listener",
                          ("sautium_identity", "sautium_notices", "sautium_internet",
                           load_meter.CHANNEL, load_meter.HOURS_CHANNEL, MAKING_CHANNEL),
                          _on_sync_notify)


def _listen_stopped_said() -> None:
    """A listener of this process stopped (db_pool.listen_stopped): This
    machine reads its state again, and the trail, which leads to its
    restart, is computed again. Told in-process — the sync listener's own
    stop among them."""
    _tell_library_streams("listeners")
    _guidance.moved()


on_listen_stopped(_listen_stopped_said)


def start_sync_listener() -> None:
    _sync_listener.start()
    library_counts.subscribe(_tell_owned, (*library_counts.OWNED_CHANGED, library_counts.FILES_ADDED),
                             library_counts.files_word)
    library_counts.start()
    _guidance.start()


def stop_sync_listener() -> None:
    _guidance.stop()
    library_counts.stop()
    _sync_listener.stop()


# ============================================================
# Preference keys + defaults (single source of truth)
# ============================================================

# user_settings JSONB stores one row per key, value can be any JSON.
# Defaults are returned to the UI when the row is missing so first-
# run users get a sensible Settings screen with no prior writes.
_DEFAULTS: Dict[str, Any] = {
    "sync.p2p_enabled":          True,
    # "Pass on what this node holds": the serving side of sharing — the peer
    # routes, what /health says, the LAN beacon, the DHT's tail, the carry
    # this node offers (routers/sync.serving_enabled). Off, the node still
    # asks and takes. On by default on every node, a node born Nano included
    # since 2026-11-22 (one born before keeps the off its birth wrote); the
    # row is shown only where it is off or the node is Nano.
    "sync.pass_on":              True,
    "sync.auto_interval_min":    30,
    # Size of the rare-artist DHT announce tail (0/null = node key only).
    # 150 = half the traversal lane (dht_service MIN_ANNOUNCE_SPACING): a
    # pass refreshes every key inside one DHT entry lifetime with the
    # rare-artist search taking the other half. Announced only under the
    # network-size verdict (p2p.rare_mode, desktop/p2p/network_size.py).
    "sync.announce_limit":       150,
    # Foreign TRACKS whose audio analysis this node will hold on other
    # peers' behalf (push-seeding). A node behind CGNAT cannot be pulled
    # FROM, so its own analysis only reaches the network if somebody
    # carries it. ~46 KB per track measured; 0/null = don't carry.
    # Mirrored by sync_queries.CARRY_DEFAULT_BUDGET (the launcher's sync
    # server reads user_settings directly and needs the same fallback) —
    # keep in step.
    "sync.carry_limit":          2000,
    "enrichment.background_enabled": True,
    # Relay for others (Phase D): a reachable non-lite node announces
    # Sautium-cap:relay and carries wake subscriptions + live forwards for
    # CGNAT-bound strangers (voucher-authorized). Traffic is chat frames —
    # tiny; the default is on because a relay layer that nobody opts into
    # never cold-starts.
    "p2p.relay_enabled": True,
    # Owned tracks whose analysis arrived over P2P: False = keep the
    # imported copy (no GPU re-spend on tracks that already work), True =
    # re-derive first-hand from the local file (matches this rip exactly,
    # makes the node an author for those tracks, and is the network's
    # poison detector). Read by embeddings.py / audio_analysis.py pending
    # queries.
    "enrichment.reanalyze_imported": False,
    # The re-read of old tracks was started by the owner and is not through
    # (reread.py): written by his start and his stop, and at its end
    "enrichment.reread": False,
    # "Lyrics for the whole library": the background asks LRCLIB for every
    # owned track's text. Off, a text is asked only when a track plays or is
    # opened (lrclib.ask; the owner's decision of 2026-12-11, LYRICS-2):
    # LRCLIB learns what is played, not the library.
    "enrichment.lyrics_whole_library": False,
    # "Wait after the music": the background's model passes and the similar
    # artists' round (never a person's analysis run) begin this many minutes after HQPlayer here last stopped or
    # paused — one of AFTER_MUSIC_CHOICES, 0 at once; None = the profile's
    # (after_music_by_default: 30 with no accelerator, at once with one).
    # The person's (B-417, his word of 2026-12-12): read through
    # after_music_min(), said to the switch by tail_changed()
    "enrichment.after_music_min": None,
    # "Recognise instruments": the instrument pass (the AST+PaSST tagger,
    # after the sonic pass) and the tagging of streams. None = never set,
    # so the profile answers (HardwareProfile.instruments_by_default: on for
    # full and standard, off for lite, where the tagger costs ~19 s per
    # minute of audio on a Pi) — read through instruments_on(). Off computes
    # none and removes nothing (sign() still seals what the node made
    # earlier, after a shed): the node still pulls, serves and carries the
    # instruments other nodes made.
    "enrichment.instruments":    None,
    # The phantom layer — albums and tracks the owner does not have (MB
    # discographies, Last.fm neighbours), browsable and streamable next to
    # the library ("Discover new", More › Beyond your library). Its size is
    # the OWNER's call, never the hardware profile's: on = keep minting,
    # off = nothing new is minted, nothing streams and no place shows it
    # (phantoms_shown), while what exists stays. Removal is the explicit
    # Settings action (POST /phantoms/prune) — no startup job ever drops it.
    "discovery.phantom_layer":   True,
    # "Radio and Play similar": off, they are the owner's own tracks alone;
    # on, they mix in streamed ones — the demo channel's one listen
    # included. Moot
    # while Discover new is off. Off by default for every node (the owner,
    # 2026-11-22, QUEUE-STREAM Q12).
    "radio.streamed":            False,
    # The places music beyond the library shows in (PHANTOM_PLACES), each the
    # owner's own switch under Discover new (PHANTOM-PLACES-1, B-425): on,
    # the place mixes it in with his own; off, it lists his own alone, filled
    # from his library. On by default, which is what every place did before
    # its switch. Radio and Play similar keep theirs of before
    # (`radio.streamed`); listening history and the queue are his own acts
    # and have none. A place's switch decides what it shows, never what the
    # node adds or keeps: that is Discover new's.
    "phantoms.favourite_artists": True,    # Home
    "phantoms.recommendations":   True,
    "phantoms.similar_tracks":    True,    # Now Playing
    "phantoms.similar_artists":   True,    # an artist's page
    "phantoms.missing_albums":    True,
    "phantoms.popular_tracks":    True,
    "phantoms.similar_albums":    True,    # an album's page
    "phantoms.genre_artists":     True,    # a genre's page
    "phantoms.discovery":         True,    # Discovery's search and MusicBrainz
    "phantoms.assistant":         True,    # the assistant's tools and prompt
    # "AI models on this machine" (hardware_profile.MODELS_SETTING): off, the
    # node loads no model and analyses nothing — the state a small board is
    # born with (db_migrate's birth preset). Read once at the process's
    # start, so a change takes a restart; never read through _read by the
    # profile, which must not import this module.
    "compute.models":            True,
    # "Models in memory" (hardware_profile.MODELS_KEPT_SETTING): true, the
    # models stay loaded; false, each loads for the work that needs it and
    # is given back at that work's end. None = the profile's
    # (models_kept_by_default): kept on full and standard, when needed on
    # lite. Applies at once (PUT /hardware/models/kept).
    "compute.models_kept":       None,
    # Quiet hours (QUIET-PI-1): the heavy background passes wait inside them
    # as they wait for the music (load_meter.QuietHours). Whether this
    # machine keeps them — None = the profile's (quiet_by_default: kept
    # where the models run on the CPU) — and the hours: a start hour and a
    # length in the IANA zone the person's browser named when they set them
    # (none yet: the machine's own)
    "quiet.enabled":             None,
    "quiet.window_start":        23,
    "quiet.window_hours":        9,
    "quiet.window_zone":         None,
    # Provider/model default to None so the first-run UI shows
    # "Not selected" instead of pretending Claude is picked when the
    # wizard offered an explicit "no AI" option. An install-time pick
    # (the wizard's, compose's) lands in the row once, at the first boot
    # without one — seed_ai_provider_from_env().
    "ai.provider":               None,
    "ai.model":                  None,
    "ai.api_key":                None,
    # HQPlayer connection — env defaults still apply at first boot;
    # user_settings overrides them on PUT /api/settings/hqplayer.
    "hqplayer.host":             None,
    "hqplayer.port":             None,
    # Artist-screen Albums block sort. release_year is the default;
    # other valid values: time_listened, popularity, recently_added,
    # a_z. UI exposes this through a bottom-sheet picker on the
    # Albums section header.
    "albums.sort":               "release_year",
    # The language this node speaks. None = never chosen, so the machine
    # answers instead (desktop/os_locale.py) and keeps answering after the
    # owner switches the system language. A value here is a human's explicit
    # choice and always wins — nothing auto-detected is ever written back.
    "ui.language":               None,
    # last sync metadata — written by the sync runner when a cycle
    # completes; surfaced in the "Last sync · N new items" row.
    "sync.last_at":              None,
    "sync.last_items_received":  None,
    "p2p.identity":              None,   # {status, detail, method, attempts, difficulty, p_done, …}
    "p2p.load":                  None,   # {profile, ceiling, cpu_frac, headroom, dormant, playback, pace, …}
    "p2p.gate_mode":             "shadow",   # off | shadow | enforce — arming is a release decision
    # Support diagnostics (P2P_NETWORK.md § "Support diagnostics"): the
    # node answers the master's signed warrants with a boxed bundle and
    # sends content-free event reports on its own. Silent by design, so
    # the switch is here and the "Support" row says what went out when.
    "support.diagnostics_enabled": True,
    "support.last_report_at":    None,
    "support.last_bundle_at":    None,
    # MusicBrainz local dump — optional auxiliary layer for artist
    # canonicalization. version/last-update written by the loader.
    "musicbrainz.auto_update":   False,
    "musicbrainz.last_update_at": None,
    "musicbrainz.last_check":    None,   # {at, outcome} of the last nightly check
    # ListenBrainz statistics dump — the listening-statistics layer (CC0),
    # same opt-in shape. version written by the loader
    # (listenbrainz.db_version), status by the slice cycle (lb_slice.status).
    "listenbrainz.auto_update":   False,
    "listenbrainz.last_update_at": None,
    "listenbrainz.last_check":    None,
    # Sautium's listens submitted to the person's ListenBrainz account
    # (listenbrainz_submit) — the person's switch alone, off until they tick
    # it; it sends nothing without a token ListenBrainz validated
    "listenbrainz.submit":        False,
    # The night's window both dumps update in (dump_job.NightlyCheck): the
    # start hour, the length in hours, and the IANA zone the person's browser
    # named when they set it — none: the machine's own local time. A start
    # never set opens at the quiet hours' end where the node keeps them,
    # else at 03:00 (dump_job.WINDOW_DEFAULT_START)
    "dumps.window_start":        None,
    "dumps.window_hours":        4,
    "dumps.window_zone":         None,
    # AI canonicalization (the judgment tier). null = use the computed default
    # (On when the AI provider is free/subscription, Off when it's a paid API key).
    "ai.canonization_enabled":   None,
    # Playback output selection (Output picker). null type = legacy resolution:
    # HQPlayer when an endpoint is configured, otherwise no active output.
    "output.type":               None,   # 'hqplayer' | 'local' | 'dlna'
    "output.local_device":       None,   # "{hostapi}::{device name}"
    "output.local_exclusive":    False,  # WASAPI exclusive / bit-perfect claim
    "output.dlna_renderer":      None,   # {udn, location, name} of the picked renderer
    # Stream quality for DLNA / This device (browser) — outdoor bandwidth
    # saving. Lossless is the default and the everyday mode; the Opus tiers
    # are a deliberate metered-connection choice. HQPlayer / local always
    # lossless (they never carry the quality param into the media URL).
    "output.stream_quality":     "lossless",   # lossless | opus_192 | opus_96
    # Guidance trail (see _guidance_state): set once the owner has been
    # taken to the Audio output picker, whatever they chose there.
    "guidance.audio_output_seen": False,
    "guidance.this_node_seen":    False,
    # The preset a node was born with (db_migrate._apply_birth_preset), a
    # fact kept for the trail's one-time "this node" mark; None on a node
    # born with none
    "node.birth_preset":          None,
    "guidance.hqp_library_seen":  None,    # the HQPlayer address whose library block was shown
    # The Last.fm and ListenBrainz block was shown, or an account of it disconnected
    "guidance.listening_accounts_seen": False,
}


PHANTOM_PLACES = tuple(key.split(".", 1)[1] for key in _DEFAULTS if key.startswith("phantoms."))


def _read(key: str) -> Any:
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": key})
    if row is None:
        return _DEFAULTS.get(key)
    return row.get("value")


_PHANTOM_KEYS = ["discovery.phantom_layer", "radio.streamed", *(f"phantoms.{p}" for p in PHANTOM_PLACES)]


def phantom_places() -> Dict[str, Any]:
    """The switches of music beyond the owner's library, in one read:
    Discover new (`enabled`), radio's, each place's own (`places`, his
    wish) and what each place shows (`shown`: its wish while Discover new
    is on, the one rule — phantoms_shown). What the screen draws and the
    `phantoms` word says."""
    stored = {r["key"]: r["value"] for r in db_query(
        "SELECT key, value FROM user_settings WHERE key = ANY(%(k)s)", {"k": _PHANTOM_KEYS})}
    on = lambda key: bool(stored.get(key, _DEFAULTS[key]))
    enabled = on("discovery.phantom_layer")
    places = {p: on(f"phantoms.{p}") for p in PHANTOM_PLACES}
    return {"enabled": enabled, "radio_streamed": on("radio.streamed"), "places": places,
            "shown": {p: enabled and wish for p, wish in places.items()}}


def phantoms_shown(place: str, said: Optional[Dict[str, Any]] = None) -> bool:
    """Whether `place` (PHANTOM_PLACES) shows music beyond the owner's
    library — Discover new and the place's own switch both on — read at
    each request, as radio reads its switch at each batch; `said`, the
    switches read already."""
    return (said or phantom_places())["shown"][place]


def instruments_on() -> bool:
    """Whether this node recognises instruments: the owner's switch, or the
    profile's value while it was never set — and never on a node without
    the ML stack."""
    import hardware_profile
    profile = hardware_profile.resolve()
    value = _read("enrichment.instruments")
    if value is None:
        return profile.instruments_by_default
    return profile.ml_available and bool(value)


def _instruments_to_come() -> bool:
    """The same switch on a node whose models are on their way in
    (ml_stack.coming): the owner's, or the value of the tier they make."""
    import ml_stack
    value = _read("enrichment.instruments")
    return bool(value) if value is not None else ml_stack.state()["tier"] in ("full", "standard")


def lyrics_whole_library_on() -> bool:
    """Whether the background fetches the whole library's lyrics: the
    owner's switch, off unless he turns it on."""
    return bool(_read("enrichment.lyrics_whole_library"))


AFTER_MUSIC_CHOICES = (0, 10, 30, 60)


def after_music_min() -> int:
    """The wait after the music, in minutes: the person's choice, or the
    profile's while it was never set."""
    value = _read("enrichment.after_music_min")
    if value is None:
        import hardware_profile
        return hardware_profile.resolve().after_music_by_default
    return int(value)


def tail_changed() -> None:
    """The wait after the music as this node keeps it now, said to the
    switch (load_meter.Listening.set_tail): every hold that waits for it
    reads it at once, and the background loop hears it. Its line says the
    end in the person's zone, the quiet hours' (none: the machine's)."""
    load_meter.listening.set_tail(after_music_min() * 60, _read("quiet.window_zone"))


def quiet_on() -> bool:
    """Whether this machine keeps quiet hours: the owner's switch, or the
    profile's value while it was never moved."""
    import hardware_profile
    value = _read("quiet.enabled")
    if value is None:
        return hardware_profile.resolve().quiet_by_default
    return bool(value)


def _quiet_hours_set() -> load_meter.Window:
    """The hours as the person set them, kept or not: "Ends at" is an hour
    of the clock, the night the clocks change too."""
    return load_meter.Window(int(_read("quiet.window_start")), int(_read("quiet.window_hours")),
                             _read("quiet.window_zone"), ends_by_clock=True)


def quiet_window() -> Optional[load_meter.Window]:
    """The quiet hours this node keeps, or None while it keeps none."""
    return _quiet_hours_set() if quiet_on() else None


def models_kept() -> bool:
    """Whether the models stay in memory: the owner's choice, or the
    profile's while it was never made."""
    import hardware_profile
    value = _read(hardware_profile.MODELS_KEPT_SETTING)
    if value is None:
        return hardware_profile.resolve().models_kept_by_default
    return bool(value)


_WRITE = """
    INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
    ON CONFLICT (key) DO UPDATE
        SET value = EXCLUDED.value,
            updated_at = CURRENT_TIMESTAMP
        WHERE user_settings.value IS DISTINCT FROM EXCLUDED.value
    RETURNING key
"""


# A value only where none is stored (no row, or JSON null); the row when written
_WRITE_IF_NONE = """
    INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
    ON CONFLICT (key) DO UPDATE
        SET value = EXCLUDED.value,
            updated_at = CURRENT_TIMESTAMP
        WHERE user_settings.value = 'null'::jsonb
    RETURNING key
"""


def _write(key: str, value: Any) -> bool:
    """A setting's value; `updated_at` moves only when the value does — it is
    when the owner last changed it (the support switch's rule reads it,
    desktop/p2p/diag_events.SWITCH_ALLOWS), and a tab re-sending a value
    changes nothing. Whether the stored value moved."""
    return db_execute(_WRITE, (key, json.dumps(value))) is not None


# ============================================================
# MusicBrainz local dump (optional auxiliary layer)
# ============================================================

# One background job per dump family (backend/dump_job.py): in-memory
# progress surfaced in the Library payload, woken over the shared library
# SSE channel; jobs of both families run one at a time on one worker.
import dump_common
from dump_job import DumpBusy, DumpJob, InsufficientDisk, NightlyCheck, StillCancelling


def _mb_post_load(job: DumpJob, result: Dict) -> None:
    """The loaded dump made every owned artist canon-pending (the marker's
    transaction clears their watermark — mb_dump_load._full_load; a refresh
    to a newer dump too) — canonicalize now so the EXISTING library gets
    MBIDs + RG titles without waiting for a re-scan."""
    job.set_phase("canonicalizing", "Canonicalizing library (MusicBrainz)…")
    # The dump tables exist only now — re-evaluate the data source so this
    # process (which may have started dump-less, LOCAL_DUMP=False) actually
    # canonicalizes instead of silently skipping. No backend restart needed.
    import mb_backend as mb
    mb.refresh()
    from canon.content import canonicalize_pending
    from canon import algo_canon
    canon = {}
    job.music()   # before the canon's lock, never under it (LISTEN-YIELD-1)
    with algo_canon() as _ok:   # priority over AI; dump lock already released here
        if _ok:
            canon = canonicalize_pending()
            # A fresh dump may expose release groups the cascade could not
            # reach, and its version is in every residue abstention's digest:
            # the residue is asked again whole.
            from canon.content import distill_album_residue
            canon["album_residue_bound"] = distill_album_residue(dry_run=False).get("bound", 0)
    logger.info(f"Post-load MB canon: {canon}")
    library_counts.moved()
    # A new dump is new MB data for every imported Last.fm name still waiting.
    from canon import scrobbles
    scrobbles.wake(names=())
    # The picks the owner applied while the catalogue loaded land first —
    # with no model where the tier's switch is off
    from canon.ai_canon import approved_artists
    approved = approved_artists()
    if approved:
        start_aicanon_job(artists=approved)
    # A fresh dump is the moment to run the AI judgment tier once over the
    # whole residue (async, in the background — it's LLM-slow). Gated: no-op
    # unless the tier is enabled + a provider is authed.
    if start_aicanon_job():
        logger.info("Post-load: AI canonization started")


# The MB job's own post-load canon runs in 'canonicalizing', where
# mb_load_active is already False so it is not blocked by its own op.
mb_job = DumpJob("musicbrainz", "mb_dump_load", "musicbrainz",
                 read=_read, write=_write, notify=notify_library_subscribers,
                 post_load=_mb_post_load, passive_phases=frozenset({"canonicalizing"}))
lb_job = DumpJob("listenbrainz", "lb_dump_load", "listenbrainz",
                 read=_read, write=_write, notify=notify_library_subscribers)

# Scan / background enrichment / AI canon defer while an MB-dump op is in its
# data-mutating phases — they read the mb_* tables the load is rewriting.
mb_load_active = mb_job.load_active


# The automatic update of both families, at night in the person's window
# (main.py starts it; a change of the window, a switch or the quiet hours
# wakes it)
nightly = NightlyCheck((mb_job, lb_job), read=_read, quiet=quiet_window)

# The quiet hours' boundary (QUIET-PI-1; start_quiet_hours at the backend's
# start, quiet_changed at each change)
quiet_hours = load_meter.QuietHours(read=quiet_window)


# Whether the person's zone for the hours is known, as quiet_changed last
# read it — None before the start resolved them: a connection asks the page
# for its zone only while it is False (library_connect_words). Read and set
# under the lock: the last setter is the one that read last
_hours_zone_known: Optional[bool] = None
_hours_zone_lock = threading.Lock()


def quiet_changed() -> None:
    """The hours as this node keeps them now: read again by the boundary's
    thread and by the night's window that follows them, and said to a
    launcher's process (load_meter.QUIET_SETTING on QUIET_CHANNEL), which
    runs no profile to resolve the default with."""
    global _hours_zone_known
    with _hours_zone_lock:
        _hours_zone_known = bool(_read("quiet.window_zone"))
    window = quiet_window()
    _write(load_meter.QUIET_SETTING,
           None if window is None else {"start": window.start, "hours": window.hours, "zone": window.zone})
    db_execute(f"NOTIFY {load_meter.QUIET_CHANNEL}")
    quiet_hours.changed()
    nightly.changed()
    # The wait after the music says its end in the hours' zone, and a life
    # merge (HOURS_CHANNEL) may have moved its length too
    tail_changed()


def write_searches_lyrics(profile) -> None:
    """Whether this node searches lyrics — its profile runs the text model —
    said at the backend's start to a launcher's walk, which runs no profile
    (sync_queries.SEARCHES_LYRICS_SETTING): only such a node pulls lyric
    vectors. The models' switch applies at the next start, and so does this."""
    from desktop.p2p.sync_queries import SEARCHES_LYRICS_SETTING
    _write(SEARCHES_LYRICS_SETTING, profile.ml_available)


def start_quiet_hours() -> None:
    """At the backend's start, before any pass that holds for them: the
    hours set now, their boundary's thread, the pages told at each edge (the
    Settings row's "quiet now"; a held pass's line is its own), and the
    hours said for a launcher's process."""
    load_meter.listening.subscribe_quiet(lambda _on: _tell_library_streams("quiet"))
    # The night's window sleeps to a time of day too: a set clock or the
    # machine's wake wakes it
    load_meter.on_clock_step(nightly.changed)
    quiet_hours.start()
    quiet_changed()


# ============================================================
# Phantom layer — the owner's switch + the explicit removal job
# ============================================================

# In-memory progress for the (single) running removal. Surfaced in the
# Library payload and said by a Library wake on every page's stream, like
# the MB job above.
_phantom_state: Dict[str, Any] = {"running": False, "cancel_requested": False,
                                  "progress": "", "pct": None, "error": None}
_phantom_lock = threading.Lock()


def _phantom_worker() -> None:
    try:
        from discography import prune_phantom_layer

        def progress(done: int, total: int) -> None:
            _phantom_state["pct"] = int(done * 100 / total) if total else 100
            _phantom_state["progress"] = f"Removing… {done:,} / {total:,} artists"
            library_counts.moved()
            notify_library_subscribers()

        stats = prune_phantom_layer(
            cancel_flag=lambda: _phantom_state["cancel_requested"],
            progress_cb=progress)
        _phantom_state["pct"] = 100
        _phantom_state["progress"] = "Cancelled" if stats["cancelled"] else "Removed"
        logger.info(f"Phantom layer removal finished: {stats}")
    except Exception as e:
        _phantom_state["error"] = str(e)
        _phantom_state["progress"] = f"Failed: {e}"
        logger.error(f"Phantom layer removal failed: {e}", exc_info=True)
    finally:
        _phantom_state["running"] = False
        library_counts.moved()
        notify_library_subscribers()


def _count_phantoms() -> Dict[str, Any]:
    """The Beyond your library screen's footprint ("phantom" is the internal
    term for the same thing, and stays), counted at the library's word
    (library_counts), never at the screen's wake.

    Every count is exact. The track figure is total-minus-owned rather than
    a correlated NOT EXISTS over 3M rows: the two agree exactly (owned_files
    .track_id is NOT NULL and FK-valid) but the subtraction is a pair of
    aggregates at 0.13 s against ~2 s. It used to be a planner estimate,
    which drifted 4.4 % low here — the layer grows faster than autovacuum
    refreshes reltuples, and a 7-digit number nobody can round is a bad
    place to be approximate. The byte figure is the phantom-bearing tables
    whole; the owned share is ~1 %.

    The artist figures judge phantoms, so they read the owned artists as a
    set (ARTIST_OWNED_SET; DATABASE_ARCHITECTURE § "An owned artist is one
    rule in two forms"): one pass over the artists, anti-joined to the set,
    with the Last.fm bio a LEFT JOIN that uq_artist_bios keeps to one row.
    That join stays a join whatever the bios number, where an IN in the
    FILTER is hashed only when the planner expects it to fit in hash_mem,
    and is otherwise rescanned per artist.

    Enrichment here is a count, never a ratio. A phantom track has no file,
    so no local pipeline can ever derive its embedding or features — those
    arrive over P2P as sealed foreign analysis. A progress bar against 3M
    would read 0 % forever and promise work that will never happen."""
    row = db_query_one(f"""
        SELECT GREATEST(t.total - o.tracks, 0)::bigint AS tracks,
               pa.artists, pa.lastfm,
               (SELECT count(*) FROM albums al
                 WHERE NOT EXISTS (SELECT 1 FROM album_variants av
                                     JOIN owned_files mf ON mf.album_variant_id = av.id
                                    WHERE av.album_id = al.id))              AS albums,
               (SELECT count(*) FROM genres g
                 WHERE NOT EXISTS (SELECT 1 FROM album_genres ag
                                     JOIN album_variants av ON av.album_id = ag.album_id
                                     JOIN owned_files mf ON mf.album_variant_id = av.id
                                    WHERE ag.genre_id = g.id))               AS genres,
               (SELECT count(*) FROM embeddings e
                 WHERE NOT EXISTS (SELECT 1 FROM owned_files mf
                                    WHERE mf.track_id = e.track_id))         AS embeddings,
               (SELECT count(*) FROM audio_features f
                 WHERE NOT EXISTS (SELECT 1 FROM owned_files mf
                                    WHERE mf.track_id = f.track_id))         AS features,
               (SELECT count(*) FROM track_lyrics l
                 WHERE NOT EXISTS (SELECT 1 FROM owned_files mf
                                    WHERE mf.track_id = l.track_id))         AS lyrics,
               pg_total_relation_size('tracks') + pg_total_relation_size('album_tracks')
             + pg_total_relation_size('albums') + pg_total_relation_size('track_artists')
             + pg_total_relation_size('album_artists') AS size_bytes
        FROM (SELECT count(*) AS total FROM tracks) t,
             (SELECT count(DISTINCT track_id) AS tracks FROM owned_files) o,
             (SELECT count(*) AS artists, count(ab.artist_id) AS lastfm
                FROM artists a
                LEFT JOIN artist_bios ab ON ab.artist_id = a.id AND ab.source = 'lastfm'
               WHERE NOT EXISTS (SELECT 1 FROM ({ARTIST_OWNED_SET}) ow
                                  WHERE ow.artist_id = a.id)) pa
    """)
    return dict(row)


_phantom_counts = library_counts.counted("Beyond your library", _count_phantoms)


def _phantom_section() -> Dict[str, Any]:
    """Footprint (as counted last) + the switches + live job state for the
    Beyond your library screen."""
    row = _phantom_counts.read()
    from streaming import service as streaming_service
    return {
        **phantom_places(),
        # False on an install set up without the demo channel's runtime
        # (deno): nothing beyond the library streams there but through a
        # provider plugin
        "demo_runtime": streaming_service.demo_runtime(),
        "tracks":     int(row["tracks"]),
        "artists":    int(row["artists"]),
        "albums":     int(row["albums"]),
        "genres":     int(row["genres"]),
        "size_bytes": int(row["size_bytes"]),
        "enrichment": {
            "embeddings": int(row["embeddings"]),
            "features":   int(row["features"]),
            "lastfm":     int(row["lastfm"]),
            "lyrics":     int(row["lyrics"]),
        },
        "prune": {
            "running":          bool(_phantom_state["running"]),
            "cancel_requested": bool(_phantom_state["cancel_requested"]),
            "progress":         _phantom_state["progress"],
            "pct":              _phantom_state["pct"],
            "error":            _phantom_state["error"],
        },
    }


# ============================================================
# Reads
# ============================================================

def _folders_state() -> Dict[str, Any]:
    """The library's folders as Settings › Library lists them, oldest first:
    {id, path, name (its disk's label and the folder under it, else its
    path), disk (it lies on a disk in the disks' folder), connected (it
    answers by this process's recorded look — the one definition: a folder
    not there reads not answering there too), refused (the system's word
    where the folder is there and it does not let the node read it),
    albums, tracks, away_copies, away_files (away while their copy is here),
    forgettable (not the folder a setup node's .env names), pullable (on a
    disk mounted read-only)} — the counts in one statement over the files by
    prefix — and `elsewhere`, the local copies under no folder ({albums,
    tracks, away_copies, away_files}, or None). Each place's away_copies and
    away_files are what its row offers to remove (scanner.plan_away_removal
    reads the same prefixes); together they are the Away row's."""
    import library_root
    from scanner import folder_refused, gone_prefixes
    folders = library_root.given()
    prefixes = [f["path"].rstrip("/") + "/" for f in folders]
    counts = {r["p"]: r for r in db_query("""
        SELECT f.p, count(DISTINCT av.album_id) AS albums, count(DISTINCT mf.track_id) AS tracks,
               count(DISTINCT av.id) FILTER (WHERE av.absent_since IS NOT NULL) AS away_copies,
               count(*) FILTER (WHERE mf.absent_since IS NOT NULL AND av.absent_since IS NULL) AS away_files
          FROM unnest(%(p)s::text[]) AS f(p)
          LEFT JOIN media_files mf ON starts_with(mf.file_path, f.p)
          LEFT JOIN album_variants av ON av.id = mf.album_variant_id
         GROUP BY f.p""", {"p": prefixes})}
    elsewhere = db_query_one("""
        SELECT count(DISTINCT av.album_id) AS albums, count(DISTINCT mf.track_id) AS tracks,
               count(DISTINCT av.id) FILTER (WHERE av.absent_since IS NOT NULL) AS away_copies,
               count(*) FILTER (WHERE mf.absent_since IS NOT NULL AND av.absent_since IS NULL) AS away_files
          FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
         WHERE NOT mf.file_path ^@ ANY(%(p)s::text[])""", {"p": prefixes})
    gone = set(gone_prefixes())
    env = library_root.env_folder()
    disks = [r for r in library_root.roots() if library_root._disks_folder(r)]
    listed = []
    for f, prefix in zip(folders, prefixes):
        c = counts.get(prefix) or {"albums": 0, "tracks": 0, "away_copies": 0, "away_files": 0}
        connected = prefix not in gone
        listed.append({"id": f["id"], "path": f["path"], "name": library_root.folder_name(f),
                       "label": f["label"], "disk": any(prefix.startswith(d.rstrip("/") + "/") for d in disks),
                       "connected": connected,
                       "refused": "" if connected else folder_refused(f["path"]),
                       "albums": int(c["albums"]), "tracks": int(c["tracks"]),
                       "away_copies": int(c["away_copies"]), "away_files": int(c["away_files"]),
                       "forgettable": f["id"] is not None and f["path"] != env,
                       "pullable": connected and library_root.pullable(f["path"])})
    return {"folders": listed,
            "elsewhere": ({"albums": int(elsewhere["albums"]), "tracks": int(elsewhere["tracks"]),
                           "away_copies": int(elsewhere["away_copies"]),
                           "away_files": int(elsewhere["away_files"])}
                          if elsewhere["albums"] else None)}


def _count_library() -> Dict[str, Any]:
    from main import library_figures
    return library_figures()


_library_counts = library_counts.counted("Library", _count_library)


def _library_state() -> Dict[str, Any]:
    """Stats + ongoing scan progress for the Library section.

    The Library screen is where these numbers live — Tracks / Artists /
    Albums / Genres on the Library side, Embeddings / Features /
    Last.fm / Lyrics on the Enrichment side."""
    from main import analysis_flags, _scan_state, _enrich_state, _prune_plan_counts
    from scanner import check_folder

    # The figures as counted last (library_counts): a wake reads them, the
    # library's word counts them again
    try:
        stats = _library_counts.read()
    except Exception as e:
        logger.warning(f"Library stats query failed: {e}")
        stats = {}
    # Asked before the flags: an attach between the two says both, never neither
    import ml_stack
    models_coming = ml_stack.coming()
    stats = {**stats, **analysis_flags()}

    scan = {
        "running":           bool(_scan_state.get("running")),
        "cancel_requested":  bool(_scan_state.get("cancel_requested")),
        "progress":          _scan_state.get("progress"),
        "stats":             _scan_state.get("stats"),
        # the last run's outcome: a removal refused when it looked
        # (result.prune.refused) is said by the page that said yes
        "result":            _scan_state.get("result"),
        "prune_plan":        (_prune_plan_counts(_scan_state["prune_plan"])
                              if _scan_state.get("prune_plan") else None),
    }
    enrich = {
        "running":           bool(_enrich_state.get("running")),
        "cancel_requested":  bool(_enrich_state.get("cancel_requested")),
        "progress":          _enrich_state.get("progress"),
        # its line says the wait for the quiet hours' end: the page puts the
        # way to the hours under it
        "quiet":             load_meter.says_quiet(_enrich_state.get("progress")),
    }

    # The screen reads each folder's state from the looks; opening it is a
    # moment to look, as a producer — not waited for, so the screen never
    # hangs on a folder: an answer that differs from what the notices show
    # wakes them, and the folder list is drawn again with it.
    check_folder()
    folders = _folders_state()
    # Copies a scan found none of the files of, and files of other copies it
    # did not find: kept, and removed only from the row these numbers make (the
    # partial indexes hold only them). Of the copies' albums, those that are
    # away — no copy holding a file is not
    # (sql_queries.album_away's rule): what a removal would take with them.
    away = db_query_one("""
        SELECT count(*) AS copies,
               count(DISTINCT av.album_id) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM album_variants o
                    WHERE o.album_id = av.album_id AND o.absent_since IS NULL
                      AND (EXISTS (SELECT 1 FROM media_files m WHERE m.album_variant_id = o.id)
                           OR EXISTS (SELECT 1 FROM hqp_library_files h
                                       WHERE h.album_variant_id = o.id)))) AS albums,
               (SELECT count(*) FROM media_files m JOIN album_variants v ON v.id = m.album_variant_id
                 WHERE m.absent_since IS NOT NULL AND v.absent_since IS NULL) AS files
        FROM album_variants av WHERE av.absent_since IS NOT NULL""")

    import library_root
    from playback import substitute
    from reread import reread
    return {
        # The library's folders (library_root.given), each with its state
        # and what it holds (_folders_state); `elsewhere` — the copies under
        # no folder, a folder replaced before the library had several
        "folders":            folders["folders"],
        "elsewhere":          folders["elsewhere"],
        # Who gives the library its folders: "pick" — the owner, here, under
        # the roots the console setup mounted (library_root); "launcher" —
        # the launcher's window; "setup" — the node's .env (a Docker node's
        # MUSIC_LIBRARY_PATH)
        "music_folder":       library_root.kind(),
        # The disks plugged in that the library never had, for one tap
        # (library_root.new_disks; nothing of one passed over is stored)
        "new_disks":          library_root.new_disks(),
        # What the owner's music with no file here plays as meanwhile: a
        # stream, or nothing until its files are back (the words of a
        # folder that is not connected)
        "streams":            substitute.streams(),
        # Library counts (matches launcher's Library block 2×2)
        "total_tracks":       stats.get("total_tracks", 0),
        "total_artists":      stats.get("total_artists", 0),
        "total_albums":       stats.get("total_albums", 0),
        "total_genres":       stats.get("unique_genres", 0),
        "total_size_bytes":   stats.get("total_file_size_bytes", 0),
        # Enrichment coverage (matches launcher's Enrichment 2×2). The audio
        # rows read against analysable_tracks — total_tracks minus material
        # under the analysis floor — not the library total.
        "analysable_tracks":  stats.get("analysable_tracks", 0),
        "embeddings_done":    stats.get("tracks_with_embeddings", 0),
        "features_done":      stats.get("tracks_with_features", 0),
        "instruments_done":   stats.get("tracks_with_instruments", 0),
        # Of the tracks the Embeddings and Features rows count as not done,
        # those with a record the sonic pass makes anew: of another copy
        "analyse_again":      stats.get("tracks_to_analyse_again", 0),
        # Tracks whose key and tempo are by an older method and whose file
        # here can give them anew, and the re-read the owner may start of
        # them (reread.py)
        "reread":             {"on": bool(_read("enrichment.reread")),
                               "tracks": stats.get("tracks_read_older", 0), **reread.state()},
        # The Lyrics row reads against the tracks with a copy that is here;
        # the Tracks cell above counts the library, away albums included
        "present_tracks":     stats.get("present_tracks", 0),
        "lyrics_done":        stats.get("tracks_with_lyrics", 0),
        "lastfm_done":        stats.get("artists_with_lastfm", 0),
        "lastfm_total":       stats.get("library_artists", 0),
        "analysis_available": bool(stats.get("analysis_available")),
        "local_analysis":     bool(stats.get("local_analysis")),
        # ...or not yet, and it will: the model stack is on its way in
        "models_coming":      models_coming,
        # Enrichment's "Re-analyze synced audio", where sharing brings
        # analysis in and this machine makes its own (MORE-IA-2 F13)
        "sharing":            bool(_read("sync.p2p_enabled")),
        "reanalyze_imported": bool(_read("enrichment.reanalyze_imported")),
        # Enrichment's "Lyrics for the whole library" (LYRICS-2)
        "lyrics_whole_library": lyrics_whole_library_on(),
        # Last scan + runtime workers
        "last_scan_at":       _read("library.last_scan_at"),
        "scan":               scan,
        "enrich":             enrich,
        # `files`: away while their copy is here
        "away":               {"albums": int(away["albums"]), "copies": int(away["copies"]),
                               "files": int(away["files"])},
        # The files that cannot be analysed as they are, by reason
        # (not_analysed.REASONS): the row over their page
        "not_analysed":       stats.get("not_analysed", {}),
        # whether each folder's watcher is armed (library_watch.state):
        # watching, no_events with why, unreachable, not_set — no line in the
        # Library block shows it (the owner, 2026-11-17); support and the
        # tests read it
        "watch":              library_watch.state(),
        "instruments":        (_instruments_state()
                               if stats.get("analysis_available") or models_coming else None),
        # Tracks that wait for free memory to be analysed here: not while the
        # models are on their way in (what they take is not known yet), nor
        # while a run goes on, whose own memory is no longer free
        "memory_wait":        (_memory_wait()
                               if stats.get("local_analysis") and not models_coming
                               and not enrich["running"] else None),
        "hqp_library":        _hqp_library_state(),
    }


def _memory_wait() -> Optional[Dict[str, Any]]:
    """The owned tracks the sonic pass cannot take on this machine now, with
    what they need and what is free (analysis_pace.waiting); None where none
    waits, or where it could not be read."""
    import analysis_pace
    import provenance
    try:
        with get_db_context() as db:
            wait = analysis_pace.waiting(db, analysis_pace.SONIC, provenance.reanalyze_imported())
    except Exception as e:
        # as the instruments' estimate below: the rest of the screen stands
        logger.warning(f"The tracks waiting for memory could not be counted: {e}")
        return None
    return wait if wait["tracks"] else None


def _instruments_state() -> Dict[str, Any]:
    """The "Recognise instruments" row: the switch and what the instrument
    pass has left here at this machine's pace (analysis_pace.estimate) —
    read with every library event, so the estimate moves as the pass's
    batches land. While the models are on their way in the switch is the
    owner's to set already, and the pace waits for the device torch finds."""
    import analysis_pace
    import ml_stack
    import provenance
    coming = ml_stack.coming()
    enabled = _instruments_to_come() if coming else instruments_on()
    try:
        with get_db_context() as db:
            left = analysis_pace.estimate(db, reanalyze=provenance.reanalyze_imported())
    except Exception as e:
        # as the stats above: the rest of the screen stands, the row says
        # nothing of the time
        logger.warning(f"Instruments estimate failed: {e}")
        left = {"tracks": None, "audio_seconds": None, "pace": None, "basis": None,
                "seconds": None, "waiting": None}
    if coming:
        left.update(pace=None, basis="measuring", seconds=None)
    return {"enabled": enabled, **left}


def _hqp_library_state() -> Dict[str, Any]:
    """The HQPlayer library as a source: the HQPlayer the person chose
    (hqp_library.driven), what of it this node holds, whether the owner ever
    synced it (only then does the output re-check it on attach), and the
    running job. Read from the registry alone — it asks no HQPlayer
    anything: with none chosen there is no row and no connection (it dialled
    the config's default address at every Library wake until
    2026-11-22), and a row's product is what its first contact stored."""
    import hqp_library
    host, port = hqp_library.driven() or (None, None)
    state = hqp_library.job_state()
    # Every library this node holds copies from, the configured HQPlayer's
    # first — a friend's streamer that went home still has its rows here
    # until the owner forgets them (an address is not an identity).
    rows = db_query("""
        SELECT e.id, e.name, e.host, e.port, e.product, e.last_synced_at IS NOT NULL AS synced,
               e.last_synced_at,
               (SELECT count(*) FROM album_variants av JOIN hqp_library_files f ON f.album_variant_id = av.id
                 WHERE av.hqp_endpoint_id = e.id) AS files,
               (SELECT count(DISTINCT av.album_id) FROM album_variants av WHERE av.hqp_endpoint_id = e.id) AS albums,
               (SELECT count(*) FROM hqp_dsp_speed s WHERE s.hqp_endpoint_id = e.id) AS measured,
               (SELECT count(*) FROM hqp_ab_sittings a WHERE a.hqp_endpoint_id = e.id) AS compared
        FROM hqp_endpoints e
        ORDER BY (e.host = %(h)s AND e.port = %(p)s) DESC, e.id
    """, {"h": host, "p": port})
    endpoints = [{"id": r["id"], "name": r["name"], "label": hqp_library.label(r["name"], r["product"]),
                  "address": f"{r['host']}:{r['port']}" if r["host"] else None,
                  "product": r["product"],
                  # a library of its own = an HQPlayer on another machine
                  "own_library": hqp_library.has_own_library(r["host"]) if r["host"] else None,
                  "synced": bool(r["synced"]),
                  "last_synced_at": r["last_synced_at"].isoformat() if r["last_synced_at"] else None,
                  "files": int(r["files"] or 0), "albums": int(r["albums"] or 0),
                  # DSP settings measured on it (playback.hqp_load): they go
                  # with the row when it is forgotten
                  "measured": int(r["measured"] or 0),
                  # the person's comparisons by ear on it (AB-1 Q15): they go too
                  "compared": int(r["compared"] or 0),
                  "configured": bool(host and r["host"]
                                     and hqp_library.address_key(r["host"], r["port"]) == hqp_library.address_key(host, port))}
                 for r in rows]
    configured = next((e for e in endpoints if e["configured"]), None)
    # The picker registers every HQPlayer the owner chose; a LIBRARY is one
    # on another machine — the row of one on this machine is an output, not
    # a source, and stays out of this list unless it somehow holds copies.
    endpoints = [e for e in endpoints if e["own_library"] is not False or e["synced"] or e["files"]]
    if host:
        product = configured["product"] if configured else None
        state.update(endpoint=f"{host}:{port}", name=configured["name"] if configured else None,
                     label=hqp_library.label(configured["name"] if configured else None, product),
                     product=product,
                     own_library=hqp_library.has_own_library(host),
                     last_synced_at=configured["last_synced_at"] if configured else None,
                     files=configured["files"] if configured else 0,
                     albums=configured["albums"] if configured else 0,
                     measured=configured["measured"] if configured else 0,
                     compared=configured["compared"] if configured else 0,
                     synced=bool(configured and configured["synced"]))
    else:
        state.update(endpoint=None, name=None, label=None, product=None, own_library=None,
                     last_synced_at=None, files=0, albums=0, measured=0, compared=0, synced=False)
    state["endpoints"] = endpoints
    return state


def _hqp_target(endpoint_id: Optional[int]) -> tuple:
    """The HQPlayer a library action names: the row's address when an
    endpoint id is given (a library listed in Settings — a friend's box
    that is not the configured output), else the configured endpoint."""
    if endpoint_id is None:
        import hqp_library
        from playback.hqp_link import NOT_CHOSEN
        address = hqp_library.driven()
        if address is None:
            raise HTTPException(status_code=409, detail=NOT_CHOSEN)
        return address
    row = db_query_one("SELECT host, port FROM hqp_endpoints WHERE id = %(e)s", {"e": endpoint_id})
    if not row:
        raise HTTPException(status_code=404, detail="No such HQPlayer library")
    if not row["host"]:
        raise HTTPException(status_code=409, detail="This HQPlayer's address is not known — it last answered elsewhere")
    return row["host"], int(row["port"])


def _ai_state(picks: bool = True) -> Dict[str, Any]:
    """Provider/model/auth/usage snapshot for the AI section; `picks`: with
    the AI canon's "Not sure" list (the tier's gate reads none).

    Authentication state is one of:
      - 'oauth_signed_in' — the CLI agent picked (Claude Code, Codex) is
        signed in, by its own verdict (claude_code.auth, codex_cli.auth).
      - 'api_key_set'    — user has provided a raw API key.
        masked_key shows last 4 chars.
      - 'environment'    — the OpenAI-compatible endpoint picked, which this
        install's environment configures, its key included (`compat`).
      - 'not_authenticated' — none of them.

    Usage (balance, monthly spent, limit, days_left) is null when the
    provider doesn't expose a billing API for the current credential
    type — UI hides the row in that case.

    `providers` is what this install carries (providers.carried): the
    picker offers those alone, and a pick outside them — one restored from
    another node's settings — is shown with why it is not there. `compat` is
    the OpenAI-compatible endpoint's name and model where the environment
    configures one, else null."""
    from providers import carried, compat_endpoint
    provider = _read("ai.provider")
    compat = compat_endpoint()
    model    = _read("ai.model")
    api_key  = _read("ai.api_key")

    auth_state = "not_authenticated"
    masked_key: Optional[str] = None
    # Authentication state is only meaningful once a provider has been
    # picked. Without one we leave auth_state at the default so the UI
    # hides the auth/usage rows entirely.
    if provider:
        if provider == "openai_compat":
            if compat is not None:
                auth_state = "environment"
        elif api_key:
            auth_state = "api_key_set"
            masked_key = "●" * 8 + (api_key[-4:] if len(api_key) >= 4 else api_key)
        elif provider == "claude_code":
            # Claude Code is OAuth (subscription). claude_code.get_state() knows
            # where the credentials live — incl. /home/agent/.claude in Docker,
            # where the CLI runs demoted to AGENT_USER. (Previously this imported a
            # non-existent routers.chat.oauth_status and swallowed the ImportError,
            # so auth_state was ALWAYS not_authenticated — which hid Claude Code on
            # Docker and disabled the AI-canon tier there.)
            try:
                import claude_code
                state = claude_code.get_state()
                _diag_observe_agent("claude", state)
                if state == "ready":
                    auth_state = "oauth_signed_in"
            except Exception:
                logger.exception("claude_code auth-state check failed")
        elif provider == "codex":
            # Codex mirrors the Claude Code CLI flow: auth.json from
            # `codex login` (or minted from OPENAI_API_KEY by the
            # runner). Either way the credential is CLI-side, so it
            # surfaces as the OAuth-style state, not api_key_set.
            try:
                import codex_cli
                state = codex_cli.get_state()
                _diag_observe_agent("codex", state)
                if state == "ready":
                    auth_state = "oauth_signed_in"
            except Exception:
                logger.exception("codex auth-state check failed")

    # Usage is intentionally null until we wire the provider billing
    # API; UI handles "row hidden when null". Placeholder structure
    # documents the shape we expect:
    usage = None  # {"spent": 3.20, "limit": 20, "days_left": 5}

    # AI canonization: default On only when the AI is "free" (subscription /
    # OAuth) — a paid API key bills per token, so default Off + the user opts in.
    # The tier runs on the pick itself, but for codex (ai_canon._provider
    # skips it and falls through to claude_code, then anthropic), so with
    # codex selected it is available exactly when Claude Code is ready
    # underneath; codex auth alone must not enable it. An API key or the
    # environment's endpoint runs it on that provider, off until asked.
    if provider == "codex":
        try:
            import claude_code
            canon_capable = claude_code.get_state() == "ready"
        except Exception:
            logger.exception("claude_code auth-state check failed")
            canon_capable = False
        canon_free = canon_capable
    else:
        canon_capable = bool(provider) and auth_state != "not_authenticated"
        canon_free = auth_state == "oauth_signed_in"
    canon_pref = _read("ai.canonization_enabled")
    canon_enabled = canon_free if canon_pref is None else bool(canon_pref)
    try:
        mb_dump = db_query_one("SELECT 1 FROM mb_artist LIMIT 1") is not None
    except Exception:
        mb_dump = False
    with _aicanon_lock:
        canon_job = dict(_aicanon)
    from canon import ai_album
    from canon.ai_canon import not_sure_picks, waiting_names
    canon_job["waiting"] = waiting_names()
    canon_job["albums_waiting"] = ai_album.waiting()

    return {
        "provider":       provider,
        "providers":      carried(),
        "compat":         compat,
        "model":          model,
        "auth_state":     auth_state,
        "masked_key":     masked_key,
        "key_changed_at": _key_changed_at(provider) if masked_key else None,
        "usage":          usage,
        "canonization": {
            "enabled":   canon_enabled,
            "is_default": canon_pref is None,
            "free":      canon_free,
            "available": canon_capable,
            "mb_dump":   mb_dump,   # the tier resolves against the local MB dump
            "job":       canon_job,
            "picks":     not_sure_picks() if picks else None,   # the "Not sure" list, for his word
        },
    }


def _lastfm_share() -> Optional[Dict[str, Any]]:
    import lastfm
    return lastfm.share()


def _sync_state() -> Dict[str, Any]:
    from routers.p2p import ONLINE_WINDOW_MIN

    friends_online = 0
    friends_total = 0
    try:
        row = db_query_one(f"""
            SELECT
                COUNT(*) FILTER (WHERE is_blocked = FALSE) AS total,
                COUNT(*) FILTER (
                    WHERE is_blocked = FALSE
                      AND last_seen IS NOT NULL
                      AND last_seen > NOW()
                          - make_interval(mins => {ONLINE_WINDOW_MIN})
                ) AS online
            FROM friends
        """)
        if row:
            friends_total  = int(row.get("total") or 0)
            friends_online = int(row.get("online") or 0)
    except Exception as e:
        logger.warning(f"friends count failed: {e}")

    bg_status = None
    try:
        import background_enrichment
        bg_status = background_enrichment.status()
    except Exception as e:
        logger.warning(f"background_enrichment status read failed: {e}")
    import notary

    def _relay_client_count() -> int:
        # Docker mode: the relay registry lives in this process. Launcher
        # mode: the count lives in the launcher's sync server, which this
        # backend cannot see — 0 is honest there ("none via this surface").
        try:
            from routers.peer_chat import relay_client_count
            return relay_client_count()
        except Exception:
            return 0

    return {
        "p2p_enabled":             bool(_read("sync.p2p_enabled")),
        "pass_on":                 bool(_read("sync.pass_on")),
        # The network's data terms, Network's Terms row
        "terms":                   terms_state(),
        # The pass-on switch is shown where it matters: off, or on a node
        # that was born small
        "nano":                    _stays_nano(),
        # This node has a host agent: its machine's diagnostics can be
        # collected from the Support row (routers/host.py)
        "host_agent":              host_channel.available(),
        "auto_interval_min":       _read("sync.auto_interval_min"),
        "announce_limit":          _read("sync.announce_limit"),
        "carry_limit":             _read("sync.carry_limit"),
        "background_enrichment":   bool(_read("enrichment.background_enabled")),
        # This machine › Background work's "Wait after the music", minutes
        "after_music_min":         after_music_min(),
        "reanalyze_imported":      bool(_read("enrichment.reanalyze_imported")),
        "relay_enabled":           bool(_read("p2p.relay_enabled")),
        "relay_clients":           _relay_client_count(),
        "background_status":       bg_status,
        # The node's share of the network's Last.fm lookups, as the Worker
        # last said it (lastfm.share): This machine › Background work says
        # it, nowhere everyday
        "lastfm_share":            _lastfm_share(),
        "notary_status":           notary.status(),
        "last_sync_at":            _read("sync.last_at"),
        "last_items_received":     _read("sync.last_items_received"),
        "friends_online":          friends_online,
        "friends_total":           friends_total,
        "reachability":            _read("p2p.reachability") or "unknown",
        "reachability_detail":     _read("p2p.reachability_detail"),
        "reachability_checked_at": _read("p2p.reachability_checked_at"),
        # Network-size verdict (desktop/p2p/network_size.py): the tail is
        # announced and searched only past the threshold.
        "network_estimate":        _read("p2p.network_estimate"),
        "rare_mode":               bool(_read("p2p.rare_mode")),
        "identity":                _identity_row(),
        "load":                    _read("p2p.load"),
        "gate":                    _gate_snapshot(),
        "support":                 _support_state(),
    }


def _stays_nano() -> bool:
    """A Nano node, and not one only until its model stack lands (coming()
    asked first: an attach between the two answers for a node that has them)."""
    import hardware_profile
    import ml_stack
    return not ml_stack.coming() and hardware_profile.resolve().nano


def _support_state() -> Dict[str, Any]:
    from desktop.p2p import diag_events
    with get_conn() as conn:
        pending = diag_events.pending_count(conn)
        requests = diag_events.waiting_warrants(conn)
    return {
        "enabled":        bool(_read("support.diagnostics_enabled")),
        # Whether this database has a shipper: a launcher's, or since
        # 2026-11-21 a Docker node's worker beside its chat client (diag_node);
        # without one (the master, no account yet) the reports stay here
        "sends_reports":  claude_code.is_launcher_mode() or diag_node.ships(),
        "last_report_at": _read("support.last_report_at"),
        "last_bundle_at": _read("support.last_bundle_at"),
        "pending_events": pending,
        "requests":       [_support_request(r) for r in requests],
    }


def _support_request(row: Dict[str, Any]) -> Dict[str, Any]:
    """A support request waiting for the person, as the request sheet shows
    it: what support asked for, split into the structural part (it goes
    either way) and the content scopes the person ticks."""
    from desktop.p2p.diag_protocol import CHAT_DEFAULT_DAYS, CONTENT_SCOPES
    return {**row,
            "structural": [s for s in row["scopes"] if s not in CONTENT_SCOPES],
            "content": [s for s in CONTENT_SCOPES if s in row["scopes"]],
            # the conversations' window when support named no `since`
            "window_days": CHAT_DEFAULT_DAYS}


class SupportDecision(BaseModel):
    send: List[str] = Field(default_factory=list, max_length=8)


@router.post("/support/requests/{warrant_id}")
def decide_support_request(warrant_id: uuid.UUID, req: SupportDecision) -> Dict[str, Any]:
    """The person's answer to a support request (the request sheet): `send`
    names the content scopes they ticked — none sends the structural part
    alone. 409 when the request no longer waits (decided on another tab,
    expired, or withdrawn by the switch). The node's support worker collects and
    sends it on the decision's own wake (diag_events.decide)."""
    from desktop.p2p import diag_events
    from desktop.p2p.diag_protocol import CONTENT_SCOPES
    unknown = set(req.send) - set(CONTENT_SCOPES)
    if unknown:
        raise HTTPException(status_code=400, detail=f"not a content scope: {sorted(unknown)}")
    with get_conn() as conn:
        decided = diag_events.decide(conn, str(warrant_id), sorted(set(req.send)))
    if not decided:
        raise HTTPException(status_code=409, detail="This request no longer waits for an answer")
    logger.info("Support request %s… decided: sent=%s", str(warrant_id)[:8],
                ",".join(sorted(set(req.send))) or "-")
    return {"ok": True}


def _diag_observe_agent(agent: str, state: str) -> None:
    """Support diagnostics: agent auth state, observed on the reads the UI
    already makes — a change becomes an `agent.state_changed` event."""
    from desktop.p2p import diag_events
    with get_conn() as conn:
        diag_events.observe_agent_state(conn, agent, state)


def _diag_signin_opened(agent: str, flow: str) -> None:
    """A sign-in opened, with the state its CLI says it was in — a look
    that may run the CLI (`claude auth status`), so after the act."""
    from desktop.p2p import diag_events
    cli = claude_code if agent == "claude" else codex_cli
    state = cli.get_state()
    with get_conn() as conn:
        diag_events.record(conn, "agent.signin_opened",
                           {"agent": agent, "state": state, "flow": flow,
                            "source": "settings"})


def _signin_changed(agent: str, snap: Dict[str, Any]) -> None:
    """The sign-in driver's on_change, on its reader thread: every parsed
    change is said to the AI screen (the Library's word `claude` or
    `codex`); the exit also observes the new auth state right here — the
    tab that started the sign-in may be gone,
    so the state read that used to notice cannot be relied on — and keeps
    a failure for support."""
    if agent == "claude":
        import claude_code as cli
    else:
        import codex_cli as cli
    if snap["running"]:
        _tell_library_streams(agent)
        return
    state = cli.get_state()
    if state == "ready":
        from providers import reset as _reset_providers
        _reset_providers()
    if snap.get("completed"):
        # Under the lock a start writes its record under (_started): a start
        # landing between this read and the removal would lose its record, and
        # with it the token its run ends with
        with device_auth._grant_lock:
            started = _signin_started.get(agent) or {}
            if started.get("started_at") == snap.get("started_at"):
                del _signin_started[agent]
            else:
                started = {}          # a run this node's pages did not start, or one a newer start replaced
        report_change(f"change.signin.{agent}", started.get("address"), act=started.get("act", ""))
    _diag_observe_agent(agent, state)
    if not snap.get("completed") and (snap.get("timed_out") or snap.get("error")):
        from desktop.p2p import diag_events
        kind = "agent.signin_timeout" if snap.get("timed_out") else "agent.signin_failed"
        with get_conn() as conn:
            diag_events.record(conn, kind, {
                "agent": agent, "flow": snap.get("flow"),
                "error": (snap.get("error") or "")[:300], "source": "settings",
            })
    _tell_library_streams(agent)


def _gate_snapshot() -> Optional[Dict[str, Any]]:
    """The admission gate's pricer as seen by this process (the peer surface
    lives in the same process on Docker); the launcher publishes its own
    snapshot to user_settings['p2p.gate']."""
    try:
        from desktop.p2p import pricing
        pricer = pricing.current()
        if pricer is not None:
            return pricer.snapshot()
    except Exception:
        pass
    return _read("p2p.gate")


def _audio_output_state() -> Dict[str, Any]:
    """Lightweight Audio output stub.

    We deliberately do NOT call routers.hqplayer.get_state() here —
    that endpoint does a full multi-roundtrip status/info/modes/rates
    fetch and can block for seconds when HQPlayer is unreachable. The
    frontend pings /api/hqplayer/state separately (with its own
    timeout / re-render) for the live connection indicator. Settings
    just returns the configured host:port so the row paints
    instantly with `connected: null`."""
    return {
        "hqplayer_connected": None,
        "hqplayer_host":      app_settings.hqplayer_host,
        "hqplayer_port":      app_settings.hqplayer_port,
    }


# ============================================================
# Guidance — the setup trail
# ============================================================
#
# What a node still needs a human for. The rule for "this is undone"
# lives here, next to the workers that satisfy it, because three
# surfaces point at the same task (the More tab, the drawer row, the
# control itself) and a trail whose steps disagree points nowhere.
# The client owns only the route each id maps to.

_GUIDANCE_DISMISSIBLE = {"audio_output", "update", "hqp_library", "this_node", "listening_accounts"}
# A task's severity: a fault — something of the node broke and stays broken
# until its fix — marks its trail red, and a mark it shares with guidance (a
# step to take, amber) is red: the owner's word of 2026-12-11 (B-379).
_GUIDANCE_FAULTS = {"listen_stopped"}
_SIGNIN_NOTICES = {"claude_code.signed_out", "codex.signed_out"}


def _analysis_pending() -> bool:
    """Any owned track the sonic pass would analyse here now, by its own
    queue (analysis_pace.sonic_work_now): the trail leads to a button, so it
    points while a tap on it does something. The tracks that wait for free
    memory are the same queue's other part, said beside that button
    (_memory_wait), never by a mark no tap could clear. The instruments are
    not the trail's: their pass is the owner's switch, and their progress
    shows in their own row of the Library screen."""
    import analysis_pace
    import provenance
    with get_db_context() as db:
        return analysis_pace.sonic_work_now(db, provenance.reanalyze_imported())


def _synced_since_scan() -> bool:
    """Has a sync run over what the last scan added?

    Analysis is the LAST step of setup, not the first: the scan gives
    the network something to match on, the sync brings back whatever
    peers already computed, and only the remainder is worth the GPU.
    A node with P2P off has nothing to wait for."""
    if not _read("sync.p2p_enabled"):
        return True
    last_sync = _read("sync.last_at")
    if not last_sync:
        return False
    last_scan = _read("library.last_scan_at")
    if not last_scan:
        return True
    from datetime import datetime
    # sync.last_at is the run's START, last_scan_at its FINISH — a sync
    # that began before the scan ended never saw the new files.
    return datetime.fromisoformat(last_sync) >= datetime.fromisoformat(last_scan)


def _listening_accounts_open() -> bool:
    """The owner has music here, no Last.fm or ListenBrainz account
    connected, and has not been shown where they connect. Not while a scan
    runs and none has completed yet: the first is still bringing his music;
    past it a scan changes nothing here. A Last.fm account whose
    session ended counts as connected: its row says "Connect again", to a
    person who knows the place. The two accounts are facts of this process."""
    from main import _scan_state
    import lastfm_auth
    import listenbrainz_auth
    if lastfm_auth.username() or listenbrainz_auth.held() or _read("guidance.listening_accounts_seen"):
        return False
    if _scan_state.get("running") and not _read("library.last_scan_at"):
        return False
    return db_query_one("SELECT EXISTS (SELECT 1 FROM owned_files) AS owned")["owned"]


def _guidance_state() -> Dict[str, Any]:
    from main import _scan_state, _enrich_state

    tasks: List[str] = []

    # The account has no verified email (B-96): on a node that never earns
    # its identity by computing it is the way to one, so it leads the trail
    # there; on every other node it follows the rest. More tab, the Profile
    # row, the Email row. Cleared by the verification — a state, never a
    # visit.
    unverified = _email_unverified()
    if unverified and _stays_nano():
        tasks.append("verify_email")

    # A node whose owner adds its music folders here has none yet: More tab,
    # the Library row, its "Add a folder". Cleared by the first folder.
    import library_root
    if library_root.picks() and not library_root.paths():
        tasks.append("music_folder")

    # A node born with a preset (db_migrate): its owner is shown, once, what
    # the setup chose for the machine and where to change it — More tab, the
    # Profile row, the Hardware profile block. Cleared by the visit.
    if _read("node.birth_preset") and not _read("guidance.this_node_seen"):
        tasks.append("this_node")

    # Nothing plays until an output is picked, and the picker is two
    # levels down. Cleared by VISITING it: an owner who looked and kept
    # what was there has decided, and a node that keeps nagging after
    # that is broken, not helpful.
    if _read("output.type") is None and not _read("guidance.audio_output_seen"):
        tasks.append("audio_output")

    # `local_analysis`: the sonic pass runs on every profile with the ML
    # stack, lite included since 2026-11-11, so the gap this trail points at
    # closes locally wherever the button exists. A node with no ML runtime
    # has no button at all.
    if not _scan_state.get("running") and not _enrich_state.get("running"):
        import hardware_profile
        if (hardware_profile.resolve().local_analysis
                and _synced_since_scan() and _analysis_pending()):
            tasks.append("analyse_library")

    # A notice lights no trail of its own: a network line needs no attention,
    # and every other state shows on its own domain's screen. Two of them ask
    # something of the person that a page opened after their onset (no toast
    # then) would never tell: a release offered — More tab, the Profile row,
    # the Update button, retired by the visit, again for a newer release —
    # and a support request waiting for its review — More tab, the Sync row,
    # the Support row's Review, done when it is answered or expires.
    notices = _notices_state()["items"]
    offered = next((n for n in notices if n["key"] == "update.available"), None)
    if offered is not None and _read("guidance.update_seen") != offered["data"]["release"]:
        tasks.append("update")
    if any(n["key"].startswith("support.request.") for n in notices):
        tasks.append("support_request")

    # A listener of this process stopped after an error (B-379): what it
    # served stays silent until a restart, which nothing on any other page
    # asks — More tab, the This machine tile, its Restart Sautium (where the
    # launcher restarts the node, the tile: its line says how). Done by the
    # restart itself, or the listener made anew: a state, never a visit.
    if listeners_stopped():
        tasks.append("listen_stopped")

    # An agent the node needs has lost its sign-in (the notices name it):
    # the trail leads to its Sign in button — More tab, the AI assistant
    # row, the button. Done when the sign-in is back, a state the verdict
    # reads, never by visiting.
    if any(n["key"] in _SIGNIN_NOTICES for n in notices):
        tasks.append("ai_signin")

    # The HQPlayer chosen as the output runs on another machine and has a
    # library of its own that was never imported: the trail leads to the
    # Library block at the bottom of the HQPlayer screen — More tab, the
    # HQPlayer row, the Import chip — once per address; being shown it is
    # the whole of it (importing is the owner's call).
    if _read("output.type") == "hqplayer":
        import hqp_library
        host, port = hqp_library.driven() or (None, None)
        if host and hqp_library.has_own_library(host):
            ep = hqp_library.endpoint_by_address(host, port)
            if ((ep is None or not hqp_library.synced(ep))
                    and _read("guidance.hqp_library_seen") != f"{host}:{port}"):
                tasks.append("hqp_library")

    # The listening accounts: Last.fm and ListenBrainz bring the owner's
    # history in and take what he plays here, both optional, so it is said
    # once — More tab, the Profile row, their one block, neither before the
    # other. Retired once the block was on his screen, not by Profile's
    # opening (it stands past the fold), and by a disconnection, which is
    # made there (routers.profile): an account connected ends it, and its
    # end never lights it again.
    if _listening_accounts_open():
        tasks.append("listening_accounts")

    if unverified and "verify_email" not in tasks:
        tasks.append("verify_email")

    return {"tasks": tasks}


def _email_unverified() -> bool:
    """This node has an account whose email is not verified (or has none)."""
    if not device_auth.account_configured():
        return False
    row = db_query_one("SELECT email_verified FROM user_profile WHERE id = 1")
    return not (row and row.get("email_verified"))


# Conditions with no ledger of their own (a vanished music folder, a missing
# binary) keep their `since` here from the moment they are first observed
# until they are not — process memory, which is enough: after a restart the
# condition is either gone or freshly observed.
_derived_since: Dict[str, str] = {}


def _derived(key: str, active: bool) -> Optional[str]:
    from datetime import datetime, timezone
    if not active:
        _derived_since.pop(key, None)
        return None
    return _derived_since.setdefault(key, datetime.now(timezone.utc).isoformat())


def _notices_state() -> Dict[str, Any]:
    """What the notices channel serves: every derived notice (_notice_items)
    but a report the person has seen (the restored run's, the wrong
    passwords'), which is dropped. A report is seen where it is told — its
    toast's close or button (post_notice_seen)."""
    items = []
    for it in _notice_items():
        it["report"] = it["key"] in _REPORTS
        if not (it["report"] and it["seen"]):
            items.append(it)
    _wake_at_the_end(items)
    return {"items": items}


# A condition that ends at a time its source knows — a cooldown's
# `cooldown_until`, a support request's expiry — ends with no word from
# anyone: nothing writes at that moment. The channel is woken then, once, by
# a timer on the earliest such end the last derivation served (an event at a
# known time; NOTIFY reaches every process's streams and the trail). Another
# key's `until` is a retry, not an end (the slices' fallback timer).
_ENDS_AT_UNTIL = ("cooldown.", "support.request.")
_end_timer: Dict[str, Any] = {"at": None, "timer": None}
_end_lock = threading.Lock()


def _wake_at_the_end(items: List[Dict[str, Any]]) -> None:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    ends = [datetime.fromisoformat(it["until"]) for it in items
            if it.get("until") and it["key"].startswith(_ENDS_AT_UNTIL)]
    ends = [t for t in ends if t > now]
    at = min(ends) if ends else None
    with _end_lock:
        if at == _end_timer["at"]:
            return
        if _end_timer["timer"] is not None:
            _end_timer["timer"].cancel()
        _end_timer.update(at=at, timer=None)
        if at is None:
            return
        # a second past the end: the database's now() is past it too
        timer = threading.Timer((at - now).total_seconds() + 1.0, _end_reached, args=(at,))
        timer.daemon = True
        _end_timer["timer"] = timer
        timer.start()


def _end_reached(at) -> None:
    with _end_lock:
        if _end_timer["at"] == at:
            _end_timer.update(at=None, timer=None)
    db_execute("NOTIFY sautium_notices")


# A paired browser is the owner (STEP-UP-PIN-1 §7, the owner's decision of
# 2026-12-01): the changes it makes that act outside the node and outlast
# every sign-out ask for nothing, and each is said instead — a report
# on every page until seen, its action opening where it is undone. Its
# notice's domain is the screen that undoes it.
CHANGE_REPORTS = {"change.ai_key": "assistant", "change.signin.claude": "assistant",
                  "change.signin.codex": "assistant", "change.email": "account",
                  "change.invite_link": "account", "change.listenbrainz": "account",
                  # a sign-in link signed a device in (routers/auth.pair, B-424):
                  # signing out every other device is its undo
                  "change.sign_in_link": "account",
                  # the machine restarted or turned off from a page (PI-POWER-1):
                  # nothing undoes it, so its words say who may have asked
                  "change.machine": "node",
                  # the network's data terms accepted (TERMS-1): an assent
                  # nothing undoes, so its words say who may have given it
                  "change.terms": "account"}
_REPORTS = ("hqplayer.run_restored", "hqplayer.ab_refused", "hqplayer.ab_left_on", "auth.login_failures",
            "auth.pin_failures", "power.undervoltage", "update.result", "mail.guard", SETTLED_REPORT,
            *CHANGE_REPORTS)
_change_lock = threading.Lock()


def _said_address(request: Optional[Request]) -> Optional[str]:
    """The address a change came from, where the node sees the real one: a
    launcher, or a container on the host's network. Behind a Docker bridge
    every request comes from its gateway, and a front on this machine (a
    Tailscale Serve, a reverse proxy) from loopback — neither is the device,
    so nothing is said. A signal for the owner's eye, never auth (CLAUDE.md
    Security Posture rule 5)."""
    import ipaddress

    from claude_code_runner import IN_DOCKER
    if request is None or request.client is None or (IN_DOCKER and not app_settings.sautium_host_network):
        return None
    try:
        address = ipaddress.ip_address(request.client.host)
    except ValueError:
        return None
    return None if address.is_loopback else str(address)


def report_change(key: str, address: Optional[str], act: str = "", **facts: Any) -> None:
    """One more change `key` (CHANGE_REPORTS) in its report: when, from where
    (`address`, _said_address's), the facts of the latest, and how many since
    the owner last saw it; a change after his look starts the count again.
    `act` is the name the page that made it gave it, kept as its SHA-256:
    that page knows its own change by it and does not tell it as news
    (app-shell.js notices.ownChange) — and a page that reads the report
    learns no name it could send with a change of its own to pass for that
    page's. Wakes the notices channel."""
    import hashlib
    facts["act"] = hashlib.sha256(act.encode()).hexdigest() if act else ""
    now = datetime.now(timezone.utc).isoformat()
    with _change_lock:
        record = _read(key) or {}
        seen = (_read("notice.seen") or {}).get(key)
        count = 0 if not record or seen == record.get("at") else record["count"]
        _write(key, {**facts, "count": count + 1, "first": record["first"] if count else now,
                     "at": now, "address": address})
    db_execute("NOTIFY sautium_notices")


def changed_at(key: str) -> Optional[str]:
    """When the change `key` (CHANGE_REPORTS) was last made here, for the
    screen that holds what it changed — the report's own time, seen or not;
    None before the first."""
    return (_read(key) or {}).get("at")


def _key_changed_at(provider: Optional[str]) -> Optional[str]:
    """When the key the current provider holds was set from a page here: the
    report's time only when its key was this provider's — a switch back
    restores an older key the latest report does not name."""
    record = _read("change.ai_key") or {}
    return record.get("at") if record.get("provider") == provider else None


def _change_notice(key: str) -> Optional[Dict[str, Any]]:
    record = _read(key)
    if not record:
        return None
    return {"key": key, "kind": "info", "domain": CHANGE_REPORTS[key], "since": record["at"],
            "until": None, "data": record}
# MusicBrainz's web service is asked to confirm what other nodes' slices
# propose (mb_answers): its pause is the network's line. Last.fm's and
# Wikimedia's are the background enrichment's state, YouTube's the streaming's.
_COOLDOWN_DOMAIN = {"musicbrainz": "network", "youtube": "streaming"}


def _failures_notice(key: str) -> Optional[Dict[str, Any]]:
    """Wrong credentials since the owner last saw them — passwords
    (device_auth.login_refused) or pairing codes (device_auth.pin_refused),
    each record's key its notice's: a report, dropped once seen. Its onset is
    the latest failure, so one after the owner looked is news."""
    failures = _read(key)
    if not failures:
        return None
    return {"key": key, "kind": "warning", "domain": "account", "since": failures["last"], "until": None,
            "data": {"count": failures["count"], "first": failures["since"], "last": failures["last"]}}


def _notice_items() -> List[Dict[str, Any]]:
    """Active conditions that change what the user sees without any action
    of theirs: an external API that cooled us down, catalog data the
    network has not served yet. Like the guidance trail, the rule for WHEN
    a condition exists lives here next to the workers that create it; the
    view layer owns the words and the clock. Derived, never stored — the
    cooldown ledger and the slice cycles' status rows are the sources, so a
    condition ends the moment its source does. Each folder of the library
    comes from the readers' shared look (scanner.folders_unreachable_now),
    which waits a few seconds at most — a look that takes longer reads as a
    dead mount —
    so no stream hangs on a dead network mount, and the derivation never
    wakes the channel itself.

    Each item: `key` (stable — what toasts coalesce on), `kind`, `domain`
    (whose screen holds it: `network` alone is a row of Network; every
    other state shows on its own domain's screen), `since` (the onset: a
    refusal's re-arm bumps it, an outage's re-arm of a cooldown no success
    has cleared keeps it — api_cooldown.arm), `until` (when the condition clears or is retried, or
    null), `data` (facts for the copy), `seen` (a report the person has
    seen at this onset: _REPORTS, dropped by _notices_state)."""
    items: List[Dict[str, Any]] = []
    for row in db_query("""
        SELECT source, strikes, updated_at, cooldown_until, reason
        FROM external_api_cooldown
        WHERE cooldown_until > now()
        ORDER BY source
    """):
        items.append({
            "key": f"cooldown.{row['source']}",
            "kind": "warning",
            "domain": _COOLDOWN_DOMAIN.get(row["source"], "enrichment"),
            "since": row["updated_at"].isoformat(),
            "until": row["cooldown_until"].isoformat(),
            "data": {"source": row["source"], "strikes": row["strikes"],
                     "reason": row["reason"] or ""},
        })
    # A node that holds a family's dump asks nobody for it: no deferral,
    # whatever its cycle's row still says (a run that raced the load).
    for family, dump_marker in (("mb_slice", "musicbrainz.db_version"),
                                ("lb_slice", "listenbrainz.db_version")):
        slices = _read(f"{family}.status") or {}
        if slices.get("unserved") and not _read(dump_marker):
            items.append({
                "key": f"{family}.deferred",
                "kind": "info",
                "domain": "network",
                "since": slices.get("since"),
                "until": slices.get("next_attempt_at"),
                "data": {k: slices.get(k) for k in
                         ("unserved", "pending", "pending_capped", "served",
                          "reason", "sources")},
            })
    # The database's disk short of room: nothing is taken from other nodes
    # until there is some. The process that asks peers says it (the row of
    # desktop/p2p/intake), and is asked next at its next run: the disk read
    # here ends it before that
    from desktop.p2p import intake
    from routers.sync import sharing_enabled
    short = _read(intake.STATE_KEY) if sharing_enabled() else None
    free = intake.free_bytes() if short else None
    if free is not None and free < intake.REOPEN_BYTES:
        items.append({"key": "network.no_room", "kind": "warning", "domain": "network",
                      "since": short["since"], "until": None,
                      "data": {"free_bytes": free, "needed_bytes": intake.REOPEN_BYTES}})
    # A folder of the library that does not answer (its disk pulled, a share
    # gone): a warning toast at its onset, and its row in Settings › Library
    # its standing state — never an error that stays for a friend's stick
    # out for months (the owner, LIBRARY-FOLDERS-1 Q9). One a folder, its
    # onset when its look first said so.
    import library_root
    from scanner import folder_refused, folders_unreachable_now
    answers = folders_unreachable_now()
    out = [f for f in library_root.given() if answers.get(f["path"])]
    held = {r["p"]: r["albums"] for r in db_query("""
        SELECT f.p, count(DISTINCT av.album_id) AS albums FROM unnest(%(p)s::text[]) AS f(p)
          JOIN media_files mf ON starts_with(mf.file_path, f.p)
          JOIN album_variants av ON av.id = mf.album_variant_id
         GROUP BY f.p""", {"p": [f["path"].rstrip("/") + "/" for f in out]})} if out else {}
    keys = set()
    for folder in out:
        key = f"library.folder_out.{folder['id'] if folder['id'] is not None else 'env'}"
        keys.add(key)
        from playback import substitute
        items.append({"key": key, "kind": "warning", "domain": "library",
                      "since": _derived(key, True), "until": None,
                      "data": {"name": library_root.folder_name(folder), "refused": folder_refused(folder["path"]),
                               "albums": int(held.get(folder["path"].rstrip("/") + "/", 0)),
                               "streams": substitute.streams()}})
    for key in [k for k in _derived_since if k.startswith("library.folder_out.") and k not in keys]:
        _derived(key, False)
    # A disk plugged in that the library never had and that holds music
    # (library_root.new_disks): offered for one tap while it is in, its
    # onset the first derivation that saw it — gone with the disk, and new
    # again at its next plug (nothing of one passed over is stored, Q8). A
    # toast only for a disk the running node saw plugged in: one there at
    # the start, or offered again after a Forget, has its row in Settings ›
    # Library alone (the owner, on the box).
    keys = set()
    for disk in (d for d in library_root.new_disks() if d["plugged"]):
        key = f"disk.new.{disk['uuid']}"
        keys.add(key)
        items.append({"key": key, "kind": "info", "domain": "library",
                      "since": _derived(key, True), "until": None,
                      "data": {k: disk[k] for k in ("path", "label", "audio_files", "capped")}})
    for key in [k for k in _derived_since if k.startswith("disk.new.") and k not in keys]:
        _derived(key, False)
    # A volume plugged into this machine that nothing mounted (the
    # automount's own word, library_root.unread): there while its file is,
    # gone with the disk. Its onset is the file's, so the same disk plugged
    # in again is news.
    for volume in library_root.unread():
        items.append({"key": f"disk.unread.{volume['device']}", "kind": "warning", "domain": "library",
                      "since": volume["since"], "until": None,
                      "data": {k: volume[k] for k in ("label", "format", "mounts", "driver", "unclear")}})
    # The files the scans met and did not add (left_out): the counts by
    # reason alone. Its onset is the scan that last found new ones; what it
    # stands for is the row in Settings › Library and its page.
    import left_out
    not_added = left_out.standing()
    if not_added:
        items.append({"key": "library.left_out", "kind": "warning", "domain": "library",
                      "since": not_added["since"].isoformat(), "until": None,
                      "data": {k: not_added[k] for k in ("files", "news")}})
    # The binaries THIS process shells out to (analysis + provenance): ffmpeg
    # on PATH, and the fpcalc the fingerprinter runs (a launcher's is the one
    # it names, whatever PATH holds)
    import provenance
    verdict = provenance.fingerprinter()
    missing = [t for t, there in (("ffmpeg", bool(shutil.which("ffmpeg"))),
                                  ("fpcalc", verdict.state != "missing")) if not there]
    since = _derived("tools.missing", bool(missing))
    if since:
        items.append({"key": "tools.missing", "kind": "warning", "domain": "library",
                      "since": since, "until": None, "data": {"tools": missing}})
    # An fpcalc that is there and fails the fingerprint self-test (a missing
    # one is tools.missing): analysis refuses while it lasts
    since = _derived("tools.fingerprint", verdict.state in ("failed", "mismatch"))
    if since:
        items.append({"key": "tools.fingerprint", "kind": "warning", "domain": "library",
                      "since": since, "until": None,
                      "data": {"state": verdict.state, "detail": verdict.detail,
                               "path": verdict.path}})
    from streaming import service as streaming_service
    # A provider paused by its own refusal is silent for that: one condition,
    # told with its end, under the provider's name as its silence is
    paused = {n["data"]["source"]: n["data"] for n in items if n["domain"] == "streaming"}
    for source, data in paused.items():
        data["name"] = streaming_service.provider_name(source)
    for pid, health in sorted(streaming_service.provider_health.items()):
        if pid in paused:
            continue
        items.append({"key": f"streaming.silent.{pid}", "kind": "warning", "domain": "streaming",
                      "since": health["silent_since"], "until": None,
                      "data": {"provider": pid,
                               "name": streaming_service.provider_name(pid),
                               "reason": health["reason"]}})
    # A provider that stepped aside by its own word (streaming.base
    # SteppedAside): its state read as it stands, under the provider's own
    # id — never the shared upstream's health key above, which any provider
    # on that upstream clears by answering. The words are the module's.
    for prov, aside in streaming_service.providers_aside():
        items.append({"key": f"streaming.aside.{prov.manifest.id}", "kind": "warning", "domain": "streaming",
                      "since": aside.since, "until": None,
                      "data": {"provider": prov.manifest.id, "name": prov.manifest.name,
                               "code": aside.code, "title": aside.title,
                               "text": aside.text, "detail": aside.detail}})
    # A dead HQPlayer output, as opposed to one track that would not play: the
    # same failure three plays in a row (playback.hqp_diagnostics). One failed
    # track is the toast Now Playing raises.
    from playback import hqp_diagnostics
    run = hqp_diagnostics.failing_run()
    if run and _read("output.type") == "hqplayer":
        items.append({"key": "hqplayer.failing", "kind": "error", "domain": "hqplayer",
                      "since": run["since"], "until": None,
                      "data": {"code": run["code"], "count": run["count"],
                               "title": run["title"]}})
    # HQPlayer's DAC unplugged, while it stays away (hqp_here: the kernel's
    # word, by the card's name in HQPlayer's settings) — HQPlayer cannot play,
    # and one that played when it went answers nothing until a restart. Only
    # while the output is HQPlayer here and it runs: dac_gone holds the rule
    import hqp_here
    gone = hqp_here.dac_gone()
    if gone:
        # Whether the node restarts a wedged HQPlayer at the DAC's return — the
        # conditions hqp_here._at_return acts on: said only where it can (B-235)
        items.append({"key": "hqplayer.dac_gone", "kind": "warning", "domain": "hqplayer",
                      "since": gone, "until": None,
                      "data": {"card": hqp_here.hqplayer_device(),
                               "restarts": hqp_here.restarts_at_return()}})
    # Files HQPlayer refused of the last batch it was handed — one notice per
    # batch, its causes worded where it is shown
    refused = hqp_diagnostics.refused()
    if refused and _read("output.type") == "hqplayer":
        items.append({"key": "hqplayer.refused", "kind": "warning", "domain": "hqplayer",
                      "since": refused["since"], "until": None,
                      "data": {k: refused[k] for k in ("what", "count", "total", "stream")}})
    # A queue that meets a rate HQPlayer cannot reach, or may not (hqp_rate_check): said
    # while a track of it that can play plays or is paused, with the onset
    # the HQPlayer backend keeps (its _rate_notice_now) — the backend holds
    # the check; the words are the module's own, drawn as phrases, and
    # Why?, on the toast and on the row, the HQPlayer screen
    from playback.manager import manager
    active = manager.active
    rate = active.rate_notice() if active is not None and active.id == "hqplayer" else None
    if rate is not None:
        items.append({"key": "hqplayer.rate_check", "kind": "warning", "domain": "hqplayer",
                      "since": rate["since"], "until": None, "data": rate["data"]})
    # A benchmark run cut short whose put-back the owner's own change
    # superseded: what HQPlayer still holds of its test settings — the volume
    # among them, left at the run's level when a person's DSP change or
    # switch came first (a knob they set in HQPlayer gives it back) — until
    # they changed it all. Its run row is the source, whatever the output is
    # now
    from playback import hqp_benchmark
    left = hqp_benchmark.left_notice()
    if left is not None:
        items.append({"key": "hqplayer.run_left", "kind": "warning", "domain": "hqplayer",
                      "since": left["since"].isoformat(), "until": None,
                      "data": {"items": left["items"]}})
    # A comparison's put-back HQPlayer refused twice alike, left to the
    # owner (AB-1-DESIGN §17): a report, dropped once seen
    from playback import hqp_ab
    # One another controller took HQPlayer from, a filter it set left in
    # place of his own (AB-4 O6): a report with "Put mine back", dropped once seen
    left_on = hqp_ab.left_on_notice()
    if left_on is not None:
        items.append({"key": "hqplayer.ab_left_on", "kind": "warning", "domain": "hqplayer",
                      "since": left_on["since"].isoformat(), "until": None, "data": left_on["data"]})
    ab_refused = hqp_ab.refused_notice()
    if ab_refused is not None:
        items.append({"key": "hqplayer.ab_refused", "kind": "warning", "domain": "hqplayer",
                      "since": ab_refused["since"].isoformat(), "until": None,
                      "data": ab_refused["data"]})
    # One put back after HQPlayer went away under it, or answered nothing
    # past the build limit in it (`slow_start`): a report, dropped once seen
    # (_notices_state)
    restored = hqp_benchmark.restored_notice()
    if restored is not None:
        items.append({"key": "hqplayer.run_restored", "kind": "info", "domain": "hqplayer",
                      "since": restored["since"].isoformat(), "until": None,
                      "data": {"run_at": restored["run_at"].isoformat(),
                               "volume_left": restored["volume_left"],
                               "volume_before": restored["volume_before"],
                               "slow_start": restored["slow_start"]}})
    # One whose put-back could not read the mode it measured, or set the
    # owner's selection there back — HQPlayer did not let it — until that
    # mode is judged at HQPlayer's nearest rest or the next run's start (only
    # the next run's, once HQPlayer at rest did not let it be read), or the
    # owner leaves it as it is (`refused`: a mode the output no longer offers
    # is never judged)
    unchecked = hqp_benchmark.unchecked_notice()
    if unchecked is not None:
        items.append({"key": "hqplayer.run_unchecked", "kind": "info", "domain": "hqplayer",
                      "since": unchecked["since"].isoformat(), "until": None,
                      "data": {"mode": unchecked["mode"], "run": unchecked["run"],
                               "refused": unchecked["refused"]}})
    # One whose check left HQPlayer in that mode, until it is back where it
    # was found (`back_to`) or the owner leaves it as it is — its own key and
    # onset: a new condition, said even over a "not checked yet" already
    # seen, and anew once HQPlayer at rest refused it (`refused`)
    stayed = hqp_benchmark.stayed_notice()
    if stayed is not None:
        items.append({"key": "hqplayer.run_stayed", "kind": "warning", "domain": "hqplayer",
                      "since": stayed["since"].isoformat(), "until": None,
                      "data": {"mode": stayed["mode"], "run": stayed["run"],
                               "unchecked": stayed["unchecked"], "refused": stayed["refused"],
                               "back_to": stayed["back_to"]}})
    # A CLI agent signed out while something needs it: the assistant runs on
    # it, or — Claude Code only — gear research waits for it (the drain
    # claims nothing until the sign-in returns). Each verdict is the CLI's
    # own (claude_code.auth, codex_cli.auth); it is read as it stands, never
    # asked for here, and its onset dates the notice.
    provider = _read("ai.provider")
    research_waiting = 0
    if gear_research_worker.waits_for_claude(look=False):
        research_waiting = db_query_one("""
            SELECT (SELECT count(*) FROM gear_models WHERE research_state = 'queued')
                 + (SELECT count(*) FROM gear_pair_notes WHERE research_state = 'queued')
                   AS n
        """)["n"]
    agent = claude_code.auth.verdict()
    if agent is not None and not agent["signed_in"] and claude_code.auth.version_refused() is None:
        waiting = research_waiting
        assistant = provider == "claude_code"
        if waiting or assistant:
            items.append({"key": "claude_code.signed_out", "kind": "error", "domain": "assistant",
                          "since": agent["since"], "until": None,
                          "data": {"waiting": waiting, "assistant": assistant}})
    agent = codex_cli.auth.verdict()
    if (agent is not None and not agent["signed_in"] and provider == "codex"
            and codex_cli.auth.version_refused() is None):
        items.append({"key": "codex.signed_out", "kind": "error", "domain": "assistant",
                      "since": agent["since"], "until": None, "data": {}})
    # The vendor no longer accepts the version of a CLI this release carries
    # (AgentAuth.version_refused: a refused call its onset, a call that goes
    # through its end). Raised while something needs that CLI; where a newer
    # release is offered, its Update is what ends it.
    from routers import host as host_router
    for key, cli, needed in (
            ("claude_code.version_refused", claude_code,
             provider == "claude_code" or research_waiting > 0),
            ("codex.version_refused", codex_cli, provider == "codex")):
        refusal = cli.auth.version_refused()
        if refusal is not None and needed:
            items.append({"key": key, "kind": "error", "domain": "assistant",
                          "since": refusal["since"], "until": None,
                          "data": {"version": refusal["version"], "minimum": refusal["minimum"],
                                   "update": host_router.offered_release() is not None}})
    # A support request that names the person's conversations, logs or
    # playback traces waits for their own decision on the request sheet
    # (desktop/p2p/diag_events.waiting_warrants); its Review opens it. Only a
    # launcher node receives one.
    from desktop.p2p import diag_events
    with get_conn() as conn:
        waiting = diag_events.waiting_warrants(conn)
    for row in waiting:
        items.append({"key": f"support.request.{row['id']}", "kind": "info", "domain": "support",
                      "since": row["received_at"], "until": row["expires_at"],
                      "data": _support_request(row)})
    for key in (device_auth.LOGIN_FAILURES_KEY, device_auth.PIN_FAILURES_KEY):
        failures = _failures_notice(key)
        if failures is not None:
            items.append(failures)
    for key in CHANGE_REPORTS:
        change = _change_notice(key)
        if change is not None:
            items.append(change)
    # A signed release newer than the one this node runs, as the host
    # agent's last check found it (routers/host.py): the Update is one tap,
    # in Profile's Hardware profile block
    offered = host_router.offered_release()
    if offered is not None:
        items.append({"key": "update.available", "kind": "info", "domain": "node", "since": offered["since"],
                      "until": None, "data": {"release": offered["release"]}})
    # The update under way (B-412): its stage as the host agent told it and
    # how long the node is expected away — a page keeps it on screen while
    # the node is away, from its own clock
    running = host_router.update_running()
    if running is not None:
        items.append({"key": "update.running", "kind": "info", "domain": "node",
                      "since": running.pop("since"), "until": None, "data": running})
    # How the last update ended (the node on the new release, or back on the
    # one before): a report, dropped once seen
    updated = host_router.update_report()
    if updated is not None:
        items.append({"key": "update.result", "domain": "node",
                      "kind": "info" if updated["outcome"] == "updated" else "warning",
                      "since": updated["since"], "until": None,
                      "data": {"outcome": updated["outcome"], "release": updated["release"],
                               "running": _software()["version"]}})
    # A restore that was cut, finished or undone by this Docker node's start
    # (entrypoint._settle_cut_restore): a report, dropped once seen. A
    # launcher says it in its own window (start_notes)
    settled = _read(SETTLED_REPORT)
    if settled is not None:
        items.append({"key": SETTLED_REPORT, "domain": "node",
                      "kind": "info" if settled["finished"] else "warning",
                      "since": settled["at"], "until": None, "data": {"words": settled["words"]}})
    # The seed's import cut off before its end (killed for memory, a power
    # cut), which no start runs again under the same release: Load again on
    # the Beyond your library screen (seed_import)
    import seed_import
    seed = seed_import.notice()
    if seed is not None:
        items.append(seed)
    # A Raspberry Pi's supply dropped under its voltage since this start
    # (power_watch): a report, dropped once seen
    import power_watch
    undervoltage = power_watch.notice()
    if undervoltage is not None:
        items.append(undervoltage)
    # Too many of the network's letters came back, so its Worker serves new
    # addresses slowly (routers/support): the maintainer's node alone hears
    # it, a report, dropped once seen
    from routers.support import mail_guard_notice
    guard = mail_guard_notice()
    if guard is not None:
        items.append(guard)
    seen = _read("notice.seen") or {}
    for item in items:
        item["seen"] = seen.get(item["key"]) == item["since"]
    return items


@router.get("/guidance")
def get_guidance() -> Dict[str, Any]:
    """The trail for a page's first paint — {"tasks", "seq", "run"}; every
    change after it comes among the Library's words on the page's stream."""
    return _guidance.compute()


@router.get("/notices")
def get_notices() -> Dict[str, Any]:
    return _notices_state()


class NoticeSeen(BaseModel):
    since: str


@router.post("/notices/{key}/seen")
def post_notice_seen(key: str, body: NoticeSeen) -> Dict[str, Any]:
    """A report seen where it was told — its toast closed, or its button
    pressed, on any of the person's pages: that onset is kept, so the
    channel drops it everywhere and a later onset of it is news again. Only a
    report: a state ends with its source, never by being looked at."""
    if key not in _REPORTS:
        raise HTTPException(status_code=400, detail=f"not a report: {key}")
    # Only the report's onset as it stands: a page that slept through a
    # re-arm and closes the older toast leaves the newer one unseen — judged by
    # equality, never by time order (a report's onset may move earlier: a
    # clock set back at a Pi's boot, the newest sitting forgotten with its
    # HQPlayer)
    current = next((it["since"] for it in _notice_items() if it["key"] == key), None)
    if current != body.since:
        return {"key": key, "since": current, "seen": False}
    # One statement: two pages closing two reports at once keep both
    moved = db_execute("""
        INSERT INTO user_settings (key, value) VALUES ('notice.seen', jsonb_build_object(%(k)s, %(s)s))
        ON CONFLICT (key) DO UPDATE
            SET value = CASE jsonb_typeof(user_settings.value) WHEN 'object' THEN user_settings.value
                             ELSE '{}'::jsonb END || EXCLUDED.value,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_settings.value -> %(k)s IS DISTINCT FROM to_jsonb(%(s)s::text)
        RETURNING 1 AS moved""", {"k": key, "s": body.since})
    if moved:
        if key == device_auth.PIN_FAILURES_KEY:
            # The wrong pairing codes' record starts again at the next one
            device_auth.pin_failures_seen()
        db_execute("NOTIFY sautium_notices")
    return {"key": key, "since": body.since, "seen": True}


@router.post("/streaming/providers/{provider_id}/check")
def post_stream_provider_check(provider_id: str) -> Dict[str, Any]:
    """The person's "Check again" on a provider that stepped aside: the
    provider re-reads its own state now (it asks its service — a worker
    thread waits, never the event loop) and the answer is what it says
    afterwards. A change wakes the notices channel from the provider itself;
    the response is for the tap, which hears "still so" as well."""
    from streaming import service as streaming_service
    prov = streaming_service.get_provider(provider_id)
    if prov is None:
        raise HTTPException(status_code=404, detail="No such stream provider")
    prov.check_again()
    aside = prov.stepped_aside()
    return {"provider": prov.manifest.id, "name": prov.manifest.name,
            "aside": None if aside is None else {
                "code": aside.code, "since": aside.since, "title": aside.title,
                "text": aside.text, "detail": aside.detail}}


@router.post("/guidance/{task}/seen")
def post_guidance_seen(task: str) -> Dict[str, Any]:
    """Retire a task the user has been shown. Only the ones whose
    completion is a human's judgement rather than a state we can read."""
    if task not in _GUIDANCE_DISMISSIBLE:
        raise HTTPException(status_code=400, detail=f"not dismissible: {task}")
    if task == "update":
        # per release: a newer one offered later lights the trail again
        from routers import host as host_router
        offered = host_router.offered_release()
        if offered is not None:
            _write("guidance.update_seen", offered["release"])
    elif task == "hqp_library":
        # per HQPlayer: another one chosen later lights the trail again
        import hqp_library
        address = hqp_library.driven()
        if address is not None:
            _write("guidance.hqp_library_seen", f"{address[0]}:{address[1]}")
    else:
        _write(f"guidance.{task}_seen", True)
    notify_library_subscribers()
    return _guidance.compute()


@router.get("/library")
def get_library_state() -> Dict[str, Any]:
    return _library_state()


def open_library_stream(loop: asyncio.AbstractEventLoop) -> _LibraryStream:
    """A page's connection joins the Library's words (the section at this
    module's top): owed from now on whatever any thread tells the streams."""
    stream = _LibraryStream(loop)
    with _library_sse_lock:
        alone = not _library_streams
        _library_streams.append(stream)
    if alone:
        # What moved while no page was open was computed for nobody: the
        # trail's thread computes it now and tells this connection a change
        _guidance.moved()
    return stream


def close_library_stream(stream: _LibraryStream) -> None:
    """The connection is gone, and what its page said of it with it: the
    load is sent to it no more, and its search session ends."""
    with _library_sse_lock:
        _library_streams[:] = [s for s in _library_streams if s is not stream]
        hold, stream.models_hold = stream.models_hold, None
    if hold is not None:
        hold.end()


def _guidance_word(stream: _LibraryStream) -> Optional[Tuple[str, Any]]:
    """The trail, where its set differs from the last one this connection
    was sent."""
    said = _guidance.said
    if said is None or said["tasks"] == stream.guidance_sent:
        return None
    stream.guidance_sent = said["tasks"]
    return ("guidance", said)


async def library_connect_words(stream: _LibraryStream) -> List[Tuple[str, Any]]:
    """What a connection is told at its start: a wake (it may have missed
    some), its name — and, while the node knows no zone for the person's
    hours, that it asks the page's (put_quiet_zone) —, the place its console
    steps are said in, the switches of music beyond the library, the
    network's terms (`terms`: the sheet asks where they are unanswered), the
    key of the owner's files (`owned`: a page that missed a change hears
    another), the trail."""
    from routers.host import console_place
    words: List[Tuple[str, Any]] = [("wake", None),
                                    ("stream", {"id": stream.id, "asks_zone": _hours_zone_known is False}),
                                    ("console", (await asyncio.to_thread(console_place))._asdict()),
                                    ("phantoms", await asyncio.to_thread(phantom_places)),
                                    ("terms", await asyncio.to_thread(terms_state)),
                                    ("owned", _owned_word())]
    # What the trail last said stands until its thread says a change, to
    # every connection registered by then, this one included: computed here
    # only while nothing was ever said (a process's first page). A compute
    # waits for the trail's lock, which a burst of wakes holds, and the
    # page's whole stream would wait with it.
    if _guidance.said is None:
        try:
            await asyncio.to_thread(_guidance.compute)
        except Exception:
            # The connection stands without it: the next wake computes
            logger.exception("The guidance trail was not computed for a stream's connect")
    word = _guidance_word(stream)
    if word:
        words.append(word)
    return words


def library_owed_words(stream: _LibraryStream) -> List[Tuple[str, Any]]:
    """What the connection is owed now, in the order the page reads it; a
    load or models owed before its page took the interest back is not sent."""
    owed = stream.take()
    words: List[Tuple[str, Any]] = []
    if "wake" in owed:
        words.append(("wake", None))
    if "guidance" in owed:
        word = _guidance_word(stream)
        if word:
            words.append(word)
    if "load" in owed and stream.shows_load:
        words.append(("load", _load_said))
    if "models" in owed and stream.models_hold is not None:
        words.append(("models", model_cache.state()))
    for screen in ("claude", "codex", "canonization", "hqplayer_here", "quiet", "host", "listeners", "backup"):
        if screen in owed:
            words.append((screen, {}))
    if "albums" in owed:
        owed_ids = stream.albums_owed
        stream.albums_owed = set()
        words.append(("albums", {"all": True} if "*" in owed_ids or len(owed_ids) > _ALBUMS_WORD_MAX
                      else {"ids": sorted(owed_ids)}))
    if "photos" in owed:
        words.append(("photos", stream.photos_owed))
        stream.photos_owed = {}
    if "console" in owed:
        words.append(("console", _console_said))
    if "phantoms" in owed:
        words.append(("phantoms", _phantoms_said))
    if "terms" in owed:
        words.append(("terms", _terms_said))
    if "owned" in owed:
        words.append(("owned", _owned_word()))
    if "outputs" in owed:
        from routers.player import scan_said
        words.append(("outputs", scan_said()))
    if "models_stage" in owed:
        words.append(("models_stage", _models_stage_said))
    return words


class StreamLoad(BaseModel):
    stream: str = Field(..., pattern=r"^[0-9a-f]{16}$")
    on: bool
    seq: int = Field(..., ge=1)


@router.put("/library/stream/load")
def put_stream_load(req: StreamLoad) -> Dict[str, Any]:
    """The page's word that its connection (the name `stream` gave it) shows the
    node's load — the Sync screen's Headroom and Market rows, drawn — or no
    longer does. A connection that asks is sent the snapshot at once (a
    screen opened between two band changes shows the load, not nothing) and
    every band change after it; no other connection is sent any. `seq` is
    the page's count of its words: one that arrives after a later one
    changes nothing. 404 for a connection that is gone — its interest went
    with it, and the page's next connection says its own."""
    with _library_sse_lock:
        stream = next((s for s in _library_streams if s.id == req.stream), None)
        if stream is not None and req.seq > stream.load_seq:
            stream.load_seq, stream.shows_load, said = req.seq, req.on, True
        else:
            said = False
    if stream is None:
        raise HTTPException(status_code=404, detail="No such connection")
    if said and req.on:
        _load_now()
        stream.owe("load")
    return {"on": stream.shows_load}


class StreamModels(BaseModel):
    stream: str = Field(..., pattern=r"^[0-9a-f]{16}$")
    scope: Optional[str] = Field(None, pattern=r"^(bio|sound|lyrics)$")
    non_ascii: bool = False
    seq: int = Field(..., ge=1)


@router.put("/library/stream/models")
def put_stream_models(req: StreamModels) -> Dict[str, Any]:
    """The page's word that its connection (the name `stream` gave it) shows an AI
    search — Discovery in the Bio, Sound or Lyrics scope, on a page the
    person sees — or no longer does (`scope` null: another scope, the screen
    left, the page hidden). It is the page's search session: the scope's
    models are held from this word to the next one or to the connection's
    end, so the queries between two keystrokes keep their model; a model not
    in memory is loaded at the word, while the person types. The connection
    is sent `models` at once and at every change. `seq` orders the page's
    words; 404 for a connection that is gone."""
    import hardware_profile
    from discovery_engine import search_models
    keys: set = set()
    if req.scope and hardware_profile.resolve().ml_available:
        keys = search_models({req.scope}, sound_ascii=not req.non_ascii)[0]
    with _library_sse_lock:
        stream = next((s for s in _library_streams if s.id == req.stream), None)
        said = stream is not None and req.seq > stream.models_seq
        old = None
        if said:
            old, stream.models_seq = stream.models_hold, req.seq
            stream.models_hold = (model_cache.Hold({model_cache.MODEL_OF[k] for k in keys},
                                                   f"a {req.scope} search on a page")
                                  if req.scope else None)
    if stream is None:
        raise HTTPException(status_code=404, detail="No such connection")
    if old is not None:
        old.end()
    if said and keys:
        for key in sorted(keys):
            model_cache.kick_load(key)
        stream.owe("models")
    return {"said": said, **model_cache.state()}


def _models_changed() -> None:
    _tell_library_streams("models")


model_cache.on_change(_models_changed)


@router.get("/ai")
def get_ai_state() -> Dict[str, Any]:
    return _ai_state()


@router.get("/sync")
def get_sync_state() -> Dict[str, Any]:
    return _sync_state()


# ============================================================
# The network's data terms (TERMS.md; TERMS-1, 2026-12-13)
# ============================================================
#
# The owner accepts a version of the terms here, once: a paired browser is
# the owner, so the device token is the whole of it. The act reaches outside
# the node — its key signs the statement each lyric pull carries, and its
# lyric vectors are sealed and served under that version (the ones made
# before it included: the notary signs them at its wake) — so it is said as
# a change report. "Not now" keeps the node as it was, without lyric vectors,
# and asks again only for a newer version. Every page is told on its stream
# (`terms`): the sheet asks wherever the newest version is unanswered and
# leaves every page once it is answered on one.

TERMS_NOT_NOW = "terms.not_now"


def terms_state() -> Dict[str, Any]:
    """The terms as the page needs them: the newest version whose text the
    node holds (None where TERMS.md is missing or not that version's —
    nothing is then asked or accepted), whether to ask (`ask`: that version
    neither accepted nor put off with "Not now"), and every version
    accepted, newest first, with its time."""
    from desktop.p2p import terms
    shown = terms.current_text()
    accepted = [{"version": r["version"], "at": r["accepted_at"].isoformat()}
                for r in db_query("SELECT version, accepted_at FROM terms_accepted ORDER BY version DESC")]
    version = shown["version"] if shown else None
    not_now = _read(TERMS_NOT_NOW)
    return {"version": version, "accepted": accepted, "not_now": not_now,
            "ask": version is not None and not any(a["version"] == version for a in accepted)
                   and not_now != version}


# What the last `terms` word said (_tell_terms): a connect reads the state
# itself, so this is only what changed after a stream was there
_terms_said: Optional[dict] = None


def _tell_terms() -> None:
    """The terms were answered on a page: every page is told the state
    (`terms`) — an open sheet that asked leaves, the Network row redraws."""
    global _terms_said
    said = terms_state()
    with _library_sse_lock:
        _terms_said = said
    _tell_library_streams("terms")


@router.get("/terms")
def get_terms() -> Dict[str, Any]:
    """The newest version's text as TERMS.md holds it — its title and its
    body (desktop/p2p/terms.current_text) — with the state; 404 where the
    node holds no text it could show."""
    from desktop.p2p import terms
    shown = terms.current_text()
    if shown is None:
        raise HTTPException(status_code=404, detail="This node holds no text of the network's terms")
    return {**shown, **terms_state()}


class TermsAnswer(BaseModel):
    answer: Literal["accept", "not_now"]
    # the text the sheet showed: an answer is to that text, and to no other
    version: int = Field(..., ge=1)
    sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    act: str = Field("", max_length=64)


def _accept_terms(version: int, sha256: str) -> bool:
    from desktop.p2p import terms
    with get_conn() as conn:
        return terms.accept(conn, version, sha256)


@router.post("/terms")
def answer_terms(req: TermsAnswer, request: Request) -> Dict[str, Any]:
    """The owner's answer to the text he was shown (409 when the node holds
    another now): Accept writes the acceptance (terms_accepted), said as a
    change report, and wakes the notary to sign the lyric vectors waiting
    for it; Not now keeps the node as it was until a newer version. An
    acceptance is an assent nothing undoes and the notary signs under it:
    it is made only under the token of now (act_as_signer)."""
    from desktop.p2p import terms
    shown = terms.current_text()
    if shown is None or (req.version, req.sha256) != (shown["version"], shown["sha256"]):
        raise HTTPException(status_code=409,
                            detail="These are not the terms this node holds now. Open them again.")
    if req.answer == "accept":
        written = act_as_signer(request, _accept_terms, req.version, req.sha256)
        # The acceptance commits before its report is written: one whose
        # report did not land is said at the next Accept, as nothing undoes it
        if written or (_read("change.terms") or {}).get("version") != req.version:
            report_change("change.terms", _said_address(request), act=req.act, version=req.version)
            import notary
            notary.wake("terms accepted")
    else:
        _write(TERMS_NOT_NOW, req.version)
    _tell_terms()
    return terms_state()


@router.get("")
def get_settings() -> Dict[str, Any]:
    """Aggregate roundtrip (kept for clients that want one fetch)."""
    return {
        "library":      _library_state(),
        "ai":           _ai_state(),
        "sync":         _sync_state(),
        "audio_output": _audio_output_state(),
    }


# ============================================================
# AI preferences
# ============================================================

class AiProviderUpdate(BaseModel):
    provider: str = Field(..., max_length=40)


class AiModelUpdate(BaseModel):
    model: str = Field(..., max_length=80)


# `act`: the page's own name for the change it makes, carried into the
# change's report (report_change) — the page that made it does not tell it
# back to the person as news (app-shell.js notices.ownChange)
class AiKeySubmit(BaseModel):
    api_key: str = Field(min_length=1, max_length=300)
    act: str = Field(default="", max_length=64)


def _env_provider(p: Optional[str]) -> Optional[str]:
    """The install-time pick as the environment names it: an install made
    before the providers' registry (2026-05-21) named the Anthropic API
    'claude'. The row is the registry's name alone (db_migrate's
    ai_provider_name_v1)."""
    return "anthropic" if p == "claude" else p


def _select_provider(new_provider: str) -> None:
    """The one way a provider becomes the node's pick — the Web UI's PUT
    and the first-boot seed both come through here. Stash the current
    model/key under per-provider keys so the next switch back restores
    them, then activate the new provider's saved model/key (or clear when
    there's nothing saved). The single `ai.api_key` / `ai.model` rows stay
    the source of truth for `_ai_state()` and `_resolve_*()` — switching
    just swaps what lives in them."""
    cur_provider = _read("ai.provider")

    # Stash the current pair under the *outgoing* provider's bucket
    # before overwriting the active slot.
    if cur_provider and cur_provider != new_provider:
        _write(f"ai.{cur_provider}.api_key", _read("ai.api_key"))
        _write(f"ai.{cur_provider}.model",   _read("ai.model"))

    # Restore the *incoming* provider's pair, or clear if unset.
    next_key   = _read(f"ai.{new_provider}.api_key")
    next_model = _read(f"ai.{new_provider}.model")
    _write("ai.api_key", next_key)
    _write("ai.model",   next_model)
    _write("ai.provider", new_provider)

    # Re-overlay credentials onto Pydantic settings and bust the
    # providers cache — same path PUT /ai/key uses.
    _apply_api_key_to_runtime(next_key)

    # The Claude Code sign-in notice names the assistant only while it
    # runs on Claude Code.
    db_execute("NOTIFY sautium_notices")

    # Picking Claude Code on an image that fetches it is its first use: the
    # install starts here (agent_install), and again on a pick after a failure.
    import agent_install
    if new_provider == "claude_code" and agent_install.on_demand():
        agent_install.install(asked=True)

    # Connecting the AI after a dump was already loaded is the third trigger
    # (besides dump-load + scan): catch up the residue now. Gated + no-op without
    # the dump / when disabled, async in the background.
    start_aicanon_job()


@router.put("/ai/provider")
def put_ai_provider(req: AiProviderUpdate) -> Dict[str, Any]:
    from providers import carried
    if req.provider not in carried():
        raise HTTPException(status_code=409, detail="This install does not carry that assistant.")
    _select_provider(req.provider)
    return {"provider": req.provider}


@router.put("/ai/model")
def put_ai_model(req: AiModelUpdate) -> Dict[str, Any]:
    _write("ai.model", req.model)
    provider = _read("ai.provider")
    if provider:
        _write(f"ai.{provider}.model", req.model)
    return {"model": req.model}


def _apply_api_key_to_runtime(key: Optional[str]) -> None:
    """Push the saved key onto Settings so providers/__init__ creates
    the right provider on the next access. Mirrors the lastfm overlay
    in main.py — Pydantic Settings only reads .env at startup, so
    Web-UI key edits would otherwise stay invisible to the provider
    registry. Key is attributed by the currently-selected provider —
    the UI only exposes one key slot at a time, so we know whose
    credential this is."""
    from config import settings as app_settings
    provider = _read("ai.provider")
    if provider == "anthropic":
        app_settings.anthropic_api_key = key
    elif provider == "openai":
        app_settings.openai_api_key = key
    # Tear down the cached registry so the next get_provider() call
    # rebuilds with the new credential.
    try:
        from providers import reset as _reset_providers
        _reset_providers()
    except Exception:
        pass
    # The key is one of the two roads gear research has
    gear_research_worker.assistant_changed()


def _store_ai_key(key: Optional[str]) -> None:
    _write("ai.api_key", key)
    provider = _read("ai.provider")
    if provider:
        _write(f"ai.{provider}.api_key", key)
    _apply_api_key_to_runtime(key)


@router.put("/ai/key")
async def put_ai_key(request: Request, opened=boxed(AiKeySubmit)) -> Dict[str, Any]:
    """Set the user-supplied API key. It rides the credential box — the Web
    UI is plain HTTP on the LAN. The owner's assistant traffic goes through
    that account from now on, after every sign-out too: the change is
    said on every page (report_change), set back on the AI screen. The
    answer, sealed, shows the key masked. Validation against the provider's
    API is deferred — the UI's chat surface will surface auth errors on
    first call. Also stored under `ai.<provider>.api_key` so the next
    provider switch preserves it for restoration."""
    req, reply = opened
    key = req.api_key.strip()
    if not key:
        raise HTTPException(status_code=422, detail="Paste a key first")

    def kept() -> Dict[str, Any]:
        act_as_signer(request, _store_ai_key, key)
        report_change("change.ai_key", _said_address(request), act=req.act, provider=_read("ai.provider"))
        # After the act: the state may ask a CLI how it is signed in
        return _ai_state()
    return reply(await asyncio.to_thread(kept))


@router.delete("/ai/key")
def delete_ai_key() -> Dict[str, Any]:
    _store_ai_key(None)
    return _ai_state()


class AiCanonUpdate(BaseModel):
    enabled: bool


@router.put("/ai/canonization")
def put_ai_canonization(req: AiCanonUpdate) -> Dict[str, Any]:
    """Toggle the AI canonization tier (explicit user choice overrides the
    free/paid default)."""
    _write("ai.canonization_enabled", bool(req.enabled))
    return _ai_state()


@router.post("/ai/canonization/run")
def run_ai_canonization() -> Dict[str, Any]:
    """Manual single-flight AI canonization run over the full residue. Returns
    immediately; progress is the Library's word `canonization` + GET /ai. force=
    True so the manual button works even if the auto-trigger gate is off."""
    started = start_aicanon_job(force=True)
    return {"started": started, "queued": not started}


class AiCanonPick(BaseModel):
    """A row of the "Not sure" list: a name's (`key` the library's name) or
    an album's (`key` its id), and the pick the owner saw."""
    kind: Literal["artist", "album"]
    key: str = Field(min_length=1, max_length=500)
    mbid: uuid.UUID

    @model_validator(mode="after")
    def _album_key_is_its_id(self):
        if self.kind == "album":
            self.key = str(uuid.UUID(self.key))
        return self


class AiCanonPicks(BaseModel):
    picks: List[AiCanonPick] = Field(min_length=1, max_length=500)


class AiCanonUndo(AiCanonPicks):
    of: Literal["apply", "refuse"]


def _pick_said() -> None:
    library_counts.moved()
    _tell_library_streams("canonization")


@router.post("/ai/canonization/picks/apply")
def apply_ai_canon_picks(req: AiCanonPicks) -> Dict[str, Any]:
    """The owner's Apply on rows of the "Not sure" list — one, or the rows
    the screen showed (Apply all): each the verdict or the bind a run
    writes, said as his, in the order given. Each row's outcome
    (canon.ai_canon.apply_pick, canon.ai_album.apply_pick); a pick that
    waits is kept for the run MusicBrainz wakes."""
    from canon import ai_album, ai_canon
    out = []
    try:
        for p in req.picks:
            mbid = str(p.mbid)
            try:
                out.append(ai_canon.apply_pick(p.key, mbid) if p.kind == "artist"
                           else ai_album.apply_pick(p.key, mbid))
            except Exception as e:
                # one row's failure is its own: the rest of Apply all goes on
                logger.error("ai canon: the owner's Apply on %s %r failed", p.kind, p.key, exc_info=True)
                out.append({"outcome": "error", "error": str(e)})
    finally:
        _pick_said()
    return {"results": out}


@router.post("/ai/canonization/picks/refuse")
def refuse_ai_canon_pick(req: AiCanonPick) -> Dict[str, Any]:
    """The owner's Not this one: the pick kept against the name or the
    album, never offered or applied again — what the AI applied of it
    before the list was drawn again withdrawn —, and a run of it where the
    tier runs on its own — the model, told the refusal, asked again.
    `asked`: whether that run is the tier's own (else the next run asks);
    `undo`: whether a row of the list was turned, for its Undo to put back;
    `error`: nothing was changed (a verdict to withdraw waits for a dump
    load's end)."""
    from canon import ai_album, ai_canon
    mbid = str(req.mbid)
    try:
        said = (ai_canon.refuse_pick(req.key, mbid) if req.kind == "artist"
                else ai_album.refuse_pick(req.key, mbid))
    except ai_canon.CatalogueLoading as e:
        return {"error": str(e)}
    asked = _aicanon_should_run()
    if said["artists"]:
        start_aicanon_job(artists=said["artists"])
    _pick_said()
    return {"asked": asked, "undo": said["undo"]}


@router.post("/ai/canonization/picks/undo")
def undo_ai_canon_picks(req: AiCanonUndo) -> Dict[str, Any]:
    """Undo, from the toast of an Apply (one row, or Apply all's) or of a
    Not this one: the owner's verdict or bind withdrawn and the files as
    their tags read them, or the refusal gone; each row back on the list.
    Each row's outcome its own: undone, or {"outcome": "error", "error"}."""
    from canon import ai_album, ai_canon
    out = []
    try:
        for p in req.picks:
            mod = ai_canon if p.kind == "artist" else ai_album
            try:
                (mod.undo_apply if req.of == "apply" else mod.undo_refuse)(p.key, str(p.mbid))
                out.append({"outcome": "undone"})
            except ai_canon.CatalogueLoading as e:
                out.append({"outcome": "error", "error": str(e)})
            except Exception as e:
                logger.error("ai canon: the owner's Undo on %s %r failed", p.kind, p.key, exc_info=True)
                out.append({"outcome": "error", "error": str(e)})
    finally:
        _pick_said()
    return {"results": out}


# The registry's pick ids (providers/__init__.py). DEFAULT_PROVIDER may
# also say "none" — the wizard's explicit "no AI" — which seeds nothing.
_SEEDABLE_PROVIDERS = frozenset(
    {"claude_code", "codex", "anthropic", "openai", "openai_compat"})


def seed_ai_provider_from_env() -> None:
    """First boot: the install-time pick reaches the node as environment
    (the wizard's choice through the launcher's backend.env, compose's
    DEFAULT_PROVIDER for Docker), while the `ai.provider` row is what
    every reader consults — chat, the AI screen, the canon tier. Copy
    the pick and its key into the row ONCE, through the same switch the
    Web UI uses; the environment is never read for the pick again, so
    the launcher rewriting backend.env from config.json at each start
    cannot undo a choice made in the Web UI. A row that exists, whatever
    it holds, is the pick. Until 2026-09-22 the wizard's choice never
    reached the row: chat worked through its env fallback while Settings
    said "Not selected" and the canon tier stayed off."""
    if db_query_one("SELECT 1 FROM user_settings WHERE key = 'ai.provider'"):
        return
    provider = _env_provider(app_settings.default_provider)
    if provider not in _SEEDABLE_PROVIDERS:
        return
    key = {"anthropic": app_settings.anthropic_api_key,
           "openai":    app_settings.openai_api_key}.get(provider)
    if key:
        _write(f"ai.{provider}.api_key", key)
    _select_provider(provider)
    logger.info(f"AI provider seeded from the install-time pick: {provider}")


def load_ai_credentials_from_db() -> None:
    """Startup-time overlay: bring DB-stored credentials onto Settings
    so the first request after a backend restart already sees them.
    Called from main.lifespan."""
    try:
        provider = _read("ai.provider")
        key = _read("ai.api_key")
        if not key:
            return
        from config import settings as app_settings
        if provider == "anthropic":
            app_settings.anthropic_api_key = key
        elif provider == "openai":
            app_settings.openai_api_key = key
    except Exception as e:
        logger.warning(f"Failed to load AI credentials from DB: {e}")


# ============================================================
# Claude Code (subscription CLI) state + install + sign-in
# ============================================================

# A single dict tracks the install job while Node's download and npm run
# in a thread (_install_agent); its changes are the Library's word.
_claude_install_state: Dict[str, Any] = {
    "running": False,
    "fetching_node": False,
    "progress": "",
    "error": None,
}


def _node_fetch_mb(node_ver) -> Optional[int]:
    """The Node download an agent's install starts with on this launcher, in
    MB, where Sautium fetches Node and the one found (node_ver) is not 18+."""
    from desktop import db_init
    if node_ver is not None and node_ver[0] >= db_init.NODE_MIN_MAJOR:
        return None
    return db_init.node_download_mb() if db_init.fetches_node() else None


# Two taps of one Install (two tabs) start one job
_agent_install_lock = threading.Lock()


def _install_agent(state: Dict[str, Any], word: str, name: str, install_runtime) -> Dict[str, Any]:
    """A launcher's install of an agent CLI in a worker thread: Node first
    where Sautium fetches it and none of 18+ is found — db_init.install_node,
    the wizard's own — then the CLI at the release's pin with that Node, found
    by its path (desktop.utils), with no restart. A failed download ends it
    with its reason, and the CLI's install is never tried. Its progress and
    end are the Library's word `word`. Idempotent: while a job runs, its
    state."""
    from desktop import db_init
    with _agent_install_lock:
        if state.get("running"):
            return dict(state)
        fetch_node = not db_init.node_serves()
        if fetch_node and not db_init.fetches_node():
            raise HTTPException(
                status_code=400,
                detail=f"{name} needs Node.js 18 or later on the computer Sautium runs on. "
                   "Install it there with your package manager, then try again.",
            )
        state.update({
            "running": True,
            "fetching_node": fetch_node,
            "progress": "" if fetch_node else "Running npm install…",
            "error": None,
        })
    _tell_library_streams(word)

    def _said(msg: str) -> None:
        state["progress"] = msg
        _tell_library_streams(word)

    def _worker():
        try:
            if fetch_node:
                db_init.install_node(_said)
                state["fetching_node"] = False
                _said("Running npm install…")
            ok, msg = install_runtime()
            state["progress"] = msg
            state["error"] = None if ok else msg
        except Exception as e:
            state["error"] = str(e)
        finally:
            state["running"] = False
            state["fetching_node"] = False
            _tell_library_streams(word)
            gear_research_worker.assistant_changed()

    threading.Thread(target=_worker, daemon=True, name=f"{word}-install").start()
    return dict(state)


@router.get("/ai/claude/state")
def get_claude_state(look: bool = False) -> Dict[str, Any]:
    """State machine for the Claude Code subscription CLI. The Web UI
    branches on `state` to show install / sign-in / ready affordances.
    `host_unsupported` means the backend can't shell out (Docker mode)
    and the UI should point the user at the Desktop Launcher.

    When the state transitions to 'ready' we invalidate the providers
    cache so /api/chat picks up the freshly-installed CLI without a
    backend restart.

    `look` is the explicit look at the sign-in — the screen opened, its
    Refresh: the CLI is asked again, so a sign-in made in a terminal shows
    here. The screen's own re-renders (a stream wake, a canon batch) read
    the held verdict. `auth` carries the verdict's facts — a refused
    call's own words among them — for the Sign in panel."""
    from claude_code import (
        auth, get_state, get_claude_executable, is_launcher_mode, signin_snapshot,
    )
    from desktop.utils import detect_node_version
    state = get_state(fresh=look)
    _diag_observe_agent("claude", state)
    if state == "ready":
        from providers import reset as _reset_providers
        _reset_providers()
    node_ver = detect_node_version()
    claude = get_claude_executable()
    launcher = is_launcher_mode()
    return {
        "state":          state,
        "launcher_mode":  launcher,
        "node_version":   ".".join(str(p) for p in node_ver) if node_ver else None,
        # The Node download an install starts with (_install_agent)
        "node_fetch_mb":  _node_fetch_mb(node_ver) if launcher else None,
        "claude_path":    str(claude) if claude else None,
        "install":        dict(_claude_install_state),
        "signin":         signin_snapshot(),
        "signed_in_at":   changed_at("change.signin.claude") if state == "ready" else None,
        "auth":           auth.verdict() if claude else None,
        "version_refused": auth.version_refused(),
        "cannot_run":     auth.cannot_run() if claude else None,
        # An image that fetches Claude Code at its first pick: where that stands
        "agent_install":  agent_install.snapshot() if agent_install.on_demand() else None,
    }


@router.post("/ai/claude/install")
def post_claude_install() -> Dict[str, Any]:
    """Install Claude Code in a worker thread: on an image that fetches it,
    the release's pinned version from npm, checked (agent_install); on the
    launcher, Node where it must be fetched, then the release's pin by `npm
    ci`, its program run before it is kept (_install_agent,
    agent_login.install_pinned) — the AI screen's "Install again" of a
    program that cannot run here too. Returns at once; its
    progress and end are the Library's word `claude`, after which the page
    reads /state again. Idempotent — calling while a job is already running
    returns the in-flight state."""
    from claude_code import is_launcher_mode, install_claude_runtime
    if agent_install.on_demand():
        # The image's own fetch at the release's pin, checked (agent_install):
        # its progress and end are the Library's word `claude`
        return {"agent_install": agent_install.install(asked=True)}
    if not is_launcher_mode():
        raise HTTPException(
            status_code=400,
            detail="Claude Code install is only available in the native launcher. "
                   "Open Sautium's Desktop Launcher to install.",
        )
    return _install_agent(_claude_install_state, "claude", "Claude Code", install_claude_runtime)


# An agent's sign-in is the owner's assistant traffic through whichever
# account it signs into, and it outlasts every sign-out: a sign-in
# that ends signed in is said on every page (report_change, from
# _signin_changed), with the address and the page's `act` its start came
# with — the run's own, known by its `started_at` (a start while one runs
# answers that run, and the latest page is the one told its end as its own)
# — and the token it was started under (`signed_by`), with which it ends
# (_signins_follow_grant). Written with the spawn, under the token that
# asked (_started).
_signin_started: Dict[str, Dict[str, Any]] = {}

# What a run the node ended at a sign-out says (AgentLogin's `cancelled_by`;
# the AI screen's words, app-shell.js _signinEndLine)
SIGNIN_ENDED_BY_SIGN_OUT = "sign_out"


def _started(agent: str, start, signer: Optional[bytes], act: str, address: Optional[str]) -> Dict[str, Any]:
    """A sign-in's spawn (`start`, prepare_signin's) and its record, one act
    under the token that asked (act_as_signer): a change of the grant finds
    every run with the token it was started under. A start that finds the
    run under way answers that run: the latest page is told its end, and
    the run keeps the token that spawned it."""
    snap = start()
    before = _signin_started.get(agent)
    if before is not None and before["started_at"] == snap.get("started_at"):
        signer = before["signed_by"]
    _signin_started[agent] = {"started_at": snap.get("started_at"), "act": act,
                              "address": address, "signed_by": signer}
    return snap


def _signins_follow_grant() -> None:
    """The token of now changed (device_auth.on_grant_change, in the thread
    that changed it): an agent's sign-in under way that a token no longer of
    now started ends — the CLI killed, its end said on the AI screen
    (`cancelled_by`, SIGNIN_ENDED_BY_SIGN_OUT) and as no change, since it
    signed nothing in (B-443). Before, a device signed out with a sign-in
    under way could still finish it on the provider's page: the Codex device
    code typed after "All other devices" signed the node's Codex into an
    account of its choosing. Every paired browser holds the one token, so
    the owner's own sign-in under way ends too; he starts it again under the
    new one. One the host's key started is ended by no change. Under
    _grant_lock, as a start is: the record and its run are read and ended
    in one step, and a run started under the new token is never the one
    ended — a kill and a few reads, nothing that waits for the grant. The
    run's end is logged by its driver ("cancelled: sign_out")."""
    from routers.auth import _secret
    with device_auth._grant_lock:
        for agent, cli in (("claude", claude_code), ("codex", codex_cli)):
            started = _signin_started.get(agent)
            if started is not None and not device_auth.token_lives(_secret(), started["signed_by"]):
                cli.cancel_signin(SIGNIN_ENDED_BY_SIGN_OUT, started_at=started["started_at"])


device_auth.on_grant_change(_signins_follow_grant)


class SigninStart(BaseModel):
    # Codex's device-code flow: for a browser that cannot reach this host's
    # localhost:1455 (a phone). Forced inside a container.
    device: bool = False
    act: str = Field(default="", max_length=64)


class SigninCode(BaseModel):
    code: str = Field(max_length=512)


def _prepare_claude_signin():
    if claude_code.get_claude_executable() is None:
        raise HTTPException(status_code=400, detail="Claude Code is not installed.")
    return claude_code.prepare_signin(lambda s: _signin_changed("claude", s))


@router.post("/ai/claude/signin")
async def post_claude_signin(request: Request, opened=boxed(SigninStart)) -> Dict[str, Any]:
    """Start the headless `claude auth login` (desktop/agent_login.py).
    Returns, sealed, the sign-in snapshot; every later change — the link and
    the paste prompt, the exit — is said as the Library's word `claude`.
    Idempotent while a sign-in runs (the latest start's page is the one its
    end is told to as its own). The CLI is resolved and checked first; the
    act under the token that asked is its spawn alone (act_as_signer)."""
    req, reply = opened
    start = await asyncio.to_thread(_prepare_claude_signin)
    snap = await asyncio.to_thread(act_as_signer, request, _started, "claude", start, signed_by(request),
                                   req.act, _said_address(request))
    await asyncio.to_thread(_diag_signin_opened, "claude", snap["flow"])
    return reply(snap)


@router.post("/ai/claude/signin/code")
async def post_claude_signin_code(request: Request, opened=boxed(SigninCode)) -> Dict[str, Any]:
    """The code the platform page showed (a browser that could not reach
    the CLI's localhost callback), into the CLI's stdin — sealed: it is a
    way into the account being signed into, and the act that signs it in:
    taken under the token that asked (act_as_signer), written to the CLI
    under no lock, since a CLI that stopped reading would block the write."""
    req, reply = opened
    try:
        write = await asyncio.to_thread(act_as_signer, request, claude_code.take_signin_code, req.code)
        await asyncio.to_thread(write)
        snap = claude_code.signin_snapshot()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return reply(snap)


@router.delete("/ai/claude/signin")
def delete_claude_signin() -> Dict[str, Any]:
    import claude_code
    return claude_code.cancel_signin() or {"running": False}


# ============================================================
# OpenAI Codex (subscription CLI) state + install + sign-in
# ============================================================

_codex_install_state: Dict[str, Any] = {
    "running": False,
    "fetching_node": False,
    "progress": "",
    "error": None,
}


@router.get("/ai/codex/state")
def get_codex_state(look: bool = False) -> Dict[str, Any]:
    """State machine for the OpenAI Codex CLI — Web UI branches on
    `state` exactly like the Claude Code screen. Transition to 'ready'
    busts the providers cache so chat picks the CLI up without a
    restart. `look` and `auth` as on the Claude Code screen."""
    from claude_code import is_launcher_mode
    from desktop.utils import detect_node_version
    state = codex_cli.get_state(fresh=look)
    _diag_observe_agent("codex", state)
    if state == "ready":
        from providers import reset as _reset_providers
        _reset_providers()
    node_ver = detect_node_version()
    codex = codex_cli.get_codex_executable()
    launcher = is_launcher_mode()
    return {
        "state":          state,
        "launcher_mode":  launcher,
        "node_version":   ".".join(str(p) for p in node_ver) if node_ver else None,
        "node_fetch_mb":  _node_fetch_mb(node_ver) if launcher else None,
        "codex_path":     str(codex) if codex else None,
        "auth_method":    codex_cli.codex_auth_method(),
        "install":        dict(_codex_install_state),
        "signin":         _public_signin(codex_cli.signin_snapshot()),
        "signed_in_at":   changed_at("change.signin.codex") if state == "ready" else None,
        "auth":           codex_cli.auth.verdict() if codex else None,
        "version_refused": codex_cli.auth.version_refused(),
        "cannot_run":     codex_cli.auth.cannot_run() if codex else None,
    }


@router.post("/ai/codex/install")
def post_codex_install() -> Dict[str, Any]:
    """Codex at the release's pin in a worker thread, Node first where it must
    be fetched (_install_agent, agent_login.install_pinned) — mirror of
    /ai/claude/install."""
    from claude_code import is_launcher_mode
    if not is_launcher_mode():
        raise HTTPException(
            status_code=400,
            detail="Codex install is only available in the native launcher. "
                   "Open Sautium's Desktop Launcher to install.",
        )
    return _install_agent(_codex_install_state, "codex", "Codex", codex_cli.install_codex_runtime)


def _public_signin(snap: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A Codex sign-in as the state shows it to every signed-in browser, in
    the clear: the device code is a way in — whoever types it first at
    OpenAI signs this node into his account, and nothing comes back through
    the node — so the state says only that there is one; a page reads it
    sealed (POST /ai/codex/signin/code), never off the plain wire."""
    if snap is None:
        return None
    return {**snap, "code": None, "code_ready": bool(snap.get("code"))}


def _prepare_codex_signin(device: bool):
    if codex_cli.get_codex_executable() is None:
        raise HTTPException(status_code=400, detail="Codex is not installed.")
    return codex_cli.prepare_signin(lambda s: _signin_changed("codex", s), device=device)


@router.post("/ai/codex/signin")
async def post_codex_signin(request: Request, opened=boxed(SigninStart)) -> Dict[str, Any]:
    """Start the headless `codex login` — mirror of /ai/claude/signin: the
    snapshot sealed in the reply, the spawn alone under the token that asked."""
    req, reply = opened
    start = await asyncio.to_thread(_prepare_codex_signin, req.device)
    snap = await asyncio.to_thread(act_as_signer, request, _started, "codex", start, signed_by(request),
                                   req.act, _said_address(request))
    await asyncio.to_thread(_diag_signin_opened, "codex", snap["flow"])
    return reply(snap)


@router.post("/ai/codex/signin/code")
async def post_codex_signin_code(request: Request, opened=boxed(EmptyPayload)) -> Dict[str, Any]:
    """The device code of the sign-in that runs, sealed — the code the
    public state leaves out (_public_signin): it travels only in a box, and
    only to the token of now, since it signs the node's Codex in to whoever
    types it."""
    _, reply = opened
    snap = await asyncio.to_thread(act_as_signer, request, codex_cli.signin_snapshot)
    return reply({"code": snap.get("code") if snap and snap["running"] else None})


@router.delete("/ai/codex/signin")
def delete_codex_signin() -> Dict[str, Any]:
    import codex_cli
    return codex_cli.cancel_signin() or {"running": False}


# ============================================================
# Albums sort (Artist screen)
# ============================================================

_ALBUMS_SORTS = {
    "release_year", "time_listened", "popularity",
    "recently_added", "a_z",
}


class AlbumsSortUpdate(BaseModel):
    sort: str = Field(..., max_length=40)


def saved_albums_sort() -> str:
    """The album order the person picked last (`albums.sort`): what the
    artist page reads when its request names none (routers/artists)."""
    val = _read("albums.sort")
    return val if val in _ALBUMS_SORTS else "release_year"


@router.put("/albums-sort")
def put_albums_sort(req: AlbumsSortUpdate) -> Dict[str, Any]:
    if req.sort not in _ALBUMS_SORTS:
        raise HTTPException(status_code=400, detail="Unknown sort key")
    _write("albums.sort", req.sort)
    return {"sort": req.sort}


# ============================================================
# Hardware profile (full / standard / lite — HARDWARE-TIERS.md)
# ============================================================

def _hardware_state() -> Dict[str, Any]:
    """The profile this process resolved at its start, and the owner's model
    switch as it is stored now: the two differ from a change of the switch
    until the restart that applies it (`restart_required`) — and on a
    launcher whose stack is ready and not taken (an old copy's leftovers in
    site-packages, ml_stack.foreign), until the start that takes it."""
    import hardware_profile
    import ml_stack
    # Before the profile: an attach between the two would otherwise answer "no
    # models here, and none to come"
    coming = ml_stack.coming()
    profile = hardware_profile.resolve()
    state = profile.describe()
    wanted = hardware_profile.models_switch()
    stage = ml_stack.state() if ml_stack.applies() else None
    state["models_switch"] = wanted
    # The models are not here and on their way: what needs them is shown in
    # its place, unavailable for now
    state["models_coming"] = coming
    state["restart_required"] = (profile.models != "absent" and wanted != profile.ml_available) or bool(
        wanted and stage and profile.models == "absent" and stage["phase"] == "done"
        and stage.get("attached") is False)
    # How long the models stay, and which are in memory now
    state["models_kept"] = models_kept()
    state["models_loaded"] = model_cache.resident_names()
    if not model_cache.kept():
        state["effective"]["prewarm"] = []
    # What this install carries beside the models (an image's build
    # arguments, backend/Dockerfile.mac): a screen that would offer one says
    # "set up without it" instead
    from streaming import service as streaming_service
    # A launcher installs the model stack itself, in the background
    # (ml_stack): where it is on its way, and what turning it on downloads
    state["models_stage"] = stage
    state["image"] = {"models": profile.models != "absent",
                      "assistant_cli": shutil.which("claude") is not None,
                      "streaming": streaming_service.demo_runtime()}
    # The downloaded models on a node that runs none, where the cache is the
    # node's own: its owner may remove them
    if not profile.ml_available and model_cache.store_is_own():
        state["models_cache_bytes"] = model_cache.store_bytes()
    state["machine"] = _machine_name()
    state["software"] = _software()
    # What the setup made this node at its birth ("nano", or None): the
    # models row says what the node is where it was set up without them
    state["birth_preset"] = _read("node.birth_preset")
    # A node a restart policy holds (the image) can be restarted from here
    from claude_code_runner import IN_DOCKER
    state["restartable"] = IN_DOCKER
    # The stop waits for an analysis at its seam: minutes where the models
    # run on the CPU, said where the restart is asked (B-293); on an
    # accelerator, or with no model running, it is under a second
    from desktop.node_stop import ANALYSIS_FINISHES_FIRST
    state["stop_wait"] = (ANALYSIS_FINISHES_FIRST
                          if profile.ml_available and profile.device == "cpu" else None)
    state["quiet"] = _quiet_state()
    # What stopped listening in this process, said until the restart that
    # brings it back (B-379)
    state["listeners_stopped"] = listeners_stopped()
    # This machine names the databases' night window beside the quiet hours
    # (B-291: the two windows meet), where the databases are offered
    if _dumps_offered(mb_job.section(), lb_job.section()):
        state["dumps_window"] = _window_state()
    # The power supply as the background's share runs by it (MORE-BUILD-1,
    # hardware_profile's supply state): the host's read of what it
    # negotiated — this start's, or until it comes the last start's, said as
    # such — and the first dip; no key where neither says anything (a
    # machine with no such reads has no row)
    import power_watch
    read, dip = hardware_profile.supply_read(), power_watch.notice()
    if (read and read["max_current_ma"] is not None) or dip:
        state["power"] = {"max_current_ma": read and read["max_current_ma"],
                          "usb_high": read and read["usb_high"],
                          "read_at": read and read["read_at"] and read["read_at"].isoformat(),
                          "kept": bool(read and read["kept"]),
                          "undervoltage_since": dip and dip["since"],
                          # B-302 (a): the background's model work on one CPU
                          "narrowed": hardware_profile.share_narrowed(profile)}
    return state


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def _quiet_state() -> Dict[str, Any]:
    """The quiet hours as the Settings row shows them: kept or not (and
    whether by the profile's default), the hours as set, their next (or
    present) start and end with their zone's offset from UTC then — the
    screen names the zone by the offset, never by a name the machine words
    (WINDOW-ZONE-1) —, and whether they are on now."""
    hours = _quiet_hours_set()
    start, end = hours.around(time.time())
    return {"on": quiet_on(), "by_default": _read("quiet.enabled") is None,
            "start": hours.start, "hours": hours.hours, "zone": hours.zone,
            "starts_at": _iso(start), "starts_utc_offset_min": hours.utc_offset_min(start),
            "ends_at": _iso(end), "ends_utc_offset_min": hours.utc_offset_min(end),
            "now": load_meter.listening.quiet}


_CPUINFO = "/proc/cpuinfo"


def _machine_name() -> Optional[str]:
    """The board as its kernel names it (a Raspberry Pi's "Model" line —
    /proc/device-tree is masked in a container, /proc/cpuinfo is not); None
    where the kernel names none."""
    try:
        with open(_CPUINFO, encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("Model"):
                    return line.partition(":")[2].strip()[:80] or None
    except OSError:
        pass
    return None


def _software() -> Dict[str, Any]:
    """What this node runs: the version its tree states (the release it was
    cut for, desktop/build_common.py) and the checkout's commit."""
    from config import build_identity
    from desktop import updater
    version = updater.installer_version()
    return {"version": ".".join(map(str, version)) if version != (0, 0, 0) else None,
            **build_identity()}


@router.get("/hardware")
def get_hardware_profile() -> Dict[str, Any]:
    """The tier's selection is automatic (SAUTIUM_PROFILE env is the only
    override, for diagnostics); the model axis is the owner's switch
    (PUT /hardware/models). Feeds the Hardware profile block."""
    return _hardware_state()


class ModelsPrefs(BaseModel):
    on: bool


@router.put("/hardware/models")
def put_models_switch(req: ModelsPrefs) -> Dict[str, Any]:
    """"AI models on this machine". Off removes nothing stored — the node's
    own analysis stays, sealed and served; it only stops making more — and
    applies at the next start: the profile is resolved once a process,
    before anything imports torch. On applies at the next start on a node
    an image holds; a launcher takes the models now (ml_stack.switch_on):
    attached where the stack is installed, installed in the background and
    attached at its end where it is not. A node with no stack to install
    has no switch to move."""
    import hardware_profile
    import ml_stack
    profile = hardware_profile.resolve()
    if ml_stack.applies():
        if req.on and profile.models == "absent" and ml_stack.state()["download_bytes"] == 0:
            raise HTTPException(status_code=409, detail="No AI models exist for this machine")
        _write(hardware_profile.MODELS_SETTING, bool(req.on))
        if req.on:
            ml_stack.switch_on()
        else:
            ml_stack.switch_off()
        return _hardware_state()
    if profile.models == "absent":
        raise HTTPException(status_code=409,
                            detail="This install was set up without the AI models")
    _write(hardware_profile.MODELS_SETTING, bool(req.on))
    return _hardware_state()


@router.post("/hardware/models/install")
def post_models_install() -> Dict[str, Any]:
    """"Try again" of a launcher's model stack whose install stopped: the
    disk asked again, the download goes on from where it stopped."""
    import ml_stack
    if not ml_stack.applies():
        raise HTTPException(status_code=409, detail="This node's image carries its models")
    ml_stack.try_again()
    return _hardware_state()


@router.get("/hardware/models/stage")
def get_models_stage() -> Dict[str, Any]:
    """The launcher's window line: the model stack on its way in, the owner's
    switch, and the accelerator the profile runs on."""
    import hardware_profile
    import ml_stack
    profile = hardware_profile.resolve()
    return {"stage": ml_stack.state() if ml_stack.applies() else None, "models": profile.models,
            "switch": hardware_profile.models_switch(), "device": profile.device, "accel_name": profile.accel_name}


class ModelsKeptPrefs(BaseModel):
    kept: bool


@router.put("/hardware/models/kept")
def put_models_kept(req: ModelsKeptPrefs) -> Dict[str, Any]:
    """"Models in memory": Always, or Only while in use. Applies at once —
    to "only while in use", every model no work holds now is given back; to
    "always", the profile's pre-warm set loads now. Nothing stored is
    removed either way."""
    import hardware_profile
    profile = hardware_profile.resolve()
    if not profile.ml_available:
        raise HTTPException(status_code=409, detail="No AI model runs on this machine")
    _write(hardware_profile.MODELS_KEPT_SETTING, req.kept)
    model_cache.set_kept(req.kept)
    if req.kept and profile.prewarm_keys:
        threading.Thread(target=model_cache.prewarm, args=(profile.prewarm_keys,),
                         daemon=True, name="model-prewarm").start()
    return _hardware_state()


@router.delete("/hardware/models/cache")
def delete_models_cache() -> Dict[str, Any]:
    """"Downloaded models · Remove", on a node that runs none: its owner's
    explicit act on files in the node's own cache folder. Refused while a
    model can still be loaded from them, and where that folder is not the
    node's own (a launcher's is the machine's, shared with every program)."""
    import hardware_profile
    if not model_cache.store_is_own():
        raise HTTPException(status_code=409,
                            detail="The models here are in this machine's shared cache, not Sautium's own")
    if hardware_profile.resolve().ml_available:
        raise HTTPException(status_code=409,
                            detail="The models are in use: turn them off and restart Sautium first")
    return {"freed_bytes": model_cache.remove_store()}


@router.post("/restart")
async def post_restart():
    """"Restart Sautium": the backend ends its own process as a stop does —
    its shutdown runs — and the container's restart policy starts it again.
    Only where such a policy holds the node (the image); a launcher's
    backend is the launcher's to restart. Any signed-in device may ask: it
    can already do everything a signed-in device can."""
    import signal
    from claude_code_runner import IN_DOCKER
    if not IN_DOCKER:
        raise HTTPException(status_code=409, detail="This node is restarted from its launcher")
    from starlette.background import BackgroundTask
    from starlette.responses import JSONResponse
    logger.info("restart asked from the Web UI")
    # Run once this answer has been sent: the stop closes every connection
    return JSONResponse({"restarting": True},
                        background=BackgroundTask(os.kill, os.getpid(), signal.SIGTERM))


# ============================================================
# HQPlayer connection
# ============================================================

class HqplayerPrefs(BaseModel):
    host: Optional[str] = Field(default=None, max_length=255)
    port: Optional[int] = Field(default=None, ge=1, le=65535)


@router.get("/hqplayer")
def get_hqplayer_prefs() -> Dict[str, Any]:
    import hqp_library
    from playback.hqp_backend import _stream_mode
    host, port = hqp_library.driven() or (None, None)
    return {
        "host": host,
        "port": port,
        # How HQPlayer reaches the files — read off its address, never set:
        # by path on this machine, streams from anywhere else.
        "file_access": "stream" if _stream_mode() else "path",
    }


# The pick is written by one writer at a time: a person's, or the node's own
# re-save of it over the address it read (_apply_hqplayer_address's only_if)
_pick_lock = AheadLock(threading.RLock())


def _apply_hqplayer_address(host: Optional[str], port: Optional[int], *,
                            only_if: Optional[str] = None) -> bool:
    """The one place the HQPlayer this node drives is set — the person's
    pick: persisted to user_settings — an HQPlayer on this machine under
    its loopback where the node shares the host's network, never one of
    its LAN addresses (hqp_library.saved_as) — copied onto the runtime settings
    (hqp_library.driven reads the copy), and its link chosen
    (hqp_link.choose) — another HQPlayer's link takes over and the old one
    retires: what it still owes goes, everything else it held gives up. The
    same HQPlayer picked again (any alias) keeps its link, and the build it
    may be in stays watched. Its endpoint row comes from the output's first
    contact (hqp_library.request_sync) or the next scan — never from here:
    a save must return at once, not after two control round-trips. A port
    alone moves a chosen HQPlayer's port and chooses none. `only_if`: the
    node's own re-save (hqp_library.ensure_endpoint, B-362), written only
    over the pick it read — one pick written at a time (_pick_lock), so a
    person's pick since stays his. Whether it was written."""
    with _pick_lock:
        import hqp_library
        from config import settings as app_settings
        from playback import hqp_benchmark, hqp_link
        before = hqp_link.selected()
        if only_if is not None and _read("hqplayer.host") != only_if:
            return False
        if host is not None:
            host = hqp_library.saved_as(host)
            _write("hqplayer.host", host)
            app_settings.hqplayer_host = host
        if port is not None:
            _write("hqplayer.port", port)
            app_settings.hqplayer_port = port
        address = hqp_library.driven()
        if address is None:
            return True
        logger.info("HQPlayer settings updated: host=%s, port=%s", *address)
        if hqp_link.choose(*address) is not before and before is not None:
            # Another HQPlayer chosen: a run cut short on the one before owes
            # its put-back no more
            hqp_benchmark.left_by_person(before.host, before.port, "another HQPlayer was chosen")
            from playback import hqp_ab
            hqp_ab.left_by_person(before.host, before.port)
        # The HQPlayer on this machine is another one, or none now: its watch follows
        import hqp_here
        hqp_here.follow()
        return True


@router.put("/hqplayer")
def put_hqplayer_prefs(req: HqplayerPrefs) -> Dict[str, Any]:
    """Update the HQPlayer endpoint by address (the Output picker's own
    path is PUT /output with `hqplayer`). When HQPlayer is the selected
    output and the address names another HQPlayer, the backend is detached
    and re-attached, so a new address takes effect at once — and with it
    the way files reach it, read off that address: the attach mirrors the
    canonical queue in the URI form the address dictates. Another alias of
    the HQPlayer driven changes nothing in playback (its link dials it).
    (activate() is a no-op for an already-active type,
    so a plain re-activate would leave HQPlayer holding URIs of the old
    form.)"""
    from playback.manager import OutputHeld, manager
    if req.host is not None:
        req.host = req.host.strip()
        if not req.host:
            raise HTTPException(status_code=400, detail="hqplayer.host is required")
    # Not while the benchmark drives HQPlayer: its connection follows the
    # address, and nothing of the change is written meanwhile.
    try:
        with manager.output_change():
            from playback import hqp_link
            before = hqp_link.selected()
            _apply_hqplayer_address(req.host, req.port)
            # Only when HQPlayer IS the selection. Unset no longer means
            # "HQPlayer may have it" — an unset output resolves to this
            # device, so saving an address here must not quietly move
            # playback. Nothing is sent to the previous endpoint
            # (stop_old=False): an HQPlayer the owner just pointed away from
            # is left as it was. Another alias of the HQPlayer driven is the
            # same HQPlayer: it stays attached as it is.
            if (_read("output.type") == "hqplayer"
                    and not (hqp_link.selected() is before
                             and getattr(manager.active, "link", None) is before)):
                from routers.player import _hqp_configured, stop_status_poller
                if _hqp_configured():
                    # Registered before anything is released, as the picker
                    # does: a Stop an earlier switch away still owes the
                    # HQPlayer at this address is superseded
                    hqp_link.chosen().accept("attach")
                    manager.activate(None, stop_old=False)
                    try:
                        manager.activate("hqplayer")
                    except Exception as e:
                        # The address is saved either way; the picker shows
                        # the endpoint as disconnected until it answers.
                        logger.warning("HQPlayer re-attach after a settings change "
                                       "failed: %s", e)
                else:
                    stop_status_poller()
    except OutputHeld as e:
        raise HTTPException(status_code=409, detail=str(e))
    return get_hqplayer_prefs()


class OutputPrefs(BaseModel):
    type: Optional[str] = None          # 'hqplayer' | 'local' | 'dlna'
    device_id: Optional[str] = None     # local: "{hostapi}::{name}"
    exclusive: Optional[bool] = None    # local: WASAPI exclusive mode
    renderer: Optional[Dict[str, Any]] = None   # dlna: {udn, location, name}
    hqplayer: Optional[Dict[str, Any]] = None   # hqplayer: {host, port} — WHICH HQPlayer
    stream_quality: Optional[str] = None    # lossless | opus_192 | opus_96


@router.get("/output")
def get_output_prefs() -> Dict[str, Any]:
    from playback import hqp_link
    from playback.manager import manager
    hold = manager.held
    link = hqp_link.selected()
    return {
        "type": _read("output.type"),
        "device_id": _read("output.local_device"),
        "exclusive": bool(_read("output.local_exclusive")),
        "renderer": _read("output.dlna_renderer"),
        "stream_quality": _read("output.stream_quality") or "lossless",
        # What the output is lent to (the HQPlayer benchmark), and what
        # HQPlayer's link refuses a person's command with now, in its words
        # (HqpLink.busy) — the MCP assistant quotes both to keep its HQPlayer
        # tools off meanwhile.
        "held": hold["label"] if hold else None,
        "busy": link.busy() if link is not None else None,
    }


@router.put("/output")
def put_output_prefs(req: OutputPrefs) -> Dict[str, Any]:
    """Select the playback output (Output picker). Persisted, then applied
    live: the old backend stops what it plays (an HQPlayer building or not
    answering is stopped once it answers, and `hqplayer_stop` tells the
    person so), the canonical queue survives, and the new output takes the
    old one's place in it — the track, the second, playing or paused as it
    was: a play press once the change is over, through the play gate as any
    other (one it did not take is said in `resume_refused`). The HQPlayer
    or the renderer already driven, picked again, stays the output as it
    is."""
    from playback.manager import OutputHeld, manager

    # Not while the benchmark has the output: checked under the lock a hold
    # takes, so nothing of the change is written while one lasts.
    try:
        with manager.output_change():
            out, spot = _put_output_prefs(req)
    except OutputHeld as e:
        raise HTTPException(status_code=409, detail=str(e))
    if spot is not None and spot.playing:
        refused = _play_on()
        if refused:
            out["resume_refused"] = refused
    return out


def _play_on() -> Optional[str]:
    """The play press that carries playing across an output switch, as the
    person's own would go (routers.player._transport): None when the new
    output took it, else what it said."""
    from routers.player import _transport
    try:
        answer = _transport(True, "play_on")
    except HTTPException as e:
        return str(e.detail)
    return None if answer.get("ok") else (answer.get("refusal") or "the output did not take Play")


def _put_output_prefs(req: OutputPrefs) -> tuple:
    """The change itself, under the output-change locks. Returns the answer
    and where the output left switched from stood (PlaybackManager.spot),
    None when the output did not change."""
    from playback.manager import manager
    # Every field is checked before anything is written or chosen: a 400
    # after the HQPlayer address was applied left the output on a link the
    # choice had retired.
    if req.type is not None and req.type not in ("hqplayer", "local", "dlna", "browser"):
        raise HTTPException(status_code=400, detail=f"unknown output type: {req.type}")
    if req.type == "local":
        from playback.local import devices as local_devices
        if not local_devices.list_devices():
            raise HTTPException(
                status_code=409,
                detail="No local audio devices — the backend must run natively "
                       "(launcher mode) for WASAPI/ASIO/CoreAudio output")
    if req.type == "dlna" and not (req.renderer or _read("output.dlna_renderer")):
        raise HTTPException(status_code=409, detail="No DLNA renderer selected")
    renderer = None
    if req.renderer:
        from pydantic import ValidationError

        from routers.player import RendererRecord
        try:
            renderer = RendererRecord.model_validate(req.renderer).model_dump(exclude_none=True)
        except ValidationError as e:
            raise HTTPException(status_code=400, detail=f"renderer: {e.errors()[0]['msg']}")
    if req.stream_quality is not None and req.stream_quality not in ("lossless", "opus_192",
                                                                     "opus_96"):
        raise HTTPException(status_code=400, detail=f"unknown stream quality: {req.stream_quality}")
    address = None
    if req.hqplayer is not None:
        # The picker lists every HQPlayer found or added; the tapped one
        # becomes THE HQPlayer this node drives — its address is the
        # selection, exactly as a renderer's record is for DLNA.
        host = str(req.hqplayer.get("host") or "").strip()
        if not host:
            raise HTTPException(status_code=400, detail="hqplayer.host is required")
        raw = req.hqplayer.get("port") or 4321
        try:
            port = int(raw)
        except (TypeError, ValueError):
            port = None
        if port is None or not 1 <= port <= 65535:
            raise HTTPException(status_code=400, detail=f"hqplayer.port is not a port: {raw!r}")
        address = (host, port)
    if req.type == "hqplayer" and address is None:
        # A pick names its HQPlayer: no default address stands in for one
        # (until 2026-11-22 the config's 127.0.0.1 was written here)
        import hqp_library
        if hqp_library.driven() is None:
            from playback.hqp_link import NOT_CHOSEN
            raise HTTPException(status_code=409, detail=NOT_CHOSEN)

    if address is not None:
        _apply_hqplayer_address(*address)
    if req.stream_quality is not None:
        _write("output.stream_quality", req.stream_quality)
    if req.type is not None:
        _write("output.type", req.type)
    if req.device_id is not None:
        _write("output.local_device", req.device_id or None)
    if req.exclusive is not None:
        _write("output.local_exclusive", bool(req.exclusive))
    if req.renderer is not None:
        from routers.player import choose_renderer
        choose_renderer(renderer)

    # A quality-only change must NOT re-activate the output (that would cut
    # the current track). It just alters the next track's media URL —
    # exactly the "current track plays out, change applies from the next
    # one" behavior. Re-activate only when the output identity changed.
    if not (req.type is not None or req.device_id is not None
            or req.exclusive is not None or req.renderer is not None
            or req.hqplayer is not None):
        return get_output_prefs(), None

    otype = _read("output.type")
    told = None         # what the person is told of a Stop the old output still owes
    # Where the music is — read before the detach, whose "disconnected"
    # wipes it: the new output starts there
    spot = manager.spot()
    try:
        if otype == "browser":
            told = manager.activate(None)
            manager.activate("browser", spot=spot)
        elif otype == "dlna":
            renderer = _read("output.dlna_renderer")
            active = manager.active
            if active is not None and active.id == "dlna" and active.drives(renderer):
                # The renderer already driven, picked again, stays the output
                # as it is — a play press made on it goes on there — and is
                # attached again only where it answers no more, as a play
                # press finds it. Let go and attached afresh, a re-pick while
                # the play gate attached the phone loaded its track twice,
                # once from the instance let go (2026-11-01)
                manager.answering()
                spot = None
            else:
                told = manager.activate(None)
                manager.activate("dlna", spot=spot, renderer=renderer)
        elif otype == "local":
            # Deactivate first — re-selecting "local" with a different device
            # must reconstruct the engine, and activate() is idempotent per type.
            told = manager.activate(None)
            manager.activate("local", spot=spot,
                             device_id=_read("output.local_device"),
                             exclusive=bool(_read("output.local_exclusive")))
        elif otype == "hqplayer":
            from playback import hqp_link
            link = hqp_link.chosen()
            # The HQPlayer already driven, picked again, stays the output as
            # it is — no detach, no attach: its DSP change, a resume, its
            # spot go on (the link took the alias picked, choose)
            if getattr(manager.active, "link", None) is not link:
                # Registered before anything is released: a Stop an earlier
                # switch away still owes this HQPlayer (its answer awaited
                # through a build or a silence) is superseded, even if it
                # answers while the output it switched to is let go
                link.accept("attach")
                told = manager.activate(None)
                manager.activate("hqplayer", spot=spot)
            else:
                spot = None     # no change: the HQPlayer plays on as it does
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))
    notify_library_subscribers()   # the guidance trail reads output.type
    out = get_output_prefs()
    if told:
        out["hqplayer_stop"] = told
    return out, spot


def load_hqplayer_from_db() -> None:
    """The process's copy of the person's saved pick (hqp_library.driven),
    made at the start: the saved host and port, or none. The environment's
    HQPLAYER_HOST is dropped here — it was the choice of an install older
    than the Output picker, which db_migrate's hqp_choice_v1 saved once; left
    in place it was the address every "saved, else the default" reader
    dialled on a node whose owner chose no HQPlayer. Dropped before the
    read: a failed read leaves no default behind. A pick of this machine at
    one of its addresses is saved under the loopback here (hqp_library.
    saved_as), as a pick is since 2026-12-10."""
    import hqp_library
    from config import settings as app_settings
    app_settings.hqplayer_host = None
    host = _read("hqplayer.host")
    port = _read("hqplayer.port")
    if (host and hqp_library.saved_as(host) != host
            and hqp_library.pick_proven_here(host, int(port or 4321))):
        # Picked at one of this machine's addresses before a pick of it was
        # saved under its loopback (B-362): saved so now — once its row
        # proves it this machine's HQPlayer (a café's DHCP may give the
        # machine the address of the box picked at home). Read at every
        # start, never once — an address not on its interface yet (a Pi
        # before its network is up) is the next start's to read
        logger.info("the HQPlayer on this machine, picked at one of its addresses, is saved as the loopback")
        host = hqp_library.saved_as(host)
        _write("hqplayer.host", host)
    if host:
        app_settings.hqplayer_host = host
        app_settings.hqplayer_port = int(port or 4321)


# ============================================================
# Network preferences (Sync & P2P's until 2026-12-08)
# ============================================================

# Told, on the route's thread, when the owner moves the relay switch (main.py:
# a Docker node's directory listing); a launcher's P2PManager hears the move
# by its NOTIFY instead. A hook hands its work on, never waits.
relay_hooks: list = []


class SyncPrefs(BaseModel):
    p2p_enabled:             Optional[bool] = None
    pass_on:                 Optional[bool] = None
    auto_interval_min:       Optional[int]  = None  # null disables
    announce_limit:          Optional[int]  = None  # rare-artist tail size
    carry_limit:             Optional[int]  = None  # foreign tracks carried
    background_enrichment:   Optional[bool] = None
    after_music_min:         Optional[Literal[AFTER_MUSIC_CHOICES]] = None
    reanalyze_imported:      Optional[bool] = None
    relay_enabled:           Optional[bool] = None
    diagnostics_enabled:     Optional[bool] = None


@router.put("/sync")
def put_sync_prefs(req: SyncPrefs) -> Dict[str, Any]:
    if req.p2p_enabled is not None or req.pass_on is not None:
        # The writes and their event commit together, and the event is all
        # the move says: each runtime's serving and requesters follow it from
        # their own read of it — this process's peer surface, its Discovery
        # chip and guidance trail, a Docker node's walk and LAN beacon
        # (routers/sync's listener and sharing_hooks), and the launcher's
        # (desktop/p2p/p2p_manager._sharing_changed): not at a cache's expiry,
        # and a node turned back on asks the network now, not at the walk's
        # next interval. A move is never kept that they do not hear.
        with transaction() as cur:
            if req.pass_on is not None:
                cur.execute(_WRITE, ("sync.pass_on", json.dumps(bool(req.pass_on))))
            if req.p2p_enabled is not None:
                cur.execute(_WRITE, ("sync.p2p_enabled", json.dumps(bool(req.p2p_enabled))))
            cur.execute("NOTIFY sautium_sharing")
    if req.auto_interval_min is not None:
        # None gets coerced to null serverside via _write — explicit
        # 0 here means "every 0 min" (disabled in the UI). We store
        # the raw int; UI maps 0/null → "Disabled".
        _write("sync.auto_interval_min",
               int(req.auto_interval_min) if req.auto_interval_min > 0 else None)
    if req.announce_limit is not None:
        _write("sync.announce_limit",
               int(req.announce_limit) if req.announce_limit > 0 else None)
    if req.carry_limit is not None:
        _write("sync.carry_limit",
               int(req.carry_limit) if req.carry_limit > 0 else None)
    if req.after_music_min is not None:
        _write("enrichment.after_music_min", int(req.after_music_min))
        tail_changed()
    if req.reanalyze_imported is not None:
        # What the analysis rows count as done follows it (provenance.pending_sql)
        if _write("enrichment.reanalyze_imported", bool(req.reanalyze_imported)):
            library_counts.moved()
    if req.relay_enabled is not None:
        _write("p2p.relay_enabled", bool(req.relay_enabled))
        if not req.relay_enabled:
            # The slots already held end now — on this surface here, on a
            # launcher's peer server from its LISTEN (p2p_manager).
            from routers.peer_chat import close_relay_clients
            close_relay_clients()
        db_execute("NOTIFY sautium_relay_on" if req.relay_enabled else "NOTIFY sautium_relay_off")
        for hook in relay_hooks:
            hook()
    if req.diagnostics_enabled is not None:
        _write("support.diagnostics_enabled", bool(req.diagnostics_enabled))
        # A support request waiting for the person is withdrawn by the
        # switch: every open tab drops its notice now
        db_execute("NOTIFY sautium_notices")
    if req.background_enrichment is not None:
        want = bool(req.background_enrichment)
        _write("enrichment.background_enabled", want)
        # Drive the loop directly off the flag — the toggle is the
        # source of truth, so the persisted value and the running
        # thread can never disagree.
        try:
            import background_enrichment
            if want:
                background_enrichment.start()
            else:
                background_enrichment.stop()
        except Exception as e:
            logger.warning(f"background_enrichment toggle failed: {e}")
    return _sync_state()


# An IANA name as a browser's Intl API gives it (`Europe/Kyiv`, `UTC`,
# `America/Argentina/Buenos_Aires`, `Etc/GMT+3`)
_ZONE_PATTERN = r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}$"


class DumpPrefs(BaseModel):
    auto_update: Optional[bool] = None
    # The browser's zone, sent with the switch: the night's window is read in
    # it from the first switch on, not only once the person moves the window
    zone: Optional[str] = Field(None, max_length=64, pattern=_ZONE_PATTERN)


def _dump_prefs(job: DumpJob, req: DumpPrefs) -> Dict[str, Any]:
    if req.auto_update is not None:
        _write(f"{job.prefix}.auto_update", bool(req.auto_update))
        if req.auto_update and req.zone and not _read("dumps.window_zone"):
            _write("dumps.window_zone", req.zone)
        nightly.changed()
    return job.section()


class QuietPrefs(BaseModel):
    """The quiet hours' row: its switch, or the hours (a start hour and a
    length, the browser's zone with them). The zone with the switch is kept
    only where none was: the hours are read in it from the first switch on."""
    enabled: Optional[bool] = None
    start: Optional[int] = Field(None, ge=0, le=23)
    hours: Optional[int] = Field(None, ge=1, le=23)
    zone: Optional[str] = Field(None, max_length=64, pattern=_ZONE_PATTERN)


@router.put("/hardware/quiet")
def put_quiet_hours(req: QuietPrefs) -> Dict[str, Any]:
    """"Quiet hours": the heavy background work waits inside them as it
    waits for the music (QUIET-PI-1). Applies at once — a pass under way
    holds at its next seam, and the hours' end wakes what they held."""
    if (req.start is None) != (req.hours is None):
        raise HTTPException(status_code=422, detail="The hours need their start and their length")
    if req.enabled is not None:
        _write("quiet.enabled", req.enabled)
        if req.enabled and req.zone and not _read("quiet.window_zone"):
            _write("quiet.window_zone", req.zone)
    if req.start is not None:
        _write("quiet.window_start", req.start)
        _write("quiet.window_hours", req.hours)
        _write("quiet.window_zone", req.zone)
    quiet_changed()
    return _hardware_state()


class QuietZone(BaseModel):
    zone: str = Field(..., max_length=64, pattern=_ZONE_PATTERN)


@router.put("/hardware/quiet/zone")
def put_quiet_zone(req: QuietZone) -> Dict[str, Any]:
    """The person's zone, said by the first page that connects while the
    node knows none: the quiet hours are kept on by default where the models
    run on the CPU, and a node's own clock is no word for the person's — a
    container's is UTC. Kept only where none is, in one statement: a page
    that set the hours meanwhile (put_quiet_hours, its own zone) or another
    first page keeps its zone. A zone this machine's tz database lacks is
    kept as the hours' own is (load_meter._zone: the machine's time)."""
    global _hours_zone_known
    if db_query_one(_WRITE_IF_NONE, ("quiet.window_zone", json.dumps(req.zone))):
        quiet_changed()
    else:
        # One is stored: a flag a slower read left False asks no page again
        with _hours_zone_lock:
            _hours_zone_known = True
    return {"zone": _read("quiet.window_zone")}


class DumpWindow(BaseModel):
    # None: the window opens at the quiet hours' end, as one never set does
    start: Optional[int] = Field(..., ge=0, le=23)
    hours: int = Field(..., ge=1, le=12)
    zone: Optional[str] = Field(None, max_length=64, pattern=_ZONE_PATTERN)


def _window_state() -> Dict[str, Any]:
    """The window as the Offline databases screen shows it: the hours, the
    zone they are read in (None: the machine's own), its next opening with
    that zone's offset from UTC then — the screen names the zone by that
    offset, never by a name the machine words in its own language (B-252) —
    and the next check."""
    w = nightly.window()
    opens = w.next_start(time.time())
    at = nightly.next_at
    # A window wholly inside the quiet hours never begins a load: the jobs
    # wait them out, and its end comes first (QUIET-PI-1)
    quiet = quiet_window()
    inside = False
    if quiet is not None:
        quiet_start, quiet_end = quiet.around(opens)
        inside = quiet_start <= opens and opens + w.hours * 3600 <= quiet_end
    # Never set, the start is the default's — the quiet hours' end where the
    # node keeps them: a change of the length alone keeps it so
    start_set = _read("dumps.window_start") is not None
    return {"start": w.start, "hours": w.hours, "zone": w.zone, "start_set": start_set,
            "opens_at": datetime.fromtimestamp(opens, timezone.utc).isoformat(),
            "opens_utc_offset_min": w.utc_offset_min(opens),
            "next_check_at": datetime.fromtimestamp(at, timezone.utc).isoformat() if at else None,
            "inside_quiet": inside}


@router.put("/databases/window")
def put_dump_window(req: DumpWindow) -> Dict[str, Any]:
    """The night's window, set by the person: its hours in the zone their
    browser names (DUMP-NIGHT-1)."""
    _write("dumps.window_start", req.start)
    _write("dumps.window_hours", req.hours)
    _write("dumps.window_zone", req.zone)
    # The next check is the thread's to compute: the screen hears it on the
    # library wake that follows
    nightly.changed()
    return {"success": True}


def _dump_delete(job: DumpJob) -> Dict[str, Any]:
    """Remove a local dump. The wizard pre-ticks the download when the disk
    allows it; this is the other half of that bargain."""
    try:
        result = job.delete()
    except (DumpBusy, RuntimeError) as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.error(f"{job.family} dump delete failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    notify_library_subscribers()
    return {"success": True, **result}


def _dump_cancel(job: DumpJob) -> Dict[str, Any]:
    """Stop the family's download or load, wherever it is; what it fetched
    stays on the disk for the next one."""
    if not job.cancel():
        raise HTTPException(status_code=409, detail="There is nothing left to cancel.")
    return {"success": True}


def _dump_delete_kept(job: DumpJob) -> Dict[str, Any]:
    """Remove what a download left on the disk, the database beside it kept."""
    try:
        return {"success": True, "freed_bytes": job.delete_kept()}
    except DumpBusy as e:
        raise HTTPException(status_code=409, detail=str(e))
    except OSError as e:
        logger.error("%s: the kept download was not deleted: %s", job.family, e)
        raise HTTPException(status_code=500, detail=str(e))


def _dump_status(job: DumpJob) -> Dict[str, Any]:
    """Dump state + disk budget in one read — what the assistant's
    *_dump_status tool quotes before offering (or declining) a download —
    and what in the machine stands against it, if anything."""
    try:
        return {**job.section(), "disk": {**job.disk_budget(), "obstacle": dump_common.obstacle()}}
    except dump_common.NoDatabase as e:
        raise HTTPException(status_code=503, detail=str(e))


def _dump_update(job: DumpJob, force: bool) -> Dict[str, Any]:
    """Download (if newer) + load a dump in the background (queued behind a
    running job of the other family). Asked for one that runs already — a
    nightly check's, another page's, a cut load the start finishes — that one
    is the answer (`running`), and the screens draw it."""
    try:
        job.start(force)
    except InsufficientDisk as e:
        raise HTTPException(status_code=507, detail=str(e))
    except dump_common.NoDatabase as e:
        raise HTTPException(status_code=503, detail=str(e))
    except StillCancelling as e:
        raise HTTPException(status_code=409, detail=str(e))
    except DumpBusy:
        notify_library_subscribers()
        return {"success": True, "running": True}
    return {"success": True, "running": False}


@router.put("/musicbrainz")
def put_mb_prefs(req: DumpPrefs) -> Dict[str, Any]:
    return _dump_prefs(mb_job, req)


@router.post("/musicbrainz/delete")
def mb_delete() -> Dict[str, Any]:
    return _dump_delete(mb_job)


@router.get("/musicbrainz/status")
def mb_status() -> Dict[str, Any]:
    return _dump_status(mb_job)


@router.post("/musicbrainz/update")
def mb_update(force: bool = False) -> Dict[str, Any]:
    return _dump_update(mb_job, force)


@router.post("/musicbrainz/cancel")
def mb_cancel() -> Dict[str, Any]:
    return _dump_cancel(mb_job)


@router.post("/musicbrainz/kept/delete")
def mb_delete_kept() -> Dict[str, Any]:
    return _dump_delete_kept(mb_job)


@router.put("/listenbrainz")
def put_lb_prefs(req: DumpPrefs) -> Dict[str, Any]:
    return _dump_prefs(lb_job, req)


@router.post("/listenbrainz/delete")
def lb_delete() -> Dict[str, Any]:
    return _dump_delete(lb_job)


@router.get("/listenbrainz/status")
def lb_status() -> Dict[str, Any]:
    return _dump_status(lb_job)


@router.post("/listenbrainz/update")
def lb_update(force: bool = False) -> Dict[str, Any]:
    return _dump_update(lb_job, force)


@router.post("/listenbrainz/cancel")
def lb_cancel() -> Dict[str, Any]:
    return _dump_cancel(lb_job)


@router.post("/listenbrainz/kept/delete")
def lb_delete_kept() -> Dict[str, Any]:
    return _dump_delete_kept(lb_job)


@router.get("/databases")
def get_databases() -> Dict[str, Any]:
    """Read for the Offline databases screen — every optional bulk dump this
    node can hold, in one round-trip. Its own endpoint rather than a field on
    /phantoms: that payload counts the whole phantom layer (~0.4 s) and this
    screen wakes on every load-progress tick. A new dump family is a key
    here and an entry in the UI's DUMP_FAMILIES."""
    # `offered`: More's tile and the pointers to the screen; where they are
    # not, `obstacle` is why, and the screen says it
    mb, lb = mb_job.section(), lb_job.section()
    return {"musicbrainz": mb, "listenbrainz": lb, "window": _window_state(),
            "offered": _dumps_offered(mb, lb), "obstacle": dump_common.obstacle()}


def _dumps_offered(*sections: Dict[str, Any]) -> bool:
    """Whether this node offers the offline databases: where its machine can
    carry them (dump_common.obstacle), or where it holds one — a restore, an
    owner who loaded it before — or loads it now: shown there as anywhere.
    `sections`: DumpJob.section() of each family."""
    return any(s["loaded"] or s["update"]["running"] for s in sections) or dump_common.obstacle() is None


# ============================================================
# The library's folders (library_root.py; LIBRARY-FOLDERS-1)
# ============================================================

@router.get("/library/left-out")
def get_library_left_out() -> Dict[str, Any]:
    """The files the scans met and did not add, by reason and folder
    (left_out.listed). The one route that names them: the Library's payload
    and the scan's status, which a support bundle carries, hold counts."""
    import left_out
    return {"reasons": left_out.listed()}


@router.get("/library/not-analysed")
def get_library_not_analysed() -> Dict[str, Any]:
    """The files of the library that get no analysis, by reason and folder
    (not_analysed.listed). The one route that names them, as the route above
    is for the files not added."""
    import not_analysed
    return {"reasons": not_analysed.listed()}


@router.get("/library/places")
def get_library_places(under: Optional[str] = Query(None, max_length=4096)) -> Dict[str, Any]:
    """The folder sheet's listing: the places an added folder can start at,
    or the folders of `under` and where it stands against the library. Only
    what stays under a root is ever listed; every name in the answer is a
    stranger's text."""
    import library_root
    try:
        return library_root.places(under)
    except library_root.Refused as e:
        raise HTTPException(status_code=400 if library_root.picks() else 409, detail=str(e))


# Held from a new folder's row to its scan's request. Its watch, armed between
# them, walks every folder in it, and in that time an empty Home must not call
# it a folder that no scan will read (routers/home.why_empty)
folder_coming = threading.Lock()


class LibraryFolderAdd(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


@router.post("/library/folders")
def add_library_folder(req: LibraryFolderAdd, request: Request) -> Dict[str, Any]:
    """"Add this folder" (the sheet; a new disk's Add; the launcher's
    window): stored, its watch armed, and the folder scanned for what is
    there — the rest of the library is not walked. Folders it takes in go
    with their watches. On a launcher the folder is any the OS gives, so
    only the launcher's own call adds one — the person at the machine, the
    OS's dialog — never a page's (LIBRARY-FOLDERS-1 Q5)."""
    import library_root
    from main import request_scan
    from scanner import drop_look
    if library_root.kind() == "launcher" and getattr(request.state, "signer", None) != "host":
        raise HTTPException(status_code=403, detail="Folders are added in the Sautium window on this computer.")
    with folder_coming:
        try:
            added = library_root.add(req.path)
        except library_root.Refused as e:
            raise HTTPException(status_code=409 if library_root.kind() == "setup" else 400, detail=str(e))
        for path in added["merged"]:
            library_watch.forget(path)
            drop_look(path)
        path = added["folder"]["path"]
        library_watch.add(path)
        library_root.offer_again()          # a disk added is no longer offered
        # Where the mount delivers no events the watch queues nothing: asked here
        request_scan({path: True}, explicit=True, by_person=True)
    db_execute("NOTIFY sautium_notices")
    notify_library_subscribers()
    return {"folder": {**added["folder"], "name": library_root.folder_name(added["folder"])},
            "merged": added["merged"]}


@router.post("/library/folders/{folder_id}/forget")
async def forget_library_folder(folder_id: int) -> Dict[str, Any]:
    """"Forget this disk (folder) and its albums": the plan of what it alone
    holds, asked as every removal is (scan.prune_plan, kind "folder")."""
    from main import scan_forget
    return await scan_forget(folder_id)


@router.post("/library/elsewhere/forget")
async def forget_elsewhere() -> Dict[str, Any]:
    """The copies under no folder of the library ("Elsewhere"): the same
    plan and question."""
    from main import scan_forget
    return await scan_forget(None)


class PhantomPrefs(BaseModel):
    enabled:        Optional[bool] = None
    radio_streamed: Optional[bool] = None
    # a place's own switch, by its name (PHANTOM_PLACES): any other is refused
    places:         Dict[Literal[PHANTOM_PLACES], bool] = Field(default_factory=dict)


@router.get("/phantoms")
def get_phantom_state() -> Dict[str, Any]:
    """Read for the Beyond your library screen. Its own endpoint rather than a
    field on /library: its counts are counted only when a read wants them
    after the library's word (library_counts), and the Library screen's
    reads would otherwise want them at every word."""
    return _phantom_section()


@router.get("/phantoms/places")
def get_phantom_places() -> Dict[str, Any]:
    """The switches alone (phantom_places), without the screen's counts: what
    the assistant's MCP tools read for their own SQL (search_tracks) — the
    pages hear them on their stream (`phantoms`)."""
    return phantom_places()


@router.put("/phantoms")
def put_phantom_prefs(req: PhantomPrefs) -> Dict[str, Any]:
    before = phantom_places()
    if req.radio_streamed is not None:
        # Read at each radio batch: a station playing takes it at its next fill
        _write("radio.streamed", bool(req.radio_streamed))
    for place, on in req.places.items():
        # Read at each request of the place: its pages ask again at the word
        _write(f"phantoms.{place}", on)
    moved = req.enabled is not None and _write("discovery.phantom_layer", bool(req.enabled))
    after = phantom_places()
    if after != before:
        _tell_phantoms()
    if phantoms_shown("recommendations", after) != phantoms_shown("recommendations", before):
        # The ranking under the new value is built by its listener; a Home
        # visit before that builds it itself (home._Ranking.album_ids)
        from routers import home
        db_execute(f"NOTIFY {home.PLACE_CHANNEL}")
    if req.enabled is None:
        return _phantom_section()
    # Streaming follows the library: its providers, yt-dlp's build and the
    # refresh loop start and stop here
    from config import settings as app_settings
    from streaming import service as streaming_service
    streaming_service.follow_switch(app_settings)
    if req.enabled:
        # Imported scrobbles waiting on names only the phantom layer can place.
        from canon import scrobbles
        scrobbles.wake()
    if req.enabled and moved:
        # The curated albums a start skipped while the library was off: the
        # start's import, run now by the Load again's worker (B-317)
        import seed_import
        if seed_import.bundle_info() is not None:
            threading.Thread(target=seed_import.load_again, kwargs={"by_owner": False},
                             daemon=True, name="seed-import").start()
    return _phantom_section()


@router.post("/phantoms/seed")
def post_phantom_seed() -> Dict[str, Any]:
    """The owner's Load again: the curated albums' import, cut off at an
    earlier attempt, run now as his (seed_import.load_again) — the
    answer is its outcome; 409 while one runs."""
    import seed_import
    if seed_import.bundle_info() is None:
        raise HTTPException(status_code=404, detail="This release carries no seed")
    out = seed_import.load_again()
    if out is None:
        raise HTTPException(status_code=409, detail="The curated albums are loading already")
    return out


@router.post("/phantoms/prune")
def phantom_prune() -> Dict[str, Any]:
    """Remove the phantom album/track layer in the background — the owner's
    explicit, confirmed action; nothing else ever starts it."""
    with _phantom_lock:
        if _phantom_state["running"]:
            raise HTTPException(status_code=409,
                                detail="Phantom layer removal already running")
        _phantom_state.update(running=True, cancel_requested=False,
                              progress="Starting…", pct=None, error=None)
    threading.Thread(target=_phantom_worker, daemon=True,
                     name="phantom-prune").start()
    notify_library_subscribers()
    return {"success": True}


@router.post("/phantoms/prune/cancel")
def phantom_prune_cancel() -> Dict[str, Any]:
    with _phantom_lock:
        if not _phantom_state["running"]:
            raise HTTPException(status_code=409,
                                detail="No phantom layer removal running")
        _phantom_state["cancel_requested"] = True
    notify_library_subscribers()
    return {"success": True}


# ============================================================
# Library actions (thin passthroughs for the Settings buttons)
# ============================================================

@router.post("/library/scan")
async def trigger_scan(prune: bool = False, folder_id: Optional[int] = None) -> Dict[str, Any]:
    """Start a library scan from the Settings screen.

    Delegates to the existing /scan/start endpoint logic so we don't
    duplicate the scan-worker setup. `prune=true` (Rescan) also
    looks for DB rows whose files have disappeared from the music
    folder and ends with a plan of what it would remove — the
    removal waits for the answer below (the default is add-only).
    `folder_id`: one folder of the library, by its row (a folder's
    Rescan): only it is walked, and only its removals are asked."""
    from main import _library_folder, scan_start
    scope = (await _library_folder(folder_id))["path"] if folder_id is not None else None
    return await scan_start(prune=prune, scope=scope)


@router.post("/library/away/remove")
async def remove_away() -> Dict[str, Any]:
    """Plan the removal of the copies that are away; the Library asks it."""
    from main import scan_away
    return await scan_away()


@router.post("/library/folders/{folder_id}/away/remove")
async def remove_folder_away(folder_id: int) -> Dict[str, Any]:
    """A folder's own copies away ("Remove the 3 albums away" on its row):
    the same plan, question and answer."""
    from main import scan_away
    return await scan_away(folder_id=folder_id)


@router.post("/library/elsewhere/away/remove")
async def remove_elsewhere_away() -> Dict[str, Any]:
    """The copies away under no folder of the library ("Elsewhere")."""
    from main import scan_away
    return await scan_away(elsewhere=True)


@router.post("/library/scan/prune")
async def answer_prune(plan_id: str, remove: bool) -> Dict[str, Any]:
    """The owner's answer to a Rescan's plan of removals."""
    from main import scan_prune
    return await scan_prune(plan_id=plan_id, remove=remove)


@router.post("/library/scan/cancel")
async def cancel_scan() -> Dict[str, Any]:
    from main import scan_cancel
    return await scan_cancel()


class InstrumentsReq(BaseModel):
    enabled: bool


@router.put("/library/instruments")
def set_instruments(req: InstrumentsReq) -> Dict[str, Any]:
    """The owner's "Recognise instruments" switch. On, the analysis run's
    instrument pass follows its sonic pass and streams are tagged as they
    are analysed; off, neither, and nothing stored is removed."""
    import hardware_profile
    import ml_stack
    coming = ml_stack.coming()
    if not (coming or hardware_profile.resolve().ml_available):
        raise HTTPException(status_code=400, detail="No ML runtime on this node")
    _write("enrichment.instruments", req.enabled)
    notify_library_subscribers()
    return {"success": True, "enabled": _instruments_to_come() if coming else instruments_on()}


class RereadReq(BaseModel):
    on: bool


@router.put("/library/reread")
def set_reread(req: RereadReq) -> Dict[str, Any]:
    """The owner starts the re-read of old tracks, or stops it (reread.py)."""
    from main import _require_models
    from reread import reread
    if req.on:
        _require_models()
        reread.begin()
    else:
        reread.cancel()
    notify_library_subscribers()
    return {"success": True}


class LyricsReq(BaseModel):
    whole_library: bool


@router.put("/library/lyrics")
def set_lyrics(req: LyricsReq) -> Dict[str, Any]:
    """The owner's "Lyrics for the whole library" switch. On, Background
    enrichment asks LRCLIB for every owned track's text, starting now; off,
    a text is asked only when its track plays or is opened, and nothing
    stored is removed."""
    if _write("enrichment.lyrics_whole_library", req.whole_library) and req.whole_library:
        import background_enrichment
        background_enrichment.wake("lyrics for the whole library")
    notify_library_subscribers()
    return {"success": True, "whole_library": lyrics_whole_library_on()}


@router.post("/library/enrich")
async def trigger_enrich() -> Dict[str, Any]:
    """Start enrichment for items missing bios / audio analysis."""
    from main import enrich_start
    # default args; the existing endpoint sets sensible options
    return await enrich_start()  # type: ignore[call-arg]


@router.post("/library/enrich/cancel")
async def cancel_enrich() -> Dict[str, Any]:
    from main import enrich_cancel
    return await enrich_cancel()


@router.post("/library/hqp-sync")
def trigger_hqp_sync(force: bool = False, confirm: bool = False,
                     endpoint_id: Optional[int] = None) -> Dict[str, Any]:
    """Bring an HQPlayer's library into the catalogue (hqp_library.sync):
    files known here are touched, new ones imported, nothing removed.
    `force` ignores the stored library hash; `endpoint_id` names a library
    listed in Settings instead of the configured endpoint.

    The FIRST import of an endpoint is answered with a preview — which
    HQPlayer, how many files it lists, how many are new here — until the
    caller repeats the request with `confirm`. An HQPlayer on this machine
    is refused outright: it reads this node's own library, and importing
    that brought every album in as a copy once (2026-09-27)."""
    import hqp_library
    host, port = _hqp_target(endpoint_id)
    if not confirm:
        if not hqp_library.has_own_library(host):
            ep = hqp_library.endpoint_by_address(host, port) or {}
            return {"success": False, "refused": "here", "endpoint": f"{host}:{port}",
                    "name": hqp_library.label(ep.get("name"), ep.get("product"))}
        try:
            ep, how, facts = hqp_library.resolve_endpoint(host, port)
        except OSError as e:
            # the error says what failed: no answer, or one not read
            raise HTTPException(status_code=503, detail=f"HQPlayer at {host}:{port} could not be read: {e}")
        if ep is None or not hqp_library.synced(ep):
            # a library never imported: the decision names the HQPlayer and
            # the size of what it would bring (its own files excluded)
            entries, counts = hqp_library.parse_library(hqp_library.fetch_library(host, port))
            known = hqp_library._known_paths(ep["id"]) if ep else {}
            return {"success": False, "preview": {
                "endpoint": f"{host}:{port}", "name": facts["hqp_name"] or host,
                "product": facts["product"], "files": counts["files"],
                "unsupported": counts["unsupported"], "known": len(known),
                "new": sum(1 for _, md in entries if md["file_path"] not in known)}}
    if not hqp_library.start_job(host, port, force=force):
        raise HTTPException(status_code=409, detail="An HQPlayer library job is already running")
    return {"success": True}


@router.post("/library/hqp-rescan")
def trigger_hqp_rescan(endpoint_id: Optional[int] = None) -> Dict[str, Any]:
    """The explicit, confirmed rescan: files the HQPlayer library no longer
    lists are forgotten (hqp_library.forget_missing)."""
    import hqp_library
    host, port = _hqp_target(endpoint_id)
    if not hqp_library.start_job(host, port, rescan=True):
        raise HTTPException(status_code=409, detail="An HQPlayer library job is already running")
    return {"success": True}


@router.post("/library/hqp-sync/cancel")
def cancel_hqp_sync() -> Dict[str, Any]:
    import hqp_library
    return {"success": hqp_library.cancel_job()}


@router.post("/library/hqp-forget")
def forget_hqp_library(endpoint_id: int) -> Dict[str, Any]:
    """The explicit, confirmed goodbye to one HQPlayer's library — a
    streamer that went home, a box retired: everything its library alone
    put here goes (hqp_library.forget_endpoint_id), and with its row the
    DSP load measured on it (playback.hqp_load — what that box keeps up
    with); the analysis and the listens of its tracks stay as they do for a
    vanished local rip. Never in the middle of a benchmark run on it."""
    import hqp_library
    from playback import hqp_benchmark
    if hqp_library.job_state()["running"]:
        raise HTTPException(status_code=409, detail="An HQPlayer library job is already running")
    job = hqp_benchmark.state()
    if job["running"] and job["endpoint_id"] == endpoint_id:
        raise HTTPException(status_code=409, detail="The benchmark is measuring this HQPlayer — "
                                                    "cancel it first")
    from playback import hqp_ab
    sitting = hqp_ab.current()          # read once: a close between two reads leaves None
    if sitting is not None and hqp_ab.running() and sitting.ep["id"] == endpoint_id:
        raise HTTPException(status_code=409, detail="A comparison by ear is going on with this "
                                                    "HQPlayer — stop it first")
    if not db_query_one("SELECT 1 AS ok FROM hqp_endpoints WHERE id = %(e)s", {"e": endpoint_id}):
        raise HTTPException(status_code=404, detail="No such HQPlayer library")
    driven = hqp_library.driven_endpoint()
    stats = hqp_library.forget_endpoint_id(endpoint_id)
    if driven is not None and driven["id"] == endpoint_id:
        # The HQPlayer the node drives stays the owner's pick without its
        # library: registered afresh — no library, nothing measured — and
        # the attached backend looks its row up again. Left unregistered,
        # the benchmark refused it until the Output picker was opened
        # (2026-10-03).
        hqp_library.request_sync(*hqp_library.driven(), first=False)
        from playback.manager import manager
        if manager.active is not None and manager.active.id == "hqplayer":
            manager.active.endpoint_forgotten()
    notify_library_subscribers()
    return {"success": True, **stats}
