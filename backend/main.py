"""
Sautium - FastAPI Application
Main entry point for the API server.
"""

import faulthandler
import signal
faulthandler.enable()   # native crashes (PortAudio/ASIO AVs) leave a traceback in the log
if hasattr(signal, "SIGUSR1"):
    # Every thread's stack to the log on a signal, the process left running
    # (`docker kill -s USR1 sautium-backend`): what names a backend that
    # spins with nothing asked of it. Only the host's root or the node's own
    # user can send it — whoever can already stop the node.
    faulthandler.register(signal.SIGUSR1, all_threads=True)

import asyncio
import functools
import logging
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Optional, Tuple

import psycopg2
from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path as _Path

from auth_hmac import HMACAuthMiddleware, ensure_secret
from auth_hmac import secret_path as _secret_path
from config import (settings, get_settings, ui_build, build_identity, running_line,
                    running_version, LOGGING_CONFIG, HEALTH_PROBE_PATH)
from db_pool import (Pages, db_query, db_query_one, diag_record, end_waits, hear_the_launcher, id_batches,
                     in_health_lane, listen_stopped, room_to_wait, stop_hearing_the_launcher, transaction)
import csp
import device_auth
import lastfm_auth
from desktop.p2p.dht_service import DHTService, HAS_LIBTORRENT
from desktop.p2p.master_node import is_master

_API_SECRET_PATH = _secret_path()
_INDEX_HTML_PATH = _Path(__file__).parent / "static" / "index.html"
_API_SECRET_CACHE: Optional[bytes] = None
_INDEX_HTML_CACHE: Optional[str] = None


def _get_api_secret() -> bytes:
    """Module-level cache for the HMAC secret bytes.

    The secret is immutable for the process lifetime, so reading the
    file on every GET / pointlessly re-exposes the request to
    transient WSL2 drvfs EIO. Cache once, reuse forever.
    """
    global _API_SECRET_CACHE
    if _API_SECRET_CACHE is None:
        _API_SECRET_CACHE = ensure_secret(_API_SECRET_PATH)
    return _API_SECRET_CACHE


def _get_index_html() -> str:
    """Module-level cache for the Web UI shell.

    `index.html` lives on drvfs in WSL2 deployments and re-reading it
    on every GET / sporadically surfaces EIO (Errno 5). The file is
    static for the process lifetime — bake it into memory at startup
    and reuse the string forever.
    """
    global _INDEX_HTML_CACHE
    if _INDEX_HTML_CACHE is None:
        _INDEX_HTML_CACHE = _INDEX_HTML_PATH.read_text(encoding="utf-8")
    return _INDEX_HTML_CACHE

logger = logging.getLogger(__name__)

# Global DHT service reference (set during lifespan)
_dht_service: DHTService | None = None
_dht_reannounce_task: asyncio.Task | None = None
_dht_online_task: asyncio.Task | None = None
_dht_began_at: str | None = None        # the address the DHT found as it started (_address_at_watch)
_p2p_server_task: asyncio.Task | None = None
_peer_server = None
_mailbox_stop: threading.Event | None = None
_mailbox_task: asyncio.Task | None = None
_load_meter = None
_playback_signal = None
_sync_walk = None                          # the pull side (desktop/p2p/sync_walk.py)
_sync_walk_tasks: list[asyncio.Task] = []
_lb_cycle = None                           # ListenBrainz slices (desktop/p2p/lb_slice_cycle.py)
_lb_cycle_tasks: list[asyncio.Task] = []
_mb_cycle = None                           # MusicBrainz slices (desktop/p2p/mb_slice_cycle.py)
_mb_cycle_tasks: list[asyncio.Task] = []
# A host-networked node (SAUTIUM_HOST_NETWORK, the Pi): the LAN beacon and the
# router's UPnP reach it as they reach a launcher (B91-DESIGN §13).
_lan_discovery = None
_upnp = None
_host_tasks: list[asyncio.Task] = []
_peer_ready: Optional[asyncio.Event] = None
# The capability directory's volunteer side (desktop/p2p/node_hints.Volunteer,
# the launcher's too): built where this backend serves the peer surface.
_volunteer = None
# What the sharing and relay switches tell when they move (_offer_follows):
# registered at start, removed at shutdown.
_offer_hook = None
# One read of what this node offers held in the DHT at a time, each applied
# before the next starts: an earlier read finishing later would put back
# what a switch said before (_hold_offer).
_offer_lock = asyncio.Lock()
# The peer surface's own TLS context (None behind a trusted front, which
# terminates the peer TLS): its chain is loaded again when the identity moves.
_peer_tls = None


def _host_task(coro) -> asyncio.Task:
    """A start's task beside the lifespan, its failure said as it ends — not
    held until the shutdown's await, which it would cut short."""
    task = asyncio.create_task(coro)

    def said(done: asyncio.Task) -> None:
        if not done.cancelled() and done.exception() is not None:
            logger.error("%s failed", coro.__qualname__, exc_info=done.exception())
    task.add_done_callback(said)
    return task


async def _ask_the_host() -> None:
    """What a start asks the host agent, once the Web UI's server listens:
    the agent answers within a second of a request (a path unit starts it)
    over that server, and an answer refused while the lifespan still runs is
    lost — its report is never sent again (scripts/host_agent.said). Asked:
    a check for newer releases (and once a day by the background pass), so
    an update is offered though nobody opened the screen; the power supply's
    read (MORE-BUILD-1), which a container cannot see; what the host sees of
    HQPlayer (HQP-SERVICE-1), so its screen has the host's view before
    anyone acts. Until the power read comes, the last one kept sizes the
    background's share (B-302 (a): a supply is changed with the power off;
    a thread in the share takes it at its next model pass). Nothing where
    the node has no moment it listens (a reload supervisor's server) or no
    agent: no read, kept or new."""
    import hardware_profile
    import host_channel
    import serving
    from routers import host as host_router
    if not host_channel.available():
        return
    await serving.WEB_LISTENING.wait()
    await asyncio.to_thread(hardware_profile.supply_from_kept)
    await asyncio.to_thread(host_router.check_if_due)
    await asyncio.to_thread(host_router.ask_power)
    try:
        await asyncio.to_thread(host_router.leave_request, "hqplayer")
    except (host_channel.NoChannel, OSError) as e:
        logger.warning("HQPlayer's state was not asked of the host agent: %s", e)


async def _after_walk() -> None:
    """What the walk just carried in may name artists canon waits on (MB
    slices) and may have brought new artist MBIDs (LB slices)."""
    if _mb_cycle is not None:
        _mb_cycle.request("sync")
    if _lb_cycle is not None:
        _lb_cycle.request("sync")


async def _dumps_changed(cycle=None) -> None:
    """A dump job ended or a dump was deleted (NOTIFY sautium_mb_dump,
    sautium_lb_sources), or the LISTENs are up again and may have missed one:
    /health reads the database's markers again, and what this node offers is
    read again by the DHT and the directory — no restart, the launcher does
    the same — and the family's slice cycle asks again (`cycle`: a node whose
    dump went asks the network)."""
    import p2p_app
    p2p_app.dumps_changed()
    await _hold_offer()
    _wake_volunteer()
    if cycle is not None:
        cycle.request("sources")


def _mb_cycle_wakes() -> dict:
    """The MB slice cycle's LISTEN on this runtime: the names imported Last.fm
    scrobbles wait on, enrichment that minted phantom names, a remote search
    that ran out of sources — and the backend's own dump job's end or its
    dump's deletion, which also serves or withdraws the dump."""
    return {"sautium_mb_pending": lambda: _mb_cycle.request("scrobbles"),
            "sautium_enrich_done": lambda: _mb_cycle.request("enrich"),
            "sautium_mb_sources_request": lambda: asyncio.create_task(
                _mb_cycle.refresh_sources()),
            "sautium_mb_dump": lambda: asyncio.create_task(_dumps_changed(_mb_cycle))}


def _dump_versions() -> tuple:
    """(MB, LB) dump versions this database serves, read from the loaders'
    markers; a failed read raises — never taken for "no dump"."""
    from db_pool import get_conn
    from desktop.p2p import lb_slice_queries, mb_slice_queries
    with get_conn() as conn:
        return (mb_slice_queries.local_dump_available(conn),
                lb_slice_queries.local_dump_available(conn))


async def _offer() -> list:
    """What this node offers strangers now (node_hints.capabilities, the
    launcher's rule): the one source the directory's listing and the DHT's
    capability keys both read. A Docker node has no switch for serving
    slices: it serves both families wherever it passes on. A read that fails
    raises — never taken for "nothing held"."""
    from desktop.p2p.node_hints import capabilities
    from routers.settings import _read
    from routers.sync import serving_enabled

    def read() -> list:
        mb, lb = _dump_versions()
        return capabilities(serving=serving_enabled(), mb_dump=bool(mb), mb_slices=True,
                            lb_dump=bool(lb), lb_slices=True,
                            relay=bool(_read("p2p.relay_enabled")))
    return await asyncio.to_thread(read)


async def _hold_offer() -> None:
    """The DHT's capability keys as what this node offers says now: its dumps
    while it passes them on, relay while its switch is on, it may relay
    (_relays: reachable at the port it names) and it has room."""
    if _dht_service is None:
        return
    from routers.peer_chat import relay_has_room
    async with _offer_lock:
        try:
            offer = set(await _offer())
        except psycopg2.Error as e:
            logger.warning(f"what this node offers was not read (the DHT holds it as it was): {e}")
            return
        if not (_relays() and relay_has_room()):
            offer.discard("relay")
        await _dht_service.hold_offer(offer)


def _offer_follows(loop: asyncio.AbstractEventLoop):
    """What the sharing switches (routers/sync.sharing_hooks, told on the
    listener's thread) and the relay switch (routers/settings.relay_hooks,
    on the route's) tell when they move: what this node offers is read
    again, by the DHT on this loop and by the directory's listing."""
    def moved(*_moved) -> None:
        loop.call_soon_threadsafe(lambda: _host_task(_hold_offer()))
        _wake_volunteer()
    return moved


def _build_sync_walk():
    """This runtime's dependencies for the shared sync walk
    (desktop/p2p/sync_walk.py): the node's identity as the peer client, the
    sharing switch on the carry push, a failed run as a local incident. No
    LAN tier but a host-networked node's — a container on a bridge cannot hear
    the beacon — and no address skip list: the walk recognises its own
    address by the key /health returns."""
    import hardware_profile
    from desktop.p2p.sync_walk import SyncWalk
    from p2p_identity import peer_identity
    from routers.sync import serving_enabled, sharing_enabled

    return SyncWalk(
        settings.database_url,
        identity=lambda: peer_identity(settings),
        sharing_enabled=sharing_enabled,
        passing_on=serving_enabled,
        lan=_lan_discovery,
        diag_record=diag_record,
        after_run=_after_walk,
        on_enriched_count=_lan_discovery.update_enriched_count if _lan_discovery else None,
        searches_lyrics=lambda: hardware_profile.resolve().ml_available,
    )


def _build_mb_cycle(walk):
    """The MusicBrainz slice cycle on the Docker surface (shared with the
    launcher since 2026-09-24): the walk's connect, no LAN tier, the
    launcher's defaults as constants, and the in-process canon trigger for
    what it imports. A full-dump node runs it too — it asks nothing."""
    from desktop.p2p.mb_slice_cycle import MbSliceCycle
    from routers.sync import sharing_enabled
    return MbSliceCycle(
        settings.database_url,
        connect=walk.connect_peer,
        dead=walk.dead,
        after_import=_start_canon_trigger,
        sharing_enabled=sharing_enabled,
        has_identity=walk.has_identity,
        config={"fetch": True, "auto_interval_min": 360},
        lan=_lan_discovery,
        diag_record=diag_record,
        first_source=lambda: walk.first_source,
    )


def _build_lb_cycle(walk):
    """The ListenBrainz slice cycle on the Docker surface: the walk's
    connect (health + pinned key + own-address guard), no LAN tier, no
    config.json — the launcher's defaults as constants."""
    from desktop.p2p.lb_slice_cycle import LbSliceCycle
    from routers.sync import sharing_enabled
    return LbSliceCycle(
        settings.database_url,
        connect=walk.connect_peer,
        dead=walk.dead,
        sharing_enabled=sharing_enabled,
        has_identity=walk.has_identity,
        config={"fetch": True, "auto_interval_min": 360},
        lan=_lan_discovery,
        diag_record=diag_record,
        first_source=lambda: walk.first_source,
    )


async def _relay_cap_loop() -> None:
    """Adaptive relay cap (Phase D, Валерій's design): a full relay stops
    advertising Sautium-cap:relay so newcomers don't knock in vain; if it
    then sees NO other relay in the DHT it grows the cap instead of letting
    the network starve. Binary signal, one-sided reaction on the re-announce
    cadence — no oscillation. The cap steps only while this node relays at
    all (_relays: the master, or the chat client's verdict says reachable at
    the port it names) and its switch is on. Every step then holds what the
    node offers (_hold_offer, the relay key with room): the events move it
    at once, and this is their safety net — a switch's read the database
    did not answer is held here at the latest, not at the next event. The
    lookup names addresses, and ours behind a router or a front may not be
    one this node can tell for its own, so "others visible" is the crude but
    safe `more than one announcer` (we are one of them while we announce;
    miscounts only delay a cap step by one cycle)."""
    from desktop.p2p.dht_service import REANNOUNCE_INTERVAL
    from routers.peer_chat import adapt_relay_cap, close_relay_clients
    from routers.settings import _read
    while True:
        await asyncio.sleep(REANNOUNCE_INTERVAL)
        if _dht_service is None:
            continue
        try:
            if not await asyncio.to_thread(_read, "p2p.relay_enabled"):
                # The off switch's backstop: a slot admitted while its move
                # was on its way ends here (the route ends those it finds)
                close_relay_clients()
            elif _relays():
                # Every holder, not the first reply's view: off the critical
                # path, and a lone holder's fragment would read as "no others".
                peers = await _dht_service.lookup_capability("relay", want_all=True)
                adapt_relay_cap(len({(ip, port) for ip, port in peers}) > 1)
            await _hold_offer()
        except Exception as e:
            logger.debug(f"relay cap loop: {e}")


def _relays() -> bool:
    """Whether this node may serve as a relay: the master — relay #0, its
    peer port reachable by deployment (a forward or a trusted front) — always;
    any other node while its verdict says reachable at the port peers dial
    (the launcher's rule; until 2026-11-17 every Docker node took itself for
    reachable by definition, until 2026-12-14 at any port)."""
    return is_master() or _reachable_at(_announce_port())


def _reachable_at(port: int) -> bool:
    """Whether this node's chat client's verdict says `reachable` at `port`:
    the master's call-back from an internet vantage, or a request from one,
    reached its peer surface there. The master runs no client."""
    from p2p_chat import chat_client
    client = chat_client()
    return client is not None and client.reachable_at(port)


async def _apply_reachability(status: str, _detail: str, port: Optional[int]) -> None:
    """The verdict's consumers on a Docker node (the launcher's
    P2PManager._apply_reachability), each at the port it names: the
    directory's listing, the DHT's own announces — an unreachable node's, or
    one reachable only at another port, are a dead address — and the relay
    role, whose slots end with it."""
    _wake_volunteer()
    if _dht_service is None:
        return
    from routers.peer_chat import close_relay_clients
    _dht_service.set_verdict(status, port)
    if status == "reachable":
        _dht_service.network_answers()
    if not _relays():
        close_relay_clients()
    await _hold_offer()


def _announce_port() -> int:
    """The port peers dial: the router's external one when this node mapped
    it, else P2P_ANNOUNCE_PORT, else the peer port itself."""
    mapped = _upnp.get_external_port(_listen_port()) if _upnp is not None else None
    return mapped or _peer_port()


def _volunteer_identity():
    from p2p_identity import peer_identity
    ident = peer_identity(settings)
    return (ident.pubkey, ident.sign) if ident is not None else None


def _build_volunteer():
    """This node's side of the capability directory (desktop/p2p/node_hints,
    the launcher's rule): listed while it has a key, its verdict says
    reachable at the port peers dial, it has something to offer (_offer, what
    the DHT holds too) and its peer surface answers there — never the master.
    Woken by the verdict, the identity's event, the dumps and the sharing and
    relay switches (_wake_volunteer, _offer_follows)."""
    from desktop.p2p.node_hints import Volunteer
    return Volunteer(identity=_volunteer_identity, reachable=_reachable_at, port=_announce_port,
                     caps=_offer, answers=_surface_answers)


def _surface_answers() -> bool:
    """The directory's gate, the one the router's mapping asks before it maps:
    the port this host answers peers on answers as the peer surface — a
    bridge node's own, where the forward beyond it is the verdict's to test.
    Behind a trusted front on a bridge nothing in the container's sight
    answers so: the front's port is the host's, and the peer port is the
    front's upstream, plain HTTP on the loopback — such a node is never
    listed (its reach through the front is the deployment's word, which the
    node cannot check from inside)."""
    from desktop.p2p.upnp_service import answers_as_peer_surface
    return answers_as_peer_surface(_listen_port())


def _peer_port() -> int:
    """The port this node states: P2P_ANNOUNCE_PORT (a router's or a front's
    number) or the peer port itself. What the DHT names while the router
    gave no other, and — on the master — what its mailbox signs for every
    node's hint (worker/verify.js, /master-hint) and the one external port
    its mapping asks for."""
    return settings.p2p_announce_port or settings.p2p_sync_port


def _listen_port() -> int:
    """The port that answers peers on this host — the front's (the announce
    port) behind a trusted front, whose upstream listens on loopback alone,
    else the peer surface's own. What LAN peers are told and UPnP maps to."""
    if settings.p2p_trusted_front:
        return _peer_port()
    return settings.p2p_sync_port


def _start_host_network() -> None:
    """The LAN beacon on a host-networked node — its UDP broadcast reaches
    the LAN from the host's namespace, as a launcher's does. It names the
    port LAN peers dial (the front's on a trusted-front node) and beacons only
    while P2P sharing is on."""
    global _lan_discovery, _upnp
    from desktop.p2p.lan_discovery import LANDiscovery
    from desktop.p2p.upnp_service import UPnPService
    from p2p_identity import resolve_identity
    ident = resolve_identity(settings) or {}

    def new_peer(ip: str, port: int) -> None:
        if _sync_walk is not None:
            if _sync_walk.first_source:
                _sync_walk.first_source.set()
            _sync_walk.request("lan-peer")
        from p2p_chat import chat_client
        client = chat_client()
        if client is not None:
            client.resolve_soon()

    _lan_discovery = LANDiscovery(sync_port=_listen_port(), node_id=ident.get("node_id", ""),
                                  invite_code=ident.get("invite_code", ""), on_new_peer=new_peer)
    # Only the port that answers peers (rule 4: never 8800, 8830, 8831), only
    # once this node has an identity, and only while the port answers as the
    # peer surface — asked before every map, a router's reboot's re-map
    # included. The master asks for the port it declares and no other.
    from desktop.p2p.upnp_service import answers_as_peer_surface, leads_here
    port = _listen_port()

    def own_key() -> Optional[str]:
        return (resolve_identity(settings) or {}).get("public_key_hex")

    _upnp = UPnPService(ports=[port], gate=lambda: answers_as_peer_surface(port),
                        leads_here=leads_here(own_key), identity=own_key,
                        declared=lambda: _peer_port() if is_master() else None)


