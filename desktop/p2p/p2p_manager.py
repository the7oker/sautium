"""
P2P Manager for Sautium.

Orchestrates the aiohttp sync server and libtorrent DHT service.
Runs in a background asyncio event loop thread, separate from the
tkinter GUI main thread.

Provides P2P sync: find peers via DHT, sync enrichment data via HTTP.
"""

import asyncio
import contextlib
import json
import logging
import random
import socket
import threading
from functools import partial
from typing import Callable, Optional

import psycopg2

from desktop.api_client import BackendAPIClient
from desktop.backend_serve import ASK_CHANNEL, P2P_LOOP, SYNC_LOOP, LoopsStopped
from desktop.p2p import load_meter, master_node, node_hints, sync_queries, sync_walk
from desktop.p2p.chat_client import (ChatClient, ClientIdentity,
                                     public_addresses, replied_friends, upnp_heuristic)
from desktop.p2p.chat_service import ChatService
from desktop.p2p.dht_service import DHTService
from desktop.p2p.diag_worker import DiagIdentity, DiagWorker, seal_with
from desktop.p2p.dht_state import DhtStateStore
from desktop.p2p.lan_address import AddressWatch
from desktop.p2p.lan_discovery import LANDiscovery
from desktop.p2p.lb_slice_cycle import LbSliceCycle
from desktop.p2p.mb_slice_cycle import MbSliceCycle
from desktop.p2p.sync_walk import SyncWalk
from desktop.p2p.sync_server import REUSE_ADDRESS, NoListener, SyncServer
from desktop.p2p.upnp_service import UPnPService, leads_here

logger = logging.getLogger(__name__)

_NO_LISTENER = "the peer surface has no listener"


def _opens(port: int, kind: int = socket.SOCK_STREAM) -> bool:
    """Whether this machine gives a listener `port`, asked as the peer
    surface asks (SyncServer.start)."""
    with socket.socket(socket.AF_INET, kind) as probe:
        if kind == socket.SOCK_STREAM and REUSE_ADDRESS:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def settled_port(config: dict) -> int:
    """The port the peer surface opens at this start: the one drawn when this
    launcher was set up (config_manager.load_config) or, where the machine
    refuses it — another program holds it, Windows keeps its range back —, a
    spare of that range, drawn once and kept beside it; the DHT's is the next
    one, UDP. The first stays this node's: a start that finds it free is back
    on it, with the forward its owner may have made by hand.

    Asked before anything names the port: the firewall's rule, the router's
    mapping, the DHT, the beacon and the chat are all given what this returns.
    What still names the other one ends by itself — a DHT entry at its TTL, a
    LAN peer's at its expiry — and nobody takes what answers there for this
    node: a peer knows it by its key, not its port. The firewall's rules stay
    for the two (service_manager._firewall_rules)."""
    from desktop.config_manager import SettingsError, save_config
    p2p = config.setdefault("p2p", {})
    port, spare = p2p.get("listen_port", 19000), p2p.get("spare_port")
    if _opens(port):
        return port
    if not (spare and _opens(spare)):
        spare = next((p for p in random.sample(range(20000, 29999), 50)
                      if _opens(p) and _opens(p + 1, socket.SOCK_DGRAM)), None)
        if spare is None:
            return port
        p2p["spare_port"] = spare
        try:
            save_config(config)
        except SettingsError as e:
            logger.error(f"The spare peer port is not kept, the next start may draw another: {e}")
    logger.warning(f"The peer port {port} is refused on this machine — {spare} until a start finds it free")
    return spare