async def _map_peer_port() -> None:
    """Map the peer port on the router once the peer surface listens (the
    service's gate: only while it answers as the peer surface, the portmap
    CLI's own check — asked again at every renewal), then keep the lease. A
    mapping, the first or one whose external port changed, is what the
    master's probe would now see: the DHT announces the external port and
    the chat client probes again; the verdict alone gates the announces."""
    if not _upnp.is_available:
        logger.info("UPnP: miniupnpc not installed — the peer port is not mapped")
        return
    await _peer_ready.wait()
    # A move heard from here on is the keeper's to follow and tell — one
    # while the open runs, its first round's (_lan_moved). Said only once
    # the surface listens: a surface that never does runs no keeper, and
    # its runtime tells each move itself as before
    _upnp.will_keep()
    if await asyncio.to_thread(_upnp.open_ports):
        _peer_port_mapped(_announce_port())
    await _upnp.keep_mapped(_listen_port(), _peer_port_mapped, _peer_port_followed)


def _peer_port_mapped(ext: Optional[int]) -> None:
    """The router's external port of the peer surface is `ext` now (None:
    no mapping left): the DHT announces it and the verdict is asked again."""
    if _dht_service is not None:
        _dht_service.set_announce_port(ext or _peer_port())
    from p2p_chat import chat_client
    client = chat_client()
    if client is not None:
        client.recheck_reachability()


def _peer_port_followed(ext: Optional[int]) -> None:
    """The router's mapping followed a move of this host's LAN address (the
    keeper's round after _lan_moved): told as any change of it is, and the
    DHT's keys told again at once — the one re-announce of a move."""
    _peer_port_mapped(ext)
    if _dht_service is not None:
        _dht_service.reannounce_now()


def _seen_elsewhere() -> None:
    """The DHT's peers see this host at another internet address (the
    ISP's change): what they reach there is asked again
    (DHTService.set_seen_elsewhere_listener)."""
    from p2p_chat import chat_client
    client = chat_client()
    if client is not None:
        client.probe_again()


async def _lan_moved(old: Optional[str], new: Optional[str]) -> None:
    """The address this host's default route leaves from moved
    (desktop/p2p/lan_address.AddressWatch): what was set up at the old one
    is set up at the new. The LAN beacon goes out from it now, and the DHT
    fills its table there if it has none (DHTService.network_answers); the
    router's mapping follows in its keeper — running, or to run (_map_peer_port) —
    which then re-announces and asks the verdict (_peer_port_followed);
    with no keeper (no miniupnpc, or the peer surface not listening yet),
    both are asked here. No default route is nowhere to set anything up:
    the next route is a move again, for the keeper too (route_lost)."""
    if new is None:
        if _upnp is not None:
            _upnp.route_lost()
        return
    if _lan_discovery is not None:
        _lan_discovery.beacon_now()
    if _dht_service is not None:
        _dht_service.network_answers()
    if _upnp is not None and _upnp.address_moved():
        return
    from p2p_chat import chat_client
    client = chat_client()
    if client is not None:
        client.recheck_reachability()
    if _dht_service is not None:
        _dht_service.reannounce_now()


async def _address_at_watch(address: Optional[str]) -> None:
    """The address the watch starts from: the DHT began before it hears
    (`_dht_began_at`), and an address that came between the two is no move
    to it."""
    if address not in (None, _dht_began_at) and _dht_service is not None:
        _dht_service.network_answers()


def _internet_answers() -> None:
    """An event that says the internet answers (the launcher's
    P2PManager._internet_answers): the DHT filled from nodes that answered, a
    stream of the master's connected (its clients' to it: p2p_chat; its own to
    its mailbox). The curated albums still waited for are tried, and an empty
    routing table is filled."""
    import seed_import
    seed_import.internet_answers()
    if _dht_service is not None:
        _dht_service.network_answers()


def _dht_joined() -> None:
    """The DHT's table filled after the start had gone on without
    (DHTService.set_joined_listener, once; its keys it tells itself): the
    start's other steps get their due — the internet answers, the sync walk
    has its first source, and the verdict is asked, whose probe at the start
    found nobody (P2PManager._dht_joined, the launcher's)."""
    _internet_answers()
    if _sync_walk is not None:
        _sync_walk.first_source.set()
        _sync_walk.request("dht")
    from p2p_chat import chat_client
    client = chat_client()
    if client is not None:
        client.recheck_reachability()


def _tls_dir() -> _Path:
    import os
    return _Path(os.getenv("SAUTIUM_TLS_DIR", "/app/data/tls"))


async def _peer_surface_follows_identity() -> None:
    """This node's identity appeared (its account was made) under a process
    that keeps running, or changed (a rotation). What the start decided on
    the identity it had then — none, on a node not yet born — is decided
    again by the three followers below, so that a node born through the
    first-run form is a whole peer with no restart (PI-NODE-2C's evening on
    a 4 GB Pi: F1, F7). This one:

    - the peer surface presents a certificate bound to the key from the next
      handshake on — until then every pinned dial of this node was refused;
    - then, and only then (its check from inside is pinned to that key and
      would take the old certificate for a neighbour's), its port is mapped
      — a node not yet born maps none: with no key the check from inside
      learns nothing, and it would keep a port the router's own forward
      gives a neighbour — or, on a key that changed, the mapping held is
      asked again whom it leads to.

    A rotation still asks for a restart (routers/auth.change_identity): the
    admission gate a start built keeps signing with the key it was built on."""
    if _peer_tls is not None:
        from p2p_identity import tls_binding
        from tls_gen import load_bound
        # On the loop, not in a thread: only the loop makes TLS objects from
        # this context, so no handshake meets it between the certificate's
        # load and its key's
        load_bound(_peer_tls, _tls_dir(), tls_binding(settings))
        logger.info("The peer surface answers under this node's identity from the next handshake on")
    # A surface not yet listening is mapped by the start's own task once it
    # is (_map_peer_port waits for it, and reads the identity then)
    if _upnp is not None and _peer_ready.is_set() and await asyncio.to_thread(_upnp.recheck):
        _peer_port_mapped(_upnp.get_external_port(_listen_port()))


async def _announce_user() -> None:
    """The account's invite code on the DHT, which friends look up."""
    from p2p_identity import resolve_identity
    ident = await asyncio.to_thread(resolve_identity, settings)
    if _dht_service is not None and ident:
        await _dht_service.announce_user(ident["invite_code"])


async def _gate_follows_identity() -> None:
    """The admission gate a start with no key could not build. On the loop,
    where a request builds it lazily: two builds would leave two seeders."""
    from p2p_identity import resolve_identity
    import p2p_app
    if settings.serves_peer_surface and p2p_app._gate_svc is None and resolve_identity(settings):
        p2p_app._gate()


async def _gate_at_start() -> None:
    """The gate price unit w (one 64 MiB task), measured on this machine once,
    off the hot path, before the peer surface prices anything; then the
    admission gate, built eagerly so its idle gold seeder rides the load
    meter from now on — where the node has a key. A node with none has no
    gate to build: _gate_follows_identity builds it at the key's arrival
    (where this process serves the peer surface), and a launcher-mode
    backend's is built as before, at its first start with a key."""
    from p2p_app import _gate, _price
    from p2p_identity import resolve_identity
    try:
        await asyncio.to_thread(_price().calibrate_w)
        logger.info(f"gate price unit w = {_price().w_ms:.1f} ms")
    except Exception as e:
        logger.warning(f"gate price calibration skipped: {e}")
    if not await asyncio.to_thread(resolve_identity, settings):
        logger.debug("admission gate: not built at start — the node has no key yet")
        return
    try:
        await asyncio.to_thread(_gate)
    except Exception as e:
        logger.warning(f"admission gate not built at start: {e}")


async def _requesters_follow_identity() -> None:
    """The node has a key from now on: the sync walk and both slice cycles,
    which ask no peer while it has none (sync_walk.SyncWalk.has_identity),
    are asked for a run now, not at their next interval. On the walk's own
    channel, so that whichever process runs it hears — this one's on a Docker
    node, the launcher's in launcher mode; the walk's end asks the cycles
    (_after_walk, P2PManager._after_walk)."""
    from db_pool import db_execute
    await asyncio.to_thread(db_execute, "NOTIFY sautium_sync_request")


async def _notary_follows_identity() -> None:
    """The sealing owner, which a start with no key left off: started on the
    key, and woken whole — what the passes wrote before the key (the sonic
    pass runs from the account's first second) is sealed now, as the startup
    wake seals what was left unsealed while the backend was down."""
    import notary
    if await asyncio.to_thread(notary.start):
        notary.wake("identity")
        notary.start_witness_listener()


def _wake_volunteer() -> None:
    """The directory's listing looks again (any thread): a gate or what this
    node offers moved — the verdict, the identity, a dump, a switch
    (_offer_follows)."""
    if _volunteer is not None:
        _volunteer.wake()


async def _volunteer_follows_identity() -> None:
    """The directory lists the key this node holds now: asked again at once."""
    _wake_volunteer()


# What the start decided on the identity it had then, decided again when the
# identity appears or changes (p2p_identity.on_change; registered at start)
_IDENTITY_FOLLOWERS = (_peer_surface_follows_identity, _announce_user, _gate_follows_identity,
                       _requesters_follow_identity, _notary_follows_identity,
                       _volunteer_follows_identity)


def _drawn_from_sharing(before, after) -> None:
    """The sharing switch moved, whoever moved it (the owner's switch, a merge
    of their backup): what this process draws from it is computed again — the
    Discovery chip (mb_discovery asks no one while sharing is off), the
    guidance trail (with it off, no sync is waited for) and the notices (off,
    it waits for no room on the disk). A follower of routers/sync, registered
    at start: told on the reader's thread."""
    from routers.discovery import wake_mb_clients
    from routers.settings import notify_library_subscribers, notify_notice_subscribers
    wake_mb_clients()
    notify_library_subscribers()
    notify_notice_subscribers()


def _walk_follows_sharing(loop: asyncio.AbstractEventLoop, walk):
    """A Docker node's walk turned back on with the switch: it asks the network
    now, not at its next interval (its run wakes both slice cycles) — asked
    for after the read that saw the switch on, on the loop the walk runs on,
    as the launcher's is (p2p_manager._sharing_changed). A read that failed
    closed the switch as an "off" does, so the read that opens it again asks
    too: the run that close cut short is made again."""
    def follow(before, after) -> None:
        if after[0] and not before[0]:
            loop.call_soon_threadsafe(walk.request, "sharing")
    return follow


def _upnp_heuristic():
    from desktop.p2p.chat_client import upnp_heuristic
    return upnp_heuristic(_upnp)


def _own_addresses() -> frozenset:
    """This node's own public addresses, for the peers that ask it for a
    verdict: one behind the same router learns nothing from it."""
    from desktop.p2p.chat_client import public_addresses
    return public_addresses(_upnp, _dht_service)


def _router_address() -> frozenset:
    """The router's own word alone, for the verdict this node asks for."""
    from desktop.p2p.chat_client import public_addresses
    return public_addresses(_upnp)


def _default_gateway() -> Optional[str]:
    """The container's default gateway from /proc/net/route — the address
    every host-local connection arrives from inside a bridge-networked
    container, the trusted front's included."""
    import socket
    import struct
    try:
        rows = _Path("/proc/net/route").read_text().splitlines()[1:]
    except OSError:
        return None
    for row in rows:
        fields = row.split()
        if len(fields) >= 3 and fields[1] == "00000000":
            return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    return None


# uvicorn hands SIGTERM to the server that captured it last — this one,
# started inside the main app's lifespan — and passes it on only once this
# one has stopped: its open requests hold the main app's shutdown back. Its
# streams (a wake stream every launcher holds to the master) end as its stop
# begins (serving.EventStream); without the limit they held it until Docker
# killed.
_PEER_GRACE_S = 1

# The peer surface's connections, each a place for a stranger
# (serving.peer_protocol): its TLS handshake and its request head within
# _PEER_HEAD_S, a head of at most _PEER_HEAD_MAX bytes, a peer that reads
# nothing of an answer for _PEER_STALL_S let go, _PEER_PER_ADDRESS from any
# one address (not behind a trusted front: there every connection is the
# front's), closed _PEER_KEEPALIVE_S after its last response. Every
# launcher keeps a wake stream open to the master, so the ceiling is sized
# for the network — half the process's descriptors, at most
# _PEER_CONNECTIONS_MAX — and wake streams may take three quarters of it
# (wake_registry), so a request always finds a place.
_PEER_CONNECTIONS_MAX = 32768
_PEER_PER_ADDRESS = 256
_PEER_HEAD_S = 10
_PEER_HEAD_MAX = 64 * 1024
_PEER_STALL_S = 30
_PEER_KEEPALIVE_S = 5


def _descriptors() -> Optional[int]:
    """This process's descriptor limit, its soft limit raised to the hard
    one first (65 536 at most) — a soft 1 024 was what the peer surface,
    the Web UI and the database pool shared. None where there is no such
    limit (Windows)."""
    try:
        import resource
    except ImportError:
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
    if soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        soft = want
    return soft


async def _serve_p2p(port: int) -> None:
    """Serve the peer surface (p2p_app) on its own port, HTTPS pinned to the
    node key (tls_gen) — the Web UI itself is plain HTTP. A second uvicorn in
    this process rather
    than a second container: it shares the DB pool and the DHT service, and
    the split that matters is which ROUTES face the port, not which process
    serves them.

    Behind a trusted front (P2P_TRUSTED_FRONT, scripts/master-front/) the
    front terminates the peer TLS on the host and forwards plain HTTP with
    X-Forwarded-For, so here it is plain HTTP and uvicorn's proxy-headers
    middleware rewrites scope["client"] from that header — but only on
    connections from the docker gateway, which is what every host-local
    connection looks like from inside. The real guarantee is the publish
    spec (P2P_SYNC_PUBLISH=127.0.0.1:<port>): nothing but the front can
    reach the upstream, so nothing else can set the header. The address
    feeds signals (contact log, registry, pricing, backstops, similarity),
    never auth — CLAUDE.md Security Posture rule #5.

    Nothing here may take the main server down with it. uvicorn answers a
    failed bind with sys.exit(), i.e. SystemExit — which is a BaseException
    and sails straight past `except Exception`. On a dev host where Docker
    already publishes this port, that killed the whole backend seconds after
    startup (WinError 10048, measured 2026-07-28). The peer surface is
    optional; the Web UI is not."""
    import socket

    import ssl

    from uvicorn.protocols.http.auto import AutoHTTPProtocol
    import serving
    from serving import PeerSurfaceConfig, Server, peer_protocol
    from tls_gen import load_bound
    from p2p_app import app as peer_app
    from routers import peer_chat

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("0.0.0.0", port))
    except OSError as e:
        logger.error(
            "P2P peer surface disabled — port %d is already in use (%s). "
            "Another Sautium node on this host? Set P2P_SYNC_PORT to a free "
            "port; the Web UI is unaffected.", port, e)
        return
    finally:
        probe.close()

    fds = _descriptors()
    connections = (_PEER_CONNECTIONS_MAX if fds is None
                   else max(256, min(_PEER_CONNECTIONS_MAX, fds // 2)))
    peer_chat.limit_wake_streams(connections * 3 // 4)
    bounds = dict(head_s=_PEER_HEAD_S, head_max=_PEER_HEAD_MAX, stall_s=_PEER_STALL_S,
                  max_connections=connections)
    # On the host's own network a front on this machine connects from
    # loopback, and the surface behind it binds there alone: the port the
    # front forwards to must answer nobody else, or anyone could set the
    # X-Forwarded-For it trusts. Behind a bridge the front arrives from the
    # gateway, and the port is published on loopback by compose
    # (P2P_SYNC_PUBLISH).
    gateway = None if settings.sautium_host_network else _default_gateway()
    if settings.p2p_trusted_front:
        bind, front = (("127.0.0.1", "127.0.0.1") if settings.sautium_host_network
                       else ("0.0.0.0", gateway))
        if front is None:
            logger.warning("P2P peer surface on :%d behind a trusted front, but no default "
                           "gateway in /proc/net/route — X-Forwarded-For will be ignored", port)
        else:
            logger.info("P2P peer surface on %s:%d behind a trusted front — plain HTTP, "
                        "X-Forwarded-For trusted from %s", bind, port, front)
        config = PeerSurfaceConfig(
            peer_app, host=bind, port=port,
            proxy_headers=True, forwarded_allow_ips=front,
            timeout_graceful_shutdown=_PEER_GRACE_S, timeout_keep_alive=_PEER_KEEPALIVE_S,
            http=peer_protocol(AutoHTTPProtocol, per_address=None, **bounds),
        )
    else:
        global _peer_tls
        from p2p_identity import tls_binding
        # The handshake is the protocol's (serving.peer_protocol), so uvicorn
        # serves plain TCP here and never sees the certificate.
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        load_bound(tls, _tls_dir(), tls_binding(settings))
        _peer_tls = tls
        # Peers that arrive from the gateway — all of them behind Docker
        # Desktop's published port — have no per-address share.
        serving.SHARED_ADDRESSES = frozenset({gateway}) if gateway else frozenset()
        # No proxy headers: uvicorn trusts loopback's X-Forwarded-For by
        # default, and on the host's network any local process could then
        # name the peer's address (the inbound proof reads it).
        config = PeerSurfaceConfig(
            peer_app, host="0.0.0.0", port=port, proxy_headers=False,
            timeout_graceful_shutdown=_PEER_GRACE_S, timeout_keep_alive=_PEER_KEEPALIVE_S,
            http=peer_protocol(AutoHTTPProtocol, per_address=_PEER_PER_ADDRESS,
                               shared=serving.SHARED_ADDRESSES, tls=tls, **bounds),
        )
    global _peer_server
    _peer_server = Server(config, what="the peer surface", ready=_peer_ready)
    try:
        await _peer_server.serve()
    except asyncio.CancelledError:
        raise
    except SystemExit as e:
        logger.error("P2P peer surface on :%d failed to start (exit %s) — "
                     "continuing without it", port, e.code)
    except Exception as e:
        logger.error(f"P2P sync server on :{port} stopped: {e}")


def _publish_load(snap: dict) -> None:
    """A band change of the load meter, for the Web UI: the snapshot kept
    (user_settings['p2p.load'] — a support bundle and the Sync screen's first
    paint read it) and said on the load's own channel, which reaches only
    the screen that shows it (routers/settings.py, the Library's word
    `load`)."""
    try:
        from desktop.p2p import load_meter, pricing
        from routers.settings import _write
        from db_pool import db_execute as _dbx
        pricer = pricing.current()
        _write("p2p.load", snap)
        _dbx("SELECT pg_notify(%s, %s)",
             (load_meter.CHANNEL,
              load_meter.message(snap, pricer.snapshot() if pricer else None)))
    except Exception as e:
        logger.debug(f"load publish failed: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup and shutdown events."""
    # Before anything starts a child
    from serving import hold_secrets
    held = hold_secrets()
    # An identity is the identity folder's alone since SEC-S5 §18: an
    # environment that still names the old credentials is told so
    if held & {"P2P_USERNAME", "P2P_PASSWORD"}:
        logger.warning("P2P_USERNAME / P2P_PASSWORD are read by nothing since this release: the node's "
                       "identity is its identity folder's. Remove them from .env")
    logger.info(f"Starting {running_line()}")
    room_to_wait()

    # The database is a precondition, not a step to log around: the process
    # that launched uvicorn waited for postgres first (Docker: entrypoint.py;
    # launcher: service_manager._wait_for_postgres), so a failure here is
    # real and ends the startup. Logging it and going on skipped the
    # migrations and died 25 s later on the first unguarded query anyway
    # (2026-09-22).
    test_db_connection()
    logger.info("Database connection successful")
    # A backend meant to be the master under another key refuses here, before
    # anything is written — the API secret, the agents' MCP config, the
    # migrations, the signing key of record (record_identity_state) — so
    # every restart refuses again (B-113). The process ends at once: uvicorn
    # logs an exception out of a lifespan with its traceback, and a refusal is
    # a state, not a crash; nothing has started that would need a stop.
    from p2p_identity import master_refusal
    refusal = await asyncio.to_thread(master_refusal, settings)
    if refusal:
        import os
        from uvicorn.main import STARTUP_FAILURE
        logger.error(refusal)
        logging.shutdown()
        os._exit(STARTUP_FAILURE)

    # Materialize the API secret on disk so launcher / sync_server can
    # read the same value, and warm the module-level cache. Reading at
    # startup surfaces filesystem errors here rather than on first
    # 401, and populating the cache means GET / never re-reads drvfs.
    _get_api_secret()
    _get_index_html()
    if sys.platform == "linux":
        # The Docker node writes its agents' MCP config itself; the launcher
        # writes its backend's before starting it
        from claude_code_runner import write_docker_mcp_config
        write_docker_mcp_config()

    # Validate configuration
    missing_settings = settings.validate_required_settings()
    if missing_settings:
        logger.warning(
            f"Missing required settings: {', '.join(missing_settings)}"
        )

    # Bring the schema and the data to this code's version before
    # anything writes: pending desktop/migrations/NNN_*.sql deltas and
    # the Python data migrations (identity rule). One place for every
    # node — Docker or launcher-run — see backend/db_migrate.py.
    import db_migrate
    drift = db_migrate.say_database_drift()
    db_migrate.apply_pending()
    if drift:
        # Said in the log before anything wrote; told to support once the
        # migrations made its table (a database no node started on has none)
        diag_record("database.drift", drift)
    # A node that reads its music under roots: the folder its owner chose is
    # the library's from here on, before anything reads a path
    import library_root
    await asyncio.to_thread(library_root.apply)
    # Every signed request derives its token from the epoch and the
    # node key; load both now so the first request never reads the
    # DB on the event loop (the auth middleware runs there).
    await asyncio.to_thread(device_auth.prime)
    await asyncio.to_thread(device_auth.prepare_setup)
    # The key this node signs with on record — or, with none, whether the
    # database says it had one (the account setup's question)
    await asyncio.to_thread(device_auth.record_identity_state)
    await asyncio.to_thread(device_auth.say_key_at_start)

    # Resolve the hardware profile (full/standard/lite — HARDWARE-TIERS.md).
    # Drives the pre-warm set below plus pool sizes, phantom minting and
    # stream-enrichment mode at their call sites.
    # This module imports no torch: the profile does, and only where the
    # models are installed and the owner's switch is on (tests hold a node
    # with the switch off to never loading it).
    import hardware_profile
    _profile = hardware_profile.resolve()
    if not _profile.ml_available:
        logger.info("AI models %s on this node: nothing is analysed here, no query is embedded",
                    "switched off" if _profile.models == "off" else "not installed")
    elif _profile.device == "cpu":
        logger.warning("No GPU detected. Audio embedding will be slow.")
    # Without a cap torch claims every core for intra-op parallelism and
    # starves the decode pool + event loop: CPU-only machines, and what an
    # MPS node runs on its CPU.
    capped = hardware_profile.cap_torch_threads(_profile)
    if capped:
        logger.info(f"torch CPU threads capped at {capped}")
    # The quiet hours (QUIET-PI-1), set before any pass that holds for them
    # starts: one inside them holds from its first seam
    from routers.settings import start_quiet_hours, write_searches_lyrics
    start_quiet_hours()
    write_searches_lyrics(_profile)
    # What a crash recovery took from autovacuum, given back in the
    # background — now and whenever the database comes back — held from its
    # first table by the music and the hours
    db_migrate.start_maintenance()
    # The models' give-backs on a thread of this one's making: one a
    # background thread made would run in the background's share at nice 19,
    # and a person's next load waits on its give-back (QUIET-PI-1)
    import model_cache
    model_cache.start_residency()

    # The fingerprint self-test, before anything could analyse: its verdict
    # is logged now and kept for the analysis passes and the notices.
    import provenance
    await asyncio.to_thread(provenance.fingerprinter)

    # The Last.fm account from user_settings (the authorization flow's one
    # road: no environment variable names a session).
    lastfm_auth.load_from_db()
    import listenbrainz_auth
    listenbrainz_auth.load_from_db()

    # Warm the external-API rate-limit cooldown cache from its table so a
    # restart mid-cooldown doesn't resume hammering a still-banning source.
    try:
        import api_cooldown
        api_cooldown.load_from_db()
    except Exception as e:
        logger.warning(f"Failed to load API cooldowns at startup: {e}")

    # The imported Last.fm history: a walk a restart interrupted resumes from
    # its cursor first — its session holds the canon from that moment, so no
    # pass places the prefix it read before the restart while it reads on —,
    # then the canon consumer that places waiting scrobbles.
    import lastfm_history
    lastfm_history.reset_reading()
    lastfm_history.resume()
    # The same for ListenBrainz's — and an export it waits for or places goes
    # on (listenbrainz_history) —, and Sautium's listens waiting to be sent
    # to it go out (listenbrainz_submit)
    import listenbrainz_history
    import listenbrainz_submit
    listenbrainz_history.reset_reading()
    listenbrainz_history.resume()
    listenbrainz_submit.start()
    # ...and those waiting for the person's Last.fm profile (lastfm_scrobbles)
    import lastfm_scrobbles
    lastfm_scrobbles.start()
    from canon import scrobbles as scrobble_canon
    scrobble_canon.start()

    # A node with catalogue slices and no MusicBrainz database re-makes its
    # canon's irreversible decisions on MusicBrainz's own answers: one consumer
    # asks for them at MusicBrainz's pace and wakes what waited (mb_answers).
    _register_mb_wakers()
    import mb_answers
    mb_answers.start()
    # What MusicBrainz credits each owned album to (album_credits): derived on
    # the database's word of a group set or a copy come, swept at its start
    from credits import album_credits
    album_credits.start()
    # Our own similar artists (artist_kin): computed again on the word that
    # something they are a function of changed, the first round at its
    # listener's connect or at the end of the maintenance pass's rebuild,
    # which its rounds wait for — told before the worker starts, so a rebuild
    # that ends as its listener connects still wakes it
    import artist_kin
    db_migrate.on_rebuild_over("artist_kin", artist_kin.kin.wake)
    artist_kin.kin.start()
    # ... and on a canon run's end, which binds MBIDs and merges artists
    from canon import on_algo_released
    on_algo_released("artist_kin", artist_kin.kin.wake)
    # Whose photos the pictures in the library's folders are, and which
    # namesake a row shows, are derived again on the library's word (a scan's
    # end, files removed, the listener's connect) and the end of a canon run
    # that wrote something (artist_photo.recheck); a dump load's end calls it
    # itself
    import artist_photo
    import library_counts
    library_counts.subscribe(artist_photo.recheck, library_counts.OWNED_CHANGED,
                             picks=library_counts.files_word)
    on_algo_released("artist_photo", artist_photo.recheck, wrote=True)
    # The list of artist pictures on Wikimedia Commons, where this release
    # pins another than the node holds
    import commons
    commons.start()
    _start_slice_rebuilder()
    _start_slice_checker()

    # The install-time AI pick (the wizard's via backend.env, compose's
    # DEFAULT_PROVIDER) becomes the user_settings row at the first boot
    # without one; from then on the row is the pick every reader sees.
    from routers.settings import seed_ai_provider_from_env
    seed_ai_provider_from_env()

    # Same idea for AI provider API keys — Web UI writes them to DB,
    # but providers/__init__.py reads `settings.anthropic_api_key`
    # etc. Without this overlay AnthropicProvider would not register
    # until the user re-saved the key after a backend restart.
    try:
        from routers.settings import load_ai_credentials_from_db
        load_ai_credentials_from_db()
    except Exception as e:
        logger.warning(f"Failed to overlay AI credentials at startup: {e}")

    # The HQPlayer the person chose, copied onto the runtime settings — or
    # none: the environment's address is dropped here (hqp_library.driven).
    # After db_migrate above, never before it: hqp_choice_v1 is the last
    # reader of the environment's address, and saves it for an install it
    # configured.
    try:
        from routers.settings import load_hqplayer_from_db
        load_hqplayer_from_db()
    except Exception as e:
        logger.warning(f"Failed to overlay HQPlayer settings at startup: {e}")

    # Activate the persisted playback output (nothing chosen is this device:
    # HARDWARE-TIERS §2.6 — no configured output, no status loop).
    from routers.player import stop_status_poller
    from playback.manager import manager as playback_manager
    playback_manager.init_from_settings()

    # Re-bind queued slots whose file leaves the library (the media_files
    # delete trigger NOTIFYs sautium_files_removed), and read their ways in
    # again when a folder stops or starts answering — only after the
    # activation above is done, never beside it (B-285 O4)
    from playback.manager import start_files_listener, stop_files_listener
    start_files_listener()


    # A disk plugged in after this start, on a node that reads under roots
    import mount_watch
    mount_watch.start()

    # HQPlayer on this machine (HQP-SERVICE-1): its DAC heard coming and
    # going, and what the host sees of it asked once — the screen then has
    # the host's view before anyone acts
    import hqp_here
    await asyncio.to_thread(hqp_here.start)
    # ... and its transport heard while the node plays elsewhere (HQP-HERE-1):
    # the output restored above moved it already where it was restored
    await asyncio.to_thread(hqp_here.follow)
    _host_tasks.append(_host_task(_ask_the_host()))

    # A Raspberry Pi's weak supply, said once (no thread anywhere else)
    import power_watch
    power_watch.start()

    # The streaming-preview service (provider registry, yt-dlp's build and
    # its refresh loop) follows the owner's streaming library: up while it is
    # on, and its switch's route brings it up or down later.
    try:
        from streaming import service as streaming_service
        streaming_service.follow_switch(settings, asyncio.get_running_loop())
    except Exception as e:
        logger.warning(f"Streaming preview init failed: {e}")

    # Claude Code on an image that fetches it (agent_install): where it is
    # the pick, or a version of it is here, the start installs the release's
    # version or checks the one in place
    import agent_install
    from routers.settings import _read as _read_setting
    agent_install.prepare(_read_setting("ai.provider"))

    # Start chat SSE listener
    from routers.p2p import start_chat_listener, stop_chat_listener
    start_chat_listener()

    # Start sync SSE listener (bridges launcher NOTIFY → the Library's wakes)
    from routers.settings import start_sync_listener, stop_sync_listener
    start_sync_listener()

    # The sharing switches as the database holds them, before anything serves
    # a peer or asks the network; then moved by their event (routers/sync) —
    # no reader of them reads the database
    from routers.sync import (sharing_changed, sharing_hooks, start_sharing_listener,
                              stop_sharing_listener)
    sharing_hooks.append(_drawn_from_sharing)
    await asyncio.to_thread(sharing_changed)
    start_sharing_listener()

    # Start gear research worker (drains queued gear_models, wakes on NOTIFY)
    from gear_research_worker import start_gear_research_worker, stop_gear_research_worker
    start_gear_research_worker()

    # Bridge worker state NOTIFYs to the research-state SSE for UI chips
    from routers.gear_models import start_gear_state_listener, stop_gear_state_listener
    start_gear_state_listener()
    from routers.discovery import (start_mb_sources_listener,
                                   stop_mb_sources_listener)
    start_mb_sources_listener()

    # Rebuild the Home Recommendations ranking on every listening-history
    # write (the table's trigger NOTIFYs sautium_listens)
    from routers.home import (start_recommendations_listener,
                              stop_recommendations_listener)
    start_recommendations_listener()

    # Derive P2P identity (single resolution point, cached in p2p_identity —
    # the same cache later serves peer-chat, receipts and /health).
    _p2p_identity = None
    if settings.p2p_enabled:
        try:
            from p2p_identity import resolve_identity
            _p2p_identity = await asyncio.to_thread(resolve_identity, settings)
        except Exception as e:
            logger.warning(f"P2P identity derivation failed: {e}")

    # Identity registry schema (idempotent) — the peer surface's identity gate
    # writes p2p_identities / p2p_node_bans; a node updated in place gains
    # the table without a manual migration.
    try:
        from desktop.p2p import identity_registry
        from db_pool import get_conn as _get_conn

        def _registry_schema():
            from desktop.p2p import contact_log, gate_pool
            with _get_conn() as conn:
                identity_registry.ensure_schema(conn)
                contact_log.ensure_schema(conn)
                gate_pool.ensure_schema(conn)
        await asyncio.to_thread(_registry_schema)
    except Exception as e:
        logger.warning(f"identity registry schema init failed: {e}")

    # Load meter: this process tree's CPU against the profile ceiling +
    # playback as a priority signal — headroom/dormancy for everything
    # discretionary (miner hold, DHT pacing, the gate). Published on band
    # changes for the Web UI: user_settings['p2p.load'] and the snapshot on
    # the load's own channel (load_meter.CHANNEL). Playback is the one switch
    # `load_meter.listening` — HQPlayer playing on this machine — which the
    # PlaybackManager sets on every status it publishes (LISTEN-YIELD-1).
    global _load_meter, _playback_signal
    # The switch as a session advisory lock in PostgreSQL — what a backup in
    # another process (python -m backup) and a launcher's passes wait on; a
    # dead backend releases it (backup.PlaybackSignal). Beside the meter, not
    # of it: the switch is there whether or not the meter starts.
    from backup import PlaybackSignal
    _playback_signal = PlaybackSignal(settings.database_url)
    try:
        from desktop.p2p import load_meter as _lm
        import hardware_profile as _hp

        _load_meter = _lm.install(_lm.LoadMeter(_hp.resolve().name))
        _load_meter.subscribe(_publish_load)
        _load_meter.start()
        await _gate_at_start()
    except Exception as e:
        logger.warning(f"load meter unavailable: {e}")

    # Identity certificate + proof (routers/p2p's identity worker): owned by
    # the process that serves the peer surface — never a launcher-mode
    # backend — and started here for a node that has an account; an account
    # made later starts it then (routers/auth.create_account).
    global _mailbox_stop, _mailbox_task
    _mailbox_stop = threading.Event()
    if _p2p_identity:
        from routers.p2p import start_identity_worker
        await start_identity_worker()

    # The master's Worker mailbox (Ф16): messages parked while this node was
    # offline are drained on the wake socket — only the shipped master has one.
    try:
        from master_node import MASTER_PUBKEY_HEX
        if settings.p2p_enabled and is_master():
            from desktop.p2p import mailbox_client
            from p2p_identity import load_signing_key
            from routers.peer_chat import mailbox_import
            from routers.support import mail_guard_read
            _mailbox = mailbox_client.MasterMailbox(
                MASTER_PUBKEY_HEX, load_signing_key(settings).sign, mailbox_import,
                on_guard=mail_guard_read, peer_port=_peer_port(), on_connected=_internet_answers)
            _mailbox_task = asyncio.create_task(_mailbox.run(lambda: not _mailbox_stop.is_set()))
            logger.info("master mailbox: wake socket task started")
            # The support desk (routers/support, routers/peer_diag): parked
            # warrants go down a node's wake stream the moment it subscribes;
            # old reports and bundles are swept at the start (and after it by
            # support.sweep_if_due).
            from routers import peer_chat, peer_diag, support
            peer_chat.set_subscribe_hook(peer_diag.on_wake_subscribed)
            await asyncio.to_thread(support.sweep_retention)
            logger.info("support desk: warrant dispatch armed")
    except Exception as e:
        logger.warning(f"master mailbox init failed: {e}")

    # The peer surface: sync protocol only, on its own port (p2p_app.py).
    # Everything a peer is told about this node points here — never at the
    # Web UI port, whose page carries the API secret.
    global _p2p_server_task, _peer_ready, _lan_discovery, _upnp, _peer_tls, _volunteer, _offer_hook
    if settings.serves_peer_surface:
        # Support diagnostics' start-of-life note where this backend ships
        # them (diag_node; a launcher-mode backend's launcher records its own)
        import diag_node
        diag_node.begin_session()
    announce_port = _peer_port()
    _peer_ready = asyncio.Event()
    import p2p_identity
    for follower in _IDENTITY_FOLLOWERS:
        p2p_identity.on_change(follower)
    if device_auth.launcher_mode():
        device_auth.start_born_listener()
        # Before the bind: the launcher answers the start's announcement with
        # what stopped in its process, said on This machine (B-390)
        await asyncio.to_thread(hear_the_launcher)
    if settings.p2p_enabled and settings.p2p_sync_port and settings.sautium_host_network:
        _start_host_network()
    if settings.p2p_sync_port:
        _p2p_server_task = asyncio.create_task(
            _serve_p2p(settings.p2p_sync_port))

    # The pull side — the sync walk shared with the launcher. Until
    # 2026-09-08 a Docker node only served pulls and accepted carry; now it
    # walks the network like any launcher: the Worker directory and the DHT
    # tiers, on the same triggers (NOTIFY sautium_sync_request, the
    # sync.auto_interval_min timer, first run at the first source, the
    # sharing switch turned back on).
    global _sync_walk, _sync_walk_tasks
    if settings.serves_peer_surface:
        from desktop.p2p import sync_walk
        _sync_walk = _build_sync_walk()
        _sync_walk.bind()
        _sync_walk_tasks = [
            _host_task(sync_walk.listen_notifications(
                settings.database_url,
                {"sautium_sync_request": lambda: _sync_walk.request("request")},
                lambda: _sync_walk.running, diag_record=diag_record,
                on_stopped=functools.partial(listen_stopped, "sync-walk-listen"))),
            _host_task(_sync_walk.dispatch_loop()),
            _host_task(_sync_walk.interval_loop()),
        ]
        from routers.sync import sharing_hooks
        sharing_hooks.append(_walk_follows_sharing(asyncio.get_running_loop(), _sync_walk))
        logger.info("P2P sync walk armed")

        # The ListenBrainz slice cycle rides the same triggers as on the
        # launcher: the artist_mbids trigger, an artist page's request, a
        # local dump finishing/deleted, the walk's post-run hook, the timer.
        global _lb_cycle, _lb_cycle_tasks
        _lb_cycle = _build_lb_cycle(_sync_walk)
        _lb_cycle.bind()
        _lb_cycle_tasks = [
            _host_task(sync_walk.listen_notifications(
                settings.database_url,
                {"sautium_lb_pending": lambda: _lb_cycle.request("pending"),
                 "sautium_lb_request": lambda: _lb_cycle.request("request"),
                 "sautium_lb_sources": lambda: asyncio.create_task(_dumps_changed(_lb_cycle))},
                lambda: _lb_cycle.running,
                # A page's request made while no LISTEN was up is asked now.
                on_listening=lambda: asyncio.create_task(_lb_cycle.pages_waiting()),
                diag_record=diag_record,
                on_stopped=functools.partial(listen_stopped, "lb-cycle-listen"))),
            _host_task(_lb_cycle.dispatch_loop()),
            _host_task(_lb_cycle.interval_loop()),
        ]

        # The MusicBrainz slice cycle — until 2026-09-24 launcher-only, so a
        # dump-less Docker node had no MB data but click-to-mint's. Woken by
        # the names imported Last.fm scrobbles wait on, by enrichment that
        # minted phantom names, by a remote search that ran out of sources,
        # and by the walk's post-run hook; the timer is the fallback.
        global _mb_cycle, _mb_cycle_tasks
        _mb_cycle = _build_mb_cycle(_sync_walk)
        _mb_cycle.bind()
        _mb_cycle_tasks = [
            _host_task(sync_walk.listen_notifications(
                settings.database_url, _mb_cycle_wakes(), lambda: _mb_cycle.running,
                on_listening=lambda: asyncio.create_task(_dumps_changed()),
                diag_record=diag_record,
                on_stopped=functools.partial(listen_stopped, "mb-cycle-listen"))),
            _host_task(_mb_cycle.dispatch_loop()),
            _host_task(_mb_cycle.interval_loop()),
        ]

        if _lan_discovery is not None:
            from routers.sync import serving_enabled, sharing_hooks
            try:
                await _lan_discovery.start()
                # The beacon names this node only while it passes on. The
                # switch moves on the chat lane (its listener's read) and the
                # beacon lives on this loop, where the value is read; told
                # first, then set: a move meanwhile is not missed
                loop = asyncio.get_running_loop()
                sharing_hooks.append(lambda before, after: loop.call_soon_threadsafe(
                    lambda: _lan_discovery.set_beaconing(serving_enabled())))
                _lan_discovery.set_beaconing(serving_enabled())
                logger.info("LAN discovery on the host's network (peer port %d)", announce_port)
            except OSError as e:
                logger.warning(f"LAN discovery could not start: {e}")
                _lan_discovery = None

    # Start DHT service for P2P peer discovery
    global _dht_service, _dht_online_task, _dht_began_at
    if settings.p2p_enabled and HAS_LIBTORRENT and settings.p2p_sync_port:
        try:
            from desktop.p2p.dht_state import DhtStateStore
            from desktop.p2p.lan_address import default_source
            from routers.sync import serving_enabled
            _dht_service = DHTService(
                sharing_enabled=serving_enabled,
                listen_port=settings.p2p_dht_port,
                http_port=announce_port,
                state_store=DhtStateStore(settings.database_url),
            )
            _dht_began_at = default_source()
            await _dht_service.start()
            if _sync_walk is not None:
                _sync_walk.dht = _dht_service
            if _lb_cycle is not None:
                _lb_cycle.dht = _dht_service
            if _mb_cycle is not None:
                _mb_cycle.dht = _dht_service

            if _load_meter is not None:
                _dht_service.set_pace_provider(_load_meter.announce_pace)

            # Relay clients announce through this node whenever they
            # subscribe — a callback registration, needs no routing table.
            try:
                from routers.peer_chat import admissions, set_client_announce_cbs, set_own_addresses
                set_own_addresses(_own_addresses)
                set_client_announce_cbs(
                    lambda code, key: asyncio.get_running_loop().create_task(
                        _dht_service.announce_client(code, key)),
                    _dht_service.withdraw_client)
                _dht_service.set_client_announcers_listener(admissions.announced)
            except Exception as e:
                logger.warning(f"relay announce callbacks failed: {e}")
            _dht_service.set_seen_elsewhere_listener(_seen_elsewhere)
            _dht_service.set_joined_listener(_dht_joined)

            async def _dht_online() -> None:
                """Everything that needs a bootstrapped routing table — the
                discovery/identity keys, capabilities, the relay role, the
                rare-artist tail, the re-announce cycles. A task, so the
                lifespan (and every request behind it) does not wait out a
                cold bootstrap; with a restored table it is seconds."""
                global _dht_reannounce_task
                try:
                    await _dht_service.wait_ready()
                    if _dht_service.bootstrapped:
                        _internet_answers()

                    # The discovery key — how peers find this node at all.
                    await _dht_service.announce_node()

                    # Announce user identity in DHT
                    # The identity of this moment, not the start's: an
                    # account made, or a key rotated, while the DHT was
                    # still bootstrapping is the one announced
                    await _announce_user()

                    # What this node offers strangers, as far as the DHT
                    # has keys for it (_hold_offer, the directory's source
                    # too): the dumps it passes on, so dump-less nodes find
                    # it as a slice source without a LAN beacon or a
                    # hand-written peer entry, and the relay role (Phase D)
                    # — the master is relay #0, its peer port reachable by
                    # deployment (a forward, a trusted front); any other
                    # node holds it while its chat client's verdict says it
                    # is reachable at the port it names (_relays). Read
                    # again at every move of a dump, a switch, the verdict
                    # or the port. The relay announce is what CGNAT clients
                    # discover relays by; the wake/forward/ack contract is
                    # served on the peer port either way.
                    await _hold_offer()
                    asyncio.create_task(_relay_cap_loop())

                    # Rare-artist tail — registration only; the drip loop in
                    # dht_service announces it at its own spacing, and only
                    # under the network-size verdict, which the sync walk
                    # measures per run and persists — start from the last one.
                    from routers.settings import _read as _read_setting
                    tail_enabled, artist_uuids = await asyncio.to_thread(
                        lambda: (bool(_read_setting("p2p.rare_mode")), _get_announce_tail_uuids()))
                    _dht_service.set_tail_enabled(tail_enabled)
                    if artist_uuids:
                        asyncio.create_task(
                            _dht_service.announce_artists(artist_uuids))
                        logger.info(
                            f"P2P online: node announced, {len(artist_uuids)} "
                            f"rare artists queued (peer port {announce_port})"
                        )
                    else:
                        logger.info(
                            "P2P online: node announced (no rare-artist tail)")

                    # Periodic re-announce
                    _dht_reannounce_task = asyncio.create_task(
                        _dht_service.periodic_reannounce()
                    )
                    # With no network the DHT is no source yet: _dht_joined says it
                    if _sync_walk is not None and _dht_service.bootstrapped:
                        _sync_walk.first_source.set()
                except Exception as e:
                    logger.error(f"DHT online sequence failed: {e}")

            _dht_online_task = asyncio.create_task(_dht_online())
        except Exception as e:
            logger.error(f"DHT startup failed: {e}")
            await asyncio.to_thread(diag_record, "p2p.start_failed", {"step": "dht", "error": str(e)[:500]})
            _dht_service = None
    # The client half of chat (desktop/p2p/chat_client.py): the Support
    # contact, the handshakes, the outbox, the history, the wake streams it
    # holds, the reachability verdict. Built only where this backend owns
    # the peer surface — one deliverer per database — and never on the master.
    if settings.serves_peer_surface:
        try:
            import p2p_chat
            p2p_chat.configure_client(
                announce_port=_announce_port, dht=_dht_service, lan=_lan_discovery,
                heuristic=_upnp_heuristic if _upnp is not None else None,
                own_addresses=_router_address,
                on_reachability=_apply_reachability)
            await p2p_chat.start_client()
        except Exception as e:
            logger.error(f"chat client start failed: {e}", exc_info=True)
            await asyncio.to_thread(diag_record, "p2p.start_failed",
                                    {"step": "chat client", "error": str(e)[:500]})
        if _upnp is not None:
            _host_tasks.append(_host_task(_map_peer_port()))
            # On the host's network alone, as the mapping and the beacon: a
            # bridge-networked container hears only its own namespace, whose
            # address does not move (lan_address)
            from desktop.p2p.lan_address import AddressWatch
            _host_tasks.append(_host_task(AddressWatch(_lan_moved, on_open=_address_at_watch).run()))
        _volunteer = _build_volunteer()
        _host_tasks.append(_host_task(_volunteer.run()))
        from routers.settings import relay_hooks
        from routers.sync import sharing_hooks
        _offer_hook = _offer_follows(asyncio.get_running_loop())
        sharing_hooks.append(_offer_hook)
        relay_hooks.append(_offer_hook)

    if settings.p2p_enabled and not settings.p2p_sync_port:
        # P2P_SYNC_PORT=0 is how the launcher says "my own sync server owns
        # the peer surface and the DHT" — announcing a port we do not serve
        # would publish a dead address. Not a fault, and it must be tested
        # BEFORE the libtorrent check: a launcher-mode backend has no
        # libtorrent by design, and the old order blamed that first, sending
        # readers hunting a phantom install bug (support bundle, 2026-08-26).
        logger.info("Backend peer surface off (P2P_SYNC_PORT=0) — DHT owned "
                    "by the launcher's sync server")
    elif settings.p2p_enabled and not HAS_LIBTORRENT:
        logger.warning("P2P enabled but libtorrent not installed — DHT disabled")

    # How long the models stay is the owner's choice (compute.models_kept,
    # MODELS-ON-DEMAND-1): kept, the profile's set is pre-warmed so
    # Discovery's first query doesn't wait for a cold load — in a background
    # thread, so uvicorn reports "startup complete" at once, and
    # model_cache.get_model is single-flight, so a request landing
    # mid-warmup queues on the same load. Discovery checks
    # `model_cache.is_loaded` per block and serves `warming` for any block
    # whose model is still loading. The set comes from the hardware profile:
    # full warms everything, standard drops MADLAD (it lazy-loads on the
    # first non-English Sound query), lite warms nothing. Loaded when needed,
    # nothing loads here: each model loads for the work that needs it and is
    # given back at that work's end. The model modules are imported at their
    # first load, under model_cache's factory lock (model_cache.model_module).
    import model_cache
    from routers.settings import models_kept
    model_cache.set_kept(await asyncio.to_thread(models_kept))
    if model_cache.kept() and _profile.prewarm_keys:
        asyncio.create_task(asyncio.to_thread(model_cache.prewarm, _profile.prewarm_keys))

    # Background (network-only) enrichment — gated by the
    # `enrichment.background_enabled` user_settings flag. The toggle in
    # More → This machine › Background work also calls start()/stop() so the flag and the
    # thread state stay in lockstep.
    try:
        import background_enrichment
        from routers.settings import _read as _read_setting
        if bool(await asyncio.to_thread(_read_setting, "enrichment.background_enabled")):
            background_enrichment.start()
    except Exception as e:
        logger.warning(f"Background enrichment autostart failed: {e}")

    # The curated albums, where the network was not there for them: its
    # return brings them (B-611)
    import seed_import
    if await asyncio.to_thread(seed_import.network_wanted):
        _host_tasks.append(_host_task(seed_import.follow_network()))

    # The re-read of old tracks: goes on where the owner started it
    from reread import reread
    await asyncio.to_thread(reread.start)

    # A launcher's model stack, where it is missing: installed in the
    # background and attached at its end, without a restart (FIRST-RUN-1)
    import ml_stack
    ml_stack.startup()

    # The sealing owner: author-signs on every producer's wake, Worker-stamps
    # on its own cadence (notary.py). The startup wake is the catch-up for
    # whatever was sealed or shed while the backend was down — a canon
    # migration, --renormalize.
    import notary
    if notary.start():
        notary.wake("startup")
        # Witness records wake it through the database: the launcher records
        # them from its own process (notary.py)
        notary.start_witness_listener()

    # Dump auto-updates — MusicBrainz and ListenBrainz statistics (opt-in
    # toggles in More → Offline databases), at night in the person's window:
    # a start inside it checks at once, one outside it waits for the night.
    # What a load the end of the last backend cut left is put right before
    # that, at any hour, and the load finished where its archives are whole on
    # the disk: a start downloads nothing but what a person asked for and no
    # job had begun.
    from routers.settings import lb_job, mb_job, nightly
    for job in (mb_job, lb_job):
        await asyncio.to_thread(job.finish_cut)
    nightly.start()

    # New music appears by itself where the library's mount delivers events
    # (library_watch): armed, it queues the whole library once — what changed
    # while the node was down — and each folder that changes after.
    import library_watch
    # What the scan queue leaves for the music's end runs at its stop —
    # subscribed before the watch queues the library's first scans
    from desktop.p2p import load_meter as _lm_scans
    _lm_scans.listening.subscribe(lambda active: active or resume_scans())
    await asyncio.to_thread(library_watch.start, request_scan)

    yield

    # Shutdown
    import database
    # Whoever stands in line for a connection is let go, and nobody new
    # stands, in either pool: a thread that waited would hold this stop
    end_waits()
    database.end_waits()
    library_watch.stop()
    # Every HQPlayer link first (playback.hqp_link): what waits on HQPlayer
    # — a build's held answer, background work waiting it out, a Stop an
    # output switch owed — gives up at once: a wait is woken and its own
    # thread closes its socket, an idle socket is closed by the close.
    from playback import hqp_link
    hqp_link.close_all("the node is stopping")
    # Every peer exchange in flight ends now and none begins (the walk's, the
    # slice cycles', a remote search's): each holds a worker thread, which
    # asyncio.run's close and the interpreter's exit wait for, at most the
    # exchange's own bound — a pull's five minutes
    from desktop.api_client import end_peer_exchanges
    end_peer_exchanges("the node is stopping")
    # The accelerator's heavy passes as well (device.heavy_pass): none goes
    # from now on, a stream's analysis waiting for the run is told so, the
    # run ends at its next track, and the queued streams go with the process.
    import device
    device.close_heavy_passes()
    # The passes that run a model are told to stop now, and waited for at
    # their seam once the other stops have ended (_join_passes, B-293)
    background_enrichment = sys.modules.get("background_enrichment")
    if background_enrichment is not None:
        background_enrichment.stop()
    ml_stack = sys.modules.get("ml_stack")
    if ml_stack is not None:
        ml_stack.close()
    _cancel_analysis_run()
    reread.stop()
    # Imported at the start unless that failed (said there): never again here
    streaming_service = sys.modules.get("streaming.service")
    if streaming_service is not None:
        streaming_service.stop_enrichers()
    # The stops that wait, side by side on threads of their own: the stop
    # takes the longest of them, never their sum. The longest is a benchmark
    # run's, which drives HQPlayer on its own connection: cancelled, and
    # given the seconds to put HQPlayer back (its volume, its settings)
    # before the output is let go — the passes' seam waited for after them
    # may take minutes (desktop/node_stop.py), these never. Beside it: the
    # notary's stamp in flight, a gear
    # research call, the load meter; the listeners end at once
    # (db_pool.Listener). Run one after another, the listeners' joins alone
    # took five seconds of a Mac's stop (2026-10-25).
    from playback import hqp_ab, hqp_benchmark, tracker
    import notary

    def _stop_playback() -> None:
        within = time.monotonic() + 6.0
        # One of the two holds the output at a time: the other returns at once
        hqp_ab.shutdown(6.0)
        hqp_benchmark.shutdown(6.0)
        stop_status_poller()
        # The queue and where its listen stopped — let go above if it
        # sounded — written now, not by a timer that goes with the process
        # (B-353)
        playback_manager.persist_owed()
        # The listens the last ticks ended, written before the pool closes —
        # inside the six seconds this stop takes at most: a write held past
        # them waits on a rewrite of its track still in flight (said)
        tracker.stop(max(0.0, within - time.monotonic()))

    def _stop_load_meter() -> None:
        if _load_meter is not None:
            _load_meter.stop()
        if _playback_signal is not None:
            _playback_signal.close()

    import artist_kin
    from credits import album_credits
    waits = [asyncio.create_task(asyncio.to_thread(stop)) for stop in (
        _stop_playback, _stop_load_meter, notary.stop, stop_gear_research_worker,
        stop_files_listener, stop_chat_listener, stop_sync_listener, stop_sharing_listener,
        stop_gear_state_listener, stop_mb_sources_listener, stop_recommendations_listener,
        album_credits.stop, artist_kin.kin.stop,
        notary.stop_witness_listener, device_auth.stop_born_listener, stop_hearing_the_launcher,
        db_migrate.stop_maintenance)]
    from routers.covers import stop_photos
    waits.append(asyncio.create_task(stop_photos()))
    if _mailbox_stop:
        _mailbox_stop.set()
    from routers.p2p import close_identity_worker
    await close_identity_worker()
    if _mailbox_task:
        _mailbox_task.cancel()
        try:
            await _mailbox_task
        except asyncio.CancelledError:
            pass
    if _p2p_server_task:
        # uvicorn's own stop (a SIGTERM's has made it already): the requests
        # let go, then the surface's lifespan ends its contact log's writer —
        # a cancel skipped both, and the writer flushed after the pool closed
        if _peer_server is not None:
            _peer_server.should_exit = True
        else:
            _p2p_server_task.cancel()        # never began: it made its server with no await before
        try:
            await _p2p_server_task
        except asyncio.CancelledError:
            pass
    for _task in (_dht_online_task, _dht_reannounce_task):
        if _task:
            _task.cancel()
            try:
                await _task
            except asyncio.CancelledError:
                pass
    if _lb_cycle is not None:
        _lb_cycle.stop()
    if _mb_cycle is not None:
        _mb_cycle.stop()
    if _sync_walk is not None:
        _sync_walk.stop()
    for _task in (*_mb_cycle_tasks, *_lb_cycle_tasks, *_sync_walk_tasks, *_host_tasks):
        if _task.done():
            continue        # ended by itself: a failure was said as it ended (_host_task)
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
    import p2p_chat
    await p2p_chat.stop_client()
    if _lan_discovery is not None:
        await _lan_discovery.stop()
    # The router's mapping removed (miniupnpc's own bounds: a connect of 3 s,
    # an answer of 5) beside the DHT's stop (its save, 5 s at most), and
    # both beside the waits above: the stop takes the longest
    stops = []
    if _upnp is not None:
        stops.append(asyncio.to_thread(_upnp.close_ports))
    if _dht_service:
        stops.append(_dht_service.stop())
    await asyncio.gather(*stops)
    _upnp = None
    _peer_tls = None
    if _offer_hook is not None:
        from routers.settings import relay_hooks
        from routers.sync import sharing_hooks
        sharing_hooks.remove(_offer_hook)
        relay_hooks.remove(_offer_hook)
        _offer_hook = None
    _volunteer = None
    _dht_service = None
    await asyncio.gather(*waits)

    # The passes told to stop above end at their seam: a batch or a track
    # inside a model runs to its end — minutes where the models run on the
    # CPU, which every stop path gives the backend (desktop/node_stop.py) —
    # and is waited for here, with no timeout, before the models and the
    # pool go: a thread still inside torch when the interpreter finalizes
    # aborts the process (B-293)
    await asyncio.to_thread(_join_passes)
    # The passes with a stop of their own have ended at it, those without one
    # are daemons that end with the process: what is still held on the music
    # now is a pool thread of the walk's, whose exit the interpreter would
    # wait for — closed, it goes on to its stop, never to its next item
    # (load_meter.Listening.close)
    from desktop.p2p import load_meter as _lm_stop
    _lm_stop.listening.close()

    # Cleanup resources
    import model_cache
    model_cache.shutdown()

    if settings.serves_peer_surface:
        import diag_node
        await diag_node.end_session()

    from db_pool import close_pool
    close_pool()

    logger.info("Shutting down application")


# Initialize FastAPI app
app = FastAPI(
    title=settings.app_name,
    version=running_version(),
    description="Self-hosted music companion — library, playback, assistant and the collectors' network",
    lifespan=lifespan,
    # No interactive docs: their pages load their scripts from a CDN, and
    # only a signed caller could open them. /openapi.json stays.
    docs_url=None, redoc_url=None,
)

# Every HTML page the node serves says what it may load (csp.py).
app.add_middleware(csp.PolicyMiddleware)

# Enable gzip compression for sync API responses
app.add_middleware(GZipMiddleware, minimum_size=1000)


def test_db_connection() -> bool:
    """Test PostgreSQL connection."""
    conn = psycopg2.connect(settings.database_url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT version();")
            version = cursor.fetchone()
        logger.debug(f"PostgreSQL version: {version[0]}")
        return True
    finally:
        conn.close()


def _get_announce_tail_uuids() -> list[str]:
    """The rare-artist tail to announce by exact key (dht_service docstring).
    Query and reasoning live in sync_queries.get_announce_tail_uuids — the
    two surfaces must announce by the same rule or a carrier's holdings are
    findable from one and invisible from the other."""
    from routers.settings import _read
    from routers.sync import carry_queries
    limit = _read("sync.announce_limit")
    limit = int(limit) if limit else 0
    if limit <= 0:
        return []
    if carry_queries is None:
        logger.error("desktop/ is not mounted — announcing the node key only")
        return []
    conn = psycopg2.connect(settings.database_url)
    conn.autocommit = True
    try:
        cur = conn.cursor()
        cur.execute(carry_queries.ANNOUNCE_TAIL_SQL, (limit,))
        return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


@app.get("/")
async def root() -> HTMLResponse:
    """Serve the Web UI shell. Carries NO key.

    This page used to inline the HMAC secret, on the reasoning that
    cross-origin scripts cannot read a response body. True — but it made the
    key readable by every device that could load the page, permanent,
    unrevocable and shared, and DNS rebinding defeats the same-origin
    argument by making the attacker's page *be* the origin. The browser now
    signs with a device token it obtains through /api/auth (see
    backend/device_auth.py) and keeps in localStorage, which a rebinding
    origin cannot reach.
    """
    html = _get_index_html()
    inject = f'<script>window.__SAUTIUM_BUILD={ui_build()};</script>'
    if "</head>" in html:
        html = html.replace("</head>", f"  {inject}\n</head>", 1)
    else:
        html = inject + html
    return HTMLResponse(
        content=html, headers={"Cache-Control": "no-store"}
    )


@app.get(HEALTH_PROBE_PATH, status_code=204, include_in_schema=False)
async def health_probe() -> None:
    """The image's health check: the process serves. It says nothing of the
    node (unsigned, like `/`), and its access line is not logged."""


@app.get("/health")
async def health_check() -> Dict[str, Any]:
    """Detailed health check including database, GPU, and P2P status.

    Deliberately NOT `type: "sautium-peer"` — that marker is how probes
    recognise a peer surface, and this port serves the Web UI, whose page
    carries the API secret. Claiming it here is how the Web UI port ended
    up in peer candidate lists after the peer-protocol moved to its own
    port (p2p_app.py). The peer surface is the only thing that may claim
    it."""
    health_status = {
        "status": "healthy",
        "type": "sautium-webui",
        "checks": {}
    }

    import hardware_profile
    import library_root
    from routers.sync import SYNC_CAPABILITIES, mb_dump_version, node_pubkey_hex

    def asked() -> tuple:
        try:
            db_query_one("SELECT 1 AS ok")
            database = "ok"
        except Exception as e:
            database = f"error: {str(e)}"
        return database, hardware_profile.resolve().models, library_root.paths(), mb_dump_version()

    # Database check — off the loop, with all this answer takes from the
    # database: the launcher and LAN discovery probe this endpoint, and a
    # fresh connection opened inline stalled every other request for as long
    # as it took. On a thread and a connection of its own: what it says of the
    # database is never that others stand in line for one.
    database, models, folders, mb_dump = await in_health_lane(asked)
    health_status["checks"]["database"] = database
    if database != "ok":
        health_status["status"] = "degraded"

    # GPU check — of the torch this process loaded, if it did (models on)
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        health_status["checks"]["gpu"] = {
            "available": True,
            "name": torch.cuda.get_device_name(0),
            "memory_gb": round(
                torch.cuda.get_device_properties(0).total_memory / 1e9, 1
            )
        }
    else:
        health_status["checks"]["gpu"] = {
            "available": False,
            "torch_installed": models != "absent",
        }

    # The library's folders: how many, and how many answer by this process's
    # recorded look (scanner.gone_prefixes) — counts, no path
    from scanner import gone_prefixes
    gone = set(gone_prefixes())
    health_status["checks"]["music_library"] = {
        "folders": len(folders),
        "answering": sum(1 for f in folders if f.rstrip("/") + "/" not in gone),
    }

    # P2P / DHT status
    if _dht_service:
        health_status["checks"]["dht"] = {"owner": "backend", **_dht_service.get_dht_stats()}
    else:
        # Launcher mode (P2P_SYNC_PORT=0): the DHT lives in the launcher's
        # own process — this backend never runs one, so reporting its own
        # libtorrent here described a DHT nobody uses (support bundle,
        # 2026-08-26). The launcher's sync server /health is the real one.
        launcher_owned = bool(settings.p2p_enabled and not settings.p2p_sync_port)
        health_status["checks"]["dht"] = {
            "owner": "launcher" if launcher_owned else "backend",
            "available": None if launcher_owned else HAS_LIBTORRENT,
            "running": None if launcher_owned else False,
            "enabled": settings.p2p_enabled,
        }

    # MB dump capability — dump-less peers pick slice sources by this field
    # (same contract as the launcher sync server's /health). node_id = the
    # backend's Ed25519 pubkey, matching the launcher convention.
    health_status["mb_dump"] = mb_dump
    health_status["node_id"] = node_pubkey_hex()
    # Sync-protocol capabilities — peers pick pull categories by this list
    # (`segments`: the sealed analysis bundles).
    health_status["capabilities"] = SYNC_CAPABILITIES

    return health_status


@app.post("/dht/reannounce")
async def dht_reannounce() -> Dict[str, Any]:
    """Re-announce the node key and re-query the rare-artist tail. Paced —
    the tail sweep runs in the background, the response returns the queued
    count immediately."""
    if not _dht_service:
        return {"success": False, "message": "DHT not running"}

    await _dht_service.announce_node()
    artist_uuids = await asyncio.to_thread(_get_announce_tail_uuids)
    new_count = len(set(artist_uuids) - _dht_service._announced)
    asyncio.create_task(_dht_service.announce_artists(artist_uuids))
    return {
        "success": True,
        "total_announced": _dht_service.announced_count,
        "queued": new_count,
    }


def _config_identity() -> Dict[str, Any]:
    """What this node runs, for /config: `app_version` is the release the
    checkout is on, None off one (a support bundle carries it beside the
    commit — desktop/diag_bundle)."""
    identity = build_identity()
    return {"app_version": identity["release"][1:] if identity["release"] else None, **identity}


def _folders_paths() -> List[str]:
    import library_root
    return library_root.paths()


@app.get("/config")
async def get_config() -> Dict[str, Any]:
    """Get current configuration (excluding sensitive data)."""
    return {
        "app_name": settings.app_name,
        **_config_identity(),
        "music_folders": await asyncio.to_thread(_folders_paths),
        "embedding_model": settings.embedding_model,
        "embedding_dimension": settings.embedding_dimension,
        "audio_sample_duration": settings.audio_sample_duration,
        "embedding_batch_size": settings.embedding_batch_size,
        "default_search_limit": settings.default_search_limit,
        "min_similarity_threshold": settings.min_similarity_threshold,
        "hqplayer_enabled": settings.hqplayer_enabled,
        "hqplayer_host": settings.hqplayer_host,
        "hqplayer_port": settings.hqplayer_port,
        "lastfm_username": lastfm_auth.username() or "",
        "lastfm_authorized": lastfm_auth.held() is not None,
        "postgres_port": settings.postgres_port,
        "p2p_enabled": settings.p2p_enabled,
    }


@app.get("/stats")
def get_stats() -> Dict[str, Any]:
    """Get library statistics including enrichment coverage."""
    try:
        row = library_figures()
    except Exception as e:
        logger.error(f"Failed to get stats: {e}")
        raise HTTPException(status_code=500, detail="Failed to retrieve library stats")
    return {**row, **analysis_flags()}


def analysis_flags() -> Dict[str, bool]:
    """Not DB figures, but the Library screen owns the "Analyse library"
    button: with no ML runtime the run is a no-op, so the button must not
    exist. Every profile with it runs the sonic pass (lite included since
    2026-11-11); the instrument pass is the owner's switch."""
    import hardware_profile
    profile = hardware_profile.resolve()
    return {"analysis_available": profile.ml_available, "local_analysis": profile.local_analysis}


def library_figures() -> Dict[str, Any]:
    """The library's counts and its enrichment coverage, from the database.
    Settings › Library reads them as counted at the library's word
    (routers.settings, library_counts), never per wake."""
    from sqlalchemy import text
    from database import get_db_context
    from sql_queries import LASTFM_TOP_SET

    defaults = {
        "total_artists": 0, "total_albums": 0, "total_tracks": 0,
        "total_media_files": 0, "tracks_with_embeddings": 0,
        "tracks_with_lyrics": 0, "total_duration_seconds": 0,
        "total_file_size_bytes": 0, "unique_genres": 0,
        # Enrichment coverage
        "tracks_with_features": 0, "tracks_with_instruments": 0, "analysable_tracks": 0,
        "tracks_to_analyse_again": 0, "tracks_read_older": 0,
        "present_tracks": 0,
        "library_artists": 0, "artists_with_lastfm": 0,
        "library_albums": 0,
        "not_analysed": {},
    }
    with get_db_context() as db:
        result = db.execute(text("SELECT * FROM library_stats")).fetchone()

        if result:
            row = dict(result._mapping)
            dur = row.get("total_duration_seconds")
            row["total_duration_seconds"] = float(dur) if dur else 0
        else:
            row = {}

        # Enrichment coverage stats
        import provenance
        embedding = provenance.pending_sql("embeddings", "e", "easrc")
        features = provenance.pending_sql("audio_features", "af", "fasrc")
        instruments = provenance.pending_sql("track_instruments", "ti", "iasrc")
        enrichment_sql = f"""
        -- The audio coverage population: owned tracks the audio passes
        -- will ever analyse, one row each — its analysis-source file
        -- (uq_media_files_analysis_source), driven from media_files: the
        -- phantom layer makes tracks millions of rows. Material under one
        -- grid window is not analysed at all (provenance.
        -- MIN_MATERIAL_SECONDS, the queues' own floor), so against
        -- total_tracks a 2.7 s jingle read as "1 track left" forever, with
        -- the guidance trail lit for it. Numerators come from the SAME set
        -- (this overrides the view's tracks_with_embeddings): twenty
        -- sub-floor files analysed before the floor existed would
        -- otherwise push the ratio past 100 %. A file that is away, alone or
        -- with its copy, is not read either, nor one that cannot be (the
        -- queues skip both: provenance.analysable_file_sql, their own
        -- fragment), so its track leaves both sides until it is back or can
        -- be read; the row "Files not analysed" counts it (not_analysed).
        WITH analysable AS (
            SELECT mf.id, mf.track_id, mf.duration_seconds, mf.is_lossless
              FROM media_files mf
              JOIN album_variants av ON av.id = mf.album_variant_id
             WHERE {provenance.analysable_file_sql()}
        ),
        -- Analysed is not pending by the passes' own rule (provenance.
        -- pending_sql, the queues' predicate): a record of other material
        -- than the file's — the library moved and the file did not
        -- relink, an imported record the owner's policy re-derives — is
        -- the pass's work, not done (B-281: the rows said 100 % while the
        -- sonic pass worked on 884 tracks). `again`, the line under the
        -- rows ("… their analysis came from a different file of the same
        -- track"): a sonic record of another copy the pass will make anew
        -- where the node analyses (local_analysis), which only another
        -- node can replace where it does not — not a legacy record linked
        -- to no source, nor a first-hand portrait without its segments
        -- (pending, but of this copy).
        -- `older`: features by an older method, made here from this file or
        -- received and of its material, which the owner may have read again
        -- from it (reread.py); by the method alone no pass's work.
        -- MATERIALIZED: each kind's rule evaluated once a row — inlined,
        -- `again` would evaluate two of them a second time.
        pending AS MATERIALIZED (
            SELECT mf.id,
                   e.analysis_source_id IS NOT NULL
                       AND (easrc.imported
                            OR EXISTS (SELECT 1 FROM embedding_segments g
                                        WHERE g.embedding_id = e.id)) AS of_a_copy_e,
                   af.analysis_source_id IS NOT NULL AS of_a_copy_f,
                   {embedding} AS embedding, {features} AS features,
                   {instruments} AS instruments,
                   {provenance.older_features_sql("af", "fasrc")} AS older
              FROM analysable mf
              LEFT JOIN embeddings e ON e.track_id = mf.track_id
              LEFT JOIN analysis_sources easrc ON easrc.id = e.analysis_source_id
              LEFT JOIN audio_features af ON af.track_id = mf.track_id
              LEFT JOIN analysis_sources fasrc ON fasrc.id = af.analysis_source_id
              LEFT JOIN track_instruments ti ON ti.track_id = mf.track_id
              LEFT JOIN analysis_sources iasrc ON iasrc.id = ti.analysis_source_id
        ),
        coverage AS (
            SELECT bool_or(embedding) AS embedding, bool_or(features) AS features,
                   bool_or(instruments) AS instruments,
                   bool_or((of_a_copy_e AND embedding) OR (of_a_copy_f AND features)) AS again,
                   bool_or(older) AS older
              FROM pending
             GROUP BY id
        ),
        -- The Lyrics row's population: owned tracks with a copy that is
        -- here — on this disk or at the HQPlayer, the lookup needs no
        -- bytes. Against total_tracks an album that was away stayed in
        -- the denominator ("7 / 2 186" beside analysis rows of 93); the
        -- numerator comes from the same set (this overrides the view's
        -- tracks_with_lyrics).
        present AS (
            SELECT t.id FROM tracks t
             WHERE EXISTS (SELECT 1 FROM media_files f
                            JOIN album_variants av ON av.id = f.album_variant_id
                            WHERE f.track_id = t.id AND av.absent_since IS NULL AND f.absent_since IS NULL)
                OR EXISTS (SELECT 1 FROM hqp_library_files f
                            JOIN album_variants av ON av.id = f.album_variant_id
                            WHERE f.track_id = t.id AND av.absent_since IS NULL)
        ),
        -- The artists the background asks Last.fm about ahead
        -- (LASTFM-LAZY-1): every other artist is asked when shown, so a
        -- figure over them would never fill. Numerator and denominator
        -- must name the SAME population or the ratio is meaningless.
        top AS ({LASTFM_TOP_SET})
        SELECT
            (SELECT COUNT(*) FROM present) as present_tracks,
            (SELECT COUNT(*) FROM present p
              WHERE EXISTS (SELECT 1 FROM track_lyrics tl WHERE tl.track_id = p.id)
            ) as tracks_with_lyrics,
            (SELECT COUNT(*) FROM coverage) as analysable_tracks,
            (SELECT COUNT(*) FILTER (WHERE NOT embedding) FROM coverage) as tracks_with_embeddings,
            (SELECT COUNT(*) FILTER (WHERE NOT features) FROM coverage) as tracks_with_features,
            (SELECT COUNT(*) FILTER (WHERE NOT instruments) FROM coverage) as tracks_with_instruments,
            (SELECT COUNT(*) FILTER (WHERE again) FROM coverage) as tracks_to_analyse_again,
            (SELECT COUNT(*) FILTER (WHERE older) FROM coverage) as tracks_read_older,
            (SELECT COUNT(*) FROM top) as library_artists,
            (SELECT COUNT(*) FROM top
              WHERE EXISTS (SELECT 1 FROM artist_bios ab
                             WHERE ab.artist_id = top.artist_id AND ab.source = 'lastfm')
            ) as artists_with_lastfm,
            (SELECT COUNT(DISTINCT av.album_id) FROM album_variants av
             JOIN owned_files mf ON mf.album_variant_id = av.id
            ) as library_albums
        """
        enr = db.execute(text(enrichment_sql),
                         {"min_seconds": provenance.MIN_MATERIAL_SECONDS,
                          "reanalyze": provenance.reanalyze_imported()}).fetchone()
        if enr:
            row.update(dict(enr._mapping))
    import not_analysed
    return {**defaults, **row, "not_analysed": not_analysed.counts()}


# -- Scan background task -------------------------------------------------------
import threading

_scan_state: Dict[str, Any] = {
    "running": False,
    "cancel_requested": False,
    "progress": "",
    "stats": None,        # live stats dict (processed/added/skipped/errors)
    "result": None,       # final result when done
    # What a Rescan would remove, waiting for the owner's answer: rows the
    # owner sees go only at an explicit yes (CLAUDE.md). Published with the
    # worker's end under _scan_lock; a new scan's walk replaces it.
    "prune_plan": None,
}
_scan_lock = threading.Lock()


def _new_prune_plan(file_ids: List[int], stats: Dict[str, Any], kind: str,
                    folder: Optional[Dict[str, Any]] = None, elsewhere: bool = False) -> Dict[str, Any]:
    """A question about removals: `kind` "rescan" (a Rescan's missing files and
    copies found again elsewhere), "away" (the owner's removal of the copies
    and files that are away; `files_away`, those whose copy is here) or
    "folder" (the owner's "Forget this disk and its albums"). Its place:
    `folder`, the row of the folder it is about (a folder's Forget, removal of
    what is away, or Rescan), or `elsewhere`, the copies under no folder;
    neither, the library's — the question names it. Each plan names the
    folders its files lie in: a yes waits while none of them answers (a
    folder's removal waits for nothing — its disk out is the point)."""
    import library_root
    from scanner import prune_counts
    known = library_root.paths()
    rows = [r for part in id_batches(file_ids)
            for r in db_query("SELECT DISTINCT file_path FROM media_files WHERE id = ANY(%s)", (part,))]
    folders = sorted({f for f in (library_root.folder_of(r["file_path"], known) for r in rows) if f})
    counts = prune_counts(stats)
    if kind == "away":
        counts["files_away"] = stats["files_away"]
    return {"id": secrets.token_hex(8), "kind": kind, "file_ids": file_ids,
            "uncut_ids": stats.pop("uncut_ids", []),
            "counts": counts, "folders": folders, "folder": folder, "elsewhere": elsewhere,
            "name": library_root.folder_name(folder) if folder else None}


def _plan_said(plan: Dict[str, Any]) -> str:
    """A plan in a progress line: the missing files, the old copies and the
    images their sheet cuts no more, named apart as the question names them."""
    if plan["kind"] == "folder":
        return f"the {len(plan['file_ids'])} file(s) of {plan['name'] or 'the albums elsewhere'}"
    c = plan["counts"]
    parts = ([f"{c['files']} missing file(s)"] if c["files"] else []) + \
            ([f"{c['copies']} old album cop(ies)"] if c["copies"] else []) + \
            ([f"the tracks of {c['uncut']} audio file(s) whose cue sheet names none"] if c["uncut"] else [])
    return " and ".join(parts) or f"{len(plan['file_ids'])} file(s)"


def _prune_plan_counts(plan: Dict[str, Any]) -> Dict[str, Any]:
    """What the Library screen asks about: the plan without its file ids —
    for a plan of one place, the folder by its name, or Elsewhere, and for a
    folder's Forget whether it answers (the question's words differ)."""
    from scanner import gone_prefixes
    gone = gone_prefixes()
    # a yes waits while no folder its files lie in answers (the route refuses it)
    said = {"id": plan["id"], "kind": plan["kind"], **plan["counts"],
            "waits": plan["kind"] != "folder" and bool(plan["folders"])
            and all(f.rstrip("/") + "/" in gone for f in plan["folders"])}
    folder = plan["folder"]
    if plan["kind"] == "folder" or folder is not None or plan["elsewhere"]:
        said.update(name=plan["name"], elsewhere=plan["elsewhere"],
                    disk=folder is not None and _on_a_disk(folder["path"]))
    if plan["kind"] == "folder":
        said["connected"] = folder is not None and folder["path"].rstrip("/") + "/" not in gone
    return said


def _on_a_disk(path: str) -> bool:
    """A folder in the disks' folder (a disk's, by its UUID), not a folder
    of the machine's own."""
    import library_root
    return any(library_root._disks_folder(root) and path.startswith(root.rstrip("/") + "/")
               for root in library_root.roots())


# The one scan queue (LIBRARY-WATCH-DESIGN §4). Every scan — "Scan for new",
# Rescan, the launcher's folder picker, the CLI, the folder watcher and the
# start's walk — is a request merged into `_scan_pending`: the folders to
# walk (stored paths, as media_files spells them, each inside a folder of the
# library — LIBRARY-FOLDERS-1; "" is every folder) with whether each is
# walked whole, a Rescan's prune, a read of every file again, and whether a
# person (or the start) asked. One worker takes the whole request at a
# round's start and scans until nothing is pending: a change during a scan
# lands in the next round, so nothing is lost and nothing waits on a clock;
# the canon after imports runs once the queue is drained. A request while a
# job runs is queued, never refused.
_scan_pending: Optional[Dict[str, Any]] = None
# A burst's canon not run because HQPlayer began playing here: the next worker
# runs it first (_scan_loop, resume_scans)
_scan_canon_owed: Optional[Dict[str, Any]] = None
# The job holding the queue (`running`): a scan's worker or a removal's. A job
# says its end (_announce_done) after it clears `running`, so what must outlast
# the job itself joins this thread
_scan_thread: Optional[threading.Thread] = None


# Past this many folders a request is the whole library: a walk of it costs
# about what that many folder scans do, and the request stays small.
SCOPE_BOUND = 1000


def _merge_scopes(into: Dict[str, bool], scopes: Dict[str, bool]) -> None:
    """Merge folder scopes into a request: a folder walked whole absorbs
    every scope under it; one already under such a folder adds nothing.
    `""` is every folder; any other key is a stored path, read by the
    folders' one rule (a drive's root keeps its slash)."""
    import library_root
    for rel, recursive in scopes.items():
        rel = library_root._norm(rel) if rel else ""
        if any(rec and (r == "" or (rel and library_root._under(rel, r))) for r, rec in into.items()):
            continue
        if recursive:
            for r in [r for r in into if rel == "" or library_root._under(r, rel)]:
                del into[r]
            into[rel] = True
        else:
            into.setdefault(rel, False)
    if len(into) > SCOPE_BOUND:
        into.clear()
        into[""] = True


def request_scan(scopes: Optional[Dict[str, bool]] = None, *, prune: bool = False,
                 reread: bool = False, explicit: bool = True, by_person: bool = False) -> bool:
    """Queue a scan. `scopes` maps folders (stored paths) to whether each is
    walked whole; None is every folder of the library. `explicit` is a
    person's or the start's: the canon then takes albums still arriving that
    are not asked yet as they stand (canon.content._ask_the_arriving). `by_person`: a person asked for it now
    (Scan, a folder added) — it runs while HQPlayer plays here, where the
    watcher's and the start's wait for the stop (LISTEN-YIELD-1 Q6).
    Returns True when it waits behind a running job, which takes it when
    done."""
    global _scan_pending, _scan_thread
    with _scan_lock:
        p = _scan_pending or {"scopes": {}, "prune": False, "reread": False, "explicit": False,
                              "by_person": False, "removal": None}
        _merge_scopes(p["scopes"], scopes if scopes is not None else {"": True})
        p["prune"] = p["prune"] or prune
        if p["prune"] and len(p["scopes"]) > 1:
            # a prune judges the tree its walk covered: one folder whole, or all
            p["scopes"] = {"": True}
        p["reread"] = p["reread"] or reread
        p["explicit"] = p["explicit"] or explicit
        p["by_person"] = p["by_person"] or by_person
        _scan_pending = p
        if _scan_state["running"]:
            return True
        if _waits_for_music():
            # Queued for the music's stop (resume_scans), no worker started:
            # what the last job left on the screen — a removal's outcome, a
            # Rescan's plan — stays until a round runs (LISTEN-YIELD-1)
            _scan_state["progress"] = _listening_wait()
            return True
        _scan_state.update(running=True, cancel_requested=False,
                           progress="Starting scan...", stats=None, result=None)
        _scan_thread = threading.Thread(target=_scan_loop, daemon=True, name="scan-queue")
        _scan_thread.start()
    return False


def _waits_for_music() -> bool:
    """Under _scan_lock: what waits in the queue is not a person's and
    HQPlayer plays here — the worker would take nothing (LISTEN-YIELD-1)."""
    from desktop.p2p import load_meter
    return (load_meter.listening.active
            and not (_scan_pending is not None and _scan_pending["by_person"]))


def _listening_wait() -> str:
    from desktop.p2p import load_meter
    return load_meter.LISTENING_WAIT


def resume_scans() -> None:
    """A job that held the scan queue ended (a removal, a benchmark), or
    HQPlayer here stopped playing: what waited in it runs now."""
    global _scan_thread
    with _scan_lock:
        if ((_scan_pending is None and _scan_canon_owed is None) or _scan_state["running"]
                or _waits_for_music()):
            return
        _scan_state.update(running=True, cancel_requested=False,
                           progress="Starting scan...", stats=None, result=None)
        _scan_thread = threading.Thread(target=_scan_loop, daemon=True, name="scan-queue")
        _scan_thread.start()


def _scan_loop() -> None:
    """The scan queue's worker: a round per pending request until none is
    left, the canon after the last round of a burst. The worker leaves only
    under _scan_lock, in the same step that clears `running`: a request made
    while it decides is either taken or starts a worker of its own."""
    global _scan_pending, _scan_canon_owed
    from datetime import datetime, timezone
    from desktop.p2p import load_meter
    from playback import hqp_benchmark
    from routers.settings import notify_library_subscribers
    state = _scan_state
    burst_started = datetime.now(timezone.utc)  # AI-canon `since`: only this burst's new files
    imported = take_arriving = by_person = False
    import left_out
    unsaid = True               # what the watcher's rounds left out, this worker's or the last one's
    owed = _scan_canon_owed
    if owed is not None:
        # The canon of a burst that ended while HQPlayer played: owed to it
        burst_started, take_arriving, imported = owed["burst_started"], owed["take_arriving"], True
    try:
        while True:
            with _scan_lock:
                _scan_canon_owed = None
                req = _scan_pending
                # The watcher's and the start's rounds, and the canon after
                # them, wait while HQPlayer plays here; a person's scan runs,
                # and a round under way runs to its end (LISTEN-YIELD-1). The
                # worker leaves rather than waits — nothing it holds keeps a
                # person's Cancel, Away or Forget waiting — and the music's
                # stop starts it again (resume_scans, under this lock)
                listening = (load_meter.listening.active and not by_person
                             and not (req is not None and req["by_person"]))
                if req is not None and hqp_benchmark.measures_here():
                    req = None          # waits for the benchmark's end (resume_scans)
                elif req is not None and listening:
                    req = None
                elif req is not None:
                    _scan_pending = None
                # The burst is over: what its rounds left out is said once
                # (left_out.Landed), then the canon — asked again under this
                # lock, for what came in meanwhile
                saying = unsaid and req is None and _scan_pending is None
                if req is None and not saying and (not imported or listening):
                    # A person's Cancel ends the burst: its canon is not owed
                    owes = imported and not state["cancel_requested"]
                    if owes:
                        _scan_canon_owed = {"burst_started": burst_started,
                                            "take_arriving": take_arriving}
                    if listening and (_scan_pending is not None or owes):
                        state["progress"] = load_meter.LISTENING_WAIT
                    state["running"] = False
                    break
            if saying:
                left_out.landed.say()
                unsaid = False
                continue
            if req is None:
                if not state["cancel_requested"]:
                    from canon import post_import
                    # The canon's lines are its progress; the burst ends on
                    # what its last round found, or the screen keeps
                    # "Canonicalizing…" with nothing running
                    outcome = state["progress"]
                    post_import.run(state, state["result"] or {}, burst_started,
                                    take_arriving=take_arriving)
                    state["progress"] = outcome
                imported = take_arriving = by_person = False
                continue
            state["cancel_requested"] = False
            by_person = by_person or req["by_person"]
            result = _scan_round(req, burst_started)
            unsaid = True
            # The canon follows a round that changed the catalogue, and every
            # round a person (or the start) asked for, as a scan always ran it:
            # its relink looks at the state, not at this round's files. A
            # Rescan ran it itself, before its plan.
            if result is not None and not req["prune"] and (
                    result.get("added") or result.get("reread") or result.get("moved")
                    or (req["explicit"] and result.get("processed"))):
                imported = True
            if result is not None:
                take_arriving = take_arriving or req["explicit"]
    except Exception as e:
        logger.error(f"Scan worker failed: {e}", exc_info=True)
        state["progress"] = f"Scan failed: {str(e)[:200]}"
        state["result"] = {"error": str(e)}
        with _scan_lock:
            state["running"] = False
        resume_scans()          # what came in during the failed round
    finally:
        import library_counts
        library_counts.moved()      # the import's last files: the wake reads them
        notify_library_subscribers()
        _announce_done()


def _announce_done() -> None:
    """The scan queue's job ended: what waits for it in another process
    (cli.py scan) hears it."""
    from db_pool import db_execute
    db_execute("NOTIFY sautium_scan_done")


def _folder_said(path: str) -> str:
    """A folder of the library in a progress line: its name as the folder
    list says it (a disk's label, never its UUID)."""
    import library_root
    row = next((f for f in library_root.given() if f["path"] == path), {"path": path})
    return library_root.folder_name(row)


def _scan_round(req: Dict[str, Any], since) -> Optional[Dict[str, Any]]:
    """One round of the scan queue: the request's folders walked, read and
    imported; a Rescan ends with a plan of what it would remove, never with
    the removal — that waits for the owner's yes (/scan/prune). Returns the
    round's result, None when it was refused."""
    state = _scan_state
    plan = None
    replaces_plan = req["prune"]
    from scanner import (LibraryScanner, LibraryUnreachable, folder_refused, refuse_if_unreachable,
                         set_aside_missing)
    from routers.settings import notify_library_subscribers

    def progress_cb(msg: str, stats: dict):
        state["progress"] = msg
        state["stats"] = dict(stats)
        # A Library wake to every page's stream.
        # Throttled to scanner's existing checkpoint cadence (≈ one
        # callback per 100-256 files / phase transition), not the
        # per-row state["progress"] write.
        notify_library_subscribers()

    def cancel_check() -> bool:
        return state["cancel_requested"]

    scopes = req["scopes"]
    whole = scopes == {"": True}
    try:
        import library_watch
        scanner = LibraryScanner()
        result = scanner.scan_and_import(
            skip_existing=not req["reread"],
            scopes=None if whole else sorted(scopes.items()),
            leave=library_watch.being_written(),
            watched=not req["explicit"],
            progress_cb=progress_cb, cancel_check=cancel_check,
        )

        # The files it met and did not add, kept with the reason (left_out):
        # a round cut short says and forgets none
        import left_out
        if state["cancel_requested"]:
            from database import get_db_context
            with get_db_context() as db:
                left_out.taken(db)
                db.commit()
        else:
            result["left_out"] = scanner.keep_left_out(says=req["explicit"])
        left_note = left_out.said(result.get("left_out") or {})
        left_note = f" — {left_note}" if left_note else ""

        # Paths the walk could not read are named in the log; the outcome says
        # how many, and a prune keeps what lies under them.
        unread_note = (f" — {result['unread']} folder(s) could not be read"
                       if result["unread"] else "")
        # The folders of the scope that did not answer: not walked, their
        # albums not connected — never missing (LIBRARY-FOLDERS-1 §3.4)
        out_note = "".join(f" — {_folder_said(path)} was not scanned: "
                           + (f"the system does not let Sautium read it ({refused})"
                              if (refused := folder_refused(path)) else "it is not connected")
                           for path in scanner.last_out)
        if state["cancel_requested"]:
            state["progress"] = "Scan cancelled"
        elif not result["processed"] and whole:
            # An empty walk scanned nothing: no prune and no "Last scan" stamp,
            # which the Library screen would show as a scan that happened. Over
            # a catalog that knows files it is the folders gone mid-run,
            # refused like ones gone before the walk.
            refuse_if_unreachable()
            state["progress"] = "No audio files found" + left_note + unread_note + out_note
            with transaction() as cur:
                _scan_reached(cur, scanner, result)
        else:
            if req["prune"] and not state["cancel_requested"]:
                # The canon first: the plan counts what only the missing files
                # hold, after the canon merged and re-keyed what it does
                from canon import post_import
                post_import.run(state, result, since, take_arriving=True)
            if req["prune"] and not state["cancel_requested"]:
                state["progress"] = "Looking for missing files..."
                try:
                    from scanner import plan_prune
                    prune_stats = plan_prune(
                        progress_cb=lambda msg: state.update(progress=msg),
                        scopes=scanner.last_scopes,
                        cancel_check=lambda: state["cancel_requested"],
                        disk_paths=scanner.last_disk_paths,
                        unread=scanner.last_unread,
                        uncut=scanner.last_uncut,
                        began=scanner.last_began,
                    )
                    file_ids = prune_stats.pop("file_ids")
                    result["prune"] = prune_stats
                    if file_ids and not state["cancel_requested"]:
                        plan = _new_prune_plan(file_ids, prune_stats, "rescan", _walked_alone(scopes))
                        result["prune_plan"] = _prune_plan_counts(plan)
                    logger.info(f"Prune plan: {prune_stats}")
                except Exception as e:
                    logger.error(f"Prune plan failed: {e}")
                    result["prune_error"] = str(e)
            elif not state["cancel_requested"] and scanner.last_disk_paths is not None:
                # A copy none of whose files this walk found is away, as at a
                # Rescan, and so is a file of a copy that has others — nothing
                # removed, nothing asked (CLAUDE.md, the away row); the walk
                # judges only the folders it walked.
                result["away"], result["files_away"] = set_aside_missing(
                    scanner.last_scopes, scanner.last_disk_paths,
                    scanner.last_unread, scanner.last_gone, scanner.last_began,
                    lambda msg: state.update(progress=msg), cancel_check)

            kept = (result.get("prune") or {}).get("kept_unread")
            away = (result.get("prune") or {}).get("away") or result.get("away")
            files_away = result.get("files_away")       # a Rescan asks about its own
            state["progress"] = ("Scan complete" + left_note + unread_note + out_note
                                 + (f"; the prune keeps {kept} file(s) there" if kept else "")
                                 + (f" — {away} album cop(ies) set aside as away, their files "
                                    "not found" if away else "")
                                 + (f" — {files_away} file{' was' if files_away == 1 else 's were'} not found: "
                                    "see Away" if files_away else "")
                                 + (f" — {_plan_said(plan)} wait for your answer"
                                    if plan else ""))
            # Persist the completion timestamp so the Library screen's
            # "Last scan" row reflects reality across backend restarts.
            from datetime import datetime, timezone
            import json as _json
            from db_pool import db_execute
            with transaction() as cur:
                cur.execute(
                    """
                    INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
                    ON CONFLICT (key) DO UPDATE
                        SET value = EXCLUDED.value,
                            updated_at = CURRENT_TIMESTAMP
                    """,
                    ("library.last_scan_at",
                     _json.dumps(datetime.now(timezone.utc).isoformat())),
                )
                _scan_reached(cur, scanner, result)

            # New files are new gaps. Kick the launcher's P2P sync now (it
            # LISTENs on this channel) instead of leaving them to the next
            # interval — peers fill for free what enrichment would otherwise
            # fetch from Last.fm. A Docker node has no listener: harmless.
            if result.get("added"):
                db_execute("NOTIFY sautium_sync_request")
        state["result"] = result
        return result
    except LibraryUnreachable as e:
        logger.warning(f"Scan refused: {e}")
        state["progress"] = f"Scan failed: {e}"
        state["result"] = {"error": str(e)}
        return None
    finally:
        if req["removal"] and state["result"] is not None:      # not one that failed: _scan_loop's words
            said, outcome = req["removal"]
            state["progress"] = f"{said.rstrip('.')}. {state['progress']}"
            state["result"] = {**outcome, **state["result"]}
            if "prune" in outcome:      # a Rescan's own figures beside the removal's: the page says its refusal
                state["result"]["prune"] = {**outcome["prune"], **state["result"]["prune"]}
        if replaces_plan:
            with _scan_lock:
                state["prune_plan"] = plan
        notify_library_subscribers()


def _scan_reached(cur, scanner, result: Dict[str, Any]) -> None:
    """A round that walked a folder of the library, in the transaction of
    its outcome (the Library's "Last scan", or a walk that found nothing):
    the node's first is its first scan, for support (diag_events.reached) —
    with whether its walk found an audio file, never how many."""
    from desktop.p2p import diag_events
    if scanner.last_scopes:
        diag_events.reached(cur.connection, "scan_done", {"found_audio": result["processed"] > 0})


def _walked_alone(scopes: Dict[str, bool]) -> Optional[Dict[str, Any]]:
    """The folder of the library a round walked alone and whole — a folder's
    Rescan, its plan named after it; None for every folder, a folder inside
    one (the CLI's scope) or a request merged with another (request_scan
    widens a prune of several scopes to the library)."""
    import library_root
    if len(scopes) != 1:
        return None
    (path, whole), = scopes.items()
    if not path or not whole:
        return None
    return next((f for f in library_root.given() if library_root._key(f["path"]) == library_root._key(path)), None)


def _prune_worker(plan: Dict[str, Any]) -> None:
    """The owner's yes to a Rescan's plan: its files that are still missing
    go, with what only they held — or, when that would now take more than
    the question named, nothing goes and the new plan is asked."""
    from routers.settings import notify_library_subscribers
    state = _scan_state
    again = None

    def progress(msg):
        state["progress"] = msg
        notify_library_subscribers()

    folder = plan["folder"] if plan["kind"] == "folder" else None
    try:
        import library_watch
        from scanner import REMOVAL_UNREACHABLE, drop_look, prune_missing_files, remove_folder
        if plan["kind"] == "folder":
            # The folder leaves the process first: no watcher event re-reads
            # it while its rows go
            if folder is not None:
                library_watch.forget(folder["path"])
            stats = remove_folder(folder, plan["counts"], progress_cb=progress,
                                  cancel_check=lambda: state["cancel_requested"])
            if folder is not None:
                if stats.get("grew"):
                    library_watch.add(folder["path"])
                else:
                    drop_look(folder["path"])
                    import library_root
                    library_root.offer_again()      # its disk, still plugged in, is offered again
        else:
            stats = prune_missing_files(
                plan["file_ids"], plan["counts"], plan["uncut_ids"], progress_cb=progress,
                cancel_check=lambda: state["cancel_requested"],
                # queued behind this job, which starts it at its end
                read_again=lambda folders: request_scan(dict.fromkeys(folders, False), by_person=True),
            )
        # The result names the plan it answers: the page that said yes says
        # a refusal (`prune.refused`) once
        if stats.get("refused"):
            state["result"] = {"prune": stats, "plan_id": plan["id"]}
            state["progress"] = ("Nothing removed: no folder of these files is connected. "
                                 "Reconnect it, then Rescan"
                                 if stats["refused"] == REMOVAL_UNREACHABLE else stats["refused"])
        elif stats.pop("grew", False):
            again = _new_prune_plan(stats.pop("file_ids"), stats, plan["kind"], plan["folder"], plan["elsewhere"])
            state["result"] = {"prune": stats, "prune_plan": _prune_plan_counts(again),
                               "plan_id": plan["id"]}
            state["progress"] = ("The library changed since the question — "
                                 f"{_plan_said(again)} wait for your answer")
        else:
            state["result"] = {"prune": stats, "plan_id": plan["id"]}
            # no folder's name: it is no longer listed, so nothing would cut it
            # from a support bundle (diag_bundle._without_folder_names)
            state["progress"] = (f"Forgotten — {stats['pruned']} file(s) removed from the library"
                                 if plan["kind"] == "folder" else
                                 f"Removal complete — {stats['pruned']} file(s) removed")
        logger.info(f"Prune results: {stats}")
    except Exception as e:
        if folder is not None:
            import library_watch
            library_watch.add(folder["path"])
        logger.error(f"Prune failed: {e}", exc_info=True)
        state["progress"] = f"Removal failed: {str(e)[:200]}"
        state["result"] = {"prune_error": str(e), "plan_id": plan["id"]}
    finally:
        with _scan_lock:
            state["prune_plan"] = again
            state["running"] = False
            if _scan_pending is not None and not (again and _scan_pending["prune"]):
                # A round waits — the one this removal asked for, or the
                # watcher's — and takes the screen in a moment: its outcome
                # holds this one, or nobody reads what was removed. Not a
                # question asked again, before a Rescan: it asks its own
                _scan_pending["removal"] = (state["progress"], state["result"])
        notify_library_subscribers()
        _announce_done()
        resume_scans()


async def _refuse_if_unreachable(folders: Optional[List[str]] = None,
                                 words: Optional[Callable[[str], str]] = None) -> None:
    """A route's refusal of what would read the library's folders while none
    of them (of `folders`, every folder by default) answers — a scan, a
    removal: 409 with the scan's own sentence, or the caller's `words` for
    the system's refusal ("" where the folder is not connected)."""
    from scanner import LibraryUnreachable, refuse_if_unreachable
    try:
        # off the event loop: a scandir of a dead network mount can stall
        await asyncio.to_thread(refuse_if_unreachable, folders)
    except LibraryUnreachable as e:
        raise HTTPException(status_code=409, detail=words(e.refused) if words else str(e))


@app.post("/scan/start")
async def scan_start(
    skip_existing: bool = True,
    scope: Optional[str] = None,
    prune: bool = False,
) -> Dict[str, Any]:
    """Queue a scan (request_scan): started at once, or after the job that
    runs. `scope`: a folder inside one of the library's (its path as this
    node stores or reads it); none, every folder. Its progress is pushed on
    the page's stream as a Library wake; /scan/status reads it."""
    import library_root
    from playback import hqp_benchmark
    from scanner import scope_admitted
    if hqp_benchmark.measures_here():
        raise HTTPException(status_code=409, detail=hqp_benchmark.HERE_BUSY)
    scope = library_root.stored(scope) if scope else ""
    folder = await asyncio.to_thread(scope_admitted, scope) if scope else None
    if scope and folder is None:
        raise HTTPException(status_code=400, detail="That folder is not inside a folder of the library")
    await _refuse_if_unreachable([folder] if folder else None)
    queued = request_scan({scope: True}, prune=prune, reread=not skip_existing, by_person=True)
    return {"success": True, "queued": queued,
            "message": "Scan queued" if queued else "Scan started"}


def _away_scope(folder: Optional[Dict[str, Any]], elsewhere: bool) -> Tuple[Optional[List[str]], bool]:
    """What a removal of what is away covers, as scanner's (folders,
    elsewhere): a folder's own, those under no folder, or — neither named —
    every one (the Away row)."""
    if folder is not None:
        return [folder["path"]], False
    return ([], True) if elsewhere else (None, True)


def _away_worker(folder: Optional[Dict[str, Any]], elsewhere: bool) -> None:
    """The owner asked to remove the copies and files that are away — a
    folder's, those under no folder, or all: plan it, and ask."""
    from routers.settings import notify_library_subscribers
    state = _scan_state
    plan = None
    try:
        from scanner import plan_away_removal
        stats = plan_away_removal(*_away_scope(folder, elsewhere))
        file_ids = stats.pop("file_ids")
        state["result"] = {"prune": stats}
        if file_ids:
            plan = _new_prune_plan(file_ids, stats, "away", folder, elsewhere)
            state["result"]["prune_plan"] = _prune_plan_counts(plan)
            state["progress"] = "What is away waits for your answer"
        else:
            state["progress"] = "Nothing is away"
    except Exception as e:
        logger.error(f"Planning the removal of what is away failed: {e}", exc_info=True)
        state["progress"] = f"Removal failed: {str(e)[:200]}"
        state["result"] = {"prune_error": str(e)}
    finally:
        with _scan_lock:
            state["prune_plan"] = plan
            state["running"] = False
        notify_library_subscribers()
        _announce_done()
        resume_scans()


async def _library_folder(folder_id: int) -> Dict[str, Any]:
    """The folder of the library a route names by its id (a folder's row:
    Forget, Remove the albums away, Rescan) — 404 when it is not one."""
    import library_root
    folder = next((f for f in await asyncio.to_thread(library_root.given) if f["id"] == folder_id), None)
    if folder is None:
        raise HTTPException(status_code=404, detail="No such folder in the library")
    return folder


@app.post("/scan/away")
async def scan_away(folder_id: Optional[int] = None, elsewhere: bool = False) -> Dict[str, Any]:
    """Remove the copies and files that are away — every one (the Library's
    "Away" row), a folder's (`folder_id`: its row) or those under no folder
    (`elsewhere`): the plan, then the same question and answer as a
    Rescan's (/scan/prune)."""
    global _scan_thread
    from playback import hqp_benchmark
    from routers.settings import notify_library_subscribers
    if hqp_benchmark.measures_here():
        raise HTTPException(status_code=409, detail=hqp_benchmark.HERE_BUSY)
    folder = await _library_folder(folder_id) if folder_id is not None else None
    elsewhere = elsewhere and folder is None
    from scanner import away_places, removal_words
    held = await asyncio.to_thread(away_places, *_away_scope(folder, elsewhere))
    # refused only while every place holding something away is a folder that
    # is out (F23); what lies under no folder waits for none
    if None not in held:
        await _refuse_if_unreachable(held, removal_words)
    with _scan_lock:
        if _scan_state["running"]:
            raise HTTPException(status_code=409, detail="Scan already running")
        if _scan_state["prune_plan"] is not None:
            raise HTTPException(status_code=409, detail=(
                "A question about removals is waiting for its answer — answer it first."))
        _scan_state.update(running=True, cancel_requested=False, stats=None, result=None,
                           prune_plan=None, progress="Looking at what is away...")
    _scan_thread = threading.Thread(target=_away_worker, args=(folder, elsewhere), daemon=True)
    _scan_thread.start()
    notify_library_subscribers()
    return {"success": True}


def _forget_worker(folder: Optional[Dict[str, Any]]) -> None:
    """The owner asked to forget a folder (None: the copies under no
    folder): plan what it alone holds, and ask."""
    from routers.settings import notify_library_subscribers
    import library_root
    state = _scan_state
    plan = None
    try:
        from scanner import plan_folder_removal
        stats = plan_folder_removal(folder["path"] if folder else None)
        file_ids = stats.pop("file_ids")
        plan = _new_prune_plan(file_ids, stats, "folder", folder, elsewhere=folder is None)
        state["result"] = {"prune": stats, "prune_plan": _prune_plan_counts(plan)}
        state["progress"] = (f"Forget {library_root.folder_name(folder) if folder else 'the albums elsewhere'}"
                             " waits for your answer")
    except Exception as e:
        logger.error(f"Planning a folder's removal failed: {e}", exc_info=True)
        state["progress"] = f"Removal failed: {str(e)[:200]}"
        state["result"] = {"prune_error": str(e)}
    finally:
        with _scan_lock:
            state["prune_plan"] = plan
            state["running"] = False
        notify_library_subscribers()
        _announce_done()
        resume_scans()


async def scan_forget(folder_id: Optional[int]) -> Dict[str, Any]:
    """"Forget this disk (folder) and its albums" — `folder_id` None: the
    copies under no folder ("Elsewhere"). The plan, then the same question
    and answer as a Rescan's (/scan/prune); the folder's state asks nothing
    of it (a disk out is the point). A setup node's .env folder is no one's
    to forget here: it would be back at the next start."""
    global _scan_thread
    import library_root
    from playback import hqp_benchmark
    from routers.settings import notify_library_subscribers
    if hqp_benchmark.measures_here():
        raise HTTPException(status_code=409, detail=hqp_benchmark.HERE_BUSY)
    folder = None
    if folder_id is not None:
        folder = await _library_folder(folder_id)
        if library_root.env_folder() == folder["path"]:
            raise HTTPException(status_code=409, detail=(
                "This folder is named where this node was set up (MUSIC_LIBRARY_PATH in its .env)"))
    with _scan_lock:
        if _scan_state["running"]:
            raise HTTPException(status_code=409, detail="Scan already running")
        if _scan_state["prune_plan"] is not None:
            raise HTTPException(status_code=409, detail=(
                "A question about removals is waiting for its answer — answer it first."))
        _scan_state.update(running=True, cancel_requested=False, stats=None, result=None,
                           prune_plan=None, progress="Counting what would leave the library...")
    _scan_thread = threading.Thread(target=_forget_worker, args=(folder,), daemon=True)
    _scan_thread.start()
    notify_library_subscribers()
    return {"success": True}


@app.post("/scan/prune")
async def scan_prune(plan_id: str, remove: bool) -> Dict[str, Any]:
    """The owner's answer to a Rescan's plan (`prune_plan` in /scan/status):
    `remove=true` removes its files that are still missing, `false` keeps
    everything. A plan is answered once; a newer scan replaces it."""
    global _scan_thread
    from playback import hqp_benchmark
    if remove and hqp_benchmark.measures_here():
        raise HTTPException(status_code=409, detail=hqp_benchmark.HERE_BUSY)
    with _scan_lock:
        held = _scan_state["prune_plan"]
    if remove and held is not None and held["id"] == plan_id and held["kind"] != "folder":
        # before the plan is taken: it waits, still true once the disk is back
        from scanner import removal_words
        await _refuse_if_unreachable(held["folders"], removal_words)
    with _scan_lock:
        if remove and _scan_state["running"]:
            # the plan waits for the scan in flight; its yes is taken after
            raise HTTPException(status_code=409, detail=(
                "A scan is running — the question waits for it to end."))
        plan = _scan_state["prune_plan"]
        if plan is None or plan["id"] != plan_id:
            # 410: the question is gone for good — the page stops asking it
            raise HTTPException(status_code=410, detail=(
                "This Rescan has been answered already, or a newer scan replaced it."))
        _scan_state["prune_plan"] = None
        if remove:
            _scan_state.update(
                running=True, cancel_requested=False, stats=None, result=None,
                progress=f"Removing {_plan_said(plan)}...")
        else:
            _scan_state["progress"] = f"Kept — {_plan_said(plan)} stay in the library"
    if remove:
        _scan_thread = threading.Thread(target=_prune_worker, args=(plan,), daemon=True)
        _scan_thread.start()
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()
    return {"success": True, "removed": remove}


@app.post("/scan/cancel")
async def scan_cancel() -> Dict[str, Any]:
    """Request cancellation of a running scan."""
    if not _scan_state["running"]:
        return {"success": False, "message": "No scan running"}
    _scan_state["cancel_requested"] = True
    return {"success": True, "message": "Cancellation requested"}


@app.get("/scan/status")
async def scan_status() -> Dict[str, Any]:
    """Get current scan progress."""
    return {
        "running": _scan_state["running"],
        "progress": _scan_state["progress"],
        "stats": _scan_state["stats"],
        "result": _scan_state["result"],
        "prune_plan": (_prune_plan_counts(_scan_state["prune_plan"])
                       if _scan_state["prune_plan"] else None),
    }


@app.post("/normalize-artists")
def normalize_artists_endpoint(
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Run artist normalization — deterministic, offline (splits feat./vs. only)."""
    from canon.migrations import normalize_artists as do_normalize
    from database import get_db_context

    try:
        with get_db_context() as db:
            stats = do_normalize(db, pass1=True, dry_run=dry_run)
        return {"success": True, "statistics": stats}
    except Exception as e:
        logger.error(f"Normalization failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


_canon_trigger_lock = threading.Lock()
_canon_trigger_running = False
# What the runs to come must cover: a whole pass (a slice import, the
# endpoint) or the subjects MusicBrainz's answers woke. A trigger that lands
# during a run is taken by the next one — the run started before what it
# brought.
_canon_wanted = {"full": False, "owned": set(), "phantom": set(), "residue": set()}


def _wake_ai_canon(keys) -> None:
    """The artists whose candidates MusicBrainz has now answered for: a run
    of the AI canon over them, where the tier may run on its own."""
    from routers.settings import start_aicanon_job
    start_aicanon_job(artists=keys)


def _wake_shelves(artist_ids) -> None:
    """The artists whose discography's answers have come: a person's go on at
    once (his page waits for them), an imported history's in the scrobble
    canon, which asked before discovery does; the rest in the background DB
    steps."""
    import background_enrichment
    import discography
    from canon import scrobbles
    if set(artist_ids) - set(scrobbles.shelves_answered(artist_ids)) - set(discography.go_on(artist_ids)):
        background_enrichment.wake_db_steps("MusicBrainz answers")


def _register_mb_wakers() -> None:
    """What each kind of subject waiting on MusicBrainz's answers runs when
    its last answer arrives (mb_answers.on_ready)."""
    import background_enrichment
    import mb_answers
    from canon import scrobbles
    mb_answers.on_ready("owned_artist", lambda keys: _start_canon_trigger(owned=keys))
    mb_answers.on_ready("phantom", lambda keys: _start_canon_trigger(phantom=keys))
    mb_answers.on_ready("album_residue", lambda keys: _start_canon_trigger(residue=keys))
    mb_answers.on_ready("credit_head",
                        lambda _keys: background_enrichment.wake_db_steps("MusicBrainz answers"))
    mb_answers.on_ready("discography", _wake_shelves)
    mb_answers.on_ready("scrobble_name", lambda keys: scrobbles.wake(names=keys))
    mb_answers.on_ready("ai_canon", _wake_ai_canon)
    from canon import ai_album
    mb_answers.on_ready("ai_album", ai_album.wake)
    from credits import album_credits
    mb_answers.on_ready("album_credit", album_credits.due)
    from canon import on_algo_released
    from routers.settings import resume_deferred_aicanon
    on_algo_released("ai_canon", resume_deferred_aicanon)
    # What the algorithmic canon merged and renamed moves the screens' figures
    import library_counts
    on_algo_released("library_counts", library_counts.moved)
    mb_answers.on_ready("slice_check", _evaluate_slice_checks)
    mb_answers.on_unknown(_uncheck_slices)


_slice_checks_due: set = set()
# (kind, MBID) answered unknown: the kept slices about them, checked no more
# (slice_checks.uncheck_subject) before the next verdict runs.
_slice_unchecks: set = set()
_slice_checks_lock = threading.Lock()
_slice_checks_wake = threading.Event()
# A check that failed is tried again after these seconds, doubling to the cap.
_SLICE_CHECK_RETRY_S = 30
_SLICE_CHECK_RETRY_CAP_S = 1800
# The checks whose answers are all here (no waiter left): those a restart
# cut off from their wake.
_SLICE_CHECKS_SWEEP_SQL = """
    SELECT DISTINCT x.family::text || ':' || x.key AS k FROM (
        SELECT family, key FROM slice_check_plans
        UNION SELECT family, key FROM slice_clashes) x
     WHERE NOT EXISTS (SELECT 1 FROM mbws_waiters w
                        WHERE w.subject = 'slice_check'
                          AND w.subject_key = x.family::text || ':' || x.key)"""


def _evaluate_slice_checks(keys: list) -> None:
    """The checks of kept slices whose answers are in, handed to the slice
    checker (_start_slice_checker) — never judged on the answers' consumer
    thread, which a verdict waiting for a rebuild would park."""
    with _slice_checks_lock:
        _slice_checks_due.update(keys)
    _slice_checks_wake.set()


def _uncheck_slices(kind: str, mbid: str) -> None:
    """An answer kept unknown: the kept slices about it are checked again —
    on the slice checker, between two verdicts, so no verdict that read the
    answers before it can stamp over it, and so the answers' consumer never
    waits on a slice's row."""
    with _slice_checks_lock:
        _slice_unchecks.add((kind, mbid))
    _slice_checks_wake.set()


def _start_slice_checker() -> None:
    """Each check's verdict, its evidence and the judgment of its author and
    source (desktop/p2p/slice_checks.evaluate), on a thread of its own: woken
    by the answers, a key whose check failed tried again after a growing
    delay — the deadline of a known failure, not a poll —, and at start every
    check whose answers came while the node was down. An answer kept unknown
    takes the check away from the kept slices about it first, between two
    verdicts (_uncheck_slices); at start, from those whose answer came after
    their check."""
    from db_pool import db_query, get_conn
    from desktop.p2p import load_meter, slice_checks

    def run() -> None:
        failed: Dict[str, tuple] = {}      # key → (delay, when it is due)
        unchecks_failed: Dict[tuple, tuple] = {}     # (kind, MBID) → (delay, when it is due)
        try:
            with get_conn() as conn:
                slice_checks.uncheck_answered(conn)
        except Exception:
            logger.exception("slice checks: the start's un-check failed — those slices are "
                             "checked again at their next answer or in %d days",
                             slice_checks.CHECK_DAYS)
        try:
            _evaluate_slice_checks([r["k"] for r in db_query(_SLICE_CHECKS_SWEEP_SQL)])
        except Exception:
            logger.exception("slice checks: the start's sweep failed — the waiting checks "
                             "run at their next answer")
        while True:
            # Held while HQPlayer plays here; what comes meanwhile joins the round
            load_meter.listening.hold()
            with _slice_checks_lock:
                keys = set(_slice_checks_due)
                _slice_checks_due.clear()
                unchecks = set(_slice_unchecks)
                _slice_unchecks.clear()
            now = time.monotonic()
            unchecks |= {u for u, (_, due) in unchecks_failed.items() if due <= now}
            for kind, mbid in sorted(unchecks):
                try:
                    with get_conn() as conn:
                        slice_checks.uncheck_subject(conn, kind, mbid)
                    unchecks_failed.pop((kind, mbid), None)
                except Exception:
                    delay = min(_SLICE_CHECK_RETRY_CAP_S,
                                unchecks_failed[(kind, mbid)][0] * 2 if (kind, mbid) in unchecks_failed
                                else _SLICE_CHECK_RETRY_S)
                    unchecks_failed[(kind, mbid)] = (delay, time.monotonic() + delay)
                    logger.warning("slices about %s %s could not be un-checked — tried again in %d s",
                                   kind, mbid, delay, exc_info=True)
            now = time.monotonic()
            keys |= {k for k, (_, due) in failed.items() if due <= now}
            for key in sorted(keys):
                load_meter.listening.hold()
                family, name = slice_checks.parse_subject_key(key)
                try:
                    with get_conn() as conn:
                        slice_checks.evaluate(conn, family, name)
                    failed.pop(key, None)
                except Exception:
                    delay = min(_SLICE_CHECK_RETRY_CAP_S,
                                failed[key][0] * 2 if key in failed else _SLICE_CHECK_RETRY_S)
                    failed[key] = (delay, time.monotonic() + delay)
                    logger.warning("slice check of %s failed — tried again in %d s", key[:80],
                                   delay, exc_info=True)
            with _slice_checks_lock:
                if _slice_checks_due or _slice_unchecks:
                    continue
            due = min((d for _, d in list(failed.values()) + list(unchecks_failed.values())),
                      default=None)
            _slice_checks_wake.wait(None if due is None else max(0.0, due - time.monotonic()))
            _slice_checks_wake.clear()

    threading.Thread(target=run, daemon=True, name="slice-checks").start()


# A failed rebuild is tried again after these seconds, doubling to the cap:
# the deadline of a known failure (a deadlock, a full disk), not a poll.
_REBUILD_RETRY_S = 30
_REBUILD_RETRY_CAP_S = 1800


def _start_slice_rebuilder() -> None:
    """The slice catalogue rebuilt when a drop or a settled clash asked for
    it (desktop/p2p/slice_rebuild.run_pending): one rebuild at a time, on a
    thread of its own — never the MusicBrainz answers' consumer —, woken by
    NOTIFY and on every (re)connect, so a request a restart cut short runs at
    start; one that failed runs again after a growing delay. A rebuild that
    changed the catalogue hands it to the canon."""
    from db_pool import Listener, get_conn
    from desktop.p2p import load_meter, slice_rebuild
    wake = threading.Event()

    def run() -> None:
        retry = None
        while True:
            wake.wait(retry)
            # One transaction a round: held before it while HQPlayer plays here
            load_meter.listening.hold()
            wake.clear()
            try:
                with get_conn() as conn:
                    done = slice_rebuild.run_pending(conn)
            except Exception:
                retry = min(_REBUILD_RETRY_CAP_S, retry * 2 if retry else _REBUILD_RETRY_S)
                logger.warning("slice catalogue rebuild failed — tried again in %d s, or on the "
                               "next request", retry, exc_info=True)
                continue
            retry = None
            if done:
                _start_canon_trigger()

    threading.Thread(target=run, daemon=True, name="slice-rebuild").start()
    Listener("slice-rebuild-listen", (slice_rebuild.CHANNEL,),
             on_notify=lambda _n: wake.set(), on_connect=wake.set).start()


def _canon_trigger_worker():
    global _canon_trigger_running
    from desktop.p2p import load_meter
    while True:
        # Held while HQPlayer plays here or the quiet hours are on, before
        # the run takes what was asked: what is asked meanwhile joins it
        # (LISTEN-YIELD-1, QUIET-PI-1). No page shows the trigger: the log
        # says why it waits, as it says its runs (B-296)
        load_meter.listening.hold(quiet=True, on_line=lambda line: logger.info(
            "Canonicalize trigger: %s", line))
        with _canon_trigger_lock:
            full = _canon_wanted["full"]
            owned, phantom = sorted(_canon_wanted["owned"]), sorted(_canon_wanted["phantom"])
            residue = sorted(_canon_wanted["residue"])
            if not (full or owned or phantom or residue):
                _canon_trigger_running = False
                return
            _canon_wanted.update(full=False, owned=set(), phantom=set(), residue=set())
        _canon_run(full, owned, phantom, residue)


def _canon_run(full: bool, owned: list, phantom: list, residue: list) -> None:
    """One canon run: the whole pass, or only the owned artists, the
    similar-artist stubs and the residue albums whose answers just came
    (`owned`, `phantom`, `residue`) — a woken subject re-decides itself, not
    the library."""
    try:
        if full:
            # A whole pass follows slices landed or dropped (the slice cycle,
            # the launcher's endpoint, a rebuild): MB rows are evidence of a
            # composer's name however they came, so a comma value may read
            # otherwise now — and after a drop of the last of them too,
            # before the check below that finds no MB data.
            # Its own failure is logged and leaves the canon its pass.
            from credits import rederive_commas
            from database import get_db_context
            try:
                with get_db_context() as db:
                    renamed = rederive_commas(db)
                    db.commit()
            except Exception:
                logger.error("composer credits: the derive after the MB rows changed failed; the "
                             "next whole canon pass tries again", exc_info=True)
            else:
                if renamed:
                    logger.info("composer credits derived again for %d track(s) under the MB rows "
                                "held", renamed)
        # Re-evaluate the MB data source: the caller (P2P slice import) may have
        # just inserted the FIRST mb_artist rows into a dump-less node.
        import mb_backend as mb
        mb.refresh()
        if not mb.LOCAL_DUMP:
            logger.info("Canonicalize trigger: no local MB data — skipped")
            return
        # Phantom disambiguation joins through the curated genre vocabulary,
        # which slices never carry (it comes from the MB web API, not the dump):
        # queued on a whole pass while the node holds none, for the consumer of
        # MusicBrainz's pace to ask — again after a pause or a failure.
        from db_pool import db_query
        if full and not db_query("SELECT 1 FROM mb_genre LIMIT 1"):
            import mb_answers
            mb_answers.ask_genre_list()
        from canon import algo_canon, canonize_phantom_similars
        from canon.content import canonicalize_pending, distill_album_residue
        canon = {}
        abstained: list = []
        with algo_canon() as _ok:
            if _ok and full:
                # The artists a wake named ride along whatever their watermark:
                # a CLI's or a crashed pass's waiters left them stamped.
                # An album still arriving waits for its files or an explicit
                # scan (canon.content.arriving_albums): a trigger is neither.
                canon = canonicalize_pending(woken=owned, take_arriving=False)
                residue_st = distill_album_residue(dry_run=False, take_arriving=False)
                canon["album_residue_bound"] = residue_st["bound"]
                abstained = residue_st["abstained_albums"]
                # Slice-fed phantoms (similar-artist stubs, streaming mints)
                # are consumed here — their only other chance is the slow
                # background distill loop.
                canon["phantom"] = canonize_phantom_similars(dry_run=False)
            elif _ok:
                if owned:
                    canon = canonicalize_pending(artist_ids=owned, take_arriving=False)
                if owned or residue:
                    # what the woken artists' canon left, and the albums that
                    # waited on the residue's own answers
                    residue_st = distill_album_residue(
                        dry_run=False, take_arriving=False, artist_ids=owned, album_ids=residue)
                    canon["album_residue_bound"] = residue_st["bound"]
                    abstained = residue_st["abstained_albums"]
                if phantom:
                    canon["phantom"] = canonize_phantom_similars(dry_run=False, artist_ids=phantom)
        logger.info(f"Triggered canon: {canon}")
        # What the residue's rule abstained on anew is the AI canon's album
        # tier's to weigh
        from canon import ai_album
        ai_album.wake(abstained, abstained=True)
        # A pick the owner applied that waited on these artists' answers
        # lands now: first in a run of them where the tier runs, else with
        # no model (canon.ai_canon.land_approved)
        from canon.ai_canon import approved_artists
        approved = approved_artists(owned) if owned else []
        if approved:
            from routers.settings import start_aicanon_job
            start_aicanon_job(artists=approved)
        # Freshly canonized artists have discographies to reconcile, and
        # that reconcile is what mints the phantom albums the P2P sync then
        # fills — run the DB steps now, not at the interval.
        if canon.get("artists") or (canon.get("phantom") or {}).get("canonized"):
            import background_enrichment
            background_enrichment.wake_db_steps("canon")
        if full:
            # The slices that triggered this are MB data for imported Last.fm
            # names still waiting.
            from canon import scrobbles
            scrobbles.wake(names=())
            # … and the slices of names the AI canon proposed
            from canon.ai_canon import wake_slices
            wake_slices()
    except Exception:
        logger.exception("canonicalize trigger worker crashed")


def _start_canon_trigger(owned: Optional[list] = None, phantom: Optional[list] = None,
                         residue: Optional[list] = None) -> bool:
    """Start the canon trigger worker unless one runs (single flight) —
    the MB slice cycle's after-import hook on this surface, the endpoint
    below for the launcher's (a whole pass), and MusicBrainz's answers for
    the owned artists, stubs and residue albums that waited on them (a run
    of those alone). A trigger during a run is taken by the run after it."""
    global _canon_trigger_running
    with _canon_trigger_lock:
        if owned is None and phantom is None and residue is None:
            _canon_wanted["full"] = True
        _canon_wanted["owned"].update(owned or ())
        _canon_wanted["phantom"].update(phantom or ())
        _canon_wanted["residue"].update(residue or ())
        if _canon_trigger_running:
            return False
        _canon_trigger_running = True
    threading.Thread(target=_canon_trigger_worker, daemon=True).start()
    return True


@app.post("/canonicalize")
async def canonicalize_endpoint() -> Dict[str, Any]:
    """Kick deterministic canonicalization in the background — the event hook
    for P2P MB slice imports (the launcher calls this after landing a slice).
    Single-flight; returns immediately."""
    if _start_canon_trigger():
        return {"started": True}
    return {"started": False, "running": True}


def _require_models() -> None:
    """Refuse a route that runs a model on a node where none does."""
    import hardware_profile
    models = hardware_profile.resolve().models
    if models != "on":
        raise HTTPException(
            status_code=400,
            detail=("AI models are switched off on this node" if models == "off"
                    else "This node has no AI models installed")
                   + " — analysis arrives from other Sautium nodes")


# -- Enrichment background task -----------------------------------------------

_enrich_state: Dict[str, Any] = {
    "running": False,
    "cancel_requested": False,
    "step": "",           # current step name
    "progress": "",       # human-readable progress
    "result": None,       # final result when done
}
_enrich_lock = threading.Lock()
_enrich_thread: Optional[threading.Thread] = None


def _cancel_analysis_run() -> bool:
    """The analysis run told to stop at its next seam — the person's Cancel,
    or the node's stop. False when none runs."""
    if not _enrich_state["running"]:
        return False
    _enrich_state["cancel_requested"] = True
    # A run waiting for the music, or for its turn on the accelerator behind
    # another pass, ends there
    from desktop.p2p import load_meter
    load_meter.listening.interrupt()
    import device
    device.interrupt_waits()
    return True


def _join_passes() -> None:
    """The node's stop: the analysis run's thread, the background loop's and
    the re-read's, told to stop, ended at their seam — waited for with no
    timeout, each said first with what it is on."""
    thread = _enrich_thread
    if thread is not None and thread.is_alive():
        logger.info("Stopping: waiting for the analysis run to finish the track it is on (%s)",
                    _enrich_state["progress"] or _enrich_state["step"])
        thread.join()
    background_enrichment = sys.modules.get("background_enrichment")
    if background_enrichment is not None:
        background_enrichment.join()
    from reread import reread
    reread.join()
    # A launcher's model stack on its way in: a step that imports torch (the
    # attach) is waited for as a pass is (B-293)
    ml_stack = sys.modules.get("ml_stack")
    if ml_stack is not None:
        ml_stack.join()


def _notify_library_subs_safe():
    try:
        from routers.settings import notify_library_subscribers
        notify_library_subscribers()
    except Exception:
        pass


def _enrich_worker(limit: Optional[int], local_analysis: bool):
    """Background worker for the analysis run: run_parallel_enrichment with
    lyrics off (the network steps are background_enrichment's);
    its instrument pass follows the owner's switch."""
    state = _enrich_state

    def _progress_cb(msg):
        state["progress"] = msg
        _notify_library_subs_safe()

    def _cancel_flag():
        return state["cancel_requested"]

    try:
        # Nobody waits on an item of it: the background's share, before any model
        import hardware_profile
        hardware_profile.into_the_share()
        state["step"] = "running"
        _notify_library_subs_safe()
        # Imported inside the try: anything raised before `finally` leaves
        # running=True with no subscriber wake, and the UI sits on "Starting
        # enrichment..." until the backend restarts — /enrich/start answers
        # 409 for the rest of the process lifetime.
        from track_enrichment import memory_said, refused_said, run_parallel_enrichment
        result = run_parallel_enrichment(
            limit=limit,
            skip_sonic=not local_analysis,
            skip_instruments=not local_analysis,
            skip_lyrics=True,
            cancel_flag=_cancel_flag,
            progress_cb=_progress_cb,
        )

        # Build summary for status endpoint
        gpu_s = result.get("gpu", {})
        sonic_s = gpu_s.get("sonic", {})
        instr_s = gpu_s.get("instruments")
        text_s = result.get("text_embeddings", {})
        lyrics_emb_s = result.get("lyrics_embeddings", {})
        enrich_emb_s = result.get("enrichment_embeddings", {})
        bio_emb_s = enrich_emb_s.get("artist_bios", {})
        parts = [
            f"Sonic: {sonic_s.get('success', 0)}{refused_said(sonic_s)}",
            *([f"Instruments: {instr_s.get('success', 0)}"] if instr_s is not None else []),
            f"Text: {text_s.get('success', 0)}",
            f"Lyrics emb: {lyrics_emb_s.get('success', 0)}",
            f"Bio emb: {bio_emb_s.get('success', 0)}",
        ]
        # A pass the device's memory stopped, or one that failed outright (the
        # audio half included), is no success of the run: what it left waits
        # for the next one
        unfinished = [f"{name} {'stopped (out of memory)' if part.get('stopped') else 'failed'}"
                      for name, part in (("audio analysis", gpu_s), ("sonic", sonic_s),
                                         ("instruments", instr_s or {}), ("text", text_s),
                                         ("lyrics emb", lyrics_emb_s),
                                         ("enrichment emb", enrich_emb_s), ("bio emb", bio_emb_s),
                                         ("genre emb", enrich_emb_s.get("genre_descs", {})))
                      if part.get("stopped") or part.get("error")]
        if unfinished:
            parts.append("not finished: " + ", ".join(unfinished))
        # Tracks this machine could not hold are no failure of the run, but a
        # run that only met those did nothing: no success either
        parts += memory_said(gpu_s, result.get("waiting", {}))
        passes = [part for part in (sonic_s, instr_s or {}) if part]
        nothing_done = (any(part.get("too_long") or part.get("outran_tags") for part in passes)
                        and not any(part.get("success") for part in passes))
        if result.get("note"):
            parts.append(result["note"])
        state["progress"] = " | ".join(parts)
        state["result"] = {"success": not (unfinished or nothing_done), "statistics": result}
        # The passes wake the notary after every batch they commit, so a
        # cancelled or failed run has sealed what it saved.

    except Exception as e:
        logger.error(f"Enrichment failed: {e}", exc_info=True)
        state["result"] = {"success": False, "detail": str(e)}
        state["progress"] = f"Error: {str(e)[:100]}"
    finally:
        # The allocator's free blocks went back at the end of each half
        # (device.heavy_pass)
        state["running"] = False
        state["step"] = "done"
        # What the run embedded, a failed one's too: on This machine's rows
        # at the wake below
        import background_enrichment
        import library_counts
        background_enrichment.recount()
        library_counts.moved()
        _notify_library_subs_safe()


@app.post("/enrich/start")
async def enrich_start(limit: Optional[int] = None) -> Dict[str, Any]:
    """Start the analysis run as a background task; poll /enrich/status.

    The sonic pass (segments + features), then the instrument pass while
    the owner's switch is on (enrichment.instruments), each sealed as it
    lands, then the text encoders (titles, lyrics, bios, genres). Network
    enrichment — Last.fm, lyrics — is not part of this run on purpose:
    background_enrichment.py fetches it on its own cadence, on every
    profile. Every profile runs the sonic pass, lite included; a node with
    no ML runtime at all is refused — both UIs hide the button there
    (`/stats` → analysis_available).
    """
    _require_models()
    import hardware_profile
    local_analysis = hardware_profile.resolve().local_analysis
    from playback import hqp_benchmark
    if hqp_benchmark.measures_here():
        raise HTTPException(status_code=409, detail=hqp_benchmark.HERE_BUSY)

    with _enrich_lock:
        if _enrich_state["running"]:
            raise HTTPException(status_code=409, detail="Enrichment already running")
        _enrich_state.update(
            running=True, cancel_requested=False,
            step="starting", progress="Starting...", result=None,
        )

    # Joined by the node's stop at its seam (_join_passes)
    global _enrich_thread
    _enrich_thread = threading.Thread(
        target=_enrich_worker, args=(limit, local_analysis), daemon=True, name="analysis-run",
    )
    _enrich_thread.start()
    return {"success": True, "message": "Enrichment started"}


@app.post("/enrich/cancel")
async def enrich_cancel() -> Dict[str, Any]:
    """Request cancellation of a running enrichment task."""
    if not _cancel_analysis_run():
        return {"success": False, "message": "No enrichment running"}
    return {"success": True, "message": "Cancellation requested"}


@app.get("/enrich/status")
async def enrich_status() -> Dict[str, Any]:
    """Get current enrichment progress."""
    return {
        "running": _enrich_state["running"],
        "step": _enrich_state["step"],
        "progress": _enrich_state["progress"],
        "result": _enrich_state["result"],
    }


# -- Routers & Static Files ---------------------------------------------------

from routers.player import events_router
from routers.player import router as player_router
from routers.chat import router as chat_router
from routers.media import router as media_router

app.include_router(player_router)
app.include_router(events_router)
app.include_router(chat_router)
app.include_router(media_router)

# The peer routes (routers/sync) face the peer surface alone (p2p_app, its
# own port): served here they had none of its bounds, and nothing asks for
# them on this port.

from routers.auth import router as auth_router
app.include_router(auth_router)
app.include_router(lastfm_auth.router)
app.include_router(csp.router)

from routers.p2p import router as p2p_router
app.include_router(p2p_router)

from routers.covers import router as covers_router
app.include_router(covers_router)

from routers.home import router as home_router
app.include_router(home_router)

from routers.artists import router as artists_router
app.include_router(artists_router)

from routers.albums import router as albums_router
app.include_router(albums_router)

from routers.release_groups import router as release_groups_router
app.include_router(release_groups_router)

from routers.discovery import router as discovery_router
app.include_router(discovery_router)

from routers.genres import router as genres_router
app.include_router(genres_router)

from routers.hqplayer import router as hqplayer_router
app.include_router(hqplayer_router)

from routers.profile import router as profile_router
app.include_router(profile_router)

from routers.gear_models import router as gear_models_router
app.include_router(gear_models_router)

from routers.settings import router as settings_router
app.include_router(settings_router)

from routers.support import router as support_router
app.include_router(support_router)

from routers.host import router as host_router
app.include_router(host_router)

# "Back up now": the making only — no route serves a backup's file
from routers.backup import router as backup_router
app.include_router(backup_router)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def no_cache_static(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


app.add_middleware(Pages)

# The port's door — the Host, the whitelist, the request signature, and the
# bounds a body is read within (backend/auth_hmac.py). Added last, so it runs
# first: nothing of the app reads a body it has not judged.
app.add_middleware(HMACAuthMiddleware, secret_path=_API_SECRET_PATH)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
        log_config=LOGGING_CONFIG,
    )