async def _off_the_loop(fn):
    """fn() on a daemon thread of its own: an ask of the network's authority
    still out at the launcher's exit (up to its 15 s on a network that drops
    packets) does not hold the exit, as the default executor's threads do."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def settle(outcome: Callable[[], None]) -> None:
        if not done.done():
            outcome()

    def run() -> None:
        try:
            result = fn()
        except BaseException as e:
            # Raised in the awaiting task as an Exception, whatever it was: an
            # exit or a StopIteration from this thread is no word to the loop
            error = e if isinstance(e, Exception) and not isinstance(e, StopIteration) \
                else RuntimeError(f"{fn.__name__} ended with {e!r}")
            with contextlib.suppress(RuntimeError):      # the loop closed meanwhile
                loop.call_soon_threadsafe(settle, partial(done.set_exception, error))
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(settle, partial(done.set_result, result))

    threading.Thread(target=run, daemon=True, name="birth-cert-ask").start()
    return await done


def _said_if_failed(what: str) -> Callable:
    """The end of a job handed on without being awaited, said if it failed."""
    def said(future) -> None:
        if not future.cancelled() and future.exception() is not None:
            logger.error(f"{what} failed", exc_info=future.exception())
    return said


class P2PManager:
    """Orchestrates P2P sync server + DHT + LAN discovery + UPnP."""

    def __init__(self, db_dsn: str, config: dict, loops_stopped: LoopsStopped):
        self.db_dsn = db_dsn
        self.config = config
        # What stopped listening among the loops here, told to the backend:
        # the launcher's one record (its ServiceManager's), which outlives
        # this manager (B-390)
        self._loops_stopped = loops_stopped
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._proof_thread: Optional[threading.Thread] = None
        self._proof_stop: Optional[threading.Event] = None
        # Held by a restart of the worker and by stop(): a restart racing a
        # stop starts nothing once the stop has begun
        self._proof_lock = threading.Lock()
        self._proof_stopping = False
        self._load_meter = None
        self._lock_follower = None
        self._quiet_hours = None
        self._http_port: int = config.get("p2p", {}).get("listen_port", 19000)
        self._sync_server: Optional[SyncServer] = None
        self._dht_service: Optional[DHTService] = None
        self._lan_discovery: Optional[LANDiscovery] = None
        self._upnp: Optional[UPnPService] = None
        self._chat_service: Optional[ChatService] = None   # the sync server's
        # The client half of chat (desktop/p2p/chat_client.py, shared with the
        # Docker backend) — built when the account exists.
        self._chat_client: Optional[ChatClient] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._reannounce_task: Optional[asyncio.Task] = None
        self._dht_online_task: Optional[asyncio.Task] = None
        self._upnp_renewal_task: Optional[asyncio.Task] = None
        self._address_watch_task: Optional[asyncio.Task] = None
        self._pending_accepts_task: Optional[asyncio.Task] = None
        # One pickup at a time (_pick_up); created on the loop at start,
        # before the sync server can take a nudge. `_pickup_waiting`: the
        # pickup waiting for its turn, which a later request joins.
        self._pickup_lock: Optional[asyncio.Lock] = None
        self._pickup_waiting: Optional[asyncio.Task] = None
        self._lan_discovery_task: Optional[asyncio.Task] = None
        self._db_listen_task: Optional[asyncio.Task] = None
        self._sync_request_task: Optional[asyncio.Task] = None
        self._sync_request_listen_task: Optional[asyncio.Task] = None
        self._auto_sync_task: Optional[asyncio.Task] = None
        self._walk: Optional[SyncWalk] = None   # the pull side (desktop/p2p/sync_walk.py)
        self._mb_cycle_tasks: list = []
        self._lb_cycle_tasks: list = []
        self._running = False
        self._on_message_cb: Optional[Callable] = None
        self._on_identity_rotated_cb: Optional[Callable] = None
        # The certificate the start did not reach (_await_certificate): the
        # waiter's task and wake; its state — "waiting", "asking" (an ask
        # out), "arriving" (_certificate_arrived), None (not waited for);
        # its last ask and the deadline of its next (the loop's clock);
        # whether the last failed ask was the authority's refusal, an event
        # came while an ask was out, a certificate was stored while arriving
        self._cert_unborn = None                # the start's Asked, when it got no certificate
        self._cert_task: Optional[asyncio.Task] = None
        self._cert_wake: Optional[asyncio.Event] = None
        self._cert_state: Optional[str] = None
        self._cert_asked = 0.0
        self._cert_next_ask = 0.0
        self._cert_refused = False
        self._cert_reach_seen = False
        self._cert_changed = False
        self._verdict: Optional[str] = None     # the reachability verdict last applied
        # Support diagnostics (desktop/p2p/diag_worker.py, shared with the
        # Docker backend) — built with the chat client.
        self._diag: Optional[DiagWorker] = None
        self._relay_cap_task: Optional[asyncio.Task] = None
        # The capability directory's volunteer side (node_hints.Volunteer,
        # the Docker node's too), woken by the verdict
        self._volunteer: Optional[node_hints.Volunteer] = None
        self._volunteer_task: Optional[asyncio.Task] = None

    @property
    def is_running(self) -> bool:
        return self._running

    def set_on_message_callback(self, cb: Callable):
        """Set callback for incoming chat messages (called from P2P thread)."""
        self._on_message_cb = cb

    def set_identity_rotated_callback(self, cb: Callable):
        """Set the callback for a key rotation done by the backend (Profile →
        name / password); called from the P2P thread. Everything this
        manager holds is built on the old key, so the launcher answers by
        bringing it down and up again."""
        self._on_identity_rotated_cb = cb

    @property
    def _reachability_status(self) -> str:
        """The verdict the chat client holds (unknown without an account)."""
        return self._chat_client.reachability if self._chat_client else "unknown"

    def _mapping_changed(self, ext: Optional[int]) -> None:
        """The router's mapping of the sync port moved or is gone (None): the
        DHT announces what is left — the external port, else the local one —
        and the verdict is asked again, as the Docker node does
        (backend/main._map_peer_port). A lost mapping left announced was a
        dead address in the DHT until the next verdict's hour."""
        self._dht_service.set_announce_port(ext or self._http_port)
        if self._chat_client:
            self._chat_client.recheck_reachability()

    def _mapping_followed(self, ext: Optional[int]) -> None:
        """The router's mapping followed a move of this machine's LAN address
        (the keeper's round after _lan_moved): told as any change of it is,
        and the DHT's keys told again at once — the one re-announce of a
        move (backend/main._peer_port_followed, the Docker node's)."""
        self._mapping_changed(ext)
        self._dht_service.reannounce_now()

    def _seen_elsewhere(self) -> None:
        """The DHT's peers see this machine at another internet address (the
        ISP's change): the verdict is asked again, its local tell comparing
        it with the router's (backend/main._seen_elsewhere, the Docker
        node's)."""
        if self._chat_client:
            self._chat_client.recheck_reachability()

    async def _lan_moved(self, old: Optional[str], new: Optional[str]) -> None:
        """The address this machine's default route leaves from moved
        (desktop/p2p/lan_address.AddressWatch): the LAN beacon goes out from
        the new one now, and the DHT fills its table there if it has none
        (DHTService.network_answers); the router's mapping follows in its keeper —
        running, or about to (start) — which then re-announces and asks the
        verdict (_mapping_followed); with no keeper (no miniupnpc, no
        listener), both are asked here.
        No default route is nowhere to set anything up: the next route is a
        move again, for the keeper too (UPnPService.route_lost;
        backend/main._lan_moved, the Docker node's)."""
        if new is None:
            self._upnp.route_lost()
            return
        self._lan_discovery.beacon_now()
        self._dht_service.network_answers()
        if self._upnp.address_moved():
            return
        if self._chat_client:
            self._chat_client.recheck_reachability()
        self._dht_service.reannounce_now()

    def start(self, node_id: str = "", progress_cb: Callable = None, port: Optional[int] = None):
        """Start P2P services in a background thread, the peer surface on
        `port` (settled_port), the drawn one where none is given."""
        if self._running:
            logger.warning("P2P manager already running")
            return

        p2p_cfg = self.config.get("p2p", {})
        self._http_port = port or self._http_port
        http_port = self._http_port
        dht_port = http_port + 1  # DHT on next port

        # Load account info for chat
        from desktop.node_identity import get_account_info
        account_info = get_account_info()
        master_node.decide((account_info or {}).get("public_key_hex"))

        # Identity certificate: silent fetch when missing (idempotent issuance —
        # a re-fetch after moving devices returns the original birth date;
        # network failures degrade to None and are logged inside). A pow
        # certificate then needs its proof: minutes of memory-hard work in a
        # below-normal-priority thread, gated on free memory / mains power,
        # published to user_settings for the Web UI (desktop/p2p/identity_proof.py).
        # Load meter: this process tree's CPU against the profile ceiling —
        # headroom/dormancy for the miner (hold), the DHT announce sweep
        # (pace) and later the gate; published to user_settings['p2p.load']
        # and, with the snapshot, on the load's own channel.
        load_meter.listening.open()
        self._load_meter = load_meter.install(load_meter.LoadMeter())
        self._load_meter.subscribe(self._publish_load)
        self._load_meter.start()
        # Whether HQPlayer plays on this machine is the backend's to know: this
        # process's switch follows the lock the backend holds while it does,
        # read at each LISTEN (re)connect and each sautium_listening
        self._lock_follower = load_meter.PlaybackLockFollower(self.db_dsn)
        self._lock_follower.start()
        # The quiet hours the backend keeps — it resolves the profile's
        # default this process cannot —, kept here by the same class: the
        # walk holds for them (QUIET-PI-1)
        self._quiet_hours = load_meter.QuietHours(read=self._kept_quiet_hours)
        self._quiet_hours.start()

        self._proof_stopping = False
        self._cert_unborn = None
        if account_info:
            from desktop.p2p import birth_cert
            try:
                asked = birth_cert.ensure()
            except Exception:
                # The waiter asks again: a write the disk refused once must
                # not keep P2P from starting
                logger.error("identity certificate ask failed at the start", exc_info=True)
                asked = birth_cert.Asked(None, True)
            if asked.cert is not None:
                self._start_identity_proof_worker(asked.cert)
            else:
                # Asked again at the authority's return (_await_certificate),
                # from what this ask said
                self._cert_unborn = asked

        backend_port = self.config.get("ports", {}).get("web", 0)
        # The dump capabilities: served only with a completed FULL dump (the
        # loader's marker + rows on this DSN) — partial slice holders must
        # never advertise, they'd hand out incomplete worlds. Read here and
        # again whenever a dump job ends (_dumps_changed): the backend loads
        # while this process runs.
        self._sync_server = SyncServer(
            db_dsn=self.db_dsn,
            port=http_port,
            node_id=node_id,
            account_info=account_info,
            backend_port=backend_port,
            mb_serve=self.config.get("mb_slice", {}).get("serve", True),
        )
        self._no_listener = False
        try:
            self._sync_server.read_dumps()
        except psycopg2.Error as e:
            logger.warning(f"dump capabilities not read at the start (read at the LISTEN's): {e}")
        self._dht_service = DHTService(
            sharing_enabled=self._passing_on,
            state_store=DhtStateStore(self.db_dsn),
            listen_port=dht_port,
            http_port=http_port,
        )
        if self._load_meter is not None:
            self._dht_service.set_pace_provider(self._load_meter.announce_pace)
        self._dht_service.set_seen_elsewhere_listener(self._seen_elsewhere)
        self._dht_service.set_joined_listener(self._dht_joined)
        docker_ports = p2p_cfg.get("docker_ports", [])
        invite_code = account_info.get("invite_code", "") if account_info else ""
        self._lan_discovery = LANDiscovery(
            sync_port=http_port,
            node_id=node_id,
            invite_code=invite_code,
            localhost_probe_ports=docker_ports,
            on_new_peer=self._on_lan_peer,
        )
        # UPnP: map ONLY the P2P sync port. Never include backend / docker
        # ports here — the backend has no app-level auth (see CLAUDE.md
        # "Security Posture"). docker_ports above is for LAN-discovery
        # probing of localhost only.
        self._upnp = UPnPService(ports=[http_port], gate=self._holds_peer_port,
                                 leads_here=leads_here(lambda: (account_info or {}).get("public_key_hex")))
        self._sync_server.own_addresses = lambda: public_addresses(self._upnp, self._dht_service)
        # The pull side, shared with the Docker backend: this runtime's
        # services go in as dependencies (desktop/p2p/sync_walk.py).
        self._walk = SyncWalk(
            self.db_dsn,
            identity=self._peer_identity,
            sharing_enabled=self._sharing_on,
            passing_on=self._passing_on,
            dht=self._dht_service,
            lan=self._lan_discovery,
            manual_peers=p2p_cfg.get("manual_peers", []),
            skip_addrs=self._dht_skip_addrs,
            diag_record=self._diag_record,
            after_run=self._after_walk,
            on_enriched_count=self._lan_discovery.update_enriched_count,
            searches_lyrics=self._searches_lyrics,
        )
        # The ListenBrainz slice cycle — the same shape, its own family
        # (desktop/p2p/lb_slice_cycle.py, shared with the Docker backend).
        self._lb_cycle = LbSliceCycle(
            self.db_dsn,
            connect=self._walk.connect_peer,
            dead=self._walk.dead,
            sharing_enabled=self._sharing_on,
            has_identity=self._walk.has_identity,
            config=self.config.get("lb_slice", {}),
            dht=self._dht_service,
            lan=self._lan_discovery,
            manual_peers=p2p_cfg.get("manual_peers", []),
            load_bans_fn=self._load_p2p_bans,
            diag_record=self._diag_record,
            first_source=lambda: self._walk.first_source,
        )
        # The MusicBrainz slice cycle — shared with the Docker backend since
        # 2026-09-24 (desktop/p2p/mb_slice_cycle.py); the facts it imports go
        # to the backend canon over its API.
        self._mb_cycle = MbSliceCycle(
            self.db_dsn,
            connect=self._walk.connect_peer,
            dead=self._walk.dead,
            after_import=self._canonicalize_locally,
            sharing_enabled=self._sharing_on,
            has_identity=self._walk.has_identity,
            config=self.config.get("mb_slice", {}),
            dht=self._dht_service,
            lan=self._lan_discovery,
            manual_peers=p2p_cfg.get("manual_peers", []),
            load_bans_fn=self._load_p2p_bans,
            diag_record=self._diag_record,
            first_source=lambda: self._walk.first_source,
        )

        # Initialize chat service if account exists
        if account_info:
            try:
                from desktop.node_identity import (
                    get_private_key_raw, load_previous_seeds,
                )
                def chat_service() -> ChatService:
                    return ChatService(
                        db_dsn=self.db_dsn,
                        private_key_raw=get_private_key_raw(),
                        public_key_hex=account_info["public_key_hex"],
                        previous_seeds=tuple(load_previous_seeds()),
                    )
                self._chat_service = chat_service()
                self._sync_server.set_chat_service(
                    self._chat_service, self._on_message_cb
                )
                self._sync_server.set_pickup(self._pick_up)
                # The client works through a store of its own: its calls run
                # on the client's store thread, the sync server's on this loop.
                # The master runs no client half (p2p_chat.start_client says why)
                if not master_node.is_master():
                    self._chat_client = ChatClient(
                        chat_service(),
                        identity=self._client_identity,
                        announce_port=self._announce_port,
                        dht=self._dht_service,
                        lan=self._lan_discovery,
                        heuristic=self._local_tells,
                        own_addresses=lambda: public_addresses(self._upnp, self._dht_service),
                        on_reachability=self._apply_reachability,
                        on_incoming=self._chat_incoming,
                        on_warrant=lambda warrant, addr: self._diag.warrant(warrant, addr),
                        on_master_reachable=self._master_reachable,
                    )
                    self._sync_server.set_inbound_cb(self._chat_client.note_inbound_reachable)
                    from desktop.config_manager import get_data_dir
                    from desktop.p2p import diag_events
                    self._diag = DiagWorker(
                        self.db_dsn, identity=self._diag_identity,
                        stage_dir=diag_events.diag_dir(get_data_dir()),
                        find_master=self._chat_client.find_friend_peers,
                        collect=self._diag_collect)
            except Exception as e:
                logger.warning(f"Chat service init failed: {e}")

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(node_id, progress_cb),
            daemon=True,
            name="p2p-event-loop",
        )
        self._thread.start()

    def _run_loop(self, node_id: str, progress_cb: Callable = None):
        """Background thread: run asyncio event loop."""
        asyncio.set_event_loop(self._loop)
        # Suppress transient Windows network errors (WinError 64, etc.)
        # that occur when a peer disconnects during TLS accept handshake.
        # These fire inside the proactor's own connection_lost path, where
        # there is nothing left to recover — the awaited call already saw
        # the disconnect and handled it. Long-lived relay wake streams and
        # probe connect-backs make abrupt closes routine, so the noise
        # would otherwise drown the log.
        _default_handler = self._loop.get_exception_handler()

        def _exception_handler(loop, context):
            exc = context.get("exception")
            if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (
                64,     # network name no longer available
                121,    # semaphore timeout
                10053,  # connection aborted by local host
                10054,  # connection reset by peer
            ):
                return  # suppress
            if _default_handler:
                _default_handler(loop, context)
            else:
                loop.default_exception_handler(context)

        self._loop.set_exception_handler(_exception_handler)
        try:
            self._loop.run_until_complete(
                self._async_main(node_id, progress_cb)
            )
        except Exception as e:
            logger.error(f"P2P event loop error: {e}")
        finally:
            self._running = False
            # Cancel any tasks still pending (defensive — _cleanup() should
            # have got them all, but better than leaking on close).
            try:
                pending = [
                    t for t in asyncio.all_tasks(self._loop)
                    if not t.done()
                ]
                for task in pending:
                    task.cancel()
                if pending:
                    self._loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception as e:
                logger.debug(f"Pending task drain failed: {e}")
            try:
                self._loop.close()
            except Exception as e:
                logger.debug(f"Event loop close failed: {e}")

    async def _async_main(self, node_id: str, progress_cb: Callable = None):
        """Main async routine: start services, announce, wait."""
        self._stop_event = asyncio.Event()
        self._sharing_lock = asyncio.Lock()
        self._sharing_read: Optional[bool] = None   # the switch as _sharing_changed last read it
        # One read of what this node offers held in the DHT at a time (_hold_offer)
        self._offer_lock = asyncio.Lock()
        self._pickup_lock = asyncio.Lock()
        self._cert_wake = asyncio.Event()
        self._walk.bind()

        def _progress(msg):
            logger.info(msg)
            if progress_cb:
                progress_cb(msg)

        try:
            # Before anything that can say the internet answers
            # (_authority_may_answer): the DHT's bootstrap, the master's stream
            if self._cert_unborn is not None:
                self._cert_task = asyncio.create_task(self._await_certificate(self._cert_unborn))
                self._cert_task.add_done_callback(_said_if_failed("the certificate's waiter"))

            # Start HTTP sync server
            _progress("Starting sync server...")
            await self._open_listener()

            # Start LAN discovery (always — works behind any NAT); it beacons
            # only while P2P sharing is on (_sharing_changed follows the switch)
            _progress("Starting LAN discovery...")
            await self._sharing_changed()
            try:
                await self._lan_discovery.start()
            except OSError as e:
                logger.warning(f"LAN discovery is off until the launcher's next start: UDP port "
                               f"{self._lan_discovery.discovery_port} refused ({e})")

            # The router's mapping, the beacon, the DHT and the verdict follow
            # this machine's LAN address as it moves. Heard from before the
            # first mapping: a move while it is made is the keeper's first
            # round's to follow and tell, never this runtime's as well
            # (UPnPService.will_keep, address_moved)
            keeps = self._upnp.is_available and not self._no_listener
            if keeps:
                self._upnp.will_keep()
            self._address_watch_task = asyncio.create_task(AddressWatch(self._lan_moved).run())
            self._address_watch_task.add_done_callback(_said_if_failed("the LAN address's watch"))

            # Try UPnP port mapping (best-effort) — of a port something holds
            if keeps:
                _progress("Trying UPnP port mapping...")
                ext_ip = await asyncio.get_event_loop().run_in_executor(
                    None, self._upnp.open_ports
                )
                if ext_ip:
                    # Use UPnP external port for DHT announce
                    ext_port = self._upnp.get_external_port(self._http_port)
                    if ext_port:
                        self._dht_service.set_announce_port(ext_port)
                    _progress(f"UPnP: {ext_ip}")
                # Renewal loop regardless of the first attempt's outcome —
                # renew_ports() retries a full open when nothing is mapped,
                # so a router that appears later still gets picked up.
                self._upnp_renewal_task = asyncio.create_task(
                    self._upnp.keep_mapped(self._http_port, self._mapping_changed, self._mapping_followed))

            # Cheap local CGNAT tells gate the very first announces — an
            # unreachable node's announces are dead-address DHT pollution.
            # The probe/passive signals refine this in the chat client's
            # reachability loop.
            heuristic = self._local_tells()
            if heuristic:
                self._dht_service.set_verdict(heuristic[0], None)
                _progress(f"Reachability: {heuristic[0]} — "
                          "DHT announces suppressed")

            # Start DHT — returns at once. The routing table warms up in
            # the background and _dht_online announces once it is usable,
            # so chat, friends and the sync loops start without waiting
            # out a cold bootstrap.
            if self._dht_service.is_available:
                _progress("Starting DHT...")
                await self._dht_service.start()
                self._dht_online_task = asyncio.create_task(
                    self._dht_online(_progress)
                )
            else:
                _progress(
                    "P2P online (LAN only, DHT disabled — "
                    "install libtorrent for internet discovery)"
                )

            # The loops below start anew: none of them stopped. Each tells
            # the backend once it listens
            self._loops_stopped.reset()

            # Start chat history sync + friend resolution
            # (works via LAN even without DHT)
            if self._chat_service:
                if self._chat_client:
                    await self._chat_client.start()
                self._db_listen_task = asyncio.create_task(
                    self._listen_for_db_notifications()
                )
                self._db_listen_task.add_done_callback(
                    _said_if_failed("the LISTEN for chat, support and identity"))
                self._pending_accepts_task = asyncio.create_task(
                    self._poll_pending_accepts()
                )
                if self._diag:
                    await self._diag.start()
            self._relay_cap_task = asyncio.create_task(self._relay_cap_loop())
            self._volunteer = self._build_volunteer()
            self._volunteer_task = asyncio.create_task(self._volunteer.run())

            # Sync triggers: NOTIFY sautium_sync_request (the backend
            # after a scan that added files), a LAN peer appearing
            # (_on_lan_peer) and the auto-sync timer (sync.auto_interval_min).
            # All serialise inside the walk, so concurrent triggers merge
            # to one run (desktop/p2p/sync_walk.py).
            self._sync_request_listen_task = asyncio.create_task(
                self._sync_notification_listener()
            )
            self._sync_request_listen_task.add_done_callback(
                _said_if_failed("the LISTEN for the sync triggers"))
            self._sync_request_task = asyncio.create_task(
                self._walk.dispatch_loop()
            )
            self._auto_sync_task = asyncio.create_task(
                self._walk.interval_loop()
            )
            self._mb_cycle.bind()
            self._mb_cycle_tasks = [
                asyncio.create_task(self._mb_cycle.dispatch_loop()),
                asyncio.create_task(self._mb_cycle.interval_loop()),
            ]
            self._lb_cycle.bind()
            self._lb_cycle_tasks = [
                asyncio.create_task(self._lb_cycle.dispatch_loop()),
                asyncio.create_task(self._lb_cycle.interval_loop()),
            ]
            for task in (self._sync_request_task, self._auto_sync_task,
                         *self._mb_cycle_tasks, *self._lb_cycle_tasks):
                task.add_done_callback(_said_if_failed(task.get_coro().__qualname__))

            self._running = True

            # Monitor sync server — restart if it crashes.
            # Check every 10 seconds with a self-health probe.
            self._health_fail_count = 0
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=10
                    )
                    break  # stop_event was set
                except asyncio.TimeoutError:
                    pass  # check sync server health

                needs_restart = await self._check_sync_server_health()

                if needs_restart:
                    logger.warning(
                        f"Sync server not responding ({needs_restart}), "
                        "restarting..."
                    )
                    try:
                        await self._sync_server.stop()
                        if await self._open_listener():
                            self._health_fail_count = 0
                            _progress("Sync server restarted")
                    except Exception as e:
                        logger.error(f"Sync server restart failed: {e}")

        except Exception as e:
            logger.error(f"P2P startup failed: {e}")
            _progress(f"P2P error: {e}")
        finally:
            await self._cleanup()

    async def _dht_online(self, _progress) -> None:
        """Everything that needs a bootstrapped routing table: the identity
        and discovery keys, the rare-artist tail, capabilities, the
        re-announce cycles — and the sync loop's first source."""
        await self._dht_service.wait_ready()
        if self._dht_service.bootstrapped:
            self._internet_answers()

        from desktop.node_identity import get_account_info
        account_info = get_account_info()
        if account_info and account_info.get("invite_code"):
            await self._dht_service.announce_user(account_info["invite_code"])
            _progress(f"User announced: {account_info['invite_code']}")

        # The discovery key — how peers find this node at all.
        await self._dht_service.announce_node()

        # Rare-artist tail — registration only; the drip loop in
        # dht_service announces it at its own spacing, and only under the
        # network-size verdict, which starts from the last run's so a
        # restart neither waits for a sync run nor announces blind.
        previous = await self._walk.db(sync_walk.read_setting, "p2p.rare_mode")
        self._dht_service.set_tail_enabled(bool(previous))
        _progress("Querying enriched artists...")
        enriched = await self._walk.db(sync_walk.enriched_artist_uuids)
        self._lan_discovery.update_enriched_count(len(enriched))
        tail = await self._walk.db(sync_walk.announce_tail_uuids)
        if tail:
            asyncio.create_task(self._dht_service.announce_artists(tail))
            _progress(
                f"P2P online: node announced, {len(tail)} rare artists queued"
            )
        else:
            _progress("P2P online: node announced")

        # What this node offers strangers, as far as the DHT has keys for it
        # (_hold_offer, the directory's source too): the dumps it passes on,
        # so dump-less nodes find it beyond LAN/manual peers, and relay
        await self._hold_offer()

        self._reannounce_task = asyncio.create_task(
            self._dht_service.periodic_reannounce()
        )
        # With no network the DHT is no source yet: _dht_joined says it
        if self._dht_service.bootstrapped:
            self._walk.first_source.set()

    def _dht_joined(self) -> None:
        """The DHT's table filled after the start had gone on without
        (DHTService.set_joined_listener, once; its keys it tells itself): the
        start's other steps get their due — the internet answers, the sync
        walk has its first source, and the verdict is asked, whose probe at
        the start found nobody (backend/main._dht_joined, the Docker node's)."""
        self._internet_answers()
        self._walk.first_source.set()
        self._walk.request("dht")
        if self._chat_client:
            self._chat_client.recheck_reachability()

    async def _open_listener(self) -> bool:
        """The peer surface's listener, over TLS bound to the node key or not
        at all (SECURITY-PRE-RELEASE §8 Q5, B-108). A TLS setup that fails —
        or a port refused at the start, taken since settled_port chose it —
        is said once, at error level, and leaves the port without a listener
        until the launcher's next start: the rest of P2P goes on, as on a
        node nobody can reach, and the health check asks no restart. A port
        refused at a restart raises: the health check tries again.

        The node stops naming the port — a router's mapping of a port nothing
        of Sautium holds would reach whatever process binds it next: the
        mapping goes and is not renewed (the UPnP gate refuses another), the
        LAN beacon stops, and the verdict is "unreachable" at once and at
        every probe after (_local_tells) — with it the DHT's own announces,
        the relay role and the directory's registration stop, and the chat
        client takes relays. What it said before lives out its time with
        others: a DHT entry its TTL, a LAN peer's entry its expiry."""
        try:
            await self._sync_server.start()
            return True
        except (NoListener, OSError) as e:
            if self._running and not isinstance(e, NoListener):
                raise
            self._no_listener = True
            logger.error(f"{e} — P2P goes on without it until the launcher's next start")
            self._lan_discovery.set_beaconing(False)
            if self._upnp_renewal_task is not None:
                self._upnp_renewal_task.cancel()
            await asyncio.get_running_loop().run_in_executor(None, self._upnp.close_ports)
            if self._chat_client is not None and self._chat_client.running:
                await self._chat_client.note_unreachable(_NO_LISTENER)
            else:
                # A client not started yet finds it at its first probe
                await self._apply_reachability("unreachable", _NO_LISTENER, None)
            return False

    def _holds_peer_port(self) -> bool:
        """The UPnP gate: a port is mapped only while its listener holds it."""
        return not self._no_listener

    def _local_tells(self) -> Optional[tuple]:
        """The verdict's local tells, no network calls: a peer surface with no
        listener (nobody reaches a port nothing holds), else the router's
        (upnp_heuristic)."""
        if self._no_listener:
            return ("unreachable", _NO_LISTENER)
        return upnp_heuristic(self._upnp, self._dht_service)

    async def _check_sync_server_health(self) -> bool:
        """Check if the sync server is actually accepting connections.

        Returns the reason the server needs a restart (a short string),
        or None when it is healthy — the reason is logged, so a restart
        can be told apart from a probe hiccup after the fact.

        First checks socket-level state (fast), then falls back to a
        self-connection probe every 3 consecutive failures to avoid
        false positives from transient network hiccups.
        """
        if self._no_listener:
            return None
        if not self._sync_server or not self._sync_server._site:
            return "no site"

        site = self._sync_server._site
        # Fast checks: server object or socket clearly dead
        if site._server is None:
            return "server object gone"
        if site._server.sockets is not None and len(
            site._server.sockets
        ) == 0:
            return "no listening sockets"
        try:
            if (site._server.sockets
                    and site._server.sockets[0].fileno() == -1):
                return "listening socket closed"
        except Exception as e:
            return f"socket state unreadable: {e!r}"

        # Self-connection probe: catches the Python 3.13 proactor bug
        # where the socket looks alive but the accept loop is dead.
        # Plain TCP connect is enough — if the accept loop is dead the OS
        # won't complete the handshake regardless of TLS.
        import socket

        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(3)
            await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: sock.connect(("127.0.0.1", self._http_port)),
            )
            self._health_fail_count = 0
            return None  # server is healthy
        except Exception as exc:
            self._health_fail_count += 1
            if self._health_fail_count >= 3:
                return (f"self-connect failed {self._health_fail_count} "
                        f"times: {exc}")
            return None  # might be transient
        finally:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass

    async def _cleanup(self):
        """Clean shutdown of all services."""
        if self._chat_client:
            await self._chat_client.stop()
        if self._diag:
            await self._diag.stop()
        for task in (self._cert_task, self._dht_online_task, self._reannounce_task,
                     self._db_listen_task,
                     self._pending_accepts_task, self._lan_discovery_task,
                     self._sync_request_listen_task, self._sync_request_task,
                     self._auto_sync_task,
                     *self._mb_cycle_tasks, *self._lb_cycle_tasks,
                     self._upnp_renewal_task, self._address_watch_task,
                     self._relay_cap_task, self._volunteer_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.debug(f"Background task error during cleanup: {e}")

        if self._lan_discovery:
            await self._lan_discovery.stop()
        if self._upnp:
            self._upnp.close_ports()
        if self._dht_service:
            await self._dht_service.stop()
        if self._sync_server:
            await self._sync_server.stop()

    def _start_identity_proof_worker(self, cert: dict) -> None:
        if self._proof_thread is not None and self._proof_thread.is_alive():
            return
        from desktop.p2p import birth_cert, identity_proof

        def publish(state: dict) -> None:
            try:
                self._write_settings_blocking({"p2p.identity": state})
                self._notify_blocking("sautium_identity")
            except Exception as e:
                logger.debug("identity state publish failed: %s", e)
            if state.get("status") == "ready" and self._chat_client:
                # The freshly mined proof is the event the parked cert-gated
                # handshakes wait for — wake the resolver now, not in ≤15 s.
                self._chat_client.resolve_soon()

        hold = self._load_meter.mining_hold if self._load_meter else (lambda: None)
        self._proof_stop = threading.Event()
        self._proof_thread = threading.Thread(
            target=identity_proof.ensure_identity_proof,
            args=(cert, birth_cert.proof_path()),
            kwargs={"stop": self._proof_stop, "on_state": publish, "hold": hold,
                    "wait_hold": load_meter.listening.hold},
            daemon=True, name="identity-proof")
        self._proof_thread.start()

    async def _await_certificate(self, start) -> None:
        """The certificate the start did not reach (the network's authority
        unreachable then, or not answering): asked again when it may answer
        — at an event that says the internet answers again
        (_authority_may_answer), else at the failure's own deadline, twice
        as far each time (birth_cert.RETRY_FIRST_S … RETRY_LAST_S) and never
        before the wait a 429 named: what covers the authority's return
        while nothing else happens — and taken at once when the backend
        stored it (NOTIFY sautium_identity_cert: a route that asked). Then
        everything that waited on it goes (_certificate_arrived). `start`:
        the start's ask (birth_cert.Asked)."""
        from desktop.p2p import birth_cert
        loop = asyncio.get_running_loop()
        backoff = birth_cert.RETRY_FIRST_S
        self._cert_asked = loop.time()           # the start's ask
        self._failed_ask(start, backoff)
        self._cert_state = "waiting"
        cert = None
        try:
            while cert is None:
                try:
                    await asyncio.wait_for(self._cert_wake.wait(),
                                           max(0.0, self._cert_next_ask - loop.time()))
                except asyncio.TimeoutError:
                    pass
                self._cert_wake.clear()
                cert = await loop.run_in_executor(None, birth_cert.load_certificate)
                if cert is not None or loop.time() < self._cert_next_ask:
                    continue
                self._cert_asked = loop.time()
                self._cert_state, self._cert_reach_seen = "asking", False
                try:
                    asked = await _off_the_loop(birth_cert.ask_certificate)
                except Exception:
                    # Said whole, and asked again at the backoff — never at an
                    # event's floor: the authority may have answered before a
                    # write the disk refused (an antivirus' lock), which must
                    # not end the waiting for the session either
                    logger.error("identity certificate ask failed", exc_info=True)
                    asked = birth_cert.Asked(None, True)
                self._cert_state = "waiting"
                cert = asked.cert
                if cert is None:
                    backoff = min(backoff * 2, birth_cert.RETRY_LAST_S)
                    self._failed_ask(asked, backoff)
        finally:
            self._cert_state = "arriving" if cert is not None else None
        await self._certificate_arrived()

    def _failed_ask(self, asked, backoff: float) -> None:
        """The deadline a failed ask (birth_cert.Asked) sets, on the loop's
        thread. The authority's refusal is its own word: the internet
        answering says nothing new of it, so no event cuts that wait short —
        only its deadline, never before its 429's wait, or a stored
        certificate. An ask that did not reach it, with an event while it
        was out, goes again at the floor."""
        from desktop.p2p import birth_cert
        self._cert_refused = asked.answered
        wait = max(backoff, asked.retry_after or 0)
        if self._cert_reach_seen and not asked.answered:
            wait = birth_cert.REACH_FLOOR_S
        self._cert_next_ask = self._cert_asked + wait
        logger.warning(f"identity certificate unavailable — asked again in {wait:.0f} s"
                       + ("" if asked.answered else ", or sooner when the network answers"))

    def _internet_answers(self) -> None:
        """An event that says the internet answers again (the loop's thread):
        the DHT filled from nodes that answered (said once, as it starts or at
        the network's first return), the master's stream connected, the
        verdict turned reachable. What waits for it goes: the certificate and
        a DHT with an empty table here, the curated albums in the backend's
        process (NOTIFY sautium_internet, backend/seed_import)."""
        self._authority_may_answer()
        self._dht_service.network_answers()
        asyncio.get_running_loop().run_in_executor(
            None, self._notify_blocking, "sautium_internet"
        ).add_done_callback(_said_if_failed("the word that the internet answers"))

    def _authority_may_answer(self) -> None:
        """The internet answers again (_internet_answers): a certificate
        still waited for, whose last ask did not reach the authority, is
        asked at once — or, within REACH_FLOOR_S of the last ask, at its end;
        an event while an ask is out decides the next one should that ask not
        reach it."""
        if self._cert_state == "asking":
            self._cert_reach_seen = True
            return
        if self._cert_state != "waiting" or self._cert_refused:
            return
        from desktop.p2p import birth_cert
        sooner = self._cert_asked + birth_cert.REACH_FLOOR_S
        if sooner < self._cert_next_ask:
            self._cert_next_ask = sooner
            self._cert_wake.set()

    def _certificate_stored(self) -> None:
        """NOTIFY sautium_identity_cert (the loop's thread): the backend
        stored a certificate — the email's upgrade, or the one this start did
        not reach, which a route asked for."""
        if self._cert_state in ("waiting", "asking"):
            self._cert_wake.set()            # the waiter takes it from the disk
        elif self._cert_state == "arriving":
            self._cert_changed = True        # its arrival starts the worker again
        else:
            # Not awaited: the join of an Argon2 attempt holds no other
            # notice of the LISTEN loop back
            asyncio.get_running_loop().run_in_executor(
                None, self._restart_identity_proof_worker
            ).add_done_callback(_said_if_failed("identity worker restart"))

    async def _certificate_arrived(self) -> None:
        """The certificate this start did not reach is held: what waited on
        it goes, each by its own wake — the identity worker on it (its
        publish says the state to the pages; its `ready` wakes the
        handshakes parked on our identity) and the start's pickup of
        acceptances and adds, which had no certificate to sign with. Nothing
        goes once a stop has begun: the next start finds the certificate."""
        if self._proof_stopping:
            self._cert_state = None
            return
        logger.info("identity certificate held — what waited on it goes now")
        loop = asyncio.get_running_loop()
        try:
            while True:
                self._cert_changed = False
                await loop.run_in_executor(None, self._restart_identity_proof_worker)
                if not self._cert_changed:
                    break
        finally:
            self._cert_state = None             # a later word restarts the worker itself
        if self._proof_stopping:
            return
        try:
            if await self._pick_up():
                self._resolve_soon()
        except Exception as e:
            logger.warning(f"Pickup at the certificate's arrival failed: {e}")

    def _master_reachable(self, addr: tuple) -> None:
        """The master's wake stream connected (the chat client, on this
        loop): the support diagnostics resume, and the internet answers."""
        self._diag.master_reachable(addr)
        self._internet_answers()

    def _restart_identity_proof_worker(self) -> None:
        """The certificate changed under the worker (the Web UI's email
        verification, served by the backend — NOTIFY sautium_identity_cert):
        the old worker ends between two attempts, and the new one reads the
        stored certificate — an `email` one is `ready` at once, and its
        publish wakes the parked handshakes."""
        from desktop.p2p.birth_cert import load_certificate
        with self._proof_lock:
            if self._proof_stopping:
                return
            if self._proof_thread is not None:
                self._proof_stop.set()
                load_meter.listening.interrupt()
                self._proof_thread.join()
                self._proof_thread = None
            cert = load_certificate()
            if cert is not None:
                self._start_identity_proof_worker(cert)

    def stop(self):
        """Stop all P2P services.

        Called from the launcher thread — must NOT touch the event loop
        directly (`run_until_complete`, `close`, etc.). Anything async
        is scheduled inside the loop thread via `run_coroutine_threadsafe`,
        so `_async_main`'s `finally` block runs `_cleanup()` to completion
        and the aiohttp socket is fully released before this returns.
        """
        if not self._running and not self._loop:
            return

        logger.info("Stopping P2P manager...")

        # The proof worker exits between attempts (one ~2 GiB call at most).
        with self._proof_lock:
            self._proof_stopping = True
            if self._proof_stop is not None:
                self._proof_stop.set()
        # No pass of this process waits for the music from here on
        # (load_meter.Listening.close): each goes on to its own stop
        load_meter.listening.close()
        if self._lock_follower is not None:
            self._lock_follower.stop()
        if self._quiet_hours is not None:
            self._quiet_hours.stop()
        if self._load_meter is not None:
            self._load_meter.stop()

        # Break out of DHT bootstrap wait (sync flag, safe from any thread)
        if self._dht_service:
            self._dht_service._running = False

        # Signal _async_main to exit its wait loop. The loop thread itself
        # awaits the event and runs `_cleanup()` in its `finally` block.
        if self._loop and not self._loop.is_closed():
            async def _signal():
                if self._stop_event:
                    self._stop_event.set()

            try:
                fut = asyncio.run_coroutine_threadsafe(_signal(), self._loop)
                fut.result(timeout=2)
            except Exception as e:
                logger.warning(f"P2P stop signal failed: {e}")

        # Wait for the event-loop thread to actually exit. _async_main runs
        # `_cleanup()` (which awaits sync_server.stop / dht.stop / lan.stop)
        # before returning, so by the time the thread is dead, all sockets
        # are released.
        if self._thread:
            self._thread.join(timeout=15)
            if self._thread.is_alive():
                logger.error(
                    "P2P loop thread did not exit within 15s — "
                    "sync server socket may leak"
                )

        if self._proof_thread is not None:
            # Whole: it holds the identity folder's lock until it returns, and
            # a manager started after this one would find its worker held off
            self._proof_thread.join()
            self._proof_thread = None

        self._running = False
        self._loop = None
        self._thread = None
        logger.info("P2P manager stopped")

    # -------------------------------------------------------------------
    # P2P Sync — the walk lives in desktop/p2p/sync_walk.py (shared with
    # the Docker backend); this side only feeds it triggers.
    # -------------------------------------------------------------------

    def _request_sync(self, reason: str) -> None:
        """Queue a sync run and remember why (loop thread). Concurrent
        reasons merge into the one run the dispatcher starts next."""
        self._walk.request(reason)

    def _on_lan_peer(self, ip: str, port: int) -> None:
        """A LAN beacon (or the localhost Docker probe) found a node that
        was not there a moment ago — the cheapest source there is, one hop
        away. Sync now rather than at the next interval."""
        if self._walk.first_source:
            self._walk.first_source.set()
        self._request_sync("lan-peer")
        # A friend one hop away may be the one still waiting on a rotation
        # notice or a handshake — no reason to sit out the resolver's tick.
        if self._chat_client:
            self._chat_client.resolve_soon()

    def _dht_skip_addrs(self) -> set[str]:
        """DHT addresses that are not peers worth probing, all on our own
        external IP: this node (external_ip:announce_port), LAN peers
        through the router (same external IP — already synced one hop
        away) and UPnP-mapped Docker ports (not Sautium sync servers)."""
        skip: set[str] = set()
        ext_ip = self._upnp.external_ip if self._upnp else None
        if not ext_ip:
            return skip
        if self._dht_service:
            skip.add(f"{ext_ip}:{self._dht_service._announce_port}")
        if self._lan_discovery:
            for _lip, lport in self._lan_discovery.peers:
                skip.add(f"{ext_ip}:{lport}")
        if self._upnp:
            for ext_port, int_port in self._upnp._mapped:
                skip.add(f"{ext_ip}:{ext_port}")
                skip.add(f"{ext_ip}:{int_port}")
        return skip

    def _peer_identity(self):
        """This node as a peer CLIENT (wire format v1, desktop/p2p/peer_auth.py):
        signer, pubkey and a lazy {cert, proof} loader — the certificate and
        the mined proof can land after the client object exists. A peer's
        certificate on its /health goes to the sync server's witness record
        as a `probe` sighting, and an author's certificate a pulled payload
        carried as a `carried` one (desktop/p2p/witness.py)."""
        from desktop.node_identity import get_account_info, sign_message
        from desktop.p2p import peer_auth
        account = get_account_info()
        if not account:
            return None

        def witness(cert: dict, pubkey: str) -> None:
            server = self._sync_server
            if server is not None:
                server.witness.note(cert, "probe", pubkey)

        def carried(cert: dict, author: str, via: str) -> None:
            server = self._sync_server
            if server is not None:
                server.witness.note(cert, "carried", author, via)

        return peer_auth.PeerIdentity(pubkey=account["public_key_hex"].lower(),
                                      sign=sign_message, cert_bundle=self._cert_bundle,
                                      witness=witness, carried=carried)

    @staticmethod
    def _cert_bundle() -> Optional[dict]:
        from desktop.p2p import birth_cert
        cert = birth_cert.load_certificate()
        return {"cert": cert, "proof": birth_cert.load_proof()} if cert else None

    def _client_identity(self) -> Optional[ClientIdentity]:
        """This node's account as the chat client speaks it — read on every
        call, as the moved code read get_account_info."""
        from desktop.node_identity import get_account_info, sign_message
        account = get_account_info()
        if not account:
            return None
        return ClientIdentity(public_key_hex=account["public_key_hex"],
                              username=account["username"],
                              invite_code=account["invite_code"],
                              sign=sign_message, cert_bundle=self._cert_bundle)

    def _announce_port(self) -> int:
        """The port peers dial: the UPnP external one when mapped."""
        return ((self._upnp.get_external_port(self._http_port) if self._upnp else None)
                or self._http_port)

    def _chat_incoming(self, result: dict) -> None:
        """A message the client stored from a relay, or a history pull that
        imported: the tray hears of it; the Web UI of a relayed one."""
        if self._on_message_cb:
            self._on_message_cb(result)
        if not result.get("history_sync") and self._sync_server:
            asyncio.ensure_future(self._sync_server._wake_backend_sse())

    # ------------------------------------------------------------------
    # Master contact, relay wake stream, reachability
    # ------------------------------------------------------------------

    def _read_setting(self, key: str):
        """One user_settings value (JSONB) via the chat DB connection."""
        if not self._chat_service:
            return None
        conn = self._chat_service.db_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM user_settings WHERE key = %s",
                        (key,))
            row = cur.fetchone()
            return row[0] if row else None

    def _publish_load(self, snap: dict) -> None:
        """A band change of the load meter (its thread): the snapshot and
        the gate's kept for the Web UI's reads, and said on the load's own
        channel — the backend passes it to the screen that shows it."""
        try:
            from desktop.p2p import load_meter, pricing
            values = {"p2p.load": snap}
            gate = None
            if pricing.current() is not None:
                gate = values["p2p.gate"] = pricing.current().snapshot()
            self._write_settings_blocking(values)
            self._notify_blocking(load_meter.CHANNEL, load_meter.message(snap, gate))
        except Exception as e:
            logger.debug("load publish failed: %s", e)

    def _notify_blocking(self, channel: str, payload: str = "") -> None:
        """Fire one NOTIFY on a short-lived connection (executor-safe)."""
        conn = psycopg2.connect(self.db_dsn)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT pg_notify(%s, %s)", (channel, payload))
        finally:
            conn.close()

    def _searches_lyrics(self) -> bool:
        """Whether this node searches lyrics, as its backend's profile said
        at its start (sync_queries.SEARCHES_LYRICS_SETTING); no word, none."""
        conn = psycopg2.connect(self.db_dsn)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM user_settings WHERE key = %s",
                            (sync_queries.SEARCHES_LYRICS_SETTING,))
                row = cur.fetchone()
        finally:
            conn.close()
        return bool(row and row[0] is True)

    def _kept_quiet_hours(self) -> Optional[load_meter.Window]:
        """The quiet hours as the backend keeps them (load_meter.QUIET_SETTING),
        read on a short-lived connection: the boundary's thread reads them at
        its start and at each word of the backend's on QUIET_CHANNEL."""
        conn = psycopg2.connect(self.db_dsn)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM user_settings WHERE key = %s", (load_meter.QUIET_SETTING,))
                row = cur.fetchone()
        finally:
            conn.close()
        kept = row[0] if row else None
        return None if kept is None else load_meter.Window(kept["start"], kept["hours"], kept["zone"],
                                                           ends_by_clock=True)

    def _write_settings_blocking(self, values: dict) -> None:
        """Upsert user_settings keys on a short-lived connection — safe to
        call from an executor thread (the chat connection is not)."""
        conn = psycopg2.connect(self.db_dsn)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                for key, value in values.items():
                    cur.execute("""
                        INSERT INTO user_settings (key, value, updated_at)
                        VALUES (%s, %s::jsonb, NOW())
                        ON CONFLICT (key) DO UPDATE
                            SET value = EXCLUDED.value, updated_at = NOW()
                    """, (key, json.dumps(value)))
        finally:
            conn.close()

    async def _apply_reachability(self, status: str, _detail: str, port: Optional[int]) -> None:
        """The verdict's consumers here (the chat client holds and records
        it), each at the port it names: the DHT's own announces, the relay
        role, the directory's listing — and a certificate still waited for:
        a verdict turned reachable, at whatever port, is a peer or the
        master's call-back that reached this node over the internet."""
        if status == "reachable" and self._verdict != "reachable":
            self._internet_answers()
        self._verdict = status
        if self._volunteer is not None:
            self._volunteer.wake()
        if self._dht_service:
            self._dht_service.set_verdict(status, port)
        await self._apply_relay_role()

    def _reachable_at(self, port: int) -> bool:
        """The verdict (the chat client's) says reachable at `port`."""
        return self._chat_client is not None and self._chat_client.reachable_at(port)

    def _relays(self) -> bool:
        """Whether this node may serve as a relay: while its verdict says
        reachable at the port peers dial (the Docker node's main._relays)."""
        return self._reachable_at(self._announce_port())

    async def _relay_cap_loop(self) -> None:
        """The relay's capacity on the re-announce cadence (mirror of the
        Docker node's main._relay_cap_loop): a full relay that sees no
        other relay grows its cap, one with room in a network that has
        relays decays back, and the capability is announced only while a
        stranger could still get a slot — a full relay withdraws it. Every
        step holds what the node offers (_hold_offer): the events move it at
        once, and this is their safety net — a read the database did not
        answer is held here at the latest, not at the next event."""
        from desktop.p2p.dht_service import REANNOUNCE_INTERVAL
        while self._running:
            await asyncio.sleep(REANNOUNCE_INTERVAL)
            if not self._sync_server:
                continue
            try:
                if self._read_setting("p2p.relay_enabled") is False:
                    # Off: no slot outlives the switch — one admitted while the
                    # off notice was on its way included (as the Docker loop does).
                    self._sync_server.close_relay_clients()
                elif self._dht_service and self._relays():
                    # Every holder, not the first reply's view: off the critical
                    # path, and a lone holder's fragment would read as "no others".
                    peers = await self._dht_service.lookup_capability("relay", want_all=True)
                    self._sync_server.adapt_relay_cap(len(set(peers)) > 1)
                await self._hold_offer()
            except Exception as e:
                logger.warning(f"relay cap step failed: {e}")

    async def _apply_relay_role(self) -> None:
        """Relay role (Phase D): reachable at the port peers dial + enabled
        → serve strangers, and the DHT holds Sautium-cap:relay while there is
        room (_hold_offer); anything else → the capability withdrawn and
        foreign subscriptions closed (their clients re-register elsewhere —
        graceful degradation, no global reputation). Asked at the verdict,
        at its port's move and at the relay switch's."""
        if not self._dht_service or not self._sync_server:
            return
        # No hardware-profile gate here: the profile lives in the backend
        # process and relaying is byte-shuffling (SSE + small forwards), not
        # ML work — a torch-less node relays fine. The plan's "non-lite"
        # condition is about capability the role does not actually need.
        want = self._relays() and self._read_setting("p2p.relay_enabled") is not False
        if want:
            self._sync_server.set_client_announce_cbs(
                lambda code, key: asyncio.get_event_loop().create_task(
                    self._dht_service.announce_client(code, key)),
                self._dht_service.withdraw_client)
            self._dht_service.set_client_announcers_listener(
                self._sync_server.admissions.announced)
        else:
            for pk in list(self._sync_server._relay_clients):
                self._sync_server._wake.close(pk)
        await self._hold_offer()

    def _build_volunteer(self) -> node_hints.Volunteer:
        """This node's side of the capability directory (the Docker node's
        rule too, backend/main._build_volunteer): listed while it has an
        account, its verdict says reachable at the port peers dial, it has
        something to offer (_offer, what the DHT holds too) and its listener
        holds the port — never the master. Woken by the verdict, the dumps
        and the sharing and relay switches."""
        return node_hints.Volunteer(
            identity=self._volunteer_identity, reachable=self._reachable_at,
            port=self._announce_port, caps=self._offer, answers=self._holds_peer_port)

    @staticmethod
    def _volunteer_identity():
        from desktop.node_identity import get_account_info, sign_message
        account = get_account_info()
        return (account["public_key_hex"], sign_message) if account else None

    async def _offer(self) -> list:
        """What this node offers strangers now (node_hints.capabilities): the
        one source the directory's listing and the DHT's capability keys both
        read — off the loop, the switches' reads go to the database."""
        def read() -> list:
            return node_hints.capabilities(
                serving=self._passing_on(),
                mb_dump=bool(self._sync_server.mb_dump_version()),
                mb_slices=self.config.get("mb_slice", {}).get("serve", True),
                lb_dump=bool(self._sync_server.lb_dump_version()),
                lb_slices=self.config.get("lb_slice", {}).get("serve", True),
                relay=self._read_setting("p2p.relay_enabled") is not False)
        return await asyncio.get_running_loop().run_in_executor(None, read)

    async def _poll_pending_accepts(self):
        """The start's pickup: the acceptances of our invites, and the adds
        of our code, that came while this node was off (email_verify.pick_up
        — the same function the Friends screen and a peer's nudge run).
        Later ones come with Friends opening, or a nudge."""
        await asyncio.sleep(10)  # initial delay for network setup
        try:
            if await self._pick_up():
                self._resolve_soon()
        except Exception as e:
            logger.warning(f"Startup pickup failed: {e}")

    async def _pick_up(self) -> list:
        """One pickup at a time on this node (the start, a nudge): the
        contacts it added. A request that comes while one waits for its turn
        joins that one — it begins after the request came all the same — so
        nudges at once cost one pickup, not one each."""
        if self._pickup_waiting is None:
            self._pickup_waiting = asyncio.ensure_future(self._pickup_turn())
        return await asyncio.shield(self._pickup_waiting)

    async def _pickup_turn(self) -> list:
        try:
            async with self._pickup_lock:
                self._pickup_waiting = None        # a request from now on waits for the next turn
                return await asyncio.get_running_loop().run_in_executor(None, self._pick_up_blocking)
        finally:
            if self._pickup_waiting is asyncio.current_task():   # cancelled while it waited
                self._pickup_waiting = None

    def _pick_up_blocking(self) -> list:
        from desktop.node_identity import get_account_info, sign_message
        from desktop.p2p import birth_cert, email_verify
        account = get_account_info()
        # The Worker answers only a key it issued a certificate to.
        if not account or birth_cert.load_certificate() is None:
            return []
        import psycopg2
        conn = psycopg2.connect(self.db_dsn)
        conn.autocommit = True
        try:
            picked = email_verify.pick_up(
                conn, account["invite_code"], account["public_key_hex"], sign_message)
        finally:
            conn.close()
        if (picked["added"] or picked["requested"]) and self._sync_server:
            asyncio.run_coroutine_threadsafe(self._sync_server._wake_backend_sse(), self._loop)
        return picked["added"]

    def _resolve_soon(self) -> None:
        if self._chat_client:
            self._chat_client.resolve_soon()

                # 409 / no receipt from THIS relay — the friend may hold a
                # live stream to the next one (K relays announce it in
                # parallel), so a dead candidate is a reason to move on,
                # not to give up the batch.

    async def _listen_for_db_notifications(self):
        """LISTEN for what the backend says to the launcher's own services
        (sync_walk.listen: a channel's bug drops that channel, the loop's own
        ends it, said by its task's owner; either reported for support).

        sautium_chat wakes the chat client's pass instantly when the
        backend inserts a new outgoing message (ChatClient.chat_notes); sautium_diag (the
        diag_events insert trigger) wakes the support-report shipper, and
        sautium_diag_consent (diag_events.decide) the collection of a
        support request the person decided on.
        """
        await sync_walk.listen(self.db_dsn, (
            "sautium_chat", "sautium_diag", "sautium_diag_consent", "sautium_identity_rotated",
            "sautium_identity_cert", "sautium_relay_off", "sautium_relay_on", ASK_CHANNEL,
        ), self._db_notes, lambda: self._running, on_listening=self._db_listening,
            diag_record=self._diag_record, on_stopped=partial(self._loops_stopped.stopped, P2P_LOOP))

    def _db_listening(self) -> None:
        # The backend's ask may have come while nothing here listened
        self._loops_stopped.tell()
        if self._diag:
            self._diag.listening()
        if self._cert_state in ("waiting", "asking"):
            # A certificate stored while nothing listened (before
            # this connect, or between two) said no word here
            self._cert_wake.set()

    async def _db_notes(self, conn, notes: list) -> None:
        """One channel's notifies, each channel's work its own: a bug here
        drops the channel it serves, never another (sync_walk.listen)."""
        channel = notes[0].channel
        if channel == "sautium_chat":
            if self._chat_client:
                self._chat_client.chat_notes(notes)
            replies = replied_friends(notes)
            if replies:
                await self._ping_wake_for(conn, replies)
        elif channel in ("sautium_diag", "sautium_diag_consent"):
            if self._diag:
                self._diag.notes({channel})
        elif channel in ("sautium_relay_off", "sautium_relay_on"):
            if channel == "sautium_relay_off" and self._sync_server:
                # The owner switched relaying off: the slots held end now
                self._sync_server.close_relay_clients()
            # The role and the DHT's capability follow the switch, as the
            # directory's listing does
            asyncio.create_task(self._apply_relay_role()).add_done_callback(
                _said_if_failed("the relay role's turn at its switch"))
            if self._volunteer is not None:
                self._volunteer.wake()
        elif channel == "sautium_identity_rotated":
            if self._on_identity_rotated_cb:
                self._on_identity_rotated_cb()
        elif channel == "sautium_identity_cert":
            self._certificate_stored()
        elif channel == ASK_CHANNEL:
            self._loops_stopped.tell()

    async def _ping_wake_for(self, conn, friend_ids: set) -> None:
        """Signal the wake streams of friends a reply was just stored for —
        the ones that hold a stream here pull at once. `conn` is the LISTEN
        loop's own, idle between its waits."""
        if not self._sync_server or not self._sync_server.has_wake_streams():
            return

        def keys() -> list:
            with conn.cursor() as cur:
                cur.execute("SELECT public_key_hex FROM friends WHERE id = ANY(%s)",
                            (list(friend_ids),))
                return [r[0] for r in cur.fetchall()]

        for pubkey in await asyncio.get_event_loop().run_in_executor(None, keys):
            self._sync_server.ping_wake(pubkey)

    # -------------------------------------------------------------------
    # Sync triggers — the walk itself lives in desktop/p2p/sync_walk.py
    # -------------------------------------------------------------------

    async def _sync_notification_listener(self):
        """LISTEN for the walk's request channel plus the launcher's two
        MB-slice wakes (desktop/p2p/sync_walk.listen_notifications)."""
        await sync_walk.listen_notifications(self.db_dsn, {
            # The backend after a scan that added files, a canon run, a
            # discography/similars growth — sync now, not at the interval.
            "sautium_sync_request": lambda: self._walk.request("request"),
            # Enrichment is what MINTS phantom similars, and it runs in the
            # backend — without this the freshly minted names wait out the
            # 6-hour slice timer even with a dump peer online right now.
            "sautium_enrich_done": lambda: self._mb_cycle.request("enrich"),
            # Backend fires this when a remote MB search exhausted every
            # known source — re-probe now instead of waiting out the slice
            # timer, so the chip flips honestly.
            "sautium_mb_sources_request": lambda: asyncio.create_task(
                self._mb_cycle.refresh_sources()),
            # Imported Last.fm scrobbles wait on names only a slice can
            # place (backend/canon/scrobbles.py).
            "sautium_mb_pending": lambda: self._mb_cycle.request("scrobbles"),
            # The ListenBrainz family: the MBID set grew (a trigger on
            # artist_mbids), an artist page asked for one artist now, or
            # the backend finished/deleted the local statistics dump.
            "sautium_lb_pending": lambda: self._lb_cycle.request("pending"),
            "sautium_lb_request": lambda: self._lb_cycle.request("request"),
            "sautium_lb_sources": lambda: asyncio.create_task(
                self._dumps_changed(self._lb_cycle)),
            # The backend finished/deleted the MusicBrainz dump.
            "sautium_mb_dump": lambda: asyncio.create_task(
                self._dumps_changed(self._mb_cycle)),
            # The owner moved P2P sharing (routers/settings.put_sync_prefs).
            "sautium_sharing": lambda: asyncio.create_task(self._sharing_changed()),
            # HQPlayer here started or stopped playing (backup.PlaybackSignal)
            load_meter.LISTENING_CHANNEL: self._lock_follower.check,
            # The backend's quiet hours moved, or it started
            load_meter.QUIET_CHANNEL: self._quiet_hours.changed,
            # The backend's LISTEN for what stopped here was made (B-390)
            ASK_CHANNEL: self._loops_stopped.tell,
        }, lambda: self._running, on_listening=self._listening_again,
            diag_record=self._diag_record, on_stopped=partial(self._loops_stopped.stopped, SYNC_LOOP))

    def _listening_again(self) -> None:
        """The LISTENs are up — the first time, or after a reconnect: what was
        said while none was would be lost, so the switch and the dumps are
        read again, an artist page's request made meanwhile is asked now, and
        the backend told again what stopped here."""
        asyncio.create_task(self._sharing_changed())
        asyncio.create_task(self._dumps_changed())
        asyncio.create_task(self._lb_cycle.pages_waiting())
        self._lock_follower.check()
        self._quiet_hours.changed()
        self._loops_stopped.tell()

    def _sharing_on(self) -> bool:
        """The "P2P sharing" switch as this process reads it — the sync
        server's cached read, which the owner's move of the switch (NOTIFY
        sautium_sharing) refreshes at once: serving and every requester here
        (the walk, both slice cycles, the DHT tail) follow the one value."""
        return self._sync_server._sharing_enabled()

    def _passing_on(self) -> bool:
        """Whether this node passes on what it holds (sharing, and its second
        switch sync.pass_on): what the DHT's tail and the walk's carry follow,
        as serving does."""
        return self._sync_server._serving_enabled()

    async def _sharing_changed(self) -> None:
        """P2P sharing as it is now — at start, whenever the owner moves it,
        and whenever the notifications are listened for again: the LAN
        beacon names this node on every network it joins only while it is
        on (LANDiscovery.set_beaconing), and what it offers strangers — the
        directory's listing, the DHT's capability keys — follows. One read
        at a time, each applied before the next starts: an earlier read
        finishing later would put back what the switch said before. Turned
        back on, the walk is asked for here, after the read that saw it: the
        owner's move says only the switch's event
        (routers/settings.put_sync_prefs), and a walk asked for before this
        read would find this process's cached "off"."""
        async with self._sharing_lock:
            on, passing_on = await asyncio.get_running_loop().run_in_executor(
                None, self._sync_server.sharing_changed)
            self._lan_discovery.set_beaconing(passing_on and not self._no_listener)
            if self._volunteer is not None:
                self._volunteer.wake()
            if on and self._sharing_read is False:
                self._walk.request("sharing")
            self._sharing_read = on
        # What this node offers follows the read, in the DHT as in the listing
        await self._hold_offer()

    async def _after_walk(self):
        """What the walk just carried in may name artists canon waits on
        (MB slices) and may have brought new artist MBIDs (LB slices)."""
        self._mb_cycle.request("sync")
        self._lb_cycle.request("sync")

    async def _dumps_changed(self, cycle=None) -> None:
        """A dump job ended or a dump was deleted (the backend's, while this
        process runs — no restart): the versions are read again, /health and
        the slice routes serve what they say, what this node offers is read
        again by the DHT and the directory, and the family's slice cycle asks
        again (`cycle`: a node whose dump went asks the network)."""
        try:
            await asyncio.get_running_loop().run_in_executor(None, self._sync_server.read_dumps)
        except psycopg2.Error as e:
            logger.warning(f"dump capabilities not read (served as they were): {e}")
            return
        await self._hold_offer()
        if self._volunteer is not None:
            self._volunteer.wake()
        if cycle is not None:
            cycle.request("sources")

    async def _hold_offer(self) -> None:
        """The DHT's capability keys as what this node offers says now
        (_offer): its dumps while it passes them on, relay while its switch
        is on, it may relay (_relays: reachable at the port it names) and it
        has room. One read at a time, each applied before the next starts:
        an earlier read finishing later would put back what a switch said
        before."""
        if not self._dht_service or not self._sync_server:
            return
        async with self._offer_lock:
            try:
                offer = set(await self._offer())
            except psycopg2.Error as e:
                logger.warning(f"what this node offers was not read (the DHT holds it as it was): {e}")
                return
            if not (self._relays() and self._sync_server.relay_has_room()):
                offer.discard("relay")
            await self._dht_service.hold_offer(offer)

    # -------------------------------------------------------------------
    # MB dump slices (desktop/p2p/mb_slice_cycle.py) — the launcher's side
    # -------------------------------------------------------------------

    def _canonicalize_locally(self) -> None:
        """The MB cycle's after-import hook (executor thread): hand the
        freshly imported facts to the backend canon."""
        api = self._local_backend_api()
        result = api.canonicalize() if api else None
        if not result or not (result.get("started") or result.get("running")):
            logger.warning(f"backend canonicalize trigger failed: {result}")

    def _local_backend_api(self) -> Optional[BackendAPIClient]:
        port = self.config.get("ports", {}).get("web", 0)
        if not port:
            return None
        return BackendAPIClient(f"http://127.0.0.1:{port}")

    def _load_p2p_bans(self) -> tuple[set, set]:
        """Local ban list: (pubkeys, addr uuids). The pubkey ban is the
        anchor (proven by slice receipts); the address id catches a banned
        key returning under a fresh identity from the same place."""
        try:
            conn = psycopg2.connect(self.db_dsn)
            try:
                with conn.cursor() as cur:
                    # A key whose proof failed here is refused as a ban row
                    # is, after its row was evicted past the cap.
                    cur.execute("""SELECT pubkey, addr::text FROM p2p_node_bans
                                   UNION ALL SELECT pubkey, NULL FROM p2p_identities
                                              WHERE status = 'failed'""")
                    rows = cur.fetchall()
                return ({r[0] for r in rows if r[0]},
                        {r[1] for r in rows if r[1]})
            finally:
                conn.close()
        except Exception as e:
            logger.debug(f"Failed to load p2p bans: {e}")
            return set(), set()

    # ------------------------------------------------------------------
    # Support diagnostics (desktop/p2p/diag_worker.py)
    # ------------------------------------------------------------------

    def _diag_record(self, kind: str, detail: dict) -> None:
        """Executor-safe: one event on a short-lived connection."""
        from desktop.config_manager import get_data_dir
        from desktop.p2p import diag_events
        diag_events.record_or_spool(self.db_dsn, get_data_dir(), kind, detail)

    def _diag_identity(self) -> Optional[DiagIdentity]:
        from desktop.node_identity import get_account_info, get_private_key_raw, sign_message
        account = get_account_info()
        if not account:
            return None
        return DiagIdentity(account["public_key_hex"], sign_message, seal_with(get_private_key_raw()))

    async def _diag_collect(self, warrant: dict, granted: list, node_pubkey: str) -> bytes:
        """A bundle over the launcher's sources (config.json, its backend,
        the data folder's logs), on an executor thread."""
        from desktop import diag_bundle
        from desktop.config_manager import get_data_dir
        sources = diag_bundle.launcher_sources(self.config, get_data_dir(), extra={
            "p2p_status": self.get_status(), "reachability": self._reachability_status})
        return await asyncio.get_running_loop().run_in_executor(None, partial(
            diag_bundle.collect, db_dsn=self.db_dsn, sources=sources, warrant=warrant,
            granted=granted, node_pubkey=node_pubkey))

    def get_status(self) -> dict:
        """Get P2P status for UI display."""
        status = {
            "running": self._running,
            "http_port": self._http_port,
            "chat_available": self._chat_service is not None,
        }
        if self._dht_service:
            status.update(self._dht_service.get_dht_stats())
        return status
