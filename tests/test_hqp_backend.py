"""The HQPlayer output against a fake control port: the queue mirrored in the
URI form each file-access mode dictates, a running playlist adopted back into
queue items, drift read through HQPlayer's escapes, and the re-mirror after
HQPlayer restarts (a trial-mode Embedded stops every 30 minutes)."""

import errno
import itertools
import json
import logging
import os
import re
import selectors
import socket
import socketserver
import struct
import sys
import threading
import time
import traceback
import types
from contextlib import contextmanager
from pathlib import Path
from xml.sax.saxutils import escape

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import playback_clocks  # noqa: E402
from config import settings  # noqa: E402
from hqplayer_client import (VOLUME_FIXED, HQPlayerClient, PlaybackState,  # noqa: E402
                             RepeatMode, TrackStatus)
from playback import hqp_backend as hb  # noqa: E402
from playback import hqp_diagnostics as diag  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from playback import hqp_meter  # noqa: E402
from playback.base import PlaybackStatus  # noqa: E402
from playback import queue as queue_mod  # noqa: E402
from playback import tracker  # noqa: E402
from playback.sessions import rotate_session as _rotate_session  # noqa: E402
from playback.hqp_backend import HqpBackend  # noqa: E402
from streaming.base import StreamProvider  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import CanonicalQueue, QueueItem  # noqa: E402
# The HQPlayer and player routers bind the manager singleton as they are
# first imported: here, so they bind the process's. First imported inside a
# test, a router kept that test's manager for every test after it — the
# player router's is the one an output switch's play press reads
# (routers.settings._play_on), so an I2 run after another sent the press to a
# manager long shut down (B-172). `output` lends the player router its
# manager; the HQPlayer router's the tests set themselves
from routers import hqplayer as _hqp_router  # noqa: E402,F401
from routers import player as _player_router  # noqa: E402,F401
from streaming import service as streaming_service  # noqa: E402
from streaming.proxy import MediaProxy, stream_url  # noqa: E402

_CMD_RE = re.compile(r'<(\w+)((?:\s+[\w:]+="[^"]*")*)\s*/>')
# What only asks: answered after a build, it changes nothing
_QUESTIONS = frozenset({"Status", "State", "GetInfo", "PlaylistGet", "VolumeRange", "GetModes",
                        "GetFilters", "GetShapers", "GetRates", "MatrixListProfiles",
                        "MatrixGetProfile", "ConfigurationGet", "ConfigurationList"})
_ATTR_RE = re.compile(r'([\w:]+)="([^"]*)"')
# What changes the transport: a subscribed connection is pushed a Status after it
_TRANSPORT_PUSHES = frozenset({"Play", "Pause", "Stop", "SelectTrack", "Next", "Previous",
                               "PlaylistClear", "PlaylistAdd"})
# The lists the fake gives by default: f0…f79 and s0…s79, each at its index
_NAMED_LISTS = {"GetFilters": ("FiltersItem", "f"), "GetShapers": ("ShapersItem", "s")}
# What 6's control protocol added (memory reference_hqplayer_protocol_compat):
# the requests a fake speaking 5 does not know, and its Status readings
_SIX_REQUESTS = frozenset({"LibraryGetHash", "GetJunkFilters", "SetJunkFilter"})
_SIX_READINGS = frozenset({"apod", "output_delay", "filter_junk"})
# What Desktop 5.17.3 says of itself, its name and product as the fake's 6's
GETINFO_5 = ('<GetInfo name="fake" product="Signalyst HQPlayer Fake" '
             'version="5.17.3" platform="macOS" engine="5.36.3"/>')



def _mint_all(proxy, pairs):
    """Tokens for (query, chain) pairs, as the fetch lane's queue side mints
    them: nothing fetched until a slot wants it or a consumer waits on it."""
    return [proxy.mint(q, chain) for q, chain in pairs]


class _ReusableServer(playback_clocks.StopsAtOnce, socketserver.ThreadingTCPServer):
    # come_back() rebinds the port the box listened on before it went down.
    allow_reuse_address = True
    daemon_threads = True


class FakeHqp:
    """HQPlayer's control port as hqplayer_client speaks it: one XML element
    per command with NO newline after it, one line back per command."""

    def __init__(self, *, escape_brackets=True):
        # The clock its own times read — the silences, builds and swaps, an
        # entry's end: the `fake` fixture puts the test's clock here, so a
        # jump of the node's clock moves the fake's with it
        self.clock = time
        # The connections whose handler is at work (busy): from bytes there to
        # its wait for more, unless what it carries out is held (_holding):
        # ("turn", its ticket), ("until", a time of its clock), ("gate", an
        # Event the test holds)
        self._active: set = set()
        self._holding: dict = {}
        self.playlist: list[str] = []
        self.state = int(PlaybackState.STOPPED)
        self.track = 0
        self.position = 0.0
        # Answers that replace the normal one, by command — what a refusing
        # HQPlayer says (`<Play result="Error">Empty transport</Play>`).
        self.replies: dict[str, str] = {}
        self.escape_brackets = escape_brackets
        # The control protocol it speaks: 6, or 5 (as_5); and whether its
        # Status sends the readings the fake takes for 6's (_SIX_READINGS)
        self.protocol = 6
        self.six_readings = True
        self.commands: list[tuple] = []
        # Who sent what, as each command is carried out: (the peer port of
        # its connection, the command, its attributes) — another controller
        # on a connection of its own (test_roon_coexistence.FakeRoon) is told
        # from the node by it
        self.received: list[tuple] = []
        self._peer = threading.local()
        # Status polls after a Play during which the position stays at 0 — a
        # long filter initialising before any audio leaves.
        self.start_polls = 0
        self._starting = 0
        # PLAYING polls that still say track 0, length 0 while the metadata
        # names the entry being opened — Desktop 6.2.3's first tick after a
        # Play from stopped.
        self.opening = 0
        # HQPlayer's limiter count (<Status clips>) and the adaptive gain it
        # applies to the track (<metadata gain>); None: not reported.
        self.clips = None
        self.track_gain = None
        # Further <Status> attributes, sent as they stand — HQPlayer 6's
        # apod, output_delay and their kin.
        self.status_extra: dict[str, str] = {}
        # What its <Status active_*> says it runs: the mode, the filter, the
        # dither or modulator, the output rate.
        self.active = {"mode": "PCM", "filter": "poly-sinc-gauss-long", "shaper": "none", "rate": 705600}
        # Its <Status track_serial>, one more at each Play and at each Next
        # of its own (_end_of_track); None: not reported (HQPlayer 5)
        self.track_serial = 0
        # Every entry's length: at its end HQPlayer moves on by itself —
        # stopped on no entry for `advance_polls` status reads (the tail, the
        # next one's build), then playing the next
        self.length = 300
        self.advance_polls = 0
        self._advancing = None
        # Status polls after its own advance during which the position stays
        # at 0 while the entry sounds on the meter
        self.advance_lag_polls = 0
        # Status polls during which the position it gives stands still while
        # the entry plays on — the meter stream closed under a filter whose
        # start takes seconds — and then it gives the entry's own again
        self.held_polls = 0
        self._held_at = None
        # When its own Next at an entry's end came (time.monotonic()): the
        # tail of its output delay plays on from there (HqpMeterPort)
        self.ended_at = None
        # A Seek moves the position to its second, as HQPlayer does; unset,
        # the fake takes none (the tests that need one set it by hand)
        self.takes_seek = False
        # Status polls after a start from stopped during which it builds on
        # CUDA first, answering: stopped on no entry, its track_serial not one
        # more yet — then playing the entry, the serial one more (Desktop
        # 6.2.4, a heavy SDM filter, 2026-10-21); the entry and the polls left
        self.cuda_polls = 0
        self._cuda = None
        # Status reads after its own Next or Previous that name the new take
        # (the entry's URI, track_serial one more) with the entry before's
        # track index, position and length, still running on (Desktop 6 on
        # Windows, probed 2026-10-16); [track, position, length, reads left]
        self._transit = None
        # Status reads after a PlaylistRemove of an entry before the one it
        # reads that still give the track index from before the removal,
        # the URI already the entry's own: the shape of the answers in
        # transit above (an index that lags the entry its URI names) after
        # a removal, where it is not measured live (B-502). The link
        # scenarios draw it per seed. [the index shown, the entry it stands
        # for, reads left]: the entry moved otherwise — taken again, its own
        # Next, a clear — it is its own again
        self.removal_lag = 0
        self._lag = None
        # How it describes an entry that is a raw stream another controller
        # handed it — Roon's `http://<core>:30000/<hex>/stream.raw`, a new
        # one per track and no metadata (HQPlayer's logs under Roon quoted on
        # the Roon community, 2016–2025; HQPlayer's author, 2025-12-22: "Roon
        # doesn't pass any of the information to HQPlayer, only raw audio"):
        # song "Roon", length 0, never ended by itself — its controller ends
        # it (end_now). "uri": Status names the entry as any other; "bare":
        # it names none (hqplayerd's log: `song='Roon' uri=''`, 2024-11-24).
        # Guessed for Desktop 6.1.1 until a live run records it.
        self.raw_streams = "uri"
        # Its filter list when set (GetFilters): names in HQPlayer's order,
        # each at the index of its place — a list that moves when names are
        # inserted. And the selection State reports with it: the slots
        # SetFilter sets, reported at once (filterNx, filter1x), and
        # `filter`, the one its engine runs, which follows the Nx slot only
        # `swap_s` after the answer or the build's end (Desktop 6.3.1, the
        # lab trace of 2026-11-08: B-60)
        self.filter_names = None
        # Its configuration profiles (Settings › Configurations), by name in
        # its order, and the active one ("" for none) — ConfigurationList
        # and ConfigurationGet; None: a build that knows neither, answering
        # each with a bare OK as the fake answers any command it does not know
        self.configurations = None
        self.configuration = ""
        self.slots = {"nx": 0, "x1": 0, "running": 0}
        # What a SetFilter of `value` alone does to the 1x slot: a guess,
        # never measured — HQPlayer's control SDK leaves `value1x` out below
        # 0, and no HQPlayer was asked (B-264). "both" sets it to the Nx
        # filter too, "keeps" leaves it as it was. The node sends `value1x`
        # with every 1x slot it sets, and a test of the slots holds under
        # either guess (HQP-SLOTS-1)
        self.value_alone = "both"
        self.swap_s = 0.5
        self._swap = None
        self.mute = False
        self._down = False
        # Until when it answers nothing, on any connection — busy building a
        # setting, or its CPU taken by one it cannot keep up with — and then
        # carries out what it was sent meanwhile (silence()).
        self._silent_until = 0.0
        # Each silence's (start, end) on the clock it ends on (monotonic)
        self.silences: list[tuple] = []
        # What arrived while it answered nothing, said as each command
        # arrives, by the clock the silence ends on — never by comparing
        # stamps afterwards: the VM's wall clock is stepped by its time sync
        # (-1.3 s every 32 s on the lab's, 2026-12-04, B-261), and an arrival
        # stamped after a step back read as one inside a silence just over
        self.into_silence: list[str] = []
        # The next command of a name that sets off a build (build()).
        self._builds: dict[str, tuple] = {}
        # Seconds a command of a name takes HQPlayer's one control thread to
        # carry out, everything after it waiting its turn
        self.service: dict[str, float] = {}
        # A command of a name its control thread is held in until the test
        # lets it go (hold): busy exactly as long as the test needs it busy
        self._gates: dict[str, threading.Event] = {}
        # Parts of URIs whose PlaylistAdd it refuses — files it cannot open
        self.refuse: set = set()
        # Parts of URIs of entries it takes a Play for and stops on at once,
        # at 0 s: a rate combination it refuses ("Requested filter not
        # possible with this rate combination …, stop" in its log)
        self.refuse_play: set = set()
        # That stop rests on no entry — track 0, no URI — as Desktop 6's own
        # stop does (2026-10-31: the next Play started its first entry)
        self.rests_nowhere = False
        # Parts of URIs a PlaylistAdd of opens first: the add waits for the
        # part's Event on its own connection — every other connection served
        # meanwhile, as HQPlayer's probe of an http URI or a file on a drive
        # spinning up holds that request alone — and is carried out once it
        # is set, its client still there or not. In `probe_drops`, the
        # connection ends there instead, once: no answer, nothing carried out.
        self.probe_holds: dict = {}
        self.probe_drops: set = set()
        # The source an entry holds, by a part of its URI: (rate, DSD or not)
        # — its <metadata samplerate … sdm> while something plays, as Desktop
        # sends it, and what `cells` judges it by
        self.sources: dict[str, tuple] = {}
        # What it does at a Play onto such an entry, by its active filter and
        # output rate — cells(filter, rate, dsd, out): "stops" (refused before
        # the engine starts), "builds" (the filter built, one PLAYING read at
        # 0 s, then refused), anything else plays (Desktop 6.2.4's two
        # refusals); None: no entry is judged
        self.cells = None
        # Its log, appended as it acts (a path), in Desktop's line form
        self.log_path = None
        self._refusing = None
        # (monotonic, command) as each command ARRIVES — `commands` logs
        # them as they are carried out, after any silence, in the order they
        # arrived on whichever connection: HQPlayer's one control thread
        # works through what it was sent meanwhile. An assertion reads their
        # ORDER — `len(arrivals)` taken at the event it means. Stamped on the
        # clock `wire` and `silences` are, which no time sync steps: read
        # against a time taken before the lab VM's step back (B-261), a wall
        # stamp put an arrival up to the step after it before it (TEST-STEADY-1)
        self.arrivals: list[tuple] = []
        self._tickets = itertools.count()
        self._served = 0
        self._order = threading.Condition()
        self._lock = threading.Lock()
        self._conns: list[socket.socket] = []
        # The epoch each connection was accepted in, until its handler runs
        self._accepted: dict = {}
        # Bumped by every restart: what a dropped connection had queued into
        # the silence is gone with it, never carried out after the restart
        self._epoch = 0
        # (monotonic, connection, "in" | "out" | "close", command): what
        # each connection brought and was answered — max_outstanding reads
        # it, and a pace is read off its stamps: on the clock a pace is kept
        # on, which no time sync steps
        self.wire: list[tuple] = []
        self._conn_ids = itertools.count(1)
        # Told of each wire event as it is logged, under the lock — the
        # scenario runner's one event log
        self.on_wire = None
        # The connections that asked <Status subscribe="1"/>: each pushed a
        # Status line at every change of the transport made on any
        # connection, and at push() — HQPlayer's pushes about every half
        # second while it plays, driven by the test, never by a timer
        self._subscribed: list = []
        self._push_lock = threading.Lock()
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                with fake._lock:
                    epoch = fake._accepted.pop(self.request)
                if fake.mute or fake._down:
                    return              # a trial-stopped Embedded, or a box going down: dropped at once
                with fake._lock:
                    conn = next(fake._conn_ids)
                try:
                    self._serve(conn, epoch)
                finally:
                    with fake._lock:
                        fake._log_wire(conn, "close", None)

            def _serve(self, conn, epoch):
                fake._peer.port = self.client_address[1]
                buf = ""
                while True:
                    # At work from the moment bytes are there to the moment it
                    # waits for more with none left over (busy): the bytes leave
                    # the kernel only once it says so
                    fake._activity(conn, False)
                    try:
                        with selectors.DefaultSelector() as sel:
                            sel.register(self.request, selectors.EVENT_READ)
                            sel.select()
                        fake._activity(conn, True)
                        chunk = self.request.recv(65536)
                    except (OSError, ValueError):
                        return
                    if not chunk:
                        return
                    buf += chunk.decode("utf-8", "replace")
                    last = 0
                    for m in _CMD_RE.finditer(buf):
                        attrs = dict(_ATTR_RE.findall(m.group(2)))
                        with fake._lock:
                            fake.arrivals.append((fake.clock.monotonic(), m.group(1)))
                            if fake.clock.monotonic() < fake._silent_until:
                                fake.into_silence.append(m.group(1))
                            fake._log_wire(conn, "in", m.group(1))
                            held = [(part, ev) for part, ev in fake.probe_holds.items()
                                    if m.group(1) == "PlaylistAdd" and part in attrs.get("uri", "")]
                        for part, ev in held:
                            fake._hold(conn, ("gate", ev))
                            ev.wait(30)
                            fake._hold(conn, None)
                            with fake._lock:
                                dropped = part in fake.probe_drops
                                fake.probe_drops.discard(part)
                            if dropped:
                                return      # its connection ends unanswered, nothing carried out
                        with fake._lock:
                            built = fake._builds.pop(m.group(1), None)
                            ticket = next(fake._tickets)
                        if built is not None and built[1] == "last":
                            fake.silence(built[0])      # its own answer waits out the build
                        # What it waits for, said to the test's clock (busy, due):
                        # its turn, a silence's end, the time a command takes,
                        # a gate the test holds
                        with fake._order:
                            while fake._served != ticket:
                                fake._hold(conn, ("turn", ticket))
                                fake._order.wait()
                            while (left := fake._silent_until - fake.clock.monotonic()) > 0:
                                fake._hold(conn, ("until", fake._silent_until))
                                fake._order.wait(left)
                            fake._hold(conn, None)
                        try:
                            if fake._epoch != epoch:
                                return      # dropped by a restart: never carried out
                            done = fake.clock.monotonic() + fake.service.get(m.group(1), 0.0)
                            with fake._order:
                                while (left := done - fake.clock.monotonic()) > 0:
                                    fake._hold(conn, ("until", done))
                                    fake._order.wait(left)
                                fake._hold(conn, None)
                            gate = fake._gates.get(m.group(1))
                            if gate is not None:
                                fake._hold(conn, ("gate", gate))
                                gate.wait(60)
                                fake._hold(conn, None)
                            reply = fake._dispatch(m.group(1), attrs)
                            if built is not None and built[2]:
                                with fake._lock:
                                    fake.state = int(PlaybackState.STOPPED)
                            if reply is None:
                                return      # gone mid-conversation: the connection drops unanswered
                            # Logged before it goes: a client that reads it
                            # can ask again before this thread runs on. A
                            # subscriber is one before its answer goes, under
                            # the push lock: no change made meanwhile is lost
                            # to it, and no push lands before its answer
                            with fake._push_lock:
                                with fake._lock:
                                    fake._log_wire(conn, "out", m.group(1))
                                    if m.group(1) == "Status" and attrs.get("subscribe") == "1":
                                        fake._subscribed.append(self.request)
                                try:
                                    self.request.sendall(reply.encode() + b"\n")
                                except OSError:
                                    return
                            if m.group(1) in _TRANSPORT_PUSHES:
                                fake.push()
                            if built is not None and built[1] == "first":
                                fake.silence(built[0])      # answered, then silent while it builds
                        finally:
                            with fake._order:
                                fake._served += 1
                                fake._order.notify_all()
                        last = m.end()
                    buf = buf[last:]

        class Server(_ReusableServer):
            # A connection is taken under the fake's lock as it is accepted,
            # so a restart finds every one the box had — served, waiting for
            # its handler, or still in the kernel's queue — and resets them
            # all, as a real restart does

            def server_activate(self):
                super().server_activate()
                self.socket.setblocking(False)  # a restart may empty the queue first

            def get_request(self):
                with fake._lock:
                    request, address = self.socket.accept()
                    request.setblocking(True)
                    fake._conns.append(request)
                    fake._accepted[request] = fake._epoch
                return request, address

        self._handler, self._server = Handler, Server
        self.port = 0
        self._serve()
        # A fake made inside a test's world runs on its clock (fake_b, a
        # second box); the `fake` fixture's, made first, joins it at once
        self.world = None
        if playback_clocks.current is not None:
            self.join_world(playback_clocks.current)
        playback_clocks.FAKES.add(self)

    def join_world(self, world) -> None:
        self.world, self.clock = world, world.clock
        world.clock.told_first.append(self.jumped)

    def as_5(self, *, readings: bool = False) -> "FakeHqp":
        """HQPlayer 5's protocol, as Desktop 5.17.3 speaks it (the Mac's,
        HQP-STREAM-END-1 §30): its GetInfo names a 5 (version 5.17.3, engine
        5.36.3, its product as the 6's); the requests 6 added are not its own
        — refused, as nothing is known of 5's answer to them but that it
        carries no value (B-253); its Status names no take (track_serial)
        and, unless `readings`, none of the readings the fake takes for 6's
        (apod, output_delay, filter_junk: whether 5.17 sends them is not
        known yet). process_speed it reports (5.17 and later)."""
        self.protocol = 5
        self.six_readings = readings
        self.track_serial = None
        return self

    def hold(self, command: str):
        """The next `command` — and every one after it, on any connection —
        is carried out only once the release returned here is called (again
        is harmless): HQPlayer's one control thread busy with it meanwhile."""
        gate = self._gates[command] = threading.Event()

        def release() -> None:
            if self._gates.get(command) is gate:
                del self._gates[command]
            gate.set()
        return release

    def silence(self, seconds: float) -> None:
        self._silent_until = until = self.clock.monotonic() + seconds
        if self._swap is not None:      # its engine swaps once the build is done
            self._swap = (max(self._swap[0], until + self.swap_s), self._swap[1])
        self.silences.append((until - seconds, until))

    def _log_wire(self, conn: int, what: str, command) -> None:
        """Called under the lock."""
        self.wire.append((self.clock.monotonic(), conn, what, command))
        if what == "close":
            self._active.discard(conn)
            self._holding.pop(conn, None)
        if self.on_wire is not None:
            self.on_wire(self, conn, what, command)
        playback_clocks.pulse.beat()

    def _activity(self, conn: int, active: bool) -> None:
        with self._lock:
            (self._active.add if active else self._active.discard)(conn)
        playback_clocks.pulse.beat()

    def _hold(self, conn: int, what) -> None:
        with self._lock:
            if what is None:
                self._holding.pop(conn, None)
            else:
                self._holding[conn] = what
        playback_clocks.pulse.beat()

    def busy(self):
        """At work (playback_clocks.World.busy): a command taken that it is
        carrying out — not one it holds until a time of the test's clock
        that has not come, behind another's turn, or at a gate the test
        holds — or bytes sent to it it has not read."""
        now = self.clock.monotonic()
        with self._lock:
            working = [conn for conn in self._active if not self._holds(self._holding.get(conn), now)]
            # ...and a connection the kernel took that it has not accepted yet:
            # the asker's first command may already wait in it
            conns = list(self._conns) + ([self._srv.socket] if getattr(self, "_srv", None) is not None else [])
        if working:
            return f"the fake HQPlayer carries out a command on {len(working)} connection(s)"
        with selectors.DefaultSelector() as sel:
            for c in conns:
                try:
                    sel.register(c, selectors.EVENT_READ)
                except (ValueError, OSError):
                    continue        # closed by another thread meanwhile: nothing to read
                if playback_clocks._unacked(c):
                    return "an answer of the fake HQPlayer is on its way"
            if sel.get_map() and sel.select(0):
                return "the fake HQPlayer has bytes to read"
        return None

    def _holds(self, what, now) -> bool:
        if what is None:
            return False
        kind, x = what
        if kind == "until":
            return now < x
        if kind == "turn":
            return self._served != x
        return not x.is_set()       # a gate the test holds

    def due(self):
        """When a command it holds until a time is carried out."""
        with self._lock:
            ends = [x for kind, x in self._holding.values() if kind == "until"]
        return min(ends, default=None)

    def jumped(self) -> None:
        """The test's clock jumped: a silence it brought to its end ends now."""
        with self._order:
            self._order.notify_all()

    def max_outstanding(self) -> int:
        """The most requests outstanding at once, over every connection — one
        is outstanding from its arrival until it is answered or its
        connection closes. Read in the order the events were logged (under
        the lock)."""
        with self._lock:
            wire = list(self.wire)
        open_by: dict = {}
        most = 0
        for _, conn, what, _ in wire:
            if what == "in":
                open_by[conn] = open_by.get(conn, 0) + 1
            elif what == "out":
                open_by[conn] = max(open_by.get(conn, 0) - 1, 0)
            else:
                open_by.pop(conn, None)
            most = max(most, sum(open_by.values()))
        return most

    def sent_into_silence(self) -> list:
        """What arrived while it answered nothing, its questions aside — the
        commands a client sent into a build, to be carried out after it."""
        return [c for c in self.into_silence if c not in _QUESTIONS]

    def build(self, command: str, seconds: float, *, answer: str = "first",
              stops: bool = False) -> None:
        """The next `command` sets off a build of `seconds`, its control port
        silent on every connection: answered first and silent after
        (Desktop 6.2.4), or its own answer held until the build is done
        ("last", as 6.2.3 was read). `stops`: HQPlayer is stopped once it is
        done (6.2.3 on Windows), else it plays on (6.2.4)."""
        with self._lock:
            self._builds[command] = (seconds, answer, stops)

    def _serve(self) -> None:
        self._srv = self._server(("127.0.0.1", self.port), self._handler)
        self.port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True, name="fake-hqp").start()

    def _uri_out(self, uri: str) -> str:
        if self.escape_brackets:
            uri = uri.replace("[", "%5B").replace("]", "%5D")
        return escape(uri, {'"': "&quot;"})

    def _selection(self, cmd: str, attrs: dict) -> str:
        """GetFilters, SetFilter and State over `filter_names`. Under the lock."""
        if cmd == "GetFilters":
            return "<GetFilters>" + "".join(
                f'<FiltersItem index="{i}" name="{escape(n)}" value="{100 + i}" arg="0"/>'
                for i, n in enumerate(self.filter_names)) + "</GetFilters>"
        if cmd == "SetFilter":
            nx = int(attrs["value"])
            x1 = attrs.get("value1x")
            self.slots.update(nx=nx, x1=int(x1) if x1 is not None
                              else nx if self.value_alone == "both" else self.slots["x1"])
            self._swap = (self.clock.monotonic() + self.swap_s, nx)
            return '<SetFilter result="OK"/>'
        if self._swap is not None and self.clock.monotonic() >= self._swap[0]:
            self.slots["running"], self._swap = self._swap[1], None
        sl = self.slots
        return (f'<State mode="1" filter="{sl["running"]}" filter1x="{sl["x1"]}" filterNx="{sl["nx"]}" '
                f'shaper="0" rate="0" volume="-3"/>')

    def _end_of_track(self) -> None:
        """The entry it plays ran out: its own Next — track_serial one more,
        stopped on no entry (track 0) for `advance_polls` status reads, then
        playing the next; stopped there for good on one it refuses at Play
        (refuse_play), and at the playlist's end (Desktop 6.2.4,
        2026-10-18). Under the lock."""
        nxt = self.track + 1
        if self.track_serial is not None:
            self.track_serial += 1
        self.ended_at = self.clock.monotonic()
        self.state, self.track, self.position = int(PlaybackState.STOPPED), 0, 0.0
        if nxt <= len(self.playlist) and not any(part in self.playlist[nxt - 1] for part in self.refuse_play):
            self._advancing = [nxt, self.advance_polls]

    def _raw(self) -> bool:
        """Does it read a raw stream another controller handed it
        (raw_streams)? Under the lock."""
        return 1 <= self.track <= len(self.playlist) and self.playlist[self.track - 1].endswith("/stream.raw")

    def end_now(self) -> None:
        """The entry it plays ends now, whatever its Status says of the
        position — a short one whose position its Status kept at 0."""
        with self._lock:
            self._end_of_track()

    def _took(self) -> None:
        """A Play or a jump took an entry: track_serial one more. Under the lock."""
        self._advancing = self._lag = None
        if self.track_serial is not None:
            self.track_serial += 1

    def _stops_if_refused(self) -> None:
        """The entry a Play went to is one it refuses at Play (refuse_play):
        stopped on at once — resting on no entry where `rests_nowhere` — or
        one its `cells` refuse: stopped on at once, or after one PLAYING read
        of the filter it built. Under the lock."""
        self._refusing = None
        if not 1 <= self.track <= len(self.playlist):
            return
        if any(part in self.playlist[self.track - 1] for part in self.refuse_play):
            self.state = int(PlaybackState.STOPPED)
            self.position = 0.0
            if self.rests_nowhere:
                self.track = 0
            return
        src = self._source()
        if self.cells is None or src is None:
            return
        rate, dsd = src
        # the rate its engine takes in: a DSD64 track's 176.4 kHz (Desktop 6.2.4's log)
        took, out = rate // 16 if dsd else rate, self.active["rate"]
        did = self.cells(self.active["filter"], rate, dsd, out)
        if did == "stops":
            self.state, self.position = int(PlaybackState.STOPPED), 0.0
            self._log(f"Requested filter not possible with this rate combination {took}/{out}, stop",
                      "Stop request (tail)")
        elif did == "builds":
            self._refusing = 1
            self._log(f"Rate: {took}, block size: 8192, frame size: 32768",
                      f"Playback engine ratio: {out / took:g}", f"Filter: {self.active['filter']}",
                      "clHQPlayerEngine::Execute(): lInRate > lOutRate", "Stop request (reset)")
        else:
            self._log(f"Rate: {took}, block size: 8192, frame size: 32768",
                      f"Playback engine ratio: {out / took:g}", f"Filter: {self.active['filter']}")

    def _source(self):
        """The source of the entry it reads (sources), or None. Under the lock."""
        uri = self.playlist[self.track - 1] if 1 <= self.track <= len(self.playlist) else ""
        return next((src for part, src in self.sources.items() if part in uri), None)

    def _log(self, *lines: str) -> None:
        if self.log_path is not None:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.writelines(f"I 2001/05/06 10:00:01 {line}\n" for line in lines)

    def _dispatch(self, cmd: str, attrs: dict) -> str:
        with self._lock:
            self.commands.append((cmd, attrs))
            self.received.append((getattr(self._peer, "port", None), cmd, attrs))
            if cmd in self.replies:
                return self.replies[cmd]
            if self.protocol < 6 and cmd in _SIX_REQUESTS:
                return f'<{cmd} result="Error"/>'
            if self.filter_names is not None and cmd in ("GetFilters", "SetFilter", "State"):
                return self._selection(cmd, attrs)
            if cmd in _NAMED_LISTS:
                # Every index a test sends, named: a DSP change names the
                # filter and the shaper, and sends the index listed for it
                item, prefix = _NAMED_LISTS[cmd]
                return (f"<{cmd}>" + "".join(f'<{item} index="{i}" name="{prefix}{i}" value="{i}" arg="0"/>'
                                             for i in range(80)) + f"</{cmd}>")
            if cmd == "Status":
                opening = self.state == int(PlaybackState.PLAYING) and self.opening > 0
                if self._cuda is not None:
                    if self._cuda[1] > 0:
                        self._cuda[1] -= 1
                    else:
                        self.track, self._cuda = self._cuda[0], None
                        self._took()
                        self.state, self.position = int(PlaybackState.PLAYING), 0.0
                        self._starting = self.start_polls
                elif self._advancing is not None:
                    if self._advancing[1] > 0:
                        self._advancing[1] -= 1
                    else:
                        self.state, self.track = int(PlaybackState.PLAYING), self._advancing[0]
                        self._advancing = None
                        self._starting = self.advance_lag_polls
                elif opening:
                    self.opening -= 1
                elif self.state == int(PlaybackState.PLAYING):
                    if self._refusing is not None:
                        # the one PLAYING read of a filter it built, then its refusal
                        if self._refusing:
                            self._refusing -= 1
                        else:
                            self._refusing = None
                            self.state, self.position = int(PlaybackState.STOPPED), 0.0
                    elif self._starting:
                        self._starting -= 1
                    else:
                        self.position += 1.0
                        if self.position >= self.length and not self._raw():
                            self._end_of_track()
                shown = self.position
                if self.held_polls > 0 and self.state == int(PlaybackState.PLAYING):
                    self.held_polls -= 1
                    if self._held_at is None:
                        self._held_at = self.position
                    shown = self._held_at
                else:
                    self._held_at = None
                # The entry it reads, named as its playlist names it (Desktop
                # 6.2.3 sends it to an unauthenticated client).
                raw = self._raw()
                uri = (f' uri="{self._uri_out(self.playlist[self.track - 1])}"'
                       if 1 <= self.track <= len(self.playlist)
                       and not (raw and self.raw_streams == "bare") else "")
                src = self._source()
                if src is not None and self.state != int(PlaybackState.STOPPED):
                    uri += (f' samplerate="{src[0]}" bits="{1 if src[1] else 24}" channels="2" '
                            f'sdm="{int(src[1])}"')
                track, length = (0, 0) if opening else (self.track, 0 if raw else self.length)
                if self._lag is not None:
                    if (self._lag[1] == self.track and not opening
                            and self.state in (int(PlaybackState.PLAYING), int(PlaybackState.PAUSED))):
                        track = self._lag[0]
                        self._lag[2] -= 1
                    if self._lag[1] != self.track or self._lag[2] <= 0 or track != self._lag[0]:
                        self._lag = None
                if self._transit is not None:
                    track, shown, length = self._transit[:3]
                    self._transit[1] += 0.1
                    self._transit[3] -= 1
                    if self._transit[3] <= 0:
                        self._transit = None
                tags = ('artist="" album="" song="Roon"' if raw
                        else 'artist="Fake artist" album="Fake album" song="Fake song"')
                clips = f' clips="{self.clips}"' if self.clips is not None else ""
                extra = "".join(f' {k}="{v}"' for k, v in self.status_extra.items()
                                if self.six_readings or k not in _SIX_READINGS)
                if self.track_serial is not None:
                    extra += f' track_serial="{self.track_serial}"'
                # The entry it truly reads, whatever place it gives: no
                # client reads it — the link scenarios' oracle does
                extra += f' true_track="{self.track}"'
                return (f'<Status state="{self.state}" track="{track}" '
                        f'position="{shown}" length="{length}" volume="-3"{clips} '
                        f'tracks_total="{len(self.playlist)}" process_speed="1.6" '
                        f'input_fill="0.9" output_fill="0.9" active_mode="{self.active["mode"]}" '
                        f'active_filter="{self.active["filter"]}" active_shaper="{self.active["shaper"]}" '
                        f'active_rate="{self.active["rate"]}"{extra}>'
                        f'<metadata {tags} genre=""{uri}'
                        + (f' gain="{self.track_gain}"' if self.track_gain is not None else '')
                        + '/></Status>')
            if cmd == "GetInfo" and self.protocol < 6:
                return GETINFO_5
            if cmd == "GetInfo":
                return ('<GetInfo name="fake" product="Signalyst HQPlayer Fake" '
                        'version="6" platform="Linux" engine="6.2.3"/>')
            if cmd == "ConfigurationGet" and self.configurations is not None:
                return f'<ConfigurationGet value="{escape(self.configuration, {chr(34): "&quot;"})}"/>'
            if cmd == "ConfigurationList" and self.configurations is not None:
                return (f'<ConfigurationList active="{escape(self.configuration, {chr(34): "&quot;"})}">'
                        + "".join(f'<ConfigurationItem name="{escape(n, {chr(34): "&quot;"})}"/>'
                                  for n in self.configurations) + "</ConfigurationList>")
            if cmd == "PlaylistAdd" and any(part in attrs["uri"] for part in self.refuse):
                return '<PlaylistAdd result="Error">Failed to open the file</PlaylistAdd>'
            if cmd == "PlaylistAdd":
                if attrs.get("clear") == "1":
                    self.playlist = []
                    self.track = 0
                    self._lag = None
                self.playlist.append(attrs["uri"])
                return '<PlaylistAdd result="OK"/>'
            if cmd == "PlaylistGet":
                items = "".join(f'<PlaylistItem uri="{self._uri_out(u)}">'
                                f'<metadata artist="" album="" song="" genre=""/>'
                                f'</PlaylistItem>' for u in self.playlist)
                return f"<PlaylistGet>{items}</PlaylistGet>"
            if cmd == "PlaylistClear":
                # The entry it reads stays, everything around it goes
                busy = self.state in (int(PlaybackState.PLAYING), int(PlaybackState.PAUSED))
                if busy and 1 <= self.track <= len(self.playlist):
                    self.playlist, self.track = [self.playlist[self.track - 1]], 1
                else:
                    self.playlist, self.track = [], 0
                self._lag = None
                return '<PlaylistClear result="OK"/>'
            if cmd == "PlaylistRemove":
                idx = int(attrs["index"])
                if 1 <= idx <= len(self.playlist):
                    del self.playlist[idx - 1]
                    if idx < self.track:
                        if self.removal_lag:
                            shown = (self._lag[0] if self._lag is not None
                                     and self._lag[1] == self.track else self.track)
                            self._lag = [shown, self.track - 1, self.removal_lag]
                        self.track -= 1
                    elif idx == self.track:
                        # the entry it read is gone: it stops there
                        self.state = int(PlaybackState.STOPPED)
                        self._lag = None
                        self.track = min(self.track, len(self.playlist))
                return '<PlaylistRemove result="OK"/>'
            if cmd == "Play":
                if self.playlist and self.state == int(PlaybackState.STOPPED) and self.cuda_polls:
                    if self._cuda is None:
                        self._cuda, self.track = [self.track or 1, self.cuda_polls], 0
                    return '<Play result="OK"/>'
                if self.playlist:
                    if self.state == int(PlaybackState.STOPPED):
                        self._took()
                    if self.state != int(PlaybackState.PLAYING):
                        self.position = 0.0
                        self._starting = self.start_polls
                    self.state = int(PlaybackState.PLAYING)
                    self.track = self.track or 1
                    self._stops_if_refused()
                return '<Play result="OK"/>'
            if cmd == "Stop":
                self.state, self._cuda = int(PlaybackState.STOPPED), None
                return '<Stop result="OK"/>'
            if cmd == "Seek" and self.takes_seek:
                self.position = float(attrs["position"])
                return '<Seek result="OK"/>'
            if cmd == "Pause":
                if self.state == int(PlaybackState.PLAYING):
                    self.state = int(PlaybackState.PAUSED)
                return '<Pause result="OK"/>'
            if cmd == "SelectTrack" and self.state == int(PlaybackState.STOPPED) and self.cuda_polls:
                if self.playlist:
                    self._cuda, self.track, self.position = [int(attrs["index"]), self.cuda_polls], 0, 0.0
                return '<SelectTrack result="OK"/>'
            if cmd == "SelectTrack":
                self.track = int(attrs["index"])
                self.position = 0.0
                if self.playlist:
                    self._took()
                if self.state == int(PlaybackState.STOPPED) and self.playlist:
                    # A stopped HQPlayer plays the slot it is given (its log:
                    # "GoTo 1", then "Play (1/0)"; Desktop 6.2.4).
                    self.state = int(PlaybackState.PLAYING)
                    self._starting = self.start_polls
                    self._stops_if_refused()
                return '<SelectTrack result="OK"/>'
            return f'<{cmd} result="OK"/>'

    def push(self) -> None:
        """A Status line to every subscribed connection, as HQPlayer pushes
        one: its transport as it stands."""
        with self._push_lock:
            with self._lock:
                line = (f'<Status state="{self.state}" track="{self.track}" '
                        f'position="{self.position}" tracks_total="{len(self.playlist)}"/>\n').encode()
                subscribed = list(self._subscribed)
            for sock in subscribed:
                try:
                    sock.sendall(line)
                except OSError:
                    with self._lock:
                        if sock in self._subscribed:
                            self._subscribed.remove(sock)

    def subscribers(self) -> int:
        with self._lock:
            return sum(1 for sock in self._subscribed if sock.fileno() >= 0)

    def restart(self, *, playlist_kept: bool = False) -> None:
        """What a trial-mode Embedded does every 30 min: every connection is
        dropped, the playlist, the transport and a build in progress are
        gone, the port is back. `playlist_kept`: Desktop restarted, which
        loads the playlist it saved at its exit (its `transport`)."""
        with self._lock:
            conns, self._conns = self._conns, []
            self._subscribed = []
            if not playlist_kept:
                self.playlist = []
            self.state = int(PlaybackState.STOPPED)
            self.track = 0
            self._advancing = self._cuda = self._lag = None
            if self.track_serial is not None:
                self.track_serial = 0           # counted afresh
            self._builds.clear()
            self._epoch += 1
            while True:
                try:
                    c, _ = self._srv.socket.accept()
                except OSError:
                    break           # none queued, or the port is closed
                conns.append(c)
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()
        with self._order:
            self._silent_until = 0.0
            self._order.notify_all()

    def close(self) -> None:
        """Powered off: every connection dropped, the port refuses. The port
        stops first: a client reconnecting while the server winds down got
        an answering connection that outlived the "power-off" (the long
        outage test failed about one run in eight on it)."""
        self._down = True
        self._srv.shutdown()
        self._srv.server_close()
        self.restart()

    def come_back(self) -> None:
        """Booted again on the same port — playlist and transport empty."""
        self._down = False
        self._serve()


@pytest.fixture(autouse=True)
def _queue_stays_in_memory(monkeypatch):
    """A manager here never persists its queue. The write is a timer that
    outlives the test, and db_pool opens the configured database for it: run
    in the backend container, the suite overwrote the node's player.queue and
    the next start crash-looped on "track-1" (2026-10-09)."""
    monkeypatch.setattr(PlaybackManager, "_schedule_persist", lambda self: None)


@pytest.fixture
def any_address(monkeypatch):
    """A link made here for an address of the test's own, with no node
    around it: these tests are about the dial itself. Whether an address may
    be dialled at all — chosen, registered or being probed — is
    tests/test_hqp_unchosen.py's."""
    monkeypatch.setattr(hl.HqpLink, "_may_dial", lambda self, at: True)


@pytest.fixture
def fake(monkeypatch):
    f = FakeHqp()
    f.join_world(playback_clocks.wire(monkeypatch))
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    monkeypatch.setattr(settings, "hqplayer_port", f.port)
    monkeypatch.setattr(settings, "music_library_path", "/music")
    monkeypatch.setattr(settings, "music_host_path", "E:/Music")
    # the library's folders: the one the settings name, no table asked (no database here)
    import library_root
    monkeypatch.setattr(library_root, "_rows", [])
    monkeypatch.setattr(settings, "media_proxy_advertised_host", "127.0.0.1")
    monkeypatch.setattr(streaming_service, "_proxy",
                        MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"k"))
    _fresh_links()
    # A failing run wakes the notices channel through the database.
    monkeypatch.setattr(hb, "_notify_notices", lambda: None)
    # The attach re-checks the HQPlayer library hash through the database;
    # these tests have none.
    import hqp_library
    monkeypatch.setattr(hqp_library, "request_sync", lambda host, port, first: None)
    # ...and what GetInfo said goes on the endpoint row, a benchmark the
    # process died in is put back, and one left to the owner is said — all
    # in the database.
    from playback import hqp_benchmark
    monkeypatch.setattr(hqp_library, "note_info", lambda *a, **k: None)
    monkeypatch.setattr(hqp_benchmark, "recover", lambda endpoint_id, link, **kw: None)
    monkeypatch.setattr(hqp_benchmark, "left_pending", lambda endpoint_id: False)
    # ...and so are a run left unchecked and a kept point's question, asked
    # at every tick, and a run the person's own change leaves (release)
    monkeypatch.setattr(hqp_benchmark, "unchecked_run", lambda endpoint_id: None)
    monkeypatch.setattr(hqp_benchmark, "point_pending", lambda endpoint_id: False)
    monkeypatch.setattr(hqp_benchmark, "left_by_person", lambda *a, **k: None)
    # ...and so is a comparison's (playback.hqp_ab; tests/test_hqp_ab drives both).
    from playback import hqp_ab
    monkeypatch.setattr(hqp_ab, "recover", lambda endpoint_id, link, **kw: None)
    monkeypatch.setattr(hqp_ab, "left_by_person", lambda host, port: None)
    # ...and its endpoint row: this HQPlayer's library is endpoint 7 here.
    monkeypatch.setattr(hqp_library, "endpoint_by_address", lambda host, port: {"id": 7, "name": "fake"})
    # The format of the file a queue slot opens is its library row's
    # (hqp_load.file_source): none here, as for a stream — a test that reads
    # one says it.
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "file_source", lambda opener: None)
    # The output switch re-reads every slot's copies from the database
    # (playback.substitute); here every item opens as queued.
    from playback import substitute
    monkeypatch.setattr(substitute, "native_plays",
                        lambda items, output_id, endpoint_id: [None] * len(items))
    # A start of a file that is not there has the music folder looked at
    # first (PlaybackManager._first_opens -> scanner.check_folder: the folder
    # and the catalogue read). No file exists here and there is no catalogue:
    # the look says nothing — the real one would fail on the table-less
    # session database and log it. tests/test_reach_db.py drives the real
    # look; a test of a folder that went gives its own (test_roon_coexistence).
    import scanner
    monkeypatch.setattr(scanner, "check_folder", lambda path=None, wait=False: None)
    # The playback trace is process-wide — the hand-over ledger, the attempts,
    # the failing run, a refusal's notice, the client's failures: each test
    # starts and leaves them empty, whatever order the tests run in.
    _fresh_trace()
    yield f
    f.world.clock.close()               # nothing set for later outlives the fake it talks to
    _fresh_links()
    # What the test set off ends with its links, before the stand-ins above
    # are taken away: a thread a moment from its end (a held Status let go)
    # then ran the node's real database calls — an exception in a thread, a
    # red of the next test. The fake's close took half a second and hid it.
    f.world.until(lambda: not f.world.reactions.live(f.world.parked), 5.0)
    f.close()
    _fresh_trace()
    # What the meter showed is stamped by this test's clock, which a jump
    # put ahead of the real one: a start window of a later test would read it
    with hqp_meter.meter._cond:
        hqp_meter.meter._sessions.clear()
        hqp_meter.meter._runs.clear()


# How far wall_step sets the wall clock back: past every window its tests
# judge (the longest, a six-second watch) — the lab VM's own step was 1.3 s
# every 32 s, which meets a window of up to a few seconds the same way
WALL_STEP_S = 10.0


@pytest.fixture(params=["steady", "stepped"])
def wall_step(request, monkeypatch):
    """The lab VM's time sync (B-261, 2026-12-04): CLOCK_REALTIME set back
    1.3 s every 32 s, CLOCK_MONOTONIC never. Called inside the window an
    assertion judges, "stepped" sets `time.time` back by WALL_STEP_S there
    — the test's own reading and every clock that reads it through the
    module at each call: the jump clock's `time()`, so the build's start,
    the client's send stamp and the product's own wall-clock deadlines; no
    `from time import time` binding, `datetime.now()` or PostgreSQL —
    "steady" leaves it. A mark taken by order reads the same either way,
    where a filter of wall stamps against a time taken before the step
    lost what came after it. Where the assertion is that something was NOT
    sent, "stepped" proves the mark only beside a command injected into
    the window (the old filter passed there blind); and a "stepped" run red
    where its "steady" twin is green is the product's own reading of the
    wall clock in that window, not the mark's (TEST-STEADY-1)."""
    if request.param == "steady":
        return lambda: None
    real, back = time.time, []
    monkeypatch.setattr(time, "time", lambda: real() - sum(back))
    return lambda: back.append(WALL_STEP_S)


def _fresh_trace() -> None:
    with diag._lock:
        diag._ledger.clear()
        diag._by_slot.clear()
        diag._ring.clear()
        diag._run_key = None
        diag._refused = None
    with HQPlayerClient._error_lock:
        HQPlayerClient._error_ring.clear()


def test_a_queue_handed_to_an_hqplayer_that_does_not_answer_gives_up_at_once(fake, monkeypatch,
                                                                              caplog):
    monkeypatch.setattr(hl, "COMMAND_WAIT_S", 0.3)
    fake.silence(30)
    t = time.monotonic()
    link = _link()
    with link.command():
        taken, unsent = hb._add_uris_with_retry(
            link, [f"http://127.0.0.1:1/file/t{i}" for i in range(6)], clear_first=True)
    # one try, not six tracks' — and in what it is, not a refusal: its answer
    # owed (HqpLink.owe), the rest waiting for it
    assert not any(taken) and unsent == 0 and time.monotonic() - t < 3
    assert "HQPlayer has not answered an add — 6 of 6 tracks wait for its answer" in caplog.text
    assert "refused 6 of 6" not in caplog.text


def test_a_start_of_a_file_that_is_not_there_logs_no_failed_look_here(fake, output, caplog):
    """The fixture's stand-in for the music folder's look (`fake`): a new
    queue played on a file that does not exist asks for the look, and here —
    no folder, no catalogue — it says nothing and fails nowhere. Before the
    stand-in every such start logged "Music folder look failed" at ERROR."""
    import logging
    mgr, b = output
    with caplog.at_level(logging.ERROR):
        added, _gen = mgr.replace_queue([_item("E:/Music/R/01.flac", 401)], play=True)
        assert added == 1 and _wait(lambda: fake.playlist == ["file:///E:/Music/R/01.flac"])
    assert "Music folder look failed" not in caplog.text


def _item(path, mfid, fmt="FLAC", **span):
    return QueueItem(track_id=f"track-{mfid}", media_file_id=mfid,
                     source={"kind": "file", "path": path, "format": fmt, **span},
                     title=f"Song {mfid}", artist="Artist", album="Album")


def _held(path, n, endpoint_id=7):
    """A file the HQPlayer holds in its own library (hqp_library.sync)."""
    return QueueItem(track_id=f"held-{n}", media_file_id=None,
                     source={"kind": "hqp", "path": path, "format": "FLAC", "endpoint": endpoint_id},
                     title=f"Held {n}", artist="Artist", album="Album")


def _attach(mgr):
    b = HqpBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    mgr._active = b
    b.start()
    return b


def _link() -> hl.HqpLink:
    """The selected HQPlayer's link — the fake's."""
    return hl.selected()


def _fresh_links() -> None:
    """Every link let go and the registry emptied: a test starts with none,
    and leaves no socket or waiter behind."""
    with hl._registry_lock:
        links = list(hl._links.values())
        hl._links.clear()
        hl._closed_why = None
        hl._chosen = None
    for ln in links:
        ln.close("the test is over")


def _limit(monkeypatch, seconds: float) -> None:
    """The build limit for this test — the live link's command waits too,
    which a link reads when it is made."""
    monkeypatch.setattr(hl, "BUILD_LIMIT_S", seconds)
    _link().client.waits.update(hl._command_waits())


def _stacks(threads) -> str:
    """What each thread still alive is doing — the message of a test that
    waited for it in vain."""
    frames = sys._current_frames()
    return "\n".join(f"{t.name}:\n" + "".join(traceback.format_stack(frames[t.ident]))
                     for t in threads if t.ident in frames)


def _wait(pred, timeout=10.0):
    """`pred` holds — read at each thing a fake or the node says, the
    test's clock moved through rest to the next thing due (World.until):
    `timeout` is seconds of that clock, the bound of the wait."""
    return playback_clocks.wait(pred, timeout)


def _said_spot(st):
    """The spot a status says (`resume`) as the page reads it — its slot and
    second; the item it carries for the manager (B-470) left out."""
    r = st.extra.get("resume")
    return {k: v for k, v in r.items() if k != "item"} if r is not None else None


def _poked(backend, pred, timeout=10.0) -> bool:
    """`pred` holds — after as many reads of the poller as it takes, each
    asked for now (`backend`: the HqpBackend, or what gives the one active
    now) and `pred` read once it ended; between two, `pred` is read at what
    else happens, a tenth of a second at most. A pass the test itself holds
    open is not waited out: `pred` may come true inside it. A wait that
    poked the poller from inside its own condition had every beat of the
    pass it set off poke the next: pass after pass with nothing between."""
    deadline = time.monotonic() + timeout
    now = backend if callable(backend) else (lambda: backend)
    while not pred():
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        asked = now()
        if asked._wake.at_rest():
            asked._wake.set()
        # ...or the output changed hands meanwhile: the next read is another poller's
        playback_clocks.pulse.wait(lambda: pred() or asked._wake.at_rest() or now() is not asked, left)
        if not pred():
            playback_clocks.pulse.wait(pred, playback_clocks.Pulse.UNTOLD_S)
    return True


def _mid_start(fake) -> bool:
    """A start's commands are still coming: its SelectTrack went — and
    started a stopped HQPlayer — and its Play has not (a Seek goes between
    them). A test that waits for "playing" and then changes the fake waits
    this out too: what it set would be started over by the Play."""
    sent = [c for c, _ in fake.commands if c in ("SelectTrack", "Seek", "Play", "Stop", "Pause", "Next",
                                                 "Previous", "PlaylistClear")]
    return sent[-1:] == ["SelectTrack"] or sent[-2:] == ["SelectTrack", "Seek"]


def _read_on(fake, pred, limit=10) -> bool:
    """`pred` holds — after as many status reads as it takes, `limit` at
    most, each given now: a second on the clock, one whole pass of the
    poller, what the pass set off ended (playback_clocks.World.reads). For
    what only the reads bring — "N reads later", the fake's position (it
    moves a second at each read), a window run out — where waiting for the
    poller's own next read cost a second each."""
    world = fake.world
    with world.stepping():
        for _ in range(int(limit)):
            if pred():
                return True
            world.reads(1)
    return bool(pred())


def test_attach_mirrors_the_queue_in_path_mode(fake, monkeypatch):
    from streaming import transcode
    monkeypatch.setattr(transcode, "flac_slice_path_for_file", lambda *a, **k: "/tmp/cut.flac")
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1),
                       _item("E:/Music/A/img.flac", 2, cue_start=12.5, cue_end=200.0)])
    b = _attach(mgr)
    try:
        proxy = streaming_service.get_proxy()
        tok = proxy.file_token("/music/A/img.flac", 12.5, 200.0)
        # a CUE slice rides the media proxy wherever HQPlayer runs — under the
        # stream contract, as every URL of the proxy it is handed
        assert fake.playlist == ["file:///E:/Music/A/01.flac",
                                 stream_url(f"http://127.0.0.1:0/file/{tok}")]
        assert [c for c, _ in fake.commands if c == "Stop"]   # replace stops first
    finally:
        b.shutdown()


def test_attach_streams_in_stream_mode(fake, monkeypatch):
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)   # HQPlayer elsewhere: streams
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        tok = streaming_service.get_proxy().file_token("/music/A/01.flac")
        assert fake.playlist == [stream_url(f"http://127.0.0.1:0/file/{tok}")]
    finally:
        b.shutdown()


def test_busy_attach_registers_tokens_without_touching_the_playlist(fake, monkeypatch):
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)   # HQPlayer elsewhere: streams
    proxy = streaming_service.get_proxy()
    tok = proxy.file_token("/music/A/01.flac")
    fake.playlist = [stream_url(f"http://127.0.0.1:0/file/{tok}")]
    fake.state = int(PlaybackState.PLAYING)
    fake.track = 1
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert not [c for c, _ in fake.commands if c in ("PlaylistAdd", "Stop", "PlaylistClear")]
        assert proxy.file_entry(tok).path == "/music/A/01.flac"
    finally:
        b.shutdown()


def test_a_tap_after_an_attach_that_found_another_controller_playing_takes_the_queue(
        fake, monkeypatch):
    """HQPlayer plays another controller's playlist when it is attached: the
    attach leaves it playing and judges it at once — a tap before the
    poller's first answer hands HQPlayer the queue and plays the tapped
    track, never selects into the other controller's playlist."""
    from playback import manager as manager_mod
    monkeypatch.setattr(HqpBackend, "_poll_loop", lambda self: None)    # no first answer
    fake.playlist = ["file:///Elsewhere/theirs-1.flac", "file:///Elsewhere/theirs-2.flac"]
    fake.state, fake.track = int(PlaybackState.PLAYING), 1
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert fake.playlist[0] == "file:///Elsewhere/theirs-1.flac"     # left playing
        assert b.select(2)
        assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
                     and fake.state == int(PlaybackState.PLAYING) and fake.track == 2, timeout=10)
    finally:
        b.shutdown()


# A stopped HQPlayer's own playlist at the attach (HQP-KIND-1, B-605): what
# this node did not put there is another's until a Play here
_THEIRS = ["file:///D:/His/Jazz/01.flac", "file:///D:/His/Jazz/02.flac"]
_EDITS = frozenset({"PlaylistAdd", "PlaylistRemove", "PlaylistClear", "Stop", "Play",
                    "SelectTrack", "Next", "Previous", "Seek"})


def _edits(fake) -> list:
    return [c for c, _ in fake.commands if c in _EDITS]


def _restarted(monkeypatch) -> None:
    """The node's process ends and another begins: nothing of it is
    remembered — the links, the hand-over ledger, the proxy's registry —
    but the secret its tokens are made under."""
    _fresh_links()
    _fresh_trace()
    monkeypatch.setattr(streaming_service, "_proxy",
                        MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"k"))


@pytest.mark.parametrize("protocol", [6, 5])
@pytest.mark.parametrize("held, rests", [
    (_THEIRS, 1),
    # some of ours among them — HQPlayer resting on one of those, too
    ([_THEIRS[0], "file:///E:/Music/A/02.flac"], 1),
    ([_THEIRS[0], "file:///E:/Music/A/02.flac"], 2),
    (["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac",
      _THEIRS[0]], 0),
], ids=["theirs", "some-ours", "rests-on-ours", "all-ours-and-one"])
def test_an_attach_leaves_the_playlist_somebody_put_into_a_stopped_hqplayer(
        fake, monkeypatch, protocol, held, rests):
    """Nothing is sent, whatever the queue does meanwhile, until the first
    Play here, which takes HQPlayer at the slot the queue stood on; Now
    Playing names that slot all along, never what HQPlayer rests on."""
    from playback import manager as manager_mod
    if protocol == 5:
        fake.as_5()
    fake.playlist, fake.track = list(held), rests
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    b.resume_at(2, 31.0)                        # as an output switch does (_switch_output)
    try:
        def told():
            st = mgr._latest_status
            return st.get("state"), st.get("song"), st.get("track_index"), st.get("resume")
        _polls(fake, 3)
        assert b.drift and told() == ("stopped", "Song 2", 2, {"index": 2, "position": 31})
        # The queue's words are the queue's alone: an "Add to queue" went to
        # the end of the person's playlist
        mgr.append([_item("E:/Music/N/09.flac", 9)])
        mgr.append([_item("E:/Music/N/10.flac", 10)], position="next")
        assert b.queue_clear_after_current(lambda: None)
        assert b.next()
        _polls(fake, 2)
        assert told()[:3] == ("stopped", "Song 10", 3)
        assert b.previous() and b.seek(12)
        assert fake.playlist == held and not _edits(fake)
        assert b.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2)
        assert fake.playlist == [f"file:///E:/Music/{p}.flac" for p in
                                 ("A/01", "A/02", "N/10", "A/03", "N/09")]
        assert _wait(lambda: not b.drift)
    finally:
        b.shutdown()


def test_a_queue_put_together_over_somebodys_playlist_waits_for_its_play(fake, monkeypatch):
    from playback import manager as manager_mod
    fake.playlist, fake.track = list(_THEIRS), 1
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        # no output before it stood anywhere: the queue's first slot
        assert _wait(lambda: mgr._latest_status.get("song") == "Song 1")
        mgr.replace_queue([_item("E:/Music/R/01.flac", 401)], play=False)
        _polls(fake, 2)
        assert fake.playlist == _THEIRS and not _edits(fake)
        mgr.replace_queue([_item("E:/Music/R/02.flac", 402)], play=True)
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/R/02.flac"]
                     and fake.state == int(PlaybackState.PLAYING))
    finally:
        b.shutdown()


def test_somebodys_playlist_put_there_while_the_node_runs_is_not_added_to(fake, monkeypatch):
    """The canary finds it, the spot of the attach still standing: what is
    added to the queue is the queue's alone there too."""
    from playback import manager as manager_mod
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    b.resume_at(2, 31.0)
    try:
        assert len(fake.playlist) == 3 and not b.drift
        with fake._lock:
            fake.playlist = list(_THEIRS)
            fake.commands.clear()
        assert _read_on(fake, lambda: b.drift, 3 * hb.DRIFT_CHECK_EVERY)
        mgr.append([_item("E:/Music/N/09.flac", 9)])
        _polls(fake, 2)
        assert fake.playlist == _THEIRS and not _edits(fake)
    finally:
        b.shutdown()


@pytest.mark.parametrize("protocol", [6, 5])
@pytest.mark.parametrize("streams", [False, True], ids=["by-path", "by-token"])
def test_the_nodes_own_playlist_is_known_after_a_restart(fake, monkeypatch, protocol, streams):
    """What the node left in HQPlayer is taken afresh at its next start as
    before: the list as it was left, one the queue outgrew meanwhile, and —
    streams alone, known by the address — one of an older queue."""
    if protocol == 5:
        fake.as_5()
    monkeypatch.setattr(hb, "_stream_mode", lambda: streams)
    b = _attach(_album(4))
    left = list(fake.playlist)
    assert len(left) == 4
    b.shutdown()
    queues = [_album(4), _album(6)]
    if streams:
        other = PlaybackManager()
        other.queue.replace([_item("E:/Music/B/01.flac", 21)])
        queues.append(other)
    for mgr in queues:
        _restarted(monkeypatch)
        fake.playlist = list(left)
        fake.commands.clear()
        b = _attach(mgr)
        try:
            assert not b.drift and b._stopped_at_attach
            assert _edits(fake) == ["Stop"] + ["PlaylistAdd"] * len(mgr.queue)
            assert len(fake.playlist) == len(mgr.queue)
        finally:
            b.shutdown()


def test_an_older_queue_by_path_is_the_nodes_while_it_runs_and_nobodys_after(fake, monkeypatch):
    """HQPlayer on this machine keeps the queue of before while another
    output plays the next one: picked again, it takes that one, as before.
    After a restart those files cannot be told from the person's own."""
    b = _attach(_album(3))
    left = list(fake.playlist)
    b.shutdown()
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/B/01.flac", 21)])
    b = _attach(mgr)
    assert fake.playlist == ["file:///E:/Music/B/01.flac"] and not b.drift
    b.shutdown()
    _restarted(monkeypatch)
    fake.playlist = list(left)
    fake.commands.clear()
    b = _attach(mgr)
    try:
        assert b.drift and fake.playlist == left and not _edits(fake)
    finally:
        b.shutdown()


def test_an_older_queue_by_path_is_the_nodes_after_another_hqplayer_was_driven(fake, fake_b):
    """Another HQPlayer is picked and this one picked again: its link closed
    meanwhile, and the one made afresh knows what the node left here."""
    b = _attach(_album(3))
    before = _link()
    b.shutdown()
    hl.choose("127.0.0.1", fake_b.port)
    assert before.state == "closed" and len(fake.playlist) == 3
    assert hl.choose("127.0.0.1", fake.port) is not before
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/B/01.flac", 21)])
    b = _attach(mgr)
    try:
        assert fake.playlist == ["file:///E:/Music/B/01.flac"] and not b.drift
    finally:
        b.shutdown()


def test_an_empty_hqplayer_takes_the_queue_at_the_attach(fake):
    b = _attach(_album(3))
    try:
        assert len(fake.playlist) == 3 and not b.drift and b._stopped_at_attach
    finally:
        b.shutdown()


def test_the_nodes_own_streams_are_known_at_an_address_it_had_before(fake, monkeypatch):
    """The node's address changed since (a laptop, another network): a file
    of the queue's is known by its token, made under the node's secret; a
    token of somebody else's at that same address is not."""
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    tok = streaming_service.get_proxy().file_token("/music/A/02.flac")
    before = stream_url(f"http://192.0.2.7:8830/file/{tok}")
    fake.playlist = [before]
    b = _attach(_album(2))
    try:
        assert not b.drift and len(fake.playlist) == 2
    finally:
        b.shutdown()
    fake.playlist = [before, "http://192.0.2.7:8830/file/SomebodyElsesToken00"]
    b = _attach(_album(2))
    try:
        assert b.drift and len(fake.playlist) == 2 and fake.playlist[0] == before
        # ...and ours among theirs opens, should HQPlayer's own window play it
        assert streaming_service.get_proxy().file_entry(tok) is not None
    finally:
        b.shutdown()


@pytest.mark.parametrize("own", [False, True], ids=["theirs", "ours"])
def test_a_playlist_unread_at_the_attach_is_judged_at_the_next_answer(fake, monkeypatch, own):
    """Never written over into the silence, nor added to meanwhile: the
    poller reads it and judges it as a return's. The node's own takes the
    queue then, the place an output switch kept standing."""
    from playback import manager as manager_mod
    fake.playlist, fake.track = (["file:///E:/Music/A/01.flac"] if own else list(_THEIRS)), 1
    held = list(fake.playlist)
    fake.replies["PlaylistGet"] = '<PlaylistGet result="Error">busy</PlaylistGet>'
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    b.resume_at(2, 31.0)
    try:
        mgr.append([_item("E:/Music/N/09.flac", 9)])
        _polls(fake, 2)
        assert fake.playlist == held and not _edits(fake)
        del fake.replies["PlaylistGet"]
        if own:
            assert _wait(lambda: len(fake.playlist) == 4 and not b.drift)
        else:
            assert _wait(lambda: b.drift)
            assert fake.playlist == _THEIRS and not _edits(fake)
        _polls(fake, 1)
        assert mgr._latest_status.get("resume") == {"index": 2, "position": 31}
        assert b.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2
                     and len(fake.playlist) == 4)
    finally:
        b.shutdown()


def test_somebodys_playlist_stays_theirs_once_the_queue_takes_its_files(fake, monkeypatch):
    """The files of the person's own list are the library's too: queued here
    after the attach, they made it the node's — the next track went into it,
    and a radio's start emptied it."""
    from playback import manager as manager_mod
    held = ["file:///E:/Music/L/01.flac", "file:///E:/Music/L/02.flac"]
    fake.playlist, fake.track = list(held), 1
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        mgr.append([_item("E:/Music/L/01.flac", 51), _item("E:/Music/L/02.flac", 52)])
        _polls(fake, 2 * hb.DRIFT_CHECK_EVERY)
        mgr.append([_item("E:/Music/N/09.flac", 9)])
        assert b.queue_clear_after_current(lambda: None)
        _polls(fake, 2)
        assert b.drift and fake.playlist == held and not _edits(fake)
    finally:
        b.shutdown()


def test_somebodys_playlist_stays_theirs_while_it_plays_a_file_of_the_queues(fake, monkeypatch):
    """They play their own list in HQPlayer's window, on a track the queue
    names too: what is added to the queue meanwhile is no part of it."""
    from playback import manager as manager_mod
    held = [_THEIRS[0], "file:///E:/Music/A/02.flac", _THEIRS[1]]
    fake.playlist, fake.track = list(held), 1
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 2, 5.0
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing")
        mgr.append([_item("E:/Music/N/09.flac", 9)])
        _polls(fake, 2)
        assert fake.playlist == held and not _edits(fake)
    finally:
        b.shutdown()


@pytest.mark.parametrize("held, ours", [
    ([1, 2, 3, 4, 5, 6], True),                     # as it was left
    ([1, 2, 3], True),                              # the queue has grown since
    ([4, 2, 5, 6], True),                           # a tail behind entries of before
    ([4, 2], False), ([2, 3, 5], False),            # a choice of their own from the same library
], ids=["whole", "grown", "tail", "resorted", "picked"])
def test_a_choice_from_the_queues_own_files_is_not_taken_for_the_queue(fake, held, ours):
    """A queue of the whole library names every file a person may put into
    HQPlayer: a list of the node's own starts or ends as the queue does."""
    fake.playlist = [f"file:///E:/Music/A/0{i}.flac" for i in held]
    b = _attach(_album(6))
    try:
        assert b.drift != ours and len(fake.playlist) == (6 if ours else len(held))
        assert ours or not _edits(fake)
    finally:
        b.shutdown()


def test_the_nodes_own_playlist_is_known_though_a_file_of_it_is_away_now(fake, monkeypatch):
    """One of the queue's files is gone at the restart (a disk away): a gap
    of the queue, and an entry of the node's own all the same."""
    fake.playlist = [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
    gap = HqpBackend.gap
    monkeypatch.setattr(HqpBackend, "gap", lambda self, it: (
        "its file is away" if it.media_file_id == 3 else gap(self, it)))
    b = _attach(_album(3))
    try:
        assert not b.drift and len(fake.playlist) == 2
    finally:
        b.shutdown()


@pytest.mark.parametrize("playing_through_a_restart", [False, True])
def test_a_queue_left_in_hqplayer_is_known_whichever_attachment_gave_it(
        fake, monkeypatch, playing_through_a_restart):
    """Handed over by one attachment, played on and added to under the next:
    all of it is the node's at the one after."""
    from playback import manager as manager_mod
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    b.shutdown()
    if playing_through_a_restart:
        _restarted(monkeypatch)
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 5.0
    b = _attach(mgr)
    mgr.append([_item("E:/Music/N/09.flac", 9)])
    assert _wait(lambda: len(fake.playlist) == 4)
    b.shutdown()
    with fake._lock:
        fake.state, fake.position = int(PlaybackState.STOPPED), 0.0
    other = PlaybackManager()
    other.queue.replace([_item("E:/Music/B/01.flac", 21)])
    monkeypatch.setattr(manager_mod, "manager", other)
    b = _attach(other)
    try:
        assert not b.drift and fake.playlist == ["file:///E:/Music/B/01.flac"]
    finally:
        b.shutdown()


def test_a_playlist_of_thousands_is_judged_by_each_name_once(fake, monkeypatch):
    """Entry against slot, a playlist of five thousand and a queue as long
    would hold the attach — and each canary after it — for some twenty
    seconds (0.9 s at a thousand)."""
    n = 5000
    asked = []
    names = hb._names_of
    monkeypatch.setattr(hb, "_names_of", lambda it: asked.append(1) or names(it))
    mgr = PlaybackManager()
    mgr.queue.replace([_item(f"E:/Music/B/{i:04d}.flac", i) for i in range(1, n + 1)])
    fake.playlist = [f"file:///E:/Music/B/{i:04d}.flac" for i in range(n, 1, -1)] + [_THEIRS[0]]
    b = _attach(mgr)
    try:
        assert b.drift and len(fake.playlist) == n and not _edits(fake)
        assert len(asked) <= 2 * n
    finally:
        b.shutdown()


def test_drift_is_read_through_hqplayers_escapes(fake):
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A [TR24]/01.flac", 1)])
    b = HqpBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=0, track_id="", position=0.0,
                          length=0.0, volume=-3.0)
    b._judge_mirror([{"uri": "file:///E:/Music/A%20%5BTR24%5D/01.flac"}], stopped,
                    expect=b._mirror_moves)
    assert not b.drift
    b._judge_mirror([{"uri": "file:///E:/Music/A%20%5BTR24%5D/02.flac"}], stopped,
                    expect=b._mirror_moves)
    assert b.drift
    b._in_step()
    b._judge_mirror([], stopped, expect=b._mirror_moves)
    assert b.drift


@pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.STOPPED])
def test_adopt_resolves_paths_tokens_and_foreign_uris(fake, monkeypatch, state):
    proxy = streaming_service.get_proxy()
    tok = proxy.register_file("/music/A/02.flac", "audio/flac")
    fake.playlist = ["file:///E:/Music/A/01.flac", f"http://127.0.0.1:0/file/{tok}",
                     "file:///X:/foreign.flac"]
    held = list(fake.playlist)
    fake.state = int(state)
    fake.track = 2

    def spans(spans_):
        # Every file:// path is asked about — the catalogue decides what is
        # ours; the foreign one simply has no row.
        assert sorted(spans_) == [("E:/Music/A/01.flac", None), ("E:/Music/A/02.flac", None),
                                  ("X:/foreign.flac", None)]
        return {("E:/Music/A/01.flac", None): _item("E:/Music/A/01.flac", 1),
                ("E:/Music/A/02.flac", None): _item("E:/Music/A/02.flac", 2)}
    monkeypatch.setattr(queue_mod, "items_for_file_spans", spans)
    # ...and the foreign one is held by no HQPlayer library either.
    monkeypatch.setattr(queue_mod, "items_for_hqp_paths", lambda paths, endpoint_id: {})
    mgr = PlaybackManager()
    b = _attach(mgr)
    try:
        items = mgr.queue.snapshot()
        assert [it.media_file_id for it in items] == [1, 2, None]
        assert items[2].source == {"kind": "uri", "uri": "file:///X:/foreign.flac"}
        assert fake.playlist == held and not _edits(fake)
    finally:
        b.shutdown()


def test_status_omits_hqplayers_tags_for_http_slots(fake, monkeypatch):
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)   # HQPlayer elsewhere: streams
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = HqpBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    # No entry named (a build that sends no URI): the index stands, and the
    # canary's drift makes the tick external.
    st = TrackStatus(state=PlaybackState.PLAYING, track_index=1, track_id="",
                     position=5.0, length=200.0, volume=-3.0,
                     artist="HTTP stream", album="", song="HTTP stream")
    out = b._status_of(st, b._playing(st))
    assert out.queue_index == 1 and "artist" not in out.extra and "song" not in out.extra
    monkeypatch.setattr(hb, "_stream_mode", lambda: False)
    out = b._status_of(st, b._playing(st))
    assert out.extra["artist"] == "HTTP stream"
    b._mirror = "drift"
    out = b._status_of(st, b._playing(st))
    assert out.queue_index == 0 and out.extra["source"] == "external"


def _reading_at(b, uri, track=1):
    """What _playing makes of a PLAYING tick at HQPlayer's slot `track` that
    names `uri`."""
    return b._playing(TrackStatus(state=PlaybackState.PLAYING, track_index=track, track_id="",
                                  position=3.0, length=200.0, volume=-3.0, uri=uri))


@pytest.fixture
def listens(monkeypatch):
    """The play tracker's writes and Last.fm calls, recorded instead of made."""
    writes, lastfm = [], []
    monkeypatch.setattr(tracker, "_write_listen", lambda p: writes.append(("INSERT INTO listening_history", p)))
    # The report goes: queued, the Scrobbling switch on (lastfm_scrobbles.queue reads it).
    monkeypatch.setattr(tracker, "_lastfm_report", lambda method, **kw: lastfm.append(method) or True)
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_first_play_said", True)     # the node's first listen, noted long ago
    return writes, lastfm


def _statuses_after(fake, n, count=3):
    """Has the fake answered `count` Status polls since it had `n` commands?"""
    return sum(1 for c, _ in fake.commands[n:] if c == "Status") >= count


def test_the_entry_hqplayer_reads_names_its_slot_whatever_the_index(fake):
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A [TR24]/01.flac", 1), _item("E:/Music/A [TR24]/02.flac", 2)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    # Desktop 6 names a file file://E:/… with its brackets escaped
    assert _reading_at(b, "file://E:/Music/A %5BTR24%5D/01.flac") == (1, q.item_at(1), False)
    # a mutation moved the entry before the queue committed: it is the slot it names
    assert _reading_at(b, "file://E:/Music/A %5BTR24%5D/02.flac") == (2, q.item_at(2), False)
    # an edit in HQPlayer's own window: not ours, whatever slot it sits at
    assert _reading_at(b, "file://D:/elsewhere/ref768.wav") == (0, None, True)
    # the canary's drift (a slot HQPlayer dropped, an edit elsewhere in the
    # playlist) takes no listen of ours away
    b._mirror = "drift"
    assert _reading_at(b, "file://E:/Music/A %5BTR24%5D/01.flac") == (1, q.item_at(1), False)
    # HQPlayer opening the entry (PLAYING at track 0): the slot comes with the next tick
    assert _reading_at(b, "file://E:/Music/A %5BTR24%5D/01.flac", track=0) is None


def test_a_stream_is_named_by_its_track_and_a_token_of_another_session_by_nothing(
        fake, monkeypatch):
    proxy = streaming_service.get_proxy()
    meta = {"tokP": {"track_id": "track-9", "media_file_id": None},   # a phantom's stream
            "tokM": {"track_id": None, "media_file_id": 4}}           # an m4a transcoded on play
    monkeypatch.setattr(proxy, "preview_meta", lambda token: meta.get(token))
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1),
               QueueItem(track_id="track-9", media_file_id=None,
                         source={"kind": "proxy", "token": "tokP"}, title="P", artist="X"),
               _item("E:/Music/A/04.m4a", 4, fmt="M4A")])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    ours = lambda token: proxy.url_for(token, host=b._url_host)          # noqa: E731
    assert _reading_at(b, ours("tokP"), 1) == (2, q.item_at(2), False)
    assert _reading_at(b, ours("tokM"), 3) == (3, q.item_at(3), False)
    # another node's media proxy, a NAS path: not ours, whatever the token
    assert _reading_at(b, "http://192.0.2.7:8832/preview/tokP", 2) == (0, None, True)
    assert _reading_at(b, "http://nas.invalid/music/file/x.flac", 1) == (0, None, True)
    # a token at our address this process does not know cannot say: the
    # index stands, external only while the canary says the playlist differs
    assert _reading_at(b, ours("gone"), 2) == (2, q.item_at(2), False)
    b._mirror = "drift"
    assert _reading_at(b, ours("gone"), 2) == (0, None, True)


def test_a_cue_slice_is_named_by_its_start(fake):
    proxy = streaming_service.get_proxy()
    tok = proxy.register_file("/music/A/disc.flac", "audio/flac", start=200.0, end=400.0)
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/disc.flac", 1, cue_start=0.0, cue_end=200.0),
               _item("E:/Music/A/disc.flac", 2, cue_start=200.0, cue_end=400.0)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    assert _reading_at(b, proxy.file_url(tok, host=b._url_host), 1) == (2, q.item_at(2), False)


def test_a_cue_image_whose_cut_failed_stays_with_the_slice_at_hqplayers_slot(fake, monkeypatch):
    from streaming import transcode

    def no_cut(*a, **k):
        raise RuntimeError("ffmpeg failed")
    monkeypatch.setattr(transcode, "flac_slice_path_for_file", no_cut)
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/disc.flac", 1, cue_start=0.0, cue_end=200.0),
               _item("E:/Music/A/disc.flac", 2, cue_start=200.0, cue_end=400.0)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    # every slice is handed the whole image: the ledger keeps the last one
    assert {b._uri_for(it) for it in q.snapshot()} == {"file:///E:/Music/A/disc.flac"}
    assert _reading_at(b, "file://E:/Music/A/disc.flac", 1) == (1, q.item_at(1), False)
    assert _reading_at(b, "file://E:/Music/A/disc.flac", 2) == (2, q.item_at(2), False)


def test_an_entry_started_in_hqplayers_own_window_is_external_from_its_first_tick(fake):
    # The status goes nowhere but this list: no manager, no play tracker.
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    seen = []
    b = HqpBackend(emit=lambda sender, s: seen.append(s), queue=q)
    b.start()
    try:
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.PLAYING), 1
        assert _wait(lambda: seen and seen[-1].state == "playing" and seen[-1].queue_index == 1)
        assert "source" not in seen[-1].extra and seen[-1].item is q.item_at(1)
        # the owner clears HQPlayer's playlist in its window and plays a file of their own
        with fake._lock:
            fake.playlist = ["file:///D:/elsewhere/ref768.wav"]
            fake.position = 0.0
        assert _wait(lambda: seen[-1].extra.get("source") == "external", timeout=3.0)
        assert seen[-1].queue_index == 0 and seen[-1].item is None
        # The entry said it; the canary, asked at that same answer (an entry
        # not ours read while in step), finds the playlist drifted too
        assert _wait(lambda: b.drift)
    finally:
        b.shutdown()


@pytest.mark.parametrize("theirs", [
    ["file:///D:/elsewhere/ref768.wav"],                                 # a playlist of another length
    ["file:///D:/elsewhere/a.wav", "file:///D:/elsewhere/b.wav"],        # the same length as the queue
])
def test_a_file_played_from_hqplayers_own_window_is_never_a_listen(fake, listens, theirs):
    writes, lastfm = listens
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    try:
        # past the first tick, which is a canary's: the edit lands between two
        assert _read_on(fake, lambda: _statuses_after(fake, 0, 2))
        with fake._lock:          # the owner replaces HQPlayer's playlist and plays it
            fake.playlist = list(theirs)
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 0.0
        assert _wait(lambda: mgr._latest_status.get("source") == "external", timeout=3.0)
        n = len(fake.commands)
        assert _read_on(fake, lambda: _statuses_after(fake, n))
        assert mgr._latest_status["track_index"] == 0
        assert tracker.written(10)
        assert lastfm == [] and writes == [] and tracker._play_session is None
    finally:
        b.shutdown()


def test_a_listen_cut_by_hqplayers_own_window_keeps_only_its_own_seconds(fake, listens):
    writes, lastfm = listens
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 0.0
        assert _wait(lambda: tracker._play_session is not None
                     and tracker._play_session.max_position >= 3.0)
        with fake._lock:          # their file, from the top: it outplays ours
            ours = fake.position
            fake.playlist = ["file:///D:/elsewhere/ref768.wav"]
            fake.position = 0.0
        assert _wait(lambda: tracker._play_session is None)
        assert _wait(lambda: fake.position >= ours + 3)
        assert tracker.written(10)
        rows = [p for sql, p in writes if "INSERT INTO listening_history" in sql]
        assert len(rows) == 1 and rows[0]["tid"] == "track-1"
        assert rows[0]["dur"] <= ours and not rows[0]["comp"]
        assert lastfm == ["update_now_playing"]
    finally:
        b.shutdown()


def test_a_listen_started_on_hqplayers_opening_tick_knows_the_tracks_length(fake, listens):
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert _read_on(fake, lambda: _statuses_after(fake, 0, 2))
        with fake._lock:          # Play from stopped: the first tick names the entry, track 0, length 0
            fake.state, fake.track, fake.position, fake.opening = int(PlaybackState.PLAYING), 1, 0.0, 1
        assert _wait(lambda: tracker._play_session is not None
                     and tracker._play_session.max_position >= 2.0)
        assert tracker._play_session.track_length == 300
    finally:
        b.shutdown()


def test_hqplayers_limiter_count_reaches_the_status(fake, listens):
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.PLAYING), 1
        assert _wait(lambda: mgr._latest_status.get("state") == "playing")
        assert "limited" not in mgr._latest_status          # a build that does not report it
        assert mgr._latest_status["active_mode"] == "PCM"   # the mode it runs, for the meter
        with fake._lock:
            fake.clips = 3
        assert _wait(lambda: mgr._latest_status.get("limited") == 3)
    finally:
        b.shutdown()


def test_the_rate_hqplayers_output_runs_at_reaches_the_status(fake, output):
    """B-522: the player status carries the rate HQPlayer's output runs at
    (its Status's `active_rate`) while HQPlayer says one, for the HQPlayer
    screen's Rate row: the next track, a 48 kHz source, with the fake's
    output set to 768 kHz as HQPlayer's Auto takes it from 705.6, moves it
    beside the source; a stop, the fake set to say 0 as HQPlayer does
    (Desktop 6.1.1's Status, the probe of 2026-10-11), takes it off."""
    mgr, b = output
    fake.sources.update({"A/01.flac": (44100, False), "A/02.flac": (48000, False)})
    said = lambda: (mgr._latest_status.get("src_rate"), mgr._latest_status.get("active_rate"))  # noqa: E731
    assert _wait(lambda: said() == (44100, 705600))
    with fake._lock:
        fake.track, fake.position = 2, 0.0
        fake.active.update(rate=768000)
    assert _wait(lambda: said() == (48000, 768000))
    assert b.stop()
    with fake._lock:
        fake.active.update(rate=0)
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped" and "active_rate" not in mgr._latest_status)


def _configuration_asks(fake) -> list:
    with fake._lock:
        return [c for c, _ in fake.commands if c.startswith("Configuration")]


def test_hqplayers_active_configuration_profile_rides_the_status_read_at_events_alone(fake, listens):
    """HQP-WORDS-S: the active profile's name, read at the attach and again
    when HQPlayer comes back from a restart — a profile load restarts
    Embedded's daemon — never on a tick of its own."""
    fake.configurations, fake.configuration = ["Living room", "Headphones"], "Living room"
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert _wait(lambda: mgr._latest_status.get("configuration") == "Living room")
        _polls(fake, 3)
        assert _configuration_asks(fake) == ["ConfigurationGet"]
        with fake._lock:
            fake.configuration = "Headphones"
        _polls(fake, 2)
        assert mgr._latest_status["configuration"] == "Living room"    # no event, no question
        fake.restart()
        assert _wait(lambda: mgr._latest_status.get("configuration") == "Headphones")
        assert _configuration_asks(fake) == ["ConfigurationGet"] * 2
    finally:
        b.shutdown()


def test_what_hqplayer_runs_moving_asks_for_its_configuration_profile_again(fake, listens):
    """A profile loaded in HQPlayer's own window moves what its Status says
    it runs: asked once more — never while the Status says the same."""
    fake.configurations, fake.configuration = ["A", "B"], "A"
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert _wait(lambda: mgr._latest_status.get("configuration") == "A")
        _polls(fake, 3)
        assert _configuration_asks(fake) == ["ConfigurationGet"]
        with fake._lock:
            fake.configuration = "B"
            fake.active = {**fake.active, "filter": "sinc-M", "rate": 352800}
        assert _wait(lambda: mgr._latest_status.get("configuration") == "B")
        _polls(fake, 3)
        assert _configuration_asks(fake) == ["ConfigurationGet"] * 2
    finally:
        b.shutdown()


@pytest.mark.parametrize("answer", ["refused", "unknown"])
def test_an_hqplayer_that_names_no_configuration_profile_shows_none_and_is_asked_once(fake, listens, answer):
    """Refused, or answered as a command it does not know (the fake's bare
    OK): Get, then the list's `active`, once — no status key, nothing asked
    again without an event."""
    if answer == "refused":
        for cmd in ("ConfigurationGet", "ConfigurationList"):
            fake.replies[cmd] = f'<{cmd} result="Error"/>'
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert _wait(lambda: _configuration_asks(fake) == ["ConfigurationGet", "ConfigurationList"])
        with fake._lock:
            fake.active = {**fake.active, "filter": "sinc-M"}       # an event: still not asked again
        _polls(fake, 3)
        assert "configuration" not in mgr._latest_status
        assert _configuration_asks(fake) == ["ConfigurationGet", "ConfigurationList"]
        fake.restart()                                              # back: another build may answer
        assert _wait(lambda: len(_configuration_asks(fake)) == 4)
    finally:
        b.shutdown()


def test_the_configuration_list_names_the_active_profile_where_get_names_none(fake, listens):
    fake.configurations, fake.configuration = ["Desk"], "Desk"
    fake.replies["ConfigurationGet"] = '<ConfigurationGet result="Error"/>'
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert _wait(lambda: mgr._latest_status.get("configuration") == "Desk")
    finally:
        b.shutdown()


def test_a_configuration_get_left_unanswered_asks_no_list_after_it(fake, listens, monkeypatch):
    """A Get HQPlayer leaves unanswered ends its own block alone: no miss, no
    return read into the next tick; the name held stands (HQPlayer busy at a
    start), asked at the next event — and after a second silence in a row,
    not until HQPlayer comes back (a build that ignores the call)."""
    monkeypatch.setattr(hb, "QUESTION_WAIT_S", 0.3)
    fake.configurations, fake.configuration = ["Desk"], "Desk"
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert _wait(lambda: mgr._latest_status.get("configuration") == "Desk")
        fake.service["ConfigurationGet"] = 1.0
        with fake._lock:
            fake.active = {**fake.active, "filter": "sinc-M"}
        assert _wait(lambda: _configuration_asks(fake) == ["ConfigurationGet"] * 2)
        _polls(fake, 4)
        assert _configuration_asks(fake) == ["ConfigurationGet"] * 2       # no list after a silence
        assert mgr._latest_status.get("configuration") == "Desk"            # the name held stands
        assert b._failures == 0 and mgr._latest_status.get("state") != "disconnected"
        with fake._lock:
            assert [c for c, _ in fake.commands].count("GetInfo") == 1       # no return read
            fake.active = {**fake.active, "filter": "sinc-L"}
        assert _wait(lambda: _configuration_asks(fake) == ["ConfigurationGet"] * 3)
        with fake._lock:
            fake.active = {**fake.active, "filter": "sinc-S"}
        _polls(fake, 4)
        assert _configuration_asks(fake) == ["ConfigurationGet"] * 3        # twice silent: left alone
        assert "configuration" not in mgr._latest_status                    # and nothing on a guess
    finally:
        b.shutdown()


def test_the_client_reads_the_configuration_profiles_as_hqplayer_words_them(fake, client):
    fake.configurations, fake.configuration = ['Room "A"', "Desk"], 'Room "A"'
    assert client.configuration_get() == 'Room "A"'
    assert client.configuration_list() == {"active": 'Room "A"', "names": ['Room "A"', "Desk"]}
    fake.replies["ConfigurationGet"] = '<ConfigurationGet result="Error">not authenticated</ConfigurationGet>'
    assert client.configuration_get() is None and client.refusal() == "not authenticated"
    fake.replies["ConfigurationList"] = '<Stop result="OK"/>'          # another command's answer
    assert client.configuration_list() is None


def test_the_published_near_full_scale_table_reaches_the_status_for_the_meters_arc(fake, listens, monkeypatch,
                                                                                  tmp_path):
    # DMX7EC-a at DSD128 in the synthetic atlas: not stable to full scale at HQPlayer's volume 0 dB, stable at
    # −3 dB. The node's own copy says so with its SDM release dated, and publishes nothing; nor does a file at
    # the shipped path before its release
    import hqp_atlas
    doc = json.loads(_ATLAS.read_text(encoding="utf-8"))
    cells = {"0": {"tone_dbfs": -0.5}, "-3": {"tone_dbfs": -3}}
    doc["engines"]["9.4.1"]["fullscale"]["dmx7ec-a"] = {"5644800": cells}
    dated = {**doc, "releases": {**doc["releases"], "9.4.1/sdm": "2001-05-06"}}
    (tmp_path / "overlay.json").write_text(json.dumps(dated), encoding="utf-8")
    monkeypatch.setattr(settings, "hqp_atlas_overlay", str(tmp_path / "overlay.json"))
    assert hqp_atlas.near_full_scale(hqp_atlas.read(tmp_path / "overlay.json", None), "9.4.1", "DMX7EC-a",
                                     5644800) == "advised"
    shipped = tmp_path / "shipped.json"
    monkeypatch.setattr(hqp_atlas, "SHIPPED", shipped)
    fake.replies["GetInfo"] = ('<GetInfo name="fake" product="Signalyst HQPlayer Fake" version="9" '
                               'platform="Linux" engine="9.4.1"/>')
    fake.active.update(mode="SDM (DSD)", shaper="DMX7EC-a", rate=5644800)
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    nothing = {"room": None, "modulator": "DMX7EC-a", "rate": "DSD128"}

    def said_after_a_while():
        n = len(fake.commands)
        assert _read_on(fake, lambda: _statuses_after(fake, n))
        return mgr._latest_status.get("sdm_room")

    try:
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.PLAYING), 1
        assert _wait(lambda: b.info.get("engine") == "9.4.1" and mgr._latest_status.get("state") == "playing")
        assert said_after_a_while() == nothing
        shipped.write_text(json.dumps(doc), encoding="utf-8")
        assert said_after_a_while() == nothing
        shipped.write_text(json.dumps(dated), encoding="utf-8")
        assert _wait(lambda: mgr._latest_status.get("sdm_room") == {**nothing, "room": "advised"})
        cells["0"] = {"tone_dbfs": 0}           # stable to full scale at 0 dB: the arc goes (one dict, both docs)
        shipped.write_text(json.dumps(dated), encoding="utf-8")
        assert _wait(lambda: (mgr._latest_status.get("sdm_room") or {}).get("room") == "holds")
        with fake._lock:                        # a rate the table has no cell for: the manual's arc
            fake.active.update(rate=12288000)
        assert _wait(lambda: mgr._latest_status.get("sdm_room") == {**nothing, "rate": "DSD256 (48k)"})
        with fake._lock:                        # no rate named: no word, the sheet keeps its last
            fake.active.update(rate=0)
        assert _wait(lambda: "sdm_room" not in mgr._latest_status)
        with fake._lock:                        # PCM: no modulator, nothing said
            fake.active.update(mode="PCM", shaper="DEMO-TPDF", rate=705600)
        assert said_after_a_while() is None
        assert mgr._latest_status["active_mode"] == "PCM"
    finally:
        b.shutdown()


def test_the_meter_lives_at_the_control_port_plus_one_while_attached(fake):
    from playback.hqp_meter import meter
    mgr = PlaybackManager()
    b = _attach(mgr)
    try:
        assert meter._target == ("127.0.0.1", fake.port + 1)
        # what HQPlayer applies ahead of its limiter, from every status tick
        assert _wait(lambda: meter._gain_db == -3.0)
        with fake._lock:
            fake.track_gain = -9.68
        assert _wait(lambda: meter._gain_db == pytest.approx(-12.68))
    finally:
        b.shutdown()
    assert meter._target is None
    # a late shutdown of a replaced backend leaves the newer attach standing
    newer = _attach(mgr)
    try:
        b.shutdown()
        assert meter._target == ("127.0.0.1", fake.port + 1)
    finally:
        newer.shutdown()


def test_the_item_a_status_names_keeps_its_slot_through_a_commit(fake, listens):
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2),
                       _item("E:/Music/A/03.flac", 3)])
    b = HqpBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    mgr._active = b
    playing = mgr.queue.item_at(3)
    st = PlaybackStatus(state="playing", position=10.0, length=300.0, queue_index=3, item=playing)
    mgr.queue.remove(1)           # committed after the backend looked: it is slot 2 now
    mgr._on_backend_status(b, st)
    assert mgr._latest_status["track_index"] == 2
    assert mgr._latest_status["track_id"] == "track-3"
    assert tracker._play_session.track_id == "track-3"


def test_a_mutation_in_flight_holds_the_verdict_on_an_entry_the_queue_lacks(fake):
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    with q.mutation():
        # a replace plays its first track before the queue commits it
        assert _reading_at(b, "file://E:/Music/B/01.flac") is None
        # a removal shifted HQPlayer's index first: slot 2 of this queue is
        # another item once the removal commits
        assert _reading_at(b, "file://E:/Music/A/02.flac", 1) is None
        assert _reading_at(b, "file://E:/Music/A/01.flac") == (1, q.item_at(1), False)
    assert _reading_at(b, "file://E:/Music/B/01.flac") == (0, None, True)
    assert _reading_at(b, "file://E:/Music/A/02.flac", 1) == (2, q.item_at(2), False)


def test_the_canary_gives_no_verdict_on_a_mutation_in_flight(fake, monkeypatch):
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    b.start()

    def reads(count=2):
        n = len(fake.commands)
        return _wait(lambda: sum(1 for c, _ in fake.commands[n:] if c == "PlaylistGet") >= count)
    try:
        with q.mutation():        # the manager's append: mirrored first, committed after
            with fake._lock:
                fake.playlist.append("file:///E:/Music/A/02.flac")
            assert reads() and not b.drift
            q.append([_item("E:/Music/A/02.flac", 2)])
        assert reads() and not b.drift
        with fake._lock:          # an entry nobody of ours added
            fake.playlist.append("file:///D:/elsewhere/x.wav")
        assert _wait(lambda: b.drift)
    finally:
        b.shutdown()


def test_a_slot_re_bound_under_its_listen_stays_ours(fake):
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    b._uri_for(q.item_at(1))      # handed over: the ledger names its track
    # queue_insert_next re-appends HQPlayer's own form: a track-less entry
    diag.note_add("file://E:/Music/A/01.flac", True, "OK", "")
    q.rebind(lambda items: [{"media_file_id": 5,
                             "source": {"kind": "file", "path": "E:/Music/B/01.flac",
                                        "format": "FLAC"}}], None)
    # the file left the library: the slot is another copy of its track, and
    # HQPlayer still reads the file it was handed
    assert _reading_at(b, "file://E:/Music/A/01.flac") == (1, q.item_at(1), False)


def test_a_slot_that_is_the_file_itself_is_the_entry_whatever_the_ledger_says(fake):
    handed = _item("E:/Music/A/01.flac", 1)
    q = CanonicalQueue()
    q.replace([handed])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    b._uri_for(handed)            # the ledger: track-1
    # its track left the catalogue: the slot is the file, passed through
    q.replace([QueueItem(track_id=None, media_file_id=None,
                         source={"kind": "uri", "uri": "file:///E:/Music/A/01.flac"},
                         title="01", artist="")])
    assert _reading_at(b, "file://E:/Music/A/01.flac") == (1, q.item_at(1), False)


def test_a_pass_through_entry_of_the_queue_is_ours_though_it_names_no_track(fake):
    q = CanonicalQueue()
    q.replace([QueueItem(track_id=None, media_file_id=None,      # adopted from HQPlayer's playlist
                         source={"kind": "uri", "uri": "http://elsewhere.invalid/a.flac"},
                         title="A", artist="X")])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    b._uri_for(q.item_at(1))      # handed over verbatim: the ledger holds it with no track
    assert _reading_at(b, "http://elsewhere.invalid/a.flac") == (1, q.item_at(1), False)
    assert _reading_at(b, "http://elsewhere.invalid/b.flac") == (0, None, True)


def test_both_forms_hqplayer_names_a_file_by_are_one_path():
    from hqplayer_client import uri_to_file_path
    # as handed, and as Desktop 6 reports it back: two slashes, brackets escaped
    assert (uri_to_file_path("file:///D:/ai/x [y].wav")
            == uri_to_file_path("file://D:/ai/x %5By%5D.wav") == "D:/ai/x [y].wav")


def test_a_restart_loses_the_mirror_and_hqplayer_gets_the_queue_back(fake, monkeypatch):
    """A restart drops the mirror (a trial Embedded stops every 30 minutes):
    HQPlayer, back and stopped, takes the queue afresh at its first answer —
    the play press finds it there, with no re-attach."""
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    try:
        assert len(fake.playlist) == 2
        assert b.healthy() and b.reachable()
        fake.restart()
        assert _wait(lambda: b.mirror_losses >= 1, timeout=12.0), "the return never lost the mirror"
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                               "file:///E:/Music/A/02.flac"], timeout=10.0)
        assert mgr.active is b and b.healthy()
    finally:
        b.shutdown()


def test_a_return_after_a_long_outage_also_loses_the_mirror(fake, monkeypatch):
    """The Pi was power-cycled for half a minute (live, 2026-09-27): the
    failed polls had already reset the status client, so a same-tick socket
    comparison saw no reconnect, the empty playlist passed as an external
    edit and Play landed on nothing."""
    # The breaker's wall clock is not under test: a failed tick between the
    # return and a hand reset re-armed it, and the back-off then outlasted
    # the wait (the test failed about one run in eight).
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    try:
        assert len(fake.playlist) == 2

        fake.close()
        # Not merely a failed tick: the shape that fooled it live is a failed
        # CONNECT — no connection at all while HQPlayer stays away.
        assert _wait(lambda: b._failures >= 1 and _link().client.socket is None,
                     timeout=15.0), "the outage never dropped the connection"
        fake.come_back()
        assert _poked(lambda: b, lambda: b.mirror_losses >= 1, timeout=15.0), \
            "the return never lost the mirror"
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                               "file:///E:/Music/A/02.flac"], timeout=10.0)
        assert mgr.active is b and b.healthy()
    finally:
        # A poller left running reads the NEXT test's fake.
        b.shutdown()


def test_a_return_holding_only_entries_of_ours_is_a_restart(fake, monkeypatch):
    """HQPlayer back from an outage holding entries the node gave it and none
    it did not — its own last playlist restored, an older queue of ours — is
    a restart, never another controller's playlist (ROON-COEX §6.1 P1: only
    an entry the node never gave makes it one): the mirror is lost and
    HQPlayer gets the queue back."""
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    try:
        assert len(fake.playlist) == 2
        fake.close()
        assert _wait(lambda: b._failures >= 1 and _link().client.socket is None, timeout=15.0)
        fake.playlist = ["file:///E:/Music/A/02.flac"]
        fake.come_back()
        assert _poked(lambda: b, lambda: b.mirror_losses >= 1, timeout=15.0), \
            "the return never lost the mirror"
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                               "file:///E:/Music/A/02.flac"], timeout=10.0)
        assert b._mirror != "drift"
    finally:
        b.shutdown()


@pytest.mark.parametrize("evidence", [None, "burst", "afresh"],
                         ids=["one late answer", "a burst", "a take counted afresh"])
def test_a_return_on_the_connections_hqplayer_kept_is_a_restart_only_on_a_restarts_evidence(
        fake, monkeypatch, evidence):
    """HQPlayer silent on the connections it keeps, then answering with a
    playlist that is not the queue. After a burst of polls it did not
    answer — the node said it not answering: a hang the person ended by a
    restart — or, on HQPlayer 6, with its take counted afresh (restarted
    between two polls, empty: nothing refused, nothing ended), the return
    is a restart: the mirror lost, the queue handed back. After one late
    answer it is HQPlayer slow, never restarted: a playlist of the node's
    own is judged as at any canary tick — drift, nothing sent (B-338: read
    as a restart, a mirror lost by a refusal went to a stopped HQPlayer
    with no press)."""
    _quick_polls(monkeypatch, threshold=3)
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    fake.track_serial = 2                            # two takes counted: a restart counts afresh
    b = _attach(mgr)
    try:
        queue = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac"]
        assert fake.playlist == queue
        assert _poked(lambda: b, lambda: b._serial_seen == 2)
        losses = b.mirror_losses
        release = fake.hold("Status")
        try:
            assert _wait(lambda: b._failures >= (3 if evidence == "burst" else 1), timeout=30)
            with fake._lock:
                if evidence == "afresh":
                    fake.playlist, fake.track_serial = [], 0
                else:
                    fake.playlist = queue[1:]
            k = len(fake.commands)
        finally:
            release()
        if evidence is not None:
            assert _poked(lambda: b, lambda: b.mirror_losses > losses, timeout=15.0), \
                "a return with a restart's evidence was not read as a restart"
            assert _wait(lambda: fake.playlist == queue, timeout=10.0)
        else:
            assert _poked(lambda: b, lambda: b._mirror == "drift", timeout=15.0), b._mirror
            assert b.mirror_losses == losses
            assert [c for c, _ in fake.commands[k:] if c not in _QUESTIONS] == [], fake.commands[k:]
            assert fake.playlist == queue[1:]
    finally:
        b.shutdown()


def test_an_attach_hqplayer_leaves_unanswered_reads_a_restart_at_its_first_answer(fake, monkeypatch):
    """The attach found HQPlayer silent — its Status unanswered — and left
    what it holds to the poller's first answer. That read may be a
    restart's, as before: HQPlayer stopped on a stale playlist of the
    node's own takes the queue. The poller's own late answers meanwhile —
    no restart's evidence of their own — leave it so (_verify_return)."""
    _quick_polls(monkeypatch, threshold=5)
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    queue = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac"]
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    fake.playlist = queue[1:]
    release = fake.hold("Status")
    try:
        b = _attach(mgr)
        assert b._verify_mirror and fake.playlist == queue[1:]
        assert _wait(lambda: b._failures >= 1, timeout=30)
    finally:
        release()
    try:
        assert _poked(lambda: b, lambda: fake.playlist == queue, timeout=15.0), fake.playlist
        assert b._mirror != "drift"
    finally:
        b.shutdown()


def test_reachable_needs_a_protocol_answer(fake):
    b = HqpBackend(emit=lambda *_: None, queue=PlaybackManager().queue)
    assert b.reachable()
    fake.close()
    t0 = time.monotonic()
    assert not b.reachable()
    assert time.monotonic() - t0 < 3.0


def test_held_files_mirror_as_their_own_paths_and_drift_clean(fake):
    """A file in HQPlayer's own library is opened by HQPlayer at that very
    path — no library-root remap, no proxy — and the drift canary reads it
    back as the same slot through HQPlayer's escaping of brackets."""
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1),
                       _held("/media/FLASH/Bonobo [FLAC]/01. Intro.flac", 1)])
    b = _attach(mgr)
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac",
                                 "file:///media/FLASH/Bonobo [FLAC]/01. Intro.flac"]
        with _link().asking() as c:
            playlist = c.get_playlist()
        assert playlist[1]["uri"] == "file:///media/FLASH/Bonobo %5BFLAC%5D/01. Intro.flac"
        assert b._first_divergence(playlist, mgr.queue.snapshot()) is None
        fake.playlist[1] = "file:///media/FLASH/Other/01.flac"
        with _link().asking() as c:
            playlist = c.get_playlist()
        assert b._first_divergence(playlist, mgr.queue.snapshot()) == 2
    finally:
        b.shutdown()


def test_adopt_resolves_a_held_file_by_its_path(fake, monkeypatch):
    """A playlist HQPlayer still holds after a backend restart: a file://
    slot that is no local file is looked up among the files held at this
    endpoint, by the path HQPlayer opens."""
    fake.playlist = ["file:///media/FLASH/Bonobo%20%5BFLAC%5D/01.%20Intro.flac"]
    fake.state = int(PlaybackState.PLAYING)
    fake.track = 1
    monkeypatch.setattr(queue_mod, "items_for_file_spans", lambda spans: {})

    def held(paths, endpoint_id):
        assert paths == ["/media/FLASH/Bonobo [FLAC]/01. Intro.flac"]
        assert endpoint_id == 7
        return {paths[0]: _held(paths[0], 7)}
    monkeypatch.setattr(queue_mod, "items_for_hqp_paths", held)
    mgr = PlaybackManager()
    b = _attach(mgr)
    try:
        items = mgr.queue.snapshot()
        assert [it.track_id for it in items] == ["held-7"]
        assert items[0].source["kind"] == "hqp"
        assert not [c for c, _ in fake.commands if c == "PlaylistAdd"]
    finally:
        b.shutdown()


# -- a file that left the library under the mirrored queue ----------------------
#
# PlaybackManager.rebind_files re-binds the slot in the canonical queue and
# tells the output; HQPlayer's playlist still names the gone path. The backend
# is mirrored by hand and never started: a PLAYING fake would otherwise feed
# the manager's tracker from the poller.

def _mirrored(mgr):
    b = HqpBackend(emit=lambda *_: None, queue=mgr.queue)
    snapshot = mgr.queue.snapshot()
    assert b.queue_replace(snapshot, play=False) == snapshot
    return b


def _move(mgr, slot, path, mfid):
    """What rebind_files leaves on a slot whose file moved: re-bound in place."""
    moved = mgr.queue.rebind(
        lambda items: [{"media_file_id": mfid,
                        "source": {"kind": "file", "path": path, "format": "FLAC"}}
                       if i == slot else None for i, _ in enumerate(items, start=1)],
        None)
    assert len(moved) == 1


def _album(n):
    mgr = PlaybackManager()
    mgr.queue.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in range(1, n + 1)])
    return mgr


def test_a_rebind_while_stopped_remirrors_and_resumes_at_the_slot(fake):
    mgr = _album(3)
    b = _mirrored(mgr)
    fake.track = 2                                  # stopped on slot 2
    _move(mgr, 3, "E:/Music/B/03.flac", 30)
    b.queue_changed("rebind")
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///E:/Music/B/03.flac"]
    assert b._spot_at() == (2, 0) and b.healthy()


def test_a_rebind_past_the_playing_slot_reappends_the_tail(fake):
    mgr = _album(4)
    b = _mirrored(mgr)
    fake.state, fake.track = int(PlaybackState.PLAYING), 1
    fake.commands.clear()
    _move(mgr, 3, "E:/Music/B/03.flac", 30)
    b.queue_changed("rebind")
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///E:/Music/B/03.flac", "file:///E:/Music/A/04.flac"]
    sent = [c for c, _ in fake.commands]
    assert "Stop" not in sent and "SelectTrack" not in sent   # the playing slot is never touched
    assert [a["index"] for c, a in fake.commands if c == "PlaylistRemove"] == ["3", "3"]
    assert (fake.state, fake.track) == (int(PlaybackState.PLAYING), 1)


def test_a_rebind_before_the_playing_slot_is_the_past_and_nothing_is_rebuilt(fake):
    """Until 2026-11-24 a playing HQPlayer was rebuilt around its position
    for an entry before the one it reads (Stop, the queue afresh, a start at
    its second): what it has played is the past — nothing is sent, and its
    playlist is the queue's from the entry it reads on (a tail mirror)."""
    mgr = _album(3)
    b = _mirrored(mgr)
    fake.state, fake.track = int(PlaybackState.PLAYING), 2
    fake.commands.clear()
    _move(mgr, 1, "E:/Music/B/01.flac", 10)
    b.queue_changed("rebind")
    b.queue_start()                     # the manager's, once it let the queue lock go
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///E:/Music/A/03.flac"]
    assert [c for c, _ in fake.commands if c not in _QUESTIONS] == []
    assert (fake.state, fake.track) == (int(PlaybackState.PLAYING), 2) and b._mirror == "tail"


@pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.PAUSED])
def test_a_rebind_of_the_slot_hqplayer_reads_leaves_its_entry_and_follows_behind_it(fake, state):
    """The slot HQPlayer plays, or holds paused, is re-bound to another copy
    with the one behind it: the entry it reads keeps its own end of the file
    — never stopped, never handed again (until 2026-11-24 a playing one was
    rebuilt around its position and a paused one taken afresh, stopped) —
    and the entry behind it is replaced. A tail mirror: the entry read is
    its slot's by what it names, and the canary holds it so."""
    mgr = _album(3)
    b = _mirrored(mgr)
    fake.state, fake.track = int(state), 2
    fake.commands.clear()
    _move(mgr, 2, "E:/Music/B/02.flac", 20)
    _move(mgr, 3, "E:/Music/B/03.flac", 30)
    b.queue_changed("rebind")
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///E:/Music/B/03.flac"]
    assert [c for c, _ in fake.commands if c not in _QUESTIONS] == ["PlaylistRemove", "PlaylistAdd"]
    assert (fake.state, fake.track) == (int(state), 2) and b._mirror == "tail"
    with _link().asking() as hqp:
        status, playlist = hqp.get_status(), hqp.get_playlist()
    assert b._judge_mirror(playlist, status, expect=b._mirror_moves) and b._mirror == "tail"


def test_a_rebind_leaves_a_drifted_playlist_to_the_canary(fake):
    mgr = _album(2)
    b = _mirrored(mgr)
    fake.playlist.append("file:///X:/foreign.flac")    # an edit in HQPlayer's own GUI
    fake.commands.clear()
    _move(mgr, 1, "E:/Music/B/01.flac", 10)
    b.queue_changed("rebind")
    assert [c for c, _ in fake.commands if c not in ("Status", "PlaylistGet")] == []
    assert b.healthy()


def test_a_rebind_hqplayer_cannot_follow_loses_the_mirror_until_it_answers(fake):
    mgr = _album(2)
    b = _mirrored(mgr)
    fake.close()
    _move(mgr, 1, "E:/Music/B/01.flac", 10)
    b.queue_changed("rebind")
    # HQPlayer gets the queue back once it answers again (_reconverge); the
    # output is no less healthy for it — a switch away still owes its Stop
    assert b._mirror == "lost" and b._reconverge_due and b.healthy()


# -- the playback trace (playback.hqp_diagnostics) ------------------------------------
# A backend with its status going nowhere: no manager, so no play tracker —
# a test play never writes a listen or reaches Last.fm.

@pytest.fixture
def traced(fake, monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 1.5)
    with diag._lock:
        diag._ring.clear()
        diag._ledger.clear()
        diag._by_slot.clear()
    diag._run_key = None
    HQPlayerClient._error_ring.clear()
    q = CanonicalQueue()
    # Brackets: HQPlayer reports them escaped, never as it was handed them.
    q.replace([_item("E:/Music/A [TR24]/01.flac", 1), _item("E:/Music/A [TR24]/02.flac", 2)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    b.start()
    yield b
    fake.world.settle()             # a poller reading in a loop of its own fails the test
    b.shutdown()


def _now() -> float:
    """The time by the playback modules' clock — the test's own, which its
    waits move (playback_clocks.World.until): what a tick, a status said or
    an attempt is stamped with — its monotonic reading (B-272), never the
    wall."""
    return diag.time.monotonic()


def _closed(timeout=10.0):
    assert _wait(lambda: diag.attempts(), timeout=timeout), "the attempt never closed"
    return diag.attempts()[0]


def test_a_jump_that_plays_is_judged_played(traced, fake, wall_step):
    """B-272: the attempt's window, and every moment it judges — the
    client's stamps, the poller's ticks, the meter's — are on the monotonic
    clock: a step of the wall clock after the jump went out (the lab VM's
    time sync) moves none of them, and the jump that played is judged
    played. On the wall clock its ticks fell before the jump."""
    assert traced.select(2)
    wall_step()
    a = _closed()
    assert a.intent == "select" and a.end == "window"
    assert a.verdict["code"] == "played", a.verdict
    f = a.facts
    assert f["slot"] == 2 and f["mode"] == "path" and f["proxy"] is None
    assert f["expected_uri"] == f["uri"] == "file:///E:/Music/A [TR24]/02.flac"
    assert f["playlist"]["at_slot"] == "file:///E:/Music/A %5BTR24%5D/02.flac"
    assert f["handover"]["ok"] is True and f["handover"]["title"] == "Song 2"
    assert [s["command"] for s in f["steps"]] == ["SelectTrack", "Play"]
    assert f["playlist"]["at_slot_expected"] and f["ticks"][-1]["filter"] == "poly-sinc-gauss-long"
    assert f["item"]["title"] == "Song 2"


def test_a_run_cut_short_is_put_back_only_once_hqplayer_answers(fake, monkeypatch):
    from playback import hqp_benchmark
    calls = []
    monkeypatch.setattr(hqp_benchmark, "recover",
                        lambda endpoint_id, link, **kw: calls.append(endpoint_id))
    b = _attach(PlaybackManager())
    try:
        assert calls == [7]                       # at the attach: GetInfo answered
        fake.mute = True                          # a trial-stopped Embedded: it takes every
        fake.restart()                            # connection and drops it unanswered
        assert _poked(lambda: b, lambda: b._failures >= 2, 15)
        assert calls == [7]                       # reconnected, never answered: not yet
        fake.mute = False
        assert _poked(lambda: b, lambda: len(calls) == 2, 15)
    finally:
        b.shutdown()


def test_a_run_cut_short_is_put_back_at_the_first_answer_when_getinfo_missed_the_attach(
        fake, monkeypatch):
    from playback import hqp_benchmark
    calls = []
    monkeypatch.setattr(hqp_benchmark, "recover",
                        lambda endpoint_id, link, **kw: calls.append(endpoint_id))
    fake.replies["GetInfo"] = "<Busy/>"               # no info at the attach
    b = _attach(PlaybackManager())
    try:
        assert calls == []
        assert _poked(lambda: b, lambda: (calls == [7]), 15)   # the first status that answered
        b.poke()
        playback_clocks.passes(0.5)
        assert calls == [7]                                      # once, not on every tick
    finally:
        b.shutdown()


def test_the_poll_backs_off_to_15_s_and_survives_a_night_of_misses():
    # HQPlayer switched off overnight: ~1000 misses made 2.0 ** failures
    # overflow and the poller thread died (OverflowError, 2026-10-04)
    assert [hb._poll_interval(n) for n in (0, 1, 2, 3, 4, 5)] == [1.0, 2.0, 4.0, 8.0, 15.0, 15.0]
    assert hb._poll_interval(5000) == 15.0


def _listening(port: int) -> socket.socket:
    """A listener on `port`, which takes connections and answers nothing."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    return srv


def _unreachable_lines(caplog, level):
    return [r.getMessage() for r in caplog.records
            if r.name == "playback.hqp_link" and r.levelno == level]


def _ask(link) -> None:
    """One question, as the poller asks at every poll, to an HQPlayer that
    cannot be reached."""
    with pytest.raises(ConnectionError):
        with link.asking() as hqp:
            hqp.get_status(wait=0.5)


def test_an_hqplayer_that_cannot_be_reached_is_said_once_as_it_goes_and_once_as_it_is_back(
        monkeypatch, caplog, any_address):
    """A closed control port asked as the poller asks it, at every poll (an
    ERROR line per try, every 15 s, until 2026-10-21): one warning as
    HQPlayer becomes unreachable, the OS's reason in it; the tries after it
    are debug lines until the gap has passed (put past here, never waited
    out), then it is said again with the tries, the gap doubled; and one line
    once a connect goes through."""
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)         # every ask dials
    port = _closed_port()
    link = hl.HqpLink(("127.0.0.1", port), "127.0.0.1", port)
    srv = None
    caplog.set_level(logging.DEBUG)
    try:
        for _ in range(4):
            _ask(link)
        said = _unreachable_lines(caplog, logging.WARNING)
        assert len(said) == 1 and "unreachable since" in said[0], said
        assert "refused" in said[0].lower(), said
        link._unreachable_said_next = time.monotonic()        # the gap has passed
        _ask(link)
        said = _unreachable_lines(caplog, logging.WARNING)
        assert len(said) == 2 and ", 5 tries: " in said[1], said
        assert link._unreachable_gap == 2 * hl.UNREACHABLE_SAID_AGAIN_S
        _ask(link)                                          # within the doubled gap: debug
        assert len(_unreachable_lines(caplog, logging.WARNING)) == 2
        srv = _listening(port)
        with link.asking() as hqp:
            hqp.get_status(wait=0.2)                        # taken, never answered: reached all the same
        back = [m for m in _unreachable_lines(caplog, logging.INFO) if "back after" in m]
        assert len(back) == 1 and "6 tries" in back[0], back
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    finally:
        link.close("the test is over")
        if srv is not None:
            srv.close()


def test_an_address_chosen_while_hqplayer_cannot_be_reached_starts_anew(monkeypatch, caplog, any_address):
    """The address the link dials changes while HQPlayer cannot be reached (a
    Docker node's loopback replaced by the host's): a failure there is said
    at once, as a start of its own — not an hour later under the old
    address's start — and a connect there names the address that failed."""
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    first, second, third = _closed_port(), _closed_port(), _closed_port()
    link = hl.HqpLink(("127.0.0.1", first), "127.0.0.1", first)
    srv = None
    caplog.set_level(logging.DEBUG)
    try:
        _ask(link)
        _ask(link)
        link.readdress("127.0.0.1", second)
        _ask(link)
        said = _unreachable_lines(caplog, logging.WARNING)
        assert [m.split(" unreachable since ")[0] for m in said] == [
            f"HQPlayer at 127.0.0.1:{first}", f"HQPlayer at 127.0.0.1:{second}"], said
        srv = _listening(third)
        link.readdress("127.0.0.1", third)
        with link.asking() as hqp:
            hqp.get_status(wait=0.2)
        reached = [m for m in _unreachable_lines(caplog, logging.INFO) if "reached" in m]
        assert len(reached) == 1 and reached[0].startswith(
            f"HQPlayer at 127.0.0.1:{third} reached; at 127.0.0.1:{second} it was unreachable "
            f"for "), reached
        assert reached[0].endswith(", 1 try)"), reached
    finally:
        link.close("the test is over")
        if srv is not None:
            srv.close()


def test_a_dial_on_its_way_as_the_address_changes_is_said_at_the_address_it_dialled(caplog, any_address):
    """The owner saves another alias of the same HQPlayer while the poller's
    dial is on its way to the one before: that dial's failure is said, and
    its breaker opened, at the alias it dialled — the new one is dialled at
    once, and once it answers, the line names the alias that failed."""
    port = _closed_port()
    link = hl.HqpLink(("here", port), "localhost", port)
    dial = link.client.dial

    def readdressed_meanwhile(address):
        link.readdress("127.0.0.1", port)           # a PUT's thread, during the dial
        return dial(address)

    link.client.dial = readdressed_meanwhile
    srv = None
    caplog.set_level(logging.DEBUG)
    try:
        _ask(link)
        said = _unreachable_lines(caplog, logging.WARNING)
        assert len(said) == 1 and said[0].startswith(
            f"HQPlayer at localhost:{port} unreachable since "), said
        assert f": connect to localhost:{port}: " in said[0], said
        filed = HQPlayerClient.last_errors()[0]         # the diagnostics ring's entry
        assert (filed["host"], filed["port"]) == ("localhost", port), filed
        link.client.dial = dial
        srv = _listening(port)
        with link.asking() as hqp:
            hqp.get_status(wait=0.2)                # not behind the breaker of the alias before
        reached = [m for m in _unreachable_lines(caplog, logging.INFO) if "reached" in m]
        assert len(reached) == 1 and reached[0].startswith(
            f"HQPlayer at 127.0.0.1:{port} reached; at localhost:{port} it was unreachable "
            f"for "), reached
    finally:
        link.close("the test is over")
        if srv is not None:
            srv.close()


def test_a_dial_that_goes_through_as_the_address_changes_names_the_alias_it_dialled(caplog, any_address):
    """The same readdress, during a dial that goes through: the connection
    is the alias dialled's, and its line says so."""
    port = _closed_port()
    srv = _listening(port)
    link = hl.HqpLink(("here", port), "localhost", port)
    dial = link.client.dial

    def readdressed_meanwhile(address):
        link.readdress("127.0.0.1", port)
        return dial(address)

    link.client.dial = readdressed_meanwhile
    caplog.set_level(logging.INFO, logger="hqplayer_client")
    try:
        with link.asking() as hqp:
            hqp.get_status(wait=0.2)
        assert [r.getMessage() for r in caplog.records
                if r.getMessage().startswith("Connected to HQPlayer")] == [
            f"Connected to HQPlayer at localhost:{port}"]
    finally:
        link.close("the test is over")
        srv.close()


def test_a_refusal_before_the_silence_that_stops_the_batch_is_told_apart_from_it(monkeypatch):
    # "a" refused (the file cannot be opened) — final, its connection kept,
    # no retry; "b"'s add met HQPlayer's silence and stops the batch at once —
    # no playlist check, no retry, each would wait out the same silence.
    class Stub:
        timed_out = answered = kept = False

        def playlist_add(self, uri, clear=False):
            self.timed_out = uri == "b"
            self.answered = uri != "b"
            return uri not in ("a", "b")
    link = types.SimpleNamespace(client=Stub(), attached=None)
    monkeypatch.setattr(hb, "_refusal", lambda hqp: ("Error", "cannot open it"))
    checked = []
    monkeypatch.setattr(hb, "_uri_in_playlist",
                        lambda hqp, uri: checked.append(uri) or uri == "b")
    monkeypatch.setattr(hb, "_stream_mode", lambda: False)
    # taken: "c"; refused: "a" (before the silence); not handed over: "b" on
    assert hb._add_uris_with_retry(link, ["a", "c", "b"]) == ([False, True, False], 2)
    assert checked == []


def test_a_play_that_initialises_for_seconds_is_judged_played(traced, fake):
    # HQPlayer says it plays while a long filter initialises — the position at
    # 0 for several polls — and the audio leaves past the window (sinc-MGa at
    # DSD256, 7 s from Play to sound, 2026-10-03): still played, not unknown
    fake.start_polls = 4
    assert traced.select(2)
    a = _closed(timeout=15.0)
    assert a.verdict["code"] == "played", a.verdict
    assert a.facts["ticks"][0]["position"] == 0.0


def test_a_failure_the_slot_then_played_is_not_offered_when_it_stops(traced, fake, monkeypatch):
    monkeypatch.setattr(diag, "START_LIMIT_S", 3.0)     # judged before the long start is over
    fake.start_polls = 6
    assert traced.select(2)
    a = _closed(timeout=10.0)
    assert a.verdict["code"] == "unknown"
    assert _wait(lambda: traced._last_closed is a, 5.0)       # kept by the backend right after the ring
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=2, track_id="", position=0.0,
                          length=300.0, volume=-3.0)
    assert traced._diagnosis(stopped)["code"] == "unknown"     # nothing has played since
    # then the slot plays on, the position moving, the speed keeping up — the
    # end of the album (HQPlayer stopping) does not bring the failure back
    assert _wait(lambda: a.cleared, 10.0)
    assert traced._diagnosis(stopped) is None


def test_a_verdict_the_status_says_is_said_by_a_tick_of_its_own(traced, fake, monkeypatch):
    """ROON-COEX §12.7, the toasts' delay: the pass that judges an attempt
    said its status before the verdict, so the diagnosis — and the event of
    another app's stop — rode the next pass, a poll's interval later. The
    verdict wakes the poller: a tick of its own says it."""
    said, woken = [], []
    monkeypatch.setattr(traced, "_emit", said.append)
    poke = traced.poke
    # The wakes the poller gives itself once an attempt is judged: a
    # command's own poke comes from the thread that sent it, and before
    monkeypatch.setattr(traced, "poke", lambda: (
        woken.append(1) if threading.current_thread() is traced._thread and diag.attempts() else None, poke())[1])
    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    monkeypatch.setattr(hb, "_poll_interval", lambda failures: 60.0)
    playback_clocks.passes(1.5)                                 # the poller now waits for a poke
    assert traced.play() is False
    if not _wait(lambda: diag.attempts(), 3.0):
        poke()                                      # the pass that judges it
    a = _closed(timeout=5.0)
    assert a.verdict["code"] == "rejected"          # a verdict that leaves no spot: nothing else wakes the poller
    assert _wait(lambda: woken, 5.0), "the verdict did not wake the poller"
    assert _wait(lambda: any((st.extra.get("diagnosis") or {}).get("id") == a.id for st in said), 5.0), (
        "the verdict waits for the next poll to be said")


def test_a_refused_play_is_judged_at_once_in_hqplayers_words(traced, fake):
    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    assert traced.play() is False
    a = _closed(timeout=5.0)
    assert a.end == "hard" and a.verdict["code"] == "rejected"
    assert a.verdict["quote"] == "Empty transport"
    assert HQPlayerClient.last_errors()[0]["message"] == "Empty transport"


def test_a_refusal_in_hqplayers_words_names_the_attempt_whose_step_it_was(traced, fake):
    """The attempt goes with HQPlayer's words (refused_attempt): its
    diagnosis says the same, and the shell says it once. A word no intent
    watched names none, and neither does a refusal after it on the thread."""
    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    assert traced.play() is False
    assert traced.refused_attempt() == _closed(timeout=5.0).id
    fake.replies["SelectTrack"] = '<SelectTrack result="Error">No such track</SelectTrack>'
    assert traced.select(2) is False                # a tap: its start refused
    assert _wait(lambda: any(a.intent == "select" for a in diag.attempts()), 5.0)
    assert traced.refused_attempt() == next(a.id for a in diag.attempts() if a.intent == "select")
    fake.replies["Pause"] = '<Pause result="Error"/>'
    assert traced.pause() is False and traced.refused_attempt() is None


def test_an_unanswered_play_intent_is_an_unreachable_attempt(traced, fake):
    fake.close()
    assert traced.reachable() is False
    a = diag.attempts()[0]
    assert a.verdict["code"] == "unreachable" and "GetInfo" in a.verdict["sentence"]


def test_a_stop_from_elsewhere_ends_the_watch_as_the_owners(traced, fake, monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    assert traced.select(1)
    stopper = threading.Thread(target=traced.stop)
    stopper.start()
    stopper.join(5)
    a = _closed(timeout=5.0)
    assert a.end == "owner" and a.verdict["code"] in ("played", "interrupted")


def test_a_stop_hqplayer_refuses_leaves_the_watch_running(traced, fake, monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    assert traced.select(1)
    a = traced._attempt
    fake.replies["Stop"] = '<Stop result="Error">not authenticated and no internet access</Stop>'
    stopper = threading.Thread(target=traced.stop)
    stopper.start()
    stopper.join(5)
    assert traced._attempt is a and a.end is None       # nothing stopped: the owner moved nowhere
    del fake.replies["Stop"]
    stopper = threading.Thread(target=traced.stop)
    stopper.start()
    stopper.join(5)
    assert _closed(timeout=5.0).end == "owner"


def test_replacing_the_queue_with_play_is_one_attempt_and_never_deadlocks(traced, fake):
    items = [_item("E:/Music/B/01.flac", 11), _item("E:/Music/B/02.flac", 12)]
    done = threading.Event()

    def replace():
        traced.queue_replace(items, play=True)
        traced._queue.replace(items)     # the manager's commit after the mirror
        traced.queue_start()             # and the start, once it let the queue lock go
        done.set()
    threading.Thread(target=replace, daemon=True).start()
    assert done.wait(10), "queue_replace(play=True) hung"
    a = _closed()
    assert a.intent == "replace" and a.verdict["code"] == "played", a.verdict
    assert a.facts["expected_uri"] == "file:///E:/Music/B/01.flac"
    assert a.facts["adds"]["count"] == 2
    assert [s["command"] for s in a.facts["steps"]] == ["Stop", "Play"]


def test_a_new_queue_whose_first_track_hqplayer_stops_on_is_judged_on_that_track(
        fake, output, monkeypatch):
    """An album's Play all of files here (routers.player._add_owned), and
    HQPlayer takes the Play and stops on the first track at once — a rate
    combination it refuses: one Play and no SelectTrack, the attempt
    judged on that track, never moved on to a later one that plays."""
    from routers import player as player_router
    mgr, b = output
    monkeypatch.setattr(diag, "OBSERVE_S", 1.5)
    monkeypatch.setattr(player_router, "manager", mgr)
    items = [_item(f"E:/Music/R/0{i}.flac", 400 + i) for i in (1, 2, 3)]
    monkeypatch.setattr(player_router.queue_mod, "items_for_owned_rows", lambda rows: items)
    fake.refuse_play.add("R/01.flac")
    n = len(fake.commands)
    assert player_router._add_owned([{"id": it.media_file_id} for it in items],
                                    clear_first=True) == 3
    assert _wait(lambda: any(a.intent == "replace" for a in diag.attempts()))
    a = next(a for a in diag.attempts() if a.intent == "replace")
    assert a.facts["slot"] == 1 and a.verdict["code"] == "not_played", a.verdict
    assert [s["command"] for s in a.facts["steps"]] == ["Stop", "Play"]
    assert [c for c, _ in fake.commands[n:] if c in ("Play", "SelectTrack")] == ["Play"]


# -- A rate HQPlayer refuses (hqp_rate_check): rate_refused --------------------------
# The traced queue's first file is a 48 kHz one (its row, as hqp_load.sources
# reads it); HQPlayer, the fake, takes the Play for it and stops at once. Its
# folder on this machine — settings.xml, its log — is a temporary one.

_RATE_PCM = ('<State mode="1" rate="3" filter="5" filter1x="5" filterNx="5" shaper="1" volume="-3"/>',
             "<GetRates>" + "".join(f'<RatesItem index="{i}" rate="{r}"/>' for i, r in
                                    enumerate((0, 44100, 88200, 705600, 768000))) + "</GetRates>")
_RATE_SDM = ('<State mode="2" rate="5" filter="2" filter1x="2" filterNx="2" shaper="4" volume="-3"/>',
             "<GetRates>" + "".join(f'<RatesItem index="{i}" rate="{r}"/>' for i, r in
                                    enumerate((0, 2822400, 5644800, 11289600, 6144000, 12288000)))
             + "</GetRates>")


def _refusing(backend, fake, monkeypatch, tmp_path, *, sdm=False, filter="demo-sinc-a", line=None,
              adaptive=("0", "0"), shipped=None, refused="A [TR24]/01.flac", lists=None):
    """HQPlayer on this machine at a fixed rate — PCM 705.6 kHz, or SDM at
    DSD256 (48k) with DMX7 512+fs — refusing the queue's first file at Play
    (`refused`: another, or None);
    `adaptive`: its settings.xml's adaptive_rate and auto_family (not
    checked); `line`: what its log says then; `lists`: its State and
    GetRates answers and the rate it plays at, in place of the mode's; the synthetic atlas as the
    node's own copy, and with `shipped` (dates for its releases, every one
    null in the file) at the shipped path too."""
    import hqp_atlas
    from hqp_rate_check import Sources
    from playback import hqp_load
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><engine cuda="0" '
                                           f'adaptive_rate="{adaptive[0]}" auto_family="{adaptive[1]}"/>'
                                           '<log enabled="1"/></hqplayer>')
    log = ["I 2001/05/06 10:00:00 AddURI(): file:///E:/Music/A [TR24]/01.flac", "I 2001/05/06 10:00:01 Play"]
    (tmp_path / "HQPlayer9Desktop.log").write_text("\n".join(log + ([line] if line else [])) + "\n")
    monkeypatch.setattr(diag, "local_log_dir", lambda: tmp_path)
    monkeypatch.setattr(hqp_load, "sources", lambda openers: Sources({48000: 1}, first=48000))
    (tmp_path / "overlay.json").write_bytes(_ATLAS.read_bytes())
    monkeypatch.setattr(settings, "hqp_atlas_overlay", str(tmp_path / "overlay.json"))
    if shipped is not None:
        doc = json.loads(_ATLAS.read_text(encoding="utf-8"))
        doc["releases"].update(shipped)
        (tmp_path / "shipped.json").write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(hqp_atlas, "SHIPPED", tmp_path / "shipped.json")
    fake.replies["GetInfo"] = ('<GetInfo name="fake" product="Signalyst HQPlayer Fake" version="9" '
                               'platform="Linux" engine="9.4.1"/>')
    fake.replies["GetModes"] = _ATLAS_MODES
    fake.replies["State"], fake.replies["GetRates"] = (lists or (_RATE_SDM if sdm else _RATE_PCM))[:2]
    fake.replies["GetFilters"] = _ATLAS_SDM if sdm else _ATLAS_PCM
    fake.replies["GetShapers"] = ("<GetShapers>" + _items("ShapersItem", [(0, "DMX5", "Gen1"), (4, "DMX7 512+fs", "Gen5")])
                                  + "</GetShapers>") if sdm else _ATLAS_DITHERS
    fake.active.update(mode="SDM (DSD)" if sdm else "PCM", filter=filter,
                       shaper="DMX7 512+fs" if sdm else "DEMO-TPDF",
                       rate=lists[2] if lists else 12288000 if sdm else 705600)
    if refused:
        fake.refuse_play.add(refused)
    backend._info_due = True            # what HQPlayer says of itself, asked again at the next tick
    backend.poke()
    assert _wait(lambda: backend.info.get("engine") == "9.4.1", 5.0)


def test_a_hedged_claim_is_judged_at_the_window_not_at_hqplayers_first_stop(traced, fake, monkeypatch,
                                                                             tmp_path):
    # the adaptive output rate in a state the manual does not name, so not known here: HQPlayer may yet
    # pick a rate the filter reaches, and its first stop closes nothing
    _refusing(traced, fake, monkeypatch, tmp_path, adaptive=("1", "2"))
    monkeypatch.setattr(diag, "OBSERVE_S", 3.0)
    assert traced.select(1)
    a = _closed(timeout=10.0)
    assert a.end == "window" and a.facts["closed"] - a.facts["t0"] >= 3.0
    assert a.facts["rate"]["inputs"]["adaptive"] is None
    assert (a.verdict["code"], a.verdict["cause"]) == ("rate_refused", "rate")    # the first way's picker


def test_a_rate_the_filter_does_not_reach_is_judged_at_hqplayers_first_stop(traced, fake, monkeypatch,
                                                                            tmp_path):
    line = "E 2001/05/06 10:00:01 Requested filter not possible with this rate combination 48000/705600, stop"
    _refusing(traced, fake, monkeypatch, tmp_path, line=line)
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)        # closed at the first stopped tick, not the window
    assert traced.select(1)
    a = _closed(timeout=8.0)
    assert a.end == "refused" and a.facts["closed"] - a.facts["t0"] < 5
    v = a.verdict
    assert (v["code"], v["cause"], v["title"]) == ("rate_refused", "filter", "HQPlayer refused the rate combination")
    assert v["sentence"].startswith("HQPlayer describes demo-sinc-a as 2^x up: 705.6 kHz is no power-of-two "
                                    "multiple of 48 kHz, and HQPlayer stopped on this track.")
    assert v["next"] == ("Pick a filter HQPlayer describes as Any, or turn on adaptive output rate in HQPlayer's "
                         "own settings (Output), or pick 768 kHz.")
    # the queue from the refused slot on, every track of the refused family: the rate to pick named
    assert a.facts["rate"]["queue"] == {"48000": 1}
    # HQPlayer's log, read after the close: its line quoted in place
    assert _wait(lambda: a.hqp_log is not None and "HQPlayer's log" in a.verdict["sentence"], 5.0)
    assert a.verdict["sentence"].endswith(
        "HQPlayer's log: “Requested filter not possible with this rate combination 48000/705600, stop”.")
    assert traced._diagnosis(TrackStatus(state=PlaybackState.STOPPED, track_index=1, track_id="", position=0.0,
                                         length=300.0, volume=-3.0))["code"] == "rate_refused"


def test_a_stop_the_rate_check_does_not_explain_is_watched_to_the_window(traced, fake, monkeypatch, tmp_path):
    _refusing(traced, fake, monkeypatch, tmp_path, filter="demo-gauss-x")      # Any: it reaches the rate
    assert traced.select(1)
    a = _closed(timeout=8.0)
    assert a.end == "window" and a.verdict["code"] == "not_played", a.verdict
    assert a.facts["rate"]["inputs"]["filter"] == {"name": "demo-gauss-x", "ratio": "Any", "up": False}
    assert a.facts["rate"]["inputs"]["adaptive"] == "not checked"
    # the adaptive output rate grayed with an Any filter: HQPlayer picks a rate it reaches, nothing to say
    _refusing(traced, fake, monkeypatch, tmp_path, filter="demo-gauss-x", adaptive=("1", "0"))
    assert traced.select(1)
    assert _wait(lambda: len(diag.attempts()) == 2)
    assert diag.attempts()[0].end == "window" and diag.attempts()[0].verdict["code"] == "not_played"
    assert diag.attempts()[0].facts["rate"]["inputs"]["adaptive"] == "grayed"


def test_with_the_adaptive_output_rate_on_a_family_hqplayer_lists_no_rate_of_is_named(traced, fake, monkeypatch,
                                                                                      tmp_path):
    """B-32: HQPlayer picking the output rate (checked) up to DSD256, its
    list holding no rate of the 48k family — "48k DSD" off for the output —
    stops on a 48 kHz track ("No suitable output rate"). The rate check
    names it at the first stop, the rate picker its action, and the log's
    line, once read, quoted."""
    lists = ('<State mode="2" rate="3" filter="2" filter1x="2" filterNx="2" shaper="4" volume="-3"/>',
             "<GetRates>" + "".join(f'<RatesItem index="{i}" rate="{r}"/>' for i, r in
                                    enumerate((0, 2822400, 5644800, 11289600))) + "</GetRates>", 11289600)
    line = "E 2001/05/06 10:00:01 No suitable output rate for 48000, stop"
    _refusing(traced, fake, monkeypatch, tmp_path, sdm=True, line=line, adaptive=("1", "1"), lists=lists)
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)        # closed at the first stopped tick, not the window
    assert traced.select(1)
    a = _closed(timeout=8.0)
    assert a.end == "refused" and a.facts["rate"]["inputs"]["adaptive"] == "checked"
    v = a.verdict
    assert (v["code"], v["cause"]) == ("rate_refused", "rate")
    assert v["sentence"].startswith(
        "HQPlayer picks the output rate itself, up to DSD256 (adaptive output rate): it lists no rate of the 48k "
        "family (“48k DSD” is off for this output), and it stopped on this 48 kHz track.")
    assert v["next"] == "Turn on “48k DSD” for this output in HQPlayer's own settings (Output)."
    assert _wait(lambda: a.hqp_log is not None and "HQPlayer's log" in a.verdict["sentence"], 5.0)
    assert a.verdict["sentence"].endswith("HQPlayer's log: “No suitable output rate for 48000, stop”.")
    assert a.verdict["cause"] == "rate"


@pytest.mark.parametrize("shipped", [None, {}], ids=["the node's own copy", "shipped before its release"])
def test_an_atlas_not_published_never_reaches_a_verdict_its_line_does(traced, fake, monkeypatch, tmp_path, caplog,
                                                                      shipped):
    line = "E 2001/05/06 10:00:01 Requested filter not possible with this rate combination 48000/12288000, stop"
    _refusing(traced, fake, monkeypatch, tmp_path, sdm=True, line=line, shipped=shipped)
    caplog.set_level(logging.INFO)
    assert traced.select(1)
    a = _closed(timeout=8.0)
    assert a.end == "window" and a.facts["rate"]["inputs"]["refused"] == {}
    assert a.facts["rate"]["inputs"]["engine"] is None
    assert _wait(lambda: a.hqp_log is not None and a.verdict["code"] == "rate_refused", 5.0)
    assert a.verdict["sentence"] == ("HQPlayer stopped on it: “Requested filter not possible with this rate "
                                     "combination 48000/12288000, stop”.")
    assert a.verdict["next"] == "Pick another filter, modulator or output rate." and a.verdict["cause"] == "line"
    bundle = diag.bundle_view(diag.log_source(traced.link, traced.info), traced.info)
    # the file holds DMX7 512+fs refused at DSD256 (48k) from 48k: none of it anywhere
    for said in (json.dumps(a.facts, ensure_ascii=False), json.dumps(a.verdict, ensure_ascii=False),
                 caplog.text, json.dumps(bundle, ensure_ascii=False)):
        assert "refused DMX7" not in said and "(48k) on engine" not in said and '"12288000": 48000' not in said


def test_a_published_atlas_names_the_modulator_hqplayer_refused(traced, fake, monkeypatch, tmp_path, caplog):
    _refusing(traced, fake, monkeypatch, tmp_path, sdm=True, shipped={"9.4.1/sdm": "2001-05-06"})
    caplog.set_level(logging.INFO)
    assert traced.select(1)
    a = _closed(timeout=8.0)
    assert a.end == "refused" and a.verdict["cause"] == "modulator"
    assert a.verdict["sentence"] == ("HQPlayer refused DMX7 512+fs at DSD256 (48k) on engine 9.4.1, and it "
                                     "stopped on this 48 kHz track.")
    assert a.verdict["next"] == "Pick another modulator, or another output rate."
    # the log line says the cause's kind, no sentence built from the atlas
    assert "rate_refused (modulator)" in caplog.text and "refused DMX7" not in caplog.text


def _flac_at(rate: int) -> bytes:
    """A FLAC stream's first bytes, its STREAMINFO declaring `rate`, 2
    channels and 24 bits a sample; silence after it."""
    import struct
    packed = rate << 44 | 1 << 41 | 23 << 36
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16
    return b"fLaC" + bytes((0x80, 0, 0, len(info))) + info + b"\x00" * 4096


_DSD1024_LISTS = ('<State mode="2" rate="5" filter="2" filter1x="2" filterNx="2" shaper="4" volume="-3"/>',
                  "<GetRates>" + "".join(f'<RatesItem index="{i}" rate="{r}"/>' for i, r in enumerate(
                      (0, 2822400, 5644800, 11289600, 22579200, 45158400, 49152000))) + "</GetRates>", 45158400)


@pytest.mark.parametrize("filter,claim,other", [
    ("demo-sinc-a",
     "HQPlayer describes demo-sinc-a as 2^x: DSD1024 is no power-of-two multiple of 48 kHz, and HQPlayer stopped on "
     "this track. ", "If it does not, pick a filter HQPlayer describes as Any."),
    ("demo-2s", "DSD1024 is no rate of the 48k family, and HQPlayer stopped on this 48 kHz track. ",
     "If it does not, HQPlayer's log names the reason.")],
    ids=["a 2^x filter", "a filter that converts across the families"])
def test_a_remote_hqplayers_stop_on_a_48k_stream_under_a_441k_rate_names_both_ways_out(
        traced, fake, monkeypatch, tmp_path, caplog, filter, claim, other):
    """B-465: HQPlayer on another machine, SDM at DSD1024 (45.1584 MHz),
    stops at once on a 48 kHz stream. Its log is there, its adaptive output
    rate unread, and the stream has no file row: the stop was "a decoding
    problem". The stream's rate is the one its bytes declare to HQPlayer; at
    a rate of the other family — a ceiling under every rate of the 48k
    family HQPlayer lists, its DSD1024 alone — the verdict says what the
    rates show and both ways out, each under its "if" — the rate to pick if
    HQPlayer picks the rate itself, and the filter if it does not, or its
    log where the filter converts across the families; the setting the
    action opens is the first way's, the rate. Never "turn on adaptive output
    rate" for the second: on at this rate, it is the stop the first names.
    Logged as a warning: the start did not play."""
    from hqp_rate_check import Sources
    from playback import hqp_load
    from streaming.base import TrackQuery
    _refusing(traced, fake, monkeypatch, tmp_path, sdm=True, filter=filter, refused=None, lists=_DSD1024_LISTS)
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)                 # HQPlayer elsewhere
    monkeypatch.setattr(diag, "log_source", lambda link, info: {"kind": "none", "where": None})
    monkeypatch.setattr(hqp_load, "sources", lambda openers: Sources({}, streamed=1))
    provider = _GatedStream()
    provider.data = _flac_at(48000)
    proxy = streaming_service.get_proxy()
    tok = proxy.mint(TrackQuery(artist="Artist", title="Stream 9", album="Album", duration=300.0,
                                track_id="stream-9"), [(provider, None)])
    assert proxy.wait_ready(tok, timeout=5).audio is not None
    item = QueueItem(track_id="stream-9", media_file_id=None, source={"kind": "proxy", "token": tok},
                     title="Stream 9", artist="Artist", album="Album", duration_seconds=300.0,
                     preview=True, provider="stub")
    fake.refuse_play.add(tok)
    caplog.set_level(logging.INFO)
    traced.queue_replace([item], play=True)
    traced._queue.replace([item])
    traced.queue_start()
    a = _closed(timeout=10.0)
    assert a.facts["rate"]["source"] == 48000 and a.facts["rate"]["inputs"]["adaptive"] is None, a.facts["rate"]
    v = a.verdict
    assert (v["code"], v["cause"], v["title"]) == ("rate_refused", "rate", "HQPlayer refused the rate combination"), v
    assert v["sentence"] == claim + (
        "If HQPlayer picks the output rate itself, up to DSD1024 (adaptive output rate), the 48k family's rate it "
        "can play this track at is DSD1024 (48k), above it.")
    assert v["next"] == (
        "If HQPlayer picks the output rate itself, pick DSD1024 (48k) as the output rate: it then picks every "
        "family's rate up to it. " + other)
    assert "decoding" not in json.dumps(v)
    said = [r for r in caplog.records if f"attempt {a.id}: rate_refused (rate)" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING], caplog.text[-2000:]


def test_a_start_hqplayer_did_not_play_is_logged_as_a_warning(traced, fake, monkeypatch, caplog):
    """B-465: the node said a start HQPlayer opened and never played at
    INFO, beside its routine lines."""
    fake.refuse_play.add("A [TR24]/01.flac")
    caplog.set_level(logging.INFO)
    assert traced.select(1)
    a = _closed(timeout=8.0)
    assert a.verdict["code"] == "not_played", a.verdict
    said = [r for r in caplog.records if f"attempt {a.id}: not_played" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING], caplog.text[-2000:]


def test_a_start_hqplayer_refused_is_logged_as_a_warning(traced, fake, caplog):
    """Every start that never sounded through a fault is a warning, as the
    one HQPlayer did not play is — here one it refused to Play."""
    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    caplog.set_level(logging.INFO)
    assert traced.play() is False
    a = _closed(timeout=5.0)
    assert a.verdict["code"] == "rejected", a.verdict
    said = [r for r in caplog.records if f"attempt {a.id}: rejected" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING], caplog.text[-2000:]


_STOPPED = TrackStatus(state=PlaybackState.STOPPED, track_index=0, track_id="", position=0.0, length=0.0,
                       volume=-3.0)


def _advancing(traced, fake, monkeypatch, tmp_path, *, build=30.0, delay="100000", polls=0,
               refused="A [TR24]/02.flac", log=True):
    """The queue's first track played to its end at _refusing's setting —
    PCM at a fixed 705.6 kHz, a 2^x filter, the 48 kHz source the rule finds
    refused — then HQPlayer's own Next onto the second: refused at Play
    (`refused`; None: none), or played once its stop has lasted `polls`
    status reads. `delay`: its output delay in µs (None: not reported);
    `build`: the deadline's allowance; `log`: its log there to follow.
    Returns the advance's attempt, opened at the first stopped tick."""
    monkeypatch.setattr(diag, "ADVANCE_BUILD_S", build)
    _refusing(traced, fake, monkeypatch, tmp_path, refused=refused)
    if not log:
        (tmp_path / "HQPlayer9Desktop.log").unlink()
    if delay is not None:
        fake.status_extra["output_delay"] = delay
    fake.advance_polls = polls
    assert traced.select(1)
    first = _closed()
    assert first.intent == "select" and first.verdict["code"] == "played", first.verdict
    # its end two status reads after the select's window closed — an intent
    # watched sees the stop itself, and a poll the meter's sound wakes moves
    # this fake's position too
    with fake._lock:
        fake.length = int(fake.position) + 2
    assert _wait(lambda: traced._attempt is not None and traced._attempt.intent == "advance", 8.0)
    return traced._attempt


def _status_reads(fake) -> int:
    with fake._lock:
        return sum(1 for c, _ in fake.commands if c == "Status")


def _polls(fake, n):
    """`n` more status reads of the poller — the ones the node makes by
    itself meanwhile (the meter's sound wakes it) among them — each of the
    rest given now and whole: the node has made of each what it makes of it
    (playback_clocks.World.reads)."""
    start = _status_reads(fake)
    assert _read_on(fake, lambda: _status_reads(fake) >= start + n, limit=n)


def test_hqplayers_own_advance_onto_a_refused_rate_is_judged_at_its_log_line(traced, fake, monkeypatch,
                                                                              tmp_path):
    att = _advancing(traced, fake, monkeypatch, tmp_path)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    # HQPlayer writes its refusal once the tail has played out, after the stop
    line = "E 2001/05/06 10:00:09 Requested filter not possible with this rate combination 48000/705600, stop"
    with open(tmp_path / "HQPlayer9Desktop.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")
    assert _wait(lambda: att.verdict is not None, 5.0)
    assert diag.attempts()[0] is att and att.end == "refused"
    f = att.facts
    adv = f["advance"]
    assert f["closed"] < adv["deadline"] == pytest.approx(f["t0"] + 2 * 0.1 + 30.0)
    assert (adv["from"], adv["serial"], adv["output_delay"], adv["delay_assumed"], adv["log"], adv["line"]) == \
        (1, fake.track_serial, 0.1, False, "followed", line)
    assert f["slot"] == 2 and f["item"]["title"] == "Song 2" and f["steps"] == []
    assert {t["state"] for t in f["ticks"]} == {"stopped"}
    v = att.verdict
    assert (v["code"], v["cause"]) == ("rate_refused", "filter")
    assert v["sentence"] == ("HQPlayer describes demo-sinc-a as 2^x up: 705.6 kHz is no power-of-two multiple "
                             "of 48 kHz, and HQPlayer stopped on this track. HQPlayer's log: “Requested filter "
                             "not possible with this rate combination 48000/705600, stop”.")
    assert traced._diagnosis(_STOPPED)["code"] == "rate_refused"


def test_an_advance_whose_log_is_not_followed_is_judged_at_its_deadline(traced, fake, monkeypatch, tmp_path,
                                                                        caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(diag, "ADVANCE_DELAY_S", 0.25)
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=0.5, delay=None, log=False)
    assert _wait(lambda: att.verdict is not None, 5.0)
    adv = att.facts["advance"]
    # no output delay reported: the one assumed, and the trace says so
    assert (adv["output_delay"], adv["delay_assumed"], adv["log"]) == (0.25, True, None)
    assert adv["deadline"] == pytest.approx(att.t0 + 2 * 0.25 + 0.5)
    # its first tick a stop the rule explains, yet watched to its deadline: the close at the
    # first stopped tick is a Play's
    assert att.end == "window" and att.facts["closed"] >= adv["deadline"]
    assert (att.verdict["code"], att.verdict["cause"]) == ("rate_refused", "filter")
    assert caplog.text.count(f"HQPlayer's log not followed for attempt {att.id}") == 1


def test_a_log_that_shrinks_is_followed_no_further(traced, fake, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=2.0)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    (tmp_path / "HQPlayer9Desktop.log").write_text("I 2001/05/06 10:00:00 rotated\n", encoding="utf-8")
    assert _wait(lambda: att.verdict is not None, 8.0)
    assert att.end == "window" and att.facts["advance"]["log"] == "lost"
    assert att.verdict["code"] == "rate_refused"            # the rule's cause, at the deadline
    assert caplog.text.count(f"not followed further for attempt {att.id}") == 1


def test_an_advance_hqplayer_plays_is_not_kept(traced, fake, monkeypatch, tmp_path):
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=4.0, polls=1, refused=None)
    assert _wait(lambda: att.verdict is not None, 10.0)
    assert (att.verdict["code"], att.end) == ("played", "window")
    assert [a.intent for a in diag.attempts()] == ["select"]


def test_a_start_after_the_deadline_withdraws_the_verdict(traced, fake, monkeypatch, tmp_path):
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=0.5, polls=4, refused=None, log=False)
    assert _wait(lambda: att.verdict is not None, 5.0)
    assert att.verdict["code"] == "rate_refused"            # judged before HQPlayer played it
    assert traced._diagnosis(_STOPPED)["code"] == "rate_refused"
    # HQPlayer plays it after all, on the same take: the attempt is played
    assert _wait(lambda: att.verdict["code"] == "played", 10.0)
    assert att.cleared and att.verdict["late_s"] > att.facts["advance"]["deadline"] - att.t0
    assert traced._diagnosis(_STOPPED) is None


def test_a_play_of_a_refused_advances_entry_is_an_attempt_of_its_own(traced, fake, monkeypatch, tmp_path):
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=0.5, log=False)
    assert _wait(lambda: att.verdict is not None, 5.0)
    fake.refuse_play.clear()
    fake.length = 300
    serial = fake.track_serial
    assert traced.select(2)                                 # another take: track_serial one more
    assert _wait(lambda: diag.attempts()[0].intent == "select" and diag.attempts()[0].verdict is not None, 8.0)
    assert diag.attempts()[0].verdict["code"] == "played" and fake.track_serial == serial + 1
    assert att.verdict["code"] == "rate_refused"


def test_hqplayers_own_advance_into_a_refused_rate_leaves_the_spot_and_play_starts_it(traced, fake, monkeypatch,
                                                                                       tmp_path):
    """An album boundary into a rate HQPlayer refuses: its own advance onto
    our next entry, stopped there by itself on no entry, as Desktop's own
    stop rests. The spot stays at that slot at 0 with its diagnosis — the
    status names the refused track — and Play starts it, not the queue's
    head (the rule of a start of the node's own HQPlayer stopped on)."""
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=0.5, log=False)
    assert _wait(lambda: att.verdict is not None, 5.0)
    assert att.verdict["code"] == "rate_refused"
    assert _wait(lambda: traced._last_tick is not None
                 and _said_spot(traced._last_tick) == {"index": 2, "position": 0}, 5.0)
    st = traced._last_tick
    assert (st.state, st.queue_index, st.item.track_id) == ("stopped", 2, "track-2")
    assert st.extra["diagnosis"]["code"] == "rate_refused"
    fake.refuse_play.clear()                             # the rate set right in HQPlayer
    with fake._lock:
        fake.length = 300
    n = len(fake.commands)
    assert traced.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2, 8.0)
    assert ("SelectTrack", {"index": "2"}) in fake.commands[n:]


@pytest.mark.parametrize("close_meets", ["its playing answer", "the stop", "another entry's start"])
def test_an_advance_closed_on_a_filter_hqplayer_built_and_refused_leaves_the_spot(traced, fake, monkeypatch,
                                                                                  tmp_path, close_meets):
    """HQPlayer's own advance onto our next entry, whose filter it builds —
    one playing status at 0 s — and then refuses: "lInRate > lOutRate" in
    its log, followed since the stop, closes the advance at the poller's
    next pass, which can meet that playing status before HQPlayer's own stop
    on no entry. Either way the spot stays at that slot at 0, and Play
    starts it — not HQPlayer's first entry, where Desktop's own stop rests.
    One that meets HQPlayer starting another entry (the person's word in its
    own window) finds it resting on nothing of the advance's: no spot."""
    att = _advancing(traced, fake, monkeypatch, tmp_path, refused=None, polls=10 ** 6)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    building = (int(PlaybackState.PLAYING), 2, 10 ** 6)
    meanwhile = {"its playing answer": [], "the stop": [(int(PlaybackState.STOPPED), 0, 0)],
                 "another entry's start": [(int(PlaybackState.PLAYING), 1, 10 ** 6)]}[close_meets]
    for state, track, starting in [building, *meanwhile]:
        with fake._lock:
            fake._advancing = None
            fake.state, fake.track, fake.position, fake._starting = state, track, 0.0, starting
        n = len(fake.commands)
        assert _read_on(fake, lambda: _statuses_after(fake, n, 2), 10)
    with open(tmp_path / "HQPlayer9Desktop.log", "a", encoding="utf-8") as f:
        f.write("I 2001/05/06 10:00:09 Rate: 48000, block size: 8192, frame size: 32768\n"
                "! 2001/05/06 10:00:09 clHQPlayerEngine::Execute(): lInRate > lOutRate\n")
    assert _wait(lambda: att.verdict is not None, 10.0)
    assert (att.verdict["code"], att.end) == ("rate_refused", "refused")
    assert att.facts["ticks"][-1]["state"] == ("stopped" if close_meets == "the stop" else "playing")
    if close_meets == "another entry's start":
        n = len(fake.commands)
        assert _read_on(fake, lambda: _statuses_after(fake, n, 1), 10.0)     # the close's pass, the rest's, is over
        assert traced._spot is None
        return
    with fake._lock:
        fake.state, fake.track, fake._starting = int(PlaybackState.STOPPED), 0, 0
    assert _wait(lambda: _said_spot(traced._last_tick) == {"index": 2, "position": 0}, 10.0)
    st = traced._last_tick
    assert (st.state, st.queue_index, st.item.track_id) == ("stopped", 2, "track-2")
    with fake._lock:
        fake.length = 300
    n = len(fake.commands)
    assert traced.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2, 8.0)
    assert ("SelectTrack", {"index": "2"}) in fake.commands[n:]



def test_an_advance_closed_on_its_refusal_while_hqplayer_opens_another_entry_leaves_no_spot(traced, fake,
                                                                                            monkeypatch, tmp_path):
    """HQPlayer's own advance onto our next entry, whose filter it builds and
    refuses; before the refusal its log names closes the advance, HQPlayer
    stops on no entry and then opens another one — its opening answers
    (playing at track 0, length 0) give no verdict, so the status still
    shows the stop. The rest is judged at the reading the advance closed on:
    HQPlayer opens an entry, resting on nothing of the advance's — no spot.
    Judged on the stop the status showed, the spot stood under what plays,
    and Pause then Play restarted the refused track (atlas-release's review,
    N1)."""
    att = _advancing(traced, fake, monkeypatch, tmp_path, refused=None, polls=10 ** 6)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    for state, track, starting, opening in [(int(PlaybackState.PLAYING), 2, 10 ** 6, 0),
                                            (int(PlaybackState.STOPPED), 0, 0, 0),
                                            (int(PlaybackState.PLAYING), 1, 10 ** 6, 10 ** 6)]:
        with fake._lock:
            fake._advancing = None
            fake.state, fake.track, fake.position, fake._starting, fake.opening = state, track, 0.0, starting, opening
        n = len(fake.commands)
        assert _read_on(fake, lambda: _statuses_after(fake, n, 2), 10)
    assert traced._last_tick.state == "stopped"         # the opening answers give no verdict
    with open(tmp_path / "HQPlayer9Desktop.log", "a", encoding="utf-8") as f:
        f.write("I 2001/05/06 10:00:09 Rate: 48000, block size: 8192, frame size: 32768\n"
                "! 2001/05/06 10:00:09 clHQPlayerEngine::Execute(): lInRate > lOutRate\n")
    assert _wait(lambda: att.verdict is not None, 10.0)
    assert (att.verdict["code"], att.end) == ("rate_refused", "refused")
    last = att.facts["ticks"][-1]
    assert (last["state"], last["track"], last["length"]) == ("playing", 0, 0)
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 1), 10.0)        # the close's pass, the rest's, is over
    assert traced._spot is None and traced._rest_due is None        # its URI said: another entry, at once


def _refused_in_log(tmp_path):
    with open(tmp_path / "HQPlayer9Desktop.log", "a", encoding="utf-8") as f:
        f.write("I 2001/05/06 10:00:09 Rate: 48000, block size: 8192, frame size: 32768\n"
                "! 2001/05/06 10:00:09 clHQPlayerEngine::Execute(): lInRate > lOutRate\n")


def _hqplayer_is(fake, state, track, starting, opening=0, reads=2):
    with fake._lock:
        fake._advancing = None
        fake.state, fake.track, fake.position, fake._starting, fake.opening = state, track, 0.0, starting, opening
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, reads), 10)


def test_an_advance_closed_on_the_build_answer_of_its_own_entry_in_the_opening_shape_leaves_the_spot(
        traced, fake, monkeypatch, tmp_path):
    """The one playing answer of the filter HQPlayer builds for the advance's
    entry, given in the shape HQPlayer opens an entry in (playing at track 0,
    length 0, no verdict) with its URI naming that entry: the close meets it
    — what the URI names is the start's own entry, a rest, and the spot
    stays at slot 2 once HQPlayer stops (the rest's reading, not the opening
    shape, decides)."""
    att = _advancing(traced, fake, monkeypatch, tmp_path, refused=None, polls=10 ** 6)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    _hqplayer_is(fake, int(PlaybackState.PLAYING), 2, 10 ** 6, opening=10 ** 6)
    _refused_in_log(tmp_path)
    assert _wait(lambda: att.verdict is not None, 10.0)
    assert (att.verdict["code"], att.end) == ("rate_refused", "refused")
    last = att.facts["ticks"][-1]
    assert (last["state"], last["track"], last["length"]) == ("playing", 0, 0)
    assert _wait(lambda: traced._spot is not None, 5.0)             # its URI said: the start's own, at once
    assert (traced._spot[0].track_id, traced._spot[1]) == ("track-2", 0) and traced._rest_due is None
    _hqplayer_is(fake, int(PlaybackState.STOPPED), 0, 0)
    assert _wait(lambda: _said_spot(traced._last_tick) == {"index": 2, "position": 0}, 10.0)


@pytest.mark.parametrize("hqplayer", ["plays its entry", "rests on it"])
def test_a_close_on_a_reading_with_no_verdict_and_no_uri_leaves_the_rest_to_the_next_reading(
        traced, fake, monkeypatch, tmp_path, hqplayer):
    """An HQPlayer whose Status names no URI, a queue edit in flight: its
    readings give no verdict (D4). The advance's close meets one — playing
    its entry, nothing naming it: the next reading that names an entry
    decides, HQPlayer's own stop a rest (the spot at slot 2); or stopped on
    it: a stop is a rest whatever names its entry, the spot at once."""
    att = _advancing(traced, fake, monkeypatch, tmp_path, refused=None, polls=10 ** 6)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    monkeypatch.setattr(traced, "_readings", lambda uri: [])        # no URI from this build
    edit = traced._queue.mutation()
    edit.__enter__()                                                 # a queue edit in flight
    try:
        state = int(PlaybackState.PLAYING) if hqplayer == "plays its entry" else int(PlaybackState.STOPPED)
        _hqplayer_is(fake, state, 2, 10 ** 6)
        assert traced._before[1] is None                             # no verdict
        _refused_in_log(tmp_path)
        assert _wait(lambda: att.verdict is not None, 10.0)
        assert att.verdict["code"] == "rate_refused" and att.facts["ticks"][-1]["track"] == 2
        n = len(fake.commands)
        assert _read_on(fake, lambda: _statuses_after(fake, n, 1), 10.0)     # the close's pass is over
        spot = traced._spot and (traced._spot[0].track_id, traced._spot[1])
        assert spot == (None if hqplayer == "plays its entry" else ("track-2", 0))
    finally:
        edit.__exit__(None, None, None)
    _hqplayer_is(fake, int(PlaybackState.STOPPED), 0, 0)
    assert _wait(lambda: _said_spot(traced._last_tick) == {"index": 2, "position": 0}, 10.0)


def test_a_close_on_a_state_the_sdk_does_not_name_leaves_the_rest_to_the_next_reading(traced, fake, monkeypatch,
                                                                                      tmp_path):
    """The reading the advance's close meets is a state the SDK does not name
    (Embedded said 5 while it started a play): the poller keeps no reading of
    it, so the stop before it is not the close's reading — the rest waits for
    the next reading that names an entry, and HQPlayer playing another entry
    then is none: no spot."""
    att = _advancing(traced, fake, monkeypatch, tmp_path, refused=None, polls=10 ** 6)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    for state, track, starting in [(int(PlaybackState.PLAYING), 2, 10 ** 6), (int(PlaybackState.STOPPED), 0, 0),
                                   (5, 1, 10 ** 6)]:
        _hqplayer_is(fake, state, track, starting)
    _refused_in_log(tmp_path)
    assert _wait(lambda: att.verdict is not None, 10.0)
    assert (att.verdict["code"], att.end) == ("rate_refused", "refused")
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 1), 10)
    assert traced._spot is None and traced._rest_due is not None
    _hqplayer_is(fake, int(PlaybackState.PLAYING), 1, 10 ** 6)
    assert traced._spot is None and traced._rest_due is None


def _rest_left_to_a_later_reading(traced, fake, monkeypatch, tmp_path):
    """The advance's close at the build's playing answer of entry 2 on an
    HQPlayer whose Status names no URI, a queue edit in flight: nothing names
    the entry, the rest left to a later reading. Returns (the attempt, the
    edit still open)."""
    att = _advancing(traced, fake, monkeypatch, tmp_path, refused=None, polls=10 ** 6)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    monkeypatch.setattr(traced, "_readings", lambda uri: [])        # no URI from this build
    edit = traced._queue.mutation()
    edit.__enter__()                                                 # a queue edit in flight
    _hqplayer_is(fake, int(PlaybackState.PLAYING), 2, 10 ** 6)
    _refused_in_log(tmp_path)
    assert _wait(lambda: att.verdict is not None, 10.0)
    assert att.verdict["code"] == "rate_refused" and att.facts["ticks"][-1]["track"] == 2
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 1), 10)
    assert traced._spot is None and traced._rest_due is not None
    return att, edit


def test_a_start_of_the_nodes_while_the_rest_is_due_drops_it(traced, fake, monkeypatch, tmp_path):
    """The rest left to a later reading; the person taps slot 1 meanwhile — a
    start watched, newer than the close — and HQPlayer still reads entry 2's
    build once after the edit, then plays entry 1: the rest is dropped, no
    spot at slot 2 under what plays, and Pause then Play resumes entry 1
    (Play alone) — never the refused track again."""
    att, edit = _rest_left_to_a_later_reading(traced, fake, monkeypatch, tmp_path)
    try:
        monkeypatch.setattr(diag, "OBSERVE_S", 60.0)                # the tap stays watched through the test
        with fake._lock:
            fake.length = 300
        assert traced.select(1)
        assert traced._attempt is not None and traced._attempt.intent == "select"
        _hqplayer_is(fake, int(PlaybackState.PLAYING), 2, 10 ** 6, reads=1)
    finally:
        edit.__exit__(None, None, None)
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 2), 10)
    with fake._lock:
        fake.track_serial += 1
        fake.state, fake.track, fake.position, fake._starting = int(PlaybackState.PLAYING), 1, 0.0, 0
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 4), 10)
    assert traced._rest_due is None and (traced._spot is None or traced._spot[0].track_id != "track-2")
    fake.takes_seek = True
    assert traced.pause()
    assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), 5.0)
    n = len(fake.commands)
    assert traced.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING), 10.0)
    assert [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")] == ["Play"]


@pytest.mark.parametrize("met", ["after the close", "at the close"])
def test_a_stop_under_way_says_nothing_of_the_rest_and_the_stop_after_it_is_one(traced, fake, monkeypatch,
                                                                                tmp_path, met):
    """HQPlayer's own stop after it refused: a stop under way (STOPREQ), then
    stopped on no entry. Under way it says nothing yet — met by a rest left
    to a later reading, or by the close itself — and the stop that follows
    is the rest: the spot at slot 2, as D6 leaves it."""
    if met == "after the close":
        att, edit = _rest_left_to_a_later_reading(traced, fake, monkeypatch, tmp_path)
        try:
            _hqplayer_is(fake, int(PlaybackState.STOPREQ), 2, 0)
            assert traced._rest_due is not None and traced._spot is None
        finally:
            edit.__exit__(None, None, None)
    else:
        att = _advancing(traced, fake, monkeypatch, tmp_path, refused=None, polls=10 ** 6)
        assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
        _hqplayer_is(fake, int(PlaybackState.PLAYING), 2, 10 ** 6)
        _hqplayer_is(fake, int(PlaybackState.STOPREQ), 2, 0)
        _refused_in_log(tmp_path)
        assert _wait(lambda: att.verdict is not None, 10.0)
        assert att.verdict["code"] == "rate_refused" and att.facts["ticks"][-1]["state"] == "stopping"
    _hqplayer_is(fake, int(PlaybackState.STOPPED), 0, 0)
    assert _wait(lambda: _said_spot(traced._last_tick) == {"index": 2, "position": 0}, 5.0)


def test_the_reading_a_rest_left_to_it_sets_the_spot_on_is_said_with_the_spot(traced, fake, monkeypatch,
                                                                              tmp_path):
    """The rest left to a later reading is set at HQPlayer's stop on no entry:
    that very reading is said at the spot — its slot and track beside the
    resume — never slot 0 with a resume a tick ahead of it."""
    said = []
    say = traced._say

    def saying(st):
        said.append((st.state, st.queue_index, st.item.track_id if st.item is not None else None,
                     _said_spot(st)))
        return say(st)
    monkeypatch.setattr(traced, "_say", saying)
    att, edit = _rest_left_to_a_later_reading(traced, fake, monkeypatch, tmp_path)
    edit.__exit__(None, None, None)
    n = len(said)
    _hqplayer_is(fake, int(PlaybackState.STOPPED), 0, 0, reads=3)
    resumed = [t for t in said[n:] if t[3] == {"index": 2, "position": 0}]
    assert resumed and resumed[0][:3] == ("stopped", 2, "track-2")


@pytest.mark.parametrize("why", ["rule", "slow"])
def test_a_spot_hqplayer_plays_after_all_is_spent(traced, fake, monkeypatch, tmp_path, why):
    """HQPlayer's own advance whose rebuild outlasts its deadline while it
    says stopped: judged before HQPlayer plays the entry — by the rate rule,
    or not_played where no rule explains it — so the spot stays at it; then
    HQPlayer plays it after all. The spot is spent at the first tick that
    reads HQPlayer playing its item, as a start of the node's spends it: a
    Pause and a Play then resume what plays, never restart it at the spot."""
    if why == "slow":
        monkeypatch.setattr(diag, "_rate_refused", lambda f, log=None: None)
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=0.5, log=False, refused=None, polls=6)
    assert _wait(lambda: att.verdict is not None, 10.0)
    assert att.verdict["code"] in ("not_played", "rate_refused")
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake) and fake.track == 2, 20.0)
    assert _wait(lambda: traced._spot is None, 5.0), traced._spot
    fake.takes_seek = True
    with fake._lock:
        fake.position = 120.0
    assert traced.pause()
    assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), 5.0)
    n = len(fake.commands)
    assert traced.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING), 10.0)
    sent = [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")]
    assert sent == ["Play"]


def test_one_playing_answer_on_the_spots_track_spends_nothing(fake, output, monkeypatch):
    """Case 2's spot: HQPlayer stopped by itself on a start it refused. The
    person tries the track again in HQPlayer's own window, and HQPlayer
    answers PLAYING on it — its position never moving — before its own stop
    again: no start was taken, so the spot stays, and Play starts that
    track. Only a position moving on the take is HQPlayer playing it."""
    mgr, b = output
    _refused_next(mgr, b, fake, monkeypatch)
    with fake._lock:
        fake.track, fake.state, fake.position = 2, int(PlaybackState.PLAYING), 0.0
        fake._starting = 50
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), 10)
    with fake._lock:
        fake.state, fake.track, fake._starting = int(PlaybackState.STOPPED), 0, 0
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), 10)
    assert b._spot is not None and (b._spot[0].track_id, b._spot[1]) == ("track-2", 0)
    assert mgr._latest_status.get("resume") == {"index": 2, "position": 0}

class HqpMeterPort:
    """HQPlayer's meter port beside a FakeHqp, as the live look of
    2026-10-22 showed it: a frame of sound every 50 ms while it plays an
    entry — whatever its Status says of the position — silence (all-zero
    frames) for `tail_s` after its own Next at an entry's end, while the
    tail plays out, and nothing while it is stopped or builds the next."""

    HEAD = (struct.pack("<IIIiffff", 1, 1, 1025, 16, 22050.0, 1024 / 44100, 2.0, 0.0)
            + struct.pack("<ffff", -20.0, -20.0, -23.0, -20.0))
    SOUND = HEAD + struct.pack("<2050f", *[0.1] * 2050)
    SILENCE = HEAD + bytes(8 * 1025)

    FRAME_S = 0.05

    def __init__(self, fake: FakeHqp, tail_s: float = 0.3):
        self.fake, self.tail_s = fake, tail_s
        # Nothing at all while set: HQPlayer building the entry it says it plays
        self.quiet = False
        # All-zero frames while it plays: a source's digital silence
        self.digital_silence = False
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self.accepts = 0
        self._stopping = threading.Event()
        # A frame every FRAME_S of the fake's clock, on each connection: when
        # the next is due there (the reader's port → its time). The test's
        # waits move the clock to it (due) and wait for it to be sent and read
        self._cv = threading.Condition()
        self._next: dict = {}
        world = getattr(fake, "world", None)
        self._ledger = world.meter if world is not None else None
        if world is not None:
            world.parts.append(self)
            fake.clock.woken.append(self._jumped)
        threading.Thread(target=self._serve, daemon=True, name="fake-meter-serve").start()

    def _jumped(self) -> None:
        with self._cv:
            self._cv.notify_all()

    # what the test's waits read (playback_clocks.World)
    def due(self):
        with self._cv:
            return min(self._next.values(), default=None)

    def step(self):
        """The longest step of the clock while it streams: a frame's."""
        with self._cv:
            return self.FRAME_S if self._next else None

    def busy(self):
        now = self.fake.clock.monotonic()
        with self._cv:
            late = [p for p, at in self._next.items() if at <= now]
        if late:
            return "the fake meter port has a frame to send"
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(self._srv, selectors.EVENT_READ)
                if sel.select(0):
                    return "the fake meter port has a connection to take"
        except (OSError, ValueError):
            pass            # closed: it takes nothing more
        return None

    def _serve(self) -> None:
        while not self._stopping.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self.accepts += 1
            try:
                port = conn.getpeername()[1]
            except OSError:
                conn.close()        # reset before it was taken: no stream for it
                continue
            with self._cv:      # its first frame is due now, before its thread runs
                self._next[port] = self.fake.clock.monotonic()
            threading.Thread(target=self._stream, args=(conn, port), daemon=True, name="fake-meter-stream").start()

    def _frame(self):
        if self.quiet:
            return None
        f = self.fake
        with f._lock:
            # a filter HQPlayer builds and then refuses (`cells`' "builds") says
            # PLAYING once while it builds: nothing leaves then
            if (f.state == int(PlaybackState.PLAYING) and f.track >= 1 and f._advancing is None
                    and f._refusing is None):
                return self.SILENCE if self.digital_silence else self.SOUND
            if f.ended_at is not None and f.clock.monotonic() - f.ended_at < self.tail_s:
                return self.SILENCE
            return None

    def _stream(self, conn, port: int) -> None:
        clock = self.fake.clock
        if self._ledger is not None:
            self._ledger.accepted(port)
        try:
            with conn:
                while not self._stopping.is_set():
                    with self._cv:
                        while not self._stopping.is_set() and (left := self._next[port] - clock.monotonic()) > 0:
                            self._cv.wait(left)
                    frame = self._frame()
                    if frame is not None:
                        if self._ledger is not None:
                            self._ledger.sending(port, 1)
                        try:
                            conn.sendall(frame)
                        except OSError:
                            return
                    with self._cv:
                        # A clock moved far on starts the frames again from now:
                        # at most one more frame at that instant, never the gap's
                        self._next[port] = max(self._next[port] + self.FRAME_S, clock.monotonic() - self.FRAME_S / 2)
                    playback_clocks.pulse.beat()
        finally:
            with self._cv:
                self._next.pop(port, None)
            if self._ledger is not None:
                self._ledger.gone(port)

    def close(self) -> None:
        self._stopping.set()
        with self._cv:
            self._cv.notify_all()
        self._srv.close()
        world = getattr(self.fake, "world", None)
        if world is not None and self in world.parts:
            world.parts.remove(self)


@pytest.fixture
def metered(traced, fake):
    """The traced backend's meter on an HqpMeterPort of its own."""
    port = HqpMeterPort(fake)
    traced._meter_attachment = hqp_meter.meter.attach("127.0.0.1", port.port, traced._sound_began)
    yield port
    port.close()


def test_a_start_its_meter_shows_while_its_status_keeps_the_position_at_0_is_played(traced, fake, monkeypatch,
                                                                                    metered):
    # a position kept at 0 while the meter shows sound: without the meter this
    # start is unknown (test_a_failure_the_slot_then_played_is_not_offered_when_it_stops)
    monkeypatch.setattr(diag, "START_LIMIT_S", 3.0)
    fake.start_polls = 100
    assert traced.select(2)
    a = _closed(timeout=10.0)
    assert a.verdict["code"] == "played", a.verdict
    assert all(t["position"] == 0.0 for t in a.facts["ticks"]) and a.facts["meter"]["runs"]
    # a Status that keeps the position at 0 cannot tell a stop short of the
    # entry's end: the meter watches on, to the attempt's close
    (session,) = a.facts["meter"]["sessions"]
    assert session["closed"] is None


def test_the_start_window_lasts_to_the_attempts_close(traced, fake, metered):
    # the start is seen at once, the position moving: the meter stays to the
    # close all the same, for an end the Status may not show
    assert traced.select(2)
    a = _closed(timeout=10.0)
    assert a.verdict["code"] == "played", a.verdict
    (session,) = a.facts["meter"]["sessions"]
    assert session["closed"] is None and metered.accepts == 1
    assert _wait(lambda: not hqp_meter.meter.metering(), 5.0)


def test_a_short_entry_whose_end_its_status_never_shows_is_played(traced, fake, monkeypatch, metered):
    # The Status keeps the position at 0 to the entry's end; the meter's frames
    # ran its length. Without them the stop reads as HQPlayer giving up
    monkeypatch.setattr(diag, "OBSERVE_S", 6.0)
    fake.start_polls, fake.length = 100, 4
    fake.world.clock.later(4.2, fake.end_now)          # its end on the test's clock
    assert traced.select(2)
    a = _closed(timeout=15.0)
    ticks = a.facts["ticks"]
    assert ticks[-1]["state"] == "stopped" and all(t["position"] == 0.0 for t in ticks), ticks
    assert a.verdict["code"] == "played", a.verdict


def test_an_attempts_start_window_is_watched_before_anyone_can_close_it(traced, monkeypatch):
    """A double-tapped Next, or a command of the owner's, may close an attempt
    the moment it is seen: its start window is watched by then, so the close
    finds it to end — never a window nobody ends, holding the socket open."""
    seen = []
    watch = hqp_meter.meter.watch

    def watching(key, attachment):
        seen.append(traced._attempt is not None and traced._attempt.id == key)
        watch(key, attachment)
    monkeypatch.setattr(hqp_meter.meter, "watch", watching)
    att = traced._watch("play", slot=1)
    assert seen == [False] and traced._attempt is att


def test_a_backend_that_let_go_takes_no_meter_when_its_link_readdresses(traced):
    """HqpLink.readdress may reach a backend between its meter's detach and
    its link's (shutdown): it attaches no meter again, so no start window of
    its own holds the next backend's socket open."""
    traced.shutdown()
    traced.readdressed()
    assert hqp_meter.meter._target is None


def test_the_tail_the_meter_shows_after_hqplayers_own_advance_is_no_start(traced, fake, monkeypatch, tmp_path,
                                                                         metered):
    metered.tail_s = 2.0
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=1.0, log=False)    # the next entry refused
    assert _wait(lambda: att.verdict is not None, 8.0)
    assert att.verdict["code"] == "rate_refused", att.verdict
    (session,) = att.facts["meter"]["sessions"]             # the tail's silence, seen and no sound in it
    assert session["first"] is not None and not att.facts["meter"]["runs"]


def test_an_advance_whose_status_lags_is_started_by_the_frames_after_its_tail(traced, fake, monkeypatch, tmp_path,
                                                                             metered):
    fake.advance_lag_polls = 100                            # the next entry's Status keeps its position at 0
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=5.0, polls=3, refused=None, log=False)
    assert _wait(lambda: att.verdict is not None, 12.0)
    assert att.verdict["code"] == "played", att.verdict
    assert all(t["position"] == 0.0 for t in att.facts["ticks"])
    assert [a.intent for a in diag.attempts()] == ["select"]     # played: not kept


# -- the position on the clock (HqpBackend._clocked) -------------------------------------
# With the meter stream closed a filter whose start takes seconds keeps Status's
# position standing still. What Now Playing and the play tracker read runs on
# the clock inside that stretch after the start the meter heard, and Status's
# takes over as it moves.

@pytest.fixture
def clocked(traced, monkeypatch):
    """Every tick of the traced backend as (when its status was asked for, the
    state, Status's position, the position handed on)."""
    ticks = []
    clock = HqpBackend._clocked

    def recorded(self, status, read_at, att):
        position = clock(self, status, read_at, att)
        ticks.append((read_at, status.state, status.position, position))
        return position
    monkeypatch.setattr(HqpBackend, "_clocked", recorded)
    return ticks


def _playing_ticks(ticks):
    return [t for t in ticks if t[1] == PlaybackState.PLAYING]


def test_a_position_kept_at_0_after_the_start_the_meter_heard_runs_on_the_clock(traced, fake, metered, clocked):
    fake.start_polls = 100
    t0 = _now()
    assert traced.select(2)
    assert _wait(lambda: any(p >= 3.0 for *_, p in clocked), 10.0)
    playing = _playing_ticks(clocked)
    assert all(raw == 0.0 for _, _, raw, _ in playing)
    # the time since the start the meter heard, never more than since the tap
    assert all(p <= at - t0 for at, _, _, p in playing)
    assert [p for *_, p in playing] == sorted(p for *_, p in playing)


def test_no_clock_without_a_start_the_meter_heard(traced, fake, clocked):
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: len(_playing_ticks(clocked)) >= 4, 10.0)
    assert all(p == raw == 0.0 for _, _, raw, p in _playing_ticks(clocked))


def test_status_takes_over_as_soon_as_its_position_moves(traced, fake, metered, clocked):
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: any(p >= 2.0 for *_, p in clocked), 10.0)       # the clock ran ahead
    with fake._lock:
        fake._starting = 0                  # Status gives its position: 1 s, while the clock reads 2 or more
    assert _wait(lambda: any(raw >= 3.0 for _, _, raw, _ in clocked), 10.0)
    moved = next(i for i, (_, _, raw, _) in enumerate(clocked) if raw > 0)
    assert all(p == raw for _, _, raw, p in clocked[moved:]) and clocked[moved][3] < clocked[moved - 1][3]


def test_a_position_that_stands_still_after_it_moved_runs_on_the_clock_from_where_it_stood(traced, fake, metered,
                                                                                          clocked):
    fake.status_extra["output_delay"] = "20000000"           # 20 s: it stands still inside the stretch
    # Status at 0 until the clock runs — the meter heard the start — then its
    # own: the fake's position moves a second at each read, and the reads a
    # start asks for come milliseconds apart, so under a stall Status had
    # moved to 4 before the meter's first frame was read, and the stand
    # began before the clock (B-526)
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: any(p > raw for _, _, raw, p in clocked), 10.0)
    with fake._lock:
        fake._starting = 0
    assert _wait(lambda: any(raw >= 3.0 for _, _, raw, _ in clocked), 10.0)
    n = len(clocked)
    fake.held_polls = 5
    assert _wait(lambda: len(clocked) >= n + 7 and fake.held_polls == 0, 20.0)
    ticks = clocked[n - 1:]
    stood = [(a, b) for a, b in zip(ticks, ticks[1:]) if b[2] == a[2]]
    assert len(stood) >= 3
    for (at0, _, raw0, p0), (at, _, raw, p) in stood:
        assert p > raw and p > p0 and p - p0 == pytest.approx(at - at0, abs=0.05)
    after = next(i for i, ((_, _, a, _), (_, _, b, _)) in enumerate(zip(ticks, ticks[1:]), 1)
                 if b != a and i > ticks.index(stood[-1][1]))
    assert all(p == raw for _, _, raw, p in ticks[after:])           # its own again: it takes over


def test_a_position_that_stands_still_after_the_stretch_is_a_stall(traced, fake, metered, clocked, monkeypatch):
    monkeypatch.setattr(hb, "CLOCK_SLACK_S", 0.5)
    fake.status_extra["output_delay"] = "1000000"            # the stretch: 1.5 s past the start heard
    t = _now()
    assert traced.select(2)
    assert _wait(lambda: clocked and clocked[-1][0] > t + 2.5, 10.0)     # past it
    n = len(clocked)
    fake.held_polls = 4
    assert _wait(lambda: len(clocked) >= n + 5 and fake.held_polls == 0, 20.0)
    ticks = clocked[n - 1:]
    assert any(b[2] == a[2] for a, b in zip(ticks, ticks[1:]))       # it stood
    assert all(p == raw for _, _, raw, p in ticks)                   # Status's all along


def test_the_clock_holds_while_hqplayer_pauses_and_runs_on_after_it(traced, fake, metered, clocked):
    fake.status_extra["output_delay"] = "20000000"           # 20 s: the pause falls inside the stretch
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: any(p >= 2.0 for *_, p in clocked), 10.0)
    assert traced.pause()
    assert _wait(lambda: clocked[-1][1] == PlaybackState.PAUSED, 5.0)
    n = len(clocked)
    assert _wait(lambda: len(clocked) >= n + 2, 8.0)
    paused = [p for _, state, _, p in clocked if state == PlaybackState.PAUSED]
    assert len(set(paused)) == 1 and paused[0] >= 2.0
    assert traced.play()
    assert _wait(lambda: clocked[-1][1] == PlaybackState.PLAYING and clocked[-1][3] >= paused[0] + 1.0, 8.0)
    after = [(at, p) for at, state, _, p in clocked[n:] if state == PlaybackState.PLAYING]
    # from the position it held, never back to 0, nor with the paused seconds in it
    assert all(p >= paused[0] for _, p in after) and after[0][1] <= paused[0] + 1.1


def test_this_nodes_own_seek_sets_the_clock(traced, fake, metered, clocked):
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: any(p >= 1.0 for *_, p in clocked), 10.0)
    t = _now()
    assert traced.seek(120)
    assert _wait(lambda: clocked[-1][0] > t + 1.0, 5.0)
    at, _, raw, p = clocked[-1]
    assert raw == 0.0 and 120.0 < p <= 120.0 + (at - t)


def test_the_clock_runs_no_further_than_the_output_delay_past_the_start_it_heard(traced, fake, metered, clocked,
                                                                                monkeypatch):
    monkeypatch.setattr(hb, "CLOCK_SLACK_S", 0.5)
    fake.status_extra["output_delay"] = "1000000"            # 1 s: a stall past 1.5 s
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: len(_playing_ticks(clocked)) >= 6, 12.0)
    positions = [p for *_, p in _playing_ticks(clocked)]
    assert max(positions) == pytest.approx(1.5) and positions[-1] == pytest.approx(1.5)


def test_a_new_take_begins_a_clock_of_its_own(traced, fake, metered, clocked):
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: any(p >= 3.0 for *_, p in clocked), 10.0)
    t = _now()
    assert traced.select(1)
    assert _wait(lambda: clocked[-1][0] > t + 1.5 and clocked[-1][1] == PlaybackState.PLAYING, 8.0)
    after = [(at, p) for at, state, _, p in clocked if at > t and state == PlaybackState.PLAYING]
    assert all(p <= at - t for at, p in after)


def test_a_take_hqplayer_moves_on_to_inside_a_window_runs_from_where_it_began(traced, fake, metered, clocked,
                                                                             monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 30.0)        # the tap's window outlasts its entry
    fake.start_polls = 100                              # both entries' positions kept at 0
    assert traced.select(1)
    assert _wait(lambda: any(p >= 3.0 for *_, p in clocked), 10.0)
    with fake._lock:                                    # its own Next with no gap: the sound runs on
        t = _now()
        fake.track, fake.position, fake._starting = 2, 0.0, 100
        fake.track_serial += 1
    assert _wait(lambda: clocked[-1][0] > t + 2.5 and clocked[-1][1] == PlaybackState.PLAYING, 8.0)
    after = [(at, p) for at, state, _, p in clocked if at > t and state == PlaybackState.PLAYING]
    # from the tick before it at most — a poll and its work — never from the take before
    assert after and all(p <= at - t + 2.0 for at, p in after)


def test_a_take_hqplayer_says_it_plays_and_does_not_sound_has_no_clock_yet(traced, fake, metered, clocked,
                                                                          monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 30.0)
    fake.start_polls = 100
    assert traced.select(1)
    assert _wait(lambda: any(p >= 2.0 for *_, p in clocked), 10.0)
    with fake._lock:                                    # its own Next onto an entry it builds, silent
        metered.quiet = True
        t = _now()
        fake.track, fake.position, fake._starting = 2, 0.0, 100
        fake.track_serial += 1
    assert _wait(lambda: clocked[-1][0] > t + 2.0, 8.0)
    assert all(p == 0.0 for at, _, _, p in clocked if at > t)        # no start heard on it yet
    metered.quiet = False
    loud = _now()
    assert _wait(lambda: clocked[-1][3] >= 1.0, 8.0)
    assert all(p <= at - loud for at, _, _, p in clocked if at > loud)


def test_now_playing_and_the_play_tracker_read_the_position_on_the_clock(fake, listens):
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    port = HqpMeterPort(fake)
    b._meter_attachment = hqp_meter.meter.attach("127.0.0.1", port.port, b._sound_began)
    try:
        fake.start_polls = 100
        assert b.select(1)
        assert _wait(lambda: tracker._play_session is not None and tracker._play_session.max_position >= 3.0,
                     10.0)
        assert mgr._latest_status["position"] >= 2.0 and fake.position == 0.0
    finally:
        b.shutdown()
        port.close()


def test_a_resume_runs_the_clock_from_its_second(traced, fake, metered, clocked):
    fake.start_polls = 100
    traced._set_spot(traced._queue.item_at(2), 60)
    t = _now()
    assert traced.play()
    assert ("Seek", {"position": "60"}) in fake.commands
    assert _wait(lambda: any(p >= 61.0 for *_, p in clocked), 10.0)
    playing = [(at, p) for at, state, _, p in clocked if at > t and state == PlaybackState.PLAYING]
    assert all(p == 0.0 or 60.0 <= p <= 60.0 + (at - t) for at, p in playing), playing


def test_a_resume_near_the_end_seeds_no_clock_of_the_entry_hqplayer_moves_on_to(traced, fake, metered, clocked,
                                                                                 monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 10.0)        # the resume's window outlasts its entry
    fake.length = 200
    traced._set_spot(traced._queue.item_at(1), 197)
    assert traced.play()
    assert ("Seek", {"position": "197"}) in fake.commands
    with fake._lock:
        fake.position = 197.0                           # HQPlayer goes there (the fake takes no Seek)
        serial = fake.track_serial
    # three seconds on the entry ends, and HQPlayer moves on by itself
    assert _wait(lambda: fake.track_serial == serial + 1 and fake.position >= 4.0, 15.0)
    back = next(i for i in range(1, len(clocked)) if clocked[i][2] < clocked[i - 1][2])
    after = [p for _, state, _, p in clocked[back:] if state == PlaybackState.PLAYING]
    assert after and all(p < 10.0 for p in after), clocked[back:]   # from its own start


def test_a_seek_near_an_entrys_end_is_no_listen_of_the_entry_after_it(fake, listens, monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 30.0)        # the tap's window outlasts its entry
    writes, _ = listens
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    port = HqpMeterPort(fake)
    b._meter_attachment = hqp_meter.meter.attach("127.0.0.1", port.port, b._sound_began)
    try:
        fake.length = 200
        assert b.select(1)
        assert _wait(lambda: tracker._play_session is not None and tracker._play_session.max_position >= 2.0,
                     10.0)
        assert b.seek(197)
        with fake._lock:
            fake.position = 197.0                       # HQPlayer goes there (the fake takes no Seek)
        assert _wait(lambda: tracker._play_session is not None and tracker._play_session.track_id == "track-2"
                     and fake.track == 2 and fake.position >= 5.0, 20.0)
        # five seconds into the entry after it: no listen of it closed, nothing near its end
        assert tracker.written(10)
        assert not [q for sql, q in writes if "listening_history" in sql and q.get("tid") == "track-2"]
        assert tracker._play_session.max_position < 10.0
    finally:
        b.shutdown()
        port.close()


def test_a_seek_to_an_entrys_end_is_no_listen_of_the_entry_after_it_gapless(fake, listens, monkeypatch):
    """Inside a tap's window the person drags to the end of the entry right
    after a tick was asked, and HQPlayer moves on at once, gapless, before
    a tick reads the entry again: the next one is no listen of that Seek."""
    monkeypatch.setattr(diag, "OBSERVE_S", 10.0)
    writes, _ = listens
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    port = HqpMeterPort(fake)
    b._meter_attachment = hqp_meter.meter.attach("127.0.0.1", port.port, b._sound_began)

    def statuses():
        with fake._lock:
            return sum(1 for c, _ in fake.commands if c == "Status")
    try:
        fake.length = 200
        assert b.select(1)
        assert _wait(lambda: tracker._play_session is not None and tracker._play_session.max_position >= 2.0,
                     10.0)
        n = statuses()
        assert _wait(lambda: statuses() > n, 5.0)       # a tick was just asked
        assert b.seek(200)
        with fake._lock:                                # the fake takes no Seek: HQPlayer's Next, gapless
            fake.track, fake.position, fake._starting = 2, 0.0, 0
            fake.track_serial += 1
        assert _wait(lambda: tracker._play_session is not None and tracker._play_session.track_id == "track-2"
                     and fake.position >= 5.0, 15.0)
        assert tracker.written(10)
        assert not [q for sql, q in writes if "listening_history" in sql and q.get("tid") == "track-2"]
        assert tracker._play_session.max_position < 10.0
    finally:
        b.shutdown()
        port.close()


def test_a_stall_long_after_the_start_is_no_listen(fake, listens, monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 1.5)
    writes, _ = listens
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    port = HqpMeterPort(fake)
    b._meter_attachment = hqp_meter.meter.attach("127.0.0.1", port.port, b._sound_began)
    try:
        fake.length = 300
        assert b.select(1)
        assert _wait(lambda: tracker._play_session is not None and tracker._play_session.max_position >= 2.0,
                     10.0)
        assert _wait(lambda: b._attempt is None and not hqp_meter.meter.metering(), 10.0)
        with fake._lock:
            fake.position = 146.0                       # minutes into the entry
        assert _wait(lambda: tracker._play_session.max_position >= 147.0, 5.0)
        with fake._lock:
            fake._starting = 8                          # a stall: HQPlayer says it plays, nothing moves
        n = len([c for c, _ in fake.commands if c == "Status"])
        assert _read_on(fake, lambda: len([c for c, _ in fake.commands if c == "Status"]) >= n + 7, 15)
        assert b.select(2)                              # the listener skips on
        assert _wait(lambda: any("listening_history" in sql and q.get("tid") == "track-1" for sql, q in writes),
                     10.0)
        row = next(q for sql, q in writes if "listening_history" in sql and q.get("tid") == "track-1")
        # Status never passed 148 s of 300: a skip, never a completed listen
        assert row["dur"] < 150.0 and not row["comp"], row
    finally:
        b.shutdown()
        port.close()


# _clocked driven directly: Status ticks made up, the meter's sound as the
# attempt keeps it

_URI_A, _URI_B = "file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac"


def _status(state, serial, position, *, uri=_URI_A, delay=None):
    return TrackStatus(state=state, track_index=1 if uri == _URI_A else 2, track_id="", position=position,
                       length=300.0, volume=-3.0, uri=uri, track_serial=serial, output_delay=delay)


def _in_transit(serial, position, *, uri=_URI_B):
    """An answer naming `uri`'s take while its index and length are still
    entry 1's (FakeHqp._transit's shape)."""
    return TrackStatus(state=PlaybackState.PLAYING, track_index=1, track_id="", position=position,
                       length=300.0, volume=-3.0, uri=uri, track_serial=serial)


def test_an_answer_in_transit_runs_on_from_a_seek_of_the_nodes_sent_since(fake):
    """A Seek of the node's, then a Next before the poller reads again: the
    answer in transit gives the Seek's second under the next entry's URI. It
    runs on from the Seek, as it would from the last own answer — read as
    the next entry's, that track was shown and credited at the Seek's second."""
    b = HqpBackend(emit=lambda *_: None, queue=CanonicalQueue())
    t = 1000.0
    assert not b._runs_on(_status(PlaybackState.PLAYING, 5, 43.0), t)      # entry 1's own reading
    b._seek_mark = (150.0, t + 0.2, None)                                  # the node's Seek, taken
    assert b._runs_on(_in_transit(6, 150.1), t + 0.4)                      # its Next, in transit
    assert not b._runs_on(_status(PlaybackState.PLAYING, 6, 0.2, uri=_URI_B), t + 0.6)  # entry 2's own


def test_answers_run_on_for_two_seconds_at_most_from_the_first(fake, caplog):
    """A take misread as running on is read as it stands two seconds after
    the first answer that did: one misreading never lasts the track (Now
    Playing at 0:00, its listen a 0 % skip) — and it is said, once."""
    b = HqpBackend(emit=lambda *_: None, queue=CanonicalQueue())
    t = 1000.0
    assert not b._runs_on(_status(PlaybackState.PLAYING, 5, 0.4), t)
    for dt in (0.5, 1.0, 2.4):
        assert b._runs_on(_in_transit(6, 0.4 + dt), t + dt)
    with caplog.at_level("INFO", logger="playback.hqp_backend"):
        assert not b._runs_on(_in_transit(6, 3.1), t + 2.7)                # past the bound: its own
        assert not b._runs_on(_in_transit(6, 4.1), t + 3.7)                # and so on
    assert caplog.text.count("read as they stand from now") == 1, caplog.text


def test_a_resume_is_its_own_take_never_one_in_transit(fake):
    """A resume — SelectTrack, Seek, Play — on the entry HQPlayer last
    answered paused, its stream handed again under another URI: the first
    answer names the new take at the Seek's second, with the entry's index
    and length. It is the start's own entry, read as it stands: run on, it
    was shown at 0:00 and the listen carried to it restarted."""
    b = HqpBackend(emit=lambda *_: None, queue=CanonicalQueue())
    t = 1000.0
    paused = TrackStatus(state=PlaybackState.PAUSED, track_index=1, track_id="", position=149.6,
                         length=300.0, volume=-3.0, uri=_URI_A, track_serial=5)
    assert not b._runs_on(paused, t)
    b._seek_mark = (150.0, t + 0.5, diag.Attempt(intent="resume", slot=1))     # the start's own Seek
    assert not b._runs_on(_in_transit(6, 150.2), t + 0.8)


def _sound(t0, start, last=None):
    """What the meter showed by a tick: sound from `start` on — to `last`, or still."""
    return lambda at: {"sessions": [{"open": t0, "first": t0 + 0.05, "closed": None}],
                       "runs": [{"since": t0, "start": start, "last": at + 0.05 if last is None else last,
                                 "frames": 100}]}


def _attempt_at(t0):
    att = diag.Attempt(intent="select", slot=1)
    att.started, att.t0, att.take = t0 - 1.0, t0, t0
    return att


def _clock_tick(b, att, sound, status, at):
    att.tick(status, hb.STATE_NAMES.get(status.state, "unknown"), at, sound(at))
    return b._clocked(status, at, att)


@pytest.fixture
def bare(fake):
    return HqpBackend(emit=lambda *_: None, queue=CanonicalQueue())


def test_a_seek_sent_after_a_tick_was_asked_moves_nothing_that_tick_read(bare):
    t0 = time.monotonic() - 30.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    for k in (1, 2, 3):
        _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + k)
    before = _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 4)
    # the start of another entry at 200 s, its Seek sent after the next
    # tick's Status was asked and before that tick reached the clock
    bare._seek_mark = (200.0, t0 + 5.2, None)
    assert _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 5) == pytest.approx(
        before + 1.0)


def test_a_starts_own_seek_moves_no_clock_of_the_take_that_plays(bare):
    t0 = time.monotonic() - 30.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    for k in (1, 2, 3):
        _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + k)
    # another entry's start at 200 s took its Seek; the next tick still
    # reads the take that played
    bare._seek_mark = (200.0, t0 + 3.5, diag.Attempt(intent="select", slot=2))
    assert _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 4) == pytest.approx(3.8)


def test_a_seek_of_the_persons_before_the_start_was_heard_seeds_no_clock(bare):
    t0 = time.monotonic() - 30.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    bare._seek_mark = (197.0, t0 + 0.1, None)           # it may be the entry's before
    _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 1)
    assert _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 2) == pytest.approx(1.8)
    # nor does a tick after it take it
    assert _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 3) == pytest.approx(2.8)


def test_a_seek_of_the_persons_after_the_start_was_heard_sets_the_clock_it_begins(bare):
    t0 = time.monotonic() - 30.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 1)
    assert bare._clock is None                          # the start not heard yet
    bare._seek_mark = (60.0, t0 + 1.5, None)
    assert _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 2) == pytest.approx(60.5)


def test_a_seek_to_an_entrys_end_seeds_no_clock_of_the_entry_hqplayer_moves_on_to_gapless(bare):
    """The person drags to the end of entry A after the tick at t0 + 5 was
    asked; HQPlayer moves on to B at once, one run of sound, before a tick
    reads A again: B's clock begins at its own start."""
    t0 = time.monotonic() - 60.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    for k in range(1, 6):
        _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, float(k)), t0 + k)
    bare._seek_mark = (300.0, t0 + 5.3, None)
    out = [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 6, float(k), uri=_URI_B), t0 + 6 + k)
           for k in range(4)]
    assert all(p < 10.0 for p in out), out


@pytest.mark.parametrize("read", [True, False])
def test_a_resumes_own_seek_seeds_only_the_entry_it_selected(bare, read):
    """A resume near the end of entry A — its SelectTrack, Seek 297, Play —
    then HQPlayer's gapless move onto B, whether a tick read A first or
    not: B's clock begins at 0, A's at the resume's second."""
    t0 = time.monotonic() - 60.0
    _clock_tick(bare, _attempt_at(t0 - 5.0), _sound(t0 - 6.0, t0 - 5.8, last=t0 - 5.0),
                _status(PlaybackState.STOPPED, 4, 0.0, uri=""), t0 - 0.5)
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    bare._seek_mark = (297.0, t0 + 0.1, att)            # the resume's own Seek
    if read:
        out_a = [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + k) for k in (1, 2, 3)]
        assert out_a[-1] == pytest.approx(297.0 + 2.8)    # set at the start heard, t0 + 0.2
    out_b = [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 6, 0.0, uri=_URI_B), t0 + k)
             for k in (4, 5, 6)]
    assert all(p < 10.0 for p in out_b), out_b


def test_a_superseded_starts_seek_seeds_no_clock_of_the_take_that_plays(bare):
    t0 = time.monotonic() - 60.0
    _clock_tick(bare, _attempt_at(t0 - 5.0), _sound(t0 - 6.0, t0 - 5.8, last=t0 - 5.0),
                _status(PlaybackState.STOPPED, 4, 0.0, uri=""), t0 - 0.5)
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    bare._seek_mark = (60.0, t0 + 0.05, diag.Attempt(intent="select", slot=1))
    out = [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 6, 0.0, uri=_URI_B), t0 + k)
           for k in (1, 2, 3)]
    assert out == pytest.approx([0.0, 1.8, 2.8]), out


def test_a_seek_of_the_persons_inside_the_stretch_sets_the_clock_and_the_stretch_stays(bare):
    t0 = time.monotonic() - 30.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    for k in (1, 2):
        _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + k)
    bare._seek_mark = (120.0, t0 + 2.5, None)
    assert _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + 3) == pytest.approx(120.5)
    # the stretch ends 3.5 s (no output delay given) and 2 s past the start
    # heard, t0 + 0.2: the clock goes no further than 120 + 3.2
    later = [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0), t0 + k) for k in (4, 5, 6, 7, 8)]
    assert later[-1] == pytest.approx(123.2) and later[-1] == later[-2]


def test_on_hqplayer_5_the_same_entry_played_again_runs_no_clock_before_its_start_is_heard(bare):
    t0 = time.monotonic() - 60.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    for k in range(1, 6):               # a 19 s delay: the first take's stretch lasts to t0 + 21.2
        _clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, None, float(k), delay=19.0), t0 + k)
    assert bare._clock is not None
    # played again (a tap on the same slot): HQPlayer builds it, nothing
    # sounds after t0 + 6, and Status stands at 0
    again, quiet = _attempt_at(t0 + 6.5), _sound(t0, t0 + 0.2, last=t0 + 6.0)
    out = [_clock_tick(bare, again, quiet, _status(PlaybackState.PLAYING, None, 0.0, delay=19.0), t0 + 7 + k)
           for k in range(4)]
    assert out == [0.0] * 4


def test_a_pause_holds_what_the_last_playing_tick_handed_on(bare):
    t0 = time.monotonic() - 60.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    last = [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0, delay=19.0), t0 + k)
            for k in range(1, 13)][-1]
    # the paused Status gives no output delay: the take's longest still bounds the stretch
    paused = _clock_tick(bare, att, sound, _status(PlaybackState.PAUSED, 5, 0.0), t0 + 13)
    assert last == pytest.approx(11.8) and paused == pytest.approx(last)


def test_a_pause_and_a_play_on_run_the_clock_no_further_than_the_stretch(bare):
    t0 = time.monotonic() - 60.0
    att, sound = _attempt_at(t0), _sound(t0, t0 + 0.2)
    outs = [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0, delay=1.0), t0 + k)
            for k in (1, 2)]
    outs.append(_clock_tick(bare, att, sound, _status(PlaybackState.PAUSED, 5, 0.0, delay=1.0), t0 + 2.5))
    outs += [_clock_tick(bare, att, sound, _status(PlaybackState.PLAYING, 5, 0.0, delay=1.0), t0 + k)
             for k in (3, 4, 5, 6)]
    # the start heard by the second tick; held over the pause where the last
    # playing tick read it, run on from the play on to the end of the
    # stretch — the 1 s delay and 2 s past the start heard, t0 + 0.2 — and no
    # further
    assert outs == pytest.approx([0.0, 1.8, 1.8, 1.8, 2.0, 2.0, 2.0])


def test_no_advance_at_the_playlists_end_nor_for_a_stop_hqplayer_did_not_move_on_from(traced, fake,
                                                                                       monkeypatch, tmp_path):
    _refusing(traced, fake, monkeypatch, tmp_path, refused=None)
    fake.length = 4
    assert traced.select(2)             # the last entry, played to its end: its Next finds none
    assert _closed().intent == "select"
    assert _wait(lambda: fake.state == int(PlaybackState.STOPPED) and fake.track_serial == 2, 8.0)
    _polls(fake, 2)
    assert traced._attempt is None and [a.intent for a in diag.attempts()] == ["select"]
    fake.length = 300
    assert traced.select(1)
    assert _wait(lambda: len(diag.attempts()) == 2)
    # a stop from HQPlayer's own window in the entry's last seconds: its
    # track_serial stays, so it is no advance — the last seconds alone would open one
    with fake._lock:
        fake.position = fake.length - 4.5
    _polls(fake, 2)
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)
    _polls(fake, 2)
    assert traced._attempt is None
    # an entry clicked mid-track in its window, which it refuses: one more, nowhere near the end
    assert traced.select(1)
    assert _wait(lambda: len(diag.attempts()) == 3)
    with fake._lock:
        fake.track_serial += 1
        fake.state, fake.track = int(PlaybackState.STOPPED), 0
    _polls(fake, 2)
    assert traced._attempt is None and [a.intent for a in diag.attempts()] == ["select"] * 3


# -- What was measured on engine 6.2.4 (hqp_rate_check): "up", and FFT and FIR at 1:1 -------
# The fake plays HQPlayer 6.2.4 as it was measured (test_hqp_rate_check.UP_MATRIX):
# its own PCM lists, a filter in both slots at a fixed output rate, the queue's
# first file the cell's source — a DSD64 one taken in at 176.4 kHz — and its log
# written as it acts, read here after the close.

def _measured_hqp(backend, fake, monkeypatch, tmp_path, name, cell):
    import hqp_atlas
    from hqp_rate_check import Sources
    from playback import hqp_load
    from test_hqp_rate_check import DSD64, UP_CELLS, UP_MATRIX
    lists = json.loads(_LISTS_624.read_text(encoding="utf-8"))
    pcm = lists["pcm"]
    src, out = UP_CELLS[cell]
    _settings_xml(tmp_path, ("0", "0"), 1)
    fake.log_path = tmp_path / "HQPlayer6Desktop.log"
    fake.log_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(diag, "local_log_dir", lambda: tmp_path)
    monkeypatch.setattr(hqp_atlas, "SHIPPED", tmp_path / "shipped.json")
    monkeypatch.setattr(settings, "hqp_atlas_overlay", "")
    dsd = src == DSD64
    monkeypatch.setattr(hqp_load, "sources", lambda openers: (Sources({}, dsd=1, first_dsd=DSD64) if dsd
                                                              else Sources({src: 1}, first=src)))
    fake.sources["A [TR24]/01.flac"] = (src, dsd)
    fake.cells = lambda f, rate, d, o: next((UP_MATRIX[f][c] for c, (s, r) in UP_CELLS.items()
                                             if (s, r) == (DSD64 if d else rate, o)), "plays")
    fake.replies["GetInfo"] = ('<GetInfo name="fake" product="Signalyst HQPlayer Desktop" version="6" '
                               'platform="Linux" engine="6.2.4"/>')
    fake.replies["GetModes"] = ("<GetModes>" + "".join(f'<ModesItem index="{m["index"]}" name="{m["name"]}" '
                                                       f'value="{m["value"]}"/>' for m in lists["modes"])
                                + "</GetModes>")
    fake.replies["GetRates"] = ("<GetRates>" + "".join(f'<RatesItem index="{r["index"]}" rate="{r["rate"]}"/>'
                                                       for r in pcm["rates"]) + "</GetRates>")
    fake.replies["GetFilters"] = ("<GetFilters>" + "".join(
        f'<FiltersItem index="{f["index"]}" name="{f["name"]}" value="{f["value"]}" arg="{f["arg"]}" '
        f'description="{f["description"]}"/>' for f in pcm["filters"]) + "</GetFilters>")
    fake.replies["GetShapers"] = ("<GetShapers>" + "".join(
        f'<ShapersItem index="{s["index"]}" name="{s["name"]}" value="{s["value"]}" description=""/>'
        for s in pcm["shapers"]) + "</GetShapers>")
    index = next(f["index"] for f in pcm["filters"] if f["name"] == name)
    rate = next(r["index"] for r in pcm["rates"] if r["rate"] == out)
    fake.replies["State"] = (f'<State mode="1" rate="{rate}" filter="{index}" filter1x="{index}" '
                             f'filterNx="{index}" shaper="7" volume="-3"/>')
    fake.active.update(mode="PCM", filter=name, shaper="TPDF", rate=out)
    backend._info_due = True
    backend.poke()
    assert _wait(lambda: backend.info.get("engine") == "6.2.4", 5.0)


# (filter, cell) → the verdict's code and cause, closed at HQPlayer's first stop or
# watched to the window, and its sentence once the log is read
_CELLS_624 = {
    ("closed-form", "88.2k->44.1k"): (
        "rate_refused", "filter", "refused",
        "HQPlayer describes closed-form as 2^x up: 44.1 kHz is under 88.2 kHz, and HQPlayer stopped on this track. "
        "HQPlayer's log: “Requested filter not possible with this rate combination 88200/44100, stop”."),
    ("sinc-medium", "352.8k->176.4k"): (
        "rate_refused", "filter", "refused",
        "HQPlayer describes sinc-medium as Any up: 176.4 kHz is under 352.8 kHz, and HQPlayer stopped on this "
        "track. HQPlayer's log: “clHQPlayerEngine::Execute(): lInRate > lOutRate”."),
    ("FFT", "44.1k->44.1k"): (
        "rate_refused", "filter", "refused",
        "HQPlayer refused FFT at the source's own rate (1:1) on engine 6.2.4, and it stopped on this 44.1 kHz "
        "track. HQPlayer's log: “Requested filter not possible with this rate combination 44100/44100, stop”."),
    ("poly-sinc-ext2-short", "DSD64->88.2k"): (
        "rate_refused", "filter", "window",
        "HQPlayer describes poly-sinc-ext2-short as Int up: 88.2 kHz is under the 176.4 kHz HQPlayer converted "
        "this DSD64 track to, and HQPlayer stopped on this track. HQPlayer's log: “Requested filter not possible "
        "with this rate combination 176400/88200, stop”."),
    ("sinc-medium", "DSD64->88.2k"): (
        "rate_refused", "filter", "window",
        "HQPlayer describes sinc-medium as Any up: 88.2 kHz is under the 176.4 kHz HQPlayer converted this DSD64 "
        "track to, and HQPlayer stopped on this track. HQPlayer's log: “clHQPlayerEngine::Execute(): lInRate > "
        "lOutRate”."),
    # 1:1 is never judged: with a DSD track HQPlayer's line speaks alone
    ("none", "DSD64->352.8k"): (
        "rate_refused", "line", "window",
        "HQPlayer stopped on it: “Requested filter not possible with this rate combination 176400/352800, stop”."),
}


@pytest.mark.parametrize("name,cell", list(_CELLS_624), ids=lambda v: str(v))
def test_engine_6_2_4s_stops_are_judged_as_measured(traced, fake, monkeypatch, tmp_path, name, cell):
    code, cause, end, sentence = _CELLS_624[name, cell]
    _measured_hqp(traced, fake, monkeypatch, tmp_path, name, cell)
    monkeypatch.setattr(diag, "OBSERVE_S", 3.0)
    assert traced.select(1)
    a = _closed(timeout=10.0)
    # a PCM track's stop the rule names closes at once; a DSD track's waits: only the log names its rate
    assert a.end == end, a.verdict
    assert _wait(lambda: a.hqp_log is not None and "HQPlayer" in a.verdict["sentence"]
                 and (a.verdict["code"], a.verdict.get("cause")) == (code, cause), 5.0), a.verdict
    assert _wait(lambda: a.verdict["sentence"] == sentence, 5.0), a.verdict["sentence"]
    # a DSD track is known as one — from Status where it played a moment (sinc-medium's build), else from its
    # file row: stopped, HQPlayer sends no source
    if cell.startswith("DSD64"):
        assert (a.facts["rate"]["source"], a.facts["rate"]["dsd"]) == (2822400, True)
    else:
        assert not a.facts["rate"]["dsd"]


def test_an_up_filter_not_tried_that_stops_is_judged_at_the_window_and_said_as_a_stop(traced, fake, monkeypatch,
                                                                                       tmp_path):
    # sinc-short, described "up", was never tried under the source's rate: HQPlayer may stop there. Here it does,
    # as the three tried did, and nothing in its log says so: the attempt waits for the window, then says the stop
    _measured_hqp(traced, fake, monkeypatch, tmp_path, "sinc-short", "88.2k->44.1k")
    fake.cells = lambda f, rate, dsd, out: "stops" if (f, rate, out) == ("sinc-short", 88200, 44100) else "plays"
    fake.log_path = None
    monkeypatch.setattr(diag, "OBSERVE_S", 3.0)
    assert traced.select(1)
    a = _closed(timeout=10.0)
    assert a.end == "window" and a.facts["closed"] - a.facts["t0"] >= 3.0, a.verdict
    assert (a.verdict["code"], a.verdict["cause"]) == ("rate_refused", "filter")
    assert a.verdict["sentence"] == ("HQPlayer describes sinc-short as Any up: 44.1 kHz is under 88.2 kHz, and "
                                     "HQPlayer stopped on this track.")


@pytest.mark.parametrize("name,cell", [("poly-sinc-ext2", "88.2k->44.1k"), ("FFT", "352.8k->176.4k"),
                                       ("FIR", "44.1k->88.2k"), ("closed-form", "DSD64->352.8k"),
                                       ("none", "44.1k->88.2k"), ("sinc-M", "352.8k->176.4k")], ids=str)
def test_engine_6_2_4s_plays_are_played_and_nothing_names_a_stop(traced, fake, monkeypatch, tmp_path, name, cell):
    _measured_hqp(traced, fake, monkeypatch, tmp_path, name, cell)
    if name == "sinc-M":
        fake.start_polls = 3            # its Status still at 0 for a while after the Play
    assert traced.select(1)
    a = _closed(timeout=10.0)
    assert a.verdict["code"] == "played", a.verdict
    # the rule over the slot's facts names no stop either
    assert not diag.names_cause(a.facts["rate"])


def test_a_filter_hqplayer_builds_and_then_refuses_is_no_start_with_its_meter_open(traced, fake, monkeypatch,
                                                                                    tmp_path, metered):
    # sinc-medium at 176.4 kHz from 352.8 kHz: one PLAYING status at 0 s while it builds, nothing on the meter,
    # then its refusal — judged at HQPlayer's first stop, as without the meter
    code, cause, end, _ = _CELLS_624["sinc-medium", "352.8k->176.4k"]
    _measured_hqp(traced, fake, monkeypatch, tmp_path, "sinc-medium", "352.8k->176.4k")
    assert traced.select(1)
    a = _closed(timeout=10.0)
    assert (a.end, a.verdict["code"], a.verdict.get("cause")) == (end, code, cause), a.verdict
    assert a.facts["meter"]["runs"] == []


def test_the_screen_says_what_engine_6_2_4_did_before_play(fake, output, monkeypatch, tmp_path):
    from hqp_rate_check import Sources
    from playback import hqp_load
    mgr, b = output
    hqp_router = _screen(monkeypatch)
    monkeypatch.setattr(hqp_router, "manager", mgr)
    _measured_hqp(b, fake, monkeypatch, tmp_path, "closed-form", "88.2k->44.1k")
    monkeypatch.setattr(hqp_load, "sources", lambda openers: Sources({44100: 1, 88200: 2, 96000: 1}, dsd=1,
                                                                    first=44100))
    assert _rate_said(hqp_router.get_state(dsp=True)) == {"filter": [
        "HQPlayer describes closed-form as 2^x up. On engine 6.2.4 HQPlayer stopped with closed-form under the "
        "source's rate, so it will stop on the 88.2 kHz and 96 kHz tracks in the queue at 44.1 kHz.",
        "Filters described with “up” are made for upsampling, not for decimation: pick one HQPlayer describes "
        "without “up”, or as the output rate the tracks' own or a power-of-two multiple of it.",
        "The DSD tracks in the queue are not checked."]}
    # sinc-M there: its words for the tracks of its family, no stop, nothing to pick; of the 96 kHz ones,
    # downward across the families, nothing was measured
    fake.replies["State"] = fake.replies["State"].replace('filter="50" filter1x="50" filterNx="50"',
                                                          'filter="54" filter1x="54" filterNx="54"')
    assert _rate_said(hqp_router.get_state(dsp=True)) == {"filter": [
        "HQPlayer describes sinc-M as 2^x up, and the 88.2 kHz tracks in the queue are above 44.1 kHz. Filters "
        "described with “up” are made for upsampling, not for decimation; on engine 6.2.4 HQPlayer converted "
        "352.8 kHz to 176.4 kHz with sinc-M and did not stop.",
        "The DSD tracks in the queue are not checked."]}
    # FFT at 44.1 kHz: the 44.1 kHz tracks at 1:1; nothing is said of those above it
    fake.replies["State"] = fake.replies["State"].replace('filter="54" filter1x="54" filterNx="54"',
                                                          'filter="6" filter1x="6" filterNx="6"')
    assert _rate_said(hqp_router.get_state(dsp=True))["filter"][:2] == [
        "HQPlayer refused FFT at the source's own rate (1:1) on engine 6.2.4, so it will stop on the 44.1 kHz "
        "tracks in the queue.",
        "Pick another filter, or another output rate."]
    # another major: nothing of what was measured on 6.2.4
    fake.replies["GetInfo"] = fake.replies["GetInfo"].replace('engine="6.2.4"', 'engine="7.0.1"')
    b._info_due = True
    b.poke()
    assert _wait(lambda: b.info.get("engine") == "7.0.1", 5.0)
    assert "rate_check" not in hqp_router.get_state(dsp=True)


def test_hqplayers_error_text_reaches_the_caller(fake):
    fake.replies["SetFilter"] = '<SetFilter result="Error">Filter not available in this mode</SetFilter>'
    c = HQPlayerClient("127.0.0.1", fake.port)
    assert c.connect()
    try:
        assert c.set_filter(3) is False
        assert c.refusal() == "Filter not available in this mode"
        assert c.last_error.command == "SetFilter"
        fake.replies["SetFilter"] = "<SetFilter/>"      # a bare answer is acceptance
        assert c.set_filter(3) is True and c.last_error is None
    finally:
        c.disconnect()


def test_an_answer_that_refuses_is_no_success(fake):
    """Fifteen commands said True for any answer: a fixed volume answers
    <Volume result="Error" /> (Direct SDM, Desktop 6.2.3, seen live), and
    HQPlayer 6 without internet access refuses every state change so."""
    c = HQPlayerClient("127.0.0.1", fake.port)
    assert c.connect()
    try:
        calls = {"Pause": c.pause, "Stop": c.stop, "Next": c.next, "Previous": c.previous,
                 "Forward": c.forward, "Backward": c.backward, "Seek": lambda: c.seek(30),
                 "VolumeUp": c.volume_up, "VolumeDown": c.volume_down,
                 "VolumeMute": c.volume_mute, "Volume": lambda: c.set_volume(-3.0),
                 "PlaylistClear": c.playlist_clear, "PlaylistRemove": lambda: c.playlist_remove(1),
                 "SetRepeat": lambda: c.set_repeat(RepeatMode.ALL),
                 "SetRandom": lambda: c.set_random(True)}
        for command, call in calls.items():
            fake.replies[command] = f'<{command} result="Error" />'
            assert call() is False, command
            assert c.last_error.command == command
            fake.replies[command] = f"<{command}/>"
            assert call() is True, command
        # one rule with the error ring: an answer neither OK nor bare is no success
        fake.replies["Stop"] = '<Stop result="Busy" />'
        assert c.stop() is False and c.last_error.result == "Busy"
    finally:
        c.disconnect()


def test_a_fixed_volume_is_named_where_hqplayer_says_only_error(fake):
    fake.replies["Volume"] = '<Volume result="Error" />'
    fake.replies["VolumeRange"] = '<VolumeRange enabled="0" adaptive="0" min="-60" max="0"/>'
    c = HQPlayerClient("127.0.0.1", fake.port)
    assert c.connect()
    try:
        assert c.set_volume(0.0) is False
        assert c.volume_refusal() == VOLUME_FIXED
        fake.replies["VolumeRange"] = '<VolumeRange enabled="1" adaptive="0" min="-60" max="0"/>'
        assert c.set_volume(0.0) is False
        assert c.volume_refusal() == "HQPlayer refused Volume"
        # its own words stand, whatever the range says (a missing `enabled` reads fixed)
        fake.replies["VolumeRange"] = '<VolumeRange min="-60" max="0"/>'
        fake.replies["Volume"] = '<Volume result="Error">not authenticated and no internet access</Volume>'
        assert c.set_volume(0.0) is False
        assert c.volume_refusal() == "not authenticated and no internet access"
    finally:
        c.disconnect()


def test_a_volume_command_that_lost_the_connection_asks_nothing_more(fake):
    # A range asked on a dead socket was a second, made-up failure in the
    # ring support diagnostics ship
    HQPlayerClient._error_ring.clear()
    c = HQPlayerClient("127.0.0.1", fake.port, timeout=0.3)
    assert c.connect()
    fake.silence(1.0)
    assert c.volume_up() is False and not c.is_connected()
    assert c.volume_refusal() == "VolumeUp: no answer within 0.3 s"
    assert [e["during"] for e in HQPlayerClient.last_errors()] == ["VolumeUp"]


def test_a_command_hqplayer_refuses_is_logged_in_its_words(fake, caplog):
    fake.replies["Stop"] = '<Stop result="Error">not authenticated and no internet access</Stop>'
    fake.replies["Volume"] = '<Volume result="Error" />'
    fake.replies["PlaylistClear"] = '<PlaylistClear result="Error">busy</PlaylistClear>'
    b = HqpBackend(emit=lambda *_: None, queue=CanonicalQueue())
    assert b.stop() is False and b.set_volume(-10.0) is False
    assert b.queue_clear_after_current(lambda: None) is False
    assert "HQPlayer did not take Stop: not authenticated and no internet access" in caplog.text
    assert "HQPlayer did not take Volume: HQPlayer refused Volume" in caplog.text
    assert "HQPlayer did not take PlaylistClear: busy" in caplog.text


def test_a_slot_hqplayer_does_not_remove_stays_in_the_queue(fake):
    # Mirror first: the canonical queue drops the slot only once HQPlayer did
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    try:
        fake.replies["PlaylistRemove"] = '<PlaylistRemove result="Error">busy</PlaylistRemove>'
        with pytest.raises(RuntimeError, match="HQPlayer did not remove it: busy"):
            mgr.remove(2)
        assert len(mgr.queue) == 2 and len(fake.playlist) == 2
        del fake.replies["PlaylistRemove"]
        assert mgr.remove(2) is True
        assert len(mgr.queue) == 1 and len(fake.playlist) == 1
    finally:
        b.shutdown()


def test_a_refused_removal_is_not_called_a_changed_queue(fake, monkeypatch):
    from fastapi import HTTPException
    from routers import player as player_router
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    monkeypatch.setattr(player_router, "manager", mgr)
    try:
        fake.replies["PlaylistRemove"] = ('<PlaylistRemove result="Error">not authenticated '
                                          'and no internet access</PlaylistRemove>')
        with pytest.raises(HTTPException) as e:
            player_router.remove(player_router.RemoveRequest(index=2, track_id="track-2"))
        assert e.value.status_code == 503
        assert e.value.detail == ("HQPlayer did not remove it: not authenticated "
                                  "and no internet access")
        # the slot holding another track is the queue having moved
        with pytest.raises(HTTPException) as e:
            player_router.remove(player_router.RemoveRequest(index=2, track_id="track-1"))
        assert e.value.status_code == 409
    finally:
        b.shutdown()


def test_a_playlist_that_is_no_mirror_is_not_edited_by_index(fake):
    # An HQPlayer restarted empty, or holding an external playlist: the
    # removal is the queue's alone — by index it would refuse, or take an
    # entry that is not ours
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    b = _attach(mgr)
    try:
        b._mirror = "drift"
        assert mgr.remove(2) is True
        assert len(mgr.queue) == 1 and len(fake.playlist) == 2
        assert "PlaylistRemove" not in [c for c, _ in fake.commands]
    finally:
        b.shutdown()


def test_an_insert_hqplayer_cannot_make_room_for_doubles_nothing(fake):
    mgr = PlaybackManager()
    mgr.queue.replace([_item(f"E:/Music/A/0{n}.flac", n) for n in (1, 2, 3)])
    b = _attach(mgr)
    try:
        fake.replies["PlaylistRemove"] = '<PlaylistRemove result="Error" />'
        nine = _item("E:/Music/B/01.flac", 9)
        assert b.queue_insert_next([nine], 1) == ([nine], 1)
        assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                                 "file:///E:/Music/A/03.flac", "file:///E:/Music/B/01.flac"]
        assert b.drift
    finally:
        b.shutdown()


def test_a_radio_clear_hqplayer_refuses_keeps_the_queue(fake):
    mgr = PlaybackManager()
    mgr.queue.replace([_item(f"E:/Music/A/0{n}.flac", n) for n in (1, 2, 3)])
    b = _attach(mgr)
    try:
        fake.replies["PlaylistClear"] = '<PlaylistClear result="Error" />'
        gen = mgr.queue.generation
        assert mgr.clear_for_radio(lambda: None, station=lambda: None) == gen
        assert len(mgr.queue) == 3 and len(fake.playlist) == 3
    finally:
        b.shutdown()


def test_a_new_order_hqplayer_refuses_keeps_the_queues(fake):
    from playback.base import ReorderPlan
    mgr = PlaybackManager()
    items = [_item(f"E:/Music/A/0{n}.flac", n) for n in (1, 2, 3)]
    mgr.queue.replace(items)
    b = _attach(mgr)
    try:
        fake.replies["PlaylistRemove"] = '<PlaylistRemove result="Error">busy</PlaylistRemove>'
        plan = ReorderPlan(seamless=True, status_idx=1, new_status_idx=1, old_before=[],
                           new_before=[], old_after=items[1:], new_after=[items[2], items[1]],
                           order=[items[0], items[2], items[1]], items=items, output=b)
        with pytest.raises(RuntimeError, match="HQPlayer did not take the new order: busy"):
            mgr.apply_reorder(plan)
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
        assert len(fake.playlist) == 3 and b.drift
    finally:
        b.shutdown()


def test_the_volume_step_keeps_to_hqplayers_range_and_a_fixed_one_says_why(fake):
    from fastapi import HTTPException
    from routers import hqplayer as hqp_router

    def step(delta):
        return hqp_router.nudge_volume(hqp_router.VolumeRequest(delta=delta))
    fake.replies["VolumeRange"] = '<VolumeRange enabled="1" adaptive="0" min="-60" max="0"/>'
    fake.replies["State"] = '<State volume="-0.5"/>'
    assert step(1) == {"volume": 0.0} and fake.commands[-1] == ("Volume", {"value": "0.0"})
    fake.replies["State"] = '<State volume="-59.5"/>'
    assert step(-1) == {"volume": -60.0} and fake.commands[-1] == ("Volume", {"value": "-60.0"})
    # Direct SDM holds the volume: said so, and nothing is sent
    fake.replies["VolumeRange"] = '<VolumeRange enabled="0" adaptive="0" min="-60" max="0"/>'
    with pytest.raises(HTTPException) as e:
        step(1)
    assert e.value.status_code == 409 and e.value.detail == VOLUME_FIXED
    assert fake.commands[-1][0] == "VolumeRange"
    # a refusal the range did not foretell: HQPlayer's words, never a step it did not take
    fake.replies["VolumeRange"] = '<VolumeRange enabled="1" adaptive="0" min="-60" max="0"/>'
    fake.replies["Volume"] = '<Volume result="Error">not authenticated and no internet access</Volume>'
    with pytest.raises(HTTPException) as e:
        step(1)
    assert e.value.status_code == 503
    assert e.value.detail == "not authenticated and no internet access"
    # no range given: a step never goes above 0 dB
    del fake.replies["Volume"]
    fake.replies["VolumeRange"] = '<VolumeRange result="Error" />'
    fake.replies["State"] = '<State volume="-0.5"/>'
    assert step(40) == {"volume": 0.0} and fake.commands[-1] == ("Volume", {"value": "0.0"})


def test_the_assistant_says_the_volume_is_fixed_instead_of_increased(fake, monkeypatch):
    from routers import player as player_router
    from routers import settings as settings_router
    from tools import definitions
    monkeypatch.setattr(settings_router, "_read",
                        lambda key: {"output.type": "hqplayer"}.get(key))
    mgr = _album(1)
    monkeypatch.setattr(player_router, "manager", mgr)
    b = _attach(mgr)
    try:
        fake.replies["VolumeUp"] = '<VolumeUp result="Error" />'
        fake.replies["VolumeRange"] = '<VolumeRange enabled="0" adaptive="0" min="-60" max="0"/>'
        assert definitions._h_hqplayer_volume_up() == f"Failed to change volume: {VOLUME_FIXED}"
        fake.replies["Pause"] = '<Pause result="Error">not authenticated and no internet access</Pause>'
        assert definitions._h_hqplayer_pause() == \
            "Failed to pause: not authenticated and no internet access"
    finally:
        b.shutdown()


def test_a_volume_somebody_names_is_held_against_hqplayers_range(fake, monkeypatch):
    """"Volume 30", "50 percent": the number went out as decibels. Outside
    HQPlayer's range it is refused in words the assistant passes on, and
    nothing is sent; with no range given 0 dB is the ceiling."""
    from routers import player as player_router
    from routers import settings as settings_router
    from tools import definitions
    monkeypatch.setattr(settings_router, "_read",
                        lambda key: {"output.type": "hqplayer"}.get(key))
    mgr = _album(1)
    monkeypatch.setattr(player_router, "manager", mgr)
    b = _attach(mgr)

    def sent():
        return [a["value"] for c, a in fake.commands if c == "Volume"]
    try:
        fake.replies["VolumeRange"] = '<VolumeRange enabled="1" adaptive="0" min="-60" max="-3"/>'
        for level in (30, 0, -61):
            said = definitions._h_hqplayer_set_volume(level)
            assert said.startswith(f"Failed to set volume: {level} dB is outside the volume "
                                   "HQPlayer allows here, from -60 to -3 dB. ")
            assert "decibels, not percent" in said
        assert not sent()
        assert "Failed" not in definitions._h_hqplayer_set_volume(-20.5) and sent() == ["-20.5"]
        fake.replies["VolumeRange"] = '<VolumeRange result="Error" />'
        assert "up to 0 dB" in definitions._h_hqplayer_set_volume(1)
        assert "Failed" not in definitions._h_hqplayer_set_volume(-70) and sent() == ["-20.5", "-70.0"]
        fake.replies["VolumeRange"] = '<VolumeRange enabled="0" adaptive="0" min="-60" max="0"/>'
        assert definitions._h_hqplayer_set_volume(-20) == f"Failed to set volume: {VOLUME_FIXED}"
        assert len(sent()) == 2
    finally:
        b.shutdown()


def test_no_number_that_is_none_is_taken_for_a_volume():
    from pydantic import ValidationError
    from routers import hqplayer as hqp_router, player as player_router
    for bad in (float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            player_router.VolumeRequest(level=bad)
        with pytest.raises(ValidationError):
            hqp_router.VolumeRequest(delta=bad)         # min(max, nan) was the maximum


class _Raw(str):
    """An answer with a tag's bytes as the file holds them (Latin-1), under
    the UTF-8 HQPlayer declares."""

    def encode(self, *_a, **_k):
        return str(self).encode("latin-1")


@pytest.mark.parametrize("song, reads", [
    (_Raw("Caf\xe9"), "Caf\ufffd"), ("a\x01b", "a b"), ("a&#1;b&#x1F;&#xFFFF;c", "a b  c"),
    ("&#x416;&#10;&amp;", "\u0416\n&")],
    ids=["raw-byte", "control", "reference", "well-written"])
def test_one_badly_written_tag_costs_no_answer(fake, song, reads):
    """A tag's raw byte or control character in a Status or a PlaylistGet
    lost the answer and the connection: "disconnected" while it played."""
    status = ('<Status state="2" track="1" position="7" length="120" volume="-3">'
              f'<metadata artist="A" song="{str(song)}"/></Status>')
    listed = f'<PlaylistGet><PlaylistItem uri="u"><metadata song="{str(song)}"/></PlaylistItem></PlaylistGet>'
    fake.replies["Status"], fake.replies["PlaylistGet"] = type(song)(status), type(song)(listed)
    c = HQPlayerClient("127.0.0.1", fake.port)
    assert c.connect()
    try:
        st, playlist = c.get_status(), c.get_playlist()
        assert st is not None and (st.state, st.song) == (PlaybackState.PLAYING, reads)
        assert [t["song"] for t in playlist] == [reads]
        assert c.is_connected() and c.losses == 0
    finally:
        c.close()
    # ...and as a status HQPlayer pushes to the watch of its transport
    assert hl._pushed_state(status.encode("latin-1", "replace")) == 2


def test_one_field_that_does_not_read_is_unknown_and_the_status_stands(fake, caplog):
    fake.replies["Status"] = (
        '<Status state="2" track="" position="12.5" length="nan" volume="-3" clips="many" '
        'process_speed="fast" active_rate="x" tracks_total="3" track_serial="4.5" apod="7">'
        '<metadata song="Song" uri="file:///E:/a.flac" samplerate="44100" bits="?" gain="loud"/></Status>')
    c = HQPlayerClient("127.0.0.1", fake.port)
    assert c.connect()
    try:
        for _ in range(2):
            st = c.get_status()
            assert (st.state, st.position, st.volume, st.apod, st.tracks_total) == \
                (PlaybackState.PLAYING, 12.5, -3.0, 7, 3)
            assert (st.song, st.uri, st.src_rate) == ("Song", "file:///E:/a.flac", 44100)
            assert (st.track_index, st.length, st.active_rate, st.track_gain) == (0, 0.0, 0, 0.0)
            assert st.limited is st.process_speed is st.track_serial is st.src_bits is None
        assert caplog.text.count("Status gives clips as 'many'") == 1       # once a field
        # a state that does not read is no verdict — never "stopped"
        fake.replies["Status"] = '<Status state="on" track="1" position="0" length="0" volume="-3"/>'
        assert not c.get_status().state.known
    finally:
        c.close()


def test_a_state_the_sdk_does_not_name_keeps_the_status(fake):
    # Embedded 6.2.3 answered state="5" while it started a play after a reset
    fake.replies["Status"] = ('<Status state="5" track="1" position="0" length="120" '
                              'volume="-3" process_speed="0" input_fill="0" output_fill="0"/>')
    c = HQPlayerClient("127.0.0.1", fake.port)
    assert c.connect()
    try:
        st = c.get_status()
        assert st is not None and st.state == 5 and st.state != PlaybackState.PLAYING
        assert hb.STATE_NAMES.get(st.state, "unknown") == "unknown"
    finally:
        c.disconnect()


def test_a_dropped_connection_is_a_connection_outcome(fake):
    HQPlayerClient._error_ring.clear()
    c = HQPlayerClient("127.0.0.1", fake.port, timeout=2.0)
    assert c.connect()
    fake.close()
    assert c.get_status() is None
    e = HQPlayerClient.last_errors()[0]
    assert e["command"] == "<connection>" and e["during"] == "Status" and e["result"] == "lost"


def test_overlapping_intents_keep_their_own_commands(fake):
    """A Next pressed while a replace still runs: each intent's commands are
    its own steps — the first one's Stop is not the owner ending the second,
    and the first one finishing does not blind the second."""
    from hqplayer_client import CommandOutcome
    b = HqpBackend(emit=lambda *_: None, queue=CanonicalQueue())
    out = lambda cmd, result="OK": CommandOutcome(1.0, "h", 1, cmd, {}, result, at=1.0)  # noqa: E731
    a_open, b_open, a_done = threading.Event(), threading.Event(), threading.Event()
    seen = {}

    def first():
        with b._intent("replace", slot=1) as att:
            seen["a"] = att
            a_open.set()
            b_open.wait(5)
            b._on_outcome(out("Stop"))          # A's own Stop, after B took over
        a_done.set()

    def second():
        a_open.wait(5)
        with b._intent("next") as att:
            seen["b"] = att
            b_open.set()
            a_done.wait(5)
            b._on_outcome(out("Next"))          # B's step, after A has finished

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    a, nxt = seen["a"], seen["b"]
    assert [s["command"] for s in a.steps] == ["Stop"] and a.end == "superseded"
    assert [s["command"] for s in nxt.steps] == ["Next"] and nxt.t0 == 1.0
    assert nxt.end is None                       # not ended as the owner's
    b._on_outcome(out("Stop"))                   # a Stop from no intent at all is
    assert nxt.end == "owner"


# -- a start under way: the status's `starting` (HqpBackend._start_under_way) ------------
# From a play intent, or HQPlayer's own advance, until HQPlayer starts the
# entry by the attempt's rule — the meter heard it, or the position moved —
# or anything ends the attempt. Said as each status is said, never kept with
# the tick it rides on.

@pytest.fixture
def said(traced, monkeypatch):
    """Every status the traced backend says, as (when, the status)."""
    out = []
    monkeypatch.setattr(traced, "_emit", lambda s: out.append((_now(), s)))
    return out


def _starting(s: PlaybackStatus) -> bool:
    return bool(s.extra.get("starting"))


def _said_since(said, t) -> list:
    return [s for at, s in list(said) if at > t]


def test_a_start_is_under_way_from_the_tap_to_the_sound_the_meter_hears(traced, fake, metered, said):
    """HQPlayer takes the tap at once and builds before any sound leaves —
    its Status says it plays, the position at 0 — and the meter hears
    nothing: every status says the start is under way until the meter
    hears it, and none after."""
    metered.quiet = True                                # building: nothing on the meter
    fake.start_polls = 100                              # Status's position kept at 0
    assert traced.select(2)
    t = _now()
    assert _wait(lambda: len(_said_since(said, t)) >= 3, 8.0)
    building = _said_since(said, t)
    # a tick asked before the tap may be said after it: the start under way all the same
    assert all(_starting(s) for s in building)
    assert any(s.state == "playing" and s.position == 0.0 for s in building)
    metered.quiet = False
    loud = _now()
    assert _wait(lambda: not _starting(said[-1][1]), 8.0)
    # judged at the poller's tick past half a second of sound: within two polls of it
    first = next(at for at, s in list(said) if at > loud and not _starting(s))
    assert first - loud < 2.5
    assert all(_starting(s) for at, s in list(said) if t < at < loud)
    assert not any(_starting(s) for at, s in list(said) if at > first)


def test_without_a_meter_the_start_is_under_way_until_the_position_moves(traced, fake, said):
    fake.start_polls = 3                                # Status's position at 0 for three reads, then on
    assert traced.select(2)
    t = _now()
    assert _wait(lambda: any(s.position >= 2.0 for s in _said_since(said, t)), 10.0)
    after = _said_since(said, t)
    assert all(_starting(s) for s in after if s.position == 0.0)
    assert not any(_starting(s) for s in after if s.position >= 1.0)


def test_a_start_into_a_sources_digital_silence_is_under_way_until_the_position_moves(traced, fake, metered,
                                                                                     said):
    """The meter shows the source's digital silence as none: the position
    moving starts it, as without a meter."""
    metered.digital_silence = True
    fake.start_polls = 3
    assert traced.select(2)
    t = _now()
    assert _wait(lambda: any(s.position >= 2.0 for s in _said_since(said, t)), 10.0)
    after = _said_since(said, t)
    assert any(_starting(s) for s in after)
    assert all(_starting(s) for s in after if s.position == 0.0)
    assert not any(_starting(s) for s in after if s.position >= 1.0)
    a = _closed()
    assert a.verdict["code"] == "played" and a.facts["meter"]["sessions"] and not a.facts["meter"]["runs"]


def test_hqplayers_own_advance_is_a_start_under_way_until_the_next_entry_sounds(traced, fake, monkeypatch,
                                                                                tmp_path, metered, said):
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=5.0, polls=3, refused=None, log=False)
    assert _wait(lambda: att.moved(), 10.0)
    assert _wait(lambda: not _starting(said[-1][1]), 5.0)
    stops = [s for at, s in list(said) if at >= att.t0 and s.state != "playing"]
    # its first stopped tick on: the next entry's start under way through the stop, said as that
    # entry's slot loading — never stopped on no slot, which the page drew as the queue's first (B-478)
    assert stops and all(_starting(s) and (s.state, s.queue_index) == ("loading", 2) for s in stops)


def test_a_play_hqplayer_refuses_leaves_no_start_under_way(traced, fake, said):
    fake.replies["Play"] = '<Play result="Error">Empty transport</Play>'
    assert traced.play() is False
    t = _now()
    assert _wait(lambda: len(_said_since(said, t)) >= 2, 5.0)
    assert not any(_starting(s) for s in _said_since(said, t))


def test_a_start_hqplayer_takes_and_stops_on_is_under_way_no_more_from_that_stop(traced, fake, monkeypatch,
                                                                                 tmp_path, said):
    """A rate HQPlayer refuses: it takes the tap, says it plays at 0 s for a
    while and stops there. The status that says the stop says no start under
    way — never a poll later — and the attempt closes on that tick as
    refused."""
    _refusing(traced, fake, monkeypatch, tmp_path, refused=None)
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    fake.start_polls = 100
    assert traced.select(1)
    t = _now()
    assert _wait(lambda: len([s for s in _said_since(said, t) if s.state == "playing"]) >= 2, 5.0)
    stopped_at = _now()
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)                     # stopped on it at 0 s
    assert _closed(timeout=8.0).end == "refused"
    # The stop's statuses: said after it was made — a status the poller asked
    # before the tap's command, said once select() had returned, is HQPlayer
    # stopped on no entry with the start under way (one full run of the file)
    stops = [s for at, s in list(said) if at > stopped_at and s.state == "stopped"]
    assert stops and not any(_starting(s) for s in stops)
    assert any(_starting(s) for s in _said_since(said, t) if s.state == "playing")


def test_a_stop_during_the_start_ends_it_at_once(traced, fake, metered, said, monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: said and _starting(said[-1][1]), 5.0)
    assert traced.stop()
    t = _now()
    assert _wait(lambda: len(_said_since(said, t)) >= 2, 5.0)
    assert not any(_starting(s) for s in _said_since(said, t))


def test_a_resume_hqplayer_builds_is_under_way_until_the_meter_hears_it(traced, fake, metered, said):
    """A resume at 60 s: HQPlayer takes the SelectTrack, the Seek and the Play
    at once and builds before any sound leaves, its Status at the second the
    start put it at, standing still. That position is no audio leaving: the
    start is under way until the meter hears it."""
    fake.takes_seek = True
    metered.quiet = True
    fake.start_polls = 100
    traced._set_spot(traced._queue.item_at(2), 60)
    assert traced.play()
    assert ("Seek", {"position": "60"}) in fake.commands
    t = _now()
    assert _wait(lambda: len(_said_since(said, t)) >= 4, 8.0)
    after = _said_since(said, t)
    assert any(s.state == "playing" and s.position == 60.0 for s in after)
    assert all(_starting(s) for s in after), [(s.state, s.position, _starting(s)) for s in after]
    metered.quiet = False
    assert _wait(lambda: not _starting(said[-1][1]), 8.0)


def test_a_seek_while_hqplayer_builds_the_start_leaves_it_under_way(traced, fake, metered, said):
    """The person drags the seek bar while the tap's start spins: HQPlayer
    goes to 120 s and still builds — nothing on the meter, the position
    standing there."""
    fake.takes_seek = True
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: said and _starting(said[-1][1]), 5.0)
    assert traced.seek(120)
    t = _now()
    assert _wait(lambda: len(_said_since(said, t)) >= 3, 8.0)
    after = _said_since(said, t)
    assert any(s.position == 120.0 for s in after)
    assert all(_starting(s) for s in after), [(s.state, s.position, _starting(s)) for s in after]


def test_a_resume_hqplayer_never_sounds_is_judged_without_playing(traced, fake, metered, monkeypatch):
    """Its Status at the resume's second, standing still to the start limit,
    the meter silent: the start rule never saw audio leave, so the verdict is
    no `played`."""
    monkeypatch.setattr(diag, "START_LIMIT_S", 3.0)
    fake.takes_seek = True
    metered.quiet = True
    fake.start_polls = 100
    traced._set_spot(traced._queue.item_at(2), 60)
    assert traced.play()
    a = _closed(timeout=10.0)
    assert a.intent == "play" and a.facts["seeks"] and a.facts["seeks"][0][1] == 60.0
    assert all(t["position"] == 60.0 for t in a.facts["ticks"] if t["state"] == "playing")
    assert a.verdict["code"] != "played", a.verdict
    _polls(fake, 3)
    assert not a.cleared                    # a position standing at its resume's second plays nothing on
    assert traced.seek(120)                 # the person drags forward: still nothing sounds
    _polls(fake, 3)
    with fake._lock:
        assert fake.position == 120.0
    assert not a.cleared                    # a Seek's jump is no move either


def test_a_start_hqplayer_builds_stopped_is_under_way_past_the_window_until_it_sounds(traced, fake, metered,
                                                                                     said):
    """HQPlayer answers the tap at once and builds on CUDA first, saying it is
    stopped on no entry, its track_serial as it was, for longer than the
    attempt's window: no stop of HQPlayer's — it has yet to take the start —
    so the start is under way through it until the meter hears the entry,
    and the attempt is played."""
    fake.cuda_polls = 7                                 # stopped statuses for seconds: past the 1.5 s window
    assert _wait(lambda: traced._before is not None, 5.0)       # the poller has read HQPlayer: its serial known
    assert traced.select(2)
    t = _now()
    assert _wait(lambda: fake._cuda is None and fake.state == int(PlaybackState.PLAYING), 15.0)
    builds = [(at, s) for at, s in list(said) if at > t and s.state != "playing"]
    assert any(at > t + diag.OBSERVE_S + 1.0 for at, _ in builds)         # some well past the window
    # every one a start under way, said as the slot it starts loading (B-478)
    assert all(_starting(s) and (s.state, s.queue_index) == ("loading", 2) for _, s in builds)
    a = _closed(timeout=10.0)
    assert a.verdict["code"] == "played", a.verdict
    assert a.facts["serial_before"] is not None


def test_a_start_hqplayer_builds_stopped_is_no_refusal_the_rate_check_could_name(traced, fake, monkeypatch,
                                                                                tmp_path, metered):
    """A setting the rate check calls refused at HQPlayer's first stop, built
    on CUDA first: stopped with its serial as it was, HQPlayer has yet to take
    the start, and its stop is no refusal — the entry plays."""
    _refusing(traced, fake, monkeypatch, tmp_path, refused=None)
    fake.cuda_polls = 3
    assert traced.select(1)
    a = _closed(timeout=12.0)
    assert (a.end, a.verdict["code"]) == ("window", "played"), (a.end, a.verdict)
    assert a.facts["serial_before"] is not None


@pytest.mark.parametrize("inside", ["GetInfo", "Status", "a return"])
def test_a_start_tapped_inside_a_tick_knows_the_serial_from_before_it(traced, fake, monkeypatch, tmp_path,
                                                                      metered, inside):
    """A start tapped while a tick of the poller's is in flight — its first,
    or the tick of HQPlayer's return, both of which keep their status only
    at their end — knows HQPlayer's track_serial from before its command:
    the status a tick asked before the start's first command, whichever
    tick (B-187). HQPlayer builds the start stopped, its serial as it was,
    and the rate check calls the setting refused at its first stop: no
    refusal, the entry plays. Inside GetInfo the tick's status is in before
    the tap is watched; inside its Status the tap is watched first, and the
    tick hands the status over as it comes; at a return — Desktop restarted,
    its playlist loaded again — the tick asks HQPlayer about itself before
    it keeps anything."""
    _refusing(traced, fake, monkeypatch, tmp_path, refused=None)
    fake.cuda_polls = 3
    held = "GetInfo" if inside == "a return" else inside
    with fake.world.stepping():
        n = len(fake.arrivals)
        release = fake.hold(held)
        if inside == "a return":
            fake.restart(playlist_kept=True)
        else:
            # As at the poller's first tick: nothing heard of HQPlayer yet
            traced._before = traced._asked = None
            traced._info_due = held == "GetInfo"
        traced.poke()
        assert _wait(lambda: held in [c for _, c in fake.arrivals[n:]])
        tap = threading.Thread(target=traced.select, args=(1,), name="tap")
        tap.start()
        try:
            assert _wait(lambda: traced._attempt is not None and traced._attempt.intent == "select")
        finally:
            release()
            tap.join(10.0)
    a = _closed(timeout=12.0)
    assert (a.end, a.verdict["code"]) == ("window", "played"), (a.end, a.verdict)
    assert a.facts["serial_before"] is not None


def test_a_start_hqplayer_stopped_once_it_took_it_is_under_way_no_more(traced, fake, metered, said, monkeypatch):
    """HQPlayer said it plays the tap's entry at 0 s, building, then stops —
    from its own window, a refusal its words do not name: the start it took is
    under way no more, while the attempt waits for its window."""
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: said and _starting(said[-1][1]) and said[-1][1].state == "playing", 5.0)
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)
    assert _wait(lambda: said[-1][1].state == "stopped", 5.0)
    assert not _starting(said[-1][1]) and traced._attempt is not None


def test_hqplayers_own_advance_stopped_once_it_took_the_next_entry_is_under_way_no_more(
        traced, fake, monkeypatch, tmp_path, metered, said):
    """HQPlayer's own advance took the next entry — it says it plays it at
    0 s while it builds — then a Stop from its own window: under way no
    more, though the advance waits for its deadline."""
    metered.quiet = True
    fake.advance_lag_polls = 100                        # the next entry's position kept at 0 once taken
    att = _advancing(traced, fake, monkeypatch, tmp_path, polls=2, refused=None, log=False)
    assert _wait(lambda: said and said[-1][1].state == "playing" and _starting(said[-1][1]), 10.0)
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)
    t = _now()
    assert _wait(lambda: said[-1][0] > t and said[-1][1].state == "stopped", 5.0)
    assert att.end is None and not _starting(said[-1][1])


def test_a_next_onto_an_entry_of_another_rate_is_under_way_through_its_tail_and_build(
        traced, fake, monkeypatch, said):
    """The node's Next while HQPlayer plays, onto an entry of another rate,
    goes as HQPlayer's own advance does there: stopped on no entry, its
    serial one more, through the tail and the build, then playing the next
    entry. No stop of the start it took: under way throughout."""
    monkeypatch.setattr(diag, "OBSERVE_S", 10.0)
    dispatch = fake._dispatch

    def next_as_its_own_advance(cmd, attrs):
        if cmd != "Next":
            return dispatch(cmd, attrs)
        with fake._lock:
            fake.commands.append((cmd, attrs))
            fake._end_of_track()
        return '<Next result="OK"/>'
    monkeypatch.setattr(fake, "_dispatch", next_as_its_own_advance)
    assert traced.select(1)
    assert _wait(lambda: said and said[-1][1].state == "playing" and said[-1][1].position >= 1.0
                 and not _starting(said[-1][1]), 10.0)
    fake.advance_polls = 5                              # its tail and the next entry's build: five reads
    t = _now()
    assert traced.next()
    assert _wait(lambda: fake._advancing is None and fake.track == 2, 15.0)
    stops = [s for at, s in list(said) if at > t and s.state != "playing"]
    # said as the next entry's slot loading (B-478)
    assert stops and all(_starting(s) and (s.state, s.queue_index) == ("loading", 2) for s in stops), [
        (s.state, s.queue_index, _starting(s)) for s in stops]


def test_a_next_hqplayer_builds_silent_after_its_first_stop_is_under_way_through_the_silence(
        traced, fake, monkeypatch, said):
    """The node's Next onto an entry of another rate: stopped on no entry,
    its serial one more, then HQPlayer silent while it builds — the attempt
    held open as a start still being made, and the status says so."""
    monkeypatch.setattr(diag, "OBSERVE_S", 10.0)
    dispatch = fake._dispatch

    def next_as_its_own_advance(cmd, attrs):
        if cmd != "Next":
            return dispatch(cmd, attrs)
        with fake._lock:
            fake.commands.append((cmd, attrs))
            fake._end_of_track()
        return '<Next result="OK"/>'
    monkeypatch.setattr(fake, "_dispatch", next_as_its_own_advance)
    assert traced.select(1)
    assert _wait(lambda: said and said[-1][1].state == "playing" and said[-1][1].position >= 2.0
                 and not _starting(said[-1][1]), 10.0)
    fake.advance_polls = 4
    t = _now()
    assert traced.next()
    att = traced._attempt
    assert att is not None and att.intent == "next"
    assert _wait(lambda: any((s.state, s.queue_index) == ("loading", 2) for at, s in list(said) if at > t), 5.0)
    _polls(fake, 1)
    fake.silence(7.0)
    assert _wait(lambda: att.snapshot()["misses"], 8.0)
    assert traced._attempt is att and att.end is None
    assert _starting(said[-1][1])


def test_a_new_queue_hqplayer_refuses_at_its_play_while_it_played_is_under_way_no_more_from_that_stop(
        fake, output):
    """HQPlayer plays; another album is played: the replace stops HQPlayer
    itself, hands it the queue and sends the Play — HQPlayer takes it and
    stops at once on an entry it refuses, its serial one more. After the
    replace's own Stop no entry plays out: that stop is the refusal."""
    mgr, b = output
    with fake._lock:
        serial = fake.track_serial
    fake.refuse_play.add("D/01.flac")
    mgr.replace_queue([_item(f"E:/Music/D/0{i}.flac", 300 + i) for i in range(1, 4)], play=True)
    assert _wait(lambda: fake.track_serial > serial and fake.state == int(PlaybackState.STOPPED), 5.0)
    _polls(fake, 3)
    assert not b._attempt.snapshot()["from_playing"] and not mgr._latest_status.get("starting")


def test_a_dsp_changes_resume_hqplayer_refuses_at_once_is_under_way_no_more_from_that_stop(fake, output):
    """HQPlayer stops for a DSP change's build (6.2.3 on Windows did) while the
    poller asks nothing, and the new setting refuses the resume at once: the
    resume read HQPlayer stopped in its own sequence, so that stop is the
    refusal, whatever the last tick before the build said."""
    mgr, b = output
    fake.build("SetFilter", 1.0, stops=True)
    with fake._lock:
        serial = fake.track_serial
    fake.refuse_play.add("A/01.flac")
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    assert _wait(lambda: any(c == "SelectTrack" for c, _ in fake.commands) and fake.track_serial > serial
                 and fake.state == int(PlaybackState.STOPPED), 10.0)
    att = b._attempt
    _polls(fake, 3)
    assert att.intent == "resume" and not att.snapshot()["from_playing"]
    assert not mgr._latest_status.get("starting")


def test_a_next_a_stopped_hqplayer_answers_by_staying_put_ends_with_its_window(traced, fake, said):
    """Stopped with no spot of ours, Next is HQPlayer's own; this one stays
    stopped, its serial as it was. A build is known only after a Play or a
    SelectTrack: the start under way ends with the attempt's window, never
    held to the start limit."""
    with fake._lock:
        fake.track = 1
    assert _wait(lambda: traced._before is not None and traced._last_entry is not None, 5.0)
    assert traced._spot is None
    assert traced.next()
    att = traced._attempt
    assert att is not None and att.intent == "next"
    assert _wait(lambda: att.end is not None, diag.OBSERVE_S + 3.0)
    t = _now()
    _polls(fake, 1)
    assert att.end == "window" and not any(_starting(s) for at, s in list(said) if at > t)


def test_an_append_while_a_play_press_holds_a_start_keeps_it_on_the_status(fake, output, monkeypatch):
    """HQPlayer stopped, a play press holding a start; a track appended
    meanwhile — a filler streaming an album in, the person — makes the
    manager say its own stopped status, which keeps the start under way."""
    mgr, b = output
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer came back with a different playlist (restarted?)", by="refusal")
    begin = threading.Event()
    _presses_held(monkeypatch, b, begin)
    try:
        assert b.play()
        assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
        assert mgr.append([_item("E:/Music/B/09.flac", 19)]) == 1
        assert mgr._latest_status.get("starting") is True
    finally:
        begin.set()
    _settled(fake)


def test_a_status_said_again_that_the_manager_fails_on_ends_no_poller(traced, fake, monkeypatch, tmp_path):
    """The start's end said again after the pass that closed it: a status the
    manager fails on there (the database restarting) is logged, and the
    poller goes on, as it does for a tick's."""
    _refusing(traced, fake, monkeypatch, tmp_path, refused=None)
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    fake.start_polls = 100
    armed = threading.Event()
    statuses = []

    def emit(s):
        statuses.append(s)
        if armed.is_set() and not s.extra.get("starting"):
            armed.clear()
            raise RuntimeError("the manager could not take it")
    monkeypatch.setattr(traced, "_emit", emit)
    assert traced.select(1)
    assert _wait(lambda: statuses and statuses[-1].extra.get("starting"), 5.0)
    armed.set()
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)         # stopped on it at 0 s: closed as refused, said again
    assert _closed(timeout=8.0).end == "refused"
    n = len(statuses)
    _polls(fake, 2)
    assert traced._thread.is_alive() and len(statuses) > n


def test_a_pause_from_hqplayers_own_window_holds_no_start(traced, fake, metered, said, monkeypatch):
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: said and _starting(said[-1][1]), 5.0)
    with fake._lock:
        fake.state = int(PlaybackState.PAUSED)          # its own window: nothing of ours sent it
    assert _wait(lambda: said[-1][1].state == "paused", 5.0)
    assert not _starting(said[-1][1])


def test_a_start_hqplayer_went_away_in_ends_with_its_attempt_long_before_the_disconnection(traced, fake,
                                                                                         metered, said):
    """HQPlayer gone mid-start: the attempt closes at its window on a read
    HQPlayer did not answer, and that is said then — not after the five
    misses and their back-off that say it disconnected."""
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    assert _wait(lambda: said and _starting(said[-1][1]), 5.0)
    fake.close()
    assert _wait(lambda: traced._attempt is None and not _starting(said[-1][1]), 10.0)
    assert all(s.state != "disconnected" for _, s in list(said))


def test_a_dsp_change_during_the_start_ends_it_and_its_build_says_no_start(fake, output, monkeypatch):
    """A DSP change is the owner moving on: the start's attempt ends, and the
    build HQPlayer answers nothing in is said again and again from the last
    tick — never with the start that tick said."""
    mgr, b = output
    monkeypatch.setattr(diag, "OBSERVE_S", 60.0)
    starting, buildings = _seen(mgr, "starting"), _seen(mgr, "building")
    _stopped(mgr, fake)
    fake.start_polls = 100                              # the tap's start: its position kept at 0
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    fake.build("SetFilter", 2.0)                        # answered, then silent (6.2.4)
    n = len(starting)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    assert _wait(lambda: mgr._latest_status.get("building") is not None, 5.0)
    assert _wait(lambda: "building" not in mgr._latest_status, 10.0)
    during = [s for s, x in zip(starting[n:], buildings[n:]) if x is not None]
    assert during and not any(during)


def test_a_pause_a_play_press_holds_leaves_no_start_under_way(fake, output, monkeypatch):
    mgr, b = output
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer came back with a different playlist (restarted?)", by="refusal")
    begin = threading.Event()
    _presses_held(monkeypatch, b, begin)
    try:
        assert b.play()                                 # a play press: the start it will send
        assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
        assert b.pause()                                # held by the press: no start goes
        assert _wait(lambda: "starting" not in mgr._latest_status, 5.0)
    finally:
        begin.set()
    _settled(fake)
    assert "starting" not in mgr._latest_status


# -- a word for the start under way asks nothing more (_play, select) --------------------
# A second phone, a double tap, the assistant: a Play, or a tap of the track
# whose start is under way, sends HQPlayer nothing and is taken as that
# start. Next, Previous, another track and a Stop are newer words.

def _starts_sent(fake, n=0) -> list:
    with fake._lock:
        return [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")]


def test_a_second_tap_or_a_play_during_the_start_sends_nothing(traced, fake, metered):
    metered.quiet = True                                # building: nothing on the meter
    fake.start_polls = 100
    assert traced.select(2)
    n = len(fake.commands)
    assert traced.select(2)                             # a double tap, a second phone
    assert traced.play()                                # the assistant's Play
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []
    assert traced._attempt.under_way(of=(traced._queue.item_at(2), 0))


def test_two_taps_of_one_track_waiting_their_turn_start_it_once(traced, fake, metered):
    """A slow command holds the command lock, and two taps of the same track
    wait their turn behind it, each finding nothing under way as it asks:
    the first starts it, the second — decided as its turn comes — sends
    nothing."""
    metered.quiet = True
    fake.start_polls = 100
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: traced.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    said = []
    taps = [threading.Thread(target=lambda: said.append(traced.select(2)), daemon=True) for _ in range(2)]
    for t in taps:
        t.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    for t in [vol] + taps:
        t.join(10)
    _polls(fake, 1)
    assert said == [True, True]
    assert _starts_sent(fake, n).count("SelectTrack") == 1


def test_a_tap_whose_turn_finds_the_mirror_lost_and_its_track_starting_rebuilds_nothing(fake, output,
                                                                                       monkeypatch):
    """Two taps of the same track wait their turn; the first starts it, and
    the mirror is lost meanwhile: the second, its turn come, would be a play
    press — its track's start is under way, so it is none."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    link = _link()
    start_held = b._start_held

    def started_then_lost(*a, **kw):
        out = start_held(*a, **kw)
        b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
        return out
    monkeypatch.setattr(b, "_start_held", started_then_lost)
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    said = []
    taps = [threading.Thread(target=lambda: said.append(b.select(2, "track-2")), daemon=True) for _ in range(2)]
    for t in taps:
        t.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    for t in [vol] + taps:
        t.join(10)
    _settled(fake)
    assert said == [True, True]
    assert b._mirror == "lost" and _starts_sent(fake, n).count("SelectTrack") == 1
    assert "Stop" not in [c for c, _ in fake.commands[n:]]


def test_a_tap_of_the_track_starting_joins_a_play_press_begun_since(fake, output, monkeypatch):
    """A play press begun after the start — Next on a playlist that is no
    mirror — decides what starts: a tap of the track whose start was under
    way is its newest word, and that track starts."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    begin = threading.Event()
    _presses_held(monkeypatch, b, begin)
    try:
        assert b.next()                                 # a press of track 3, held before it begins
        assert b.pressing()["track_id"] == "track-3"
        assert b.select(2, "track-2")                   # the newest word
        assert b.pressing()["track_id"] == "track-2"
    finally:
        begin.set()
    _settled(fake)

    def plays_track_2():
        with fake._lock:
            return (fake.state == int(PlaybackState.PLAYING) and 1 <= fake.track <= len(fake.playlist)
                    and fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac")
    assert _wait(plays_track_2, 5.0), (fake.state, fake.track, fake.playlist)


def test_next_another_track_and_a_stop_during_the_start_go_as_ever(traced, fake, metered):
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(1)
    n = len(fake.commands)
    assert traced.select(2)                             # another track: a newer word
    assert ("SelectTrack", {"index": "2"}) in fake.commands[n:]
    n = len(fake.commands)
    assert traced.previous()
    assert "Previous" in [c for c, _ in fake.commands[n:]]
    n = len(fake.commands)
    assert traced.next()
    assert "Next" in [c for c, _ in fake.commands[n:]]
    n = len(fake.commands)
    assert traced.stop()                                # the HQPlayer screen's Stop
    assert "Stop" in [c for c, _ in fake.commands[n:]]


def test_a_tap_of_the_entry_hqplayers_own_advance_moves_on_to_sends_nothing(traced, fake, monkeypatch,
                                                                           tmp_path, metered):
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=5.0, polls=100, refused=None, log=False)
    assert att.under_way(of=(traced._queue.item_at(2), 0))
    n = len(fake.commands)
    assert traced.select(2)
    assert traced.play()
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []
    assert traced.select(1)                             # the entry before it: a newer word
    assert ("SelectTrack", {"index": "1"}) in fake.commands[n:]


def test_a_tap_of_the_track_starting_on_a_playlist_that_is_no_mirror_rebuilds_nothing(fake, output):
    """The mirror lost while the start goes on: a tap of that very track is
    no play press — its Stop and hand-over would take the entry from under
    its build — nor is a Play."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    n = len(fake.commands)
    assert b.select(2, "track-2")
    assert b.play()
    _polls(fake, 2)
    assert [c for c, _ in fake.commands[n:] if c not in _QUESTIONS] == []
    assert b._pressed is None


def test_the_routes_answer_a_word_for_the_start_under_way_as_that_start(fake, output, monkeypatch):
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _stopped(mgr, fake)
    fake.start_polls = 100
    tap = player_router.JumpRequest(index=2, track_id="track-2")
    assert player_router.jump(tap)["ok"]
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    n = len(fake.commands)
    assert player_router.play() == {"ok": True}
    assert player_router.jump(tap) == {"ok": True, "index": 2}
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []


def test_a_play_waiting_its_turn_behind_a_tap_is_the_start_the_tap_made(traced, fake, metered):
    """A slow command holds the command lock; a tap of track 2 waits its
    turn, and a Play made after it waits behind it — neither found a start
    under way as it asked. The tap starts track 2; the Play, its turn come
    with that start under way, sends nothing."""
    metered.quiet = True
    fake.start_polls = 100
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: traced.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    said = []
    tap = threading.Thread(target=lambda: said.append(("tap", traced.select(2))), daemon=True)
    tap.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    play = threading.Thread(target=lambda: said.append(("play", traced.play())), daemon=True)
    play.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    for t in (vol, tap, play):
        t.join(10)
    _polls(fake, 1)
    assert sorted(said) == [("play", True), ("tap", True)]
    assert traced._attempt.under_way(of=(traced._queue.item_at(2), 0))
    assert _starts_sent(fake, n) == ["SelectTrack", "Play"]


def test_a_resume_waiting_its_turn_behind_a_tap_is_the_start_the_tap_made(traced, fake, metered):
    """Stopped at 0:30 of track 2; a tap of track 1 waits its turn, and a
    Play made after it — the resume of 0:30 — waits behind it: the tap
    spends the spot as its start is taken, and the Play is that start."""
    metered.quiet = True
    fake.start_polls = 100
    traced._set_spot(traced._queue.item_at(2), 30)
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: traced.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    tap = threading.Thread(target=lambda: traced.select(1), daemon=True)
    tap.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    play = threading.Thread(target=traced.play, daemon=True)
    play.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    for t in (vol, tap, play):
        t.join(10)
    _polls(fake, 1)
    assert traced._attempt.under_way(of=(traced._queue.item_at(1), 0))
    assert _starts_sent(fake, n) == ["SelectTrack", "Play"]


def test_a_play_whose_turn_finds_a_play_press_begun_meanwhile_sends_nothing(fake, output):
    """Paused on a playlist that is no mirror, a Play only resumes. One that
    waited its turn while a tap began a play press is that press's start:
    no Play before the press's own Stop."""
    mgr, b = output
    _stopped(mgr, fake)
    assert b.select(1, "track-1")
    assert _wait(lambda: mgr._latest_status.get("state") == "playing", 5.0)
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", 5.0)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    play = threading.Thread(target=b.play, daemon=True)
    play.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    assert b.select(2, "track-2")                       # a play press, its start under way
    for t in (vol, play):
        t.join(10)
    _settled(fake)
    sent = [c for c, _ in fake.commands[n:] if c not in _QUESTIONS]
    assert "Stop" in sent and "Play" not in sent[:sent.index("Stop")], sent


def test_a_tap_of_the_entry_a_play_or_a_next_starts_sends_nothing(traced, fake, metered, monkeypatch):
    """Stopped on entry 1 with no spot, a Play is HQPlayer's own Play of that
    entry, from 0: a tap of track 1 meanwhile is that start. Next starts the
    entry after: a tap of track 2 meanwhile is that one."""
    metered.quiet = True
    fake.start_polls = 100
    with fake._lock:
        fake.track = 1
    assert _wait(lambda: traced._last_tick is not None and traced._last_tick.item is traced._queue.item_at(1), 5.0)
    assert traced._spot is None
    assert traced.play()
    _polls(fake, 1)
    n = len(fake.commands)
    assert traced.select(1)
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []
    _moving_transport(fake, monkeypatch)
    assert traced.next()
    _polls(fake, 1)
    n = len(fake.commands)
    assert traced.select(2)
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []


def test_a_tap_from_its_beginning_during_a_resume_at_a_second_starts_it(traced, fake, metered):
    """Stopped at 1:30 of track 2, Play resumes it there while HQPlayer
    builds; a tap of track 2 — from the beginning, as a tap always is — is
    another start, and goes."""
    metered.quiet = True
    fake.start_polls = 100
    traced._set_spot(traced._queue.item_at(2), 90)
    assert traced.play()
    assert ("Seek", {"position": "90"}) in fake.commands
    n = len(fake.commands)
    assert traced.select(2)
    _polls(fake, 2)
    assert "SelectTrack" in _starts_sent(fake, n)


def test_a_play_after_hqplayer_took_the_start_and_was_stopped_in_its_own_window_goes(traced, fake, metered,
                                                                                      monkeypatch):
    """The start of track 2 under way, HQPlayer playing it at 0:00; stopped
    from its own window (or another controller), what it took has stopped:
    no start is under way, and a Play goes."""
    monkeypatch.setattr(diag, "OBSERVE_S", 10.0)        # the production window
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    _polls(fake, 1)
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)
    _polls(fake, 2)
    assert traced._last_tick.state == "stopped" and not traced._start_under_way()
    n = len(fake.commands)
    assert traced.play()
    _polls(fake, 1)
    assert _starts_sent(fake, n)


def test_a_tap_a_removal_holds_of_the_track_starting_sends_nothing(fake, output):
    """The start of track 2 under way, a removal of track 3 holds the
    person's words while HQPlayer takes it, and a second phone taps track 2
    meanwhile: carried out once the queue stands, the tap is that start."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    assert b.select(2, "track-2")
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    n = len(fake.commands)
    fake.service["PlaylistRemove"] = 1.5
    rm = threading.Thread(target=lambda: mgr.remove(3, "track-3"), daemon=True)
    rm.start()
    assert _wait(lambda: b._inflight is not None, 3.0)
    assert b.select(2, "track-2")
    rm.join(10)
    _settled(fake)
    _polls(fake, 1)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2"]
    assert _starts_sent(fake, n) == []


def test_a_tap_of_the_first_track_a_new_queue_starts_sends_nothing(fake, output):
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    mgr.replace_queue([_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in range(1, 4)], play=True)
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    n = len(fake.commands)
    assert b.select(1, "track-11")
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []


def test_a_tap_a_new_queue_held_names_the_start_it_owes_from_then_on(fake, output, monkeypatch):
    """A tap of track 2 made while a new queue is handed over is carried out
    in place of the queue's own Play: from then on the start owed is track
    2's, and a tap of the first track before it goes is another track."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    owed, go = threading.Event(), threading.Event()
    start_item = b._start_item

    def held_back(*a, **kw):
        owed.set()
        go.wait(10)
        return start_item(*a, **kw)
    monkeypatch.setattr(b, "_start_item", held_back)
    fake.service["PlaylistAdd"] = 0.3
    items = [_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in range(1, 4)]
    replace = threading.Thread(target=lambda: mgr.replace_queue(items, play=True), daemon=True)
    replace.start()
    assert _wait(lambda: b._inflight is not None, 3.0)
    assert b.select(2, "track-12")                      # held by the hand-over
    assert owed.wait(10)                                # carried out: its start not sent yet
    n = len(fake.commands)
    try:
        assert b.select(1, "track-11")
    finally:
        go.set()
    replace.join(10)
    _settled(fake)
    assert ("SelectTrack", {"index": "1"}) in fake.commands[n:]


def test_a_tap_of_the_track_a_play_press_owes_before_its_start_goes_is_that_start(fake, output, monkeypatch):
    """A play press has handed HQPlayer the queue afresh and owes its start,
    sent once the queue lock is let go: a tap of that track meanwhile is that
    start — no intent of its own — and so is a Play, which holds no number
    that would drop the start owed: one start."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    owed, go = threading.Event(), threading.Event()
    start_item = b._start_item

    def held_back(*a, **kw):
        owed.set()
        go.wait(10)
        return start_item(*a, **kw)
    monkeypatch.setattr(b, "_start_item", held_back)
    n = len(fake.commands)
    assert b.select(2, "track-2")                       # a play press
    assert owed.wait(10)
    att = b._attempt
    try:
        assert b.select(2, "track-2")
        assert b.play()
    finally:
        go.set()
    _settled(fake)
    assert b._attempt is att and _starts_sent(fake, n).count("SelectTrack") == 1


def test_on_a_playlist_that_is_no_mirror_a_tap_behind_a_word_waiting_its_turn_is_a_play_press(fake, output):
    """The start of track 2 under way, the mirror lost meanwhile; a slow
    command holds the command lock and a Pause waits its turn. A tap of
    track 2 — a play press, which waits for no turn — is not decided ahead
    of the Pause: it is a press, which starts track 2 once the Pause went."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    assert b.select(2, "track-2")
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    pause = threading.Thread(target=b.pause, daemon=True)
    pause.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    assert b.select(2, "track-2")
    for t in (vol, pause):
        t.join(10)
    _settled(fake)
    sent = [c for c, _ in fake.commands[n:] if c not in _QUESTIONS]
    assert "Pause" in sent and "SelectTrack" in sent[sent.index("Pause"):], sent


def test_on_a_playlist_that_is_no_mirror_a_play_behind_a_word_waiting_its_turn_is_a_play_press(fake, output):
    """HQPlayer builds the start of track 2 stopped (its serial as it was),
    the mirror lost meanwhile; a slow command holds the command lock and a
    Stop waits its turn. Play from that stop — a play press — is not decided
    ahead of the Stop: it is a press, which starts once the Stop went."""
    mgr, b = output
    _stopped(mgr, fake)
    assert _wait(lambda: b._before is not None, 5.0)
    fake.cuda_polls = 100
    assert b.select(2, "track-2")
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    stop = threading.Thread(target=b.stop, daemon=True)
    stop.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    assert b.play()
    for t in (vol, stop):
        t.join(10)
    _settled(fake)
    sent = [c for c, _ in fake.commands[n:] if c not in _QUESTIONS]
    assert "Stop" in sent and "SelectTrack" in sent[sent.index("Stop"):], sent


def test_hqplayers_own_advance_seen_after_a_removal_before_its_entry_starts_the_track_after_it(fake):
    """HQPlayer plays slot C to its last seconds; the track ends and slot A
    is removed (HQPlayer's entry 1 with it) before the next tick reads the
    stop. HQPlayer moves on to D — its entry 3 now, as the stale index 3 + 1
    is E's: the start under way is D's, found by C's item in the queue as it
    stands."""
    items = [_item(f"E:/Music/A/0{i}.flac", i) for i in range(1, 6)]
    q = CanonicalQueue()
    q.replace(items)
    b = HqpBackend(emit=lambda *_: None, queue=q)
    A, _, C, D, E = items
    before = TrackStatus(state=PlaybackState.PLAYING, track_index=3, track_id="", position=297.0,
                         length=300.0, volume=-3.0, uri="file:///E:/Music/A/03.flac", tracks_total=5,
                         track_serial=10)
    b._before = (before, (3, C, False))
    assert q.remove(1) is A
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=0, track_id="", position=0.0,
                          length=0.0, volume=-3.0, tracks_total=4, track_serial=11)
    # HQPlayer's playlist as that tick reads it: C's entry is found by what it is, not at the stale index
    att = b._advance(stopped, time.monotonic(), [f"file:///E:/Music/A/0{i}.flac" for i in (2, 3, 4, 5)])
    try:
        assert att is not None and att.intent == "advance"
        assert (b._starts_already(D), b._starts_already(E)) == (True, False)
    finally:
        b._attempt = None
        att.request_end("superseded")
        hqp_meter.meter.unwatch(att.id)


def test_hqplayers_own_advance_finds_its_entry_by_what_it_is_not_at_a_stale_index(fake, monkeypatch):
    """The playlist read at the advance's stopped tick is asked for the entry
    after the one HQPlayer played, found by what that entry is: slot D read
    at entry 4 of 5, slot A removed before the tick — D is entry 3 now, E
    after it, and the stale index 4 + 1 is past the playlist's end (no
    advance of ours, it would say). An entry nothing names — a stream's
    token of an earlier process, the layout's word for the slot — is asked
    for at the place after the one the status named, as before."""
    items = [_item(f"E:/Music/A/0{i}.flac", i) for i in range(1, 6)]
    q = CanonicalQueue()
    q.replace(items)
    b = HqpBackend(emit=lambda *_: None, queue=q)
    A, _, _, D, E = items
    before = TrackStatus(state=PlaybackState.PLAYING, track_index=4, track_id="", position=297.0,
                         length=300.0, volume=-3.0, uri="file:///E:/Music/A/04.flac", tracks_total=5,
                         track_serial=10)
    b._before = (before, (4, D, False))
    assert q.remove(1) is A
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=0, track_id="", position=0.0,
                          length=0.0, volume=-3.0, tracks_total=4, track_serial=11)
    att = b._advance(stopped, time.monotonic(), [f"file:///E:/Music/A/0{i}.flac" for i in (2, 3, 4, 5)])
    try:
        assert att is not None and b._starts_already(E)
    finally:
        b._attempt = None
        if att is not None:
            att.request_end("superseded")
            hqp_meter.meter.unwatch(att.id)
    proxy = streaming_service.get_proxy()
    monkeypatch.setattr(proxy, "preview_meta", lambda token: None)
    q2 = CanonicalQueue()
    q2.replace([_item("E:/Music/A/01.flac", 1),
                QueueItem(track_id="track-9", media_file_id=None, source={"kind": "proxy", "token": "tokP"},
                          title="P", artist="X"),
                _item("E:/Music/A/03.flac", 3)])
    b2 = HqpBackend(emit=lambda *_: None, queue=q2)
    gone = proxy.url_for("gone", host=b2._url_host)
    before = TrackStatus(state=PlaybackState.PLAYING, track_index=2, track_id="", position=297.0, length=300.0,
                         volume=-3.0, uri=gone, tracks_total=3, track_serial=10)
    b2._before = (before, (2, q2.item_at(2), False))
    att = b2._advance(stopped, time.monotonic(), ["file:///E:/Music/A/01.flac", gone, "file:///E:/Music/A/03.flac"])
    try:
        assert att is not None, "HQPlayer's own advance from an entry nothing names is not watched"
    finally:
        b2._attempt = None
        if att is not None:
            att.request_end("superseded")
            hqp_meter.meter.unwatch(att.id)
    # ...and it is the entry AFTER that place that is asked about: another controller's there opens none
    assert b2._advance(stopped, time.monotonic(), ["file:///E:/Music/A/01.flac", gone,
                                              "http://127.0.0.1:30000/1/stream.raw"]) is None


def test_hqplayers_own_advance_on_a_tail_mirror_starts_the_track_after_it(fake):
    """On a tail mirror HQPlayer's playlist from the entry it reads to its end
    is the queue from that slot: its own advance from C moves on to D."""
    items = [_item(f"E:/Music/A/0{i}.flac", i) for i in range(1, 6)]
    q = CanonicalQueue()
    q.replace(items)
    b = HqpBackend(emit=lambda *_: None, queue=q)
    _, _, C, D, _ = items
    b._mirror = "tail"
    before = TrackStatus(state=PlaybackState.PLAYING, track_index=2, track_id="", position=297.0,
                         length=300.0, volume=-3.0, uri="file:///E:/Music/A/03.flac", tracks_total=4,
                         track_serial=10)
    b._before = (before, (3, C, False))
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=0, track_id="", position=0.0,
                          length=0.0, volume=-3.0, tracks_total=4, track_serial=11)
    att = b._advance(stopped, time.monotonic(), ["file:///E:/Music/X/removed.flac"]
                     + [f"file:///E:/Music/A/0{i}.flac" for i in (3, 4, 5)])
    try:
        assert att is not None and att.intent == "advance" and b._starts_already(D)
    finally:
        b._attempt = None
        att.request_end("superseded")
        hqp_meter.meter.unwatch(att.id)


def test_a_tap_of_the_track_starting_made_after_a_tap_still_waiting_its_turn_goes(traced, fake, metered):
    """The start of track 2 under way; a slow command holds the command lock,
    a tap of track 1 waits its turn, then track 2 is tapped again — the
    newest word, decided as its turn comes behind the first: HQPlayer ends
    on track 2."""
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    _polls(fake, 1)
    link = _link()
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: traced.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    tap = threading.Thread(target=lambda: traced.select(1), daemon=True)
    tap.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    assert traced.select(2)
    for t in (vol, tap):
        t.join(10)
    _polls(fake, 1)
    with fake._lock:
        assert fake.track == 2


def test_a_play_made_after_a_pause_still_waiting_its_turn_goes(traced, fake, metered):
    """The start of track 2 under way; a slow command holds the command lock,
    a Pause waits its turn, then Play — the newest word, decided as its turn
    comes: the Pause ended the start, and HQPlayer plays."""
    metered.quiet = True
    fake.start_polls = 100
    assert traced.select(2)
    _polls(fake, 1)
    link = _link()
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: traced.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    pause = threading.Thread(target=traced.pause, daemon=True)
    pause.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    assert traced.play()
    for t in (vol, pause):
        t.join(10)
    _polls(fake, 2)
    with fake._lock:
        assert fake.state == int(PlaybackState.PLAYING)


def test_a_next_while_a_start_no_tick_named_yet_is_under_way_starts_the_entry_beside_that_start(
        fake, output, monkeypatch):
    """HQPlayer plays track 2; a tap of track 1, and before any tick names it,
    Next: HQPlayer's own Next goes from the entry of the start under way —
    track 1's — onto track 2, whatever the last tick named, so a tap of
    track 2 during that start is that start."""
    mgr, b = output
    _moving_transport(fake, monkeypatch)
    assert b.select(2, "track-2")
    assert _wait(lambda: b._last_entry == hb.Entry(2), 5.0)
    fake.start_polls = 100
    go = _holding_ticks(monkeypatch)
    try:
        assert b.select(1, "track-1")
        assert b._last_entry == hb.Entry(2)
        assert b.next()
    finally:
        go.set()
    _polls(fake, 1)
    n = len(fake.commands)
    assert b.select(2, "track-2")
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []


def test_a_previous_while_a_tap_no_tick_named_yet_is_under_way_moves_from_the_tapped_entry(
        fake, output, monkeypatch):
    """HQPlayer plays track 1; a tap of track 3 and, before any tick names it,
    Previous: watched as its turn comes, from the entry of the start under way
    — HQPlayer's own Previous moves from entry 3 to entry 2, which starts. A
    tap of track 2 during that start is that start; one of track 3 is another
    track, and goes."""
    mgr, b = output
    _moving_transport(fake, monkeypatch)
    fake.start_polls = 100
    go = _holding_ticks(monkeypatch)
    try:
        assert b.select(3, "track-3")
        assert b._last_entry == hb.Entry(1)
        assert b.previous()
    finally:
        go.set()
    _polls(fake, 2)
    with fake._lock:
        assert fake.track == 2
    n = len(fake.commands)
    assert b.select(2, "track-2")
    _polls(fake, 2)
    assert _starts_sent(fake, n) == []
    assert b.select(3, "track-3")
    _polls(fake, 2)
    with fake._lock:
        assert fake.track == 3


def test_a_tap_from_its_beginning_after_a_seek_during_the_start_goes(traced, fake, metered):
    """The start of track 2 under way from 0; the person seeks to 2:00 during
    the build, and the start goes on at 2:00: a tap of track 2, from its
    beginning, is another start."""
    metered.quiet = True
    fake.start_polls = 100
    fake.takes_seek = True
    assert traced.select(2)
    _polls(fake, 1)
    assert traced.seek(120)
    _polls(fake, 2)
    assert traced._start_under_way()
    n = len(fake.commands)
    assert traced.select(2)
    _polls(fake, 1)
    assert "SelectTrack" in _starts_sent(fake, n)


def test_a_next_asked_behind_a_tap_waiting_its_turn_moves_from_the_tapped_entry(fake, output, monkeypatch):
    """HQPlayer plays slot 2 of four; a slow command holds the command lock, a
    tap of track 1 waits its turn, then Next is asked: each is watched as its
    turn comes, so Next moves from the tap's entry onto track 2 — the start
    under way — and a tap of track 1 then is another track, and goes."""
    mgr, b = output
    _at_slot_2(mgr, b, fake)
    _moving_transport(fake, monkeypatch)
    fake.start_polls = 100
    link = _link()
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    tap = threading.Thread(target=lambda: b.select(1, "track-1"), daemon=True)
    tap.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    nxt = threading.Thread(target=b.next, daemon=True)
    nxt.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    for t in (vol, tap, nxt):
        t.join(10)
    _polls(fake, 2)
    with fake._lock:
        assert fake.track == 2
    assert b._starts_already(mgr.queue.item_at(2))
    assert b.select(1, "track-1")
    _polls(fake, 2)
    with fake._lock:
        assert fake.track == 1


def test_a_play_waiting_its_turn_before_a_next_goes(fake, output, monkeypatch):
    """Paused on track 1; a slow command holds the command lock; Play waits
    its turn, then Next is asked. The Play's turn comes first, with no start
    under way — the Next is watched only at its own turn — so the Play goes,
    and the Next after it."""
    mgr, b = output
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", 5.0)
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    play = threading.Thread(target=b.play, daemon=True)
    play.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    nxt = threading.Thread(target=b.next, daemon=True)
    nxt.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    for t in (vol, play, nxt):
        t.join(10)
    assert [c for c, _ in fake.commands[n:] if c not in _QUESTIONS] == ["Volume", "Play", "Next"]


def test_on_a_playlist_that_is_no_mirror_a_tap_behind_a_play_waiting_its_turn_rebuilds_nothing(fake, output):
    """The start of track 2 under way, the mirror lost meanwhile; a slow
    command holds the command lock and a Play — itself that start — waits
    its turn. A Play changes nothing of what starts, so it is no word the tap
    waits behind: a tap of track 2 is that start too, and nothing goes."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    assert b.select(2, "track-2")
    assert _wait(lambda: mgr._latest_status.get("starting") is True
                 and mgr._latest_status.get("state") == "playing", 5.0)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    play = threading.Thread(target=b.play, daemon=True)
    play.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    assert b.select(2, "track-2")
    for t in (vol, play):
        t.join(10)
    _settled(fake)
    assert [c for c, _ in fake.commands[n:] if c not in _QUESTIONS] == ["Volume"]


def test_a_play_asked_on_the_mirror_and_waiting_its_turn_is_no_word_a_press_waits_behind(fake, output):
    """The start of track 2 under way; a slow command holds the command lock,
    a Play is asked while the playlist is the mirror and waits its turn, and
    the mirror is lost meanwhile. A tap of track 2 is a play press then: no
    word that would change what starts waits ahead of it, so it is that
    start, and nothing goes."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    assert b.select(2, "track-2")
    assert _wait(lambda: mgr._latest_status.get("starting") is True
                 and mgr._latest_status.get("state") == "playing", 5.0)
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    play = threading.Thread(target=b.play, daemon=True)
    play.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    assert b.select(2, "track-2")
    for t in (vol, play):
        t.join(10)
    _settled(fake)
    assert [c for c, _ in fake.commands[n:] if c not in _QUESTIONS] == ["Volume"]


def test_a_play_whose_turn_comes_while_a_removal_holds_words_is_the_start_under_way(fake, output):
    """The start of track 2 under way; a slow command holds the command lock,
    a second phone's Play waits its turn, and a removal of track 3 begins —
    it holds the person's words and starts nothing of its own. The Play's
    turn comes while it holds them: the start under way is still the tap's,
    and the Play sends nothing."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.start_polls = 100
    assert b.select(2, "track-2")
    assert _wait(lambda: mgr._latest_status.get("starting") is True, 5.0)
    link = _link()
    n = len(fake.commands)
    fake.service["Volume"] = 1.0
    vol = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    play = threading.Thread(target=b.play, daemon=True)
    play.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    rm = threading.Thread(target=lambda: mgr.remove(3, "track-3"), daemon=True)
    rm.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == 2, timeout=3)
    for t in (vol, play, rm):
        t.join(10)
    _settled(fake)
    _polls(fake, 1)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2"]
    assert _starts_sent(fake, n) == []


def test_next_while_the_nodes_own_removal_plays_out_is_a_start_under_way(fake, output, monkeypatch):
    """HQPlayer plays slot 2 of four; the person removes it — it plays out,
    the playlist a tail mirror — and presses Next: HQPlayer's own Next from
    the removal's place onto track 3, watched as any start, aimed there."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    fake.start_polls = 100                              # track 3 builds before any sound
    n = len(fake.commands)
    assert b.next()
    assert "Next" in [c for c, _ in fake.commands[n:]]
    assert b._attempt.intent == "next" and b._start_under_way()
    assert b._starts_already(mgr.queue.item_at(2))      # track 3, the queue's slot 2 now


def test_hqplayers_own_advance_out_of_the_nodes_own_removal_starts_the_track_after_it(fake, output):
    """Slot 2 removed while it plays: it plays out to its end, and HQPlayer's
    own advance moves on to the entry after it — track 3, the queue's slot 2
    now, found from the removal's place."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    with fake._lock:
        fake.advance_polls = 100                        # the tail and the next one's build
        fake.length = int(fake.position) + 2            # it ends two reads from now
    assert _wait(lambda: b._attempt is not None and b._attempt.intent == "advance", 10.0)
    assert b._starts_already(mgr.queue.item_at(2))


def test_a_previous_during_hqplayers_own_advance_ends_that_start(traced, fake, monkeypatch, tmp_path, metered):
    """Track 1 played to its end: HQPlayer's own advance onto track 2 is under
    way, the last entry named the first. Previous then is watched from the
    advance's entry: HQPlayer's own Previous takes entry 1 again and plays it,
    and the advance's start is under way no more."""
    monkeypatch.setattr(diag, "START_LIMIT_S", 30.0)
    att = _advancing(traced, fake, monkeypatch, tmp_path, build=2.0, polls=100, refused=None, log=False)
    assert traced._last_entry == hb.Entry(1)
    metered.quiet = True
    dispatch = fake._dispatch

    def previous_takes_entry_1(cmd, attrs):
        if cmd != "Previous":
            return dispatch(cmd, attrs)
        with fake._lock:
            fake.commands.append((cmd, attrs))
            fake._advancing = None
            fake.track, fake.position, fake.state = 1, 0.0, int(PlaybackState.PLAYING)
            fake._starting = 3                          # at 0:00 while it builds
            fake._took()
        return '<Previous result="OK"/>'
    monkeypatch.setattr(fake, "_dispatch", previous_takes_entry_1)
    assert traced.previous()
    assert traced._attempt is not att and traced._attempt.intent == "previous"
    _polls(fake, 2)
    heard = _status_reads(fake)
    metered.quiet = False                               # track 1 sounds
    assert _wait(lambda: _status_reads(fake) > heard)   # ...and its sound wakes the poller: that read
    _polls(fake, 4)
    with fake._lock:
        assert fake.track == 1 and fake.position >= 2.0
    assert not traced._start_under_way()


def test_a_tap_during_a_play_from_a_stop_on_no_entry_goes(traced, fake, metered):
    """The queue played to its end: HQPlayer stopped on no entry, the last it
    read the queue's last. A Play from there names no entry HQPlayer starts,
    so a tap of the queue's last track meanwhile is no start under way: it
    goes."""
    assert traced.select(2)
    _closed()
    fake.end_now()
    _polls(fake, 3)
    assert traced._last_tick.state == "stopped" and traced._spot_at() is None
    metered.quiet = True
    fake.start_polls = 100
    assert traced.play()
    _polls(fake, 1)
    assert traced._start_under_way() and traced._attempt.target is None
    assert traced.select(2)
    _polls(fake, 2)
    with fake._lock:
        assert fake.track == 2


# -- HQPlayer 6's readings, its lists and their descriptions (hqplayer_client) ----------

_LISTS_624 = Path(__file__).parent / "fixtures" / "hqp_lists" / "desktop_6.2.4.json"


@pytest.fixture
def client(fake):
    c = HQPlayerClient("127.0.0.1", fake.port, timeout=2.0)
    assert c.connect()
    yield c
    c.disconnect()


def test_adaptive_volume_is_switched_and_a_refusal_is_said(fake, client):
    assert client.set_adaptive_volume(True)
    assert fake.commands[-1] == ("SetAdaptiveVolume", {"value": "1"})
    assert client.set_adaptive_volume(False)
    assert fake.commands[-1] == ("SetAdaptiveVolume", {"value": "0"})
    fake.replies["SetAdaptiveVolume"] = ('<SetAdaptiveVolume result="Error">not authenticated '
                                         'and no internet access</SetAdaptiveVolume>')
    assert not client.set_adaptive_volume(True)
    assert client.refusal() == "not authenticated and no internet access"


def test_hqplayer_6s_status_readings_are_typed_and_none_where_a_build_has_none(fake, client):
    import json
    raw = json.loads(_LISTS_624.read_text())["raw"]
    fake.replies["Status"] = raw["status_playing"]          # Desktop 6.2.4, PCM sinc-MGa at 16×
    st = client.get_status()
    assert (st.apod, st.active_bits, st.active_channels) == (0, 32, 2)
    assert st.output_delay == pytest.approx(3.229092)       # 3229092 µs
    assert (st.correction, st.filter_20k, st.filter_junk) == (False, False, 0)
    assert st.display_position == pytest.approx(5.0155102040816324)
    del fake.replies["Status"]                               # a build that reports none of them
    st = client.get_status()
    assert [getattr(st, k) for k in ("apod", "active_bits", "active_channels", "output_delay",
                                     "correction", "filter_20k", "filter_junk",
                                     "display_position")] == [None] * 8


def test_hqplayer_6s_readings_reach_the_status_while_it_gives_them(fake, listens):
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.PLAYING), 1
        assert _wait(lambda: mgr._latest_status.get("state") == "playing")
        assert "apod" not in mgr._latest_status and "output_delay" not in mgr._latest_status
        with fake._lock:
            fake.status_extra = {"apod": "4", "active_bits": "1", "active_channels": "2",
                                 "output_delay": "1743000", "correction": "1", "filter_20k": "0",
                                 "filter_junk": "2", "display_position": "12.5"}
        assert _wait(lambda: mgr._latest_status.get("apod") == 4)
        s = mgr._latest_status
        assert (s["active_bits"], s["active_channels"], s["output_delay"]) == (1, 2, 1.743)
        assert (s["correction"], s["filter_20k"], s["filter_junk"]) == (True, False, 2)
        assert s["display_position"] == 12.5
    finally:
        b.shutdown()


def test_hqplayer_6s_state_switches_are_read_and_none_where_a_build_has_none(fake, client):
    import json
    fake.replies["State"] = json.loads(_LISTS_624.read_text())["raw"]["state"]
    st = client.get_state()
    assert (st["filter_20k"], st["filter_junk"], st["random"], st["repeat"]) == (False, 0, False, 0)
    assert (st["mode"], st["filter1x"], st["filterNx"], st["shaper"]) == (2, 48, 51, 24)
    fake.replies["State"] = '<State mode="1" filter="3" shaper="1" volume="-3"/>'
    st = client.get_state()
    assert (st["filter_20k"], st["filter_junk"], st["random"], st["repeat"]) == (None,) * 4


_LIST_GETTERS = [
    ("get_modes", "GetModes", '<ModesItem index="1" name="PCM" value="0"/>',
     [{"index": 1, "name": "PCM", "value": 0}]),
    ("get_rates", "GetRates", '<RatesItem index="1" rate="705600"/>', [{"index": 1, "rate": 705600}]),
    ("get_filters", "GetFilters",
     '<FiltersItem index="57" name="sinc-MGa" value="20" arg="0" '
     'description="4/5 transients, timbre, space ⥮ 2^x up"/>',
     [{"index": 57, "name": "sinc-MGa", "value": 20, "arg": 0,
       "description": "4/5 transients, timbre, space ⥮ 2^x up",
       "parsed": {"rating": 4, "focus": ["transients", "timbre", "space"], "ratio": "2^x",
                  "up": True, "mode": "pcm"}}]),
    ("get_shapers", "GetShapers", '<ShapersItem index="24" name="ASDM7EC-fast" value="34" '
     'description="Gen7"/>',
     [{"index": 24, "name": "ASDM7EC-fast", "value": 34, "description": "Gen7",
       "parsed": {"generation": 7}}]),
    ("get_inputs", "GetInputs", '<InputsItem name="optical"/>', ["optical"]),
    ("matrix_list_profiles", "MatrixListProfiles", '<MatrixProfile name="room"/>', ["room"]),
]


@pytest.mark.parametrize("method,command,item,listed", _LIST_GETTERS,
                         ids=[g[0] for g in _LIST_GETTERS])
def test_a_list_hqplayer_did_not_give_is_none_never_empty(fake, client, method, command, item,
                                                          listed):
    get = getattr(client, method)
    fake.replies[command] = f"<{command}>{item}</{command}>"
    assert get() == listed
    fake.replies[command] = f"<{command}/>"                          # answered, and empty
    assert get() == []
    fake.replies[command] = f'<{command} result="Error">no output device</{command}>'
    assert get() is None and client.refusal() == "no output device"
    fake.replies[command] = '<Stop result="OK"/>'                    # another command's answer
    assert get() is None
    assert (client.last_error.result, client.last_error.message) == ("unparsed", "answered <Stop>")
    fake.replies[command] = None                                     # the connection drops unanswered
    assert get() is None and client.last_error.result == "lost"


def test_a_list_hqplayer_builds_past_the_wait_for_is_none(fake):
    c = HQPlayerClient("127.0.0.1", fake.port, timeout=0.3)
    assert c.connect()
    try:
        fake.silence(0.8)
        assert c.get_filters() is None and c.timed_out
    finally:
        c.disconnect()


# Every distinct filter description HQPlayer Desktop 6.2.4 gives (77 SDM and
# 67 PCM filters; 6.2.3 gives the same), read: (rating, focus, ratio, up, mode).
_DESCRIPTIONS = [
    ("1/5 ⥮ 1:1", (1, [], "1:1", False, "pcm")),
    ("2/5 ⥣ 2^x", (2, [], "2^x", False, "sdm")),
    ("3/5 ⥣ 2^x", (3, [], "2^x", False, "sdm")),
    ("4/5 space, timbre ⥣ 2^x", (4, ["space", "timbre"], "2^x", False, "sdm")),
    ("4/5 transients, timbre, space ⥣ 2^x", (4, ["transients", "timbre", "space"], "2^x", False, "sdm")),
    ("4/5 ⥣ 2^x", (4, [], "2^x", False, "sdm")),
    ("4/5 ⥮ 2^x", (4, [], "2^x", False, "pcm")),
    ("2/5 ⥣ Any", (2, [], "Any", False, "sdm")),
    ("2/5 ⥮ Any", (2, [], "Any", False, "pcm")),
    ("3/5 space, transients ⥮ Any", (3, ["space", "transients"], "Any", False, "pcm")),
    ("3/5 transients ⥣ Any", (3, ["transients"], "Any", False, "sdm")),
    ("3/5 transients ⥮ Any", (3, ["transients"], "Any", False, "pcm")),
    ("3/5 transients, space ⥣ Any", (3, ["transients", "space"], "Any", False, "sdm")),
    ("3/5 transients, timbre, space ⥣ Any", (3, ["transients", "timbre", "space"], "Any", False, "sdm")),
    ("3/5 transients, timbre, space ⥮ Any", (3, ["transients", "timbre", "space"], "Any", False, "pcm")),
    ("3/5 ⥣ Any", (3, [], "Any", False, "sdm")),
    ("3/5 ⥮ Any", (3, [], "Any", False, "pcm")),
    ("4/5 space ⥣ Any", (4, ["space"], "Any", False, "sdm")),
    ("4/5 space ⥮ Any", (4, ["space"], "Any", False, "pcm")),
    ("4/5 space, transients ⥣ Any", (4, ["space", "transients"], "Any", False, "sdm")),
    ("4/5 space, transients ⥮ Any", (4, ["space", "transients"], "Any", False, "pcm")),
    ("4/5 space, ⥮ Any", (4, ["space"], "Any", False, "pcm")),
    ("4/5 timbre ⥣ Any", (4, ["timbre"], "Any", False, "sdm")),
    ("4/5 timbre ⥮ Any", (4, ["timbre"], "Any", False, "pcm")),
    ("4/5 transients ⥣ Any", (4, ["transients"], "Any", False, "sdm")),
    ("4/5 transients ⥮ Any", (4, ["transients"], "Any", False, "pcm")),
    ("4/5 transients, timbre ⥣ Any", (4, ["transients", "timbre"], "Any", False, "sdm")),
    ("4/5 transients, timbre ⥮ Any", (4, ["transients", "timbre"], "Any", False, "pcm")),
    ("4/5 transients, timbre, space ⥣ Any", (4, ["transients", "timbre", "space"], "Any", False, "sdm")),
    ("4/5 transients, timbre, space ⥮ Any", (4, ["transients", "timbre", "space"], "Any", False, "pcm")),
    ("4/5 transients, ⥮ Any", (4, ["transients"], "Any", False, "pcm")),
    ("4/5 ⥣ Any", (4, [], "Any", False, "sdm")),
    ("4/5 ⥮ Any", (4, [], "Any", False, "pcm")),
    ("5/5 timbre ⥣ Any", (5, ["timbre"], "Any", False, "sdm")),
    ("5/5 timbre ⥮ Any", (5, ["timbre"], "Any", False, "pcm")),
    ("5/5 timbre, transients ⥣ Any", (5, ["timbre", "transients"], "Any", False, "sdm")),
    ("5/5 transients, timbre, space ⥣ Any", (5, ["transients", "timbre", "space"], "Any", False, "sdm")),
    ("5/5 transients, timbre, space ⥮ Any", (5, ["transients", "timbre", "space"], "Any", False, "pcm")),
    ("1/5 ⥣ Int", (1, [], "Int", False, "sdm")),
    ("2/5 transients ⥣ Int", (2, ["transients"], "Int", False, "sdm")),
    ("2/5 ⥣ Int", (2, [], "Int", False, "sdm")),
    ("2/5 ⥮ Int", (2, [], "Int", False, "pcm")),
    ("3/5 transients ⥣ Int", (3, ["transients"], "Int", False, "sdm")),
    ("3/5 ⥣ Int", (3, [], "Int", False, "sdm")),
    ("3/5 ⥮ Int", (3, [], "Int", False, "pcm")),
    ("4/5 timbre ⥣ Int", (4, ["timbre"], "Int", False, "sdm")),
    ("4/5 ⥣ Int", (4, [], "Int", False, "sdm")),
    ("4/5 ⥮ Int", (4, [], "Int", False, "pcm")),
    ("1/5 ⥮ Int up", (1, [], "Int", True, "pcm")),
    ("2/5 transients ⥮ Int up", (2, ["transients"], "Int", True, "pcm")),
    ("2/5 ⥮ 2^x up", (2, [], "2^x", True, "pcm")),
    ("2/5 ⥮ Any up", (2, [], "Any", True, "pcm")),
    ("3/5 transients, ⥮ Int up", (3, ["transients"], "Int", True, "pcm")),
    ("3/5 ⥮ 2^x up", (3, [], "2^x", True, "pcm")),
    ("3/5 ⥮ Any up", (3, [], "Any", True, "pcm")),
    ("4/5 space, timbre ⥮ 2^x up", (4, ["space", "timbre"], "2^x", True, "pcm")),
    ("4/5 timbre ⥮ Int up", (4, ["timbre"], "Int", True, "pcm")),
    ("4/5 transients ⥮ Int up", (4, ["transients"], "Int", True, "pcm")),
    ("4/5 transients, timbre, space ⥮ 2^x up", (4, ["transients", "timbre", "space"], "2^x", True, "pcm")),
    ("4/5 ⥮ 2^x up", (4, [], "2^x", True, "pcm")),
]


def test_every_filter_description_hqplayer_6_gives_is_read():
    import json
    from hqplayer_client import parse_filter_description
    lists = json.loads(_LISTS_624.read_text())
    given = {f["description"] for f in lists["filters"] + lists["pcm"]["filters"]}
    assert given == {d for d, _ in _DESCRIPTIONS}                 # the table is the whole set
    for text, (rating, focus, ratio, up, mode) in _DESCRIPTIONS:
        assert parse_filter_description(text) == {"rating": rating, "focus": focus, "ratio": ratio,
                                                   "up": up, "mode": mode}, text


def test_one_filter_described_in_both_modes_keeps_each_modes_word_order():
    from hqplayer_client import parse_filter_description as read
    # poly-sinc-short-lp: SDM and PCM order its focus words differently, and
    # each description keeps its own order; poly-sinc-long-lp: PCM keeps a
    # trailing comma; sinc-L: only PCM says `up`.
    a, b = read("3/5 transients, space ⥣ Any"), read("3/5 space, transients ⥮ Any")
    assert (a["focus"], b["focus"]) == (["transients", "space"], ["space", "transients"])
    for sdm, pcm in (("3/5 transients, space ⥣ Any", "3/5 space, transients ⥮ Any"),
                     ("4/5 space ⥣ Any", "4/5 space, ⥮ Any"),
                     ("3/5 ⥣ 2^x", "3/5 ⥮ 2^x up")):
        a, b = read(sdm), read(pcm)
        assert (a["mode"], b["mode"]) == ("sdm", "pcm")
        assert (a["rating"], set(a["focus"]), a["ratio"]) == (b["rating"], set(b["focus"]), b["ratio"])


def test_modulator_generations_are_read_and_a_dither_has_none():
    import json
    from hqplayer_client import parse_shaper_description
    lists = json.loads(_LISTS_624.read_text())
    assert ({s["description"] for s in lists["shapers"]}
            == {f"Gen{n}" for n in range(1, 9)})                  # SDM: the modulators
    for n in range(1, 9):
        assert parse_shaper_description(f"Gen{n}") == {"generation": n}
    assert {s["description"] for s in lists["pcm"]["shapers"]} == {""}   # PCM: the dithers
    assert parse_shaper_description("") is None


def test_a_description_in_a_shape_not_read_here_is_kept_raw_and_said_once(caplog, monkeypatch):
    import hqplayer_client
    from hqplayer_client import parse_filter_description, parse_shaper_description
    # Said once per process: this test starts from a process that said none
    monkeypatch.setattr(hqplayer_client, "_unread_descriptions", set())
    assert parse_filter_description("") is None                      # HQPlayer 5: no description
    for _ in range(3):
        assert parse_filter_description("5/5 warmth ⥮ Any") is None    # a focus word not known here
        assert parse_filter_description("five stars") is None
        assert parse_shaper_description("Gen 9") is None
    said = [r.getMessage() for r in caplog.records if "does not read" in r.getMessage()]
    assert len(said) == 3
    assert any("'5/5 warmth ⥮ Any'" in m for m in said)


def test_a_filter_hqplayer_describes_unreadably_keeps_its_description(fake, client):
    fake.replies["GetFilters"] = ('<GetFilters><FiltersItem index="1" name="new-filter" value="9" '
                                  'arg="0" description="6/5 ⥮ Any"/></GetFilters>')
    assert client.get_filters() == [{"index": 1, "name": "new-filter", "value": 9, "arg": 0,
                                     "description": "6/5 ⥮ Any", "parsed": None}]


def test_the_hqplayer_screen_is_told_which_lists_hqplayer_did_not_give(fake, monkeypatch):
    import hqp_library
    from routers import hqplayer as hqp_router
    from routers import settings as settings_router
    monkeypatch.setattr(hqp_library, "endpoint_by_address", lambda host, port: None)
    monkeypatch.setattr(settings_router, "_hqp_library_state", lambda: {})
    monkeypatch.setattr(hqp_router, "_load_favorites", lambda: [])
    fake.replies["GetModes"] = ('<GetModes><ModesItem index="0" name="[source]" value="-1"/>'
                                '</GetModes>')
    fake.replies["GetFilters"] = '<GetFilters result="OK"/>'
    fake.replies["GetShapers"] = '<GetShapers result="Error"/>'
    fake.replies["MatrixListProfiles"] = None
    s = hqp_router.get_state()
    assert s["connected"]
    assert s["modes"] == [{"index": 0, "name": "[source]", "value": -1}]
    assert s["filters"] == [] and s["rates"] == []                  # answered, and empty
    assert s["shapers"] is None and s["matrix_profiles"] is None
    assert s["missing"] == ["shapers", "matrix_profiles"]
    # the marks of a queued file are not made from a list it did not give
    lists = {"modes": s["modes"], "rates": [], "filters": [], "shapers": None}
    assert hqp_router._headroom({"id": 7, "hqp_engine": "6.2.4"}, {"mode": 0}, None, lists,
                                hqp_router._Heard(44100, 2, False, False)) == {}


# -- The atlas on the HQPlayer screen: rows joined by name, a card per name -------
# On the synthetic atlas of tests/fixtures/hqp_atlas (every name, number and
# word invented), as the node's own copy; nothing shipped.

_ATLAS = Path(__file__).parent / "fixtures" / "hqp_atlas" / "app-synthetic.json"
_ATLAS_MODES = ('<GetModes><ModesItem index="0" name="[source]" value="-1"/>'
                '<ModesItem index="1" name="PCM" value="0"/><ModesItem index="2" name="SDM (DSD)" value="1"/>'
                '</GetModes>')


def _items(tag, rows):
    arg = ' arg="1"' if tag == "FiltersItem" else ""
    return "".join(f'<{tag} index="{i}" name="{name}" value="{i}"{arg} description="{text}"/>'
                   for i, name, text in rows)


_ATLAS_PCM = ("<GetFilters>" + _items("FiltersItem", [
    (3, "demo-new", "1/5 ⥮ 1:1"), (5, "demo-sinc-a", "4/5 transients, timbre, space ⥮ 2^x up"),
    (6, "demo-sinc-b", "4/5 transients, timbre, space ⥮ 2^x up"), (8, "demo-gauss-x", "5/5 timbre ⥮ Any")])
    + "</GetFilters>")
_ATLAS_SDM = ("<GetFilters>" + _items("FiltersItem", [
    (2, "demo-sinc-a", "4/5 transients, timbre, space ⥣ 2^x"), (4, "demo-2s", "2/5 ⥣ Any")]) + "</GetFilters>")
_ATLAS_DITHERS = "<GetShapers>" + _items("ShapersItem", [(0, "none", ""), (1, "DEMO-TPDF", "")]) + "</GetShapers>"
_ATLAS_MODULATORS = ("<GetShapers>" + _items("ShapersItem", [
    (0, "DMX5", "Gen1"), (1, "DMX7EC-c", "Gen9"), (2, "DMX7EC-a", "Gen9"), (3, "DMX7EC-b", "Gen9"),
    (4, "DMXH8", "Gen8")]) + "</GetShapers>")


def _atlas_screen(monkeypatch, fake, tmp_path, *, atlas=True, engine="9.4.1", sdm=False, doc=None):
    """The HQPlayer screen over a fake HQPlayer listing some of the synthetic
    atlas's names, the atlas as the node's own copy — or none at all."""
    import hqp_atlas
    hqp_router = _screen(monkeypatch)
    overlay = tmp_path / "hqp_atlas.json"
    if not atlas:
        overlay.unlink(missing_ok=True)
    elif doc is None:
        overlay.write_bytes(_ATLAS.read_bytes())
    else:
        overlay.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(hqp_atlas, "SHIPPED", tmp_path / "shipped.json")
    monkeypatch.setattr(settings, "hqp_atlas_overlay", str(overlay))
    fake.replies["GetInfo"] = ('<GetInfo name="fake" product="Signalyst HQPlayer Fake" version="9" '
                               f'platform="Linux" engine="{engine}"/>')
    fake.replies["GetModes"] = _ATLAS_MODES
    fake.replies["State"] = f'<State mode="{2 if sdm else 1}" filter="5" shaper="0" rate="0" volume="-3"/>'
    fake.replies["GetFilters"] = _ATLAS_SDM if sdm else _ATLAS_PCM
    fake.replies["GetShapers"] = _ATLAS_MODULATORS if sdm else _ATLAS_DITHERS
    return hqp_router


def _facts_text(row):
    from hqp_atlas import plain
    f = row["facts"]
    return [plain(c["parts"]) for c in f["chips"]], f["line3"] and plain(f["line3"])


def test_without_an_atlas_file_the_screens_rows_carry_hqplayers_facts_alone(fake, monkeypatch, tmp_path):
    import hqp_atlas
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, atlas=False)
    s = hqp_router.get_state(dsp=True)
    assert s["connected"] and "atlas" not in s
    assert [r["name"] for r in s["filters"]] == ["demo-new", "demo-sinc-a", "demo-sinc-b", "demo-gauss-x"]
    assert all(set(row) == {"index", "name", "value", "arg", "description", "parsed", "facts"}
               for row in s["filters"])
    assert all(set(row) == {"index", "name", "value", "description", "parsed", "facts"} for row in s["shapers"])
    a = s["filters"][1]
    assert a["facts"] == hqp_atlas.runtime("filter", a)
    assert _facts_text(a) == (["2^x up"], None)
    assert a["facts"]["words"]["text"] == "transients, timbre, space"
    assert a["facts"]["tag"]["text"] == "Signalyst 4/5"
    assert all(r["facts"]["chips"] == [] and not r["facts"]["card"] for r in s["shapers"])  # dithers
    assert s["favorite_filters"] == []


def test_with_the_nodes_atlas_the_rows_carry_its_facts_by_name_in_hqplayers_order(fake, monkeypatch, tmp_path):
    from hqp_atlas import plain
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path)
    s = hqp_router.get_state(dsp=True)
    assert s["atlas"]["origin"] == "overlay"
    assert [plain(line) for line in s["atlas"]["filters"]] == [
        "Measured on HQPlayer engine 9.4.1", "Properties at 1x · 44.1k → 705.6k"]
    assert [r["name"] for r in s["filters"]] == ["demo-new", "demo-sinc-a", "demo-sinc-b", "demo-gauss-x"]
    rows = {r["name"]: r for r in s["filters"]}
    assert _facts_text(rows["demo-new"]) == (["1:1", "not measured on engine 9.4.1"], None)
    assert rows["demo-new"]["facts"]["chips"][-1]["muted"] is True
    assert _facts_text(rows["demo-sinc-a"]) == (["linear phase", "±12.346 ms", "2^x up"],
                                                "Same output as demo-sinc-b (within one step, compared into 705.6k and "
                                                "768k)")
    assert _facts_text(rows["demo-gauss-x"])[0] == ["intermediate phase", "1.5 ms before · 2.5 ms after",
                                                    "position-dependent", "Any"]
    # Every key HQPlayer gave stays as it gave it; only `facts` is added.
    assert {k: v for k, v in rows["demo-sinc-a"].items() if k != "facts"} == {
        "index": 5, "name": "demo-sinc-a", "value": 5, "arg": 1,
        "description": "4/5 transients, timbre, space ⥮ 2^x up",
        "parsed": {"rating": 4, "focus": ["transients", "timbre", "space"], "ratio": "2^x", "up": True,
                   "mode": "pcm"}}
    every = json.dumps(s, ensure_ascii=False)
    for unlisted in ("demo-poly-lp", "demo-poly-mp", "demo-gauss-xa", "demo-2s", "demo-gone", "DMX7EC", "DMX5"):
        assert unlisted not in every
    assert all(r["facts"]["chips"] == [] for r in s["shapers"])  # a PCM list's dithers: none in the atlas


def test_in_sdm_mode_the_rows_show_their_pcm_facts_and_the_modulators_theirs(fake, monkeypatch, tmp_path):
    from hqp_atlas import plain
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, sdm=True)
    s = hqp_router.get_state(dsp=True)
    assert [plain(line) for line in s["atlas"]["filters"]] == [
        "Measured on HQPlayer engine 9.4.1", "Properties at 1x · 44.1k → 705.6k",
        "In SDM mode: the properties each filter showed in PCM mode."]
    assert [plain(line) for line in s["atlas"]["modulators"]] == ["Measured on HQPlayer engine 9.4.1"]
    rows = {r["name"]: r for r in s["filters"]}
    assert _facts_text(rows["demo-sinc-a"])[0] == ["linear phase", "±12.346 ms", "2^x"]
    assert _facts_text(rows["demo-2s"])[0] == ["Any", "not measured on engine 9.4.1"]
    mods = {r["name"]: r for r in s["shapers"]}
    assert _facts_text(mods["DMX5"])[0] == ["Gen1", "fifth order", "refused at DSD256"]
    assert _facts_text(mods["DMXH8"])[0] == ["Gen8", "fifth order", "refused at every measured rate"]
    bracket = mods["DMX7EC-a"]["facts"]["bracket"]
    assert bracket["key"] == 1 and mods["DMX7EC-b"]["facts"]["bracket"] == bracket
    assert plain(bracket["head"][0]).startswith("DMX7EC: -c, -a, -b — ")


def test_the_engine_hqplayer_reports_decides_what_the_rows_say(fake, monkeypatch, tmp_path):
    from hqp_atlas import plain
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, engine="9.5.0")
    s = hqp_router.get_state(dsp=True)
    assert plain(s["atlas"]["filters"][0]) == "Measured on HQPlayer engine 9.4.1 · this HQPlayer runs engine 9.5.0"
    assert _facts_text(s["filters"][1])[0][0] == "linear phase"
    # Another major engine: HQPlayer's facts, the engine line saying it once.
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, engine="8.0.0")
    s = hqp_router.get_state(dsp=True)
    assert [plain(line) for line in s["atlas"]["filters"]] == [
        "Measured on HQPlayer engine 9.4.1 · this HQPlayer runs engine 8.0.0"]
    assert [_facts_text(r)[0] for r in s["filters"]] == [["1:1"], ["2^x up"], ["2^x up"], ["Any"]]


def test_the_plain_state_carries_no_facts(fake, monkeypatch, tmp_path):
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path)
    s = hqp_router.get_state()
    assert "atlas" not in s
    assert not any("facts" in row for row in s["filters"] + s["shapers"])


def test_a_names_card_answers_only_for_a_name_hqplayer_lists_now(fake, monkeypatch, tmp_path):
    from fastapi import HTTPException
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path)
    card = hqp_router.get_facts("filter", "demo-sinc-a")
    assert (card["title"], card["origin"]) == ("demo-sinc-a", "overlay")
    assert [s["head"] for s in card["sections"]] == [
        "What HQPlayer says", "Apodizing", "The manual", None, "Properties", "Differs only in",
        "The author's stated purpose", "History", "Sources"]
    for kind, name, code in (("filter", "demo-poly-lp", 404),      # in the atlas, not listed
                             ("modulator", "DEMO-TPDF", 404),      # listed: a PCM shapers list is dithers
                             ("dither", "none", 400)):
        with pytest.raises(HTTPException) as e:
            hqp_router.get_facts(kind, name)
        assert e.value.status_code == code
    assert e.value.detail == "kind must be 'filter' or 'modulator'"
    with pytest.raises(HTTPException) as e:
        hqp_router.get_facts("filter", "demo-poly-lp")
    assert e.value.detail == "HQPlayer does not list it now — Refresh asks again."
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, sdm=True)
    card = hqp_router.get_facts("modulator", "DMX7EC-a")
    per_rate = next(s for s in card["sections"] if s["head"] == "Per rate")
    # A rate as the screen names it, its family in the name
    assert [r["label"] for r in per_rate["items"][0]["table"]["rows"]] == ["DSD128", "DSD256 (48k)"]
    from hqp_atlas import plain
    differs = next(s for s in card["sections"] if s["head"] == "Differs only in")
    # The pair's size per rate, as the assistant's tools say it
    assert plain(differs["items"][1]["note"]).startswith("At DSD128, DMX7EC-a / DMX5: idle noise: ")
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, atlas=False)
    card = hqp_router.get_facts("filter", "demo-sinc-a")
    assert card["origin"] is None and [s["head"] for s in card["sections"]] == ["What HQPlayer says"]


def test_no_link_to_an_atlas_page_until_its_release_has_a_date(fake, monkeypatch, tmp_path):
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path)
    names = ["demo-new", "demo-sinc-a", "demo-sinc-b", "demo-gauss-x"]
    said = [hqp_router.get_state(dsp=True)] + [hqp_router.get_facts("filter", n) for n in names]
    assert "sautium.net/hqplayer" not in json.dumps(said)
    doc = json.loads(_ATLAS.read_text(encoding="utf-8"))
    doc["releases"]["9.4.1/pcm"] = "2001-05-06"
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, doc=doc)
    assert "sautium.net/hqplayer" not in json.dumps(hqp_router.get_state(dsp=True))
    links = {n: hqp_router.get_facts("filter", n)["link"] for n in names}
    assert links["demo-sinc-a"]["href"] == "https://sautium.net/hqplayer/filters/demo-sinc-a/"
    assert links["demo-new"] is None


def _settings_xml(tmp_path, adaptive, version):
    """HQPlayer's settings.xml here, its adaptive output rate as (adaptive_rate,
    auto_family) — each `version` a new one, as the reader keys it."""
    path = tmp_path / "settings.xml"
    path.write_text('<?xml version="1.0"?><hqplayer><engine cuda="0" '
                    f'adaptive_rate="{adaptive[0]}" auto_family="{adaptive[1]}"/></hqplayer>')
    os.utime(path, ns=(0, version * 1000))


def _rate_screen(monkeypatch, fake, tmp_path, mgr, sources, *, sdm=False):
    """The HQPlayer screen over a fake HQPlayer at a fixed rate — PCM 705.6 kHz
    with demo-sinc-a (2^x up) in both slots, or SDM at DSD256 (48k) with
    DMX7 512+fs — the synthetic atlas as the node's own copy, `sources` the
    queue's source rates, its adaptive output rate not checked here."""
    from playback import hqp_load
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, sdm=sdm)
    monkeypatch.setattr(hqp_router, "manager", mgr)
    fake.replies["State"], fake.replies["GetRates"] = _RATE_SDM if sdm else _RATE_PCM
    if sdm:
        fake.replies["GetShapers"] = ("<GetShapers>" + _items("ShapersItem", [(0, "DMX5", "Gen1"),
                                                                               (4, "DMX7 512+fs", "Gen5")])
                                      + "</GetShapers>")
    monkeypatch.setattr(hqp_load, "sources", lambda openers: sources)
    monkeypatch.setattr(diag, "local_log_dir", lambda: tmp_path)
    _settings_xml(tmp_path, ("0", "0"), 1)
    return hqp_router


def _rate_said(s):
    from hqp_atlas import plain
    return {row: [plain(p) for p in phrases] for row, phrases in (s.get("rate_check") or {}).items()}


def test_the_screen_says_which_tracks_in_the_queue_hqplayer_cannot_reach_at_its_rate(fake, output, monkeypatch,
                                                                                     tmp_path):
    from hqp_rate_check import Sources
    mgr, b = output
    hqp_router = _rate_screen(monkeypatch, fake, tmp_path, mgr, Sources({44100: 2, 48000: 1}, first=44100))
    claim = ("HQPlayer describes demo-sinc-a as 2^x up: 705.6 kHz is no power-of-two multiple of 48 kHz, so "
             "HQPlayer will stop on the 48 kHz tracks in the queue")
    fix = "Pick a filter HQPlayer describes as Any, or turn on adaptive output rate in HQPlayer's own settings (Output)"
    assert _rate_said(hqp_router.get_state(dsp=True)) == {"filter": [claim + ".", fix + "."]}
    # grayed: HQPlayer picks the rate as it plays, 44.1 kHz among those it may — nothing to say
    _settings_xml(tmp_path, ("1", "0"), 2)
    assert "rate_check" not in hqp_router.get_state(dsp=True)
    # checked: a rate of the source's family alone, and the list's one 48k rate is above 705.6 kHz (B-32)
    _settings_xml(tmp_path, ("1", "1"), 3)
    assert _rate_said(hqp_router.get_state(dsp=True)) == {"rate": [
        "HQPlayer picks the output rate itself, up to 705.6 kHz (adaptive output rate): the 48k family's rate it "
        "can play the 48 kHz tracks in the queue at is 768 kHz, above it, so it will stop on them.",
        "Pick 768 kHz as the output rate: HQPlayer then picks every family's rate up to it."]}
    # a pair never seen: not known, every claim hedged
    _settings_xml(tmp_path, ("0", "1"), 4)
    assert _rate_said(hqp_router.get_state(dsp=True)) == {
        "filter": [claim + " unless its adaptive output rate is on.", fix + " if it is off."]}
    # every track still to play refused, of one family: its rate at the same multiple is a fix too
    _settings_xml(tmp_path, ("0", "0"), 5)
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "sources", lambda openers: Sources({48000: 3}, first=48000))
    assert _rate_said(hqp_router.get_state(dsp=True))["filter"][1] == fix + ", or pick 768 kHz."
    # the plain state, the More drawer's, says none of it
    assert "rate_check" not in hqp_router.get_state()


def test_the_screens_line_names_a_refused_modulator_under_its_row(fake, output, monkeypatch, tmp_path):
    from hqp_rate_check import Sources
    mgr, b = output
    hqp_router = _rate_screen(monkeypatch, fake, tmp_path, mgr, Sources({48000: 1}, first=48000), sdm=True)
    # the node's own copy speaks on the node's own screen
    assert _rate_said(hqp_router.get_state(dsp=True)) == {"modulator": [
        "HQPlayer refused DMX7 512+fs at DSD256 (48k) on engine 9.4.1, so it will stop on the 48 kHz tracks in "
        "the queue.", "Pick another modulator, or another output rate."]}


def test_the_screen_says_nothing_where_the_queue_is_not_what_hqplayer_plays(fake, output, monkeypatch, tmp_path):
    import types
    from hqp_rate_check import Sources
    mgr, b = output
    hqp_router = _rate_screen(monkeypatch, fake, tmp_path, mgr, Sources({44100: 2, 48000: 1}, first=44100))
    assert "rate_check" in hqp_router.get_state(dsp=True)
    with monkeypatch.context() as m:
        m.setattr(type(mgr), "latest_status", property(lambda self: {**self._latest_status, "source": "external"}))
        assert "rate_check" not in hqp_router.get_state(dsp=True)      # another controller's entry plays
    with monkeypatch.context() as m:
        m.setattr(type(b), "drift", property(lambda self: True))
        assert "rate_check" not in hqp_router.get_state(dsp=True)      # its playlist edited elsewhere
    with monkeypatch.context() as m:
        m.setattr(mgr, "_active", types.SimpleNamespace(id="local"))
        assert "rate_check" not in hqp_router.get_state(dsp=True)      # HQPlayer is not the output
    with monkeypatch.context() as m:
        m.setattr(mgr.queue, "snapshot", lambda: [])
        assert "rate_check" not in hqp_router.get_state(dsp=True)      # an empty queue
    for state in (_RATE_PCM[0].replace('rate="3"', 'rate="0"'),         # Auto
                  _RATE_PCM[0].replace('mode="1"', 'mode="0"')):        # [source]
        fake.replies["State"] = state
        assert "rate_check" not in hqp_router.get_state(dsp=True)


def _rate_queue(fake, output, monkeypatch, tmp_path, sources):
    """The queue on HQPlayer at a fixed 705.6 kHz, demo-sinc-a (2^x up) in
    both slots, its adaptive output rate not checked here, no atlas file:
    `sources` the queue's source rates — the held check judged again."""
    import hqp_atlas
    from playback import hqp_load
    mgr, b = output
    fake.replies["GetModes"], fake.replies["GetFilters"] = _ATLAS_MODES, _ATLAS_PCM
    fake.replies["GetShapers"] = _ATLAS_DITHERS
    fake.replies["State"], fake.replies["GetRates"] = _RATE_PCM
    monkeypatch.setattr(hqp_load, "sources", lambda openers: sources)
    monkeypatch.setattr(diag, "local_log_dir", lambda: tmp_path)
    monkeypatch.setattr(hqp_atlas, "SHIPPED", tmp_path / "shipped.json")
    monkeypatch.setattr(settings, "hqp_atlas_overlay", "")
    _settings_xml(tmp_path, ("0", "0"), 1)
    b._rate_event("state", "lists")
    b.poke()
    return mgr, b


def _rate_notice_said(b):
    from hqp_atlas import plain
    n = b.rate_notice()
    return n and (plain(n["data"]["title"]), [plain(t) for t in n["data"]["text"]])


def test_a_queue_hqplayer_cannot_play_in_part_is_said_once_while_a_track_that_can_play_plays(
        fake, output, monkeypatch, tmp_path):
    from hqp_rate_check import Sources
    from playback import hqp_load
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    assert _rate_notice_said(b) == ("Some tracks in the queue cannot play at 705.6 kHz", [
        "HQPlayer describes demo-sinc-a as 2^x up: 705.6 kHz is no power-of-two multiple of 48 kHz, so "
        "HQPlayer will stop on the 48 kHz tracks in the queue."])
    since = b.rate_notice()["since"]
    # a source rate joining the refused ones in the same queue: the words, not the onset
    monkeypatch.setattr(hqp_load, "sources", lambda openers: Sources({44100: 2, 48000: 1, 96000: 1}, first=44100))
    b.queue_changed("append")
    assert _wait(lambda: "48 kHz and 96 kHz" in _rate_notice_said(b)[1][0], 5.0)
    assert b.rate_notice()["since"] == since
    # a pause, then Play again in the same queue: the same onset, no new toast
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", 5.0)
    assert b.rate_notice()["since"] == since
    assert b.play()
    assert _wait(lambda: mgr._latest_status.get("state") == "playing", 5.0)
    assert b.rate_notice()["since"] == since
    # an Any filter through the screen's change: gone at the next tick
    fake.replies["State"] = _RATE_PCM[0].replace('filter="5" filter1x="5" filterNx="5"',
                                                 'filter="8" filter1x="8" filterNx="8"')
    hb.change_dsp({"filter": "demo-gauss-x", "filter1x": "demo-gauss-x"})
    assert _wait(lambda: b.rate_notice() is None, 5.0)


def test_a_started_track_hqplayer_cannot_reach_speaks_through_its_verdict_alone(fake, output, monkeypatch,
                                                                                tmp_path):
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({48000: 2, 44100: 1}, first=48000))
    assert _wait(lambda: b._rate_check is not None and b._rate_check.started_refused, 5.0)
    _polls(fake, 2)
    assert b._rate_check.groups and b.rate_notice() is None


def test_a_track_an_up_filter_not_tried_may_stop_on_plays_and_the_notice_warns_of_the_others(
        fake, output, monkeypatch, tmp_path):
    # demo-sinc-a (2^x up, never tried) at 44.1 kHz on an HQPlayer of engine 6, an 88.2 kHz track playing as
    # HQPlayer reports it: no verdict comes while it plays on, so the notice warns of the 96 kHz tracks it may stop
    # on and says nothing of the rate playing, nor do the screen and the assistant; a "may not play" turned
    # "cannot play" is a notice anew
    from hqp_rate_check import Sources
    from playback import hqp_load
    hqp_router = _screen(monkeypatch)
    monkeypatch.setattr(hqp_router, "manager", output[0])
    fake.sources["A/01.flac"] = (88200, False)
    fake.active.update(rate=44100, filter="demo-sinc-a")
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({88200: 1, 96000: 1}, first=88200))
    fake.replies["State"] = _RATE_PCM[0].replace('rate="3"', 'rate="1"')
    b._rate_event("state", "lists")
    b.poke()
    said = lambda: _rate_notice_said(b) or ("", [])                                     # noqa: E731
    assert _wait(lambda: said()[0] == "Some tracks in the queue may not play at 44.1 kHz", 5.0), said()
    assert not b._rate_check.started_refused and len(said()[1]) == 1
    assert said()[1][0].endswith("so HQPlayer may stop on the 96 kHz tracks in the queue at 44.1 kHz.")
    assert _rate_said(hqp_router.get_state(dsp=True))["filter"][0].endswith(
        "so HQPlayer may stop on the 96 kHz tracks in the queue at 44.1 kHz.")
    # nor does the assistant, through its route: demo-sinc-a in the Nx slot, the one the 88.2 kHz track uses,
    # the setting it asks of
    _picker(monkeypatch, fake)
    told = hqp_router.assistant("filter_facts", name="demo-sinc-a")["text"].split("\n")
    at = told.index("With demo-sinc-a in the Nx slot (88.2 kHz and above; the one this track uses), at this "
                    "output rate and queue:")
    assert told[at + 1].endswith("so HQPlayer may stop on the 96 kHz tracks in the queue at 44.1 kHz.")
    assert sum("may stop" in line for line in told) == 1
    since = b.rate_notice()["since"]
    # a 32 kHz track appended: 44.1 kHz is no power-of-two multiple of it, a stop that will come
    monkeypatch.setattr(hqp_load, "sources", lambda openers: Sources({88200: 1, 96000: 1, 32000: 1}, first=88200))
    b.queue_changed("append")
    assert _wait(lambda: said()[0] == "Some tracks in the queue cannot play at 44.1 kHz", 5.0), said()
    assert b.rate_notice()["since"] != since and len(said()[1]) == 2


def test_a_tick_with_no_verdict_keeps_the_rate_checks_notice(monkeypatch):
    """A tick that gives no verdict — HQPlayer opening an entry, or a queue
    edit in flight on an HQPlayer whose Status names no URI — says nothing
    new of the queue: the notice the tick before served stands, playing or
    paused. Withdrawn there, it came back at the next tick: two notice wakes,
    no toast (atlas-release's review, L2). Stopped, none is served."""
    import hqp_rate_check as rc
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{n}.flac", n) for n in range(1, 5)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    inp = rc.Inputs("pcm", 44100, "not checked", rc.Filter("sinc-short", "Any", True),
                    rc.Filter("closed-form", "2^x", True), measured="6.2.4")
    queue = [88200, 96000, 88200, 48000]
    b._rate_check = rc.check(inp, rc.Sources({r: queue.count(r) for r in queue}, first=queue[0]))
    b._rate_gen, b._rate_slot = q.generation, 1

    def status(position, state=PlaybackState.PLAYING):
        return TrackStatus(state=state, track_index=1, track_id="", position=position, length=300.0,
                           volume=-3.0, src_rate=88200, active_rate=44100, active_filter="sinc-short",
                           track_serial=1)
    for position, asked in ((0.0, 1000.0), (5.0, 1005.0)):
        b._rate_served = b._rate_notice_now(status(position), (1, q.item_at(1), False), asked)
    served = b._rate_served
    assert served is not None
    assert b._rate_notice_now(status(6.0), None, 1006.0) is served
    assert b._rate_notice_now(status(6.0, PlaybackState.PAUSED), None, 1007.0) is served
    assert b._rate_notice_now(status(0.0, PlaybackState.STOPPED), None, 1008.0) is None
    # another setting, the same queue: what was served is that setting's, never kept for this one
    other = rc.Inputs("pcm", 44100, "not checked", rc.Filter("sinc-short", "Any", True),
                      rc.Filter("poly-sinc-gauss-xla", "Any", False), measured="6.2.4")
    b._rate_check = rc.check(other, rc.Sources({r: queue.count(r) for r in queue}, first=queue[0]))
    check = b._rate_check
    assert check.groups and not check.started_refused and check.key != b._rate_onset[0][1]
    assert b._rate_notice_now(status(7.0), None, 1009.0) is None


def test_a_may_hqplayer_disproves_by_playing_is_said_no_more_at_that_setting(monkeypatch):
    # sinc-short (not tried) in the Nx slot, closed-form in the 1x one, at 44.1 kHz on engine 6: a queue of 88.2,
    # 96, 88.2 and 48 kHz tracks. While the take of the slot a "may" names starts — under a second past where its
    # first status read it (a filter HQPlayer builds before it refuses shows one playing status) — the notice
    # stands as it was, as on a tick whose slot is not the one judged; past it the take plays and the notice
    # leaves its rate out. Heard — its own Status naming that source rate, the output rate checked and the filter
    # the "may" names, with the DSP keeping up — the rate is said no more at that setting. A Seek sent after the
    # take's first status was asked (a resume's own, one while HQPlayer builds) moves the position with nothing
    # heard: the take starts anew at the status after it
    import hqp_rate_check as rc
    from datetime import datetime, timedelta, timezone
    from hqp_atlas import plain
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{n}.flac", n) for n in range(1, 5)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    clock = (datetime(2026, 10, 22, tzinfo=timezone.utc) + timedelta(seconds=n) for n in itertools.count())
    monkeypatch.setattr(hb, "datetime", types.SimpleNamespace(now=lambda tz: next(clock)))   # each onset its own
    inp = rc.Inputs("pcm", 44100, "not checked", rc.Filter("sinc-short", "Any", True),
                    rc.Filter("closed-form", "2^x", True), measured="6.2.4")

    def tick(queue, slot, position, speed=None, src=None, out=44100, active="sinc-short", judged=None,
             state=PlaybackState.PLAYING, sdm=False, serial=1):
        judged = judged or slot                                 # the slot the check was judged for
        ahead = queue[judged - 1:]
        b._rate_check = rc.check(inp, rc.Sources({r: ahead.count(r) for r in ahead}, first=ahead[0]))
        b._rate_gen, b._rate_slot = q.generation, judged
        status = TrackStatus(state=state, track_index=slot, track_id="", position=position, length=300.0,
                             volume=-3.0, process_speed=speed, src_rate=src or queue[slot - 1], src_sdm=sdm,
                             active_rate=out, active_filter=active, track_serial=serial)
        b._rate_served = b._rate_notice_now(status, (slot, q.item_at(slot), False), next(asked))  # as the poller does
        n = b._rate_served
        return n and (n["since"], plain(n["data"]["title"]), [plain(t) for t in n["data"]["text"]])

    def reset():
        b._rate_heard, b._rate_onset, b._rate_served = {}, None, None

    asked = itertools.count(1000.0)                             # when each tick's Status was asked

    queue = [88200, 96000, 88200, 48000]
    will = "will stop on the 48 kHz tracks in the queue at 44.1 kHz."
    may96 = ("HQPlayer describes sinc-short as Any up. Of the “up” filters tried on engine 6.2.4, HQPlayer stopped "
             "with all but sinc-M under the source's rate; sinc-short was not tried there, so HQPlayer may stop on "
             "the 96 kHz tracks in the queue at 44.1 kHz.")
    assert tick(queue, 1, 0.0) is None                                  # starting: nothing served before
    b._seek_mark = (120.0, b._rate_take[2] + 0.5, None)                 # a resume's Seek, after that status
    assert tick(queue, 1, 120.0, speed=1.6) is None                     # moved, nothing heard: it starts anew
    assert tick(queue, 1, 120.5, speed=1.6) is None and b.rate_heard(b._rate_check.key) == frozenset()
    b._rate_take = b._seek_mark = None
    assert tick(queue, 1, 0.0) is None
    # past the second, not heard as HQPlayer reports it — the DSP behind, another source rate, output rate or
    # filter, paused, a DSD source: the take plays all the same, and its rate is not said
    for kw in ({"speed": 0.4}, {"src": 96000}, {"out": 88200}, {"active": "poly-sinc-ext2"},
               {"state": PlaybackState.PAUSED}, {"sdm": True}):
        since, title, said = tick(queue, 1, 5.0, **kw)
        assert title == "Some tracks in the queue cannot play at 44.1 kHz" and said[1] == may96, kw
        assert said[0].endswith(will) and len(said) == 2, kw
        assert b.rate_heard(b._rate_check.key) == frozenset(), kw
    assert tick(queue, 1, 5.0, speed=1.6) == (since, title, said)       # heard: the same words
    assert b.rate_heard(b._rate_check.key) == {88200}
    # the slot moved, the check not judged for it yet: nothing of the slot playing is taken as heard
    assert tick(queue, 2, 5.0, judged=1) == (since, title, said)
    assert b.rate_heard(b._rate_check.key) == {88200}
    assert tick(queue, 2, 0.0, serial=2) == (since, title, said)        # the 96 kHz track starting: as it was
    assert tick(queue, 2, 3.0, serial=2) == (since, title, [said[0]])   # heard: neither "may" is said
    assert tick(queue, 3, 0.0, serial=3) == (since, title, [said[0]])   # 88.2 kHz again: heard already
    assert tick(queue, 4, 0.0, serial=4) is None                        # the 48 kHz one: its verdict speaks
    assert b.rate_heard(b._rate_check.key) == {88200, 96000}
    assert b.rate_heard(rc.check(inp._replace(rate=48000), rc.Sources({88200: 1})).key) == frozenset()
    # another engine: what was heard on this one is not taken for it
    b._info = {"engine": "6.2.5"}
    assert b.rate_heard(b._rate_check.key) == frozenset()
    # "may not play" turned "cannot play" is a notice anew; back to "may" and to "cannot" again, it is not
    reset()
    assert tick([88200, 96000], 1, 0.0, serial=5) is None
    may_since = tick([88200, 96000], 1, 5.0, serial=5)[0]
    cannot_since = tick([88200, 96000, 48000], 1, 6.0, serial=5)[0]
    assert cannot_since != may_since
    assert tick([88200, 96000], 1, 7.0, serial=5)[0] == cannot_since
    assert tick([88200, 96000, 48000], 1, 8.0, serial=5)[0] == cannot_since
    # a take started at a spot (a resume after a rebuild) reads the spot at once: one playing status there, the
    # DSP keeping up, proves nothing — a second past it does
    reset()
    assert tick([88200, 96000], 1, 120.0, speed=1.6, serial=6) is None
    assert tick([88200, 96000], 1, 120.6, speed=1.6, serial=6) is None
    assert b.rate_heard(b._rate_check.key) == frozenset()
    assert tick([88200, 96000], 1, 121.2, speed=1.6, serial=6)[2] == [may96]
    assert b.rate_heard(b._rate_check.key) == {88200}
    # a position read earlier than the take's first starts the take anew (a seek back, a restart)
    reset()
    assert tick([88200, 96000], 1, 30.0, speed=0.4, serial=7) is None
    played = tick([88200, 96000], 1, 31.5, speed=0.4, serial=7)         # the DSP behind: plays, not heard
    assert played[2] == [may96] and b.rate_heard(b._rate_check.key) == frozenset()
    assert tick([88200, 96000], 1, 0.2, speed=1.6, serial=7) == played   # back to the start: starting again
    assert tick([88200, 96000], 1, 1.3, speed=1.6, serial=7) == played
    assert b.rate_heard(b._rate_check.key) == {88200}
    # a tick whose slot is not the one the check was judged for serves what was served: after a take that played
    # unheard, within a take's first second (a skip), and for a row tapped after a check judged at rest
    reset()
    assert tick([88200, 96000], 1, 0.0, speed=0.4, serial=8) is None
    played = tick([88200, 96000], 1, 2.0, speed=0.4, serial=8)
    assert tick([88200, 96000], 2, 0.0, judged=1, serial=9) == played and played[2] == [may96]
    reset()
    assert tick([88200, 88200], 1, 0.0, serial=10) is None
    assert tick([88200, 88200], 1, 0.8, serial=10) is None
    assert tick([88200, 88200], 2, 0.0, judged=1, serial=11) is None
    assert tick([88200, 48000], 1, 0.0, serial=15) is None
    assert tick([88200, 48000], 2, 0.0, judged=1, serial=16) is None      # onto one that will stop: its verdict's
    reset()
    assert tick([44100, 96000, 96000], 2, 0.0, judged=1, serial=12) is None
    # a queue of that rate alone: a slow tick past the second, or a pause there, says nothing, nor does a heard one
    reset()
    assert tick([88200, 88200], 1, 0.0, serial=13) is None
    assert tick([88200, 88200], 1, 1.3, state=PlaybackState.PAUSED, serial=13) is None
    assert tick([88200, 88200], 1, 2.5, speed=0.93, serial=13) is None
    assert tick([88200, 88200], 1, 3.5, speed=1.6, serial=13) is None
    assert b.rate_heard(b._rate_check.key) == {88200}
    # a slot starting at another setting holds no notice served for the one before
    b._rate_check = rc.check(inp._replace(rate=88200), rc.Sources({176400: 1, 48000: 1}, first=176400))
    status = TrackStatus(state=PlaybackState.PLAYING, track_index=1, track_id="", position=0.0, length=300.0,
                         volume=-3.0, src_rate=176400, src_sdm=False, active_rate=88200, active_filter="sinc-short",
                         track_serial=14)
    assert b._rate_check.started_may == "sinc-short" and b._rate_notice_now(status, (1, q.item_at(1), False), 0.0) is None


def test_the_held_rate_check_asks_nothing_on_a_plays_path(fake, output, monkeypatch, tmp_path):
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    monkeypatch.setattr(b._sampler, "due", lambda *a, **k: False)     # its State reads aside
    asked = ("State", "GetModes", "GetRates", "GetFilters", "GetShapers")
    # a play: no event of the check's, nothing asked from the call to its answer
    before = len(fake.arrivals)
    assert b.play()
    assert not [c for _, c in fake.arrivals[before:] if c in asked]
    # a new queue: the check's event, its questions only once the owed Play has gone
    before = len(fake.arrivals)
    mgr.replace_queue([_item(f"E:/Music/D/0{i}.flac", 300 + i) for i in range(1, 4)], play=True)
    assert _wait(lambda: "State" in [c for _, c in fake.arrivals[before:]], 8.0)
    sent = [c for _, c in fake.arrivals[before:]]
    adds = [i for i, c in enumerate(sent) if c == "PlaylistAdd"]
    assert adds and not [c for c in sent[adds[0]:sent.index("Play")] if c in asked]


def test_the_held_rate_checks_event_outlasts_a_tick_that_ends_before_its_judgement(fake, output, monkeypatch,
                                                                                    tmp_path):
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    monkeypatch.setattr(b._sampler, "due", lambda *a, **k: False)     # its State reads aside
    # an Any filter set in HQPlayer's own window, its event's State read on a
    # tick in a state HQPlayer does not name (Embedded starting a play), which
    # judges nothing
    fake.replies["State"] = _RATE_PCM[0].replace('filter="5" filter1x="5" filterNx="5"',
                                                 'filter="8" filter1x="8" filterNx="8"')
    with fake._lock:
        named, fake.state = fake.state, 5
    _polls(fake, 1)
    before = len(fake.arrivals)
    b._rate_event("state")
    assert _wait(lambda: "State" in [c for _, c in fake.arrivals[before:]], 5.0)
    _polls(fake, 1)
    assert b.rate_notice() is not None
    # judged on the first tick in a state it names, without asking again
    with fake._lock:
        fake.state = named
    assert _wait(lambda: b.rate_notice() is None, 5.0)
    assert [c for _, c in fake.arrivals[before:]].count("State") == 1


def test_the_held_rate_check_asks_nothing_for_an_intent_watched_since_its_tick_began(fake, output, monkeypatch,
                                                                                      tmp_path):
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    monkeypatch.setattr(b._sampler, "due", lambda *a, **k: False)     # its State reads aside
    watched, advance = [], b._advance

    def watched_mid_tick(status, read_at, playlist):
        # the check's event, then an intent watched while this tick runs, its Play still owed
        if not watched:
            b._rate_event("state")
            watched.append(b._watch("play"))
        return advance(status, read_at, playlist)

    before = len(fake.arrivals)
    monkeypatch.setattr(b, "_advance", watched_mid_tick)
    assert _wait(lambda: watched, 5.0)
    _polls(fake, 3)
    assert "State" not in [c for _, c in fake.arrivals[before:]]
    # the intent ended without a Play: the event, still due, asks then
    watched[0].intent_done(None)
    assert _wait(lambda: "State" in [c for _, c in fake.arrivals[before:]], 5.0)


def test_a_list_hqplayer_refuses_is_asked_again_only_after_an_event_that_can_change_it(fake, output,
                                                                                         monkeypatch, tmp_path):
    mgr, b, playing, rates = _parked(fake, output, monkeypatch, tmp_path)     # refused once, asked once
    # an event that cannot change the answer asks nothing
    mark = len(fake.arrivals)
    b._rate_event("state")                                  # as a new queue asks
    _polls(fake, 3)
    assert [c for _, c in fake.arrivals[mark:] if c != "Status"] == []
    # a DSP change of this node's can: the lists asked again, answered now, and judged
    fake.replies["GetRates"] = _RATE_PCM[1]
    fake.replies["State"] = _RATE_PCM[0].replace('filter="5" filter1x="5" filterNx="5"',
                                                 'filter="8" filter1x="8" filterNx="8"')
    mark = len(fake.arrivals)
    hb.change_dsp({"filter": "demo-gauss-x", "filter1x": "demo-gauss-x"})
    assert _wait(lambda: rates(mark) == 1, 8.0)
    assert _wait(lambda: not b._rate_refused and b._rate_check is not None and not b._rate_check.groups, 5.0)


def test_the_held_rate_check_reads_the_lists_again_after_hqplayer_saved_its_settings(fake, output, monkeypatch,
                                                                                    tmp_path):
    """B-32: an output setting changed in HQPlayer's own window ("48k DSD")
    changes the rates it lists with no mode moved and no return; its saved
    settings.xml is the sign, read at the check's next event."""
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    rates = lambda mark: [c for _, c in fake.arrivals[mark:]].count("GetRates")      # noqa: E731
    mark = len(fake.arrivals)
    b._rate_event()                                         # as the slot read moving asks
    _polls(fake, 3)
    assert rates(mark) == 0
    _settings_xml(tmp_path, ("0", "0"), 2)                  # HQPlayer saved its settings anew
    b._rate_event()
    assert _wait(lambda: rates(mark) == 1, 5.0)
    _polls(fake, 3)
    assert rates(mark) == 1


def test_a_finding_the_rate_list_moves_is_a_notice_anew(fake, output, monkeypatch, tmp_path):
    """B-271 (b): with the adaptive output rate checked, the list HQPlayer
    reads anew after its settings were saved ("48k DSD" turned off in its own
    window) moves the finding with no knob of the setting moved: its notice
    is new, as a moved knob's is — not the old notice with new words."""
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    said = lambda: " ".join((_rate_notice_said(b) or ("", []))[1])                 # noqa: E731
    _settings_xml(tmp_path, ("1", "1"), 2)                  # checked: the source's family alone
    b._rate_event()
    assert _wait(lambda: "the 48k family's rate it can play" in said(), 5.0), said()
    since, key = b.rate_notice()["since"], b._rate_check.key
    fake.replies["GetRates"] = ("<GetRates>" + "".join(f'<RatesItem index="{i}" rate="{r}"/>' for i, r in
                                                       enumerate((0, 44100, 88200, 705600))) + "</GetRates>")
    _settings_xml(tmp_path, ("1", "1"), 3)
    b._rate_event()
    assert _wait(lambda: "it lists no rate of the 48k family" in said(), 5.0), said()
    assert b._rate_check.key == key and b.rate_notice()["since"] != since


def test_a_rate_list_read_anew_where_no_finding_reads_it_keeps_the_notices_onset(fake, output, monkeypatch,
                                                                                 tmp_path):
    """With the adaptive output rate not checked the findings are the fixed
    rate's: the list feeds only the fix's words, and a list read anew is no
    notice anew (B-271 b, review round 1 L2)."""
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    since, before = b.rate_notice()["since"], b._rate_check
    fake.replies["GetRates"] = ("<GetRates>" + "".join(f'<RatesItem index="{i}" rate="{r}"/>' for i, r in
                                                       enumerate((0, 44100, 88200, 705600))) + "</GetRates>")
    _settings_xml(tmp_path, ("0", "0"), 2)
    b._rate_event()
    assert _wait(lambda: b._rate_check is not before, 5.0)        # judged again, on the list read anew
    assert [r["rate"] for r in b._rate_reads[1]["rates"]] == [0, 44100, 88200, 705600]
    assert b._rate_check.rates == () and b.rate_notice()["since"] == since


def _parked(fake, output, monkeypatch, tmp_path):
    """The held check parked on a refused rate list while HQPlayer stands
    still, its output device gone: (manager, backend, HQPlayer's playing
    state to give back, a count of rate-list questions since a mark)."""
    from hqp_rate_check import Sources
    mgr, b = _rate_queue(fake, output, monkeypatch, tmp_path, Sources({44100: 2, 48000: 1}, first=44100))
    assert _wait(lambda: b.rate_notice() is not None, 5.0)
    monkeypatch.setattr(b._sampler, "due", lambda *a, **k: False)     # its State reads aside
    with fake._lock:
        playing, fake.state = fake.state, int(PlaybackState.STOPPED)
    fake.replies["GetRates"] = '<GetRates result="Error">no output device</GetRates>'
    rates = lambda mark: [c for _, c in fake.arrivals[mark:]].count("GetRates")      # noqa: E731
    _polls(fake, 1)                                         # its stop read by the poller
    mark = len(fake.arrivals)
    b._rate_event("state", "lists")                         # as HQPlayer coming back asks
    assert _wait(lambda: rates(mark) == 1, 5.0)
    _polls(fake, 3)
    assert rates(mark) == 1
    return mgr, b, playing, rates


def test_a_parked_rate_check_asks_again_after_hqplayer_saved_its_settings(fake, output, monkeypatch, tmp_path):
    """The output device set again in HQPlayer's own window is a save of its
    settings.xml: the park's lists are asked at the next event, once."""
    mgr, b, playing, rates = _parked(fake, output, monkeypatch, tmp_path)
    fake.replies["GetRates"] = _RATE_PCM[1]
    _settings_xml(tmp_path, ("0", "0"), 2)
    mark = len(fake.arrivals)
    b._rate_event("state")                                  # as a new queue asks
    assert _wait(lambda: rates(mark) == 1, 5.0)
    assert _wait(lambda: not b._rate_refused, 5.0)
    _polls(fake, 3)
    assert rates(mark) == 1


def test_a_parked_rate_check_asks_again_once_when_hqplayer_plays_a_slot_of_ours(fake, output, monkeypatch,
                                                                                 tmp_path, caplog):
    caplog.set_level(logging.INFO)
    mgr, b, playing, rates = _parked(fake, output, monkeypatch, tmp_path)
    asked = lambda mark: [c for _, c in fake.arrivals[mark:]                          # noqa: E731
                          if c in ("State", "GetModes", "GetRates", "GetFilters", "GetShapers")]
    # HQPlayer plays a slot of ours: asked again, State with the lists, once — refused again, the park
    # stays, said no more
    mark = len(fake.arrivals)
    with fake._lock:
        fake.state = playing
    assert _wait(lambda: rates(mark) == 1, 5.0)
    _polls(fake, 4)
    assert asked(mark) == ["State", "GetModes", "GetRates", "GetFilters", "GetShapers"]
    assert caplog.text.count("the rate check waits for an event") == 1
    # another play of the same park — a Stop, then Play — asks nothing
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)
    _polls(fake, 2)
    with fake._lock:
        fake.state = playing
    _polls(fake, 4)
    assert rates(mark) == 1
    # answered at an event that can change it, then refused anew as HQPlayer plays, its output gone and
    # the play with it: a new park — the status of its own tick, asked for before the refusal, no play
    # after it — whose next play asks again
    fake.replies["GetRates"] = _RATE_PCM[1]
    b._rate_event("state", "again")                         # as a DSP change of this node's asks
    assert _wait(lambda: "the rate check judges anew" in caplog.text, 5.0)
    fake.replies["GetRates"] = '<GetRates result="Error">no output device</GetRates>'

    def stops_as_it_refuses(f, conn, what, command):
        # once, and by the fake itself: the test may see the question arrive before the fake runs this
        if what == "in" and command == "GetRates":
            f.state, f.on_wire = int(PlaybackState.STOPPED), None
    fake.on_wire = stops_as_it_refuses
    mark = len(fake.arrivals)
    b._rate_event("state", "lists")                         # as HQPlayer coming back asks
    assert _wait(lambda: rates(mark) == 1, 5.0)
    _polls(fake, 3)
    assert rates(mark) == 1 and caplog.text.count("the rate check waits for an event") == 2
    with fake._lock:
        fake.state = playing
    assert _wait(lambda: rates(mark) == 2, 5.0)
    _polls(fake, 4)
    assert rates(mark) == 2
    said = [r for r in caplog.records if any(line in r.getMessage() for line in (
        "the rate check waits for an event", "the rate check judges anew"))]
    assert [r.levelno for r in said] == [logging.INFO] * 3, said      # a park, its end, a park


def test_a_parked_rate_check_asks_nothing_when_hqplayer_plays_an_entry_not_ours(fake, output, monkeypatch,
                                                                                 tmp_path):
    mgr, b, playing, rates = _parked(fake, output, monkeypatch, tmp_path)
    monkeypatch.setattr(b, "_playing", lambda status, **k: (0, None, True))      # another controller's entry
    mark = len(fake.arrivals)
    with fake._lock:
        fake.state = playing
    _polls(fake, 4)
    assert rates(mark) == 0


def test_a_card_while_hqplayer_builds_or_is_lent_is_busy(fake, output, monkeypatch, tmp_path):
    from fastapi import HTTPException
    mgr, b = output
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path)
    fake.build("SetFilter", 2.0)
    assert hb.change_dsp({"filter": "demo-sinc-a", "filter1x": "demo-sinc-a"})["building"] is not None
    with pytest.raises(HTTPException) as e:
        hqp_router.get_facts("filter", "demo-sinc-a")
    assert e.value.status_code == 409 and "building the filter" in e.value.detail
    assert _wait(lambda: _link().build.state is None)
    _picker(monkeypatch, fake)
    monkeypatch.setattr(hqp_router, "manager", mgr)
    try:
        with mgr.hold("benchmark", "The HQPlayer benchmark is running"):
            n = len(fake.commands)
            with pytest.raises(HTTPException) as e:
                hqp_router.get_facts("filter", "demo-sinc-a")
            assert fake.commands[n:] == []
        assert e.value.status_code == 409 and "benchmark is running" in e.value.detail
    finally:
        if mgr.active is not None and mgr.active is not b:
            mgr.active.shutdown()


def test_the_benchmark_block_says_why_it_has_no_estimate(monkeypatch):
    # an absent estimate read as "[source]" whatever kept it away
    import hqp_library
    from playback import hqp_benchmark
    from routers import hqplayer as hqp_router
    monkeypatch.setattr(hqp_benchmark, "summary", lambda ep: {"job": {"running": False}, "last_run": None})
    monkeypatch.setattr(hqp_library, "local_cuda", lambda: (False, None))
    ep, state = {"id": 7, "hqp_engine": "6.2.4"}, {"mode": 2, "volume": -3.0}
    lists = {"modes": [{"index": 0, "name": "[source]", "value": -1},
                       {"index": 1, "name": "PCM", "value": 0},
                       {"index": 2, "name": "SDM (DSD)", "value": 1}],
             "rates": [], "filters": None, "shapers": []}

    def why(ep, state, lists):
        block = hqp_router._benchmark_block(ep, state, lists, None)
        assert block["estimate"] is None
        return block["no_estimate"], block["other_modes"]
    assert why(None, state, lists) == ("unregistered", [])
    assert why({"id": 7, "hqp_engine": None}, state, lists) == ("unregistered", [])
    assert why(ep, None, lists) == ("state", [])
    assert why(ep, state, lists) == ("lists", [])
    assert why(ep, {"mode": 0, "volume": -3.0}, {**lists, "filters": []}) == ("source", ["pcm", "sdm"])


def test_cuda_offload_is_a_row_only_where_it_says_something(monkeypatch):
    """A question for an HQPlayer elsewhere; here its own setting, and no
    row where its file is not read yet or there is no NVIDIA GPU (B-305)."""
    import hqp_library
    from playback import hqp_backend, hqp_benchmark
    from routers import hqplayer as hqp_router
    monkeypatch.setattr(hqp_benchmark, "summary", lambda ep: {"job": {"running": True}, "last_run": None})
    monkeypatch.setattr(hqp_benchmark, "left_on", lambda *a: None)

    def row(here, read, cuda, nvidia, before_setup=False):
        monkeypatch.setattr(hqp_backend, "_stream_mode", lambda: not here)
        monkeypatch.setattr(hqp_library, "local_cuda", lambda: (read, cuda))
        monkeypatch.setattr(hqp_library, "nvidia_here", lambda: nvidia)
        monkeypatch.setattr(hqp_library, "awaits_host_setup", lambda: before_setup)
        return hqp_router._benchmark_block({"id": 7}, None, {}, None).get("cuda_read", "no row")
    assert row(False, False, None, True) is False                  # elsewhere: asked
    assert row(True, False, None, True) is False                   # its file out of reach: asked
    assert row(True, False, None, True, before_setup=True) == "no row"   # before ./sautium hqplayer
    assert row(True, False, None, False) == "no row"               # no NVIDIA GPU: nothing to ask
    assert row(True, True, "off", False) == "no row"               # a Pi: nothing to say
    assert row(True, True, "off", True) is True
    assert row(True, True, "full", False) is True


def test_the_assistant_is_told_a_list_hqplayer_did_not_give(fake, monkeypatch):
    from routers import settings as settings_router
    from tools import definitions
    monkeypatch.setattr(settings_router, "_read", lambda key: "hqplayer" if key == "output.type" else None)
    fake.replies["GetFilters"] = '<GetFilters result="Error">no output device</GetFilters>'
    fake.replies["GetRates"] = ('<GetRates><RatesItem index="0" rate="0"/>'
                                '<RatesItem index="1" rate="11289600"/></GetRates>')
    assert definitions._h_hqplayer_set_filter("sinc-MGa") == (
        "HQPlayer did not list its filters (no output device) — nothing was changed.")
    assert "SetFilter" not in [c for c, _ in fake.commands]
    text = definitions._h_hqplayer_get_settings()
    assert "Available filters: HQPlayer did not list them (no output device)." in text
    assert "Output modes: none." in text                            # answered, and empty
    # the rates as the Rate knob names them (hqp_atlas.rate_name)
    assert "Sample rates (2):\n  [0] Auto\n  [1] DSD256" in text


def test_a_run_does_not_plan_on_a_list_hqplayer_did_not_give(fake):
    from playback import hqp_benchmark as bench
    fake.replies["GetShapers"] = '<GetShapers result="Error"/>'
    link = bench._Link(lambda s: True)
    assert link.connect()
    try:
        with pytest.raises(bench._Abort, match="^HQPlayer did not list its shapers$"):
            bench._enter_mode(link, 1, switched=False)
    finally:
        link.close()


def test_hqplayer_is_reached_by_address_by_default():
    from config import Settings
    from hqplayer_client import HQPlayerConnection
    assert HQPlayerClient().host == "127.0.0.1"
    assert HQPlayerConnection().client.host == "127.0.0.1"
    # ...and no address is the node's HQPlayer until the person picks one
    assert Settings.model_fields["hqplayer_host"].default is None


# -- SelectTrack starts a stopped HQPlayer ------------------------------------------------

def test_a_new_order_taken_while_stopped_plays_only_on_the_play_press(fake):
    from playback.base import ReorderPlan
    mgr = _album(3)
    b = _mirrored(mgr)
    fake.track = 2                      # stopped on slot 2: a build that keeps the index
    fake.commands.clear()
    items = mgr.queue.snapshot()
    plan = ReorderPlan(seamless=False, status_idx=2, new_status_idx=1, old_before=[items[0]],
                       new_before=[], old_after=[items[2]], new_after=[items[0], items[2]],
                       order=[items[1], items[0], items[2]], position=0, resume=False)
    assert b.queue_reorder(plan)["interrupted"]
    mgr.queue.reorder(plan.order)      # the manager's commit
    assert fake.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/01.flac",
                             "file:///E:/Music/A/03.flac"]
    assert "SelectTrack" not in [c for c, _ in fake.commands]
    assert fake.state == int(PlaybackState.STOPPED) and b._spot_at() == (1, 0)
    fake.commands.clear()
    assert b.play()
    assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Play")][:2] == [
        ("SelectTrack", {"index": "1"}), ("Play", {})]
    assert (fake.state, fake.track) == (int(PlaybackState.PLAYING), 1)


# -- a DSP change waits out a build (hqp_link.BuildWatch, change_dsp) --------------------
#
# Desktop answers nothing on its control port while it builds a setting. The
# watch's moment (BUILDING_AFTER_S) is shortened here: a build of a couple of
# seconds is what a long one is, with its silence, its answer and its end.

@pytest.fixture
def output(fake, listens, monkeypatch):
    """HQPlayer attached as THE output — the manager change_dsp reads — and
    playing slot 1 of three at second 42."""
    from playback import manager as manager_mod
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    _routes_on(monkeypatch, mgr)
    b = _attach(mgr)
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 41.0
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                    and mgr._latest_status.get("position", 0) >= 42)
    yield mgr, b
    fake.world.settle()             # a poller reading in a loop of its own fails the test
    b.shutdown()


def _seen(mgr, key):
    """Every value of `key` the manager's status carried from here on —
    every push, "disconnected" among them: the status observers never hear
    that one."""
    seen = []
    push = mgr._push_status

    def recorded(data):
        seen.append(data.get(key))
        push(data)
    mgr._push_status = recorded
    return seen


def _listened(writes) -> list:
    """(track, percent) of every listen the tracker wrote, in order — once
    its writer has written every listen the ticks so far handed it."""
    assert tracker.written(10)
    return [(p["tid"], round(p["pct"])) for sql, p in writes
            if p and "INSERT INTO listening_history" in sql]


@pytest.mark.parametrize("step", ["next", "previous"])
def test_the_status_hqplayer_gives_as_it_moves_on_is_not_the_new_tracks(fake, output, listens,
                                                                       monkeypatch, step):
    """HQPlayer's first answers after its own Next or Previous name the new
    take — the entry's URI, track_serial one more — with the entry before's
    track index, position and length (Desktop 6 on Windows, probed
    2026-10-16). The track moved to is at its start: never shown at the
    second of the one left, never a listen of it at that second — live, it
    was scrobbled at the old track's 84 % a second after the Next, and its
    listen written as completed."""
    mgr, b = output
    writes, lastfm = listens
    _moving_transport(fake, monkeypatch, transit=2)
    at, to = (1, 2) if step == "next" else (2, 1)
    if at == 2:
        assert b.select(2, "track-2")                    # a tap: track 2 from its start
        assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    with fake._lock:
        fake.position = 200.0                            # two thirds in: its listen scrobbles
    assert _wait(lambda: mgr._latest_status.get("position", 0) >= 200)
    n_written, n_scrobbled = len(_listened(writes)), lastfm.count("scrobble")
    seen = []
    push = mgr._push_status

    def recorded(data):
        seen.append((data.get("track_index"), data.get("position"), data.get("length")))
        push(data)
    mgr._push_status = recorded
    left = mgr._latest_status["position"]
    mgr.queue.item_at(to).duration_seconds = 250.0
    assert getattr(b, step)()
    assert _wait(lambda: any(i == to and p >= 2 for i, p, _ in seen)), seen
    assert all(p < 5 for i, p, _ in seen if i == to), seen   # at its own start, from the first word on
    # Its length the queue's until HQPlayer gives its own — never 0:00 / 0:00
    assert [length for i, _, length in seen if i == to][0] == 250.0, seen
    _polls(fake, 2)
    # The listen left ends where it was left; the one moved to is open, from 0:00
    rows = _listened(writes)[n_written:]
    assert [t for t, _ in rows] == [f"track-{at}"] and rows[0][1] >= round(left / 3), rows
    assert lastfm.count("scrobble") == n_scrobbled, lastfm


def test_a_switch_to_another_hqplayer_carries_the_listen(fake, fake_b, output, listens, monkeypatch):
    """Track 1 playing at 0:42, the output switched to another HQPlayer: it
    takes the queue stopped, holds the spot there, and the switch's play
    press starts the track at that second — one listen on both: nothing
    written at the switch, the track not announced again (live, 2026-10-31:
    every switch wrote a skip of the track playing and opened its listen
    afresh)."""
    import routers.player as player_router
    mgr, b = output
    writes, lastfm = listens
    fake_b.takes_seek = True
    settings_router = _picker(monkeypatch, fake)
    monkeypatch.setattr(player_router, "manager", mgr)
    n_written, n_now = len(_listened(writes)), lastfm.count("update_now_playing")
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    assert mgr.active is not b
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("position", 0) >= 44), mgr._latest_status
    assert any(c == "Seek" and float(a["position"]) >= 42 for c, a in fake_b.commands)
    assert _listened(writes)[n_written:] == []
    assert lastfm.count("update_now_playing") == n_now


def test_a_start_not_yet_taken_on_the_output_a_switch_went_to_ends_no_listen(fake, output, listens):
    """What the switch above is made of, one word at a time. The output the
    switch went to holds the track's spot, stopped; its play press takes the
    spot and starts there; and a read of HQPlayer that comes before HQPlayer
    took that start says it stopped with a start under way and no spot. That
    word ended the listen the switch carried — a row at the spot's second
    written, the track announced again once it played (the test above, red
    in about one full run in four) — where the spot's own word before it and
    a renderer's "loading" did not: the start is the spot, being taken."""
    mgr, b = output
    writes, lastfm = listens
    item = mgr.queue.item_at(1)
    with fake.world.stepping():                         # no read of the poller's own between these
        n_written, n_now = len(_listened(writes)), lastfm.count("update_now_playing")
        tracker.carry_listen(True)
        for extra in ({"resume": {"index": 1, "position": 42, "item": item}},   # holding the spot
                      {"starting": True, "start_slot": 1}):         # the press's start, not yet taken
            mgr._on_backend_status(b, PlaybackStatus(state="stopped", position=0.0, length=300.0,
                                                      queue_index=1, volume=-3.0, extra=extra, item=item))
        mgr._on_backend_status(b, PlaybackStatus(state="playing", position=43.0, length=300.0,
                                                  queue_index=1, volume=-3.0, item=item))
        assert _listened(writes)[n_written:] == []
        assert lastfm.count("update_now_playing") == n_now


def _refused_next(mgr, b, fake, monkeypatch) -> None:
    """Track 1 playing, Next onto track 2, whose rate HQPlayer refuses: it
    stops on it by itself and rests on no entry (Desktop 6); then its
    attempt is judged."""
    _moving_transport(fake, monkeypatch)
    fake.rests_nowhere = True
    fake.refuse_play.add("A/02.flac")
    assert b.next()
    assert _wait(lambda: fake.state == int(PlaybackState.STOPPED) and fake.track == 0)
    assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 2, "position": 0}, 25), \
        mgr._latest_status


def test_a_start_hqplayer_stops_on_by_itself_leaves_the_spot_there(fake, output, monkeypatch):
    """The start was the node's, HQPlayer's stop its own: the spot stays at
    that slot — Now Playing names its track, Play starts it, not HQPlayer's
    first entry (live, 2026-10-31: the rate set right, Play played the
    queue's head)."""
    mgr, b = output
    _refused_next(mgr, b, fake, monkeypatch)
    st = mgr._latest_status
    assert (st["state"], st["track_index"], st["track_id"]) == ("stopped", 2, "track-2")
    fake.refuse_play.clear()                             # the rate set right in HQPlayer
    n = len(fake.commands)
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2)
    assert ("SelectTrack", {"index": "2"}) in fake.commands[n:]


@pytest.mark.parametrize("before", [None, "dsp", "seek", "next"])
def test_a_spot_a_refused_start_left_is_spent_by_another_entry_hqplayer_plays_on_its_own(fake, output,
                                                                                       monkeypatch, before):
    """D6's spot at a start HQPlayer refused; the person then starts entry 1
    in HQPlayer's own window — a take no command of the node's made, its
    position moving: the spot is spent (ROON-COEX §6.1 P8), and Pause then
    Play resumes what plays — never SelectTrack 2, the refused track
    started again. So too after a filter change of the node's at the spot
    (the refusal's natural fix: a take command of the node's, made before
    that take), after a Seek that moved the spot's second (L12: nothing
    sent) and after a Next that moved it to slot 3 (nothing sent either) —
    a spot moved is still the rest rule's."""
    mgr, b = output
    _refused_next(mgr, b, fake, monkeypatch)
    fake.refuse_play.clear()
    if before == "dsp":
        hb.change_dsp({"filter": "f57", "filter1x": "f57"})
        _polls(fake, 2)
        assert b._spot is not None and fake.state == int(PlaybackState.STOPPED)
    elif before == "seek":
        assert b.seek(30)
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 2, "position": 30}, 5)
    elif before == "next":
        assert b.next()
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 3, "position": 0}, 5)
    with fake._lock:
        fake.track_serial += 1                          # the person's Play in HQPlayer's own window
        fake.state, fake.track, fake.position, fake._starting = int(PlaybackState.PLAYING), 1, 0.0, 0
    assert _wait(lambda: b._spot is None and mgr._latest_status.get("track_index") == 1
                 and mgr._latest_status.get("state") == "playing", 10)
    fake.takes_seek = True
    assert b.pause()
    assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), 5)
    n = len(fake.commands)
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING), 10)
    assert [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")] == ["Play"]


@pytest.mark.parametrize("before", [None, "dsp"])
def test_on_hqplayer_5_a_rest_spot_goes_by_the_time_since_the_rest(fake, output, monkeypatch, before):
    """On HQPlayer 5, which names no take, P8 goes by the time rule — no take
    command of the node's since the rest: the person's start of entry 1 in
    HQPlayer's own window spends the rest spot; a filter change of the
    node's since the rest keeps it (the limit of a take no one names)."""
    mgr, b = output
    fake.track_serial = None
    _polls(fake, 2)
    _refused_next(mgr, b, fake, monkeypatch)
    fake.refuse_play.clear()
    if before == "dsp":
        hb.change_dsp({"filter": "f57", "filter1x": "f57"})
        _polls(fake, 2)
        assert b._spot is not None
    with fake._lock:
        fake.state, fake.track, fake.position, fake._starting = int(PlaybackState.PLAYING), 1, 0.0, 0
    assert _wait(lambda: mgr._latest_status.get("track_index") == 1
                 and mgr._latest_status.get("state") == "playing", 10)
    _polls(fake, 3)
    assert (b._spot is None) == (before is None), b._spot


def test_only_the_rest_rules_spot_goes_when_another_entry_of_ours_plays_on_a_take_not_the_nodes(fake):
    """_spot_played's P8 arm on its own: HQPlayer plays entry 1 of ours while
    the spot holds entry 2. The rest rule's spot goes when the take that
    plays is not the node's — HQPlayer 6 says whose it is; HQPlayer 5, which
    names no take, by no take command of the node's since the rest — and
    stays on the node's own take; any other spot, a takeover's among them,
    stays whatever made the take."""
    q = PlaybackManager().queue
    one, two = _item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)
    q.replace([one, two])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    try:
        def spent(rest: bool, by_node, *, took_since_rest: bool = False) -> bool:
            b._spot, b._spot_gen = (two, 0), b._spot_gen + 1
            b._rest_gen = b._spot_gen if rest else -1
            b._rest_left = 100.0
            b._took_at = 101.0 if took_since_rest else 99.0
            b._take_by_node = by_node
            b._spot_played((1, one, False))
            return b._spot is None
        assert spent(True, False) and not spent(True, True)
        assert not spent(False, False) and not spent(False, True)
        assert spent(True, None) and not spent(True, None, took_since_rest=True)
    finally:
        b.shutdown()


def test_next_and_previous_move_the_spot_a_refused_start_left(fake, output, monkeypatch):
    """At that spot Next and Previous move it, as at any spot: no command,
    no sound."""
    mgr, b = output
    _refused_next(mgr, b, fake, monkeypatch)
    n = len(fake.commands)
    assert b.next()
    assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 3)
    assert b.previous() and b.previous()
    assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 1)
    sent = [c for c, _ in fake.commands[n:] if c not in ("Status", "PlaylistGet", "State", "GetInfo",
                                                          "GetModes", "GetRates", "GetFilters",
                                                          "GetShapers", "VolumeRange")]
    assert sent == [] and fake.state == int(PlaybackState.STOPPED)


def _playing_slot(mgr, fake, slot, position=41.0):
    """HQPlayer, in step with the queue, plays its entry `slot` at `position`
    — the status names that slot."""
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), slot, position
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == slot
                    and mgr._latest_status.get("state") == "playing"
                    and abs(mgr._latest_status.get("position", -9) - position) < 2.5), \
        {k: mgr._latest_status.get(k) for k in ("state", "track_index", "position", "source", "resume")}


def _sent(fake, n):
    return [c for c, _ in fake.commands[n:] if c not in _QUESTIONS]


def test_next_on_the_queues_last_track_sends_hqplayer_nothing(fake, output, monkeypatch):
    """B-464 (the owner's Mac node, 0.3.13): Next on the queue's last track
    went to HQPlayer as its own Next, which it refuses at its last entry —
    "HQPlayer did not take Next: HQPlayer refused Next" in the log and on
    the page. At the queue's end the track plays on: nothing sent, the
    end said (None), no refusal to say."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    _playing_slot(mgr, fake, 3)
    n = len(fake.commands)
    assert b.next() is None
    _polls(fake, 2)
    assert _sent(fake, n) == []
    st = mgr.latest_status
    assert (st["state"], st["track_index"]) == ("playing", 3) and "diagnosis" not in st, st


def test_previous_on_the_queues_first_track_within_its_first_seconds_sends_hqplayer_nothing(
        fake, output, monkeypatch):
    """Previous within the first seconds of the queue's first track: no
    track before it, nothing sent — HQPlayer's own Previous at its first
    entry was sent before. Past them Previous restarts the track, on the
    first track as on any (PlaybackManager.previous: a Seek to 0), which is
    why the page keeps Previous there (B-464)."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _playing_slot(mgr, fake, 1, position=0.0)
    assert mgr.latest_status["position"] < 3
    n = len(fake.commands)
    assert player_router.previous_track() == {"ok": True, "end": True}
    _polls(fake, 2)
    assert _sent(fake, n) == []
    assert mgr.latest_status["track_index"] == 1
    _playing_slot(mgr, fake, 1, position=41.0)
    n = len(fake.commands)
    assert player_router.previous_track() == {"ok": True}
    assert _sent(fake, n) == ["Seek"] and fake.commands[n:][-1][1].get("position") == "0"


def test_the_assistants_next_on_the_queues_last_track_says_the_queue_ends_there(fake, output,
                                                                               monkeypatch):
    """hqplayer_next goes the page's way (routers.player): on the queue's last
    track nothing reaches HQPlayer, and the assistant is told the queue ends
    there — never "Skipped", never HQPlayer's refusal."""
    from routers import settings as settings_router
    from tools import definitions
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    _routes_on(monkeypatch, mgr)
    monkeypatch.setattr(settings_router, "_read", lambda key: {"output.type": "hqplayer"}.get(key))
    _playing_slot(mgr, fake, 1, position=0.0)
    n = len(fake.commands)
    assert definitions._h_hqplayer_previous() == "The queue starts here: there is no track before this one."
    assert _sent(fake, n) == []
    _playing_slot(mgr, fake, 3)
    assert definitions._h_hqplayer_next() == "The queue ends here: there is no track after this one."
    assert _sent(fake, n) == []
    _playing_slot(mgr, fake, 2)
    assert definitions._h_hqplayer_next() == "Skipped to next track."
    assert "Next" in _sent(fake, n)


def test_the_status_says_where_the_queue_ends_and_radio_keeps_next(fake, output):
    """The status the page draws Next by carries the output's own judgement
    (PlayerBackend.beside, the one its step makes): `at_end` on the queue's
    last track, gone once a track is added after it; radio refills ahead,
    so it never says it."""
    mgr, b = output
    assert mgr.latest_status["at_end"] is False
    _playing_slot(mgr, fake, 3)
    assert mgr.latest_status["at_end"] is True
    assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1
    assert _read_on(fake, lambda: mgr.latest_status["at_end"] is False), mgr.latest_status
    _playing_slot(mgr, fake, 4)
    assert mgr.latest_status["at_end"] is True
    mgr.set_radio_mode(True)
    assert mgr.latest_status["at_end"] is False
    mgr.set_radio_mode(False)
    assert mgr.latest_status["at_end"] is True


def test_a_slot_hqplayer_refused_after_the_playing_one_is_no_next(fake, output, monkeypatch):
    """The only slot after the playing one is a file HQPlayer refused when it
    was added (a gap of this HQPlayer's): Next has nowhere to go — nothing
    is sent, and the status says the end."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    fake.refuse.add("A/05.flac")
    assert mgr.append([_item("E:/Music/A/04.flac", 4), _item("E:/Music/A/05.flac", 5)]) == 2
    assert len(fake.playlist) == 4 and b.gap(mgr.queue.item_at(5)) is not None
    _playing_slot(mgr, fake, 4)
    n = len(fake.commands)
    assert b.next() is None
    _polls(fake, 2)
    assert _sent(fake, n) == [] and mgr.latest_status["track_index"] == 4
    assert mgr.latest_status.get("at_end") is True


def test_next_right_after_hqplayers_own_advance_onto_the_last_track_sends_nothing(fake, output,
                                                                                   monkeypatch):
    """HQPlayer moved on to the queue's last track by its own advance, and
    no tick has named it yet: the status still says a track follows, and
    Next counted from the last tick sent HQPlayer's own Next onto no entry,
    refused. As its turn comes the word reads where HQPlayer stands: the
    queue's end — nothing sent, the end answered, from what the output
    found and not from the status the page saw (B-464)."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _playing_slot(mgr, fake, 2)
    assert mgr.latest_status["at_end"] is False
    go = _holding_ticks(monkeypatch)
    try:
        with fake._lock:
            fake.track, fake.position = 3, 0.0
            fake._took()
        assert b._last_entry == hb.Entry(2)
        n = len(fake.commands)
        assert player_router.next_track() == {"ok": True, "end": True}
        assert _sent(fake, n) == []
    finally:
        go.set()


def test_where_the_queue_ends_follows_an_edit_before_a_tick_names_the_slots_anew(fake, output,
                                                                                 monkeypatch):
    """Track 3 of four plays; a removal before it moves it to slot 2 and no
    tick has said so: the status's number (3) now names the last slot, but
    the queue's end is judged at the playing track where it sits — a track
    still follows. The last slot removed then, the end moves to it, said
    with no tick."""
    mgr, b = output
    assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1
    _playing_slot(mgr, fake, 3)
    assert mgr.latest_status["at_end"] is False
    go = _holding_ticks(monkeypatch)
    try:
        assert mgr.remove(1, "track-1")
        assert mgr.queue.item_at(2).track_id == "track-3"
        st = mgr.latest_status
        assert st["track_index"] == 3 and st["at_end"] is False, st
        assert mgr.remove(3, "track-4")
        assert mgr.latest_status["at_end"] is True, mgr.latest_status
    finally:
        go.set()


def test_where_the_queue_ends_after_radio_counts_from_the_track_radio_last_named(fake, output, monkeypatch):
    """Radio says no end, but the track each status names is kept all the
    same: radio switched off after an edit moved the slots, before a tick
    names them anew, the end is judged at the track that plays — never at
    one named before radio began."""
    mgr, b = output
    assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1
    _playing_slot(mgr, fake, 3)
    mgr.set_radio_mode(True)
    _playing_slot(mgr, fake, 4)
    assert mgr.latest_status["at_end"] is False
    go = _holding_ticks(monkeypatch)
    try:
        assert mgr.remove(1, "track-1")
        mgr.set_radio_mode(False)
        st = mgr.latest_status
        assert st["track_index"] == 4 and st["at_end"] is True, st
    finally:
        go.set()


class _GatedStream(StreamProvider):
    """A stream provider whose every fetch waits for `go` — the refetch of
    bytes the RAM budget dropped, held until the test lets it land — and
    answers `data` (the shape a refetch lands in)."""

    def __init__(self):
        from streaming.base import ProviderManifest
        self.manifest = ProviderManifest(id="stub", name="Stub", kind="direct_url", lossless=True)
        self.go = threading.Event()
        self.go.set()
        self.data = b"fLaC" + b"\x00" * 4092
        self.fetches = 0
        self.fails = None           # a fetch that ends with this error, no audio

    def fetch(self, query):
        from streaming.base import FetchedAudio, ProviderError
        self.fetches += 1
        self.go.wait(20)
        if self.fails:
            raise ProviderError(self.fails)
        return FetchedAudio(data=self.data, mime="audio/flac", lossless=True)


def _streams_on_hqplayer(fake, monkeypatch, *, dropped: int, lane: bool = False):
    """HQPlayer playing slot 1 of four — owned, then three streams fetched
    through the media proxy — with the bytes of slot `dropped` alone dropped
    by the RAM budget, every fetch's end told to the manager as the node's
    hooks tell it. Returns (manager, backend, provider, tokens by slot)."""
    from playback import manager as manager_mod
    from streaming.base import TrackQuery
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    proxy = streaming_service.get_proxy()
    prov = _GatedStream()
    toks = _mint_all(proxy, [(TrackQuery(artist="Artist", title=f"Stream {i}", album="Album",
                                            duration=300.0, track_id=f"stream-{i}"), [(prov, None)])
                                for i in (2, 3, 4)])
    for tok in toks:
        assert proxy.wait_ready(tok, timeout=5).audio is not None
    mgr = PlaybackManager()
    monkeypatch.setattr(proxy, "track_ready_hooks", [lambda e: mgr.stream_landed(e.token, e.reshaped)])
    monkeypatch.setattr(proxy, "track_failed_hooks", [lambda e: mgr.stream_failed(e.token)],
                        raising=False)
    if lane:
        # the fetch lane: the window's refetch of bytes the budget dropped
        # (without it a test says when the bytes come back)
        mgr.lane.attach(proxy)
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1)] + [
        QueueItem(track_id=f"stream-{i}", media_file_id=None, source={"kind": "proxy", "token": tok},
                  title=f"Stream {i}", artist="Artist", album="Album", duration_seconds=300.0,
                  preview=True, provider="stub") for i, tok in zip((2, 3, 4), toks)])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 41.0
    assert _wait(lambda: mgr._latest_status.get("state") == "playing")
    by_slot = dict(zip((2, 3, 4), toks))
    # Held until they are seen gone: the lane's next look fetches them back,
    # and any status tick has it look (B-567)
    prov.go.clear()
    proxy.enforce_budget({t for slot, t in by_slot.items() if slot != dropped}, [by_slot[dropped]], 0)
    assert [proxy._peek(t).audio is None for t in toks] == [slot == dropped for slot in (2, 3, 4)]
    prov.go.set()
    return mgr, b, prov, by_slot


def _starts(fake, n):
    return [(c, a.get("index")) for c, a in fake.commands[n:] if c in ("SelectTrack", "Play", "Next",
                                                                       "Previous", "Seek")]


def _selects_with_bytes(fake, monkeypatch, token):
    """Each SelectTrack HQPlayer is sent, with whether the stream `token`'s
    bytes were out of RAM as it came."""
    proxy, seen, real = streaming_service.get_proxy(), [], fake._dispatch

    def dispatch(cmd, attrs):
        if cmd == "SelectTrack":
            seen.append((attrs.get("index"), proxy._peek(token).audio is None))
        return real(cmd, attrs)
    monkeypatch.setattr(fake, "_dispatch", dispatch)
    return seen


def test_a_tap_on_a_stream_whose_bytes_were_dropped_waits_for_them_off_hqplayer(fake, monkeypatch):
    """A tap far ahead into a streamed album whose bytes the RAM budget
    dropped: HQPlayer would open the entry and wait out the refetch on its
    control thread (live: 32.8 s of silence, the next tap refused as busy).
    The start waits in the node — Now Playing "loading" the slot, nothing
    sent to HQPlayer — and goes once the bytes land."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    try:
        prov.go.clear()                                    # the refetch, held
        n = len(fake.commands)
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 3), mgr._latest_status
        assert _wait(lambda: prov.fetches == 4)             # its refetch asked for at once
        assert not [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Play", "Next")]
        assert b.select(3, "stream-3")                      # a second tap: the same wait, no 409
        prov.go.set()                                      # the bytes land
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 3)
        assert ("SelectTrack", {"index": "3"}) in fake.commands[n:]
    finally:
        prov.go.set()
        b.shutdown()


def test_a_refetch_in_another_shape_is_handed_to_hqplayer_again_before_it_gets_there(fake, monkeypatch):
    """HQPlayer holds each entry with the length its probe read when it was
    added; bytes that come back in another shape (another provider after a
    spent demo listen) are handed to it again — the entry
    replaced where it stands, behind the one it plays — as they land."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    try:
        prov.data = b"fLaC" + b"\x01" * 2000                 # the refetch's other shape
        uri = next(u for u in fake.playlist if toks[3] in u)
        n = len(fake.commands)
        streaming_service.get_proxy().demand(toks[3])   # the window ahead asks
        assert _wait(lambda: any(c == "PlaylistAdd" and a.get("uri") == uri
                                 for c, a in fake.commands[n:]))
        assert [c for c, a in fake.commands[n:] if c == "PlaylistRemove"][:1] == ["PlaylistRemove"]
        assert any(c == "PlaylistRemove" and a.get("index") == "3" for c, a in fake.commands[n:])
        assert _wait(lambda: fake.playlist.count(uri) == 1 and fake.playlist.index(uri) == 2)
        assert fake.track == 1 and fake.state == int(PlaybackState.PLAYING)   # what plays, untouched
    finally:
        b.shutdown()


def _stream_item(n):
    """A slot streamed through the media proxy, its bytes in hand; with the
    part of its URI that names it."""
    from streaming.base import TrackQuery
    proxy = streaming_service.get_proxy()
    tok = _mint_all(proxy, [(TrackQuery(artist="Artist", title=f"Stream {n}", album="Album",
                                        duration=300.0, track_id=f"stream-{n}"), [(_GatedStream(), None)])])[0]
    assert proxy.wait_ready(tok, timeout=5).audio is not None
    return QueueItem(track_id=f"stream-{n}", media_file_id=None, source={"kind": "proxy", "token": tok},
                     title=f"Stream {n}", artist="Artist", album="Album", duration_seconds=300.0,
                     preview=True, provider="stub"), tok


def _adds_since(fake, k):
    return [c for _, c in fake.arrivals[k:] if c == "PlaylistAdd"]


@pytest.mark.parametrize("kind", ["file", "stream"])
def test_an_add_hqplayer_answers_late_is_owed_and_never_sent_again(fake, output, monkeypatch, kind):
    """HQPlayer opens what an add names before it adds it — a stream it
    fetches, a file on a drive spinning up — holding that request alone and
    answering the rest. Given up on after its wait, the add was sent again
    by every reconverge — nine times in 45 s — and HQPlayer carried out
    each one (live). It is owed: its answer read on its own connection, the
    mirror lost to it (a playlist read without it is no edit made
    elsewhere), nothing sent again nor added behind it, and the queue handed
    on once HQPlayer answers."""
    mgr, b = output
    monkeypatch.setattr(b._link.client, "timeout", 0.4)          # the add's wait (5 s live)
    slow, part = ((_item("E:/Music/S/slow.flac", 9), "S/slow.flac") if kind == "file"
                  else _stream_item(9))
    after = _item("E:/Music/S/after.flac", 10)
    go = threading.Event()
    fake.probe_holds[part] = go
    k = len(fake.arrivals)
    assert mgr.append([slow, after]) == 2
    _polls(fake, 4)                                              # its wait long over, the poller asks on
    assert _adds_since(fake, k) == ["PlaylistAdd"]               # once, and nothing behind it
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)   # the adds after it, at ease
    named = "slow.flac" if kind == "file" else part[:6]           # a token shows its first characters
    assert b._mirror == "lost" and named in b._context()["owed"]["entry"]
    go.set()
    assert _wait(lambda: b._mirror == "step"), b._mirror
    assert [part in u for u in fake.playlist[3:]] == [True, False] and "S/after" in fake.playlist[4]
    assert _adds_since(fake, k) == ["PlaylistAdd"] * 2 and b._context()["owed"] is None


def test_an_owed_add_hqplayer_refuses_is_a_gap_never_sent_again(fake, output, monkeypatch):
    """An owed add's late answer is a refusal: the file is a gap of this
    output, as one refused in its batch is — never sent again."""
    mgr, b = output
    monkeypatch.setattr(b._link.client, "timeout", 0.4)
    slow = _item("E:/Music/S/slow.flac", 9)
    go = threading.Event()
    fake.probe_holds["S/slow"] = go
    fake.refuse.add("S/slow")
    k = len(fake.arrivals)
    assert mgr.append([slow]) == 1
    _polls(fake, 3)
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
    go.set()
    assert _wait(lambda: b._mirror == "step" and b.gap(slow) == hb.REFUSED_HERE), b._mirror
    _polls(fake, 2)
    assert _adds_since(fake, k) == ["PlaylistAdd"] and not any("S/slow" in u for u in fake.playlist)


def test_an_owed_add_whose_connection_ends_unanswered_is_read_again(fake, output, monkeypatch):
    """The connection of an owed add ends with no answer: one read of the
    playlist decides whether HQPlayer took it. Here it did not — a loss —
    and the add goes once more."""
    mgr, b = output
    monkeypatch.setattr(b._link.client, "timeout", 0.4)
    go = threading.Event()
    fake.probe_holds["S/slow"] = go
    fake.probe_drops.add("S/slow")
    k = len(fake.arrivals)
    assert mgr.append([_item("E:/Music/S/slow.flac", 9)]) == 1
    _polls(fake, 3)
    assert _adds_since(fake, k) == ["PlaylistAdd"]
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
    go.set()                                                     # its connection ends, nothing carried out
    assert _wait(lambda: b._mirror == "step"), b._mirror
    assert _adds_since(fake, k) == ["PlaylistAdd"] * 2
    assert sum("S/slow" in u for u in fake.playlist) == 1


def test_a_tap_while_an_add_is_owed_waits_for_its_answer_and_a_new_queue_is_refused(fake, output,
                                                                                    monkeypatch):
    """While an add is owed nothing changes HQPlayer's playlist: a new queue
    is refused at once, before its Stop (409); a tap — a play press on a
    playlist that is no mirror — waits for the answer in the node, then
    hands the queue over and starts its slot."""
    mgr, b = output
    monkeypatch.setattr(b._link.client, "timeout", 0.4)
    go = threading.Event()
    fake.probe_holds["S/slow"] = go
    assert mgr.append([_item("E:/Music/S/slow.flac", 9)]) == 1
    _polls(fake, 2)
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
    n = len(fake.commands)
    with pytest.raises(hl.NotAnswering):
        mgr.replace_queue([_item("E:/Music/B/01.flac", 21)], play=True)
    assert b.select(3, "track-3")
    fake.world.parked.add("hqp-press")                  # the tap, waiting for the answer
    _polls(fake, 2)
    assert not [c for c, _ in fake.commands[n:] if c in ("Stop", "PlaylistClear", "PlaylistAdd",
                                                          "SelectTrack", "Play")], fake.commands[n:]
    go.set()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake) and fake.track == 3
                 and b._mirror == "step"), (fake.state, fake.track, b._mirror)
    assert sum("S/slow" in u for u in fake.playlist) == 1


def test_an_attach_while_an_add_is_owed_hands_the_queue_over_once_it_is_answered(fake, output,
                                                                                monkeypatch):
    """Switched away and back while HQPlayer still owes an add: the new
    attachment's mirror is lost to it, nothing goes to HQPlayer's playlist
    until the answer, and then the queue does."""
    mgr, b = output
    monkeypatch.setattr(b._link.client, "timeout", 0.4)
    go = threading.Event()
    fake.probe_holds["S/slow"] = go
    assert mgr.append([_item("E:/Music/S/slow.flac", 9)]) == 1
    _polls(fake, 2)
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
    b.shutdown()
    n = len(fake.commands)
    b2 = _attach(mgr)
    try:
        _polls(fake, 2)
        assert b2._mirror == "lost"
        assert not [c for c, _ in fake.commands[n:] if c in ("Stop", "PlaylistClear", "PlaylistAdd",
                                                              "PlaylistRemove")]
        go.set()
        assert _wait(lambda: b2._mirror == "step"), b2._mirror
        assert sum("S/slow" in u for u in fake.playlist) == 1
    finally:
        b2.shutdown()


def test_a_switch_back_to_a_stopped_hqplayer_while_an_add_is_owed_keeps_its_spot(fake, output,
                                                                                monkeypatch):
    """Switched away and back, HQPlayer found stopped while it still owes an
    add: the switch's slot and second are the spot all the same, and the
    switch's play press starts there once the add is answered — not the
    queue's first track from 0:00."""
    mgr, b = output
    monkeypatch.setattr(b._link.client, "timeout", 0.4)
    go = threading.Event()
    fake.probe_holds["S/slow"] = go
    assert mgr.append([_item("E:/Music/S/slow.flac", 9)]) == 1
    _polls(fake, 2)
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
    b.shutdown()
    with fake._lock:
        fake.state, fake.position = int(PlaybackState.STOPPED), 0.0
    b2 = _attach(mgr)
    try:
        b2.resume_at(2, 30.0)
        assert b2._spot_at() == (2, 30)
        assert b2.play()
        go.set()
        # ...its Seek with it: SelectTrack starts a stopped HQPlayer, the
        # Seek follows
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake) and fake.track == 2
                     and ("Seek", {"position": "30"}) in fake.commands), (fake.state, fake.track)
    finally:
        b2.shutdown()


def test_a_reconverge_after_an_owed_add_that_hqplayer_does_not_answer_is_due_again(fake, output,
                                                                                 monkeypatch):
    """The reconverge an owed add's answer brings reads a playlist HQPlayer
    does not give: it is due again at the next answer, as after a silence —
    never left lost for good, the appends after it the queue's alone."""
    mgr, b = output
    go = _owed_add(fake, mgr, b, monkeypatch)
    fake.replies["PlaylistGet"] = _PLAYLIST_REFUSED
    n = len(fake.commands)
    go.set()
    assert _wait(lambda: any(c == "PlaylistGet" for c, _ in fake.commands[n:]))
    _polls(fake, 1)                     # a read given: the node comes to rest after it
    assert sum(c == "PlaylistGet" for c, _ in fake.commands[n:]) >= 2      # asked again at it
    del fake.replies["PlaylistGet"]
    assert _wait(lambda: b._mirror == "step"), b._mirror
    assert mgr.append([_item("E:/Music/S/later.flac", 10)]) == 1
    assert _wait(lambda: any("S/later" in u for u in fake.playlist))


_PLAYLIST_REFUSED = '<PlaylistGet result="Error">Busy</PlaylistGet>'


def _owed_add(fake, mgr, b, monkeypatch) -> threading.Event:
    """An append HQPlayer owes the answer to — the mirror lost to it — and
    the gate whose set() has HQPlayer answer it: the reconverge is due at
    the poller's next pass that hears HQPlayer."""
    monkeypatch.setattr(b._link.client, "timeout", 0.4)
    go = threading.Event()
    fake.probe_holds["S/slow"] = go
    assert mgr.append([_item("E:/Music/S/slow.flac", 9)]) == 1
    _polls(fake, 2)
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
    return go


def test_a_reconverge_hqplayer_refuses_its_playlist_asks_no_faster_than_the_poller_reads(fake, output,
                                                                                        monkeypatch):
    """HQPlayer answers Status and refuses its playlist while the reconverge
    an owed add's answer brought is due (B-186). Due again, it asks at the
    poller's reads alone — each second the poller hears HQPlayer, which its
    interval brings — and never at its own end, whose pass started it again
    with nothing between (1 378 PlaylistGet and 1 502 Status in a second);
    at the read after the refusal ends, HQPlayer gets the queue back."""
    mgr, b = output
    world = fake.world
    go = _owed_add(fake, mgr, b, monkeypatch)
    fake.replies["PlaylistGet"] = _PLAYLIST_REFUSED
    with world.stepping():
        n = len(fake.commands)
        go.set()
        # The held add is carried out by the fake's own thread, which no rest of
        # the world waits for: read before it, the passes below were counted a
        # read or two early, and the one the add's answer then landed in held
        # three Status
        assert _wait(lambda: any(c == "PlaylistAdd" for c, _ in fake.commands[n:]))
        world.reads(1)                  # the read it is due at, the add's answer behind it: refused
        assert b._mirror == "lost" and b._reconverge_due, (b._mirror, b._reconverge_due)
        for _ in range(5):
            n = len(fake.commands)
            world.reads(1)              # a second on the clock, one pass of the poller's
            asked = [c for c, _ in fake.commands[n:]]
            # The poller's Status and the reconverge's, its PlaylistGet — and
            # the poller's own look at the playlist, on the canary's ticks
            assert asked.count("Status") <= 2 and asked.count("PlaylistGet") in (1, 2), asked
        del fake.replies["PlaylistGet"]
        world.reads(1)
        assert b._mirror == "step", b._mirror


def test_a_reconverge_due_again_through_a_build_asks_at_the_builds_end(fake, output, monkeypatch):
    """The reconverge HQPlayer refused its playlist is due again, and a
    filter change sets off a build — HQPlayer answers nothing in it: nothing
    is asked into the build, and its end, the build watch's event, has the
    reconverge ask again with no read given by the interval (B-186)."""
    mgr, b = output
    world = fake.world
    go = _owed_add(fake, mgr, b, monkeypatch)
    fake.replies["PlaylistGet"] = _PLAYLIST_REFUSED
    with world.stepping():
        go.set()
        world.reads(1)                                  # refused at the read: due again
        assert b._mirror == "lost" and b._reconverge_due, (b._mirror, b._reconverge_due)
        fake.build("SetFilter", 1.0)                    # answered, then silent (6.2.4)
        assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
        assert _wait(lambda: b._link.build.silent() is not None)
        del fake.replies["PlaylistGet"]                 # over with the build
        assert _wait(lambda: b._mirror == "step", 10.0), b._mirror
    assert "PlaylistGet" not in fake.into_silence


def test_a_reconverge_whose_status_hqplayer_leaves_unanswered_is_due_again(fake, output, monkeypatch):
    """The mirror lost through a silence, the reconverge HQPlayer's next
    answer brings meets another: its own Status unanswered. Due again — the
    playlist is not asked into that silence, whose refusal (NotAnswering)
    ended the reconverge due no more, the mirror lost until a person's Play
    — and at the poller's next read that HQPlayer answers it gets the queue
    back (B-186)."""
    mgr, b = output
    world = fake.world
    with world.stepping():
        fake.service["Status"] = 1.0                    # answered in a second: the poller waits for it
        monkeypatch.setattr(b._link.client, "timeout", 0.5)     # ...the reconverge's Status, not so long
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        world.rest()
        assert b._mirror == "lost" and b._reconverge_due, (b._mirror, b._reconverge_due)
        del fake.service["Status"]
        monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
        world.reads(1)
        assert b._mirror == "step", b._mirror


def test_a_plays_repair_of_a_drift_hqplayer_refuses_its_playlist_is_kept_for_a_later_read(fake, output):
    """Paused on an entry of ours in a drifted playlist, Play resumes it and
    its repair reads a playlist HQPlayer refuses: a drift is due by no loss,
    so the repair is kept as asked (review round 2) — and at the read after
    the refusal ends HQPlayer holds the queue behind what it plays."""
    mgr, b = output                                  # playing slot 1 of 3
    mgr.queue.append([_item("E:/Music/A/04.flac", 4)])
    with fake._lock:
        fake.playlist = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                         "file:///E:/Music/X/10.flac", "file:///E:/Music/A/03.flac"]
        fake.track, fake.state, fake.position = 2, int(PlaybackState.PAUSED), 10.0
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused"
                    and mgr._latest_status.get("track_index") == 2)
    b._drifted("an edit made outside this node")
    world = fake.world
    with world.stepping():
        fake.replies["PlaylistGet"] = _PLAYLIST_REFUSED
        assert b.play()
        world.rest()
        assert b._mirror == "drift" and b._reconverge_press, (b._mirror, b._reconverge_press)
        del fake.replies["PlaylistGet"]
        world.reads(1)
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///E:/Music/A/03.flac", "file:///E:/Music/A/04.flac"], fake.playlist


def test_a_resume_while_an_add_is_owed_leaves_the_reconverge_to_its_answer(fake, output, monkeypatch):
    """Paused, an add HQPlayer owes the answer to (the mirror lost to it), an
    append after it the queue's alone: a Play that resumes the pause starts
    no reconverge while the add is owed — its edits would meet that add and
    leave it due no more (review round 1) — and once HQPlayer answers it,
    it gets the rest of the queue behind it."""
    mgr, b = output
    with fake._lock:
        fake.state = int(PlaybackState.PAUSED)
    _polls(fake, 1)
    go = _owed_add(fake, mgr, b, monkeypatch)
    assert mgr.append([_item("E:/Music/S/later.flac", 10)]) == 1
    assert (b._mirror, b._lost_by, b._link.owed is not None) == ("lost", "owed", True)
    started = []
    run = b._reconverge
    monkeypatch.setattr(b, "_reconverge", lambda press=False: (started.append(press), run(press)))
    assert b.play()
    _polls(fake, 1)
    assert started == [] and b._reconverge_press      # kept for the add's answer, nothing started
    go.set()
    assert _wait(lambda: any("S/later" in u for u in fake.playlist)), (b._mirror, fake.playlist)


def test_the_diagnostics_name_the_add_hqplayer_owes(fake, output, monkeypatch):
    """The HQPlayer screen's diagnostics read with HQPlayer the output: the
    add it owes, the entry and since when — and none once it is answered."""
    import routers.player as player_router
    mgr, b = output
    monkeypatch.setattr(player_router, "manager", mgr)
    assert player_router.hqplayer_diagnostics()["owed"] is None
    monkeypatch.setattr(b._link.client, "timeout", 0.4)
    go = threading.Event()
    fake.probe_holds["S/slow"] = go
    assert mgr.append([_item("E:/Music/S/slow.flac", 9)]) == 1
    assert _wait(lambda: b._link.owed is not None)
    owed = player_router.hqplayer_diagnostics()["owed"]
    assert "slow.flac" in owed["entry"] and owed["since"]
    go.set()
    assert _wait(lambda: player_router.hqplayer_diagnostics()["owed"] is None)


def test_a_tap_on_a_stream_whose_refetch_fails_goes_and_meets_its_error(fake, monkeypatch):
    """The refetch a tap waits for fails: the start goes and meets the
    error, which its attempt says — never "loading" for good, a Play
    swallowed and a second tap fetching nothing."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    try:
        prov.fails = "the provider has it no more"
        n = len(fake.commands)
        assert b.select(3, "stream-3")
        assert _wait(lambda: ("SelectTrack", "3") in _starts(fake, n)), _starts(fake, n)
        # ...and read playing there: until then a tap of the slot is that start
        # ("loading" is never said on this road: the wait for it passed at once)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 3), mgr._latest_status
        m = len(fake.commands)
        assert b.select(3, "stream-3")                      # again: at once, nothing waits
        assert _wait(lambda: ("SelectTrack", "3") in _starts(fake, m))
    finally:
        prov.go.set()
        b.shutdown()


def test_a_play_press_onto_a_stream_whose_bytes_are_away_waits_for_them(fake, monkeypatch):
    """Next on a playlist that is no mirror is a play press: its start onto
    a stream whose bytes are out of RAM waits for them in the node, as a
    tap's does — SelectTrack goes only with the bytes in."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=2)
    try:
        seen = _selects_with_bytes(fake, monkeypatch, toks[2])
        prov.go.clear()
        b._drifted("an edit in HQPlayer's own window")
        assert b.next()
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 2), mgr._latest_status
        assert seen == []
        prov.go.set()
        assert _wait(lambda: fake.track == 2 and fake.state == int(PlaybackState.PLAYING))
        assert seen and all(not away for _, away in seen), seen
    finally:
        prov.go.set()
        b.shutdown()


def test_a_tap_held_through_a_queue_edit_waits_for_its_streams_bytes(fake, monkeypatch):
    """A tap made while a queue edit hands HQPlayer its playlist goes once
    the edit is through — and onto a stream whose bytes are out of RAM,
    only once they are in."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    try:
        seen = _selects_with_bytes(fake, monkeypatch, toks[3])
        prov.go.clear()
        fake.service["PlaylistRemove"] = 2.0
        t = threading.Thread(target=mgr.remove, args=(4, "stream-4"), daemon=True)
        t.start()
        assert _wait(lambda: b._inflight is not None, 5)
        assert b.select(3, "stream-3")
        t.join(15)
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"), mgr._latest_status
        fake.service.pop("PlaylistRemove")
        prov.go.set()
        assert _wait(lambda: fake.track == 3 and fake.state == int(PlaybackState.PLAYING))
        assert seen and all(not away for _, away in seen), seen
    finally:
        fake.service.pop("PlaylistRemove", None)
        prov.go.set()
        b.shutdown()


def test_a_play_while_a_tap_waits_is_that_taps_on_any_playlist(fake, monkeypatch):
    """Play while a tap waits for its stream, on a playlist that is no
    mirror: the tap's own Play — never a play press of the queue's first
    track, the tap going after it."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    try:
        prov.go.clear()
        b._drifted("an edit in HQPlayer's own window")
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        n = len(fake.commands)
        assert b.play()
        _polls(fake, 2)
        assert _starts(fake, n) == [] and fake.track == 1
        prov.go.set()
        assert _wait(lambda: fake.track == 3 and fake.state == int(PlaybackState.PLAYING))
        assert ("SelectTrack", "1") not in _starts(fake, n)
    finally:
        prov.go.set()
        b.shutdown()


def test_a_waiting_start_whose_track_leaves_the_queue_leaves_play_its_own(fake, monkeypatch):
    """The track a start waits for leaves the queue: nothing waits any more,
    and Play is a Play again."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        assert mgr.remove(3, "stream-3")
        with fake._lock:
            fake.state = int(PlaybackState.STOPPED)
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped")
        n = len(fake.commands)
        assert b.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)), _starts(fake, n)
    finally:
        prov.go.set()
        b.shutdown()


def test_a_seek_while_a_tap_waits_moves_the_second_it_starts_at(fake, monkeypatch):
    """A Seek while a tap waits for its stream: the start goes at that
    second — what HQPlayer plays meanwhile is not sought. The slot is a
    stream: the second is the media proxy's word for the entry's opening,
    never a Seek, and the node reads the take from the track's top."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    proxy = streaming_service.get_proxy()
    # the stub's bytes are no audio: nothing to make of them for the second
    monkeypatch.setattr(proxy, "prepare_begin", lambda token, second: float(second))
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        n = len(fake.commands)
        assert b.seek(120)
        _polls(fake, 1)
        assert fake.track == 1 and fake.position < 120 and _starts(fake, n) == []
        assert _wait(lambda: mgr._latest_status.get("position") == 120.0), mgr._latest_status
        prov.go.set()
        assert _wait(lambda: fake.track == 3 and proxy._begin.get(toks[3]) == 120.0), (fake.track, proxy._begin)
        assert not [c for c, _ in fake.commands[n:] if c == "Seek"]
        # HQPlayer opens the entry it was handed: the proxy serves it from that
        # second (the fake reads no URL). Before this test met a read of the
        # take, it passed on the start's own word alone — the take, read with
        # no opening, is the track's from its top (_Begun.served)
        with proxy._lock:                               # MediaProxy.open_stream's own first steps
            second = proxy._begin.pop(toks[3], 0.0)
        proxy._count(toks[3], second)
        _polls(fake, 1)                                 # a read of the take itself, not the start's word
        assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 3
                        and mgr._latest_status.get("position", 0) >= 120), mgr._latest_status
    finally:
        prov.go.set()
        b.shutdown()


def test_bytes_that_land_as_a_start_parks_start_it(fake, monkeypatch):
    """The refetch lands between the look at the bytes and the park: the
    start goes at once — never "loading" for good with the bytes in RAM."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    proxy = streaming_service.get_proxy()
    real, raced = proxy.bytes_away, []

    def stale(token):
        away = real(token)
        if token == toks[3] and not raced:
            raced.append(True)
            proxy.demand(token)                # the window's refetch lands right after it
            assert _wait(lambda: not real(token), 10)
        return away
    try:
        monkeypatch.setattr(proxy, "bytes_away", stale)
        n = len(fake.commands)
        assert b.select(3, "stream-3")
        assert _wait(lambda: ("SelectTrack", "3") in _starts(fake, n)), _starts(fake, n)
    finally:
        b.shutdown()


def test_a_waiting_start_whose_bytes_land_during_a_build_goes_after_it(fake, monkeypatch):
    """The bytes a tap waits for land while HQPlayer builds: the start waits
    the build out, then goes — never lost on its thread."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    raised = []
    monkeypatch.setattr(threading, "excepthook", lambda args: raised.append(args.exc_value))
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        ended = b._link.build.begin("SetFilter", {})
        n = len(fake.commands)
        prov.go.set()
        # The bytes have landed — what is proved is that they wait for the
        # build, not that the build came before them
        assert _wait(lambda: streaming_service.get_proxy()._peek(toks[3]).audio is not None, 5.0)
        playback_clocks.passes(1.0)
        assert ("SelectTrack", "3") not in _starts(fake, n) and raised == []
        ended("answered")
        assert _wait(lambda: ("SelectTrack", "3") in _starts(fake, n)), _starts(fake, n)
    finally:
        prov.go.set()
        b.shutdown()


def test_a_refetch_in_another_shape_while_stopped_keeps_where_hqplayer_rested(fake, monkeypatch):
    """HQPlayer stopped on slot 2 when a stream lands in another shape: it
    takes the queue afresh resting there — Play starts slot 2, not the
    queue's first track."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=4)
    proxy = streaming_service.get_proxy()
    try:
        assert b.select(2, "stream-2")
        assert _wait(lambda: fake.track == 2 and fake.state == int(PlaybackState.PLAYING))
        assert b.stop()
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped"
                     and mgr._latest_status.get("track_index") == 2)
        proxy.enforce_budget({toks[2], toks[3]}, [toks[4]], 0)   # slot 4's bytes dropped again
        assert proxy._peek(toks[4]).audio is None
        prov.data = b"fLaC" + b"\x01" * 2000                 # the refetch's other shape
        n = len(fake.commands)
        proxy.demand(toks[4])
        assert _wait(lambda: any(c == "PlaylistAdd" and a.get("clear") == "1"
                                 for c, a in fake.commands[n:]))
        assert _wait(lambda: len(fake.playlist) == 4)
        assert b.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
        assert fake.track == 2
    finally:
        b.shutdown()


def test_a_refetch_in_another_shape_on_a_tail_mirror_is_handed_again(fake, monkeypatch):
    """On a tail mirror, as in step: an entry behind the one HQPlayer reads
    whose stream came back in another shape is handed to it again."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=4)
    proxy = streaming_service.get_proxy()
    try:
        b._move_mirror("tail")
        prov.data = b"fLaC" + b"\x01" * 2000
        uri = next(u for u in fake.playlist if toks[4] in u)
        n = len(fake.commands)
        proxy.demand(toks[4])
        assert _wait(lambda: any(c == "PlaylistAdd" and a.get("uri") == uri
                                 for c, a in fake.commands[n:]))
        assert _wait(lambda: fake.playlist.count(uri) == 1 and fake.playlist.index(uri) == 3)
        assert fake.track == 1 and fake.state == int(PlaybackState.PLAYING)
    finally:
        b.shutdown()


def test_the_window_keeps_the_bytes_of_a_start_under_way(fake, monkeypatch):
    """While a start goes to a slot far ahead the status still names the
    slot it leaves: the window keeps the start's bytes in RAM until HQPlayer
    reads them — the budget drops what lies farthest ahead first."""
    from streaming.base import TrackQuery
    proxy = streaming_service.get_proxy()
    prov = _GatedStream()
    toks = _mint_all(proxy, [(TrackQuery(artist="Artist", title=f"Stream {i}", album="Album",
                                            duration=300.0, track_id=f"stream-{i}"), [(prov, None)])
                                for i in range(1, 11)])
    for tok in toks:
        assert proxy.wait_ready(tok, timeout=5).audio is not None
    mgr = PlaybackManager()
    mgr.queue.replace([QueueItem(track_id=f"stream-{i}", media_file_id=None,
                                 source={"kind": "proxy", "token": tok}, title=f"Stream {i}",
                                 artist="Artist", album="Album", duration_seconds=300.0,
                                 preview=True, provider="stub")
                       for i, tok in enumerate(toks, 1)])
    monkeypatch.setattr(hb.settings, "streaming_preview_ram_mb", 0)
    mgr._maintain_preview_window(1, 10)
    assert proxy._peek(toks[9]).audio is not None and proxy._peek(toks[7]).audio is None


def test_previous_onto_a_stream_reshaped_behind_the_entry_read_takes_the_queue_afresh(fake,
                                                                                    monkeypatch):
    """In step, Previous onto a stream whose refetch lands in another shape
    behind the entry HQPlayer reads: no repair can replace that entry where
    it stands, so the start goes as a play press that hands HQPlayer the
    queue afresh — never SelectTrack onto the entry it holds in the old
    shape."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=4, lane=True)
    proxy = streaming_service.get_proxy()
    try:
        assert b.select(3, "stream-3")
        assert _wait(lambda: fake.track == 3 and fake.state == int(PlaybackState.PLAYING))
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3
                     and mgr._latest_status.get("state") == "playing")
        assert _wait(lambda: proxy._peek(toks[4]).audio is not None)       # the window's refetch
        prov.go.clear()
        prov.data = b"fLaC" + b"\x01" * 2000           # slot 2's refetch: another shape (another provider's)
        proxy.enforce_budget({toks[3], toks[4]}, [toks[2]], 0)            # slot 2's bytes dropped
        n = len(fake.commands)
        assert b.previous()
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 2), mgr._latest_status
        prov.go.set()
        assert _wait(lambda: fake.track == 2 and fake.state == int(PlaybackState.PLAYING))
        sent = [(c, a.get("clear") or a.get("index")) for c, a in fake.commands[n:]
                if c in ("PlaylistAdd", "SelectTrack")]
        assert sent.index(("PlaylistAdd", "1")) < sent.index(("SelectTrack", "2")), sent
    finally:
        prov.go.set()
        b.shutdown()


def test_a_newer_tap_that_waits_outlasts_an_older_one_whose_turn_comes_after_it(fake, monkeypatch):
    """Tap A waits its turn on the command lock; tap B, newer, waits for
    its stream; A's bytes are dropped meanwhile. A's turn comes: it is
    superseded and goes nowhere — B, the person's newest word, plays once
    its bytes are in."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=4)
    proxy = streaming_service.get_proxy()
    link = b._link
    held, release = threading.Event(), threading.Event()

    def hold():
        with link.command():                # a sequence in flight: A waits its turn behind it
            held.set()
            release.wait(20)
    outcome = []

    def tap_a_select():
        try:
            outcome.append(b.select(3, "stream-3"))
        except hl.Dropped as e:
            outcome.append(e)
    try:
        prov.go.clear()
        threading.Thread(target=hold, daemon=True).start()
        assert held.wait(5)
        tap_a = threading.Thread(target=tap_a_select, daemon=True)
        tap_a.start()
        assert _wait(lambda: link.word_waiting(), 5)
        proxy.enforce_budget({toks[2]}, [toks[3]], 0)                     # A's bytes dropped
        assert b.select(4, "stream-4")                                    # B waits for its stream
        release.set()
        tap_a.join(10)
        assert outcome and isinstance(outcome[0], hl.Dropped), outcome    # A's caller: it did not go
        prov.go.set()
        assert _wait(lambda: fake.track == 4 and fake.state == int(PlaybackState.PLAYING), 15), \
            (fake.track, b._parked)
    finally:
        release.set()
        prov.go.set()
        b.shutdown()


def test_a_play_while_a_queue_edit_runs_is_the_waiting_taps(fake, monkeypatch):
    """A tap waits for its stream; a removal runs; Play meanwhile: it is
    the tap's own Play, and the tap goes once its bytes are in."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        fake.service["PlaylistRemove"] = 2.0
        t = threading.Thread(target=mgr.remove, args=(4, "stream-4"), daemon=True)
        t.start()
        assert _wait(lambda: b._inflight is not None, 5)
        assert b.play()
        t.join(15)
        fake.service.pop("PlaylistRemove")
        prov.go.set()
        assert _wait(lambda: fake.track == 3 and fake.state == int(PlaybackState.PLAYING), 15)
    finally:
        fake.service.pop("PlaylistRemove", None)
        prov.go.set()
        b.shutdown()


def test_a_stop_while_a_held_tap_waits_leaves_play_its_track(fake, monkeypatch):
    """A tap held through a new queue waits for its stream once the queue
    stands; Stop ends the wait, and Play then starts that track — not
    HQPlayer's first entry."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=4)
    try:
        prov.go.clear()
        items = list(mgr.queue.snapshot())             # a new queue: the same tracks again
        fake.service["PlaylistAdd"] = 0.6
        t = threading.Thread(target=mgr.replace_queue, args=(items,), kwargs={"play": True},
                             daemon=True)
        t.start()
        assert _wait(lambda: b._inflight is not None, 5)
        assert b.select(4, "stream-4")                 # held: slot 4, its bytes away
        t.join(20)
        fake.service.pop("PlaylistAdd")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 4), mgr._latest_status
        assert b.stop()
        prov.go.set()
        assert b.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake) and fake.track == 4, 15), \
            (fake.state, fake.track)
    finally:
        fake.service.pop("PlaylistAdd", None)
        prov.go.set()
        b.shutdown()


def test_a_new_queue_started_over_budget_keeps_its_first_tracks_bytes_for_the_play(fake, output,
                                                                                   monkeypatch):
    """A new queue of streams started with Play while the RAM budget is
    full: the window is not worked out against the queue that is going,
    whose slots name none of the new tracks — their bytes are in RAM when
    HQPlayer's Play opens the first."""
    from streaming.base import TrackQuery
    mgr, b = output
    proxy = streaming_service.get_proxy()
    prov = _GatedStream()
    toks = _mint_all(proxy, [(TrackQuery(artist="New", title=f"New {i}", album="New album",
                                            duration=300.0, track_id=f"new-{i}"), [(prov, None)])
                                for i in (1, 2)])
    for tok in toks:
        assert proxy.wait_ready(tok, timeout=5).audio is not None
    items = [QueueItem(track_id=f"new-{i}", media_file_id=None, source={"kind": "proxy", "token": tok},
                       title=f"New {i}", artist="New", album="New album", duration_seconds=300.0,
                       preview=True, provider="stub") for i, tok in zip((1, 2), toks)]
    monkeypatch.setattr(hb.settings, "streaming_preview_ram_mb", 0)       # the budget full
    at_play, real = [], fake._dispatch

    def dispatch(cmd, attrs):
        if cmd == "Play":
            at_play.append(proxy._peek(toks[0]).audio is None)
        return real(cmd, attrs)
    monkeypatch.setattr(fake, "_dispatch", dispatch)
    prov.go.clear()
    fake.service["PlaylistAdd"] = 1.2       # a hand-over the poller's ticks fall inside
    try:
        added, _ = mgr.replace_queue(items, play=True)
        assert added == 2
        assert _wait(lambda: at_play, 10)
        assert at_play[0] is False
    finally:
        fake.service.pop("PlaylistAdd", None)
        prov.go.set()


def test_a_change_answered_before_its_build_answers_building_and_sends_nothing_into_it(fake, output):
    mgr, b = output
    buildings = _seen(mgr, "building")
    fake.build("SetFilter", 2.0)                     # answered, then silent (6.2.4)
    t0 = time.monotonic()
    out = hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    assert time.monotonic() - t0 < 1.5               # at once, not after the build
    assert out["building"] is not None and out["ok"] is None
    assert out["applied"] == {"filter": 57, "filter1x": 57} and out["pending"] == []
    assert ("SetFilter", {"value": "57", "value1x": "57"}) in fake.commands
    assert _wait(lambda: mgr._latest_status.get("building") is not None)    # the poller says it
    with pytest.raises(hl.Building):
        b.pause()                                    # refused, never sent into the silence
    assert _wait(lambda: "building" not in mgr._latest_status
                 and mgr._latest_status["state"] == "playing")
    # Nothing but Status asks reached it — what the change asks once it is
    # built (the held rate check's State) comes after its silence
    assert [c for c in fake.into_silence if c != "Status"] == []
    assert "Pause" not in [c for c, _ in fake.commands]
    assert "SelectTrack" not in [c for c, _ in fake.commands]    # it played on: no resume
    assert any(x and x["silent"] for x in buildings)


def test_a_change_silent_itself_resumes_the_spot_when_hqplayer_comes_back_stopped(fake, output):
    mgr, b = output
    fake.build("SetFilter", 2.0, answer="last", stops=True)     # 6.2.3 on Windows
    out = hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    assert out["building"] is not None
    assert out["applied"] == {} and out["pending"] == ["filter"]

    def started():
        return [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")]
    assert _wait(lambda: len(started()) >= 3)       # read once the resume sent its Play
    start = started()
    assert start[0] == ("SelectTrack", {"index": "1"})
    assert start[1][0] == "Seek" and int(start[1][1]["position"]) >= 42
    assert start[2] == ("Play", {})
    assert _wait(lambda: mgr._latest_status["state"] == "playing")
    assert _link().build.last_change["applied"] == {"filter": 57, "filter1x": 57}


def test_a_change_over_another_controllers_entry_resumes_nothing_of_ours(fake, output):
    """HQPlayer plays an entry that is not ours (slot 0 on the status) when a
    change stops it for good: nothing of the queue is started at that
    entry's second."""
    mgr, b = output
    with fake._lock:
        fake.playlist.append("file:///Elsewhere/theirs.flac")
        fake.track, fake.position = len(fake.playlist), 30.0
    assert _wait(lambda: mgr._latest_status.get("source") == "external")
    fake.build("SetFilter", 1.0, answer="last", stops=True)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    assert _wait(lambda: _link().build.last_change is not None, timeout=5)
    playback_clocks.passes(0.5)                                  # what a resume would send
    assert not [c for c, _ in fake.commands if c in ("SelectTrack", "Seek", "Play")]


def test_a_change_on_a_playlist_that_is_no_mirror_resumes_the_queues_track(fake, output):
    """The mirror lost, HQPlayer holding an entry of its own before ours: the
    resume after a change that stopped it is a play press — the queue taken
    afresh and its track started — never the queue's slot sent as
    HQPlayer's index."""
    mgr, b = output
    with fake._lock:
        fake.playlist.insert(0, "file:///Elsewhere/theirs.flac")
        fake.track, fake.position = 3, 60.0             # entry 3 = the queue's slot 2
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks", by="refusal")
    fake.build("SetFilter", 1.0, answer="last", stops=True)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
                 and fake.state == int(PlaybackState.PLAYING) and fake.track == 2, timeout=10)
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-2")


def test_a_filter_picked_on_a_screen_drawn_before_the_list_moved_is_the_one_built(fake, output, monkeypatch):
    """B-60: the screen draws its list, then HQPlayer's list moves — another
    mode, a build that inserted filters (6.2's aclean, 21 filters moved by
    three). The pick names the filter: the change reads the list right
    before its SetFilter and sends the index it lists the name at then —
    the filter the person picked, built once."""
    hqp_router = _screen(monkeypatch)
    fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M", "sinc-MGa"]
    drawn = {f["name"]: f["index"] for f in hqp_router.get_state()["filters"]}
    assert drawn["sinc-M"] == 2
    with fake._lock:
        fake.filter_names[1:1] = ["poly-sinc-aclean-gauss", "poly-sinc-aclean-ext2", "poly-sinc-aclean-xtr"]
    out = hqp_router.set_filter(hqp_router.FilterRequest(name="sinc-M", slot="both"))
    assert out["ok"] and out["applied"] == {"filter": 5, "filter1x": 5}
    assert [a for c, a in fake.commands if c == "SetFilter"] == [{"value": "5", "value1x": "5"}]


def test_a_filter_hqplayer_no_longer_lists_is_refused_in_words_and_nothing_is_sent(fake, output, monkeypatch):
    hqp_router = _screen(monkeypatch)
    fake.filter_names = ["poly-sinc-gauss-long", "sinc-M"]
    out = hqp_router.set_filter(hqp_router.FilterRequest(name="closed-form-16M", slot="both"))
    assert out["ok"] is False and out["failed"] == {"filter": "HQPlayer does not list closed-form-16M now"}
    out = hb.change_dsp({"filter": "closed-form-16M", "filter1x": "closed-form-16M", "shaper": "s2"})
    assert out["ok"] is False and out["failed"] == {"filter": "HQPlayer does not list closed-form-16M now"}
    assert out["applied"] == {"shaper": 2}           # the rest still goes
    assert "SetFilter" not in [c for c, _ in fake.commands]


def test_a_filter_named_with_a_mode_is_found_in_that_modes_list(fake, output, monkeypatch):
    """The mode goes first and decides the list: the filter's name is read
    in the list HQPlayer gives once the mode is set, not in the one before."""
    fake.filter_names = ["sinc-M", "poly-sinc-gauss-long"]
    real = fake._dispatch

    def dispatch(cmd, attrs):
        if cmd == "SetMode":
            with fake._lock:
                fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M"]   # SDM numbers it so
        return real(cmd, attrs)
    monkeypatch.setattr(fake, "_dispatch", dispatch)
    out = hb.change_dsp({"mode": 2, "filter": "sinc-M", "filter1x": "sinc-M"})
    assert out["ok"] and out["applied"] == {"mode": 2, "filter": 2, "filter1x": 2}
    assert [a for c, a in fake.commands if c == "SetFilter"] == [{"value": "2", "value1x": "2"}]


def test_one_pick_through_a_slow_build_is_one_build_and_the_screen_names_it_from_hqplayers_report(
        fake, output, monkeypatch):
    """B-60's trace (Desktop 6.3.1, 2026-11-08): HQPlayer reports the slots
    a SetFilter set at once, while State's `filter` — the one its engine
    runs — follows only once the engine has swapped. The pick goes once
    through its build; the screen's read after it names the slots, and the
    filter set is the one picked, never the one still running."""
    hqp_router = _screen(monkeypatch)
    fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M"]
    fake.swap_s = 2.0
    fake.build("SetFilter", 2.0)
    out = hqp_router.set_filter(hqp_router.FilterRequest(name="sinc-M", slot="both"))
    assert out["building"] is not None and out["applied"] == {"filter": 2, "filter1x": 2}
    assert hqp_router.get_state().get("building") is not None    # the screen keeps what it had
    assert _wait(lambda: _link().build.state is None)
    st = hqp_router.get_state()["state"]
    assert (st["filterNx"], st["filter1x"], st["filter"]) == (2, 2, 0)   # set; the engine not swapped yet
    assert [c for c, _ in fake.commands].count("SetFilter") == 1
    assert _wait(lambda: hqp_router.get_state()["state"]["filter"] == 2, timeout=6)


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node not installed")
def test_the_screen_names_the_filter_hqplayer_reports_set():
    """B-60, app-shell.js as written: the State read right after a pick
    (Desktop 6.3.1, the lab's trace) — `filter` still the one the engine
    ran, the slots the new one. The Filter row, the sheet's current row and
    the favourites' current chip name the slots, and nothing on the screen
    names a filter by State's `filter`."""
    import shutil
    import subprocess
    src = (BACKEND / "static" / "app-shell.js").read_text(encoding="utf-8")
    fn = re.search(r"\n  function hqpFilterSet\(st, filters\) \{\n.*?\n  \}\n", src, re.S).group(0)
    rows = [{"index": 45, "name": "poly-sinc-aclean-gauss"}, {"index": 46, "name": "poly-sinc-aclean-ext2"}]
    after_pick = {"filter": 45, "filter1x": 46, "filterNx": 46}
    script = fn + (f"const rows = {json.dumps(rows)};"
                   f"console.log(JSON.stringify([hqpFilterSet({json.dumps(after_pick)}, rows).name,"
                   f" hqpFilterSet({{filterNx: 7}}, rows)]));")
    out = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == ["poly-sinc-aclean-ext2", None]
    assert "const nx = hqpFilterSet(st, filters);" in src
    assert "(filter ? st.filterNx : st.shaper)" in src
    assert not re.search(r"\bst\.filter\b(?!Nx|1x)", src)


def test_a_pick_of_the_filter_both_slots_hold_sends_no_setfilter(fake, output, monkeypatch):
    """One pick, one build: the filter HQPlayer reports set in both slots,
    picked again (a second tap, a double tap queued behind the first, the
    assistant asked for what is set), is taken as it stands — HQPlayer would
    build the same filter again. A pick that differs in the 1x slot goes."""
    hqp_router = _screen(monkeypatch)
    fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M"]
    with fake._lock:
        fake.slots.update(nx=2, x1=2, running=2)
    out = hqp_router.set_filter(hqp_router.FilterRequest(name="sinc-M", slot="both"))
    assert out["ok"] and out["applied"] == {"filter": 2, "filter1x": 2}
    assert "SetFilter" not in [c for c, _ in fake.commands]
    with fake._lock:
        fake.slots.update(x1=0)
    hqp_router.set_filter(hqp_router.FilterRequest(name="sinc-M", slot="both"))
    assert [a for c, a in fake.commands if c == "SetFilter"] == [{"value": "2", "value1x": "2"}]


def test_hqplayer_5s_state_without_its_slots_never_holds_a_pick_back(fake, output, monkeypatch):
    """A State with no filterNx (HQPlayer 5): its `filter` may be the filter
    running, not the one set — a pick that matches it still goes."""
    fake.replies["GetFilters"] = '<GetFilters><FiltersItem index="3" name="sinc-M" value="3" arg="0"/></GetFilters>'
    fake.replies["State"] = '<State mode="1" filter="3" filter1x="3" shaper="0" volume="-3"/>'
    assert hb.change_dsp({"filter": "sinc-M", "filter1x": "sinc-M"})["ok"]
    assert [a for c, a in fake.commands if c == "SetFilter"] == [{"value": "3", "value1x": "3"}]


# -- HQPlayer's two filter slots (B-264, HQP-SLOTS-1) ------------------------------
# Every SetFilter here carries `value1x` for each 1x slot it sets, so what a
# `value` alone does — the fake's guess, never measured — decides nothing: the
# tests that read the slots back run under both guesses.

def _set_slot(hqp_router, name, slot=None):
    return hqp_router.set_filter(hqp_router.FilterRequest(name=name, slot=slot))


def _set_filters(fake):
    return [a for c, a in fake.commands if c == "SetFilter"]


@pytest.mark.parametrize("value_alone", ["both", "keeps"])
def test_a_pick_in_one_slot_sends_the_other_as_hqplayer_reports_it_at_the_pick(
        fake, output, monkeypatch, value_alone):
    """HQPlayer takes both filter slots in one SetFilter (`value` the Nx,
    `value1x` the 1x) and has no command for one: a pick in the 1x or the Nx
    row sends the other slot's filter with it, as HQPlayer reports it at the
    pick — one its own window changed since the screen was drawn stays."""
    hqp_router = _screen(monkeypatch)
    fake.value_alone = value_alone
    fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M"]
    out = _set_slot(hqp_router, "sinc-M", "1x")
    assert out["ok"] and (out["slot"], out["by"]) == ("1x", "asked")
    assert out["applied"] == {"filter": 0, "filter1x": 2}
    with fake._lock:
        fake.slots["nx"] = 1                        # HQPlayer's own window, meanwhile
    assert _set_slot(hqp_router, "poly-sinc-gauss-long", "1x")["ok"]
    assert _set_slot(hqp_router, "sinc-M", "nx")["slot"] == "nx"
    assert _set_slot(hqp_router, "poly-sinc-ext2", "both")["slot"] == "both"
    assert _set_filters(fake) == [{"value": "0", "value1x": "2"}, {"value": "1", "value1x": "0"},
                                  {"value": "2", "value1x": "0"}, {"value": "1", "value1x": "1"}]
    assert (fake.slots["nx"], fake.slots["x1"]) == (1, 1)
    st = hqp_router.get_state()["state"]
    assert (st["filterNx"], st["filter1x"], st["slots_reported"]) == (1, 1, True)


def test_the_other_slot_is_read_in_the_changes_own_sequence(fake, output, monkeypatch):
    """The other slot's filter is read where the change is sent — the DSP
    change's own command sequence (_DspChange._knob) —, never where the
    route chose the slot: a change in HQPlayer's own window while the change
    waits for its turn stays."""
    hqp_router = _screen(monkeypatch)
    fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M"]
    fake.sources["A/01.flac"] = (44100, False)
    before, out = len(fake.arrivals), []
    release = fake.hold("GetFilters")               # the change's list: its sequence under way
    picking = threading.Thread(target=lambda: out.append(_set_slot(hqp_router, "sinc-M")), daemon=True)
    picking.start()
    assert _wait(lambda: "GetFilters" in [c for _, c in fake.arrivals[before:]], timeout=5)
    with fake._lock:
        fake.slots["nx"] = 1                        # HQPlayer's own window, meanwhile
    release()
    picking.join(10)
    assert (out[0]["slot"], out[0]["by"]) == ("1x", "playing")
    assert _set_filters(fake) == [{"value": "1", "value1x": "2"}]


@pytest.mark.parametrize("value_alone", ["both", "keeps"])
def test_a_filter_with_no_slot_named_goes_to_the_slot_in_use(fake, output, monkeypatch, value_alone):
    """The owner's word (EVENING-FIX-1 §3.5): a favourite — and the assistant
    told no slot — goes to the slot in use, the one the screen marks
    (`in_use`): the one the source playing runs (1x under 50 kHz while HQPlayer
    has a 1x filter set, else Nx), paused or not; with nothing playing, the one
    of the file the queue rests on, the track Play would start ("next"); with
    nothing there ("nothing"), or a stream whose rate is not known until it
    plays ("unknown"), both. The player status carries the rate HQPlayer
    decodes (`src_rate`): the screen reads the slot again when it moves."""
    from hqp_rate_check import Sources
    from playback import hqp_load
    mgr, b = output
    hqp_router = _screen(monkeypatch)
    monkeypatch.setattr(hqp_router, "manager", mgr)
    # the screen's rate check reads this queue's files from the library
    monkeypatch.setattr(hqp_load, "sources", lambda openers: Sources({44100: len(openers)}, first=44100))
    fake.value_alone = value_alone
    fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M"]
    fake.sources["A/01.flac"] = (44100, False)
    in_use = lambda: hqp_router.get_state(dsp=True)["in_use"]               # noqa: E731
    assert in_use() == {"slot": "1x", "by": "playing"}
    assert _wait(lambda: mgr._latest_status.get("src_rate") == 44100)
    out = _set_slot(hqp_router, "sinc-M")
    assert (out["slot"], out["by"]) == ("1x", "playing") and _set_filters(fake)[-1] == {"value": "0", "value1x": "2"}
    fake.sources["A/01.flac"] = (96000, False)
    with fake._lock:
        fake.state = int(PlaybackState.PAUSED)
    assert in_use() == {"slot": "nx", "by": "playing"}
    out = _set_slot(hqp_router, "poly-sinc-ext2")
    assert (out["slot"], out["by"]) == ("nx", "playing") and _set_filters(fake)[-1] == {"value": "1", "value1x": "2"}
    # stopped: the file the queue rests on, its format from the library's row
    assert b.stop()
    monkeypatch.setattr(hqp_load, "file_source", lambda opener: (48000, 2) if "A/01" in opener["path"] else None)
    assert in_use() == {"slot": "1x", "by": "next"}
    out = _set_slot(hqp_router, "poly-sinc-gauss-long")
    assert (out["slot"], out["by"]) == ("1x", "next") and _set_filters(fake)[-1] == {"value": "1", "value1x": "0"}
    # no 1x filter set (another controller's doing): the Nx one runs every
    # source, and stays the only one set — no `value1x`, as HQPlayer's SDK
    # sends it; what HQPlayer makes of that is not this test's
    with fake._lock:
        fake.slots["x1"] = -1
    assert in_use() == {"slot": "nx", "by": "next"}
    out = _set_slot(hqp_router, "sinc-M")
    assert (out["slot"], out["by"]) == ("nx", "next") and _set_filters(fake)[-1] == {"value": "2"}
    # what the queue rests on says no rate (a stream, until it plays): both
    monkeypatch.setattr(hqp_load, "file_source", lambda opener: None)
    assert in_use() is None
    out = _set_slot(hqp_router, "poly-sinc-ext2")
    assert (out["slot"], out["by"]) == ("both", "unknown") and _set_filters(fake)[-1] == {"value": "1", "value1x": "1"}
    # an empty queue
    monkeypatch.setattr(hqp_router, "manager", types.SimpleNamespace(
        held=None, active=None, latest_status={}, queue=types.SimpleNamespace(item_at=lambda index: None)))
    assert in_use() is None
    out = _set_slot(hqp_router, "sinc-M")
    assert (out["slot"], out["by"]) == ("both", "nothing") and _set_filters(fake)[-1] == {"value": "2", "value1x": "2"}


def test_hqplayer_5s_one_filter_row_sets_both_and_no_slot_alone(fake, output, monkeypatch):
    """An HQPlayer that reports no slots (5: no `filterNx` in its State) has
    one filter row: a pick and a favourite set both, and the screen marks no
    slot; one slot alone is refused in words, nothing sent — the other's
    filter is not known to send with it."""
    hqp_router = _screen(monkeypatch)
    fake.replies["GetFilters"] = ('<GetFilters><FiltersItem index="3" name="sinc-M" value="3" arg="0"/>'
                                  '<FiltersItem index="4" name="sinc-L" value="4" arg="0"/></GetFilters>')
    fake.replies["State"] = '<State mode="1" filter="3" filter1x="3" shaper="0" volume="-3"/>'
    assert hqp_router.get_state(dsp=True)["in_use"] is None
    out = _set_slot(hqp_router, "sinc-L")
    assert out["ok"] and (out["slot"], out["by"]) == ("both", "unreported")
    assert _set_filters(fake) == [{"value": "4", "value1x": "4"}]
    out = _set_slot(hqp_router, "sinc-L", "1x")
    assert out["ok"] is False and out["failed"] == {
        "filter": "HQPlayer does not report its 1x and Nx filters apart, so one cannot be set alone"}
    assert len(_set_filters(fake)) == 1


def test_one_slot_keeps_the_others_index_as_hqplayer_reports_it(fake, output, monkeypatch):
    """The other slot goes back as State reports it — its index, whatever
    HQPlayer's list names now —, and a pick HQPlayer gives no list for is
    refused in its words, nothing sent; a filter /config is sent is refused
    there, never answered "ok" with nothing changed."""
    from pydantic import ValidationError
    hqp_router = _screen(monkeypatch)
    fake.filter_names = ["poly-sinc-gauss-long", "sinc-M"]
    with fake._lock:
        fake.slots.update(nx=7, x1=0)
    assert _set_slot(hqp_router, "sinc-M", "1x")["ok"]
    assert _set_filters(fake) == [{"value": "7", "value1x": "1"}]
    fake.replies["GetFilters"] = '<GetFilters result="Error">no output device</GetFilters>'
    out = _set_slot(hqp_router, "sinc-M", "nx")
    assert out["ok"] is False and out["failed"] == {"filter": "HQPlayer did not list its filters (no output device)"}
    assert len(_set_filters(fake)) == 1
    with pytest.raises(ValidationError):
        hqp_router.ConfigRequest(filter="sinc-M", filter1x="sinc-M")


def test_the_assistant_sets_the_slot_in_use_or_the_one_asked_and_says_which(fake, output, monkeypatch):
    """Both assistant surfaces set a filter as the screen's favourite does —
    the slot in use unless a slot is asked — through the screen's route, and
    say the slot in the screen's words; a slot that is not one of HQPlayer's
    changes nothing. One answer from both."""
    import importlib.util
    from tools import definitions
    mgr, b = output
    hqp_router = _screen(monkeypatch)
    monkeypatch.setattr(hqp_router, "manager", mgr)
    settings_router = _picker(monkeypatch, fake)
    spec = importlib.util.spec_from_file_location(
        "assistant_server_slots", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "_output_prefs", settings_router.get_output_prefs)
    monkeypatch.setattr(server, "_backend_get", lambda path, params=None: (
        hqp_router.get_state() if path == "/api/hqplayer/state" else {}))
    posted = []
    monkeypatch.setattr(server, "_backend_post", lambda path, body, timeout=30.0: posted.append(path) or (
        hqp_router.set_filter(hqp_router.FilterRequest(**body))))
    fake.filter_names = ["poly-sinc-gauss-long", "poly-sinc-ext2", "sinc-M"]
    fake.sources["A/01.flac"] = (44100, False)
    for say in (definitions._h_hqplayer_set_filter, server.hqplayer_set_filter):
        with fake._lock:
            fake.slots.update(nx=0, x1=0)
        assert say("sinc-M") == ("Filter set to: sinc-M\n"
                                 "In the 1x slot (44.1 and 48 kHz sources) — the one this track uses.")
        assert say("poly-sinc-ext2", slot="nx") == ("Filter set to: poly-sinc-ext2\n"
                                                    "In the Nx slot (88.2 kHz and above).")
        assert say("sinc-M", slot=" Both") == "Filter set to: sinc-M\nIn both slots, 1x and Nx."
        assert say("sinc-M", slot="2x") == ("Slot '2x' is not one of HQPlayer's: 1x, nx or both — "
                                            "nothing was changed.")
    assert posted == ["/api/hqplayer/filter"] * 3
    assert _set_filters(fake) == [{"value": "0", "value1x": "2"}, {"value": "1", "value1x": "2"},
                                  {"value": "2", "value1x": "2"}] * 2


def test_the_knobs_after_a_build_follow_it_in_order(fake, output):
    mgr, b = output
    fake.build("SetFilter", 1.5)
    out = hb.change_dsp({"shaper": "s2", "filter": "f57", "filter1x": "f57"})
    assert out["building"] is not None and out["pending"] == ["shaper"]
    assert _wait(lambda: _link().build.last_change is not None)
    sent = [c for c, _ in fake.commands if c in ("SetFilter", "SetShaping", "Status")]
    i = sent.index("SetFilter")
    assert sent[i + 1] == "Status" and "SetShaping" in sent[i + 2:]
    assert _link().build.last_change["applied"] == {"filter": 57, "filter1x": 57, "shaper": 2}
    assert _link().build.last_change["failed"] == {}


def test_a_knob_refused_outright_is_reported_in_hqplayers_words(fake, output):
    fake.replies["SetShaping"] = '<SetShaping result="Error">Modulator needs 512x rate</SetShaping>'
    out = hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s30"})
    assert out["building"] is None and out["ok"] is False
    assert out["applied"] == {"filter": 57, "filter1x": 57}
    assert out["failed"] == {"shaper": "Modulator needs 512x rate"}


def test_a_change_while_another_builds_is_refused(fake, output):
    from fastapi import HTTPException
    from routers import hqplayer as hqp_router
    fake.build("SetFilter", 2.0)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    with pytest.raises(HTTPException) as e:
        hqp_router.set_config(hqp_router.ConfigRequest(shaper="s2"))
    assert e.value.status_code == 409 and "building the filter" in e.value.detail
    with pytest.raises(HTTPException) as e:
        hqp_router.nudge_volume(hqp_router.VolumeRequest(delta=1))
    assert e.value.status_code == 409
    assert _wait(lambda: _link().build.state is None)


def test_a_dsp_change_while_the_output_is_lent_is_busy_not_unreachable(fake, output, monkeypatch):
    """The HQPlayer screen's change while the benchmark has the output: 409
    naming the job — never 503 "not reachable" — and nothing sent."""
    from fastapi import HTTPException
    from routers import hqplayer as hqp_router
    mgr, b = output
    _picker(monkeypatch, fake)
    monkeypatch.setattr(hqp_router, "manager", mgr)
    try:
        with mgr.hold("benchmark", "The HQPlayer benchmark is running"):
            n = len(fake.commands)
            with pytest.raises(HTTPException) as e:
                hqp_router.set_config(hqp_router.ConfigRequest(shaper="s2"))
            assert fake.commands[n:] == []
        assert e.value.status_code == 409 and "benchmark is running" in e.value.detail
    finally:
        if mgr.active is not None and mgr.active is not b:
            mgr.active.shutdown()


def _quick_polls(monkeypatch, threshold=2):
    """The status poller's misses come quickly: a 0.3 s read, and `threshold`
    of them say HQPlayer is away."""
    monkeypatch.setattr(hb, "QUESTION_WAIT_S", 0.3)
    monkeypatch.setattr(hb, "STATUS_FAILURE_THRESHOLD", threshold)
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)


def test_past_the_limit_a_silent_hqplayer_is_an_unfinished_build_and_a_gone_one_disconnected(
        fake, output, monkeypatch):
    mgr, b = output
    _quick_polls(monkeypatch)
    _limit(monkeypatch, 1.0)
    states = _seen(mgr, "state")
    buildings = _seen(mgr, "building")
    fake.build("SetFilter", 60.0)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    # Asked again and again past the limit, silent each time — misses past
    # the threshold that are the build's, never "disconnected"
    assert _wait(lambda: sum(1 for x in buildings if x and x.get("unfinished")) >= 3, timeout=15)
    assert "disconnected" not in states
    fake.close()                                     # gone: the port refuses
    assert _wait(lambda: "disconnected" in states, timeout=15)


def test_a_play_from_stopped_waits_out_a_silent_build_longer_than_five_seconds(fake, output):
    mgr, b = output
    b.stop()
    assert _wait(lambda: mgr._latest_status["state"] == "stopped")
    buildings = _seen(mgr, "building")
    fake.build("Play", 6.0, answer="last")           # Play answers when the start is built
    t0 = time.monotonic()
    assert b.play()                                  # five seconds are no error
    assert time.monotonic() - t0 >= 6.0
    assert any(x and x["command"] == "Play" for x in buildings)
    assert _wait(lambda: mgr._latest_status["state"] == "playing"
                 and "building" not in mgr._latest_status)


def test_a_stop_silent_longer_than_five_seconds_is_no_build(fake, output):
    mgr, b = output
    buildings = _seen(mgr, "building")
    fake.build("Stop", 6.0, answer="last")
    assert b.stop()
    assert not any(buildings) and _link().build.state is None


def test_an_embedded_box_answering_through_its_build_is_said_to_build_and_refuses_nothing(
        fake, listens, monkeypatch):
    fake.replies["GetInfo"] = ('<GetInfo name="HQPlayerEmbedded" product="Signalyst HQPlayer '
                               'Embedded" version="6" platform="Linux" engine="6.2.3"/>')
    mgr = _album(1)
    b = _attach(mgr)
    try:
        fake.replies["Status"] = ('<Status state="2" track="1" position="0" length="300" '
                                  'volume="-3" process_speed="0" input_fill="0" output_fill="0" '
                                  'tracks_total="1"/>')
        assert _wait(lambda: (mgr._latest_status.get("building") or {}).get("silent") is False)
        assert b.pause()                             # it answers: nothing to refuse
        del fake.replies["Status"]
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.PLAYING), 1
        assert _wait(lambda: "building" not in mgr._latest_status)
    finally:
        b.shutdown()


def test_a_reorder_while_paused_leaves_hqplayer_stopped_at_its_spot(fake, listens):
    from playback.base import ReorderPlan
    mgr = _album(3)
    b = _mirrored(mgr)
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PAUSED), 2, 150.0
    fake.commands.clear()
    items = mgr.queue.snapshot()
    plan = ReorderPlan(seamless=False, status_idx=2, new_status_idx=1, old_before=[items[0]],
                       new_before=[], old_after=[items[2]], new_after=[items[0], items[2]],
                       order=[items[1], items[0], items[2]], position=150, resume=False)
    b.queue_reorder(plan)
    mgr.queue.reorder(plan.order)      # the manager's commit
    assert fake.state == int(PlaybackState.STOPPED)
    assert not [c for c, _ in fake.commands if c in ("SelectTrack", "Seek", "Play")]   # no sound
    stopped = TrackStatus(state=PlaybackState.STOPPED, track_index=0, track_id="",
                          position=0.0, length=0.0, volume=-3.0)
    assert _said_spot(b._status_of(stopped, (0, None, False))) == {"index": 1, "position": 150}
    fake.commands.clear()
    assert b.play()
    assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")] == [
        ("SelectTrack", {"index": "1"}), ("Seek", {"position": "150"}), ("Play", {})]


def test_a_start_a_pause_dropped_leaves_its_spot_for_the_play_press(fake, output):
    """The start a rebuild left, dropped by a Pause before it went,
    leaves the slot and second it was for as the spot — the next Play
    resumes them, never HQPlayer's first entry from 0 s."""
    from playback.base import ReorderPlan
    mgr, b = output
    with fake._lock:
        fake.track, fake.position = 2, 120.0
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    items = mgr.queue.snapshot()
    plan = ReorderPlan(seamless=False, status_idx=2, new_status_idx=1, old_before=[items[0]],
                       new_before=[], old_after=[items[2]], new_after=[items[0], items[2]],
                       order=[items[1], items[0], items[2]], position=120, resume=True)
    b.queue_reorder(plan)
    mgr.queue.reorder(plan.order)      # the manager's commit
    b.pause()                                       # before the start the rebuild left goes
    n = len(fake.commands)
    b.queue_start()
    assert "SelectTrack" not in [c for c, _ in fake.commands[n:]]
    assert b._spot_at() == (1, 120)
    fake.commands.clear()
    assert b.play()
    assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")] == [
        ("SelectTrack", {"index": "1"}), ("Seek", {"position": "120"}), ("Play", {})]


def test_a_start_a_newer_intent_dropped_is_interrupted_never_unreachable(fake, output):
    """A step the link did not send — a Pause came first — closes its attempt
    as superseded: interrupted, never "HQPlayer did not answer", and a run of
    them is no HQPlayer failing."""
    from playback.base import ReorderPlan
    mgr, b = output
    for _ in range(3):
        items = mgr.queue.snapshot()
        plan = ReorderPlan(seamless=False, status_idx=1, new_status_idx=2,
                           old_before=[], new_before=[items[1]], old_after=items[1:],
                           new_after=[items[2]], order=[items[1], items[0], items[2]],
                           position=10, resume=True)
        b.queue_reorder(plan)
        att = b._attempt
        mgr.queue.reorder(plan.order)
        b.pause()
        b.queue_start()
        assert _wait(lambda: att.verdict is not None, timeout=5)
        assert att.verdict["code"] == "interrupted", att.verdict
    assert diag.failing_run() is None


def test_the_assistant_changes_the_filter_by_the_screens_path_and_says_it_builds(
        fake, output, monkeypatch):
    from routers import settings as settings_router
    from tools import definitions
    monkeypatch.setattr(settings_router, "_read",
                        lambda key: "hqplayer" if key == "output.type" else None)
    fake.replies["GetFilters"] = ('<GetFilters><FiltersItem index="57" name="sinc-MGa" value="20" '
                                  'arg="0" description="4/5 transients, timbre, space ⥮ 2^x up"/>'
                                  '</GetFilters>')
    fake.build("SetFilter", 1.5)
    text = definitions._h_hqplayer_set_filter("sinc-MGa")
    assert text.startswith("HQPlayer took the filter sinc-MGa and is building it")
    assert ("SetFilter", {"value": "57", "value1x": "57"}) in fake.commands     # both slots
    assert definitions._h_hqplayer_set_filter("sinc-MGa").startswith(
        "Error setting filter: HQPlayer is building the filter")
    assert _wait(lambda: _link().build.state is None)


def test_localhost_is_dialled_as_the_ipv4_loopback():
    from hqplayer_client import connect_address
    assert connect_address("localhost") == "127.0.0.1"
    assert connect_address(" LocalHost ") == "127.0.0.1"
    assert connect_address("192.0.2.7") == "192.0.2.7"
    assert connect_address("host.docker.internal") == "host.docker.internal"


def test_an_output_switch_during_a_build_is_at_once_and_stops_hqplayer_once_it_is_done(
        fake, output, monkeypatch, wall_step):
    from routers import settings as settings_router
    mgr, b = output
    monkeypatch.setattr(settings_router, "_read", lambda key: {"output.type": "browser"}.get(key))
    fake.build("SetFilter", 3.0)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    began = len(fake.arrivals)                       # the change answers as the build begins
    wall_step()
    t0 = time.monotonic()
    mgr.activate(None)                               # the switch away, as the picker makes it
    assert time.monotonic() - t0 < 1.5
    assert fake.state == int(PlaybackState.PLAYING)  # nothing sent into the build
    assert _wait(lambda: fake.state == int(PlaybackState.STOPPED), timeout=10), \
        "HQPlayer played on, undriven, beside the new output"
    assert fake.sent_into_silence() == []
    assert [c for _, c in fake.arrivals[began:] if c != "Status"] == ["Stop"]


def _long_facts(monkeypatch, usual_s=0.4, **kw):
    """This host's build times as the Benchmark would give them (the SQL is
    tests/test_hqp_load's): the usual build `usual_s`; what was asked kept."""
    from playback import hqp_load
    asked = []

    def facts(endpoint_id, **setting):
        asked.append(setting)
        return {"usual_s": usual_s, "across": {"start_s": None, "built_s": 300.0, "slow": 2,
                                               "ended": False}, "own": None, **kw}
    monkeypatch.setattr(hqp_load, "build_facts", facts)
    return asked


def test_a_silent_build_past_the_hosts_usual_one_turns_long_once_and_ends_with_its_answer(
        fake, output, monkeypatch):
    """BENCH-GUARD-1 (B-153 (3)): a silent build past this host's usual one —
    an event of the poller's wait on the build watch, at the moment it turns
    long, never a page timer — is said with what this host's Benchmark
    measured; the build's end — HQPlayer answering — ends it. A change's
    build names no setting: its source and rate are not known yet."""
    mgr, b = output
    asked = _long_facts(monkeypatch)
    seen = _seen(mgr, "building")
    fake.build("SetFilter", 1.5)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    assert _wait(lambda: any(x and x.get("long") for x in seen), 5)
    first = next(i for i, x in enumerate(seen) if x and x.get("long"))
    assert seen[first]["long"]["usual_s"] == 0.4 and seen[first]["long"]["cross"] is None
    assert any(x and not x.get("long") for x in seen[:first])       # the short word came first
    assert asked == [{}]                                             # read once a build
    assert _wait(lambda: seen and seen[-1] is None, 10)


def test_a_build_that_ends_within_the_usual_one_is_never_long(fake, output, monkeypatch):
    mgr, b = output
    _long_facts(monkeypatch, usual_s=5.0)
    seen = _seen(mgr, "building")
    fake.build("SetFilter", 1.0)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    assert _wait(lambda: seen and seen[-1] is None, 10)
    assert not any(x and x.get("long") for x in seen)


def test_a_starts_long_build_names_its_setting_and_whether_it_crosses_families(fake, output, monkeypatch):
    """A start's build: the held rate check names the setting and the
    source — the filter that runs for it — and whether the output rate is
    of another family than the source's."""
    mgr, b = output
    asked = _long_facts(monkeypatch)
    # The backend's clock, which the fixture's reads may move — here it is moved
    # for sure: the real one is then a second behind it, and a build timed by the
    # real one would be long before it is asked
    clock = fake.world.clock
    clock.jump(1.0)
    b._rate_check = types.SimpleNamespace(rate=768000, first=44100,
                                          key=("pcm", 768000, "one-x", "n-x", None, None))
    b._rate_gen, b._rate_slot = b._queue.generation, 1
    _, at, facts = b._long_build({"since": clock.monotonic() - 0.1, "command": "Play", "silent": True})
    assert asked == [{"rate_out": 768000, "src_rate": 44100, "filter": "one-x", "shaper": None}]
    assert (facts["cross"], facts["source"], facts["rate"]) == (True, 44100, 768000)
    assert 0.2 <= at - clock.monotonic() <= 0.4
    b._rate_check = types.SimpleNamespace(rate=705600, first=96000,
                                          key=("sdm", 705600, "one-x", "n-x", "ASDM7", None))
    _, _, facts = b._long_build({"since": clock.monotonic(), "command": "Play", "silent": True})
    assert asked[-1]["filter"] == "n-x" and asked[-1]["shaper"] == "ASDM7" and facts["cross"] is True
    _, _, facts = b._long_build({"since": clock.monotonic(), "command": "SetFilter", "silent": True})
    assert asked[-1] == {} and facts["cross"] is None
    # Review round 1 M3: a check judged for another queue, or a start to a
    # slot it was not judged for, names no setting
    _, _, facts = b._long_build({"since": clock.monotonic(), "command": "SelectTrack", "silent": True})
    assert asked[-1] == {} and facts["cross"] is None            # no start slot known: not the check's
    b._rate_gen = b._queue.generation - 1
    _, _, facts = b._long_build({"since": clock.monotonic(), "command": "Play", "silent": True})
    assert asked[-1] == {} and facts["cross"] is None


def test_a_long_builds_word_stays_with_it_past_the_build_limit(fake, output, monkeypatch):
    """Review round 1 M4: once long, every word of that build says it — the
    one a silence past the build limit says again included — never another
    build's."""
    mgr, b = output
    seen = _seen(mgr, "building")
    b._long_said = (100.0, {"usual_s": 20.0, "measured": False})
    b._emit_building({"since": 100.0, "command": "Play", "silent": True, "unfinished": True})
    b._emit_building({"since": 200.0, "command": "Play", "silent": True})
    assert seen[-2]["long"] == {"usual_s": 20.0, "measured": False} and "long" not in seen[-1]


def test_hqplayer_gone_in_a_long_build_is_said_once(fake, output, monkeypatch):
    """BENCH-GUARD-1 Q9: HQPlayer went away in a build past the usual one —
    the kernel ended it, or a person restarted it: said once, with the
    next status; nothing is ledgered."""
    mgr, b = output
    _long_facts(monkeypatch)
    lost = _seen(mgr, "build_lost")
    building = _seen(mgr, "building")
    fake.build("SetFilter", 30.0)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    assert _wait(lambda: any(x and x.get("long") for x in building), 5)
    fake.restart()
    assert _wait(lambda: any(lost), 10)
    said = [x for x in lost if x]
    assert len(said) == 1 and said[0]["usual_s"] == 0.4 and said[0]["since"]


def test_hqplayer_picked_again_before_its_build_ends_plays_on_unstopped(fake, output, monkeypatch,
                                                                       wall_step):
    from routers import settings as settings_router
    mgr, b = output
    monkeypatch.setattr(settings_router, "_read", lambda key: {"output.type": "hqplayer"}.get(key))
    fake.build("SetFilter", 3.0)
    came = len(fake.arrivals)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    wall_step()
    mgr.activate(None)
    mgr.activate("hqplayer")                         # back before the build ends
    live = mgr.active
    try:
        assert live is not b
        assert _link().build.silent() is not None         # still watched
        assert _wait(lambda: _link().build.state is None)
        n = len(fake.commands)
        assert _read_on(fake, lambda: _statuses_after(fake, n))
        assert "Stop" not in [c for _, c in fake.arrivals[came:]]
        assert fake.state == int(PlaybackState.PLAYING) and len(fake.playlist) == 3
        assert fake.sent_into_silence() == []
    finally:
        live.shutdown()


def test_a_session_queued_while_hqplayer_builds_is_refused_as_busy(fake, output, monkeypatch, wall_step):
    from fastapi import HTTPException
    from routers import player as player_router
    mgr, b = output
    monkeypatch.setattr(player_router, "manager", mgr)
    monkeypatch.setattr(player_router, "_session_segments",
                        lambda session_id: ([("owned", [{"id": 9}])], 0, [(0, "t-9")]))
    monkeypatch.setattr(queue_mod, "items_for_owned_rows",
                        lambda rows: [_item("E:/Music/B/09.flac", 9)])
    fake.build("SetFilter", 2.0)
    came = len(fake.arrivals)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    wall_step()
    with pytest.raises(HTTPException) as e:
        player_router.queue_session(player_router.QueueSessionRequest(session_id="s"))
    assert e.value.status_code == 409 and "building the filter" in e.value.detail
    assert len(mgr.queue) == 3                       # the queue as it was
    assert _wait(lambda: _link().build.state is None)
    assert "PlaylistAdd" not in [c for _, c in fake.arrivals[came:]]


def test_the_convolver_goes_by_the_dsp_path_and_never_into_a_builds_silence(
        fake, output, monkeypatch, wall_step):
    from fastapi import HTTPException
    from routers import hqplayer as hqp_router
    from routers import settings as settings_router
    from tools import definitions
    monkeypatch.setattr(settings_router, "_read",
                        lambda key: "hqplayer" if key == "output.type" else None)
    assert definitions._h_hqplayer_set_convolution(True) == "Convolution enabled."
    sent = [c for c, _ in fake.commands]
    i = sent.index("SetConvolution")
    assert fake.commands[i] == ("SetConvolution", {"value": "1"}) and sent[i + 1] == "Status"
    fake.build("SetFilter", 2.0)
    came = len(fake.arrivals)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    wall_step()
    assert definitions._h_hqplayer_set_convolution(False).startswith(
        "Error: HQPlayer is building the filter")
    with pytest.raises(HTTPException) as e:
        hqp_router.set_config(hqp_router.ConfigRequest(convolution=False))
    assert e.value.status_code == 409
    assert _wait(lambda: _link().build.state is None)
    assert "SetConvolution" not in [c for _, c in fake.arrivals[came:]]


# -- background work meets a build (hqp_link.through); the spot; the takeover -------------
#
# People are refused while HQPlayer builds (409); work behind them — a filler,
# a re-bind HQPlayer follows, the Stop an output switch owes — waits for the
# build's end and goes on once it is done, or gives up with why.

def _routes_on(monkeypatch, mgr):
    from routers import player as player_router
    monkeypatch.setattr(player_router, "manager", mgr)
    return player_router


def test_a_radio_start_while_hqplayer_builds_is_busy_and_splits_no_history(fake, output, monkeypatch):
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    monkeypatch.setattr(player_router, "_db_query_one", lambda sql, params: {"artist": "Artist"})
    # owned only (no streaming here): the first batch is built before the clear
    monkeypatch.setattr(player_router, "_radio_build_batch",
                        lambda seed, played, prev: ([object()], set()))
    rotated = []
    monkeypatch.setattr(player_router.sessions, "rotate_session",
                        lambda *a, **k: rotated.append(k))
    fake.build("SetFilter", 2.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    with pytest.raises(HTTPException) as e:
        player_router.radio_start(player_router.RadioStartRequest(
            track_uuid="0b8f1a2e-1d2c-5e3f-9a4b-5c6d7e8f9a0b"))
    assert e.value.status_code == 409 and "building the filter" in e.value.detail
    assert rotated == [] and not mgr.radio_mode and len(mgr.queue) == 3
    assert _wait(lambda: _link().build.state is None)


def test_a_rebind_during_a_build_is_followed_once_hqplayer_answers(fake, output):
    mgr, b = output                                  # playing slot 1 of 3
    fake.build("SetFilter", 2.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    _move(mgr, 3, "E:/Music/B/03.flac", 30)
    t0 = time.monotonic()
    b.queue_changed("rebind")                        # as rebind_files does, under the queue lock
    assert time.monotonic() - t0 < 1.0               # never waited there
    assert _wait(lambda: fake.playlist[2:] == ["file:///E:/Music/B/03.flac"]), \
        "HQPlayer's playlist never followed the re-bind"
    assert b.healthy() and fake.state == int(PlaybackState.PLAYING)
    assert fake.sent_into_silence() == []


def test_a_restart_during_a_build_is_hqplayer_back_with_its_mirror_lost(fake, output, monkeypatch,
                                                                       caplog):
    """A restart mid-build is HQPlayer gone and back, never an unfinished
    build: its playlist read on its first answer differs, the mirror is lost
    — and, stopped, it takes the queue afresh."""
    mgr, b = output
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    buildings = _seen(mgr, "building")
    fake.build("SetFilter", 60.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    fake.restart()                                   # the held answer's connection breaks
    # ...and said: the loss is counted first, its line logged after
    assert _wait(lambda: b.mirror_losses >= 1 and "came back with a different playlist" in caplog.text,
                 timeout=12.0), "the restart never lost the mirror"
    assert _link().build.state is None
    assert not any(x and x.get("unfinished") for x in buildings)
    assert _wait(lambda: len(fake.playlist) == 3 and b.healthy(), timeout=10)


def test_hqplayer_gone_during_a_build_is_disconnected_not_an_unfinished_build(fake, output,
                                                                             monkeypatch):
    mgr, b = output
    _quick_polls(monkeypatch)
    states, buildings = _seen(mgr, "state"), _seen(mgr, "building")
    fake.build("SetFilter", 60.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    fake.close()
    assert _wait(lambda: "disconnected" in states, timeout=15)
    assert not any(x and x.get("unfinished") for x in buildings)
    assert _link().build.state is None


def _paused_on_2_at_150(fake, mgr):
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PAUSED), 2, 150.0
    assert _wait(lambda: mgr._latest_status.get("state") == "paused"
                 and mgr._latest_status.get("track_index") == 2)


def test_a_reorder_while_paused_keeps_its_slot_for_the_next_reorder_and_the_play_press(
        fake, listens, monkeypatch):
    mgr = _album(3)
    player_router = _routes_on(monkeypatch, mgr)
    b = _attach(mgr)
    try:
        _paused_on_2_at_150(fake, mgr)
        # Track 3 ahead of track 1: no seamless way — rebuilt, HQPlayer left stopped
        out = player_router.reorder(player_router.ReorderRequest(
            order=["track-3", "track-2", "track-1"]))
        assert out["interrupted"] and fake.state == int(PlaybackState.STOPPED)
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped"
                     and mgr._latest_status.get("track_index") == 2)
        assert mgr._latest_status["resume"] == {"index": 2, "position": 150}
        # The next reorder anchors on that slot, and the spot follows it
        player_router.reorder(player_router.ReorderRequest(
            order=["track-2", "track-3", "track-1"]))
        assert _wait(lambda: mgr._latest_status.get("track_index") == 1
                     and mgr._latest_status.get("resume") == {"index": 1, "position": 150})
        fake.commands.clear()
        assert b.play()
        assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")] == [
            ("SelectTrack", {"index": "1"}), ("Seek", {"position": "150"}), ("Play", {})]
        assert fake.playlist[0] == "file:///E:/Music/A/02.flac"
    finally:
        b.shutdown()


def test_the_spot_stays_with_its_item_through_queue_edits_and_play_next_anchors_on_it(
        fake, listens, monkeypatch):
    """I10: the spot names a queue item — a "play next" goes right after it,
    an append behind it changes nothing, a removal before it moves its
    index, and the play press resumes it where it was."""
    mgr = _album(3)
    player_router = _routes_on(monkeypatch, mgr)
    b = _attach(mgr)
    try:
        _paused_on_2_at_150(fake, mgr)
        player_router.reorder(player_router.ReorderRequest(
            order=["track-3", "track-2", "track-1"]))
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 2, "position": 150})
        mgr.append([_item("E:/Music/B/09.flac", 9)], "next")
        mgr.append([_item("E:/Music/B/08.flac", 8)])
        assert [it.track_id for it in mgr.queue.snapshot()] == [
            "track-3", "track-2", "track-9", "track-1", "track-8"]
        assert mgr.remove(1, "track-3")
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 1, "position": 150})
        fake.commands.clear()
        assert b.play()
        assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")] == [
            ("SelectTrack", {"index": "1"}), ("Seek", {"position": "150"}), ("Play", {})]
        assert fake.playlist[0] == "file:///E:/Music/A/02.flac"
    finally:
        b.shutdown()


def test_a_play_refused_while_hqplayer_builds_keeps_the_spot(fake, listens, monkeypatch):
    from playback import manager as manager_mod
    from playback.base import ReorderPlan
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    b = _mirrored(mgr)
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PAUSED), 2, 150.0
    items = mgr.queue.snapshot()
    b.queue_reorder(ReorderPlan(seamless=False, status_idx=2, new_status_idx=2,
                                old_before=[items[0]], new_before=[items[2]],
                                old_after=[items[2]], new_after=[items[0]],
                                order=[items[2], items[1], items[0]],
                                position=150, resume=False))
    fake.build("SetFilter", 2.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    with pytest.raises(hl.Building):
        b.play()
    assert _wait(lambda: _link().build.state is None)
    fake.commands.clear()
    assert b.play()
    assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")] == [
        ("SelectTrack", {"index": "2"}), ("Seek", {"position": "150"}), ("Play", {})]


def test_a_play_building_its_start_holds_off_no_queue_edit(fake, listens, monkeypatch):
    mgr = _album(3)
    b = _attach(mgr)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    try:
        fake.build("Play", 4.0, answer="last")
        items = [_item("E:/Music/B/01.flac", 11), _item("E:/Music/B/02.flac", 12)]
        t = threading.Thread(target=lambda: mgr.replace_queue(items, play=True), daemon=True)
        t.start()
        assert _wait(lambda: _link().build.silent() is not None, timeout=5)
        t0 = time.monotonic()
        with pytest.raises(hl.Building):
            mgr.remove(2)                            # someone's edit: refused at once
        assert time.monotonic() - t0 < 1.0
        t.join(10)
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-11", "track-12"]
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
    finally:
        b.shutdown()


def test_a_play_intent_while_a_start_is_still_answering_is_busy_not_offline(fake, listens):
    mgr = _album(3)
    b = _attach(mgr)                                 # stopped
    try:
        # SelectTrack answered at once, then silent: the start builds on the
        # Play after it (Desktop 6.2.4)
        fake.build("SelectTrack", 3.0)
        t = threading.Thread(target=lambda: b.select(2), daemon=True)
        t.start()
        assert _wait(lambda: any(c == "SelectTrack" for _, c in fake.arrivals))
        with pytest.raises(hl.Building):
            mgr.ensure_active()                      # the gate meets the start's silence
        assert not b._gone
        assert not [a for a in diag.attempts() if a.intent == "play" and a.error]
        t.join(10)
        assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2
        assert fake.sent_into_silence() == ["Play"]     # the start's own, answered once built
    finally:
        b.shutdown()


def test_the_assistants_play_goes_by_the_client_the_build_watch_hears(fake, listens, monkeypatch):
    from routers import settings as settings_router
    from tools import definitions
    monkeypatch.setattr(settings_router, "_read", lambda key: {"output.type": "hqplayer"}.get(key))
    mgr = _album(3)
    _routes_on(monkeypatch, mgr)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    b = _attach(mgr)
    try:
        fake.build("Play", 2.0, answer="last")
        said = []
        t = threading.Thread(target=lambda: said.append(definitions._h_hqplayer_play()),
                             daemon=True)
        t.start()
        assert _wait(lambda: _link().build.silent() is not None, timeout=5), \
            "the assistant's Play set off a build the watch never heard of"
        with pytest.raises(hl.Building):
            b.pause()
        t.join(10)
        assert said == ["Playback started."]
    finally:
        b.shutdown()


def test_the_mcp_assistants_transport_goes_through_the_backend(fake, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "assistant_server_under_test", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    posted = []
    monkeypatch.setattr(server, "_output_prefs", lambda: {"type": "hqplayer"})
    monkeypatch.setattr(server, "_backend_post",
                        lambda path, body, timeout=30.0: posted.append((path, body)) or
                        ({"ok": True} if path != "/api/player/volume/up"
                         else {"ok": False, "refusal": VOLUME_FIXED}))
    assert server.hqplayer_play() == "Playback started."
    assert server.hqplayer_next() == "Skipped to next track."
    assert server.hqplayer_set_volume(-20.0) == "Volume set to -20.0."
    assert server.hqplayer_volume_up() == f"Failed to change volume: {VOLUME_FIXED}"
    assert posted == [("/api/player/play", {}), ("/api/player/next", {}),
                      ("/api/player/volume", {"level": -20.0}), ("/api/player/volume/up", {})]
    assert not [c for _, c in fake.arrivals]        # nothing of its own reached HQPlayer


def test_a_dsp_changes_outcome_is_not_carried_past_its_attachment(fake, output):
    mgr, b = output
    fake.replies["SetShaping"] = '<SetShaping result="Error">Modulator needs 512x rate</SetShaping>'
    fake.build("SetFilter", 1.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s30"})
    assert _wait(lambda: _link().build.last_change is not None)
    assert _link().build.last_change["failed"] == {"shaper": "Modulator needs 512x rate"}
    b.shutdown()
    assert _link().build.last_change is None


@pytest.mark.parametrize("how", ["detach", "address change"])
def test_a_build_begun_while_a_takeover_waits_is_not_waited_out(fake, output, monkeypatch, how):
    mgr, b = output
    # The poller's own read, if one is out, is short: the command lock is what is timed
    _quick_polls(monkeypatch)
    fake.build("SetShaping", 6.0)                    # the second knob's build
    t = threading.Thread(target=lambda: hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s2"}),
                         daemon=True)
    t.start()
    assert _wait(lambda: any(c == "SetFilter" for _, c in fake.arrivals))
    t0 = time.monotonic()
    b.shutdown() if how == "detach" else hl.choose("127.0.0.1", fake.port + 1)
    assert time.monotonic() - t0 < 2.5
    t.join(10)


def test_a_jump_to_a_slot_hqplayer_refuses_plays_nothing(fake):
    mgr = _album(3)
    b = _mirrored(mgr)
    fake.replies["SelectTrack"] = '<SelectTrack result="Error">No such track</SelectTrack>'
    fake.commands.clear()
    assert not b.select(3)
    assert "Play" not in [c for c, _ in fake.commands]
    assert fake.state == int(PlaybackState.STOPPED)


def test_picking_the_building_hqplayer_again_keeps_its_build_watched(fake, output, monkeypatch):
    from routers import settings as settings_router
    mgr, b = output
    saved = {"output.type": "hqplayer", "hqplayer.host": "127.0.0.1", "hqplayer.port": fake.port}
    monkeypatch.setattr(settings_router, "_read", lambda key: saved.get(key))
    monkeypatch.setattr(settings_router, "_write", lambda key, value: saved.__setitem__(key, value))
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    fake.build("SetFilter", 3.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    t0 = time.monotonic()
    settings_router.put_output_prefs(settings_router.OutputPrefs(
        type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake.port}))
    assert time.monotonic() - t0 < 2.0
    # The same HQPlayer stays the output as it is — no detach, no attach
    assert mgr.active is b and _link().build.silent() is not None
    assert _wait(lambda: _link().build.state is None)
    assert fake.sent_into_silence() == []
    assert fake.state == int(PlaybackState.PLAYING) and len(fake.playlist) == 3


def test_a_play_holding_its_answer_past_the_limit_is_an_unfinished_build(fake, output, monkeypatch):
    mgr, b = output
    b.stop()
    assert _wait(lambda: mgr._latest_status["state"] == "stopped")
    _limit(monkeypatch, 1.0)
    buildings = _seen(mgr, "building")
    fake.build("Play", 3.0, answer="last")
    t0 = time.monotonic()
    assert not b.play()
    assert time.monotonic() - t0 < 2.5
    assert _wait(lambda: any(x and x.get("unfinished") for x in buildings))
    assert _wait(lambda: _link().build.state is None)     # HQPlayer answered the poller again


def test_the_knobs_after_a_build_hqplayer_does_not_finish_are_not_sent(fake, output, monkeypatch):
    mgr, b = output
    _limit(monkeypatch, 1.0)
    fake.build("SetFilter", 3.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s2"})
    assert _wait(lambda: _link().build.last_change is not None)
    assert _link().build.last_change["failed"] == {
        "shaper": "not sent: HQPlayer did not finish building the filter — restart HQPlayer"}
    assert "SetShaping" not in [c for _, c in fake.arrivals]


def test_a_filter_hqplayer_builds_before_it_answers_is_told_as_building_not_taken(
        fake, output, monkeypatch):
    from routers import settings as settings_router
    from tools import definitions
    monkeypatch.setattr(settings_router, "_read",
                        lambda key: "hqplayer" if key == "output.type" else None)
    fake.replies["GetFilters"] = ('<GetFilters><FiltersItem index="57" name="sinc-MGa" value="20" '
                                  'arg="0" description="4/5 transients, timbre, space ⥮ 2^x up"/>'
                                  '</GetFilters>')
    fake.build("SetFilter", 1.5, answer="last")      # its own answer waits out the build
    text = definitions._h_hqplayer_set_filter("sinc-MGa")
    assert text.startswith("HQPlayer is building the filter sinc-MGa — it answers nothing")
    assert _wait(lambda: _link().build.state is None)


def test_a_status_that_cannot_be_said_during_a_build_does_not_stop_the_poller(fake, output,
                                                                             monkeypatch):
    mgr, b = output
    said = b._emit_building
    failed = []

    def once(state):
        if not failed:
            failed.append(state)
            raise RuntimeError("the status handler failed")
        said(state)
    monkeypatch.setattr(b, "_emit_building", once)
    fake.build("SetFilter", 1.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    assert _wait(lambda: failed)
    assert _wait(lambda: _link().build.state is None)
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n)), "the poller died with the failed status"


# -- the link: invariants 1–9 (listed in test_hqp_link_scenarios.py) ------------------------
#
# Everything this node says to an HQPlayer goes through its link: one request
# at a time on one connection, its build watched, the intents it accepted in
# order, cancelled as a whole when the node stops. The scenario runner
# (test_hqp_link_scenarios.py) checks the same invariants under random
# interleavings; these pin each one on a case of its own.

@pytest.fixture
def fake_b(fake):
    """A second HQPlayer, at another address — on the test's clock."""
    f = FakeHqp()
    yield f
    f.close()


def _picker(monkeypatch, fake):
    """The Output picker's settings, kept in memory: HQPlayer at `fake`."""
    from routers import settings as settings_router
    saved = {"output.type": "hqplayer", "hqplayer.host": "127.0.0.1", "hqplayer.port": fake.port}
    monkeypatch.setattr(settings_router, "_read", lambda key: saved.get(key))
    monkeypatch.setattr(settings_router, "_write", lambda key, value: saved.__setitem__(key, value))
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    return settings_router


def _pick(settings_router, **prefs):
    settings_router.put_output_prefs(settings_router.OutputPrefs(**prefs))


@pytest.mark.parametrize("bad", [{"stream_quality": "bogus"}, {"port": 70000}])
def test_an_output_change_with_a_bad_field_changes_nothing(fake, output, monkeypatch, bad):
    """Every field is checked before anything is chosen or written: a 400
    leaves the HQPlayer driven, its link and the settings as they were."""
    from fastapi import HTTPException
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    before = (hl.selected(), settings.hqplayer_host, settings.hqplayer_port,
              settings_router._read("hqplayer.host"))
    with pytest.raises(HTTPException) as e:
        _pick(settings_router, type="hqplayer",
              hqplayer={"host": "127.0.0.2", "port": bad.get("port", fake.port)},
              stream_quality=bad.get("stream_quality"))
    assert e.value.status_code == 400
    assert (hl.selected(), settings.hqplayer_host, settings.hqplayer_port,
            settings_router._read("hqplayer.host")) == before
    assert mgr.active is b and b._link.state == "open"


def test_one_request_at_a_time_reaches_hqplayer_whoever_asks(fake, listens, monkeypatch):
    """I1: the status poller, the assistant's reads, the library's hash, the
    play gate and the transport, all at once — never two requests
    outstanding at HQPlayer."""
    import hqp_library
    from tools import definitions
    _picker(monkeypatch, fake)
    fake.replies["LibraryGetHash"] = '<LibraryGetHash value="h"/>'
    monkeypatch.setattr(hb, "_poll_interval", lambda failures: 0.02)
    mgr = _album(3)
    b = _attach(mgr)
    stop, errors = threading.Event(), []

    def loop(fn):
        while not stop.is_set():
            try:
                fn()
            except Exception as e:
                errors.append(e)
    jobs = [definitions._h_hqplayer_get_dsp_state,
            lambda: hqp_library.library_hash("127.0.0.1", fake.port),
            b.reachable, lambda: b.set_volume(-10.0), b.pause, b.play]
    threads = [threading.Thread(target=loop, args=(job,), daemon=True) for job in jobs]
    try:
        for t in threads:
            t.start()
        time.sleep(2.0)
    finally:
        stop.set()
        for t in threads:
            t.join(10)
        b.shutdown()
    assert errors == []
    assert len(fake.arrivals) > 50
    assert fake.max_outstanding() == 1


@pytest.mark.parametrize("plays_on", [True, False])
def test_what_was_made_for_one_hqplayer_never_reaches_the_next(fake, fake_b, output, monkeypatch,
                                                              plays_on, wall_step):
    """I2: HQPlayer B is picked while A builds a DSP change. A hears nothing
    after the pick but the Stop it is owed — and the Status that decides it:
    it stops only an entry of ours that plays on — and B nothing made for A:
    not the knob A's build held back, not the resume A's link makes of A's
    spot once a build stops it. B starts once, at the spot A left (slot 1,
    second 42): the switch's own play press (N-14), as the person's would."""
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    link_a = _link()
    fake.build("SetFilter", 1.5, answer="last", stops=not plays_on)
    hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s2"})
    # A's change — its knobs and, once its build stops A, its resume — runs here
    change = [t for t in threading.enumerate() if t.name == "hqp-dsp-change"]
    picked = len(fake.arrivals)
    wall_step()
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    live = mgr.active
    try:
        assert live is not b
        # A's link closes once what it owed went
        assert _wait(lambda: link_a.state == "closed", timeout=10)
        after = [c for _, c in fake.arrivals[picked:]]
        assert set(after) <= {"Status", "Stop"}
        assert ("Stop" in after) == plays_on
        assert fake.state == int(PlaybackState.STOPPED)
        for t in change:
            t.join(10)
        assert change and not any(t.is_alive() for t in change)
        assert _wait(lambda: "Play" in [c for c, _ in fake_b.commands])
        assert not {"SetFilter", "SetShaping"} & {c for c, _ in fake_b.commands}
        starts = [(c, a) for c, a in fake_b.commands if c in ("SelectTrack", "Seek", "Play")]
        assert [c for c, _ in starts] == ["SelectTrack", "Seek", "Play"], starts
        assert starts[0][1]["index"] == "1" and float(starts[1][1]["position"]) >= 42, starts
    finally:
        live.shutdown()


@pytest.mark.parametrize("kind", ["start", "resume", "late_stop", "dsp_knob"])
def test_an_item_is_superseded_by_exactly_the_kinds_the_design_names(kind):
    """Invariant 3's rule: which newer intents drop an item not
    yet sent — and which leave it."""
    design = {"start": {"transport", "queue", "rebuild", "start", "switch"},
              "resume": {"transport", "queue", "rebuild", "start", "dsp", "switch"},
              "late_stop": {"attach"},
              "dsp_knob": {"dsp", "switch"}}
    for newer in ("transport", "queue", "rebuild", "start", "dsp", "switch", "attach", "volume"):
        link = hl.HqpLink(("table", 0), "127.0.0.1", 9)
        item = link.item(kind, link.accept("dsp"))
        link.accept(newer)
        assert (link.superseded(item) is not None) == (newer in design[kind]), (kind, newer)


def _build_after_the_commit(monkeypatch, b, fake):
    """Someone else's build begins between a replace's mirror and its start:
    a DSP change set off as the manager commits the replace. Filled then:
    the change's answer, and where the fake's arrivals stood at it — the
    build's begin, by their order."""
    changed = b.queue_changed

    def commit(kind, *, play=False, start=None):
        changed(kind, play=play, start=start)
        if kind == "replace":
            began.append((hb.change_dsp({"filter": "f57", "filter1x": "f57"}), len(fake.arrivals)))
    began: list = []
    monkeypatch.setattr(b, "queue_changed", commit)
    return began


@pytest.mark.parametrize("switched", [False, True])
def test_a_start_that_meets_someone_elses_build_waits_and_a_switch_drops_it(fake, output,
                                                                           monkeypatch, switched,
                                                                           wall_step):
    """I3: a committed replace whose start meets a build is
    answered at once, never 409 — the start waits on the link and goes once
    the build is done; a switch away before that supersedes it, and it is
    never sent."""
    mgr, b = output
    _picker(monkeypatch, fake)
    fake.build("SetFilter", 1.5)
    began = _build_after_the_commit(monkeypatch, b, fake)
    t0 = time.monotonic()
    added, _ = mgr.replace_queue([_item("E:/Music/B/01.flac", 11), _item("E:/Music/B/02.flac", 12)],
                                 play=True)
    assert added == 2 and time.monotonic() - t0 < 1.4
    assert began and began[0][0]["building"] is not None
    wall_step()
    if switched:
        mgr.activate(None)
    playback_clocks.passes(2.5)
    played = [c for _, c in fake.arrivals[began[0][1]:]]
    if switched:
        assert "Play" not in played and fake.state != int(PlaybackState.PLAYING)
    else:
        assert "Play" in played and fake.state == int(PlaybackState.PLAYING)
        assert fake.playlist == ["file:///E:/Music/B/01.flac", "file:///E:/Music/B/02.flac"]
    assert fake.sent_into_silence() == []


def test_the_node_stop_lets_go_of_everything_within_two_seconds(fake, output, monkeypatch):
    """I5: mid-build — a DSP change holding its answer, the Stop a switch
    owes, the meter open — the node stop returns at
    once and lets every one of them go within 2 s; the meter's socket is
    closed, and a link asked for afterwards sends nothing."""
    import asyncio
    from playback import hqp_meter
    from test_hqp_meter import FakeMeterPort, Page
    mgr, b = output
    _picker(monkeypatch, fake)
    player_router = _routes_on(monkeypatch, mgr)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    meter = hqp_meter.HqpMeter()
    monkeypatch.setattr(hqp_meter, "meter", meter)
    port = FakeMeterPort()
    try:
        meter.attach("127.0.0.1", port.port)
        page = Page(meter, loop, "np")
        page.want(True)
        page.until(lambda m: m.get("state") == "open")
        fake.build("SetFilter", 60.0, answer="last")
        hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s2"})
        mgr.activate(None)                           # the switch: its Stop is owed
        assert _wait(lambda: any(t.name == "hqp-late-stop" for t in threading.enumerate()))
        workers = [t for t in threading.enumerate()
                   if t.name in ("hqp-dsp-change", "hqp-late-stop")]
        n = len(fake.arrivals)
        t0 = time.monotonic()
        hl.close_all("the node is stopping")
        assert time.monotonic() - t0 < 0.5
        for t in workers:
            t.join(max(0.0, 2.0 - (time.monotonic() - t0)))
        alive = [t for t in workers if t.is_alive()]
        assert not alive, _stacks(alive)
        port.wait(lambda: port.ends == 1)
        assert fake.arrivals[n:] == []               # a stopping node leaves HQPlayer be
        assert _link().state == "closed"
    finally:
        port.close()
        loop.call_soon_threadsafe(loop.stop)


@pytest.mark.parametrize("what,stopped", [("ours", True), ("ours paused", True),
                                          ("another controller's", False), ("nothing", False)])
def test_the_switch_away_stops_hqplayer_only_while_it_plays_an_entry_of_ours(fake, listens,
                                                                            monkeypatch, what,
                                                                            stopped):
    """I6: the switch away stops what plays or pauses an entry of
    ours; another controller's entry, and a stopped HQPlayer, are left be."""
    _picker(monkeypatch, fake)
    mgr = _album(2)
    b = _attach(mgr)
    with fake._lock:
        if what == "another controller's":
            fake.playlist.append("file:///Elsewhere/theirs.flac")
            fake.track = 3
        else:
            fake.track = 1
        fake.state = int({"ours": PlaybackState.PLAYING, "ours paused": PlaybackState.PAUSED,
                          "another controller's": PlaybackState.PLAYING,
                          "nothing": PlaybackState.STOPPED}[what])
    n = len(fake.arrivals)
    mgr.activate(None)
    # The switch returns once the Stop went, or was found not needed: its
    # arrival is HQPlayer's to log
    if stopped:
        assert _wait(lambda: "Stop" in [c for _, c in fake.arrivals[n:]], timeout=3)
    else:
        assert "Stop" not in [c for _, c in fake.arrivals[n:]]
    assert b is not mgr.active


class _QuietLink:
    """What a build watch asks of its link, and nothing more."""
    state, why = "open", None
    _local = threading.local()

    def _not_answering(self, command, waited):
        pass

    def _waitable(self):
        return True

    def _build_began(self):
        pass

    def _build_ended(self, how):
        pass

    def _poke(self):
        pass


@pytest.mark.parametrize("how,why", [("answered", None), ("timeout", hl.UNFINISHED),
                                     ("lost", hl.LOST)])
def test_a_builds_end_is_never_lost(how, why):
    """I7: a wait that starts after the build's end returns at once; one
    already waiting returns as soon as the end is told — with why, when the
    build did not end with HQPlayer's answer."""
    watch = hl.BuildWatch(_QuietLink())
    watch.begin("SetFilter", {})(how)
    t0 = time.monotonic()
    gave_up = watch.wait_out()
    assert time.monotonic() - t0 < 0.1
    assert (gave_up is None) if why is None else (str(gave_up) == why and gave_up.failed)
    end = watch.begin("SetFilter", {})
    got = []
    t = threading.Thread(target=lambda: got.append(watch.wait_out()), daemon=True)
    t.start()
    playback_clocks.passes(0.3)
    t0 = time.monotonic()
    end(how)
    t.join(2)
    assert len(got) == 1 and time.monotonic() - t0 < 0.5
    assert (got[0] is None) if why is None else str(got[0]) == why


def test_an_item_made_for_one_queue_is_not_sent_once_another_plays():
    """I8: a resume made for the queue of generation g is dropped at its
    send once the queue is past g — before anything reaches HQPlayer."""
    link = hl.HqpLink(("i8", 0), "127.0.0.1", 9)
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1)])
    item = link.item("resume", link.accept("dsp"), queue=q, generation=q.generation)
    assert link.superseded(item) is None
    q.replace([_item("E:/Music/A/02.flac", 2)])
    assert link.superseded(item) == "another queue plays"
    with pytest.raises(hl.Dropped, match="another queue plays"):
        with link.command(item=item):
            link.client.get_status()
    assert link.client.socket is None                # never connected


def test_a_silence_no_build_of_ours_came_before_is_hqplayer_not_answering(fake, output,
                                                                         monkeypatch):
    """I9: HQPlayer silent on its own — no command of this node set a build
    off — is neither building nor unfinished, and never "disconnected": it
    is not answering, until it answers again."""
    mgr, b = output
    _quick_polls(monkeypatch)
    quiet, states, buildings = (_seen(mgr, "not_answering"), _seen(mgr, "state"),
                                _seen(mgr, "building"))
    fake.silence(4.0)
    assert _wait(lambda: any(quiet), timeout=10)
    assert not any(buildings) and "disconnected" not in states
    assert _wait(lambda: not mgr._latest_status.get("not_answering")
                 and mgr._latest_status.get("state") == "playing", timeout=10)


def test_a_wedged_hqplayer_is_said_once_not_at_every_try(fake, output, monkeypatch, caplog):
    """B-231: HQPlayer that takes the connection and answers nothing (its DAC
    gone while it played: the Pi master, 761 tries in four hours, three lines
    each) is said once as it begins — the client's own lines for each try
    quiet meanwhile — and once as it ends, with how long it lasted."""
    import logging
    mgr, b = output
    _quick_polls(monkeypatch)
    quiet = _seen(mgr, "not_answering")
    caplog.set_level(logging.DEBUG)
    fake.silence(4.0)
    assert _wait(lambda: any(quiet), timeout=10)
    assert _wait(lambda: not mgr._latest_status.get("not_answering"), timeout=10)
    said = [r for r in caplog.records if r.levelno >= logging.INFO]
    begun = [r for r in said if "answers nothing" in r.getMessage()]
    ended = [r for r in said if "answers again after" in r.getMessage()]
    assert len(begun) == 1 and begun[0].levelno == logging.WARNING
    assert len(ended) == 1
    tries = [r for r in caplog.records if "did not answer within" in r.getMessage()]
    assert tries and all(r.levelno == logging.DEBUG for r in tries[1:])
    assert not b._link.client.quiet


def test_picking_the_hqplayer_already_driven_leaves_it_playing(fake, listens, monkeypatch):
    """The HQPlayer the output drives, picked again in the Output picker,
    stays the output: nothing is stopped."""
    from playback import manager as manager_mod
    settings_router = _picker(monkeypatch, fake)
    mgr = _album(2)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    _attach(mgr)
    with fake._lock:
        fake.state, fake.track = int(PlaybackState.PLAYING), 1
    n = len(fake.arrivals)
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake.port})
    try:
        assert "Stop" not in [c for _, c in fake.arrivals[n:]]
        assert fake.state == int(PlaybackState.PLAYING)
    finally:
        mgr.active.shutdown()


def test_a_stop_owed_since_a_switch_away_is_superseded_by_picking_hqplayer_again(fake, output,
                                                                                monkeypatch, wall_step):
    """Switched away while HQPlayer builds, then picked again — and
    the build ends while the output it switched to is still let go. The pick
    registered its attach first: the Stop it owed is never sent."""
    from playback import browser_backend
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    fake.build("SetFilter", 1.0)
    came = len(fake.arrivals)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    wall_step()
    _pick(settings_router, type="browser")
    assert _wait(lambda: any(t.name == "hqp-late-stop" for t in threading.enumerate()))
    let_go = browser_backend.BrowserBackend.shutdown

    def slow_shutdown(self):
        assert _wait(lambda: _link().build.state is None, timeout=10)    # the build ends here
        time.sleep(0.3)
        let_go(self)
    monkeypatch.setattr(browser_backend.BrowserBackend, "shutdown", slow_shutdown)
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake.port})
    try:
        assert "Stop" not in [c for _, c in fake.arrivals[came:]]
        assert fake.state == int(PlaybackState.PLAYING)
    finally:
        mgr.active.shutdown()


def test_a_play_intent_on_an_hqplayer_that_takes_the_connection_and_says_nothing_is_busy(
        fake, listens, monkeypatch):
    """The play gate's probe meets an HQPlayer silent on its own — it
    takes the connection and answers nothing: busy (409, "HQPlayer is not
    answering"), never "offline" with the output marked gone."""
    from fastapi import HTTPException
    from routers import player as player_router
    _picker(monkeypatch, fake)
    mgr = _album(2)
    monkeypatch.setattr(player_router, "manager", mgr)
    b = _attach(mgr)
    try:
        fake.silence(15.0)      # past the poller's question in hand and the probe's own wait
        with pytest.raises(HTTPException) as e:
            player_router.play()
        assert e.value.status_code == 409 and "not answering" in e.value.detail
        assert not b._gone
    finally:
        b.shutdown()


# -- the policies on the link: the spot, a lost mirror, the gate, a change's outcome ----------

def _stopped_at_spot(fake, mgr, monkeypatch):
    """HQPlayer paused on slot 2 at 2:30, its playlist then rebuilt by a
    reorder: left stopped there, a spot on track-2."""
    player_router = _routes_on(monkeypatch, mgr)
    _paused_on_2_at_150(fake, mgr)
    player_router.reorder(player_router.ReorderRequest(order=["track-3", "track-2", "track-1"]))
    assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 2, "position": 150}
                 and mgr._latest_status.get("state") == "stopped")
    return player_router


def test_next_and_previous_at_the_spot_move_it_and_send_nothing(fake, listens, monkeypatch):
    """I10: stopped at the spot, Next and Previous move it a slot, at its
    start — no command reaches HQPlayer, nothing sounds — and the play
    press starts where it went."""
    mgr = _album(3)
    b = _attach(mgr)
    try:
        player_router = _stopped_at_spot(fake, mgr, monkeypatch)
        fake.commands.clear()
        assert player_router.next_track() == {"ok": True}
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 3, "position": 0})
        assert player_router.next_track() == {"ok": True, "end": True}     # the last slot: it stays
        assert player_router.previous_track() == {"ok": True}
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 2, "position": 0})
        assert not [c for c, _ in fake.commands if c not in _QUESTIONS]   # the gate asks, no more
        assert fake.state == int(PlaybackState.STOPPED)
        assert b.play()
        assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")] == [
            ("SelectTrack", {"index": "2"}), ("Play", {})]
    finally:
        b.shutdown()


def test_a_tap_on_a_track_at_the_spot_plays_it_and_the_spot_is_spent(fake, listens, monkeypatch):
    """I10: a tap on a track in the queue is "play" — it plays that track;
    a start taken spends the spot."""
    mgr = _album(3)
    b = _attach(mgr)
    try:
        player_router = _stopped_at_spot(fake, mgr, monkeypatch)
        player_router.jump(player_router.JumpRequest(index=3))
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 3)
        assert b._spot is None
    finally:
        b.shutdown()


@pytest.mark.parametrize("playing", [False, True])
def test_an_output_switch_keeps_the_slot_as_a_spot_only_for_a_stopped_hqplayer(fake, listens,
                                                                              monkeypatch, playing):
    """I10: back on HQPlayer after another output, the slot the queue was on
    is where the play press starts — when the attach found HQPlayer stopped;
    one that plays keeps its own place."""
    from playback import manager as manager_mod
    settings_router = _picker(monkeypatch, fake)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake.port})
    mgr._last_slot = 2
    _pick(settings_router, type="browser")
    if playing:
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.PLAYING), 1
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake.port})
    try:
        assert (mgr.active._spot_at() == (2, 0)) == (not playing)
    finally:
        mgr.active.shutdown()


def test_past_the_limit_a_silent_hqplayer_is_asked_less_and_less(fake, output, monkeypatch, wall_step):
    """A build HQPlayer did not finish is asked again — with the back-off of
    an HQPlayer away, not a new connection every few seconds."""
    mgr, b = output
    monkeypatch.setattr(hb, "QUESTION_WAIT_S", 0.3)
    monkeypatch.setattr(hb, "_poll_interval", lambda failures: 0.05 if failures <= 0
                        else min(0.5 * 2 ** min(failures, 4), 15.0))
    _limit(monkeypatch, 0.5)
    fake.build("SetFilter", 60.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    assert _wait(lambda: (_link().build.state or {}).get("unfinished"), timeout=5)
    came = len(fake.arrivals)
    wall_step()
    playback_clocks.passes(6.0)
    asks = [c for _, c in fake.arrivals[came:] if c == "Status"]
    # 0.3 s silent each, then 1, 2, 4 s apart: four or five in six seconds, not twenty
    assert len(asks) <= 6, len(asks)


@pytest.mark.parametrize("how,status,said", [
    ("building", 409, "HQPlayer is building the filter"),
    ("unfinished", 409, "HQPlayer did not finish building the filter — restart HQPlayer"),
    ("closed", 503, "is offline"),
])
def test_the_play_gate_says_busy_or_offline_in_the_words_for_each(fake, output, monkeypatch, how,
                                                                status, said):
    """The play gate: a build in progress and one past the limit are busy
    (409) in their own words; an HQPlayer that refuses the connection is
    offline (503), the output marked gone."""
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    if how == "closed":
        monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
        fake.close()
    else:
        _limit(monkeypatch, 0.6 if how == "unfinished" else 30.0)
        fake.build("SetFilter", 20.0)
        hb.change_dsp({"filter": "f57", "filter1x": "f57"})
        if how == "unfinished":
            assert _wait(lambda: (_link().build.state or {}).get("unfinished"), timeout=5)
    with pytest.raises(HTTPException) as e:
        player_router.play()
    assert e.value.status_code == status and said in e.value.detail
    assert b._gone == (how == "closed")


def test_a_dsp_changes_outcome_is_its_attachments_and_its_id_is_never_repeated(fake, output,
                                                                             monkeypatch):
    """A change's outcome rides the status of the attachment it was made
    in, only; its id is no counter a restart starts again."""
    from playback import manager as manager_mod
    mgr, b = output
    fake.replies["SetShaping"] = '<SetShaping result="Error">Modulator needs 512x rate</SetShaping>'
    fake.build("SetFilter", 0.8)
    hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s30"})
    assert _wait(lambda: (mgr._latest_status.get("dsp_change") or {}).get("failed"))
    first = mgr._latest_status["dsp_change"]["id"]
    _fresh_links()                                   # a restart: every link made afresh
    b.shutdown()
    b2 = _attach(mgr)
    try:
        assert _wait(lambda: "dsp_change" not in mgr._latest_status
                     and mgr._latest_status.get("state") == "playing")
        fake.build("SetFilter", 0.8)
        hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s30"})
        assert _wait(lambda: (mgr._latest_status.get("dsp_change") or {}).get("id")
                     not in (None, first))
    finally:
        b2.shutdown()
    assert manager_mod.manager is mgr


@pytest.fixture
def play_route(fake, output, monkeypatch):
    """POST /api/player/play-track for owned file 9, its row in memory, and
    every session rotation recorded with the queue it found."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    monkeypatch.setattr(player_router, "_db_query_one",
                        lambda sql, params=None: {"id": 9, "file_path": "E:/Music/B/09.flac",
                                                  "file_format": "FLAC", "title": "Song 9",
                                                  "artist": "Artist", "album": "Album"})
    monkeypatch.setattr(queue_mod, "items_for_owned_rows",
                        lambda rows: [_item(r["file_path"], r["id"]) for r in rows])
    rotations = []
    monkeypatch.setattr(player_router.sessions, "rotate_session",
                        lambda queue, origin, **k: rotations.append(
                            [it.track_id for it in queue.snapshot()]))

    def play():
        return player_router.play_track(player_router.PlayTrackRequest(track_id=9))
    return mgr, b, play, rotations


def test_a_play_rotates_history_once_the_output_took_the_queue(fake, play_route):
    """I12: the rotation runs after the mirror, on the queue it replaces."""
    mgr, b, play, rotations = play_route
    assert play()["ok"]
    assert rotations == [["track-1", "track-2", "track-3"]]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-9"]


@pytest.mark.parametrize("refusal", ["the gate", "the mirror", "HQPlayer's adds"])
def test_a_play_the_output_refuses_leaves_history_as_it_was(fake, play_route, monkeypatch,
                                                           refusal):
    """I12: refused at the gate (a build on), at the mirror (a build begun
    after the gate passed), or by HQPlayer itself (no entry taken): the
    sessions are as they were, the queue too — busy or refused is no output
    down (B-485): nothing waits."""
    from fastapi import HTTPException
    mgr, b, play, rotations = play_route
    if refusal == "the gate":
        fake.build("SetFilter", 2.0)
        hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    elif refusal == "the mirror":
        reachable = b.reachable

        def then_a_build(waiting=None):
            ok = reachable()
            fake.build("SetFilter", 2.0)
            hb.change_dsp({"filter": "f57", "filter1x": "f57"})
            return ok
        monkeypatch.setattr(b, "reachable", then_a_build)
    else:
        fake.replies["PlaylistAdd"] = '<PlaylistAdd result="Error">cannot open it</PlaylistAdd>'
    with pytest.raises(HTTPException) as e:
        play()
    assert e.value.status_code == (503 if refusal == "HQPlayer's adds" else 409)
    assert rotations == []
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert mgr.active is b and "waiting" not in mgr.latest_status


def test_a_rotation_whose_write_fails_is_an_error_of_its_own_and_the_play_goes_on(fake, play_route, monkeypatch,
                                                                                  caplog):
    """B-283: the rotation reads the old queue and hands its write to the one
    writer (tracker.hand_over); the play goes on at once. A write that fails
    there (the database) is an error line naming the session — never a
    refused Play: the queue commits and HQPlayer starts it."""
    from playback import sessions
    mgr, b, play, rotations = play_route
    monkeypatch.setattr(sessions, "rotate_session", _rotate_session)

    def fails(*a, **k):
        raise RuntimeError("the database is gone")
    monkeypatch.setattr(sessions, "_archive_and_open_session", fails)
    caplog.set_level(logging.ERROR)
    assert play()["ok"]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-9"]
    assert tracker.written(10)
    assert re.search(r"listening session [0-9a-f-]{36} was not opened .*: the database is gone", caplog.text)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))


def test_the_end_of_a_queue_a_rotation_archived_is_its_sessions_once_the_queue_holds_more(monkeypatch):
    """The rotation archived the queue as it held its items: that queue's end,
    those items unchanged, has no session of its own to close. A radio that
    follows a queue whose clear the output refused keeps its generation, and
    its fill appended is the new session's queue: its end archives that
    session (review round 1 of PLAYBACK-LOCKS-1)."""
    from playback import sessions
    written = []
    monkeypatch.setattr(sessions, "_archive_and_open_session",
                        lambda slots, origin, *a, **k: written.append(
                            (origin, [t for t, _m, _a in slots], k.get("new_id"), k.get("target"))))
    q = queue_mod.CanonicalQueue()
    q.replace([_item("/m/1.flac", 1), _item("/m/2.flac", 2)])
    sessions.rotate_session(q, "radio")
    sessions.close_active_session(q, q.snapshot())                 # the same items: moot
    assert tracker.written(10)
    assert [w[0] for w in written] == ["radio"]
    opened = written[0][2]
    q.append([_item("/m/3.flac", 3)])
    sessions.close_active_session(q, q.snapshot())
    assert tracker.written(10)
    assert written[1] == ("mix", ["track-1", "track-2", "track-3"], None, opened)


@pytest.mark.parametrize("then", ["its end", "the same play again"])
def test_a_rotation_whose_write_fails_leaves_the_session_the_database_holds(monkeypatch, caplog, then):
    """A rotation whose write failed opened nothing: the database's active
    session stands, and what this process knows goes back to it — the end of
    the queue closes that one, and the same Play pressed again is no double
    tap of a session never written (review round 1 of PLAYBACK-LOCKS-1)."""
    from playback import sessions
    written = []

    def write(slots, origin, *a, **k):
        if not written:
            written.append("failed")
            raise RuntimeError("the database is gone")
        written.append((origin, k.get("target"), k.get("new_id") is not None))
    monkeypatch.setattr(sessions, "_archive_and_open_session", write)
    caplog.set_level(logging.ERROR)
    q = queue_mod.CanonicalQueue()
    q.replace([_item("/m/1.flac", 1)])
    sessions.rotate_session(q, "album")
    assert tracker.written(10) and "the database is gone" in caplog.text
    if then == "its end":
        sessions.close_active_session(q, q.snapshot())
        assert tracker.written(10)
        assert written[1:] == [("mix", None, False)]      # the one open, whichever it is
    else:
        sessions.rotate_session(q, "album")
        assert tracker.written(10)
        assert written[1:] == [("album", None, True)]


@pytest.mark.parametrize("case", ["database", "busy", "clear refused", "taken"])
def test_the_radio_rotates_history_under_the_command_hold_before_the_clear(fake, output,
                                                                         monkeypatch, caplog, case):
    """The radio start: the rotation runs under HQPlayer's command hold,
    before PlaylistClear — its write handed to the one writer, so one that
    fails there (the database) is an error line of its own and the clear
    goes on (B-283); a hold refused (HQPlayer building) rotates nothing; a
    clear HQPlayer does not take leaves the queue as it is, history
    rotated."""
    from playback import sessions
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    monkeypatch.setattr(player_router, "_db_query_one", lambda sql, params: {"artist": "Artist"})
    monkeypatch.setattr(player_router, "_radio_build_batch",
                        lambda seed, played, prev: ([object()], set()))
    monkeypatch.setattr(player_router, "_radio_fill", lambda seed, gen, built=None: None)
    order = []

    def rotate(queue, origin, **k):
        order.append("PlaylistClear" in [c for c, _ in fake.commands])   # cleared before it?
        if case == "database":
            _rotate_session(queue, origin, **k)
    monkeypatch.setattr(player_router.sessions, "rotate_session", rotate)
    if case == "database":
        def fails(*a, **k):
            raise RuntimeError("the database is gone")
        monkeypatch.setattr(sessions, "_archive_and_open_session", fails)
        caplog.set_level(logging.ERROR)
    if case == "clear refused":
        fake.replies["PlaylistClear"] = '<PlaylistClear result="Error">busy</PlaylistClear>'
    if case == "busy":
        fake.build("SetFilter", 3.0, answer="last")
        threading.Thread(target=lambda: hb.change_dsp({"filter": "f57", "filter1x": "f57"}),
                         daemon=True).start()
        assert _wait(lambda: _link().build.silent() is not None, timeout=3)
    fake.commands.clear()
    req = player_router.RadioStartRequest(track_uuid="0b8f1a2e-1d2c-5e3f-9a4b-5c6d7e8f9a0b")
    if case == "busy":
        with pytest.raises(HTTPException):
            player_router.radio_start(req)
        assert "PlaylistClear" not in [c for c, _ in fake.commands]
        assert len(mgr.queue) == 3
    else:
        player_router.radio_start(req)
        assert "PlaylistClear" in [c for c, _ in fake.commands]
        assert len(mgr.queue) == (3 if case == "clear refused" else 1)
    # rotated once, before the clear — never when the hold was refused
    assert order == ([] if case == "busy" else [False])
    if case == "database":
        assert tracker.written(10)
        assert re.search(r"listening session [0-9a-f-]{36} was not opened .*: the database is gone", caplog.text)


def test_the_mcp_assistant_reads_hqplayer_through_the_backend_and_keeps_no_connection(
        fake, monkeypatch):
    """The MCP server (a process of its own) asks HQPlayer nothing: its
    reads go through the backend's routes, which ask on the link."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "assistant_server_reads", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    assert not hasattr(server, "HQPlayerClient") and not hasattr(server, "_hqp_endpoint")
    state = {"connected": True, "info": {"product": "Signalyst HQPlayer Fake", "version": "6",
                                         "engine": "6.2.4"},
             "state": {"filter": 3, "filterNx": 57, "filter1x": 57, "shaper": 2, "mode": 1, "rate": 3,
                       "convolution": False, "matrix_profile": "", "invert": False},
             "filters": [{"index": 57, "name": "sinc-MGa", "description": ""}],
             "shapers": [{"index": 2, "name": "NS9"}], "modes": [{"index": 1, "name": "PCM"}],
             "rates": None, "matrix_profiles": ["Room"],
             "refused": {"rates": "no output device"}}
    status = {"state": "playing", "artist": "Artist", "song": "Song 1", "album": "Album",
              "position_formatted": "0:42", "length_formatted": "5:00", "volume": -3,
              "track_index": 1}
    asked, posted = [], []
    monkeypatch.setattr(server, "_output_prefs", lambda: {"type": "hqplayer"})
    monkeypatch.setattr(server, "_backend_get", lambda path, params: asked.append(path) or (
        state if path == "/api/hqplayer/state" else status))
    monkeypatch.setattr(server, "_backend_post", lambda path, body, timeout=30.0: posted.append(
        (path, body)) or {"ok": True, "applied": {"filter": 57, "filter1x": 57}, "failed": {},
                          "building": None, "slot": "1x", "by": "playing"})
    settings_text = server.hqplayer_get_settings()
    assert "sinc-MGa" in settings_text and "Sample rates: HQPlayer did not list them (no output device)." in settings_text
    # and a list it gave: the rates as the Rate knob names them (hqp_atlas.rate_name)
    state.update(rates=[{"index": 0, "rate": 0}, {"index": 1, "rate": 11289600}], refused={})
    assert "Sample rates (2):\n  [0] Auto\n  [1] DSD256" in server.hqplayer_get_settings()
    assert server.hqplayer_set_filter("sinc-MGa").startswith("Filter set to: sinc-MGa")
    assert "Track: Artist - Song 1" in server.hqplayer_get_status()
    assert "Filter index: 57 (sinc-MGa)" in server.hqplayer_get_dsp_state()     # set, not still running
    assert "Room" in server.hqplayer_list_matrix_profiles()
    assert set(asked) == {"/api/hqplayer/state", "/api/player/status"}
    assert posted == [("/api/hqplayer/filter", {"name": "sinc-MGa", "slot": None})]
    assert fake.arrivals == []


@pytest.mark.parametrize("how", ["unfinished", "not answering"])
def test_the_assistants_gates_quote_the_links_own_line(fake, output, monkeypatch, how):
    """One line for an HQPlayer that refuses people — the link's — on the
    output settings, in the MCP gate and in the in-process one: a build it
    did not finish says restart HQPlayer, a silence past a Stop's wait says
    it is not answering."""
    import importlib.util
    from tools import definitions
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    spec = importlib.util.spec_from_file_location(
        "assistant_server_gate", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "_output_prefs", settings_router.get_output_prefs)
    if how == "unfinished":
        _limit(monkeypatch, 0.6)
        fake.build("SetFilter", 3.0)
        hb.change_dsp({"filter": "f57", "filter1x": "f57"})
        assert _wait(lambda: (_link().build.silent() or {}).get("unfinished"), timeout=5)
        line = hl.UNFINISHED
    else:
        monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)
        _link().client.waits.update(hl._command_waits())
        fake.build("Stop", 3.0, answer="last")
        assert not b.stop()
        assert _wait(lambda: _link().silent_since is not None, timeout=3)
        line = hl.NOT_ANSWERING
    assert settings_router.get_output_prefs()["busy"] == line
    with pytest.raises(ConnectionError, match=re.escape(line)):
        server._hqp_gate()
    with pytest.raises(ConnectionError, match=re.escape(line)):
        definitions._hqp_gate()


def test_a_name_is_picked_exactly_as_written_before_any_case_or_part_of_it():
    import assistant_queries as aq
    filters = [{"name": "poly-sinc-xtr"}, {"name": "poly-sinc-XTR"}, {"name": "poly-sinc-xtr-mp"}]
    pick = lambda name: aq.hqp_pick("filter", filters, name, "", key=lambda f: f["name"])[0]
    assert pick("poly-sinc-XTR") is filters[1]
    assert pick("poly-sinc-xtr") is filters[0]
    assert pick("POLY-SINC-XTR-MP") is filters[2]
    assert pick("xtr-mp") is filters[2]


def test_hqplayer_picked_again_during_a_build_says_what_it_is_with_its_first_answer(
        fake, output, monkeypatch):
    """An attach during a build asks HQPlayer nothing; what it says of
    itself (GetInfo) comes with the poller's first answer after it."""
    mgr, b = output
    fake.build("SetFilter", 1.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    b.shutdown()
    again = _attach(mgr)
    try:
        assert again._info == {}
        assert _wait(lambda: again._info.get("engine") == "6.2.3", timeout=10)
    finally:
        again.shutdown()


def test_a_start_left_to_a_backend_detached_before_it_goes_is_dropped_quietly(fake, play_route,
                                                                            monkeypatch, caplog):
    """The output switched away between a replace's commit and its start:
    the play route answers what it committed, and the start is dropped —
    logged, never a 503 for a queue that did change."""
    import logging
    mgr, b, play, rotations = play_route
    changed = b.queue_changed

    def detach_after(kind, *, play=False, start=None):
        changed(kind, play=play, start=start)
        if kind == "replace":
            b.shutdown()
    monkeypatch.setattr(b, "queue_changed", detach_after)
    caplog.set_level(logging.INFO)
    fake.commands.clear()
    assert play()["ok"]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-9"]
    assert "Play" not in [c for c, _ in fake.commands]
    assert "HQPlayer's start not sent: HQPlayer was detached from playback" in caplog.text


# -- The connection per request (2026-10-12) ---------------------------------------
# Each request takes the link's one connection for itself; after a command
# a silence may follow it passes to the sequence's next request or to a
# Status the link holds itself; a silence no build of ours explains ends
# the sequence that met it; a Stop's teardown is no build.


def _status_answers(fake, monkeypatch) -> list:
    """When each <Status/> was answered, from here on."""
    times = []
    real = fake._dispatch

    def dispatch(cmd, attrs):
        if cmd == "Status":
            times.append(time.monotonic())
        return real(cmd, attrs)
    monkeypatch.setattr(fake, "_dispatch", dispatch)
    return times


def test_the_poller_answers_between_the_adds_of_a_long_append(fake, output, monkeypatch):
    """I1: each request takes the connection for itself — while 80 tracks
    are appended the poller is silent no longer than one request plus its
    period: a question goes between the requests of a command sequence."""
    mgr, b = output
    fake.service["PlaylistAdd"] = 0.04                   # 80 adds: over three seconds
    answers = _status_answers(fake, monkeypatch)
    t0 = time.monotonic()
    assert mgr.append([_item(f"E:/Music/B/{i:02d}.flac", 100 + i) for i in range(80)]) == 80
    t1 = time.monotonic()
    assert t1 - t0 > 2.5
    during = [t for t in answers if t0 <= t <= t1]
    gaps = [later - earlier for earlier, later in zip([t0] + during, during + [t1])]
    assert max(gaps) < 1.0 + 0.5, gaps                   # the period, one add, slack


def _screen(monkeypatch):
    """The HQPlayer screen's route with its database reads answered here."""
    import hqp_library
    from routers import hqplayer as hqp_router
    from routers import settings as settings_router
    monkeypatch.setattr(hqp_library, "endpoint_by_address", lambda host, port: None)
    monkeypatch.setattr(settings_router, "_hqp_library_state", lambda: {})
    monkeypatch.setattr(hqp_router, "_load_favorites", lambda: [])
    return hqp_router


def test_a_pause_during_the_hqplayer_screens_read_waits_one_question(fake, output, monkeypatch):
    """I1: the HQPlayer screen's nine questions take the connection one at
    a time — a Pause sent while it reads waits for one of them, never
    for the block."""
    hqp_router = _screen(monkeypatch)
    mgr, b = output
    for q in ("GetInfo", "State", "GetModes", "GetRates", "GetFilters", "GetShapers",
              "MatrixListProfiles", "Status", "VolumeRange"):
        fake.service[q] = 0.3
    before = len(fake.arrivals)
    reading = threading.Thread(target=hqp_router.get_state, kwargs={"dsp": True}, daemon=True)
    reading.start()
    assert _wait(lambda: "GetInfo" in [c for _, c in fake.arrivals[before:]], timeout=5)
    t0 = time.monotonic()
    assert b.pause()
    waited = time.monotonic() - t0
    reading.join(10)
    assert waited < 0.3 + 0.3, waited                    # behind one question, never nine


def test_each_thread_reads_the_refusal_of_its_own_request(fake):
    """What a request came to is the thread's that sent it, read in the same
    call — a question answered on another thread between a refused command
    and the reading of its refusal leaves the refusal as it was."""
    link = _link()
    fake.replies["Pause"] = '<Pause result="Error">Nothing to pause</Pause>'
    sent, asked = threading.Event(), threading.Event()
    seen = {}

    def command():
        with link.command("transport"):
            seen["ok"] = link.client.pause()
            sent.set()
            seen["between"] = asked.wait(2)          # the question went meanwhile
            seen["why"] = link.client.refusal()
    def question():
        with link.asking() as c:
            seen["answered"] = c.get_status() is not None
        asked.set()
    t = threading.Thread(target=command, daemon=True)
    t.start()
    assert sent.wait(5)
    q = threading.Thread(target=question, daemon=True)  # its turn may never come
    q.start()
    t.join(5)
    q.join(5)
    assert seen == {"ok": False, "between": True, "why": "Nothing to pause", "answered": True}


def test_a_silence_ends_the_sequence_that_met_it(fake, monkeypatch):
    """I1: a request HQPlayer leaves unanswered, with no build of ours behind
    the silence, ends its sequence — the rest is refused at once, never
    dialled again into the same silence."""
    monkeypatch.setattr(hl, "COMMAND_WAIT_S", 0.5)
    link = _link()
    fake.silence(30)
    t0 = time.monotonic()
    with pytest.raises(hl.NotAnswering):
        with link.command("rebuild"):
            for i in range(6):
                hb._add_one(link.client, f"http://127.0.0.1:1/file/t{i}")
    assert time.monotonic() - t0 < 2                     # one wait, not six
    assert [c for _, c in fake.arrivals] == ["PlaylistAdd"]


def test_a_question_is_stamped_when_its_bytes_go_not_while_it_waits_for_the_connection(
        fake, wall_step):
    """A status asked while another thread's request holds the connection is
    stamped as it is sent, after that request — the moment HQPlayer was
    asked, which orders it exactly against a command another thread sends.
    The client stamps it on the monotonic clock (B-272), the one the fake's
    wire is stamped on: a step of the wall clock between the two requests
    (the lab VM's time sync, B-261) moves neither."""
    link = _link()
    fake.service["State"] = 0.6

    def hold():
        with link.asking() as c:
            c.get_state()

    other = threading.Thread(target=hold)
    other.start()
    assert _wait(lambda: "State" in [c for _, c in fake.arrivals], 2.0)
    wall_step()
    with link.asking() as c:
        assert c.get_status() is not None
        sent = c.sent_at
    other.join(2.0)
    # on the fake's wire: after the State it waited behind was answered, before the fake had the Status
    answered = next(t for t, _, what, c in fake.wire if what == "out" and c == "State")
    arrived = next(t for t, _, what, c in fake.wire if what == "in" and c == "Status" and t > answered)
    assert answered <= sent <= arrived


def test_the_hqplayer_screen_stops_at_its_first_silence(fake, monkeypatch):
    """I1: the HQPlayer screen's questions are one block — the first one
    HQPlayer leaves unanswered ends it, within one wait, far inside the
    assistant's 30 s."""
    hqp_router = _screen(monkeypatch)
    monkeypatch.setattr(hl, "COMMAND_WAIT_S", 0.5)
    _link()
    fake.silence(30)
    t0 = time.monotonic()
    out = hqp_router.get_state(dsp=True)
    assert time.monotonic() - t0 < 1.5
    assert out["error"] == hl.NOT_ANSWERING
    assert len(fake.arrivals) == 1


def test_a_change_of_three_knobs_goes_whole_through_a_build_after_the_first(fake, output):
    """The Status change_dsp holds between its knobs is the build's watch, never a silence that ends the sequence — a change
    of three knobs whose first sets off a build sends all three."""
    fake.build("SetRate", 1.0)                           # the first knob in DSP_KNOBS' order
    out = hb.change_dsp({"rate": 3, "filter": "f57", "filter1x": "f57", "shaper": "s2"})
    assert out["building"] is not None
    assert _wait(lambda: _link().build.last_change is not None)
    assert [c for c, _ in fake.commands if c.startswith("Set")] == ["SetRate", "SetFilter",
                                                                   "SetShaping"]
    assert _link().build.last_change["failed"] == {}


def test_a_play_that_builds_after_its_answer_meets_the_links_held_status(fake, output,
                                                                        monkeypatch):
    """I1: a replace whose Play HQPlayer answers before its build —
    the connection passes to a Status the link holds itself, watched: the
    poller never meets the silence nor drops its connection, it says
    "building" from the watch, and the held Status ends the build."""
    mgr, b = output
    _quick_polls(monkeypatch)
    buildings, quiet = _seen(mgr, "building"), _seen(mgr, "not_answering")
    fake.build("Play", 2.0)                              # answered, then silent
    connections = _link().client.connections
    mgr.replace_queue([_item(f"E:/Music/C/0{i}.flac", 200 + i) for i in range(1, 4)], play=True)
    assert _wait(lambda: any(buildings), timeout=5)
    assert _wait(lambda: _link().build.state is None
                 and mgr._latest_status.get("state") == "playing", timeout=10)
    assert not any(quiet)
    assert _link().client.connections == connections     # no question timed out on it
    after = [c for _, c in fake.arrivals]
    assert after[after.index("Play") + 1] == "Status"    # the silence fell on the link's own


def test_a_set_whose_next_item_is_superseded_leaves_its_silence_to_the_links_status(
        fake, output, monkeypatch):
    """I1, I3: the change's own held Status is dropped — a newer DSP
    change came first — so the connection goes to the link's held Status,
    and the build's silence falls on it, watched, never on the poller; the
    knob still to go is not sent."""
    mgr, b = output
    _quick_polls(monkeypatch)
    link = _link()
    quiet = _seen(mgr, "not_answering")
    fake.build("SetFilter", 2.0)                         # answered, then silent

    def superseding(f, conn, what, command):
        if what == "out" and command == "SetFilter":
            link.accept("dsp")                           # the rest of this change goes
    fake.on_wire = superseding
    out = hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s2"})
    assert out["failed"]["shaper"] == "not sent: a newer DSP change came first", out
    assert _wait(lambda: link.build.state is not None, timeout=3)
    after = [c for _, c in fake.arrivals]
    assert after[after.index("SetFilter") + 1] == "Status"
    assert _wait(lambda: link.build.state is None, timeout=10)
    assert "SetShaping" not in [c for _, c in fake.arrivals]
    assert not any(quiet)


@pytest.mark.parametrize("answer", ["last", "first"])
def test_a_stops_silence_meets_no_question_and_never_says_building(fake, output, monkeypatch,
                                                                    answer):
    """I1, I9: a Stop's teardown (3.5 s in SDM) is a short
    silence, never a build. Answered at its end or at once, no question
    meets it, the status never says building, and a Play pressed meanwhile
    goes once it is over."""
    mgr, b = output
    _quick_polls(monkeypatch)
    buildings, quiet = _seen(mgr, "building"), _seen(mgr, "not_answering")
    fake.build("Stop", 3.5, answer=answer)
    stopping = threading.Thread(target=b.stop, daemon=True)
    stopping.start()
    assert _wait(lambda: fake.silences, timeout=3)       # inside the teardown
    assert b.play()                                      # waited for it, never refused
    stopping.join(10)
    assert not any(buildings) and not any(quiet)
    assert fake.sent_into_silence() == []
    assert fake.into_silence.count("Status") <= 1


def test_the_fake_says_what_arrived_in_its_silence_whatever_the_wall_clock_does():
    """B-261: the lab VM's time sync stepped its wall clock back 1.3 s every
    32 s, and the fake judged "arrived in the silence" afterwards, by wall
    stamps — a command sent into a silence read as one before it, one after
    it as one inside. Said as each arrives, on the clock the silence ends
    on, a step moves nothing."""
    class Stepped:
        back = 0.0

        def __getattr__(self, name):
            return getattr(time, name)

        def time(self):
            return time.time() - self.back

    fake = FakeHqp()
    fake.clock = clock = Stepped()
    try:
        fake.build("Stop", 0.3)                              # answered, then silent
        with socket.create_connection(("127.0.0.1", fake.port), timeout=5) as sock:
            answers = sock.makefile("rb")

            def say(xml):
                sock.sendall(xml.encode())
                return answers.readline()
            assert say("<Stop/>")
            clock.back = 1.3                                 # the time sync's step
            assert say("<Pause/>")                           # into the silence, answered after it
            assert say("<Play/>")
        assert fake.sent_into_silence() == ["Pause"]
    finally:
        fake.close()


def test_a_stop_unanswered_past_its_wait_is_hqplayer_not_answering(fake, output, monkeypatch):
    """I9: a short silence past STOP_ANSWER_S is HQPlayer not
    answering — said at once, never building — and a Play is refused with
    that line until HQPlayer answers again."""
    mgr, b = output
    _quick_polls(monkeypatch)
    monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)
    _link().client.waits.update(hl._command_waits())
    quiet, buildings = _seen(mgr, "not_answering"), _seen(mgr, "building")
    fake.build("Stop", 3.0, answer="last")
    assert not b.stop()                                  # unanswered within its wait
    assert _wait(lambda: any(quiet), timeout=3)
    with pytest.raises(hl.NotAnswering, match=hl.NOT_ANSWERING):
        b.play()
    assert not any(buildings)
    assert _wait(lambda: _link().silent_since is None, timeout=10)    # its next answer ends it
    assert b.play()


def test_an_intent_accepted_while_its_request_connects_drops_it(fake, monkeypatch):
    """I3: the item a request serves is checked once its connection is
    made, right before the bytes go — a newer intent accepted while it
    connects drops it."""
    import hqplayer_client
    link = _link()
    start = link.item("start", link.accept("queue"))
    real = hqplayer_client.connect_address

    def connecting(host):
        link.accept("transport")                         # a Pause lands while it connects
        return real(host)
    monkeypatch.setattr(hqplayer_client, "connect_address", connecting)
    with pytest.raises(hl.Dropped, match="a newer request came first"):
        with link.command(item=start):
            link.client.play()
    assert "Play" not in [c for _, c in fake.arrivals]


def test_the_node_stop_during_a_connect_sends_nothing(fake, monkeypatch):
    """I5: the node stop landing while a request connects — the connection
    made is closed, and nothing is sent after the stop."""
    import hqplayer_client
    link = _link()
    real = hqplayer_client.connect_address

    def connecting(host):
        hl.close_all("the node is stopping")
        return real(host)
    monkeypatch.setattr(hqplayer_client, "connect_address", connecting)
    with pytest.raises(hl.Dropped, match="the node is stopping"):
        with link.asking() as c:
            c.get_status()
    assert fake.arrivals == []
    assert link.client.socket is None


def test_a_socket_closed_under_the_link_is_replaced_never_raised(fake):
    """A socket closed under the link — a close racing a request, or
    a descriptor select cannot take — is found by a peek that needs no
    select, and replaced: never a ValueError."""
    link = _link()
    with link.asking() as c:        # one block: a link nothing drives keeps no socket past it (Q10)
        assert c.get_status() is not None
        link.client.socket.close()                       # closed, still the client's
        assert c.get_status() is not None


def test_choosing_another_hqplayer_leaves_a_library_read_of_a_third_alone(fake, monkeypatch):
    """Choosing HQPlayer B retires the link of the HQPlayer chosen
    before — never another box's whose library is being read."""
    box, other = FakeHqp(), FakeHqp()
    try:
        _link()                                          # the HQPlayer chosen: the fake
        reading = hl.link_for("127.0.0.1", box.port)
        box.silence(1.0)
        result = {}

        def read():
            try:
                result["line"] = reading.ask_raw("<LibraryGet/>", 5)
            except OSError as e:
                result["error"] = e
        t = threading.Thread(target=read, daemon=True)
        t.start()
        assert _wait(lambda: any(c == "LibraryGet" for _, c in box.arrivals), timeout=3)
        monkeypatch.setattr(settings, "hqplayer_port", other.port)
        hl.choose("127.0.0.1", other.port)
        t.join(5)
        assert "line" in result, result
        assert reading.state == "open"
    finally:
        box.close()
        other.close()


def test_the_link_dials_the_alias_chosen_last(fake, monkeypatch):
    """One HQPlayer under two aliases is one link, and it dials the alias
    the owner chose last — on a Docker node the host's address replaces a
    loopback that reaches nothing in the container."""
    import auth_hmac
    import hqplayer_client
    monkeypatch.setattr(auth_hmac, "is_own_address",
                        lambda h: (h or "").lower() in ("nowhere.alias", "127.0.0.1", "localhost"))
    real = hqplayer_client.connect_address
    # An IPv6 address for an IPv4 socket: refused at once, as a loopback
    # that leads nowhere would be
    monkeypatch.setattr(hqplayer_client, "connect_address",
                        lambda h: "::1" if h == "nowhere.alias" else real(h))
    monkeypatch.setattr(settings, "hqplayer_host", "nowhere.alias")
    first = hl.selected()
    with pytest.raises(ConnectionError):
        with first.asking() as c:
            c.get_status()
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    chosen = hl.choose("127.0.0.1", fake.port)
    assert chosen is first                               # one HQPlayer, one link
    with chosen.asking() as c:
        assert c.get_status() is not None


def test_an_answer_to_any_request_ends_an_unfinished_build(fake, monkeypatch):
    """I9: a build HQPlayer did not finish ends with its next answer to any
    request — the HQPlayer screen's, a library read's — not only the
    poller's, which runs only while HQPlayer is the output."""
    _limit(monkeypatch, 0.5)
    link = _link()
    fake.build("SetFilter", 1.5, answer="last")          # its own answer held past the limit
    with link.command("dsp"):
        assert not link.client.set_filter(1)
    assert link.build.state is not None and link.build.state.get("unfinished")
    assert _wait(lambda: fake.clock.monotonic() > fake._silent_until, timeout=3)
    with link.asking() as c:
        assert c.get_info() is not None
    assert link.build.state is None


def test_the_scan_lists_a_busy_hqplayer_as_answering(monkeypatch):
    """The scan asks each HQPlayer it found through its link; refused
    because it builds or is lent, it is busy, not gone — listed with control
    and its row, never as answering discovery only."""
    import asyncio

    import async_upnp_client.search as search
    import hqp_library
    import tls_gen
    from routers import player
    from routers import settings as settings_router

    async def no_search(*a, **k):
        return None

    async def sweep(found, found_hqp, course):
        found_hqp["192.0.2.7"] = {"name": "box", "product": "Signalyst HQPlayer Embedded 6"}

    def building(host, port):
        raise hl.Building(hl.HqpLink(("box", port), host, port),
                          {"since": 0, "command": "SetFilter", "silent": True})
    monkeypatch.setattr(search, "async_search", no_search)
    monkeypatch.setattr(player, "_unicast_sweep", sweep)
    monkeypatch.setattr(tls_gen, "detect_private_host_ips", lambda: [])
    monkeypatch.setattr(hqp_library, "resolve_endpoint", building)
    monkeypatch.setattr(hqp_library, "endpoint_by_address", lambda host, port: {"id": 9})
    monkeypatch.setattr(player, "_dlna_pins", lambda: {})
    monkeypatch.setattr(player, "_hqplayer_entries", lambda: [])
    monkeypatch.setattr(player, "_hqp_discovered", {})
    monkeypatch.setattr(player, "_dlna_reached", None)
    monkeypatch.setattr(player, "_hqp_scanned", False)
    monkeypatch.setattr(player, "_scan_said", {"boot": "test", "seq": 0, "running": None, "last": None})
    monkeypatch.setattr(settings_router, "_read", lambda key, *a, **k: None)
    asyncio.run(player._scan_run())
    entry = player._hqp_discovered[("192.0.2.7", 4321)]
    assert entry["control"] is True and entry["endpoint_id"] == 9


def test_a_lent_link_sends_nothing(fake):
    """I1: while the benchmark holds the output its link sends nothing — no
    command, no question."""
    link = _link()
    link.lend()
    with pytest.raises(hl.Dropped, match="lent"):
        with link.asking() as c:
            c.get_status()
    with pytest.raises(hl.Dropped, match="lent"):
        with link.command("transport"):
            link.client.play()
    assert fake.arrivals == []
    link.reclaim()
    with link.asking() as c:
        assert c.get_status() is not None


def test_a_request_waiting_its_turn_is_dropped_once_the_link_is_lent(fake):
    """The link's state is checked while a request waits for the connection,
    not only before: the benchmark's hold lands while it waits, and it never
    goes."""
    link = _link()
    fake.service["GetInfo"] = 2.0
    results = {}

    def ask(name, question):
        try:
            with link.asking() as c:
                results[name] = question(c)
        except hl.Dropped as e:
            results[name] = e
    first = threading.Thread(target=ask, args=("first", lambda c: c.get_info()), daemon=True)
    first.start()
    assert _wait(lambda: any(c == "GetInfo" for _, c in fake.arrivals), timeout=3)
    second = threading.Thread(target=ask, args=("second", lambda c: c.get_status()), daemon=True)
    second.start()
    assert _wait(lambda: len(link._waiting) == 1, timeout=3)   # its turn behind the GetInfo
    lending = threading.Thread(target=link.lend, daemon=True)
    lending.start()
    # dropped while it waits — before the GetInfo it waits behind is answered
    assert _wait(lambda: "second" in results, timeout=1.5) and "first" not in results
    first.join(5)
    second.join(5)
    lending.join(5)
    assert results["first"] is not None and not isinstance(results["first"], Exception)
    assert isinstance(results["second"], hl.Dropped)
    assert [c for _, c in fake.arrivals] == ["GetInfo"]
    link.reclaim()


def test_close_releases_work_waiting_a_build_out_at_once(fake, monkeypatch):
    """I5: the node stop wakes background work waiting a build out: it gives up
    with the stop's reason within a moment, never at the build's end."""
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    link = _link()
    fake.build("SetFilter", 30, answer="last")           # its own answer held for long

    def changing():
        with link.command("dsp"):
            link.client.set_filter(1)           # its read ends with the close
    threading.Thread(target=changing, daemon=True).start()
    assert _wait(lambda: link.build.state is not None, timeout=3)
    gave_up = {}
    waits = threading.Event()
    wait = link.build._changed.wait

    def watched(timeout=None):
        waits.set()
        return wait(timeout)
    monkeypatch.setattr(link.build._changed, "wait", watched)

    def waiting():
        gave_up["why"] = link.build.wait_out()
    t = threading.Thread(target=waiting, daemon=True)
    t.start()
    assert waits.wait(3)                                 # inside wait_out's wait
    t0 = time.monotonic()
    hl.close_all("the node is stopping")
    t.join(5)
    assert time.monotonic() - t0 < 2
    assert isinstance(gave_up["why"], hl.GaveUp) and "the node is stopping" in str(gave_up["why"])


# -- The mirror and the switch-away Stop (2026-10-12) --------------------------------
# One state for what HQPlayer's playlist is to the queue (in step, a tail
# mirror, lost, drifted); what HQPlayer refuses leaves the queue only when it
# took the rest of the batch; a play press on a playlist that is no mirror
# rebuilds it; the Stop a switch away owes is judged on what HQPlayer was
# given, and waits for an HQPlayer that is silent.


class _Away:
    """The output switched to: it takes every command and plays nothing."""
    id, label = "browser", "elsewhere"

    def __init__(self, emit, queue):
        pass

    def start(self):
        pass

    def shutdown(self):
        pass

    def release(self):
        return None

    def healthy(self):
        return True

    def reachable(self, waiting=None):
        return True

    def resume_at(self, index, position=0.0):
        pass

    def queue_replace(self, items, *, play, start=None):
        return list(items)

    def queue_append(self, items):
        return list(items)

    def queue_insert_next(self, items, anchor_index):
        return list(items), anchor_index

    def queue_changed(self, kind, *, play=False, start=None):
        pass

    def queue_start(self):
        pass

    @contextmanager
    def mutation(self):
        yield

    def lose_mirror(self, why):
        pass


def _away(monkeypatch, fake):
    """The output can be switched to `_Away`, its settings kept in memory."""
    from playback import browser_backend
    monkeypatch.setattr(browser_backend, "BrowserBackend", _Away)
    _picker(monkeypatch, fake)


def _stopped(mgr, fake):
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped")


def test_one_refused_file_with_the_mirror_lost_costs_one_handover_not_a_loop(fake, output,
                                                                             monkeypatch):
    """HQPlayer back and stopped with one file of the queue it cannot open:
    it gets the queue once — the refused file a gap of it, in the queue
    still and named — never an endless round of Stop, clear and re-adds."""
    mgr, b = output
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    _stopped(mgr, fake)
    fake.refuse.add("A/02.flac")
    n = len(fake.commands)
    fake.restart()                                   # back empty and stopped
    playback_clocks.passes(4.0)                                  # what a loop would send meanwhile
    adds = [c for c, _ in fake.commands[n:] if c == "PlaylistAdd"]
    assert len(adds) == 3, len(adds)                 # one hand-over, the refused file once
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac"]
    assert [t.get("gap") for t in mgr.playlist()["tracks"]] == [None, hb.REFUSED_HERE, None]


@pytest.mark.parametrize("kept", [False, True], ids=["back empty", "its playlist kept"])
@pytest.mark.parametrize("slot", [1, 3])
def test_a_restart_of_hqplayer_under_a_listen_is_no_skip_and_no_end_of_the_queue(fake, output, listens,
                                                                                  monkeypatch, slot, kept):
    """B-286: HQPlayer restarted under the listen — the person's Restart on
    its screen, the node's of a wedged HQPlayer, a crash — was said
    `stopped`, and every reader took it as the person's Stop: the listen
    written as a skip at its second, and under the last slot the session
    archived as the queue's end. Its statuses are marked `restarted` until
    it holds the queue again: the listen is held, and the archive takes no
    end. The person's Play after it plays the queue from its top (the
    hand-over kept no spot): the listen's own track goes on with it — one
    listen — and another track ends it at its seconds, no skip."""
    from playback import manager as manager_mod
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    if slot != 1:
        with fake._lock:
            fake.track, fake.position = slot, 41.0
        assert _wait(lambda: mgr._latest_status.get("track_index") == slot
                     and mgr._latest_status.get("state") == "playing")
    writes, _ = listens
    assert tracker.written(10)
    del writes[:]                       # slot 3: the listen of slot 1 that moving there ended
    archived = []
    monkeypatch.setattr(manager_mod.sessions, "close_active_session",
                        lambda q, ended=None: archived.append(len(q)))
    started = tracker._play_session.started_at
    fake.restart(playlist_kept=kept)
    assert _poked(b, lambda: mgr._latest_status.get("state") == "stopped")
    _settled(fake)
    assert tracker.written(10) and writes == [] and archived == []
    assert tracker._play_session.track_id == f"track-{slot}"           # held
    _quick(player_router.play)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("position", 0) > 0)
    _settled(fake)
    assert mgr._latest_status["track_index"] == 1 and tracker._play_session.track_id == "track-1"
    assert tracker.written(10) and archived == []
    if slot == 1:
        assert writes == [] and tracker._play_session.started_at == started
    else:
        assert [(p["tid"], p["dur"], p["comp"], p["skip"]) for _, p in writes] == [
            ("track-3", 42.0, False, False)]


@pytest.mark.parametrize("back", ["playing on", "stopped, its playlist gone"])
def test_hqplayer_away_past_the_threshold_mid_track_writes_no_skip_and_a_play_that_sounded_on_is_one_listen(
        fake, output, listens, monkeypatch, back):
    """HQPlayer away under the listen past the poller's failure threshold
    (said `disconnected`, which never reaches the play tracker): the listen
    stays open through the outage, and HQPlayer's return judges it, marked
    `restarted` (its refused connections moved the losses). Back playing the
    same track on — a blip its audio rode through — it is the same listen,
    its seconds HQPlayer's position, never the outage's wall time. Back
    stopped, its playlist gone, the listen is held, and the person's Play
    from the top goes on with it: no skip either way — a listen ends as a
    skip only by the person's act (B-286)."""
    mgr, b = output
    _quick_polls(monkeypatch)
    writes, _ = listens
    player_router = _routes_on(monkeypatch, mgr)
    states = _seen(mgr, "state")
    started = tracker._play_session.started_at
    playlist = list(fake.playlist)
    fake.close()                                     # away: the port refuses
    assert _wait(lambda: "disconnected" in states, timeout=15)
    assert tracker.written(10) and writes == [] and tracker._play_session.started_at == started
    if back == "playing on":
        with fake._lock:
            fake.playlist = playlist
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 90.0
    fake.come_back()
    if back == "playing on":
        assert _poked(b, lambda: mgr._latest_status.get("state") == "playing"
                      and mgr._latest_status.get("position", 0) >= 90)
    else:
        assert _poked(b, lambda: states[-1] == "stopped")
        _settled(fake)
        assert tracker.written(10) and writes == [] and tracker._play_session.track_id == "track-1"
        _quick(player_router.play)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("position", 0) > 0)
    _settled(fake)
    assert tracker.written(10) and writes == []
    assert tracker._play_session.track_id == "track-1" and tracker._play_session.started_at == started
    # Its seconds: the furthest position HQPlayer said, whatever the wall did
    assert tracker._play_session.max_position == max(42.0, mgr._latest_status["position"])


def test_a_question_that_times_out_is_no_return_of_hqplayer(fake, output):
    """A reconnect of our own after a question went unanswered is no
    return of HQPlayer — an edit made in its own window stays as it was,
    never overwritten by a re-mirror."""
    mgr, b = output
    _stopped(mgr, fake)
    with fake._lock:
        fake.playlist.append("file:///Elsewhere/theirs.flac")    # an edit in HQPlayer's window
    n = len(fake.commands)
    fake.silence(1.0)
    with _link().asking() as c:
        assert c.get_info(wait=0.3) is None                       # unanswered: the socket goes
    playback_clocks.passes(3.0)
    assert fake.playlist[-1] == "file:///Elsewhere/theirs.flac"
    assert not [a for c, a in fake.commands[n:] if c == "PlaylistAdd"]


def test_a_lost_mirror_still_owes_the_switch_away_stop(fake, output, monkeypatch):
    """A mirror lost while HQPlayer plays on — an add it did not answer
    — is no health matter: the switch away still stops it."""
    mgr, b = output
    _away(monkeypatch, fake)
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
    n = len(fake.arrivals)
    mgr.activate(None)
    mgr.activate("browser")
    assert _wait(lambda: "Stop" in [c for _, c in fake.arrivals[n:]], timeout=5)
    # The fake logs a command as it arrives and carries it out after: the
    # Stop is waited for until done (red 4 in 30 under one CPU, before)
    assert _wait(lambda: fake.state == int(PlaybackState.STOPPED), timeout=5)


def test_a_tap_on_a_lost_mirror_rebuilds_and_plays_the_queues_track(fake, output, monkeypatch):
    """The mirror lost while HQPlayer plays, a slot removed from the
    queue alone: a tap on the queue's slot 2 rebuilds HQPlayer's playlist and
    plays that slot's track — never the one the person removed."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _picker(monkeypatch, fake)
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
    assert mgr.remove(2)                             # the queue's alone: [1, 3]
    player_router.jump(player_router.JumpRequest(index=2))
    assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                           "file:///E:/Music/A/03.flac"]
                 and fake.state == int(PlaybackState.PLAYING) and fake.track == 2, timeout=10)
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3", timeout=5)


def test_the_switch_away_stop_judges_what_hqplayer_was_given(fake, output, monkeypatch):
    """HQPlayer builds when the output is switched away, and another
    album plays elsewhere before the build ends: the Stop still goes — the
    entry it plays was ours when it was switched away from."""
    mgr, b = output
    _away(monkeypatch, fake)
    fake.build("SetFilter", 1.5, answer="last")
    threading.Thread(target=lambda: hb.change_dsp({"filter": "f57", "filter1x": "f57"}),
                     daemon=True).start()
    assert _wait(lambda: _link().build.state is not None, timeout=3)
    n = len(fake.arrivals)
    mgr.activate(None)
    mgr.activate("browser")
    mgr.replace_queue([_item(f"E:/Music/Y/0{i}.flac", 50 + i) for i in (1, 2)], play=False)
    assert _wait(lambda: any(c == "Stop" for _, c in fake.arrivals[n:]), timeout=8)


@pytest.mark.parametrize("case", ["ours", "theirs", "back", "limit"])
def test_a_switch_away_from_a_silent_hqplayer_owes_its_stop(fake, output, monkeypatch, case):
    """HQPlayer silent with no build of ours when the output
    is switched away. The switch returns within a moment, saying so; once
    HQPlayer answers it stops if it plays ours — exactly once — and is left
    be when it plays another's, when the output came back to it first, or
    when it stayed silent past the limit."""
    from playback.base import PlayerBackend
    mgr, b = output
    _away(monkeypatch, fake)
    _limit(monkeypatch, 3.0)
    if case == "theirs":
        with fake._lock:
            fake.playlist.append("file:///Elsewhere/theirs.flac")
            fake.track = len(fake.playlist)
    fake.silence(6.0 if case == "limit" else 1.6)
    n = len(fake.arrivals)
    t0 = time.monotonic()
    told = mgr.activate(None)
    took = time.monotonic() - t0
    mgr.activate("browser")
    assert took < hl.BUILDING_AFTER_S + 0.4, took    # at once: the Stop stays owed
    assert told == getattr(hl, "STOP_OWED_SILENT", None)
    if case == "back":
        mgr.activate(None)
        mgr.activate("hqplayer")
    playback_clocks.passes(7.5 if case == "limit" else 3.0)
    stops = [c for _, c in fake.arrivals[n:] if c == "Stop"]
    assert len(stops) == (1 if case == "ours" else 0), stops
    assert isinstance(mgr.active, HqpBackend if case == "back" else _Away)
    if case == "back":
        mgr.active.shutdown()


def test_a_switch_away_from_an_answering_hqplayer_stops_it_before_the_new_output(fake, output,
                                                                               monkeypatch):
    """HQPlayer answering — the switch says nothing more, and
    its Stop went before the new output started."""
    mgr, b = output
    _away(monkeypatch, fake)
    order = []
    send = HQPlayerClient._send_command

    def sending(client, xml):
        order.append(xml.split()[0].strip("</>"))
        return send(client, xml)
    monkeypatch.setattr(HQPlayerClient, "_send_command", sending)
    monkeypatch.setattr(_Away, "start", lambda self: order.append("the new output"))
    n = len(fake.arrivals)
    t0 = time.monotonic()
    assert mgr.activate(None) is None
    assert time.monotonic() - t0 < 0.5
    mgr.activate("browser")
    assert "Stop" in order and order.index("Stop") < order.index("the new output"), order
    assert _wait(lambda: [c for _, c in fake.arrivals[n:]].count("Stop") == 1, timeout=3)


def _open_connections(fake) -> set:
    """The connections the fake has open: one that came in and has not closed."""
    with fake._lock:
        wire = list(fake.wire)
    opened, closed = set(), set()
    for _, conn, what, _ in wire:
        (closed if what == "close" else opened).add(conn)
    return opened - closed


@pytest.mark.parametrize("stop_s", [0.0, 1.5])
def test_after_a_switch_away_the_link_keeps_no_connection_once_its_stop_is_answered(fake, output,
                                                                                   monkeypatch, stop_s):
    """HQP-HERE-1 Q10: the master held HQPlayer's control connection open for
    the whole evening after its output moved to the person's phone (HQP-STREAM-
    END-1 §27.8). Switched away from, the link sends its Stop and lets its
    request connection go once that is answered — nothing of this node's
    stays at an HQPlayer it does not play to (the watch of HQPlayer here is
    tests/test_hqp_here_watch.py's)."""
    mgr, b = output
    _away(monkeypatch, fake)
    assert _open_connections(fake)
    if stop_s:
        fake.build("Stop", stop_s, answer="last")   # its teardown answered late: the Stop stays owed
    n = len(fake.arrivals)
    mgr.activate(None)
    mgr.activate("browser")
    assert _wait(lambda: [c for _, c in fake.arrivals[n:]].count("Stop") == 1, timeout=3)
    assert _wait(lambda: not _open_connections(fake), timeout=stop_s + 5)
    assert b._link.client.socket is None


@pytest.mark.hqp_watch
def test_switched_away_the_node_watches_hqplayer_here_and_switched_back_it_does_not(fake, output,
                                                                                  monkeypatch):
    """The real switch drives the watch (PlaybackManager.activate →
    hqp_here.follow): away from HQPlayer here, one subscribed connection and
    nothing else; back on it, none — the output's own status reads it."""
    import hqp_here
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda kind: None)
    monkeypatch.setattr(hqp_here, "_watching", None)
    mgr, b = output
    _away(monkeypatch, fake)
    assert fake.subscribers() == 0
    mgr.activate(None)
    assert fake.subscribers() == 0              # the detach alone dials nothing
    mgr.activate("browser")
    assert _wait(lambda: fake.subscribers() == 1, timeout=3)
    assert _wait(lambda: len(_open_connections(fake)) == 1, timeout=5)
    mgr.activate("hqplayer")
    assert hqp_here._watching is None
    assert _wait(lambda: fake.subscribers() == 0, timeout=3)


@pytest.mark.hqp_watch
def test_a_hold_watches_nothing_and_a_failed_re_attach_after_it_is_watched(fake, output, monkeypatch):
    """A benchmark's lend is HQPlayer here driven by the job: no watch while
    it lasts. HQPlayer not attached again after it (building, silent): the
    node plays to nothing, and HQPlayer here is watched."""
    import hqp_here
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda kind: None)
    monkeypatch.setattr(hqp_here, "_watching", None)
    mgr, b = output
    # with nothing attached the status names the saved output, from the database
    monkeypatch.setattr(settings_router, "_read", lambda key: "hqplayer" if key == "output.type" else None)
    with mgr.hold("benchmark", "The HQPlayer benchmark is running"):
        hqp_here.follow()                       # whatever asks while the job drives it
        assert hqp_here._watching is None and fake.subscribers() == 0

        def refused(*args, **kwargs):
            raise ConnectionError("HQPlayer is not answering")
        monkeypatch.setattr(mgr, "activate", refused)       # the re-attach after the job fails
    assert mgr.active is None and mgr.held is None
    assert _wait(lambda: fake.subscribers() == 1, timeout=3)
    hqp_here._watching.link.unwatch(hqp_here._watching)


def test_a_reorder_on_a_lost_mirror_is_the_queues_alone(fake, output, monkeypatch):
    """A playlist that is no mirror is not edited by the queue's
    indices: the new order is the queue's alone, and the entry HQPlayer
    plays is never removed from under it."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
    n = len(fake.commands)
    player_router.reorder(player_router.ReorderRequest(order=["track-1", "track-3", "track-2"]))
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3", "track-2"]
    assert [c for c, _ in fake.commands[n:] if c in ("PlaylistRemove", "PlaylistAdd")] == []
    assert (fake.state, fake.track) == (int(PlaybackState.PLAYING), 1)


def test_an_attach_inside_a_replace_loses_no_mirror(fake, output, monkeypatch):
    """The play gate re-attaching a stopped HQPlayer inside a replace
    takes the queue lock first: the attach mirrors the queue with no
    mutation in flight — no race to guard, no mirror lost for nothing."""
    mgr, b = output
    _picker(monkeypatch, fake)
    _stopped(mgr, fake)                              # the attach mirrors the queue
    b._gone = True                                   # the play gate re-attaches it
    added, _ = mgr.replace_queue([_item("E:/Music/B/01.flac", 11),
                                  _item("E:/Music/B/02.flac", 12)], play=True)
    try:
        assert added == 2 and mgr.active is not b
        assert mgr.active.mirror_losses == 0
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/B/01.flac",
                                               "file:///E:/Music/B/02.flac"])
    finally:
        mgr.active.shutdown()


def test_re_picking_the_hqplayer_driven_lets_its_dsp_change_finish(fake, output, monkeypatch):
    """The HQPlayer already driven picked again stays the output as it
    is — the knob its build held back still goes."""
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    fake.build("SetFilter", 1.5)                     # answered, then silent
    hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s2"})
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake.port})
    assert _wait(lambda: any(c == "SetShaping" for c, _ in fake.commands), timeout=8)
    assert mgr.active is b


def test_all_files_refused_at_an_attach_keep_the_queue_and_the_next_play_hands_it_over(
        fake, monkeypatch):
    """HQPlayer refusing every file it is handed at an attach —
    the disk unreachable — is no reason to empty the queue: it stays whole,
    no slot of it a gap, the mirror lost through the canary's first verdict
    over the empty playlist, and the next Play hands it over again."""
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    mgr.queue.replace([_item(f"E:/Music/R/{i:03d}.flac", 100 + i) for i in range(80)])
    fake.refuse.add("E:/Music/R/")
    judged = _canary_judged(monkeypatch)
    b = _attach(mgr)
    try:
        assert len(mgr.queue) == 80 and fake.playlist == []
        assert _wait(lambda: judged)                 # the poller's first answer: the canary
        assert b._mirror == "lost"
        assert not any(t.get("gap") for t in mgr.playlist()["tracks"])
        fake.refuse.clear()                          # the disk is back
        assert b.play()
        assert _wait(lambda: len(fake.playlist) == 80
                     and fake.state == int(PlaybackState.PLAYING), timeout=10)
    finally:
        b.shutdown()


def test_two_files_refused_of_eighty_at_a_replace_are_gaps_and_hqplayer_holds_78(fake, output):
    """What HQPlayer refuses of a batch it took the rest of stays in the
    queue, a gap of this HQPlayer named in the playlist: the queue all 80,
    HQPlayer the other 78 in order, one notice for the batch."""
    mgr, b = output
    items = [_item(f"E:/Music/R/{i:03d}.flac", 100 + i) for i in range(80)]
    fake.refuse.update({"R/017.flac", "R/049.flac"})
    added, _ = mgr.replace_queue(items, play=False)
    assert added == 80 and mgr.queue.snapshot() == items
    assert fake.playlist == [f"file:///E:/Music/R/{i:03d}.flac" for i in range(80)
                             if i not in (17, 49)]
    assert [i for i, t in enumerate(mgr.playlist()["tracks"])
            if t.get("gap") == hb.REFUSED_HERE] == [17, 49]
    assert b._mirror == "step"
    notice = diag.refused()
    assert notice["count"] == 2 and notice["total"] == 80


def test_a_replace_refused_whole_changes_nothing_and_play_gives_the_queue_back(fake, output):
    """A replace HQPlayer refused whole commits nothing — the
    queue, the resume spot and history as they were — and is answered in
    HQPlayer's words; since its Stop went (a file HQPlayer refuses clears
    nothing) the mirror is lost: the next Play gives HQPlayer the queue as
    it was, starting at the spot."""
    from playback.manager import QueueRefused
    mgr, b = output
    b.stop()
    _stopped(mgr, fake)
    before = mgr.queue.snapshot()
    b._set_spot(before[1], 30)
    rotated = []
    fake.refuse.add("E:/Music/Z/")
    with pytest.raises(QueueRefused, match="HQPlayer refused all 3 tracks of a new queue"):
        mgr.replace_queue([_item(f"E:/Music/Z/0{i}.flac", 70 + i) for i in (1, 2, 3)],
                          play=True, archive=lambda: rotated.append(True))
    assert rotated == [] and mgr.queue.snapshot() == before
    assert b._spot_at() == (2, 30)
    fake.commands.clear()
    assert b.play()
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
                 and fake.state == int(PlaybackState.PLAYING)
                 and any(c == "Seek" for c, _ in fake.commands), timeout=10)     # SelectTrack plays; its Seek follows
    assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek")][:2] == [
        ("SelectTrack", {"index": "2"}), ("Seek", {"position": "30"})]


def test_an_append_of_two_refused_whole_leaves_the_queue_and_the_mirror(fake, output):
    """A person's append HQPlayer refused whole — it took
    nothing — leaves the queue as it was, and the mirror whole."""
    mgr, b = output
    fake.refuse.add("E:/Music/B/")
    assert mgr.append([_item("E:/Music/B/01.flac", 11), _item("E:/Music/B/02.flac", 12)]) == 0
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert b._mirror == "step" and len(fake.playlist) == 3


def test_a_loss_while_the_canary_reads_is_not_undone_by_its_stale_verdict(fake, output,
                                                                          monkeypatch):
    """The canary judges HQPlayer's playlist with the mirror's state it read
    it with: a loss landing while it reads — a replace HQPlayer refused
    whole, its Stop gone — is not undone by a stale "in step"."""
    mgr, b = output
    armed = threading.Event()
    get_playlist = HQPlayerClient.get_playlist

    def reading(client, *a, **kw):
        out = get_playlist(client, *a, **kw)
        if armed.is_set() and threading.current_thread().name == "hqp-status-poller":
            armed.clear()
            with fake._lock:
                fake.playlist = []
            b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
        return out
    monkeypatch.setattr(HQPlayerClient, "get_playlist", reading)
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)              # the canary on every tick
    armed.set()
    assert _poked(lambda: b, lambda: not armed.is_set(), timeout=5)
    playback_clocks.passes(1.5)                                               # its next verdicts
    assert b._mirror == "lost"


def _lost_and_stopped(mgr, b, fake):
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer came back with a different playlist (restarted?)", by="refusal")
    fake.service["PlaylistAdd"] = 0.3                # a rebuild that takes its time


def test_a_double_play_during_a_rebuild_is_one_rebuild_and_one_start(fake, output):
    """A play press on a playlist that is no mirror rebuilds it
    in the background, answered at once; a second press while it does joins
    it — one rebuild, one start."""
    mgr, b = output
    _lost_and_stopped(mgr, b, fake)
    fake.commands.clear()
    t0 = time.monotonic()
    assert b.play()
    assert time.monotonic() - t0 < 0.5               # answered at once, "rebuilding"
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING), timeout=10)
    playback_clocks.passes(0.5)
    clears = [a for c, a in fake.commands if c == "PlaylistAdd" and a.get("clear") == "1"]
    starts = [c for c, _ in fake.commands if c in ("SelectTrack", "Play")]
    assert len(clears) == 1 and starts.count("SelectTrack") == 1, (clears, starts)


@pytest.mark.parametrize("when", ["before it begins", "during its adds"])
def test_a_pause_during_a_rebuild_drops_its_start(fake, output, when):
    """A Pause while the play press rebuilds — before the
    rebuild begins (it waits for a queue edit to commit), or while HQPlayer
    takes the queue — supersedes its start: HQPlayer takes the queue, and
    stays stopped."""
    mgr, b = output
    _lost_and_stopped(mgr, b, fake)
    fake.commands.clear()
    if when == "before it begins":
        with mgr._mutate_lock:                       # a queue edit still committing
            assert b.play()
            b.pause()
    else:
        assert b.play()
        assert _wait(lambda: any(c == "PlaylistAdd" for c, _ in fake.commands), timeout=5)
        b.pause()
    assert _wait(lambda: b._pressed is None, timeout=5)
    playback_clocks.passes(0.5)                                  # what a start not dropped would send
    assert [a.get("clear") for c, a in fake.commands if c == "PlaylistAdd"] == ["1", "0", "0"]
    assert fake.state != int(PlaybackState.PLAYING)
    assert "SelectTrack" not in [c for c, _ in fake.commands]


def test_play_on_a_pause_with_the_mirror_lost_only_resumes(fake, output):
    """Play on a pause of our track with the mirror lost
    resumes it — the sound never stops for a rebuild."""
    mgr, b = output
    with fake._lock:
        fake.state = int(PlaybackState.PAUSED)
    assert _wait(lambda: mgr._latest_status.get("state") == "paused")
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
    fake.commands.clear()
    assert b.play()
    playback_clocks.passes(1.0)
    assert "Stop" not in [c for c, _ in fake.commands]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def _tail(mgr, b, fake):
    """A tail mirror: HQPlayer holds entries of its own before and behind
    the one it reads — [1, x, 2, y, 3] while the queue is [1, 2, 3, 4] — and
    plays 2: what lies behind it is replaced, what lies before it stays."""
    mgr.queue.append([_item("E:/Music/A/04.flac", 4)])
    with fake._lock:
        fake.playlist = ["file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac",
                         "file:///E:/Music/A/02.flac", "file:///E:/Music/X/10.flac",
                         "file:///E:/Music/A/03.flac"]
        fake.track, fake.state, fake.position = 3, int(PlaybackState.PLAYING), 10.0
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
    assert _wait(lambda: fake.playlist == [
        "file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac", "file:///E:/Music/A/02.flac",
        "file:///E:/Music/A/03.flac", "file:///E:/Music/A/04.flac"]
        and b._mirror == "tail", timeout=5), (fake.playlist, b._mirror)
    assert fake.track == 3
    fake.commands.clear()


def test_a_removal_of_the_slot_hqplayer_plays_lets_it_play_out(fake, output, listens, monkeypatch):
    """HQPlayer plays the queue's first slot, and the person removes that
    slot — the sheet a moment behind HQPlayer, or the assistant. Nothing
    goes to HQPlayer: the track plays out, the queue already without it, and
    the node knows the entry for its own — the canary, reading at every tick,
    calls nothing an external edit, the listen goes on, Now Playing says no
    other controller plays. Once HQPlayer moves on, the queue's next track
    plays, and its playlist is a tail mirror."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    writes, _ = listens
    fake.commands.clear()
    assert mgr.remove(1, "track-1")
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-2", "track-3"]
    assert "PlaylistRemove" not in [c for c, _ in fake.commands], fake.commands
    assert b._mirror == "tail" and fake.state == int(PlaybackState.PLAYING) and fake.track == 1
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    st = mgr._latest_status
    assert b._mirror == "tail" and st.get("state") == "playing" and not st.get("source"), (b._mirror, st)
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-1"
    assert tracker.written(10)
    assert not [p for sql, p in writes if "INSERT INTO listening_history" in sql]
    fake.end_now()                          # it played out: HQPlayer's own Next
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-2", timeout=8), mgr._latest_status
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    assert b._mirror == "tail" and b._passing is None
    assert "PlaylistRemove" not in [c for c, _ in fake.commands]
    # its listen, whole: written as HQPlayer moved on
    assert tracker.written(10)
    assert [p["tid"] for sql, p in writes if "INSERT INTO listening_history" in sql] == ["track-1"]


def test_a_removal_of_the_slot_hqplayer_pauses_on_sends_nothing(fake, output, monkeypatch):
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", timeout=5)
    fake.commands.clear()
    assert mgr.remove(1, "track-1")
    assert "PlaylistRemove" not in [c for c, _ in fake.commands] and b._mirror == "tail"
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    st = mgr._latest_status
    assert b._mirror == "tail" and st.get("state") == "paused" and not st.get("source"), (b._mirror, st)


def test_a_removal_of_a_slot_hqplayer_does_not_read_goes_to_it(fake, output):
    mgr, b = output
    fake.commands.clear()
    assert mgr.remove(2, "track-2")
    assert "PlaylistRemove" in [c for c, _ in fake.commands] and b._mirror == "step"
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac"]


def test_a_removal_that_reads_no_entry_it_may_go_by_removes_nothing(fake, output, monkeypatch):
    """The removal's own Status says a state the SDK does not name: no
    entry an edit may go by. Nothing is removed from HQPlayer — what it
    plays may be that very slot — the slot leaves the queue alone, and the
    mirror is lost, for HQPlayer to get the queue back."""
    mgr, b = output
    real, caller = HQPlayerClient.get_status, threading.current_thread()

    def unnamed(self, **kw):
        st = real(self, **kw)
        if st is None or threading.current_thread() is not caller:
            return st
        return types.SimpleNamespace(**{**vars(st), "state": PlaybackState(5)})
    monkeypatch.setattr(HQPlayerClient, "get_status", unnamed)
    fake.commands.clear()
    assert mgr.remove(2, "track-2")
    assert "PlaylistRemove" not in [c for c, _ in fake.commands]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3"]
    assert b._mirror == "lost" or b._lost_by == "silence", b._mirror


def test_a_removal_of_the_slot_a_tail_mirror_reads_is_no_external_edit(fake, output, listens, monkeypatch):
    """On a tail mirror HQPlayer plays the queue's second slot, and the
    person removes it: the queue's alone, as before — and the canary no
    longer calls the node's own removal an external edit. Behind the entry
    playing out lies what came after it; once HQPlayer moves on, the tail
    holds."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    _tail(mgr, b, fake)
    assert mgr.remove(2, "track-2")
    assert "PlaylistRemove" not in [c for c, _ in fake.commands]
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    assert b._mirror == "tail" and not mgr._latest_status.get("source"), (b._mirror, mgr._latest_status)
    with fake._lock:                        # HQPlayer's own advance: entry 4, the queue's second slot now
        fake.track, fake.position = 4, 0.0
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3", timeout=5), mgr._latest_status
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    assert b._mirror == "tail" and b._passing is None


_A = "file:///E:/Music/A/0{}.flac"


def _at_slot_2(mgr, b, fake):
    """In step, HQPlayer plays slot 2 of four (its own advance onto it)."""
    assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1
    assert fake.playlist == [_A.format(i) for i in range(1, 5)], fake.playlist
    fake.end_now()                                  # HQPlayer's own Next: entry 2
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-2"
                 and mgr._latest_status.get("state") == "playing", timeout=8), mgr._latest_status
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 2), limit=8)
    assert b._mirror == "step" and fake.track == 2


def _removed_at_slot_2(mgr, b, fake, *, tail=False):
    """HQPlayer plays slot 2 of four — in step, or on a tail mirror — and the
    person removes it: it plays out."""
    _at_slot_2(mgr, b, fake)
    if tail:
        b._move_mirror("tail")
    assert mgr.remove(2, "track-2")
    assert b._mirror == "tail" and b._passing is not None
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 2), limit=8)


@pytest.mark.parametrize("tail", [False, True])
def test_a_second_removal_while_the_first_plays_out_keeps_what_followed_it(fake, output, tail):
    """The second removal counts from the place of the first, playing out:
    HQPlayer drops the very entry, and after the removed track the one that
    followed it plays — never the queue's head again."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake, tail=tail)
    assert mgr.remove(3, "track-4")
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3"]
    assert fake.playlist == [_A.format(i) for i in (1, 2, 3)] and b._mirror == "tail", (
        fake.playlist, b._mirror)
    fake.end_now()                                  # it played out: HQPlayer's own Next
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3", timeout=8), mgr._latest_status


def test_the_reconverge_repairs_behind_a_removal_playing_out_from_its_place(fake, output):
    """The mirror lost while a removed track plays out: HQPlayer gets the
    queue back behind it from its place — what followed it, never the
    queue's head again — a tail mirror still."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    with fake._lock:
        fake.playlist = fake.playlist[:3]           # it lost the last entry
    b.lose_mirror("HQPlayer did not answer an append (test)")
    assert _wait(lambda: fake.playlist == [_A.format(i) for i in (1, 2, 3, 4)]
                 and b._mirror == "tail", timeout=8), (fake.playlist, b._mirror)
    assert fake.track == 2


def test_a_play_next_while_a_removal_plays_out_goes_right_behind_it(fake, output):
    """A play next while a removed track plays out goes right behind it,
    before what followed it — a run that lands track by track, the second
    extending the first, alike — in the queue and in HQPlayer's playlist."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    assert mgr._latest_status.get("plays_out_after") == 1
    first = _item("E:/Music/A/05.flac", 5)
    assert mgr.append([first], position="next") == 1
    assert mgr.append([_item("E:/Music/A/06.flac", 6)], position="next", after=first) == 1
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-5", "track-6", "track-3", "track-4"]
    assert fake.playlist == [_A.format(i) for i in (1, 2, 5, 6, 3, 4)] and fake.track == 2, (
        fake.playlist, fake.track)
    assert b._mirror == "tail"


def test_a_play_next_while_the_queues_first_slot_plays_out_goes_at_its_head(fake, output):
    mgr, b = output
    assert mgr.remove(1, "track-1")
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 2), limit=8)
    assert mgr._latest_status.get("plays_out_after") == 0
    assert mgr.append([_item("E:/Music/A/05.flac", 5)], position="next") == 1
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-5", "track-2", "track-3"]
    assert fake.playlist == [_A.format(i) for i in (1, 5, 2, 3)] and fake.track == 1, fake.playlist


def test_an_append_behind_a_removal_of_the_last_slot_is_no_external_edit(fake, output, monkeypatch):
    """The queue's last slot removed while it plays: what is added later
    goes behind it in HQPlayer, and the canary calls none of it an
    external edit."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    fake.end_now()
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-2", timeout=8)
    fake.end_now()
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3"
                 and mgr._latest_status.get("state") == "playing", timeout=8)
    assert mgr.remove(3, "track-3")
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 2), limit=8)
    assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1
    assert fake.playlist == [_A.format(i) for i in (1, 2, 3, 4)], fake.playlist
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 4), limit=8)
    assert b._mirror == "tail", b._mirror


@pytest.mark.parametrize("tail", [False, True])
def test_a_radio_begun_while_a_removal_plays_out_keeps_it_and_its_listen(fake, output, listens, tail):
    """A radio begun from the removed track playing out (Now Playing keeps
    its identity): the clear keeps its entry — HQPlayer's first now — which
    the queue no longer holds: a tail mirror, never in step. It still plays
    out as the node's own, its listen going on, and a tap on the radio's
    second track plays that track."""
    mgr, b = output
    writes, _ = listens
    _removed_at_slot_2(mgr, b, fake, tail=tail)
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-2"
    assert mgr._latest_status.get("track_id") == "track-2"
    mgr.clear_for_radio(lambda: None, station=lambda: None)
    assert fake.playlist == [_A.format(2)] and fake.track == 1, (fake.playlist, fake.track)
    assert b._mirror == "tail" and len(mgr.queue) == 0
    assert mgr.append([_item("E:/Music/R/01.flac", 11), _item("E:/Music/R/02.flac", 12)]) == 2
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    st = mgr._latest_status
    assert not st.get("source") and st.get("track_id") == "track-2" and b._mirror == "tail", (st, b._mirror)
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-2"
    assert tracker.written(10)
    assert not [p for sql, p in writes if "INSERT INTO listening_history" in sql and p["tid"] == "track-2"]
    assert b.select(2, "track-12")
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 2), limit=8)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/R/02.flac", (fake.playlist, fake.track)


def test_a_radio_begun_while_a_removal_plays_out_on_a_drifted_playlist_goes_behind_it(fake, output):
    """The playlist drifted while a removed track plays out; a radio begun
    from it clears HQPlayer to that entry alone: a tail mirror again, and
    the radio's tracks go behind it."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    b._drifted("HQPlayer's playlist drifted from the canonical queue (test)")
    assert b._mirror == "drift"
    mgr.clear_for_radio(lambda: None, station=lambda: None)
    assert b._mirror == "tail"
    assert mgr.append([_item("E:/Music/R/01.flac", 11), _item("E:/Music/R/02.flac", 12)]) == 2
    assert fake.playlist == [_A.format(2), "file:///E:/Music/R/01.flac",
                             "file:///E:/Music/R/02.flac"], fake.playlist


def test_on_hqplayer_5_a_radio_keeps_the_removal_playing_out(fake, output):
    """HQPlayer 5 names no take: the removal playing out is known by its
    entry, which the radio's clear makes the first — still the node's own."""
    mgr, b = output
    with fake._lock:
        fake.track_serial = None
    _removed_at_slot_2(mgr, b, fake)
    mgr.clear_for_radio(lambda: None, station=lambda: None)
    assert fake.playlist == [_A.format(2)] and fake.track == 1
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    assert b._passing is not None and not mgr._latest_status.get("source"), (
        b._passing, mgr._latest_status.get("source"))


def test_a_removal_before_the_tracks_first_tick_keeps_both_listens_apart(fake, output, listens,
                                                                         monkeypatch):
    """The sheet a moment behind HQPlayer: HQPlayer moved on to slot 2 by
    itself, and before the poller's next tick the person removes slot 2. It
    plays out at no slot, still its own listen: slot 1's, skipped at 45 s of
    300, is a skip, and slot 2's is written once it ends."""
    mgr, b = output
    writes, _ = listens
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-1"
    monkeypatch.setattr(hb, "_poll_interval", lambda failures: 60.0)
    playback_clocks.passes(1.5)                                 # the poller now waits for a poke
    fake.end_now()                                  # HQPlayer's own Next, unseen yet
    assert mgr.remove(2, "track-2")                 # its own Status reads entry 2 playing
    assert b._passing is not None and b._passing.item.track_id == "track-2"
    with fake._lock:
        fake.position = 200.0                       # track 2 plays on, to 200 s

    def ticks(k):
        for _ in range(k):
            n = len(fake.commands)
            b.poke()
            assert _read_on(fake, lambda: _statuses_after(fake, n, 1), limit=5)
    ticks(3)
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-2"
    fake.end_now()                                  # track 2 played out: track 3
    ticks(3)
    assert tracker.written(10)
    rows = {p["tid"]: (p["dur"], p["comp"]) for sql, p in writes if "INSERT INTO listening_history" in sql}
    assert rows["track-1"][0] < 100 and not rows["track-1"][1] and "track-2" in rows, rows


def test_previous_while_a_removal_plays_out_never_brings_the_removed_track_back(fake, output):
    """Previous while slot 2's removal plays out starts track 1, as a press:
    HQPlayer holds the queue — never the removed entry behind it — and after
    track 1 comes track 3."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    assert b.previous()
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-1"
                 and mgr._latest_status.get("state") == "playing", timeout=8), mgr._latest_status
    _settled(fake)
    assert fake.playlist == [_A.format(i) for i in (1, 3, 4)], fake.playlist
    fake.end_now()
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3", timeout=8), mgr._latest_status


def _moving_transport(fake, monkeypatch, *, transit=0):
    """Next and Previous move as HQPlayer's own do — onto the entry beside,
    a new take, playing (its position held for start_polls reads, as a
    Play's), stopping on an entry it refuses (refuse_play); Next at the last
    entry refused, as HQPlayer refuses it (B-464) — where the
    fake's answer and stay. `transit`: that many Status reads after each
    name the new take with the entry before's track index, position and
    length (FakeHqp._transit)."""
    real = fake._dispatch

    def dispatch(cmd, attrs):
        if cmd not in ("Next", "Previous"):
            return real(cmd, attrs)
        with fake._lock:
            fake.commands.append((cmd, attrs))
            to = fake.track + (1 if cmd == "Next" else -1)
            if cmd == "Next" and fake.playlist and to > len(fake.playlist):
                # Its last entry has no next: refused, no words (Desktop 6.4.2,
                # the owner's log of 2026-12-15: "HQPlayer refused Next", B-464)
                return '<Next result="Error"/>'
            if 1 <= to <= len(fake.playlist):
                before = [fake.track, fake.position, fake.length, transit]
                fake.track, fake.position, fake.state = to, 0.0, int(PlaybackState.PLAYING)
                fake._starting = fake.start_polls
                fake._took()
                fake._transit = before if transit else None
                fake._stops_if_refused()
        return f'<{cmd} result="OK"/>'
    monkeypatch.setattr(fake, "_dispatch", dispatch)


def _holding_ticks(monkeypatch):
    """From the poller's next tick on, no tick is the last until `go` is
    set: the window between a change and the tick that names it, held."""
    real = HqpBackend._status_of
    held, go = threading.Event(), threading.Event()

    def status_of(self, *a, **k):
        if not go.is_set():
            held.set()
            go.wait(30)
        return real(self, *a, **k)
    monkeypatch.setattr(HqpBackend, "_status_of", status_of)
    assert held.wait(8)
    return go


def test_previous_right_after_a_removal_before_a_tick_names_it_starts_the_slot_before_it(
        fake, output, monkeypatch):
    """Previous before any tick named the removal: as once one did — track
    1 as a press, the removed entry never left behind it."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    _at_slot_2(mgr, b, fake)
    go = _holding_ticks(monkeypatch)
    try:
        assert mgr.remove(2, "track-2")
        assert b._passing is not None and b._last_tick.out_after is None
        assert b.previous()
        _settled(fake, tick_held=True)
        assert fake.playlist == [_A.format(i) for i in (1, 3, 4)], (fake.playlist, fake.track)
        assert ("Previous", {}) not in fake.commands
    finally:
        go.set()


def test_previous_after_a_removal_before_the_play_out_counts_from_its_place_now(fake, output, monkeypatch):
    """Slot 2 plays out behind slot 1, and the person removes track 1: the
    place is the queue's head now, and Previous before a tick names it has
    nothing before it — never track 3, which follows it."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    assert b._last_tick.out_after == 1
    go = _holding_ticks(monkeypatch)
    try:
        assert mgr.remove(1, "track-1")
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-3", "track-4"]
        assert b.previous() is None                     # the queue's head: nothing sent
        _settled(fake, tick_held=True)
        assert fake.track == 2 and fake.playlist[1] == _A.format(2), (fake.playlist, fake.track)
    finally:
        go.set()


@pytest.mark.parametrize("serial", [0, None])
def test_previous_while_hqplayer_opens_the_entry_after_a_removal_starts_the_slot_before_it(
        fake, output, monkeypatch, serial):
    """Slot 2's removal played out and HQPlayer opens entry 3 by itself: its
    Status plays and names no entry yet — no verdict, the last tick still
    the removed track's. Previous then starts track 1, never HQPlayer's own
    Previous onto the removed entry as another controller's."""
    _moving_transport(fake, monkeypatch)
    if serial is None:                              # HQPlayer 5: no take
        with fake._lock:
            fake.track_serial = None
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    with fake._lock:                                # it played out: HQPlayer opens entry 3
        fake.track, fake.position, fake.opening = 3, 0.0, 50
        fake._took()
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 2), limit=8)
    assert b._last_tick.item.track_id == "track-2"
    assert b.previous()
    with fake._lock:
        fake.opening = 0
    _settled(fake)
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-1"
                 and mgr._latest_status.get("state") == "playing", timeout=8), mgr._latest_status
    assert fake.playlist[fake.track - 1] != _A.format(2), (fake.track, fake.playlist)


def test_previous_inside_the_tick_that_finds_a_removal_passed_starts_the_slot_before_it(
        fake, output, monkeypatch):
    """The same inside one tick: the poller found HQPlayer past the removed
    entry and has not yet made the tick that names track 3 the last — a
    Previous landing there (held open here) starts track 1."""
    _moving_transport(fake, monkeypatch)
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    real = HqpBackend._pass_by
    found, go = threading.Event(), threading.Event()

    def pass_by(self, status, read_at):
        passed = real(self, status, read_at)
        if passed is not None and not go.is_set():
            found.set()
            go.wait(10)
        return passed
    monkeypatch.setattr(HqpBackend, "_pass_by", pass_by)
    try:
        fake.end_now()                              # it played out: HQPlayer's own advance onto entry 3
        assert found.wait(8)
        assert b._last_tick.item.track_id == "track-2"
        assert b.previous()
    finally:
        go.set()
    _settled(fake)
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-1"
                 and mgr._latest_status.get("state") == "playing", timeout=8), mgr._latest_status
    assert fake.playlist[fake.track - 1] != _A.format(2), (fake.track, fake.playlist)


def test_a_play_next_right_after_a_removal_played_out_goes_behind_what_plays(fake, output, monkeypatch):
    """The removed track ended and HQPlayer moved on before a tick said so:
    a play next anchored on the place it stood goes behind what HQPlayer
    plays now — in the queue and in HQPlayer's playlist."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    monkeypatch.setattr(hb, "_poll_interval", lambda failures: 60.0)
    playback_clocks.passes(1.5)                                 # the poller now waits for a poke
    fake.end_now()                                  # it played out: track 3 plays, no tick yet
    assert mgr._latest_status.get("plays_out_after") == 1
    assert mgr.append([_item("E:/Music/A/05.flac", 5)], position="next") == 1
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3", "track-5", "track-4"]
    assert fake.playlist == [_A.format(i) for i in (1, 2, 3, 5, 4)] and fake.track == 3, (
        fake.playlist, fake.track)


def test_a_stop_and_play_while_a_removal_plays_out_go_on_with_what_followed_it(fake, output):
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    assert b.stop()
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped", timeout=8)
    assert _wait(lambda: b._spot is not None, timeout=8)
    assert b._spot == (mgr.queue.item_at(2), 0) and mgr.queue.item_at(2).track_id == "track-3"
    assert b.play()
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_id") == "track-3", timeout=8), mgr._latest_status


def test_an_empty_queues_clear_hqplayer_refuses_waits_for_the_next_press(fake, output):
    """The queue empty, HQPlayer stopped on an entry it still holds, and it
    refuses PlaylistClear in its own words — an answer, no silence: the
    reconverge does not ask again at every poll; the next play press does."""
    mgr, b = output
    with mgr._mutate_lock:
        mgr.queue.replace([])
    with fake._lock:
        fake.playlist = [_A.format(1)]
        fake.state, fake.track = int(PlaybackState.STOPPED), 1
        fake.replies["PlaylistClear"] = '<PlaylistClear result="Error">Not now</PlaylistClear>'
    fake.commands.clear()
    b.lose_mirror("HQPlayer did not answer a removal (test)")
    assert _wait(lambda: b._lost_by == "refusal", timeout=8), (b._mirror, b._lost_by)
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 4), limit=10)
    assert [c for c, _ in fake.commands].count("PlaylistClear") == 1, fake.commands


def test_the_pollers_let_go_never_drops_a_removal_recorded_meanwhile(fake, output, monkeypatch):
    """The poller finds HQPlayer past the first removal's entry and is about
    to let it go, when the person removes the slot HQPlayer now plays: that
    newer record stays, and its track plays out as the node's own."""
    mgr, b = output
    _removed_at_slot_2(mgr, b, fake)
    first = b._passing
    real = HqpBackend._plays_out
    blocked, go = threading.Event(), threading.Event()

    def plays_out(self, status):
        out = real(self, status)
        if (sys._getframe(1).f_code.co_name == "_pass_by" and self._passing is first
                and out is None and not go.is_set()):
            blocked.set()
            go.wait(10)
        return out
    monkeypatch.setattr(HqpBackend, "_plays_out", plays_out)
    fake.end_now()                                  # track 2 played out: entry 3, track 3
    assert blocked.wait(8)
    assert mgr.remove(2, "track-3")                 # the slot HQPlayer now plays: it plays out
    second = b._passing
    assert second is not first and second.item.track_id == "track-3"
    go.set()
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 3), limit=8)
    assert b._passing is second and not mgr._latest_status.get("source"), (
        b._passing, mgr._latest_status.get("source"))


def test_an_empty_queue_taken_afresh_clears_hqplayers_playlist(fake, output):
    """The clear rides on the first add: with none, the queue emptied and
    HQPlayer stopped on what it still held — a removal that played out —
    the reconverge takes it afresh as a PlaylistClear of its own, never
    calling HQPlayer's old playlist the queue's. A replace with nothing is
    none: the manager commits no empty queue, and HQPlayer is handed
    nothing."""
    mgr, b = output
    fake.commands.clear()
    assert mgr.replace_queue([], play=False, archive=lambda: None)[0] == 0
    assert not [c for c, _ in fake.commands if c not in _QUESTIONS], fake.commands
    assert len(mgr.queue) == 3 and len(fake.playlist) == 3
    with mgr._mutate_lock:
        mgr.queue.replace([])
    with fake._lock:
        fake.playlist = ["file:///E:/Music/A/01.flac"]
        fake.state, fake.track = int(PlaybackState.STOPPED), 1
    b.lose_mirror("HQPlayer did not answer a removal (test)")
    assert _wait(lambda: fake.playlist == [] and b._mirror == "step", timeout=8), (fake.playlist, b._mirror)


def test_a_play_on_an_empty_queue_plays_nothing_hqplayer_still_holds(fake, output):
    """The queue is empty while HQPlayer's playlist is no mirror and still
    holds an entry — a removal that played out: Play starts none of it, and
    says why."""
    mgr, b = output
    with mgr._mutate_lock:
        mgr.queue.replace([])
    with fake._lock:
        fake.state, fake.track = int(PlaybackState.STOPPED), 1
    b._move_mirror("tail")
    assert _wait(lambda: b._last_tick is not None and b._last_tick.state == "stopped", timeout=5)
    fake.commands.clear()
    assert not b.play() and b.refusal() == "the queue is empty"
    assert "Play" not in [c for c, _ in fake.commands] and fake.state == int(PlaybackState.STOPPED)


def test_a_tail_mirror_follows_two_natural_advances(fake, output, listens):
    """I14: in a tail mirror HQPlayer's own advances play the queue's next
    tracks — the slot is read off the entry, never HQPlayer's index — and
    nothing stops or clears it."""
    mgr, b = output
    _tail(mgr, b, fake)
    for track, want in ((4, "track-3"), (5, "track-4")):
        with fake._lock:
            fake.track, fake.position = track, 0.0
        assert _wait(lambda: mgr._latest_status.get("track_id") == want, timeout=5), want
    assert not [c for c, a in fake.commands
                if c == "Stop" or (c == "PlaylistAdd" and a.get("clear") == "1")]


def test_an_append_on_a_tail_mirror_reaches_hqplayer_behind_the_tail(fake, output):
    """I14: what touches only the tail goes to HQPlayer as on a mirror."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert mgr.append([_item("E:/Music/A/05.flac", 5)]) == 1
    assert fake.playlist[-2:] == ["file:///E:/Music/A/04.flac", "file:///E:/Music/A/05.flac"]


def test_previous_on_a_tail_mirror_rebuilds_and_starts_the_right_slot(fake, output):
    """I14: a person's action that picks a slot ends the tail mirror — a
    full rebuild, the start at the queue's slot before."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert b.previous()
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3, 4)]
                 and fake.state == int(PlaybackState.PLAYING) and fake.track == 1, timeout=10)


def test_a_switch_away_cancels_the_knobs_a_build_held_back(fake, output, monkeypatch):
    """I3: the knobs of a DSP change still to go after its build are
    superseded by a switch away — never sent to the HQPlayer left."""
    mgr, b = output
    _away(monkeypatch, fake)
    fake.build("SetFilter", 1.5)
    hb.change_dsp({"filter": "f57", "filter1x": "f57", "shaper": "s2"})
    mgr.activate(None)
    mgr.activate("browser")
    playback_clocks.passes(2.5)
    assert "SetShaping" not in [c for c, _ in fake.commands]


@pytest.mark.parametrize("press", ["pause", "stop"])
def test_a_pause_or_a_stop_supersedes_a_start_left_for_later(fake, output, press):
    """I3: a person's Pause or Stop is a transport intent — a start made
    before it, left for later, is never sent after it."""
    mgr, b = output
    link = _link()
    start = link.item("start", link.accept("queue"))
    assert getattr(b, press)()
    with pytest.raises(hl.Dropped, match="a newer request came first"):
        with link.command(item=start):
            link.client.play()


# -- Gaps (2026-10-13) ----------------------------------------------------------------
# A slot this HQPlayer does not hold — nothing here it can open, or a file it
# refused while it took the rest of the batch — stays in the queue, named,
# and is never handed to it: HQPlayer's playlist is the queue without its
# gaps, in the same order.

def _ways_in_by_library(items, output_id, endpoint_id):
    """playback.substitute.native_plays as the database answers it here: a
    file held in an HQPlayer's own library opens on that HQPlayer alone, and
    no other copy of it is anywhere."""
    return [None if it.source["kind"] != "hqp" or it.source["endpoint"] == endpoint_id
            else {"kind": "unplayable", "reason": "held in another HQPlayer's library"}
            for it in items]


def _held_by(path, n, endpoint_id):
    return QueueItem(track_id=f"track-{n}", media_file_id=None,
                     source={"kind": "hqp", "path": path, "format": "FLAC",
                             "endpoint": endpoint_id},
                     title=f"Song {n}", artist="Artist", album="Album")


@pytest.fixture
def two_libraries(fake, fake_b, monkeypatch):
    """Two HQPlayers, each with a library of its own: `fake` is endpoint 5
    (it holds the L/ files), `fake_b` endpoint 7, which refuses a path it
    does not hold. A manager drives `fake`, stopped, its queue L1, a, L2, b."""
    import hqp_library
    from playback import manager as manager_mod
    from playback import substitute
    monkeypatch.setattr(hqp_library, "endpoint_by_address",
                        lambda host, port: {"id": 5 if port == fake.port else 7, "name": "fake"})
    monkeypatch.setattr(substitute, "native_plays", _ways_in_by_library)
    fake_b.refuse.add("Library/L/")
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    queue = [_held_by("D:/Library/L/01.flac", 1, 5), _item("E:/Music/A/02.flac", 2),
             _held_by("D:/Library/L/03.flac", 3, 5), _item("E:/Music/A/04.flac", 4)]
    mgr.queue.replace(queue)
    settings_router = _picker(monkeypatch, fake)
    mgr.activate("hqplayer")
    yield mgr, settings_router, queue
    if mgr.active is not None:
        mgr.active.shutdown()


def test_the_slots_of_another_hqplayers_library_are_gaps_and_the_queue_survives_the_round_trip(
        fake, fake_b, two_libraries):
    """From one HQPlayer to another and back: on the one that does not hold
    the files of the other's library the queue is the same, those slots left
    out of its playlist and named; back on the first, it holds them all
    again."""
    mgr, settings_router, queue = two_libraries
    assert fake.playlist == ["file:///D:/Library/L/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///D:/Library/L/03.flac", "file:///E:/Music/A/04.flac"]
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    assert mgr.queue.snapshot() == queue
    assert fake_b.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/04.flac"]
    assert not any(c == "PlaylistAdd" and "Library/L/" in a["uri"] for c, a in fake_b.commands)
    assert [t.get("gap") for t in mgr.playlist()["tracks"]] == [
        "held in another HQPlayer's library", None, "held in another HQPlayer's library", None]
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake.port})
    assert mgr.queue.snapshot() == queue
    assert fake.playlist == ["file:///D:/Library/L/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///D:/Library/L/03.flac", "file:///E:/Music/A/04.flac"]
    assert not any(t.get("gap") for t in mgr.playlist()["tracks"])


def test_a_tap_on_a_slot_after_two_gaps_plays_that_track(fake, fake_b, two_libraries):
    """The queue's slot is translated to HQPlayer's entry: a tap on the slot
    after two gaps starts that very track, and a tap on a gap is refused in
    its words, nothing sent."""
    mgr, settings_router, queue = two_libraries
    mgr.queue.replace([_held_by("D:/Library/L/05.flac", 5, 5), _item("E:/Music/A/06.flac", 6),
                       _held_by("D:/Library/L/07.flac", 7, 5),
                       _held_by("D:/Library/L/08.flac", 8, 5), _item("E:/Music/A/09.flac", 9)])
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    assert fake_b.playlist == ["file:///E:/Music/A/06.flac", "file:///E:/Music/A/09.flac"]
    b = mgr.active
    fake_b.commands.clear()
    assert not b.select(3)
    assert "held in another HQPlayer's library" in b.refusal()
    assert not [c for c, _ in fake_b.commands if c in ("SelectTrack", "Play")]
    assert b.select(5)
    assert ("SelectTrack", {"index": "2"}) in fake_b.commands
    assert fake_b.playlist[fake_b.track - 1] == "file:///E:/Music/A/09.flac"
    assert _wait(lambda: mgr._latest_status.get("track_index") == 5)


def test_a_remove_and_a_reorder_around_a_gap_keep_hqplayer_on_its_entries(
        fake, fake_b, two_libraries, monkeypatch):
    """A slot HQPlayer holds is removed at its own entry, a gap from the
    queue alone; a new order behind the playing slot moves HQPlayer's
    entries, the gap left out — the playing entry never touched."""
    mgr, settings_router, queue = two_libraries
    from routers import player as player_router
    monkeypatch.setattr(player_router, "manager", mgr)
    mgr.queue.replace([_item("E:/Music/A/02.flac", 2), _held_by("D:/Library/L/01.flac", 1, 5),
                       _item("E:/Music/A/04.flac", 4), _item("E:/Music/A/05.flac", 5),
                       _item("E:/Music/A/06.flac", 6)])
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    assert fake_b.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (2, 4, 5, 6)]
    with fake_b._lock:
        fake_b.state, fake_b.track = int(PlaybackState.PLAYING), 1
    assert _wait(lambda: mgr._latest_status.get("track_index") == 1)
    fake_b.commands.clear()
    assert mgr.remove(4, "track-5")                     # behind the gap
    assert [a["index"] for c, a in fake_b.commands if c == "PlaylistRemove"] == ["3"]
    assert mgr.remove(2, "track-1")                     # the gap itself
    assert [a["index"] for c, a in fake_b.commands if c == "PlaylistRemove"] == ["3"]
    assert fake_b.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (2, 4, 6)]
    assert mgr.append([_held_by("D:/Library/L/03.flac", 3, 5)], "next") == 1   # a gap again
    assert fake_b.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (2, 4, 6)]
    fake_b.commands.clear()
    player_router.reorder(player_router.ReorderRequest(
        order=["track-2", "track-6", "track-3", "track-4"]))
    assert fake_b.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (2, 6, 4)]
    assert "Stop" not in [c for c, _ in fake_b.commands]
    assert (fake_b.state, fake_b.track) == (int(PlaybackState.PLAYING), 1)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-2", "track-6", "track-3",
                                                            "track-4"]


def test_a_file_gone_is_a_gap_and_the_next_mirror_takes_it_back(fake, output, monkeypatch):
    """A slot whose file left the library with no copy HQPlayer opens is a
    gap: its entry leaves HQPlayer's playlist, the slot stays in the queue,
    named. Back in the library, the next full mirror hands it over again."""
    from playback import substitute
    mgr, b = output
    back = {}

    def ways_in(items, output_id, endpoint_id):
        return [None if it.source["kind"] != "track"
                else {**back[it.track_id], "kind": "file"} if it.track_id in back
                else {"kind": "unplayable", "reason": "its file left the library"}
                for it in items]
    monkeypatch.setattr(substitute, "native_plays", ways_in)
    b.stop()
    _stopped(mgr, fake)
    with mgr._mutation():
        moved = mgr.queue.rebind(
            lambda items: [{"media_file_id": None, "source": {"kind": "track"}}
                           if i == 2 else None for i, _ in enumerate(items, start=1)],
            lambda items: ways_in(items, "hqplayer", 7))
        assert len(moved) == 1
        b.queue_changed("rebind")
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac"]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert [t.get("gap") for t in mgr.playlist()["tracks"]] == [
        None, "its file left the library", None]
    back["track-2"] = {"path": "E:/Music/B/02.flac", "format": "FLAC", "media_file_id": 22}
    fake.restart()                                   # the next mirror: HQPlayer back, stopped
    assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                           "file:///E:/Music/B/02.flac",
                                           "file:///E:/Music/A/03.flac"], timeout=10)
    assert not any(t.get("gap") for t in mgr.playlist()["tracks"])


def test_only_hqplayers_own_entries_reach_its_index_commands():
    """HQPlayer's playlist index is a type of its own (Entry): the client's
    SelectTrack and PlaylistRemove are reached through _select and _remove
    alone, and a queue slot handed to either is refused."""
    import ast
    tree = ast.parse(Path(hb.__file__).read_text())
    callers = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.Lambda)):
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("select_track", "playlist_remove")):
                    callers.setdefault(node.func.attr, set()).add(
                        getattr(fn, "name", "<lambda>"))
    assert callers == {"select_track": {"_select"}, "playlist_remove": {"_remove"}}
    with pytest.raises(TypeError):
        hb._select(None, 2)
    with pytest.raises(TypeError):
        hb._remove(None, 2)


def test_a_file_refused_before_the_kept_slot_leaves_the_spot_on_its_track(fake, monkeypatch):
    """Switched to HQPlayer stopped, the slot the old output was on is the
    spot. A file before it HQPlayer refuses is a gap — the queue whole — and
    Play starts the very track the person was on, at HQPlayer's own entry."""
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    _picker(monkeypatch, fake)
    mgr.queue.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in range(1, 6)])
    mgr._last_slot = 4                                   # the old output was on track-4
    fake.refuse.add("A/02.flac")
    mgr.activate("hqplayer")
    b = mgr.active
    try:
        assert [it.track_id for it in mgr.queue.snapshot()] == [f"track-{i}" for i in range(1, 6)]
        assert b._spot_at() == (4, 0)
        assert b.play()
        assert ("SelectTrack", {"index": "3"}) in fake.commands
        assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/04.flac"
    finally:
        b.shutdown()


def test_a_file_refused_in_a_reorders_rebuild_is_a_gap(fake, output, monkeypatch):
    """A reorder's rebuild is a full mirror: what HQPlayer refuses of it is a
    gap — the queue in its new order, the refused track in it and named — and
    the playlist the rest, in step, one notice."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.refuse.add("A/03.flac")
    out = player_router.reorder(player_router.ReorderRequest(
        order=["track-2", "track-1", "track-3"]))
    assert out["interrupted"]                            # a rebuild: the current track moves right
    assert fake.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/01.flac"]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-2", "track-1", "track-3"]
    assert b._mirror == "step" and diag.refused()["count"] == 1
    assert [t.get("gap") for t in mgr.playlist()["tracks"]] == [None, None, hb.REFUSED_HERE]


def test_a_replace_cut_short_by_a_silence_keeps_every_track_and_loses_the_mirror(fake, output):
    """An add HQPlayer leaves unanswered is carried out once it answers
    again: a replace cut short there is no mirror in step. The queue takes
    every track — the person asked for all of them — and HQPlayer gets the
    rest at its next answer, in step after it."""
    mgr, b = output
    _link().client.timeout = 0.5                       # an add's wait, shortened
    dispatch = fake._dispatch
    adds = itertools.count(1)

    def slow_second_add(cmd, attrs):
        if cmd == "PlaylistAdd" and next(adds) == 2:
            time.sleep(1.0)                            # busy: answered late, carried out all the same
        return dispatch(cmd, attrs)
    fake._dispatch = slow_second_add
    items = [_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in (1, 2, 3)]
    added, _ = mgr.replace_queue(items, play=False)
    assert added == 3 and mgr.queue.snapshot() == items
    assert b._mirror == "lost"
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/B/0{i}.flac" for i in (1, 2, 3)]
                 and b._mirror == "step", timeout=10), (fake.playlist, b._mirror)


def test_stopped_in_a_tail_mirror_the_slot_and_play_stay_with_the_track(fake, output):
    """The slot a stopped HQPlayer stands on is named by what its entry is,
    never by its place: stopped in a tail mirror on the queue's slot 2
    (HQPlayer's entry 3), the status names slot 2's track, and Play starts
    there — as a Play after a Stop does on a mirror — not at slot 1."""
    mgr, b = output
    _tail(mgr, b, fake)          # HQPlayer [01, X09, 02, 03, 04] reads entry 3 = queue slot 2
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-2", timeout=5)
    assert b.stop()
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped", timeout=5)
    named = mgr._latest_status.get("track_id")
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and b._pressed is None, timeout=10)
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-2", timeout=5)
    assert (named, fake.playlist[fake.track - 1]) == ("track-2", "file:///E:/Music/A/02.flac")


# The backend's own mirror steps judge the queue they act on: the guard that
# keeps the poller from naming an entry while a mutation is in flight is not
# theirs — in a tail mirror HQPlayer's entry and the queue's slot differ always.

def _named(mgr, track_id):
    """The poller has named the slot HQPlayer reads, for the queue as it stands."""
    return _wait(lambda: mgr._latest_status.get("track_id") == track_id
                 and mgr._latest_status.get("playlist_version") == mgr.queue.version, timeout=5)


def test_two_quick_removes_behind_the_entry_read_both_reach_a_tail_mirror(fake, output):
    """A remove behind the slot HQPlayer reads goes to it at the entry it
    holds there — two in a row, as two taps within a second."""
    mgr, b = output
    _tail(mgr, b, fake)          # HQPlayer [01, X09, 02, 03, 04] reads entry 3 = queue slot 2
    assert _named(mgr, "track-2")
    assert mgr.remove(4)         # track-4
    assert mgr.remove(3)         # track-3, right after
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2"]
    assert b._mirror == "tail"
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac",
                             "file:///E:/Music/A/02.flac"], fake.playlist


def test_a_remove_right_after_hqplayers_own_advance_reaches_a_tail_mirror(fake, output):
    """HQPlayer advanced on its own to entry 4 (the queue's slot 3), and the
    person removes slot 4 before the next status tick."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert _named(mgr, "track-2")
    b._running = False                   # no tick between the advance and the remove
    b._wake.set()
    b._thread.join(timeout=3)
    with fake._lock:
        fake.track, fake.position = 4, 0.0
    assert mgr.remove(4)                 # track-4, behind the slot HQPlayer reads now
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac",
                             "file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac"], fake.playlist


def test_a_play_next_after_a_remove_lands_behind_the_entry_a_tail_mirror_reads(fake, output):
    """A play-next on a tail mirror goes to HQPlayer right behind the entry
    it reads, where the queue takes it."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert _named(mgr, "track-2")
    assert mgr.remove(4)                                      # track-4
    assert mgr.append([_item("E:/Music/A/07.flac", 7)], position="next") == 1
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-7",
                                                            "track-3"]
    assert fake.playlist[2:] == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/07.flac",
                                 "file:///E:/Music/A/03.flac"], fake.playlist


def test_a_reorder_behind_the_entry_read_after_a_remove_reaches_a_tail_mirror(fake, output,
                                                                               monkeypatch):
    """A new order behind the slot HQPlayer reads goes to it behind the
    entry it reads — also right after another edit moved the queue on."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _tail(mgr, b, fake)          # HQPlayer [01, X09, 02, 03, 04] reads entry 3 = queue slot 2
    assert _named(mgr, "track-2")
    assert mgr.append([_item("E:/Music/A/05.flac", 5)]) == 1     # reaches HQPlayer behind the tail
    assert fake.playlist[-1] == "file:///E:/Music/A/05.flac"
    assert mgr.remove(5)         # track-5, right after
    player_router.reorder(player_router.ReorderRequest(
        order=["track-1", "track-2", "track-4", "track-3"]))
    assert (b._mirror, fake.playlist[2:]) == ("tail", [
        "file:///E:/Music/A/02.flac", "file:///E:/Music/A/04.flac", "file:///E:/Music/A/03.flac"])


def _unpolled(b):
    """The poller stopped: no tick reads what HQPlayer does until _polled."""
    b._running = False
    b._wake.set()
    b._thread.join(timeout=3)


def _polled(b):
    """The poller started again (_unpolled)."""
    b._running = True
    b._thread = threading.Thread(target=b._poll_loop, daemon=True, name="hqp-status-poller")
    b._thread.start()


def _playing_7_of_9(mgr, b, fake):
    """In step, HQPlayer plays slot 7 of nine, the person's tap on it."""
    assert mgr.append([_item(f"E:/Music/A/0{i}.flac", i) for i in range(4, 10)]) == 6
    assert b.select(7, "track-7")
    assert _read_on(fake, lambda: mgr._latest_status.get("track_id") == "track-7"
                    and mgr._latest_status.get("state") == "playing")
    with fake._lock:
        fake.position = 250.0                       # well into it: its listen is one
    fake.commands.clear()


def _reads_on_quietly(mgr, b, fake, reads=5):
    """The canary reads at every tick (DRIFT_CHECK_EVERY = 1): `reads` ticks
    on, none of the node's edits made a drift."""
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, reads), limit=reads + 3)
    assert b._mirror in ("step", "tail") and not b._drift_logged, b._mirror


@pytest.mark.parametrize("lag", [0, 3])
def test_a_removal_right_after_the_entry_read_goes_to_hqplayer_whatever_place_its_status_gives(
        fake, output, listens, monkeypatch, lag):
    """B-502, the owner's removals on the master: HQPlayer plays slot 7 of
    nine, and the person removes a slot before it, then the one right after
    it. HQPlayer's Status may give the entry's place from before the first
    removal for a few answers (FakeHqp.removal_lag: the answers in
    transit's shape): the entry it plays is the one its URI names, never
    the one its place alone gives — so the second removal is no removal of
    the entry it plays (once taken for it: nothing sent, the track left
    right behind the one playing, the next canary's drift, and HQPlayer
    playing it, untracked, once the track ended). It goes to HQPlayer, the
    canary calls nothing an external edit, and once the track ends the
    queue's next one plays — named by Now Playing and the tracker."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    writes, _ = listens
    _playing_7_of_9(mgr, b, fake)
    fake.removal_lag = lag
    _unpolled(b)                                    # the lag is the second removal's to meet
    assert mgr.remove(4, "track-4")                 # before the entry read: its place moves
    assert mgr.remove(7, "track-8")                 # right after it
    assert b._passing is None and b._mirror == "step"
    assert fake.playlist == [_A.format(i) for i in (1, 2, 3, 5, 6, 7, 9)], fake.playlist
    _polled(b)
    _reads_on_quietly(mgr, b, fake)
    assert b._mirror == "step"
    fake.end_now()                                  # HQPlayer's own Next
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-9", timeout=8), mgr._latest_status
    assert not mgr._latest_status.get("source")
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-9"
    assert tracker.written(10)
    # track-1's own, cut by the tap on slot 7
    assert [p["tid"] for sql, p in writes if "INSERT INTO listening_history" in sql] == [
        "track-1", "track-7"]


@pytest.mark.parametrize("lag", [0, 3])
def test_a_removal_of_the_entry_read_plays_out_whatever_place_its_status_gives(
        fake, output, listens, monkeypatch, lag):
    """The other half of B-502's index: after a removal before the entry
    HQPlayer plays, the person removes the slot it plays while its Status
    still gives the place from before (FakeHqp.removal_lag). The entry its
    URI names is the one removed: it plays out — never removed from under
    HQPlayer, which would stop the music — and while it does, Now Playing
    and the tracker name it; then the queue's next track plays."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    writes, _ = listens
    _playing_7_of_9(mgr, b, fake)
    fake.removal_lag = lag
    _unpolled(b)                                    # the lag is the second removal's to meet
    assert mgr.remove(4, "track-4")
    assert mgr.remove(6, "track-7")                 # the slot HQPlayer plays
    assert b._passing is not None and b._mirror == "tail"
    assert fake.state == int(PlaybackState.PLAYING) and _A.format(7) in fake.playlist
    _polled(b)
    _reads_on_quietly(mgr, b, fake)
    st = mgr._latest_status
    assert st.get("track_id") == "track-7" and st.get("state") == "playing" and not st.get("source"), st
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-7"
    fake.end_now()
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-8", timeout=8), mgr._latest_status
    assert tracker._play_session is not None and tracker._play_session.track_id == "track-8"
    assert tracker.written(10)
    assert [p["tid"] for sql, p in writes if "INSERT INTO listening_history" in sql] == [
        "track-1", "track-7"]


@pytest.mark.parametrize("edit", ["remove", "play next", "reorder"])
def test_a_tail_edit_counts_from_the_entry_the_status_names_not_its_place(fake, output, monkeypatch,
                                                                          edit):
    """A tail mirror counts its edits from the entry HQPlayer reads, read in
    the edit's own sequence — placed in its playlist by the URI its Status
    names (one PlaylistGet more for a removal or a new order), never by the
    place alone, which may still be one further on (FakeHqp.removal_lag's
    shape: the place from before a removal ahead of it). A removal of the
    slot right behind the entry read, a play next, a new order behind it:
    each lands right behind it — never one entry further on."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _tail(mgr, b, fake)          # HQPlayer [01, X09, 02, 03, 04] reads entry 3 = queue slot 2
    assert _named(mgr, "track-2")
    with fake._lock:
        fake._lag = [4, 3, 8]    # its Status gives entry 4 for its next 8 answers
    head = ["file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac", _A.format(2)]
    if edit == "remove":
        assert mgr.remove(3, "track-3")
        assert fake.playlist == head + [_A.format(4)], fake.playlist
    elif edit == "play next":
        assert mgr.append([_item("E:/Music/A/07.flac", 7)], position="next") == 1
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-7",
                                                                "track-3", "track-4"]
        assert fake.playlist == head + [_A.format(i) for i in (7, 3, 4)], fake.playlist
    else:
        player_router.reorder(player_router.ReorderRequest(
            order=["track-1", "track-2", "track-4", "track-3"]))
        assert fake.playlist == head + [_A.format(i) for i in (4, 3)], fake.playlist
    assert fake._lag is not None and b._mirror == "tail"
    _reads_on_quietly(mgr, b, fake)


def test_a_play_press_on_a_queue_hqplayer_holds_nothing_of_empties_its_playlist(fake, output,
                                                                                monkeypatch):
    """A play press whose queue holds nothing for HQPlayer by the time it
    hands it over — the person removed every slot while it waited its turn
    (the link scenarios' removal burst) — hands HQPlayer the queue as it
    stands: a PlaylistClear of its own, no add carrying one. Once it sent a
    Stop alone and called the mirror in step over HQPlayer's old playlist,
    which the canary's next read took for an edit made elsewhere."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks", by="refusal")
    with mgr._mutate_lock:                          # the press waits its turn behind the edits
        assert b.select(2, "track-2")               # a tap: the play press
        for tid in ("track-1", "track-2", "track-3"):
            assert mgr.remove(1, tid)               # the queue's alone: no mirror
    assert fake.playlist == [_A.format(i) for i in (1, 2, 3)]
    assert _wait(lambda: b._pressed is None and b._mirror == "step", timeout=8), b._mirror
    assert fake.playlist == [] and "PlaylistClear" in [c for c, _ in fake.commands]
    _reads_on_quietly(mgr, b, fake)


def test_a_play_press_whose_queue_emptied_takes_hqplayer_back_from_another_controller_empty(
        fake, output, monkeypatch):
    """Another controller plays HQPlayer's playlist of its own, and the person
    taps a slot of the queue — a play press, which takes HQPlayer back
    (ROON-COEX D3) — then removes every slot while it waits its turn. The
    press takes HQPlayer back as any does: stopped, and its playlist the
    queue as it stands — empty, a PlaylistClear, as a clear rides on a
    non-empty queue's first add. Nothing starts, the status says the queue
    is stopped, and nothing reads as an edit made elsewhere."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    with fake._lock:
        fake.playlist = ["file:///Elsewhere/theirs-1.flac", "file:///Elsewhere/theirs-2.flac"]
        fake.track, fake.position, fake.state = 1, 30.0, int(PlaybackState.PLAYING)
    assert _wait(lambda: mgr._latest_status.get("source") == "external" and b._mirror == "drift",
                 timeout=8), (mgr._latest_status, b._mirror)
    with mgr._mutate_lock:                          # the press waits its turn behind the edits
        assert b.select(2, "track-2")               # the tap: the play press
        for tid in ("track-1", "track-2", "track-3"):
            assert mgr.remove(1, tid)
    assert _wait(lambda: b._pressed is None and b._mirror == "step", timeout=8), b._mirror
    assert fake.playlist == [] and fake.state == int(PlaybackState.STOPPED)
    _reads_on_quietly(mgr, b, fake)
    assert mgr._latest_status.get("state") == "stopped" and not mgr._latest_status.get("source")


def _left_alone(mgr, b, fake, playlist, mirror="drift"):
    """Ticks on, the poller judging at every one: the playlist an edit
    elsewhere left stays as it is — nothing sent to mend it."""
    _polled(b)
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 4), limit=8)
    assert not [c for c, _ in fake.commands[n:] if c in ("PlaylistRemove", "PlaylistAdd",
                                                         "PlaylistClear", "Stop")]
    assert b._mirror == mirror and fake.playlist == playlist, (b._mirror, fake.playlist)


def test_a_removal_while_hqplayer_reads_an_entry_not_the_queues_removes_nothing(
        fake, output, monkeypatch):
    """In step, before a tick has read it, HQPlayer plays an entry of
    another controller's at the very place of the slot the person removes.
    The entry it reads is named by its URI — not the queue's — so nothing is
    removed by the place (the entry there plays on), nor is it taken for the
    node's own removal playing out: the removal is the queue's alone, the
    mirror lost, as a play next has it — and on another controller's entry
    the reconverge sends nothing."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    _unpolled(b)                            # no tick between the takeover and the removal
    with fake._lock:
        fake.playlist.insert(1, "file:///Elsewhere/theirs.flac")
        fake.track, fake.position = 2, 10.0
    left = list(fake.playlist)
    fake.commands.clear()
    assert mgr.remove(2, "track-2")
    assert "PlaylistRemove" not in [c for c, _ in fake.commands]
    assert b._mirror == "lost" and b._passing is None, b._mirror
    assert fake.track == 2 and fake.state == int(PlaybackState.PLAYING)
    _left_alone(mgr, b, fake, left, mirror="lost")


def test_a_removal_in_step_after_an_edit_in_hqplayers_own_window_never_removes_the_entry_playing(
        fake, output, monkeypatch):
    """In step, HQPlayer plays track-7. In HQPlayer's own window the person
    removes its entry 2, so track-7 is its entry 6 — and before a tick reads
    that, removes the queue's slot 6 (track-6) here. The place the Status
    gives (6) and the entry it names (track-7, the queue's slot 7) disagree:
    HQPlayer's playlist, listed in the removal's sequence, is not the
    queue's, so nothing is removed by a place — the entry playing least of
    all — and the edit made there is drift, as the canary would call it:
    never undone behind the entry playing by a reconverge."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    _playing_7_of_9(mgr, b, fake)
    _unpolled(b)
    with fake._lock:
        del fake.playlist[1]
        fake.track -= 1
    left = list(fake.playlist)
    fake.commands.clear()
    assert mgr.remove(6, "track-6")
    assert "PlaylistRemove" not in [c for c, _ in fake.commands]
    assert b._mirror == "drift" and b._passing is None, b._mirror
    assert fake.playlist[fake.track - 1] == _A.format(7) and fake.state == int(PlaybackState.PLAYING)
    _left_alone(mgr, b, fake, left)


def test_a_new_order_in_step_after_an_edit_in_hqplayers_own_window_never_removes_the_entry_playing(
        fake, output, monkeypatch):
    """In step, HQPlayer plays track-7. In HQPlayer's own window the person
    moves its last entry to the top, so track-7 is its entry 8 — and before a
    tick reads that, swaps the two slots after it here: a new order that
    edits behind the entry read. Its place and the entry it names disagree,
    HQPlayer's playlist is not the queue's: nothing is edited by a place, the
    new order is the queue's, and the edit made there is drift."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _playing_7_of_9(mgr, b, fake)
    _unpolled(b)
    with fake._lock:
        fake.playlist.insert(0, fake.playlist.pop())
        fake.track += 1
    left = list(fake.playlist)
    fake.commands.clear()
    out = player_router.reorder(player_router.ReorderRequest(
        order=[f"track-{i}" for i in (1, 2, 3, 4, 5, 6, 7, 9, 8)]))
    assert not out["interrupted"]
    assert not [c for c, _ in fake.commands if c in ("PlaylistRemove", "PlaylistAdd", "Stop")]
    assert b._mirror == "drift", b._mirror
    assert fake.playlist[fake.track - 1] == _A.format(7) and fake.state == int(PlaybackState.PLAYING)
    _left_alone(mgr, b, fake, left)


def test_a_play_next_in_step_after_an_edit_in_hqplayers_own_window_lands_nothing_on_the_entry_playing(
        fake, output, monkeypatch):
    """In step, HQPlayer plays track-7. In HQPlayer's own window the person
    moves its last entry to the top, so track-7 is its entry 8 — and before a
    tick reads that, plays a track next here. Counted from the queue's
    places the track would go where the entry playing is (removed, the
    music broken, and put back behind it): the playlist the play next
    listed is not the queue's — drift, nothing sent, the track the queue's."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    _playing_7_of_9(mgr, b, fake)
    _unpolled(b)
    with fake._lock:
        fake.playlist.insert(0, fake.playlist.pop())
        fake.track += 1
    left = list(fake.playlist)
    fake.commands.clear()
    assert mgr.append([_item("E:/Music/B/01.flac", 21)], position="next") == 1
    assert not [c for c, _ in fake.commands if c in ("PlaylistRemove", "PlaylistAdd", "Stop")]
    assert b._mirror == "drift", b._mirror
    assert [it.track_id for it in mgr.queue.snapshot()][6:8] == ["track-7", "track-21"]
    _left_alone(mgr, b, fake, left)


def test_a_rebuild_checks_the_entry_read_in_the_playlist_hqplayer_holds_not_the_one_it_hands(
        fake, output, monkeypatch):
    """HQPlayer's Status names no URI (HQPlayer 5): its place says which
    entry it reads. A new order that needs a rebuild checks, before its
    Stop, that HQPlayer still reads the entry it was planned on — in the
    playlist HQPlayer holds, a refused slot left out of it — never in the
    one the rebuild is about to hand it, which tries that slot again and
    moves every place behind it by one. The rebuild goes, and the track
    playing plays on."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.refuse.add("A/05.flac")
    mgr.append([_item(f"E:/Music/A/0{i}.flac", i) for i in (4, 5, 6)])
    assert fake.playlist == [_A.format(i) for i in (1, 2, 3, 4, 6)]
    assert b.select(6, "track-6")
    assert _read_on(fake, lambda: mgr._latest_status.get("track_id") == "track-6"
                    and mgr._latest_status.get("state") == "playing")
    real = HQPlayerClient.get_status

    def unnamed(self, **kw):
        st = real(self, **kw)
        if st is not None:
            st.uri = ""
        return st
    monkeypatch.setattr(HQPlayerClient, "get_status", unnamed)
    out = player_router.reorder(player_router.ReorderRequest(
        order=[f"track-{i}" for i in (2, 1, 3, 4, 5, 6)]))
    assert out["interrupted"]                                       # a swap before it: a rebuild
    assert fake.playlist == [_A.format(i) for i in (2, 1, 3, 4, 6)]
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                 and fake.playlist[fake.track - 1] == _A.format(6))
    assert b._mirror == "step", b._mirror


def test_the_canary_judges_no_playlist_read_amid_an_edit_sequence_of_the_nodes(fake, output, monkeypatch):
    """The node's own edits that change no slot of the queue — a repair
    behind the entry read, a slot handed again — are sequences of requests,
    and the canary's playlist read may land amid one (questions go between
    a sequence's requests): a removal sent, its add not yet. The link's
    count of edits sent tells the tick so — no verdict on that read, never
    the node's own half-done edit judged an external one."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    assert _read_on(fake, lambda: mgr._latest_status.get("track_id") == "track-1")
    last = fake.playlist[-1]
    removed, listed = threading.Event(), threading.Event()
    dispatch = fake._dispatch

    def watched(cmd, attrs):
        out = dispatch(cmd, attrs)
        if cmd == "PlaylistGet" and removed.is_set():
            listed.set()
        return out
    fake._dispatch = watched

    def half_done(h):                       # remove the last entry, hand it again
        assert hb._remove(h, hb.Entry(len(fake.playlist)))
        removed.set()
        listed.wait(10)
        return hb._add_one(h, last)
    armed = threading.Event()
    armed.set()
    real = HqpBackend._foreign_in_step

    edit = threading.Thread(target=lambda: b._cmd(half_done), daemon=True, name="half-done-edit")
    fake.world.parked.add("half-done-edit")           # the node's sequence, beside the reads

    def between(self, status):              # the poller's tick, its Status read
        if armed.is_set() and threading.current_thread().name == "hqp-status-poller":
            armed.clear()
            edit.start()
            removed.wait(10)
        return real(self, status)
    monkeypatch.setattr(HqpBackend, "_foreign_in_step", between)
    drifts, drifted = [], HqpBackend._drifted

    def marked(self, why, **kw):
        drifts.append(why)
        return drifted(self, why, **kw)
    monkeypatch.setattr(HqpBackend, "_drifted", marked)
    _reads_on_quietly(mgr, b, fake)
    edit.join(10)
    assert listed.is_set() and b._mirror == "step" and not drifts, drifts
    assert fake.playlist == [_A.format(i) for i in (1, 2, 3)]


def test_a_repair_behind_the_entry_read_lists_hqplayers_playlist_again_before_it_removes(
        fake, output, monkeypatch):
    """The reconverge reads HQPlayer's playlist, makes the URIs it hands
    (which take their time) and repairs behind the entry read in a sequence
    of its own. Another controller puts an entry ahead of the entry playing
    meanwhile: the repair lists the playlist again with its Status, finds
    it changed and removes nothing — the entry playing least of all — and
    HQPlayer keeps playing it."""
    mgr, b = output
    assert _read_on(fake, lambda: mgr._latest_status.get("track_id") == "track-1")
    real, armed = b._uri_for, threading.Event()

    def slow(it):
        if armed.is_set():
            armed.clear()
            with fake._lock:
                fake.playlist.insert(0, "file:///Elsewhere/theirs.flac")
                fake.track += 1
        return real(it)
    monkeypatch.setattr(b, "_uri_for", slow)
    with mgr._mutate_lock:
        with fake._lock:
            del fake.playlist[1]                    # behind the entry read: track-2 missing
        armed.set()
        b.lose_mirror("HQPlayer did not answer an add (test)")     # through a silence
    assert _wait(lambda: not armed.is_set(), timeout=8)
    n = len(fake.commands)
    assert _read_on(fake, lambda: _statuses_after(fake, n, 4), limit=8)
    assert fake.playlist[fake.track - 1] == _A.format(1) and fake.state == int(PlaybackState.PLAYING)
    assert _A.format(1) in fake.playlist and fake.playlist[0] == "file:///Elsewhere/theirs.flac"


def test_the_canary_judges_no_status_read_before_the_nodes_own_edits(fake, output, monkeypatch):
    """The canary's Status and its playlist read are one picture of
    HQPlayer: two removals landing between them — one before the entry
    read (its place moves), one of that entry (it plays out, a tail mirror
    now) — leave the tick without a verdict, never the node's own edits
    judged an external edit against a Status from before them."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    mgr, b = output
    assert mgr.append([_item(f"E:/Music/A/0{i}.flac", i) for i in (4, 5)]) == 2
    assert b.select(3, "track-3")
    assert _read_on(fake, lambda: mgr._latest_status.get("track_id") == "track-3"
                    and mgr._latest_status.get("state") == "playing")
    armed = threading.Event()
    armed.set()
    real = HqpBackend._foreign_in_step

    def between(self, status):              # the poller's tick, its Status read
        if armed.is_set() and threading.current_thread().name == "hqp-status-poller":
            armed.clear()

            def edits():
                assert mgr.remove(1, "track-1")
                assert mgr.remove(2, "track-3")
            t = threading.Thread(target=edits)
            t.start()
            t.join(10)
        return real(self, status)
    monkeypatch.setattr(HqpBackend, "_foreign_in_step", between)
    _reads_on_quietly(mgr, b, fake)
    assert not armed.is_set() and b._mirror == "tail"
    assert fake.playlist == [_A.format(i) for i in (2, 3, 4, 5)], fake.playlist


def test_a_commit_between_hqplayers_answer_and_its_reconverge_leaves_no_mirror_lost(fake, output):
    """Lost through a silence, HQPlayer playing an entry of ours gets what
    lies behind it at its next answer, once per loss: a queue edit that
    commits between that answer and the reconverge (a filler's append) does
    not spend the once for nothing."""
    mgr, b = output
    with fake._lock:
        fake.track, fake.position = 3, 0.0                       # HQPlayer reads entry 3 = track-3
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3")
    with mgr._mutate_lock:
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")   # through a silence
        assert mgr.remove(1)                                     # the queue's alone: [2, 3]
        # the poller answers and starts the reconverge, which waits for the queue lock
        assert _wait(lambda: any(t.name == "hqp-reconverge" for t in threading.enumerate()),
                     timeout=5)
        assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1  # the queue's alone
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3, 4)]
                 and b._mirror == "tail", timeout=5), (fake.playlist, b._mirror)


def test_the_refusal_notice_ends_once_a_play_press_hands_the_whole_queue_over(fake, monkeypatch):
    """A batch HQPlayer takes whole ends the refusal notice of the last one:
    all refused at an attach (the disk away) raises it; the disk back, the
    play press hands HQPlayer the whole queue and the notice goes."""
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    mgr.queue.replace([_item(f"E:/Music/R/{i:03d}.flac", 100 + i) for i in range(5)])
    fake.refuse.add("E:/Music/R/")
    b = _attach(mgr)
    try:
        assert diag.refused() is not None and diag.refused()["count"] == 5
        fake.refuse.clear()                          # the disk is back
        assert b.play()
        assert _wait(lambda: len(fake.playlist) == 5
                     and fake.state == int(PlaybackState.PLAYING), timeout=10)
        assert _wait(lambda: b._pressed is None, timeout=5)
        assert b._mirror == "step"
        assert diag.refused() is None, diag.refused()
    finally:
        b.shutdown()


def test_a_stopped_hqplayer_given_the_queue_back_keeps_its_track_as_the_spot(fake, output):
    """Lost through a silence, a stopped HQPlayer is given the queue afresh
    and the play press resumes the slot of the track it stood on — named by
    what its entry is, not by its place in a playlist that was no mirror."""
    mgr, b = output
    mgr.append([_item("E:/Music/A/04.flac", 4)])
    assert fake.playlist[-1] == "file:///E:/Music/A/04.flac"
    with fake._lock:
        fake.track, fake.position = 3, 0.0
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3")
    b.stop()
    _stopped(mgr, fake)                                   # stopped on track-3 (entry 3)
    with mgr._mutate_lock:
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        assert mgr.remove(1)                               # the queue's alone: [2, 3, 4]
    assert _wait(lambda: b._mirror == "step", timeout=5), b._mirror
    spot = b._spot_at()
    assert spot is not None and mgr.queue.item_at(spot[0]).track_id == "track-3", (
        spot, spot and mgr.queue.item_at(spot[0]).track_id)


def test_a_full_mirror_whose_first_file_is_refused_still_clears_the_playlist(fake, output):
    """The clear of a full mirror rides on the first add HQPlayer takes: a
    first file it refuses clears nothing, and what follows must not land
    behind the playlist it held."""
    mgr, b = output
    fake.refuse.add("B/01.flac")
    items = [_item(f"E:/Music/B/0{i}.flac", 20 + i) for i in (1, 2, 3)]
    added, _ = mgr.replace_queue(items, play=False)
    assert fake.playlist == ["file:///E:/Music/B/02.flac", "file:///E:/Music/B/03.flac"]
    assert added == 3 and b._mirror == "step"


def test_a_refused_file_re_bound_to_another_copy_is_handed_over(fake, output):
    """A refusal is of a file: a slot whose refused file is re-bound to
    another copy of its track is no gap any more, and HQPlayer's playlist
    follows the re-bind with the new copy in it."""
    mgr, b = output
    b.stop()
    _stopped(mgr, fake)
    fake.refuse.add("A/02.flac")
    fake.restart()                                   # back stopped: the queue afresh
    assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                           "file:///E:/Music/A/03.flac"]
                 and b._mirror == "step", timeout=10)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert b.gap(mgr.queue.item_at(2)) == hb.REFUSED_HERE
    with mgr._mutation():
        _move(mgr, 2, "E:/Music/B/02.flac", 20)
        b.queue_changed("rebind")
    assert b.gap(mgr.queue.item_at(2)) is None
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/B/02.flac",
                             "file:///E:/Music/A/03.flac"]


def test_a_track_added_while_the_mirror_is_lost_is_read_for_this_hqplayer(fake, fake_b,
                                                                          two_libraries):
    """An append the queue takes alone, the mirror lost, reads its way in
    for the HQPlayer driven all the same: a file of the other's library is a
    gap named at once, and HQPlayer is never handed it when it gets the queue
    back."""
    mgr, settings_router, queue = two_libraries
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    assert mgr.queue.snapshot() == queue
    b = mgr.active
    with fake_b._lock:
        fake_b.state, fake_b.track = int(PlaybackState.PLAYING), 1
    with mgr._mutate_lock:
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        assert mgr.append([_held_by("D:/Library/L/09.flac", 9, 5)]) == 1
        assert mgr.playlist()["tracks"][-1].get("gap") == "held in another HQPlayer's library"
    assert _wait(lambda: b._mirror in ("step", "tail"), timeout=5), b._mirror
    assert not any(c == "PlaylistAdd" and "Library/L/" in a["uri"] for c, a in fake_b.commands)


def test_a_spot_on_a_gap_starts_the_next_slot_hqplayer_holds_from_its_start(fake, fake_b,
                                                                            two_libraries):
    """Play from a spot on a slot this HQPlayer does not hold starts the
    next one it holds, from 0 s: the second belonged to the track the spot
    was taken on."""
    mgr, settings_router, queue = two_libraries
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    b = mgr.active
    b._set_spot(queue[2], 90)                           # a file of the other library
    fake_b.commands.clear()
    assert b.play()
    assert [(c, a) for c, a in fake_b.commands if c in ("SelectTrack", "Seek")] == [
        ("SelectTrack", {"index": "2"})]
    assert fake_b.playlist[fake_b.track - 1] == "file:///E:/Music/A/04.flac"


# -- The connection's waits, ended from another thread (2026-10-13) ------------------
# A socket closed by a thread that does not read it races the one that does:
# every wait — a read, a connect — watches a wake channel beside its socket,
# and the thread that waits closes its own socket once woken.

def _closes(monkeypatch) -> list:
    """Every socket.close from here on: (the thread that made it, the socket)."""
    made = []
    close = socket.socket.close

    def recorded(sock):
        made.append((threading.current_thread().name, sock))
        close(sock)
    monkeypatch.setattr(socket.socket, "close", recorded)
    return made


def test_the_node_stop_closes_no_socket_a_request_reads(fake, monkeypatch):
    """The node stop wakes a request waiting on HQPlayer — a DSP change's
    answer held through a build — and the request's own thread closes the
    socket: the stopping thread closes none another thread reads."""
    _limit(monkeypatch, 30.0)
    link = _link()
    fake.build("SetFilter", 30.0, answer="last")
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    change = next(t for t in threading.enumerate() if t.name == "hqp-dsp-change")
    held = link.client.socket
    made = _closes(monkeypatch)
    t0 = time.monotonic()
    hl.close_all("the node is stopping")
    change.join(2)
    assert not change.is_alive() and time.monotonic() - t0 < 2
    assert [who for who, sock in made if sock is held] == ["hqp-dsp-change"]


@pytest.mark.parametrize("run", range(int(os.environ.get("SAUTIUM_LOOP_RUNS", "3"))))
def test_the_node_stop_lets_go_of_everything_within_two_seconds_again_and_again(
        fake, output, monkeypatch, run):
    """The node stop of the test above, run again and again: a socket a
    close raced lost a read its whole wait now and then
    (SAUTIUM_LOOP_RUNS=40 for a long run)."""
    test_the_node_stop_lets_go_of_everything_within_two_seconds(fake, output, monkeypatch)


@pytest.mark.skipif(sys.platform == "win32",
                    reason="Windows' select() limits descriptors by count, not by number")
def test_a_request_and_its_wake_up_work_on_descriptors_past_1023(fake):
    """The waits go through the selectors module's default (epoll, kqueue),
    never select.select, which refuses a descriptor past 1023: a link made
    with a thousand files open answers, and a wake-up ends its wait."""
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 2048:
        if hard != resource.RLIM_INFINITY and hard < 2048:
            pytest.skip("this process may not open 2048 descriptors")
        resource.setrlimit(resource.RLIMIT_NOFILE, (2048, hard))
    held = []
    try:
        while not held or held[-1] < 1100:
            held.extend(os.pipe())
        link = _link()                                   # made now: its descriptors are high
        with link.asking() as c:
            assert c.get_status() is not None
            # read while the question holds it: a link nothing drives keeps
            # no socket past its question (HQP-HERE-1 Q10)
            assert link.client.socket.fileno() > 1023 and link.client._waker.fileno() > 1023
        fake.silence(10)
        threading.Timer(0.3, link.client.interrupt).start()
        t0 = time.monotonic()
        with link.asking() as c:
            assert c.get_status(wait=10) is None
        assert time.monotonic() - t0 < 2
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_an_interrupt_between_the_send_and_the_wait_ends_the_wait_at_once(fake, monkeypatch):
    """A wake-up given after the request went and before its wait began is
    not lost: the wait ends at once. Its flag and byte stay until the owner
    acts on them — the wait that met it — never drained at a wait's start."""
    link = _link()
    with link.asking() as c:
        assert c.get_status() is not None
    fake.silence(5)
    send = HQPlayerClient._send_command

    def sent_then_woken(client, xml):
        ok = send(client, xml)
        client.interrupt()
        return ok
    monkeypatch.setattr(HQPlayerClient, "_send_command", sent_then_woken)
    t0 = time.monotonic()
    with link.asking() as c:
        assert c.get_status(wait=5) is None
        assert c.last_error.result == "interrupted"
    assert time.monotonic() - t0 < 1
    assert not link.client.interrupted()             # spent by the wait that met it


def test_a_close_ends_a_connect_to_an_address_that_never_answers(monkeypatch):
    """A connect is a wait like a read's: a close ends one waiting on an
    address that drops every packet — never after the connect's own two
    seconds — and the request is let go, no failure of HQPlayer's."""
    import hqplayer_client
    monkeypatch.setattr(hqplayer_client, "connect_address", lambda host: "192.0.2.1")
    _fresh_links()
    link = hl.link_for("unreachable.example", 4321)
    connecting = threading.Event()
    connect_ex = socket.socket.connect_ex

    def watched(sock, address):
        err = connect_ex(sock, address)
        if err in hqplayer_client._CONNECTING:
            connecting.set()                         # under way: nothing answered yet
        return err
    monkeypatch.setattr(socket.socket, "connect_ex", watched)
    out = {}

    def ask():
        try:
            with link.asking() as c:
                c.get_status()
        except Exception as e:
            out["error"] = e
    t = threading.Thread(target=ask, daemon=True)
    t.start()
    try:
        if not connecting.wait(1.0):
            pytest.skip("this host does not route TEST-NET-1: the connect fails at once")
        t0 = time.monotonic()
        link.close("the node is stopping")
        t.join(1.5)
        assert not t.is_alive() and time.monotonic() - t0 < 0.5
        assert isinstance(out.get("error"), hl.Dropped), out
        assert link.client.losses == 0
    finally:
        _fresh_links()


def test_a_close_while_a_request_holds_the_connection_outside_a_wait_closes_its_socket(
        fake, monkeypatch):
    """The link closes while a request holds the connection between its
    answer and its end — no wait for the close to wake: the request's own
    thread closes the socket as it lets the connection go, and nothing is
    left open."""
    link = _link()
    c = link.client
    read = c._read_response
    answered, release = threading.Event(), threading.Event()

    def holding(wait, on_late=None, keep=None):
        out = read(wait, on_late, keep)
        answered.set()
        release.wait(5)
        return out
    monkeypatch.setattr(c, "_read_response", holding)

    def ask():
        with link.asking() as hqp:
            hqp.get_status()
    t = threading.Thread(target=ask, daemon=True)
    t.start()
    try:
        assert answered.wait(5)
        link.close("the node is stopping")
    finally:
        release.set()
    t.join(5)
    assert c.socket is None


def test_a_close_ends_a_connect_whose_name_the_resolver_holds(monkeypatch, any_address):
    """A name the resolver takes seconds over — a .local HQPlayer switched
    off — holds no node stop: the lookup is a wait the close ends, and the
    request is let go at once, no failure of HQPlayer's."""
    resolving, release = threading.Event(), threading.Event()
    lookup, connect_ex = socket.getaddrinfo, socket.socket.connect_ex

    def held_lookup(host, *args, **kwargs):
        if host == "hqplayer.local":
            resolving.set()
            release.wait(10)
            raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")
        return lookup(host, *args, **kwargs)

    def held_connect(sock, address):
        if address[0] == "hqplayer.local":           # a name looked up inside the connect
            resolving.set()
            release.wait(10)
            return errno.EHOSTUNREACH
        return connect_ex(sock, address)
    monkeypatch.setattr(socket, "getaddrinfo", held_lookup)
    monkeypatch.setattr(socket.socket, "connect_ex", held_connect)
    _fresh_links()
    link = hl.link_for("hqplayer.local", 4321)
    out = {}

    def ask():
        try:
            with link.asking() as c:
                c.get_status()
        except Exception as e:
            out["error"] = e
    t = threading.Thread(target=ask, daemon=True)
    t.start()
    try:
        assert resolving.wait(2)
        t0 = time.monotonic()
        link.close("the node is stopping")
        t.join(1.5)
        assert not t.is_alive() and time.monotonic() - t0 < 0.5
        assert isinstance(out.get("error"), hl.Dropped), out
        assert link.client.losses == 0
    finally:
        release.set()
        _fresh_links()


@pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="counts the descriptors in /dev/fd")
def test_a_thousand_links_opened_and_closed_leave_no_descriptor_behind(fake):
    """A client's wake channel closes with it: a thousand links that each
    asked HQPlayer once and closed leave the descriptors as they were (the
    fake's own sockets close as the links' do)."""
    def count() -> int:
        return len(os.listdir("/dev/fd"))
    _fresh_links()
    base = count()
    for _ in range(1000):
        link = hl.link_for("127.0.0.1", fake.port)
        with link.asking() as c:
            assert c.get_status() is not None
        link.close("the test opens another")
    assert _wait(lambda: count() <= base, timeout=10), (count(), base)


def test_a_new_queues_play_that_builds_after_its_answer_is_watched(fake, output, monkeypatch):
    """A Play HQPlayer answers before its build, the start of a new queue,
    with the plain wait below the build: the request after it waits as the
    Play may make it — watched, up to the build limit — so the silence is
    said as a build, no question meets it, and no connection is dropped."""
    mgr, b = output
    _quick_polls(monkeypatch)
    link = _link()
    link.client.timeout = 1.0                           # the plain wait, scaled below the build
    buildings = _seen(mgr, "building")
    fake.build("Play", 3.0)                             # answered, then silent
    connections = link.client.connections
    mgr.replace_queue([_item(f"E:/Music/C/0{i}.flac", 200 + i) for i in range(1, 4)], play=True)
    playback_clocks.passes(4.5)
    assert any(buildings), "the build was never said"
    assert link.client.connections == connections, "a request timed out in the build"


def test_a_short_start_build_after_a_play_answered_first_is_said(fake, output, monkeypatch):
    """The same at the shipped waits: a start of 2.5 s after a Play answered
    first (an SDM start) is a build on the status, not a question's wait."""
    mgr, b = output
    _quick_polls(monkeypatch)
    buildings = _seen(mgr, "building")
    fake.build("Play", 2.5)
    mgr.replace_queue([_item(f"E:/Music/C/0{i}.flac", 200 + i) for i in range(1, 4)], play=True)
    playback_clocks.passes(4.0)
    assert any(buildings), "the build was never said"


def test_a_stop_answered_first_lets_the_replaces_add_wait_its_silence(fake, output):
    """A command behind a Stop waits the Stop's short silence out, up to
    STOP_ANSWER_S: a replace's own add after its Stop — answered at once and
    silent 2 s, longer than the plain wait — goes through."""
    mgr, b = output
    link = _link()
    link.client.timeout = 1.0
    fake.build("Stop", 2.0, answer="first")
    added, _ = mgr.replace_queue([_item(f"E:/Music/D/0{i}.flac", 300 + i) for i in range(1, 4)],
                                 play=False)
    assert added == 3 and b._mirror == "step"


def test_a_command_waiting_behind_a_held_status_past_its_wait_is_refused(fake, monkeypatch):
    """Past STOP_ANSWER_S HQPlayer is not answering, said before the held
    Status gives the connection on: a command waiting for it is refused with
    that line, never sent into the silence. Forced: the held Status's thread
    is held up 0.2 s right after its request."""
    monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    link = _link()
    link.client.waits.update(hl._command_waits())
    real = hl.HqpLink._end_scope

    def held_up(self):
        if threading.current_thread().name == "hqp-held-status":
            time.sleep(0.2)
        return real(self)
    monkeypatch.setattr(hl.HqpLink, "_end_scope", held_up)
    fake.build("Stop", 3.0, answer="first")       # answered at once, then silent
    with link.command("transport"):
        assert link.client.stop()
    assert _wait(lambda: [c for _, c in fake.arrivals] == ["Stop", "Status"], timeout=3)
    out = {}

    def press():
        try:
            with link.command("transport"):
                out["ok"] = link.client.play()
        except Exception as e:
            out["error"] = e
    p = threading.Thread(target=press, daemon=True)
    p.start()
    p.join(4)
    assert isinstance(out.get("error"), hl.NotAnswering), out
    assert "Play" not in [c for _, c in fake.arrivals]


def test_the_scan_reads_an_unfinished_build_as_busy(fake, monkeypatch):
    """The picker's scan reads the HQPlayer driven by its link: past a build
    it did not finish it is busy — listed with control and its row — never
    asked into the silence and read as answering discovery only."""
    import asyncio

    import async_upnp_client.search as search
    import hqp_library
    import tls_gen
    from routers import player
    from routers import settings as settings_router
    _limit(monkeypatch, 0.5)
    link = _link()
    fake.build("SetFilter", 30, answer="last")
    with link.command("dsp"):
        assert not link.client.set_filter(1)
    assert link.busy() == hl.UNFINISHED

    async def no_search(*a, **k):
        return None

    async def sweep(found, found_hqp, course):
        found_hqp["127.0.0.1"] = {"name": "fake", "product": "Signalyst HQPlayer Fake"}
    real = hqp_library.resolve_endpoint
    monkeypatch.setattr(hqp_library, "_HASH_TIMEOUT", 0.5)
    monkeypatch.setattr(hqp_library, "resolve_endpoint", lambda host, port: real(host, fake.port))
    monkeypatch.setattr(hl, "link_for", lambda host, port, _real=hl.link_for: _real(host, fake.port))
    monkeypatch.setattr(search, "async_search", no_search)
    monkeypatch.setattr(player, "_unicast_sweep", sweep)
    monkeypatch.setattr(tls_gen, "detect_private_host_ips", lambda: [])
    monkeypatch.setattr(hqp_library, "endpoint_by_address", lambda host, port: {"id": 9})
    monkeypatch.setattr(player, "_dlna_pins", lambda: {})
    monkeypatch.setattr(player, "_hqplayer_entries", lambda: [])
    monkeypatch.setattr(player, "_hqp_discovered", {})
    monkeypatch.setattr(player, "_dlna_reached", None)
    monkeypatch.setattr(player, "_hqp_scanned", False)
    monkeypatch.setattr(player, "_scan_said", {"boot": "test", "seq": 0, "running": None, "last": None})
    monkeypatch.setattr(settings_router, "_read", lambda key, *a, **k: None)
    n = len(fake.arrivals)
    asyncio.run(player._scan_run())
    entry = player._hqp_discovered[("127.0.0.1", 4321)]
    assert entry["control"] is True and entry["endpoint_id"] == 9, entry
    assert fake.arrivals[n:] == []


def test_a_repick_under_another_alias_moves_the_meter_too(fake, listens, monkeypatch):
    """The link dials the alias chosen last, and the meter of the HQPlayer
    driven follows it: a re-pick under another alias changes nothing in
    playback, and the meter stream is opened at the new one."""
    import auth_hmac
    import hqplayer_client
    from playback import hqp_meter
    from playback import manager as manager_mod
    monkeypatch.setattr(auth_hmac, "is_own_address",
                        lambda h: (h or "").lower() in ("nowhere.alias", "127.0.0.1", "localhost"))
    real = hqplayer_client.connect_address
    monkeypatch.setattr(hqplayer_client, "connect_address",
                        lambda h: "::1" if h == "nowhere.alias" else real(h))
    monkeypatch.setattr(settings, "hqplayer_host", "nowhere.alias")
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert hqp_meter.meter._target == ("nowhere.alias", fake.port + 1)
        router = _picker(monkeypatch, fake)
        _pick(router, hqplayer={"host": "127.0.0.1", "port": fake.port})
        assert mgr.active is b and _link().host == "127.0.0.1"
        assert hqp_meter.meter._target == ("127.0.0.1", fake.port + 1)
    finally:
        mgr.active.shutdown()


def test_a_send_that_failed_ends_no_unfinished_build(fake, monkeypatch):
    """An unfinished build ends with HQPlayer's next answer — never with the
    answer an earlier request of the same thread had: a send that fails
    reads no answer at all."""
    _limit(monkeypatch, 0.5)
    link = _link()
    with link.asking() as c:
        assert c.get_status() is not None            # this thread's last read was answered
    fake.build("SetFilter", 30, answer="last")

    def change():
        with link.command("dsp"):
            link.client.set_filter(1)
    t = threading.Thread(target=change, daemon=True)
    t.start()
    t.join(5)
    assert link.build.state is not None and link.build.state.get("unfinished")

    def failing(client, xml):
        client._io_error = "send failed: [Errno 54] Connection reset by peer"
        client.losses += 1
        client.disconnect()
        return False
    monkeypatch.setattr(HQPlayerClient, "_send_command", failing)
    with link.asking() as c:
        assert c.get_info() is None
    assert link.build.state is not None and link.build.state.get("unfinished")


def test_a_waiter_that_leaves_the_head_of_the_line_wakes_the_next(fake, monkeypatch):
    """The head of the line for the connection refused — a retire — wakes
    the one behind it: the Stop a retiring link owes gets the free
    connection. Forced: the head is held up 0.2 s between being woken and
    looking again."""
    link = _link()
    fake.service["GetInfo"] = 0.5
    late_item = link.item("late_stop", link.accept("switch"))
    link._late_stop = object()          # the link stays retiring: a late Stop is owed

    class Slow(threading.Condition):
        def wait(self, timeout=None):
            r = super().wait(timeout)
            if threading.current_thread().name == "x-question":
                self.release()
                time.sleep(0.2)
                self.acquire()
            return r
    link._conn = Slow()
    out = {}

    def owner():
        with link.asking() as c:
            out["o"] = c.get_info()

    def x():
        try:
            with link.asking() as c:
                out["x"] = c.get_status()
        except Exception as e:
            out["x"] = e

    def late():
        link._local.item = late_item
        link._local.late = True
        try:
            with link.asking() as c:
                out["l"] = c.get_status()
        except Exception as e:
            out["l"] = e
    o = threading.Thread(target=owner, daemon=True)
    o.start()
    assert _wait(lambda: any(c == "GetInfo" for _, c in fake.arrivals), timeout=3)
    tx = threading.Thread(target=x, daemon=True, name="x-question")
    tx.start()
    assert _wait(lambda: len(link._waiting) == 1, timeout=3)
    tl = threading.Thread(target=late, daemon=True, name="hqp-late-stop")
    tl.start()
    assert _wait(lambda: len(link._waiting) == 2, timeout=3)
    assert _wait(lambda: any(w[2] == "out" and w[3] == "GetInfo" for w in fake.wire), timeout=3)
    link.retire("another HQPlayer was chosen")
    tl.join(2)
    assert not tl.is_alive(), "the late Stop's Status never got the free connection"


# -- The mirror's last rows (2026-10-13) -----------------------------------------------

def _followed(b, monkeypatch) -> threading.Event:
    """Set once the reconverge's step (_follow_queue) has run."""
    done = threading.Event()
    follow = b._follow_queue

    def followed(*a, **k):
        try:
            return follow(*a, **k)
        finally:
            done.set()
    monkeypatch.setattr(b, "_follow_queue", followed)
    return done


def test_the_same_file_queued_twice_names_no_slot_for_a_repair(fake, output, monkeypatch):
    """The same file queued twice (an album added again): lost through a
    silence after removals before the playing slot, HQPlayer's entry names
    two slots of the queue — no verdict for a repair, nothing removed from
    under what it is about to play: the mirror stays lost, the play press
    rebuilds."""
    mgr, b = output
    a = "E:/Music/A/01.flac"
    items = ([_item(f"E:/Music/P/0{i}.flac", 50 + i) for i in (1, 2, 3)]
             + [_item(a, 1), _item("E:/Music/A/02.flac", 2), _item("E:/Music/A/03.flac", 3),
                _item(a, 1)])
    added, _ = mgr.replace_queue(items, play=False)
    assert added == 7
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 4, 5.0   # the first A
    assert _wait(lambda: mgr._latest_status.get("track_index") == 4)
    before = list(fake.playlist)
    followed = _followed(b, monkeypatch)
    with mgr._mutate_lock:
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")      # through a silence
        for _ in range(3):
            assert mgr.remove(1)                                     # the queue's alone: [A, B, C, A]
    assert followed.wait(5)
    assert b._mirror == "lost" and fake.playlist == before
    assert (fake.state, fake.track) == (int(PlaybackState.PLAYING), 4)


def test_a_play_next_on_a_drifted_tail_never_removes_the_entry_read(fake, output, monkeypatch):
    """A playlist that is no mirror is not edited by the queue's places: a
    tail mirror that drifted (an entry added in HQPlayer's own window) takes
    a play-next in the queue alone, and the sound never stops."""
    mgr, b = output
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    _tail(mgr, b, fake)          # HQPlayer [01, X09, 02, 03, 04] reads entry 3 = queue slot 2
    with fake._lock:
        fake.playlist.append("file:///Elsewhere/theirs.flac")    # an edit in HQPlayer's window
    assert _wait(lambda: b._mirror == "drift", timeout=5), b._mirror
    fake.commands.clear()
    assert mgr.append([_item("E:/Music/A/07.flac", 7)], position="next") == 1
    assert [c for c, _ in fake.commands if c in ("PlaylistRemove", "PlaylistAdd")] == []
    assert (fake.state, fake.playlist[fake.track - 1]) == (
        int(PlaybackState.PLAYING), "file:///E:/Music/A/02.flac")
    assert [it.track_id for it in mgr.queue.snapshot()][:3] == ["track-1", "track-2", "track-7"]


def test_the_tail_repair_never_removes_the_entry_hqplayer_moved_on_to(fake, output, monkeypatch):
    """The tail is repaired without stopping the sound: HQPlayer may move on
    while the URIs are made (they may transcode or cut), and the repair reads
    its entry again in its own sequence — the entry it moved on to is never
    removed from under it; the repair is due again at its next answer."""
    mgr, b = output                                   # HQPlayer plays entry 1 of [01, 02, 03]
    uri_for = b._uri_for

    def advancing(it):
        with fake._lock:
            if fake.track == 1:
                fake.track, fake.position = 2, 0.0     # 01 ended meanwhile: HQPlayer plays 02
        return uri_for(it)
    followed = _followed(b, monkeypatch)
    with mgr._mutate_lock:
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        assert mgr.remove(2)                           # the queue's alone: [01, 03]
        b._uri_for = advancing
    assert followed.wait(5)
    assert fake.state == int(PlaybackState.PLAYING), (fake.state, fake.track, fake.playlist)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"


@pytest.mark.parametrize("press", ["next", "previous"])
def test_next_or_previous_at_the_queues_end_sends_nothing_to_a_playlist_that_is_no_mirror(
        fake, output, press):
    """Next at the queue's last slot, Previous at its first, on a playlist
    that is no mirror: nowhere to go in the queue, and HQPlayer's own Next or
    Previous would move it in a playlist that is not the queue's — nothing is
    sent."""
    mgr, b = output
    with fake._lock:
        fake.track = 1 if press == "previous" else 3
        fake.playlist.insert(0, "file:///Elsewhere/theirs.flac")    # entries of another's
        fake.track += 1
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks", by="refusal")
    want = "track-1" if press == "previous" else "track-3"
    assert _wait(lambda: mgr._latest_status.get("track_id") == want, timeout=5)
    fake.commands.clear()
    assert getattr(b, press)() is None                  # the queue's end
    assert [c for c, _ in fake.commands if c in ("Next", "Previous", "Stop", "PlaylistAdd")] == []


# -- The play press: the newest word wins, one rebuild (2026-10-13) -----------------------
# A play press on a playlist that is no mirror hands HQPlayer the queue once,
# off the queue lock, and starts the newest of the play intents made while it
# ran — each numbered as it came — unless a newer one superseded it.

def _album_of(mgr, n):
    """The queue: n tracks of album A, HQPlayer's playlist their mirror."""
    mgr.queue.replace([_item(f"E:/Music/A/{i:02d}.flac", i) for i in range(1, n + 1)])


def _pressing_slowly(mgr, b, fake, n=3, add=0.4):
    """Lost and stopped on a queue of `n`: a play press rebuilds it, each
    add taking `add` s — the window the person's next words land in."""
    if n != 3:
        with mgr._mutate_lock:
            _album_of(mgr, n)
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer came back with a different playlist (restarted?)", by="refusal")
    fake.service["PlaylistAdd"] = add
    fake.commands.clear()


def _adding(fake):
    assert _wait(lambda: any(c == "PlaylistAdd" for c, _ in fake.commands), timeout=5)


def _rebuilds(fake) -> int:
    return sum(1 for c, a in fake.commands if c == "PlaylistAdd" and a.get("clear") == "1")


def _settled(fake, timeout=10, *, tick_held=False):
    """The press is over, and what it owed went or was dropped: its threads
    ended, and the poller back at its wait after the read their end asked
    for (World.rest). `tick_held`: the test holds a tick of the poller open
    itself (_holding_ticks) — what the press set off has ended, the poller
    is the test's."""
    assert _wait(lambda: not any(t.name in ("hqp-press", "hqp-start")
                                 for t in threading.enumerate()), timeout=timeout)
    if tick_held:
        fake.world.reactions.ended(but=fake.world.parked)
    else:
        fake.world.rest()


def _quick(fn):
    t = time.monotonic()
    out = fn()
    took = time.monotonic() - t
    assert took < 0.5, f"the route waited {took:.2f} s for the rebuild"
    return out


def test_play_pause_play_during_a_rebuild_is_one_rebuild_and_plays(fake, output, monkeypatch):
    """Play, Pause, Play while the press hands HQPlayer the queue — each
    route answered at once: one rebuild, and the last word, Play, plays."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _pressing_slowly(mgr, b, fake)
    assert _quick(player_router.play)["ok"]
    _adding(fake)
    assert _quick(player_router.pause) == {"ok": True, "starts": None}
    assert _quick(player_router.play)["starts"]["track_id"] == "track-1"
    _settled(fake)
    assert _rebuilds(fake) == 1
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_play_pause_play_during_a_rebuild_ends_playing(fake, output):
    """The person's last word wins: a Play joining a press after a Pause
    made while it rebuilds is a start of its own — HQPlayer plays."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.5)
    assert b.play()
    _adding(fake)
    paused = threading.Thread(target=b.pause, daemon=True)
    paused.start()
    assert _wait(lambda: not paused.is_alive() or _link().lock._waiting, timeout=5)
    assert b.play()
    paused.join(10)
    _settled(fake)
    assert _rebuilds(fake) == 1
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_a_play_route_takes_the_queue_lock_only_to_attach(fake, output, monkeypatch):
    """A play intent on an output attached and answering takes no queue
    lock: it never waits for a queue edit in flight — the press it leads to
    reads the queue once the edit is done."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _pressing_slowly(mgr, b, fake, add=0.0)
    answered = threading.Event()
    with mgr._mutate_lock:                           # a queue edit still committing
        pressing = threading.Thread(target=lambda: (player_router.play(), answered.set()), daemon=True)
        pressing.start()
        assert answered.wait(2)
    pressing.join(5)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_a_tap_during_a_rebuild_starts_the_tapped_track_from_its_start(fake, output, monkeypatch):
    """Play from a spot (track 2 at 0:30), then a tap on the 7th track while
    the press rebuilds: one rebuild, the 7th from 0 s — the second is the
    spot's alone."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _pressing_slowly(mgr, b, fake, n=8, add=0.2)
    b._set_spot(mgr.queue.item_at(2), 30)
    pressed = _quick(player_router.play)
    _adding(fake)
    tapped = _quick(lambda: player_router.jump(player_router.JumpRequest(index=7)))
    _settled(fake)
    assert _rebuilds(fake) == 1
    assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek")] == [
        ("SelectTrack", {"index": "7"})]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 7
    # each route said at once which track was to start
    assert pressed.get("starts") == {"index": 2, "track_id": "track-2", "position": 30}
    assert tapped.get("starts") == {"index": 7, "track_id": "track-7", "position": 0}


def test_next_twice_during_a_rebuild_moves_the_target_two_on(fake, output, monkeypatch):
    """Next and Next while the press rebuilds count from its target: the
    third track starts, from its start."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _pressing_slowly(mgr, b, fake, n=5)
    said = [_quick(player_router.play)]
    _adding(fake)
    said += [_quick(player_router.next_track), _quick(player_router.next_track)]
    _settled(fake)
    assert _rebuilds(fake) == 1
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 3
    assert [(s.get("starts") or {}).get("index") for s in said] == [1, 2, 3]


@pytest.mark.parametrize("plays", [True, False])
def test_a_new_queue_during_a_rebuild_drops_the_old_queues_start(fake, output, plays):
    """A replace while the press rebuilds (a new generation): the old
    queue's start never goes — HQPlayer holds the new queue, playing it
    when the replace plays, else stopped."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.3)
    assert b.play()
    _adding(fake)
    album = [_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in range(1, 3)]
    mgr.replace_queue(album, play=plays)
    _settled(fake)
    assert fake.playlist == ["file:///E:/Music/B/01.flac", "file:///E:/Music/B/02.flac"]
    selects = [i for i, (c, _) in enumerate(fake.commands) if c == "SelectTrack"]
    assert not selects, [fake.commands[i] for i in selects]       # the old queue's start
    assert fake.state == int(PlaybackState.PLAYING if plays else PlaybackState.STOPPED)
    assert b._mirror == "step"


def test_the_target_removed_during_a_rebuild_starts_the_next_track(fake, output):
    """The press's target leaves the queue while HQPlayer takes it: the
    start goes from the next track, at its start — on the entry HQPlayer
    holds it at, the playlist (which still holds the removed one) no mirror
    until the next play press."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.3)
    b._set_spot(mgr.queue.item_at(2), 30)
    assert b.play()
    _adding(fake)
    assert mgr.remove(2)
    _settled(fake)
    assert _rebuilds(fake) == 1
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac"
    assert "Seek" not in [c for c, _ in fake.commands]
    assert b._mirror == "drift"


def test_queue_edits_during_a_rebuild_never_wait_for_it_and_an_append_follows(fake, output):
    """A queue edit while the press rebuilds is the queue's — answered at
    once, never held behind the rebuild's adds; an append is handed to
    HQPlayer behind what it took, and HQPlayer holds the queue in step."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.5)
    assert b.play()
    _adding(fake)
    assert _quick(lambda: mgr.append([_item("E:/Music/A/04.flac", 4)])) == 1
    _settled(fake)
    assert fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in range(1, 5)]
    assert b._mirror == "step" and _rebuilds(fake) == 1
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_a_pause_while_a_press_finds_the_mirror_again_stops_hqplayer_there(fake, output):
    """A press that finds HQPlayer's playlist the queue's again (a
    reconverge got there first) rebuilds nothing; a Pause made meanwhile is
    still the last word: HQPlayer stops, at the track the press was to
    start — never playing on."""
    mgr, b = output
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks", by="refusal")
    fake.commands.clear()
    with mgr._mutate_lock:                           # a queue edit still committing
        assert b.select(3)                           # a tap: the press, waiting to begin
        b._in_step()                                 # ...as a reconverge got there first
        assert b.pause()
    _settled(fake)
    assert "PlaylistAdd" not in [c for c, _ in fake.commands]
    assert "Stop" in [c for c, _ in fake.commands]
    assert fake.state == int(PlaybackState.STOPPED)
    assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 3, "position": 0})


def test_a_press_from_the_spot_spends_it(fake, output):
    """A start from the spot spends it — a later Pause, Play resumes
    where it paused, never back at the spot."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.0)
    b._set_spot(mgr.queue.item_at(2), 30)
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake) and fake.track == 2, timeout=10)
    _settled(fake)
    assert b._spot is None
    with fake._lock:
        fake.position = 104.0
    assert b.pause()
    n = len(fake.commands)
    assert b.play()
    assert [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")] == ["Play"]


def test_a_tap_press_spends_an_older_spot(fake, output):
    """A tap that starts another track spends the spot it read."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.0)
    b._set_spot(mgr.queue.item_at(2), 30)
    assert b.select(3)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 3, timeout=10)
    _settled(fake)
    assert b._spot is None


def test_a_start_dropped_after_a_newer_start_played_puts_no_spot_back(fake, output, monkeypatch):
    """A start left for later (a reorder made while paused, its start owed)
    is dropped by a tap that started first: its spot is not put back —
    HQPlayer plays the tapped track, and a Pause, Play resumes it."""
    from playback.base import ReorderPlan
    mgr, b = output
    with fake._lock:
        fake.state, fake.position = int(PlaybackState.PAUSED), 120.0
    assert _wait(lambda: mgr._latest_status.get("state") == "paused")
    items = mgr.queue.snapshot()
    plan = ReorderPlan(seamless=False, status_idx=1, new_status_idx=2,
                       old_before=[], new_before=[items[1]], old_after=items[1:],
                       new_after=[items[2]], order=[items[1], items[0], items[2]],
                       position=120, resume=True)
    with mgr._mutation():
        b.queue_reorder(plan)
        mgr.queue.reorder(plan.order)
    owed = b._local.start                            # the reorder's start, not sent yet
    b._local.start = None
    assert b.select(3)                               # a tap takes HQPlayer first
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake) and fake.track == 3)
    b._local.start = owed
    b.queue_start()                                  # superseded: not sent
    assert b._spot is None
    with fake._lock:
        fake.position = 64.0
    assert b.pause()
    n = len(fake.commands)
    assert b.play()
    assert [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")] == ["Play"]


def test_a_start_hqplayer_takes_after_it_was_given_up_spends_the_spot(fake, listens, monkeypatch):
    """A tap whose SelectTrack HQPlayer answers only past the build limit is
    given up (a build it did not finish) — then HQPlayer plays the tapped
    track: the start was taken after all, and the spot from before it is
    spent at HQPlayer's first answer. Pause, then Play resumes the tapped
    track, never the old spot."""
    mgr = _album(3)
    b = _attach(mgr)
    try:
        _stopped_at_spot(fake, mgr, monkeypatch)    # queue [3, 2, 1], spot track-2 at 150 s
        assert b._spot is not None and b._spot[0].track_id == "track-2"
        _limit(monkeypatch, 1.0)
        fake.build("SelectTrack", 2.0, answer="last")
        assert not b.select(1)                      # given up: did not finish building
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1
                     and _link().build.state is None
                     and mgr._latest_status.get("state") == "playing")
        assert _wait(lambda: b._spot is None, timeout=3)
        assert b.pause()
        assert _wait(lambda: mgr._latest_status.get("state") == "paused")
        fake.commands.clear()
        assert b.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
        assert [(c, a) for c, a in fake.commands if c in ("SelectTrack", "Seek", "Play")] == [
            ("Play", {})]
    finally:
        b.shutdown()


def test_a_start_given_up_because_a_newer_word_came_is_superseded_not_unreachable(fake, output):
    """A start that met someone else's build waits for its end; a newer
    intent accepted meanwhile gives it up — work no longer wanted: its
    attempt is interrupted, never "HQPlayer did not answer"."""
    from playback.base import ReorderPlan
    mgr, b = output
    items = mgr.queue.snapshot()
    plan = ReorderPlan(seamless=False, status_idx=1, new_status_idx=2,
                       old_before=[], new_before=[items[1]], old_after=items[1:],
                       new_after=[items[2]], order=[items[1], items[0], items[2]],
                       position=10, resume=True)
    with mgr._mutation():
        b.queue_reorder(plan)
        att = b._attempt
        mgr.queue.reorder(plan.order)
    fake.build("SetFilter", 2.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})    # someone else's build, before the start
    b.queue_start()                                  # meets it: waits in the background
    assert _wait(lambda: any(t.name == "hqp-start" for t in threading.enumerate()), timeout=3)
    _link().accept("transport")                      # a newer word
    assert _wait(lambda: att.verdict is not None, timeout=8)
    assert att.verdict["code"] == "interrupted", (att.verdict, att.error)


def test_a_newer_dsp_change_supersedes_a_resume_that_became_a_press(fake, output, caplog):
    """A DSP change's resume is superseded by a newer DSP change — on a
    playlist that is no mirror too, where the resume is a start of a play
    press: the second change, made while the press takes the queue, leaves
    HQPlayer stopped. Nothing says it resumed while it was only pressed."""
    caplog.set_level("INFO", logger="playback.hqp_backend")
    mgr, b = output
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    fake.service["PlaylistAdd"] = 0.4
    fake.build("SetFilter", 1.0, answer="last", stops=True)
    fake.commands.clear()
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})    # stops HQPlayer for good
    assert _wait(lambda: any(c == "PlaylistAdd" and a.get("clear") == "1"
                             for c, a in fake.commands), timeout=10)   # its resume: the press
    assert "resumed playback after a DSP change" not in caplog.text
    out = hb.change_dsp({"shaper": "s2"})               # a newer change, while the press rebuilds
    assert out["ok"], out
    n = len(fake.commands)
    _settled(fake)
    assert [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")] == []
    assert fake.state == int(PlaybackState.STOPPED)


def test_a_dsp_change_behind_a_replaces_adds_leaves_the_new_queue_playing(fake, output,
                                                                         monkeypatch):
    """A filter changed at once after an album was played: the change waits
    for the replace's adds, and the entry it would resume is read on its own
    hold — the old queue's is none of the queue's now: nothing resumes, and
    the replace's Play, sent once the change is over, stands."""
    mgr, b = output
    fake.service["PlaylistAdd"] = 0.4
    changed = threading.Event()
    run = hb._DspChange._run

    def ran(self):
        try:
            run(self)
        finally:
            changed.set()
    monkeypatch.setattr(hb._DspChange, "_run", ran)
    queue_start = HqpBackend.queue_start

    def held_start(self):
        if threading.current_thread() is t:          # the replace's Play
            changed.wait(10)
        return queue_start(self)
    monkeypatch.setattr(HqpBackend, "queue_start", held_start)
    album = [_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in range(1, 4)]
    t = threading.Thread(target=lambda: mgr.replace_queue(album, play=True), daemon=True)
    t.start()
    assert _wait(lambda: any(c == "PlaylistAdd" and "B/01" in a.get("uri", "")
                             for c, a in fake.commands), timeout=5)
    # the status a reader would have: the old queue still playing, no tick since the Stop
    mgr._latest_status = {**mgr._latest_status, "state": "playing", "track_index": 1,
                          "position": 42}
    fake.build("SetFilter", 1.0)
    hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    t.join(10)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/B/01.flac", timeout=8)


def test_a_switch_away_never_waits_for_the_owed_stops_teardown(fake, output, monkeypatch):
    """The new output starts once the owed Stop went: the switch waits for
    neither the Stop's answer (HQPlayer tearing its output down) nor, when
    that answer never comes, the Stop's whole wait."""
    mgr, b = output
    _away(monkeypatch, fake)
    fake.service["Stop"] = 3.0                      # answered once the output is torn down
    t0 = time.monotonic()
    told = mgr.activate(None)
    took = time.monotonic() - t0
    mgr.activate("browser")
    assert told is None and took < hl.BUILDING_AFTER_S + 0.4, took
    assert _wait(lambda: "Stop" in [c for _, c in fake.arrivals], timeout=3)


def test_a_switch_away_never_waits_for_the_old_poller(fake, output, monkeypatch):
    """The detach does not wait for the poller: its question waiting for the
    connection behind the owed Stop's teardown is not asked, and the new
    output starts at once."""
    mgr, b = output
    _away(monkeypatch, fake)
    fake.service["Stop"] = 3.0
    release = HqpBackend.release
    released = []

    def release_then_ask(self):
        told = release(self)
        self.poke()                                  # its next question now —
        assert _wait(lambda: _link()._waiting, timeout=3)   # behind the Stop's teardown
        released.append(time.monotonic())
        return told
    monkeypatch.setattr(HqpBackend, "release", release_then_ask)
    mgr.activate(None)
    took = time.monotonic() - released[0]
    mgr.activate("browser")
    assert took < 0.5, took


def test_a_switch_from_a_silent_hqplayer_never_waits_behind_the_pollers_question(
        fake, output, monkeypatch):
    """HQPlayer silent with no build of ours, the poller's Status the
    request it leaves unanswered: the owed Stop's Status waits for the
    connection holding the command lock — the detach does not wait for it,
    and the switch returns within a second, the Stop owed."""
    mgr, b = output
    _away(monkeypatch, fake)
    n = len(fake.arrivals)
    fake.silence(8.0)
    assert _wait(lambda: "Status" in [c for _, c in fake.arrivals[n:]], timeout=3)
    t0 = time.monotonic()
    told = mgr.activate(None)
    took = time.monotonic() - t0
    mgr.activate("browser")
    assert told == hl.STOP_OWED_SILENT
    assert took < hl.BUILDING_AFTER_S + 0.4, took


def test_a_switch_right_after_a_stop_never_waits_out_its_teardown(fake, output, monkeypatch):
    """A person's Stop, then the switch while HQPlayer tears its output down:
    the detach does not wait for that Stop's answer either."""
    mgr, b = output
    _away(monkeypatch, fake)
    fake.service["Stop"] = 3.0
    n = len(fake.arrivals)
    threading.Thread(target=b.stop, daemon=True).start()
    assert _wait(lambda: "Stop" in [c for _, c in fake.arrivals[n:]], timeout=3)
    t0 = time.monotonic()
    mgr.activate(None)
    took = time.monotonic() - t0
    mgr.activate("browser")
    assert took < hl.BUILDING_AFTER_S + 0.4, took


def test_an_address_set_back_to_a_building_hqplayer_supersedes_its_owed_stop(
        fake, fake_b, output, monkeypatch, wall_step):
    """PUT /api/settings/hqplayer back to the HQPlayer the output left while
    it built: the attach is registered before anything is let go, as the
    picker does — the Stop that switch owed it never goes, even if its build
    ends while the other HQPlayer is let go."""
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    fake.build("SetFilter", 1.5)
    came = len(fake.arrivals)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    wall_step()
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    assert mgr.active is not b and mgr.active.link.port == fake_b.port
    let_go = HqpBackend.shutdown
    link_a = b.link

    def slow_shutdown(self):
        if self.link.port == fake_b.port:
            assert _wait(lambda: link_a.build.state is None, timeout=10)   # A's build ends here
            time.sleep(0.5)
        let_go(self)
    monkeypatch.setattr(HqpBackend, "shutdown", slow_shutdown)
    settings_router.put_hqplayer_prefs(settings_router.HqplayerPrefs(host="127.0.0.1",
                                                                     port=fake.port))
    try:
        assert mgr.active.link is link_a
        playback_clocks.passes(0.5)
        assert "Stop" not in [c for _, c in fake.arrivals[came:]]
    finally:
        mgr.active.shutdown()


def _closed_port() -> int:
    """A port on this machine nothing listens on."""
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    return port


def test_an_address_changed_to_an_hqplayer_that_does_not_answer_names_the_output_at_once(
        fake, output, monkeypatch):
    """PUT /api/settings/hqplayer to an address nothing answers at: the
    status names the HQPlayer the output is attached to at once — not the
    detach's "none attached", which stood until the poller said HQPlayer
    away, five misses later."""
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    nobody = _closed_port()
    settings_router.put_hqplayer_prefs(settings_router.HqplayerPrefs(host="127.0.0.1",
                                                                     port=nobody))
    try:
        assert mgr.active is not b and mgr.active.link.port == nobody
        assert mgr.latest_status["output"] == {"type": "hqplayer", "label": "HQPlayer · fake",
                                               "attached": True}
    finally:
        mgr.active.shutdown()


def test_a_track_handed_over_then_removed_from_a_lost_mirror_still_owes_the_stop(
        fake, output, monkeypatch):
    """What HQPlayer was given is ours: a slot removed from the queue alone
    (the mirror lost) while HQPlayer plays it is still stopped by a switch
    away — never left playing undriven beside the new output."""
    mgr, b = output
    _away(monkeypatch, fake)
    b.lose_mirror("HQPlayer refused all 2 tracks of an append", by="refusal")
    assert mgr.remove(1)                             # the queue's alone: HQPlayer plays on
    assert fake.state == int(PlaybackState.PLAYING)
    n = len(fake.arrivals)
    mgr.activate(None)
    mgr.activate("browser")
    assert _wait(lambda: "Stop" in [c for _, c in fake.arrivals[n:]], timeout=5)


def test_a_press_behind_a_reconverge_hands_the_queue_over_once(fake, output):
    """HQPlayer answers again with the mirror lost — the reconverge gives
    it the queue back — and the person presses Play meanwhile: HQPlayer is
    given the queue once, then started."""
    mgr, b = output
    _stopped(mgr, fake)
    fake.service["PlaylistAdd"] = 0.3
    fake.commands.clear()
    with mgr._mutate_lock:
        with fake._lock:
            fake.playlist, fake.track = [], 0       # HQPlayer lost what it held
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")      # through a silence
        assert _wait(lambda: any(t.name == "hqp-reconverge" for t in threading.enumerate()),
                     timeout=5)
    _adding(fake)
    assert b._mirror == "lost"
    assert b.play()                                  # the press, while the queue is handed over
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING), timeout=10)
    _settled(fake)
    assert _rebuilds(fake) == 1


# -- The rest of the fourth round (2026-10-13) ---------------------------------------------

def test_a_loss_after_the_canarys_check_is_not_undone(fake, output, monkeypatch):
    """The canary's read and its verdict are one compare-and-set: a loss
    landing while it compares (a replace HQPlayer refused whole, its Stop
    gone) is not undone by its stale "in step" — the next Play hands
    HQPlayer the queue."""
    mgr, b = output
    armed = threading.Event()
    first = HqpBackend._first_divergence

    def judging(self, playlist, snapshot):
        if armed.is_set() and threading.current_thread().name == "hqp-status-poller":
            armed.clear()
            monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)   # no second look
            with fake._lock:
                fake.playlist = []
            self.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
        return first(self, playlist, snapshot)
    monkeypatch.setattr(HqpBackend, "_first_divergence", judging)
    judged = threading.Event()
    judge = HqpBackend._judge_mirror

    def judging_done(self, *a, **k):
        try:
            return judge(self, *a, **k)
        finally:
            if not armed.is_set():
                judged.set()
    monkeypatch.setattr(HqpBackend, "_judge_mirror", judging_done)
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    armed.set()
    assert _poked(lambda: b, lambda: judged.is_set(), timeout=5)
    assert b._mirror == "lost"
    _stopped(mgr, fake)
    fake.commands.clear()
    assert b.play()
    assert _wait(lambda: any(c == "PlaylistAdd" for c, _ in fake.commands), timeout=5)


def test_reading_tools_go_on_while_hqplayer_refuses_commands_and_say_its_line(fake, output,
                                                                              monkeypatch):
    """HQPlayer answers nothing past a Stop's wait: its commands are refused,
    its questions go on — a reading tool asks and answers, in-process and
    over MCP, and the status tool says the link's own line."""
    import importlib.util
    from tools import definitions
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    spec = importlib.util.spec_from_file_location(
        "assistant_server_reads", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "_output_prefs", settings_router.get_output_prefs)
    monkeypatch.setattr(server, "_backend_get",
                        lambda path, params=None: dict(mgr.latest_status)
                        if path == "/api/player/status" else {})
    monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)
    _link().client.waits.update(hl._command_waits())
    fake.build("Stop", 3.0, answer="last")
    assert not b.stop()
    assert _wait(lambda: _link().silent_since is not None, timeout=3)
    said = server.hqplayer_get_status()
    assert not said.startswith("Error") and hl.NOT_ANSWERING in said, said
    read = definitions._h_hqplayer_get_status()
    assert not read.startswith("Error"), read


def test_the_dsp_setters_are_refused_at_once_while_hqplayer_refuses_commands(
        fake, output, monkeypatch):
    """HQPlayer answers nothing past a Stop's wait: a filter, a shaper or a
    matrix profile the assistant sets — in-process and over MCP — is a
    command, refused at once in the link's own line, never a list read
    waited out into the silence and answered with another line."""
    import importlib.util
    from routers import hqplayer as hqp_router
    from tools import definitions
    mgr, b = output
    settings_router = _picker(monkeypatch, fake)
    spec = importlib.util.spec_from_file_location(
        "assistant_server_setters", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "_output_prefs", settings_router.get_output_prefs)
    monkeypatch.setattr(server, "_backend_get", lambda path, params=None: (
        hqp_router.get_state() if path == "/api/hqplayer/state" else {}))
    monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)
    _link().client.waits.update(hl._command_waits())
    fake.build("Stop", 20.0, answer="last")
    assert not b.stop()
    assert _wait(lambda: _link().silent_since is not None, timeout=3)
    t0 = time.monotonic()
    for said in (server.hqplayer_set_filter("sinc-L"), server.hqplayer_set_shaper("NS9"),
                 server.hqplayer_set_matrix_profile("Room"),
                 definitions._h_hqplayer_set_filter("sinc-L"),
                 definitions._h_hqplayer_set_shaper("NS9"),
                 definitions._h_hqplayer_set_matrix_profile("Room")):
        assert hl.NOT_ANSWERING in said, said
    assert time.monotonic() - t0 < 2


def test_a_radio_begun_while_hqplayer_is_stopped_gives_it_the_seed_back(fake, output):
    """Stopped, HQPlayer reads no entry a radio's clear would keep: what the
    clear leaves is no mirror of the seed the queue keeps, and HQPlayer gets
    the queue back at its next answer."""
    mgr, b = output
    _stopped(mgr, fake)
    mgr.clear_for_radio(lambda: None, station=lambda: None)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1"]   # the seed
    assert _poked(lambda: b, lambda: (fake.playlist == ["file:///E:/Music/A/01.flac"]),
                 timeout=5), fake.playlist


# -- Gaps and refusals, again (2026-10-13) --------------------------------------------
# What HQPlayer refused whole is no gap; a "play next" goes where the queue puts
# it, a gap or a tail mirror around it; refusals belong to the HQPlayer, not to one
# attachment; a gap is never the entry HQPlayer reads.

def _answered_after(fake, command: str) -> bool:
    """Has the poller asked HQPlayer again since `command` went — what the
    node meant to send for it is out by then."""
    sent = [c for c, _ in fake.commands]
    return command in sent and "Status" in sent[sent.index(command) + 1:]


def _canary_judged(monkeypatch) -> list:
    """Every verdict the playlist canary gives from here on (its mirror state
    after it)."""
    judged = []
    judge = hb.HqpBackend._judge_mirror

    def counted(self, playlist, status, **kw):
        out = judge(self, playlist, status, **kw)
        judged.append(self._mirror)
        return out
    monkeypatch.setattr(hb.HqpBackend, "_judge_mirror", counted)
    return judged


def test_every_file_refused_on_a_restart_is_no_gap_and_the_next_play_hands_the_queue_over(
        fake, output, monkeypatch):
    """HQPlayer back from a restart refuses every file of the queue it is
    given (its disk not there yet): none of them is a gap — the mirror stays
    lost through the canary's verdicts over its empty playlist — and once the
    files are back the next Play hands the queue over again."""
    mgr, b = output
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)      # the canary on every answer
    judged = _canary_judged(monkeypatch)
    _stopped(mgr, fake)
    fake.refuse.add("E:/Music/A/")
    n = len(fake.commands)
    fake.restart()                       # back empty and stopped: it is given the queue
    assert _wait(lambda: sum(1 for c, _ in fake.commands[n:] if c == "PlaylistAdd") >= 3,
                 timeout=10)
    seen = len(judged)
    assert _wait(lambda: len(judged) >= seen + 2, timeout=10)   # the canary judged it, twice
    assert b._mirror == "lost" and fake.playlist == []
    assert not any(t.get("gap") for t in mgr.playlist()["tracks"])
    fake.refuse.clear()                  # the files are reachable again
    assert b.play()
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
                 and fake.state == int(PlaybackState.PLAYING), timeout=10)


def test_a_play_next_at_a_spot_on_a_gap_goes_behind_the_last_entry_held_before_it(
        fake, fake_b, two_libraries):
    """Switched to the HQPlayer that does not hold the slot the queue stood
    on (a file of the other's library), stopped at that spot — a gap here:
    "play next" goes after the last entry HQPlayer holds before it, so its
    playlist stays the queue without its gaps, in order — and Play from the
    spot starts the first track queued next."""
    mgr, settings_router, queue = two_libraries
    mgr._last_slot = 3
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    b = mgr.active
    assert b._spot_at() == (3, 0)
    assert _wait(lambda: mgr._latest_status.get("track_index") == 3)
    assert fake_b.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/04.flac"]
    assert mgr.append([_item("E:/Music/N/01.flac", 31), _item("E:/Music/N/02.flac", 32)],
                      "next") == 2
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-3", "track-31", "track-32", "track-4"]
    assert fake_b.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/N/01.flac",
                               "file:///E:/Music/N/02.flac", "file:///E:/Music/A/04.flac"]
    assert b._mirror == "step"
    assert b.play()
    assert _wait(lambda: fake_b.state == int(PlaybackState.PLAYING))
    assert fake_b.playlist[fake_b.track - 1] == "file:///E:/Music/N/01.flac"


def test_a_play_next_run_on_a_tail_mirror_keeps_its_order_on_hqplayer(fake, output):
    """A "play next" that lands in pieces (a streamed album as it buffers)
    extends its own run, each piece after the one before it — on a tail
    mirror too: the second lands behind the first on HQPlayer, never at its
    end."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    n1, n2 = _item("E:/Music/N/01.flac", 31), _item("E:/Music/N/02.flac", 32)
    assert mgr.append([n1], "next") == 1
    assert mgr.append([n2], "next", after=n1) == 1
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-31", "track-32", "track-3", "track-4"]
    assert fake.playlist[fake.track - 1:] == [
        "file:///E:/Music/A/02.flac", "file:///E:/Music/N/01.flac",
        "file:///E:/Music/N/02.flac", "file:///E:/Music/A/03.flac",
        "file:///E:/Music/A/04.flac"]
    assert b._mirror == "tail"


def test_a_play_next_hqplayers_playlist_cannot_place_is_the_queues_and_marks_it(
        fake, output):
    """HQPlayer's playlist shorter than the queue it is said to hold: a
    "play next" behind the last slot has no entry to go after — the tracks
    are the queue's alone and the playlist is marked no mirror, never added
    at HQPlayer's end."""
    mgr, b = output
    third = mgr.queue.item_at(3)
    with fake._lock:
        fake.playlist.pop()                          # an edit no canary has seen yet
    held = list(fake.playlist)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next", after=third) == 1
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-3", "track-31"]
    assert fake.playlist == held
    assert b._mirror == "drift"


def test_a_new_order_while_stopped_at_a_spot_on_a_gap_is_taken(
        fake, fake_b, two_libraries, monkeypatch):
    """A new order made while HQPlayer stands stopped at a spot on a gap —
    no entry of its own to pivot on, no sound to keep: HQPlayer takes the
    queue in its new order, without its gaps, and the mirror stays in step."""
    mgr, settings_router, queue = two_libraries
    player_router = _routes_on(monkeypatch, mgr)
    mgr.queue.replace(queue + [_item("E:/Music/A/05.flac", 5)])
    mgr._last_slot = 3
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    b = mgr.active
    assert _wait(lambda: mgr._latest_status.get("track_index") == 3)
    assert fake_b.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (2, 4, 5)]
    order = ["track-1", "track-3", "track-2", "track-5", "track-4"]
    player_router.reorder(player_router.ReorderRequest(order=order))
    assert [it.track_id for it in mgr.queue.snapshot()] == order
    assert fake_b.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (2, 5, 4)]
    assert b._mirror == "step"


def test_a_reattach_while_hqplayer_plays_a_queue_with_a_refused_gap_is_in_step(fake, output):
    """A file HQPlayer refused among others it took is a gap of that
    HQPlayer — not of one attachment: a backend attached again while it
    plays (a restart, the play gate) finds its playlist to be the queue
    without that gap, and Next stays HQPlayer's own, no rebuild."""
    mgr, b = output
    fake.refuse.add("B/02.flac")
    items = [_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in (1, 2, 3)]
    assert mgr.replace_queue(items, play=True)[0] == 3
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1)
    assert fake.playlist == ["file:///E:/Music/B/01.flac", "file:///E:/Music/B/03.flac"]
    b.shutdown()                                         # attached again while it plays
    b2 = _attach(mgr)
    try:
        assert b2._mirror == "step"
        assert b2.gap(items[1]) == hb.REFUSED_HERE
        assert _wait(lambda: mgr._latest_status.get("track_index") == 1)
        fake.commands.clear()
        assert b2.next()
        assert _wait(lambda: _answered_after(fake, "Next"))
        assert [c for c, _ in fake.commands if c not in _QUESTIONS] == ["Next"]
    finally:
        b2.shutdown()


def test_a_gap_of_the_same_track_does_not_hold_the_reconverge_back(
        fake, fake_b, two_libraries):
    """The same track at two slots, one a gap here (its copy in the other
    HQPlayer's library), the other a file this HQPlayer plays: a gap is never
    an entry HQPlayer reads, so the entry names one slot and the reconverge
    hands over what was appended while the mirror was lost."""
    mgr, settings_router, queue = two_libraries
    mgr.queue.replace([_held_by("D:/Library/L/01.flac", 1, 5), _item("E:/Music/A/01.flac", 1)])
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    b = mgr.active
    assert fake_b.playlist == ["file:///E:/Music/A/01.flac"]
    with fake_b._lock:
        fake_b.state, fake_b.track = int(PlaybackState.PLAYING), 1
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    with mgr._mutate_lock:                               # appended while the mirror is lost
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        assert mgr.append([_item("E:/Music/A/02.flac", 2)]) == 1
    assert _wait(lambda: fake_b.playlist == ["file:///E:/Music/A/01.flac",
                                             "file:///E:/Music/A/02.flac"]
                 and b._mirror == "step", timeout=6)


def test_a_tail_mirror_reading_a_file_queued_twice_edits_no_copy_by_a_guess(
        fake, output, monkeypatch):
    """A tail mirror whose entry read is a file queued at two slots: which
    one HQPlayer reads is no verdict, so a removal behind it lands on no copy
    by a guess — it is the queue's, the mirror lost — and the next play press
    gives HQPlayer the queue."""
    mgr, b = output
    mgr.queue.append([_item("E:/Music/A/04.flac", 4)])
    with fake._lock:
        fake.playlist = ["file:///E:/Music/X/91.flac", "file:///E:/Music/X/92.flac",
                         "file:///E:/Music/X/93.flac", "file:///E:/Music/A/01.flac",
                         "file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac"]
        fake.track, fake.state, fake.position = 5, int(PlaybackState.PLAYING), 10.0
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
    assert _wait(lambda: b._mirror == "tail" and fake.playlist[-1] == "file:///E:/Music/A/04.flac",
                 timeout=5)
    assert mgr.append([_item("E:/Music/A/02.flac", 2)]) == 1          # track-2 queued again
    held = list(fake.playlist)
    assert mgr.remove(3, "track-3")
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-4", "track-2"]
    assert fake.playlist == held and b._mirror == "lost"
    assert b.select(2)                                                 # a tap: the play press
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 4, 2)]
                 and fake.state == int(PlaybackState.PLAYING) and fake.track == 2, timeout=10)


def test_a_removal_on_a_tail_mirror_reading_no_slot_of_the_queues_marks_it(
        fake, output, monkeypatch):
    """A tail mirror whose HQPlayer has moved on to an entry of another
    controller's: a removal behind the slot it read has no place on HQPlayer —
    it is the queue's, and the mirror is lost, never left a tail it is not."""
    mgr, b = output
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)  # no canary between
    _tail(mgr, b, fake)
    with fake._lock:
        fake.playlist.append("file:///Elsewhere/theirs.flac")
        fake.track = len(fake.playlist)
    held = list(fake.playlist)
    assert mgr.remove(4, "track-4")
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert fake.playlist == held and b._mirror == "lost"


def test_a_radio_on_a_tail_mirror_leaves_hqplayer_in_step(fake, output):
    """A radio begun on a tail mirror: HQPlayer's clear keeps the entry it
    reads, the queue the slot it reads — HQPlayer holds the queue, in step,
    and the next Next is HQPlayer's own, no rebuild."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    mgr.clear_for_radio(lambda: None, station=lambda: None)
    assert b._mirror == "step"
    assert mgr.append([_item("E:/Music/R/01.flac", 51)]) == 1
    assert fake.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/R/01.flac"]
    fake.commands.clear()
    assert b.next()
    assert _wait(lambda: _answered_after(fake, "Next"))
    assert [c for c, _ in fake.commands if c not in _QUESTIONS] == ["Next"]


@pytest.mark.parametrize("last", [2, 1])
def test_a_radio_leaves_the_mirror_in_step_only_on_the_slot_the_queue_keeps(
        fake, monkeypatch, last):
    """A radio's clear keeps the entry HQPlayer reads, the queue the slot its
    last status named. The same slot: HQPlayer holds the queue, in step.
    HQPlayer moved on since that status: its playlist is no mirror of the
    queue's seed — the mirror lost, never said in step."""
    from playback import manager as manager_mod
    from playback.base import PlaybackStatus
    monkeypatch.setattr(HqpBackend, "_poll_loop", lambda self: None)    # no status of its own
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.PLAYING), 2      # HQPlayer plays slot 2
        b._last_tick = PlaybackStatus(state="playing", queue_index=last)
        mgr._latest_status["track_index"] = last
        mgr.clear_for_radio(lambda: None, station=lambda: None)
        assert fake.playlist == ["file:///E:/Music/A/02.flac"]
        assert b._mirror == ("step" if last == 2 else "lost")
    finally:
        b.shutdown()


def test_a_tap_on_a_gap_answers_the_gaps_words(fake, output, monkeypatch):
    """The jump route the queue sheet taps through answers a gap's refusal in
    its words, as every transport route answers a refusal."""
    from playback import substitute
    from routers import player as player_router
    mgr, b = output
    monkeypatch.setattr(player_router, "manager", mgr)
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        {"kind": "unplayable", "reason": "its file left the library"}
        if it.track_id == "track-2" else None for it in items])
    with mgr._mutation():
        b._ways_in()
    answer = player_router.jump(player_router.JumpRequest(index=2))
    assert answer == {"ok": False, "index": 2,
                      "refusal": "it is not on this HQPlayer — its file left the library"}


@pytest.mark.parametrize("how", ["mirror", "attach"])
def test_a_cue_slices_look_for_its_cut_holds_no_reader_of_the_queue(fake, monkeypatch, how):
    """B-243: at every mirroring HQPlayer's output reads each slot's way in
    again (_ways_in), as an attach does (PlaybackManager._reresolve) — for a
    CUE slice, a look on disk for its cut: a stat of its image's source. It
    ran under the queue's own lock, so a disk slow to answer held every
    reader of the queue — the status, the pages, the poller. The look is
    made outside it now, and what it found lands under it once it answers."""
    from playback import substitute
    from streaming import transcode
    mgr = PlaybackManager()
    q = mgr.queue
    q.replace([_item("E:/Music/B/disc.flac", 11, cue_start=0.0, cue_end=200.0),
               _item("E:/Music/B/disc.flac", 12, cue_start=200.0)])
    b = HqpBackend(emit=lambda *_: None, queue=q)
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        substitute._prepared(it, None) for it in items])
    looking, answers = threading.Event(), threading.Event()

    def cut_cached(path, start, end):           # the music disk, slow to answer
        looking.set()
        assert answers.wait(10)
        return False
    monkeypatch.setattr(transcode, "cut_cached", cut_cached)
    reader = threading.Thread(target=b._ways_in if how == "mirror" else lambda: mgr._reresolve(b))
    reader.start()
    try:
        assert looking.wait(5), "no cut was looked for"
        free = q._lock.acquire(timeout=2.0)
        if free:
            q._lock.release()
        assert free, "the queue's lock is held while the disk is asked"
        assert [it.opener().get("kind") for it in q.snapshot()] == ["file", "file"]   # read, as it stands
    finally:
        answers.set()
        reader.join(5)
    assert not reader.is_alive()
    assert [it.opener().get("prepare") for it in q.snapshot()] == ["cut", "cut"]


def test_a_mirrors_read_lands_nothing_once_its_hqplayer_is_detached(fake, monkeypatch):
    """B-243: HQPlayer's read of every slot's way in is made outside the
    queue's lock, so it may outlive its output — a detach through a build
    does not wait the mirror out (HqpLink's lock, detaching) — while the next
    output's attach reads every slot for itself (PlaybackManager._reresolve).
    The old read lands nothing then: not on a slot the attach has yet to land
    on, nor, read again, on one the lane settled under it — a read made for
    another output is no one's (_reread_ways_in)."""
    from types import SimpleNamespace
    from playback import substitute
    mgr = PlaybackManager()
    q = mgr.queue
    q.replace([_item("E:/Music/B/01.flac", 11), _item("E:/Music/B/02.flac", 12)])
    one, settled = q.snapshot()
    b = HqpBackend(emit=lambda *_: None, queue=q)
    nxt = SimpleNamespace(id="browser")
    asked = {o: threading.Event() for o in (b.id, nxt.id)}
    answer = {o: threading.Event() for o in (b.id, nxt.id)}

    def native_plays(items, output_id, endpoint_id):
        asked[output_id].set()
        assert answer[output_id].wait(10)
        return [{"kind": "proxy", "token": f"{output_id}:{it.track_id}"} for it in items]
    monkeypatch.setattr(substitute, "native_plays", native_plays)
    old = threading.Thread(target=b._ways_in)
    new = threading.Thread(target=lambda: mgr._reresolve(nxt))
    old.start()
    try:
        assert asked[b.id].wait(5), "HQPlayer's read never began"
        assert q.swap_play(settled, settled.play, {"kind": "proxy", "token": "landed"}, bump=False)
        b.shutdown()
        new.start()
        assert asked[nxt.id].wait(5), "the attach's read never began"
        answer[b.id].set()                  # the old read answers first ...
        old.join(5)
        assert not old.is_alive()
        answer[nxt.id].set()                # ... the attach's after it
        new.join(5)
        assert not new.is_alive()
    finally:
        for gate in answer.values():
            gate.set()
        old.join(5)
        if new.ident is not None:
            new.join(5)
    assert [it.play for it in (one, settled)] == [
        {"kind": "proxy", "token": "browser:track-11"}, {"kind": "proxy", "token": "browser:track-12"}]


@pytest.mark.parametrize("position", ["end", "next"])
def test_a_file_hqplayer_refuses_of_an_added_batch_is_a_gap(fake, output, position):
    """An album added — at the end, or to play next — of whose files HQPlayer
    refuses one while it takes the rest: the refused track stays in the
    queue, a gap of this HQPlayer, never removed."""
    mgr, b = output
    fake.refuse.add("B/01.flac")
    assert mgr.append([_item("E:/Music/B/01.flac", 11), _item("E:/Music/B/02.flac", 12)],
                      position) == 2
    tracks = mgr.playlist()["tracks"]
    by_id = {t["track_id"]: t for t in tracks}
    assert set(by_id) == {"track-1", "track-2", "track-3", "track-11", "track-12"}
    assert by_id["track-11"].get("gap") == hb.REFUSED_HERE
    assert "file:///E:/Music/B/02.flac" in fake.playlist
    assert "file:///E:/Music/B/01.flac" not in fake.playlist
    assert b._mirror == "step"


# -- The mirror's races (2026-10-13) ----------------------------------------------------
# A request HQPlayer answers nothing to is carried out after its silence; a plan is
# applied only to the queue it was made on; an entry not ours is judged at once.

def test_a_removal_hqplayer_answers_late_leaves_the_queue_and_loses_the_mirror(fake, output):
    """A removal HQPlayer leaves unanswered within its wait is carried out
    once its silence is over, as an add is: the slot leaves the queue, the
    mirror is lost — never kept in step over a playlist about to change — and
    HQPlayer, answering again, is the queue's mirror once more."""
    mgr, b = output
    assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1
    losses = b.mirror_losses
    _link().client.timeout = 0.5                       # a command's wait, shortened
    fake.service["PlaylistRemove"] = 1.0               # busy: carried out late, all the same
    try:
        assert mgr.remove(2, "track-2")
    finally:
        del fake.service["PlaylistRemove"]
        _link().client.timeout = hl.COMMAND_WAIT_S
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3", "track-4"]
    assert b.mirror_losses == losses + 1
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 3, 4)]
                 and b._mirror == "step", timeout=8)


def test_a_radios_clear_hqplayer_answers_late_starts_the_radio_and_loses_the_mirror(
        fake, output, monkeypatch):
    """The radio's PlaylistClear left unanswered within its wait is carried
    out once HQPlayer's silence is over: the radio goes on — the queue keeps
    the seed alone — the mirror lost, and HQPlayer answering again holds the
    queue."""
    mgr, b = output
    losses = b.mirror_losses
    monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)      # a short silence's wait, shortened
    _link().client.waits.update(hl._command_waits())
    fake.service["PlaylistClear"] = 1.0
    try:
        gen = mgr.clear_for_radio(lambda: None, station=lambda: None)
    finally:
        del fake.service["PlaylistClear"]
    assert gen == mgr.queue.generation
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1"]
    assert b.mirror_losses == losses + 1
    assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac"]
                 and b._mirror == "step", timeout=8)


def test_a_new_order_planned_before_a_fillers_append_landed_is_refused_whole(
        fake, output, monkeypatch):
    """The reorder route plans on the queue it reads; a filler's append that
    lands before the plan is applied makes it a plan of a queue that is gone:
    refused whole (409), the queue and HQPlayer in the order they hold, the
    mirror in step."""
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def a_filler_first(plan):
        assert mgr.append([_item("E:/Music/A/04.flac", 4)]) == 1     # lands meanwhile
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", a_filler_first)
    with pytest.raises(HTTPException) as refused:
        player_router.reorder(player_router.ReorderRequest(order=["track-1", "track-3", "track-2"]))
    assert refused.value.status_code == 409
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-3", "track-4"]
    assert fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3, 4)]
    assert b._mirror == "step"


def test_an_entry_of_another_controllers_read_while_in_step_is_judged_at_its_answer(
        fake, output, monkeypatch):
    """Another controller adds an entry of its own and plays it while the
    mirror is in step: the tick that reads it has the canary judge the
    playlist then and there — drifted — so a tap right after hands HQPlayer
    the queue and plays its track, never selects into the other playlist."""
    mgr, b = output
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)        # no canary of its cadence
    with fake._lock:
        fake.playlist.append("file:///Elsewhere/theirs.flac")
        fake.track = len(fake.playlist)
    assert _wait(lambda: b._mirror == "drift", timeout=5)
    assert b.select(2)
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
                 and fake.state == int(PlaybackState.PLAYING) and fake.track == 2, timeout=10)


def test_an_entry_not_ours_is_judged_at_once_only_once(fake, output, monkeypatch):
    """The canary reads the playlist the queue's although HQPlayer reads an
    entry no slot names: it is not asked again at every answer — once per
    entry and queue version, then at its own cadence."""
    mgr, b = output
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)
    judged = []
    monkeypatch.setattr(hb.HqpBackend, "_judge_mirror",
                        lambda self, playlist, status, **kw: judged.append(status.uri) or True)
    with fake._lock:
        fake.playlist.append("file:///Elsewhere/theirs.flac")
        fake.track = len(fake.playlist)
    n = len(fake.commands)
    assert _read_on(fake, lambda: sum(1 for c, _ in fake.commands[n:] if c == "Status") >= 6, limit=10)
    assert judged == ["file:///Elsewhere/theirs.flac"]


# -- The play press, again (2026-10-13) --------------------------------------------------
# Only a live press takes the words made meanwhile; a new queue cuts its hand-over
# short; a Seek moves the newest word's second; the rebuild's spot, the judge of a
# start given up on, what is ours at a switch, the gate and the detach around it.

def _b_album():
    return [_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in range(1, 4)]


def _start_sent(fake, n=0) -> list:
    return [(c, a) for c, a in fake.commands[n:] if c in ("SelectTrack", "Seek", "Play")]


def test_a_play_while_a_new_queue_loads_over_a_press_plays_that_queue(fake, output, monkeypatch):
    """Play presses a press (HQPlayer takes the queue again); the person picks
    an album and, while it loads, presses Play again: the newest word is Play
    on the new queue — it joins the album's start, and HQPlayer plays it."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _pressing_slowly(mgr, b, fake, add=0.4)
    assert _quick(player_router.play)["ok"]
    _adding(fake)
    loading = threading.Thread(target=lambda: mgr.replace_queue(_b_album(), play=True),
                               daemon=True)
    loading.start()
    assert _wait(lambda: any(c == "PlaylistAdd" and "B/01" in a.get("uri", "")
                             for c, a in fake.commands), timeout=10)
    said = player_router.play()
    assert said["starts"] == {"index": 1, "track_id": "track-11", "position": 0}
    loading.join(15)
    _settled(fake)
    assert fake.playlist == [f"file:///E:/Music/B/0{i}.flac" for i in range(1, 4)]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_a_pause_after_a_radio_overtook_a_pending_press_pauses(fake, output):
    """A tap is a press still waiting to begin when a radio starts (a new
    queue, the seed playing on): the press leads nowhere now, and the
    person's Pause is no word to it — it pauses HQPlayer."""
    mgr, b = output
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    with mgr._mutate_lock:                            # the radio start holds the queue lock
        assert b.select(3)                            # the tap: a press, waiting to begin
        mgr.clear_for_radio(lambda: None, station=lambda: None)             # the radio: a new queue
        assert b.pause()
    _settled(fake)
    assert fake.state == int(PlaybackState.PAUSED)
    assert "Pause" in [c for c, _ in fake.commands]


def test_a_play_during_a_reorders_rebuild_leaves_no_spot_behind_what_plays(
        fake, output, monkeypatch):
    """Track 1 plays at 0:42; a new order needs a rebuild (track 1 moves);
    the person presses Play while HQPlayer takes the new order: held, it
    asks for the rebuild's own start, sent as the Play's — a start taken
    spends the spot, none is put back under what plays, and a later Pause
    and Play only pause and resume."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistAdd"] = 0.4
    fake.commands.clear()
    reorder = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-2", "track-1", "track-3"])), daemon=True)
    reorder.start()
    assert _wait(lambda: any(c == "PlaylistAdd" and a.get("clear") == "1"
                             for c, a in fake.commands), timeout=5)
    assert b.play()
    reorder.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING)
    assert b._spot is None
    assert _wait(lambda: mgr._latest_status.get("state") == "playing")
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused")
    n = len(fake.commands)
    assert b.play()
    assert _start_sent(fake, n) == [("Play", {})]


def test_a_new_queue_cuts_a_press_hand_over_short(fake, output):
    """A replace while a press hands HQPlayer eight tracks: the new queue
    is the newest word as it is asked — the old queue's remaining adds do not
    go, and the album route waits for its own."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, n=8, add=0.4)
    assert b.play()
    _adding(fake)
    n = len(fake.commands)
    t0 = time.monotonic()
    mgr.replace_queue(_b_album(), play=True)
    took = time.monotonic() - t0
    _settled(fake)
    old = [a.get("uri") for c, a in fake.commands[n:] if c == "PlaylistAdd" and "/A/" in a.get("uri", "")]
    assert len(old) <= 1, old
    assert took < 0.4 * 3 + 1.0, took
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist == [f"file:///E:/Music/B/0{i}.flac" for i in range(1, 4)]


def _presses_held(monkeypatch, b, begin: threading.Event) -> None:
    """Every play press of `b` begun from here on waits for `begin` before
    its first step: registered, its hand-over not begun, while the test goes
    on."""
    once = b._press_once

    def held(press):
        begin.wait(20)
        once(press)
    monkeypatch.setattr(b, "_press_once", held)


def test_a_start_given_up_and_taken_is_judged_on_a_tick_that_names_its_slot(
        fake, listens, monkeypatch):
    """A tap HQPlayer takes only after the node gave it up on, its first
    answer after it the opening tick (playing, no track named yet): that
    tick gives no verdict, the next one does — the old spot is spent, and a
    Pause then a Play only resume."""
    mgr = _album(3)
    b = _attach(mgr)
    try:
        _stopped_at_spot(fake, mgr, monkeypatch)    # queue [3, 2, 1], the spot track-2 at 150 s
        assert b._spot is not None and b._spot[0].track_id == "track-2"
        _limit(monkeypatch, 1.0)
        fake.build("SelectTrack", 2.0, answer="last")
        fake.opening = 1                            # the first playing tick names no track
        assert not b.select(1)                      # given up on: past the build limit
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1
                     and _link().build.state is None)
        assert _wait(lambda: b._spot is None, timeout=5)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing")
        assert b.pause()
        assert _wait(lambda: mgr._latest_status.get("state") == "paused")
        fake.commands.clear()
        assert b.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
        assert _start_sent(fake) == [("Play", {})]
    finally:
        b.shutdown()


def test_a_file_once_handed_and_played_by_another_controller_is_not_stopped_at_a_switch(
        fake, output, monkeypatch):
    """The queue was album A, then album B; another controller plays A/02 —
    a file this node handed HQPlayer before the new queue, not an entry of
    what it holds now: a switch away stops nothing of another controller's."""
    mgr, b = output
    _away(monkeypatch, fake)
    mgr.replace_queue([_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in range(1, 3)], play=False)
    with fake._lock:
        fake.playlist = ["file:///E:/Music/A/02.flac"]
        fake.track, fake.state, fake.position = 1, int(PlaybackState.PLAYING), 5.0
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 0, timeout=5)
    n = len(fake.arrivals)
    mgr.activate(None)
    mgr.activate("browser")
    assert _wait(lambda: not any(t.name == "hqp-late-stop" for t in threading.enumerate()))
    assert "Stop" not in [c for _, c in fake.arrivals[n:]]


def test_a_hold_begun_during_a_press_hand_over_waits_for_none_of_it(fake, output, monkeypatch):
    """A benchmark run begins while a press hands HQPlayer eight tracks: the
    link is lent first, so the hand-over's next add is refused — the hold
    waits for the request on its way, never the whole hand-over."""
    mgr, b = output
    _picker(monkeypatch, fake)
    _pressing_slowly(mgr, b, fake, n=8, add=0.4)
    assert b.play()
    _adding(fake)
    n = len(fake.commands)
    t0 = time.monotonic()
    try:
        with mgr.hold("benchmark", "The HQPlayer benchmark is running"):
            took = time.monotonic() - t0
            adds = [a.get("uri") for c, a in fake.commands[n:] if c == "PlaylistAdd"]
    finally:
        if mgr.active is not None and mgr.active is not b:
            mgr.active.shutdown()
    _settled(fake)
    assert took < 1.2 and len(adds) <= 1, (took, adds)


def test_a_second_intent_during_a_press_teardown_answers_at_once(fake, output, monkeypatch):
    """A tap on a lost mirror is a press whose hand-over opens with a Stop
    HQPlayer answers once its output is down (2.5 s here): a Next made
    meanwhile is answered at once — the play gate asks no question that
    would wait behind that teardown."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    fake.service["Stop"] = 2.5
    n = len(fake.arrivals)
    assert _quick(lambda: player_router.jump(player_router.JumpRequest(index=2)))["ok"]
    assert _wait(lambda: "Stop" in [c for _, c in fake.arrivals[n:]], timeout=5)
    assert _quick(player_router.next_track)["ok"]
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 3


def test_a_switch_waits_for_no_stop_waiting_its_turn_on_the_connection(
        fake, output, monkeypatch):
    """HQPlayer silent, the poller's question on the connection; the person
    presses Stop — waiting its turn — and switches the output: the switch
    goes on at once, the Stop's turn a teardown to come."""
    mgr, b = output
    _away(monkeypatch, fake)
    n = len(fake.arrivals)
    fake.silence(8.0)
    assert _wait(lambda: "Status" in [c for _, c in fake.arrivals[n:]], timeout=3)
    stopped = {}

    def stop():
        try:
            stopped["ok"] = b.stop()
        except hl.Dropped as e:
            stopped["dropped"] = e
    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    assert _wait(lambda: _link().lock.owner is not None and _link()._waiting, timeout=3)
    t0 = time.monotonic()
    mgr.activate(None)
    took = time.monotonic() - t0
    mgr.activate("browser")
    assert took < hl.BUILDING_AFTER_S + 0.4, took
    _link().close("the test is over")
    stopper.join(5)
    assert "dropped" in stopped, stopped        # its turn never came: the link let go


def test_a_seek_during_a_rebuild_moves_the_newest_starts_second(fake, output, monkeypatch):
    """Play, then a Seek to 60 s while the press hands the queue over: the
    Seek decides nothing about playing — it moves the newest start's second,
    answered at once; HQPlayer plays from 60 s."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _pressing_slowly(mgr, b, fake, add=0.4)
    assert _quick(player_router.play)["ok"]
    _adding(fake)
    assert _quick(lambda: player_router.seek(player_router.SeekRequest(position=60)))["ok"]
    _settled(fake)
    assert _rebuilds(fake) == 1
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
    assert ("Seek", {"position": "60"}) in _start_sent(fake)


def test_a_seek_after_a_pause_during_a_rebuild_moves_the_spot_alone(fake, output):
    """Play, Pause, then a Seek to 60 s while the press hands the queue over:
    silence — the Pause stays the newest word — the spot the press leaves at
    60 s, and the next Play starts there."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.4)
    assert b.play()
    _adding(fake)
    assert b.pause()
    assert b.seek(60)
    _settled(fake)
    assert fake.state != int(PlaybackState.PLAYING)
    assert b._spot is not None and (b._spot[0].track_id, b._spot[1]) == ("track-1", 60)
    n = len(fake.commands)
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
    assert ("Seek", {"position": "60"}) in _start_sent(fake, n)


def test_a_seek_after_a_tap_during_a_rebuild_starts_the_tapped_track_at_its_second(
        fake, output, monkeypatch):
    """Play, a tap on the 7th track, then a Seek to 30 s while the press
    hands the queue over: the 7th track from 30 s."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _pressing_slowly(mgr, b, fake, n=8, add=0.2)
    assert _quick(player_router.play)["ok"]
    _adding(fake)
    assert _quick(lambda: player_router.jump(player_router.JumpRequest(index=7)))["ok"]
    assert _quick(lambda: player_router.seek(player_router.SeekRequest(position=30)))["ok"]
    _settled(fake)
    assert _rebuilds(fake) == 1
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 7
    assert _start_sent(fake)[-3:-1] == [("SelectTrack", {"index": "7"}), ("Seek", {"position": "30"})]


def _radio_over_a_pending_press(mgr, b, fake):
    """Stopped, its playlist no mirror: a tap is a press still waiting to
    begin (the radio start holds the queue lock — the caller's, held on
    return) when a radio starts — a new queue, the seed kept, a track of it
    queued. The clear leaves HQPlayer no entry: the press leads nowhere, and
    the radio's queue is no one's on HQPlayer."""
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    assert b.select(3)
    mgr.clear_for_radio(lambda: None, station=lambda: None)
    assert mgr.append([_item("E:/Music/R/01.flac", 51)]) == 1


def test_a_play_after_a_radio_overtook_a_pending_press_is_a_press_of_its_own(
        fake, output, monkeypatch):
    """A Play made once a radio overtook a pending press is a press of its
    own: HQPlayer takes the radio's queue and plays the seed, where it
    stopped."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    with mgr._mutate_lock:
        _radio_over_a_pending_press(mgr, b, fake)
        assert player_router.play()["starts"]["track_id"] == "track-1"
    _settled(fake)
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/R/01.flac"]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_a_word_after_a_radio_overtook_a_pending_press_is_no_word_to_it(
        fake, output, monkeypatch):
    """Once a radio overtook a pending press, a Pause names no track the
    press would start, and a tap is a press of its own — HQPlayer takes the
    radio's queue and plays the tapped track."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    with mgr._mutate_lock:
        _radio_over_a_pending_press(mgr, b, fake)
        assert "starts" not in player_router.pause()
        tapped = player_router.jump(player_router.JumpRequest(index=2))
        assert tapped["starts"]["track_id"] == "track-51"
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/R/01.flac"


def test_a_play_after_a_new_queue_overtook_a_pending_press_plays_it_as_handed_over(
        fake, output, monkeypatch):
    """A tap is a press not yet begun when the person loads an album without
    playing it: HQPlayer takes the album, in step. A Play made then is a
    Play of its own and plays the album at once, as it was handed over —
    never a press, which would name a track to start and wait behind the one
    the album overtook."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    begin = threading.Event()
    _presses_held(monkeypatch, b, begin)
    try:
        assert b.select(3)
        mgr.replace_queue(_b_album(), play=False)
        n = len(fake.commands)
        assert "starts" not in player_router.play()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
        assert fake.playlist == [f"file:///E:/Music/B/0{i}.flac" for i in range(1, 4)]
        assert fake.track == 1
        assert "PlaylistAdd" not in [c for c, _ in fake.commands[n:]]
    finally:
        begin.set()
    _settled(fake)


def test_a_resume_after_a_new_queue_overtook_a_pending_press_goes_in_place(
        fake, output, monkeypatch):
    """A tap is a press not yet begun when the person plays an album:
    HQPlayer takes it, in step, and plays. A DSP change that stops HQPlayer
    for good resumes the album in place, at once — never as a press, which
    would wait behind the one the album overtook."""
    mgr, b = output
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    begin = threading.Event()
    _presses_held(monkeypatch, b, begin)
    try:
        assert b.select(3)
        mgr.replace_queue(_b_album(), play=True)
        assert _wait(lambda: mgr._latest_status.get("track_id") == "track-11"
                     and mgr._latest_status.get("state") == "playing")
        fake.build("SetFilter", 1.0, answer="last", stops=True)
        n = len(fake.commands)
        hb.change_dsp({"filter": "f57", "filter1x": "f57"})
        assert _wait(lambda: any(c == "SelectTrack" for c, _ in fake.commands[n:]), timeout=10)
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
        assert fake.playlist[fake.track - 1] == "file:///E:/Music/B/01.flac"
        assert "PlaylistAdd" not in [c for c, _ in fake.commands[n:]]
    finally:
        begin.set()
    _settled(fake)


def test_hqplayer_gets_a_radios_queue_back_past_the_press_it_overtook(fake, output,
                                                                       monkeypatch):
    """A tap is a press not yet begun when a radio starts on a stopped
    HQPlayer: the clear leaves it no entry, and it gets the radio's queue
    back at its next answer — the press the radio overtook hands it none,
    and is not waited for."""
    mgr, b = output
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer refused all 3 tracks of a new queue", by="refusal")
    begin = threading.Event()
    _presses_held(monkeypatch, b, begin)
    try:
        assert b.select(3)
        mgr.clear_for_radio(lambda: None, station=lambda: None)
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac"]
                     and b._mirror == "step", timeout=10)
    finally:
        begin.set()
    _settled(fake)


# -- a person's words while a queue mutation is in flight -------------------------
# A replace, a reorder, a re-bind's rebuild and the radio's clear hold the words
# made while they hand HQPlayer its playlist, as a play press does: each word
# names a track, never a slot, translated against what HQPlayer is handed; the
# newest goes once the queue is committed — a Play joins the start the mutation
# owes.

def _slow_adds(fake, add=0.4) -> int:
    fake.service["PlaylistAdd"] = add
    return len(fake.commands)


def _handing_over(fake, n):
    """The mutation's first add is with HQPlayer: its hand-over is under way."""
    assert _wait(lambda: any(c == "PlaylistAdd" and a.get("clear") == "1"
                             for c, a in fake.commands[n:]), timeout=5)


def _loading(mgr, items, **kw) -> threading.Thread:
    loading = threading.Thread(target=lambda: mgr.replace_queue(items, **kw), daemon=True)
    loading.start()
    return loading


def _new_with_3_at_2():
    """A new queue holding track 3 of the old one at its second slot."""
    return [_item("E:/Music/A/02.flac", 2), _item("E:/Music/A/03.flac", 3),
            _item("E:/Music/B/04.flac", 14)]


def test_a_tap_during_a_replace_plays_the_tapped_track(fake, output, monkeypatch):
    """The queue sheet still shows the old queue while a new one is handed
    over, and the person taps its third row: the tap names that track, not
    the row — the new queue holds it at its second slot, and HQPlayer plays
    it there from its start once the new queue is committed."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake, add=0.9)                     # the play gate asks HQPlayer nothing
    loading = _loading(mgr, _new_with_3_at_2(), play=True)
    _handing_over(fake, n)
    tapped = _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=3, track_id="track-3")))
    assert tapped["starts"] == {"index": 2, "track_id": "track-3", "position": 0}
    loading.join(10)
    _settled(fake)
    assert fake.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac",
                             "file:///E:/Music/B/04.flac"]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2
    assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3")


def test_a_tap_on_a_track_a_replace_takes_away_is_refused(fake, output, monkeypatch):
    """A tap during a replace on a track the new queue does not hold names
    nothing HQPlayer is handed: it is refused in words, and the album plays
    from its start as asked."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    tapped = _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=2, track_id="track-2")))
    assert tapped["ok"] is False and "not in the queue being loaded" in tapped["refusal"]
    loading.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
    assert fake.playlist[0] == "file:///E:/Music/B/01.flac"


def test_a_play_during_a_reorders_rebuild_plays_the_track_where_it_was(fake, output,
                                                                       monkeypatch):
    """Track 1 plays at 0:42; a new order needs a rebuild (track 1 moves to
    the second slot), and the person presses Play while HQPlayer takes it:
    the Play joins the start the rebuild owes — track 1, from 0:42."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    reorder = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-2", "track-1", "track-3"])), daemon=True)
    reorder.start()
    _handing_over(fake, n)
    said = _quick(player_router.play)
    assert said["starts"]["index"] == 2 and said["starts"]["track_id"] == "track-1"
    assert said["starts"]["position"] >= 42
    reorder.join(10)
    _settled(fake)
    assert fake.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/01.flac",
                             "file:///E:/Music/A/03.flac"]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2
    sent = _start_sent(fake, n)
    assert sent[0] == ("SelectTrack", {"index": "2"})
    assert sent[1][0] == "Seek" and int(sent[1][1]["position"]) >= 42


def test_a_play_during_a_replace_joins_the_start_it_owes(fake, output, monkeypatch):
    """A Play while HQPlayer takes an album asks again for the start the
    replace owes: that start goes as the replace sends it — Play on the
    album, no slot selected — numbered as the person's Play."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    assert _quick(player_router.play)["starts"]["track_id"] == "track-11"
    loading.join(10)
    _settled(fake)
    assert _start_sent(fake, n) == [("Play", {})]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_next_during_a_replace_plays_the_new_queues_second_track(fake, output):
    """The person plays an album and presses Next while HQPlayer takes it:
    Next counts from the start the replace owes — the album's first track —
    and HQPlayer plays its second."""
    mgr, b = output
    n = _slow_adds(fake)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    assert _quick(b.next)
    loading.join(10)
    _settled(fake)
    assert fake.playlist == [f"file:///E:/Music/B/0{i}.flac" for i in range(1, 4)]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2


def test_a_seek_during_a_replace_starts_the_album_at_that_second(fake, output):
    """A Seek while HQPlayer takes an album changes the second of the start
    the replace owes: the album's first track plays from 1:00."""
    mgr, b = output
    n = _slow_adds(fake)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    assert _quick(lambda: b.seek(60))
    loading.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
    assert fake.playlist[0] == "file:///E:/Music/B/01.flac"
    assert ("Seek", {"position": "60"}) in _start_sent(fake, n)


def test_a_new_queue_played_from_a_slot_starts_hqplayer_at_that_entry_and_second(fake, output):
    """PLAYBACK-UI-1's "from here" — an album from the track chosen on its
    page, a history session from its stop: HQPlayer is handed the whole
    album and started at the chosen entry, at the start's second; its own
    Previous then walks back through the album."""
    mgr, b = output
    n = len(fake.commands)
    album = _b_album()
    added, _gen = mgr.replace_queue(album, play=True, start=(album[1], 60.0))
    assert added == 3
    _settled(fake)
    assert fake.playlist == [f"file:///E:/Music/B/0{i}.flac" for i in range(1, 4)]
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2)
    assert ("Seek", {"position": "60"}) in _start_sent(fake, n)
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)


def test_previous_past_three_seconds_seeks_hqplayer_to_the_tracks_start(fake, output):
    """B-157 on HQPlayer: playing slot 1 at 0:42, Previous is a Seek to
    0:00 of that track — not HQPlayer's own Previous."""
    mgr, b = output
    n = len(fake.commands)
    assert mgr.previous(b)
    assert _wait(lambda: ("Seek", {"position": "0"}) in fake.commands[n:])
    assert not [c for c, _ in fake.commands[n:] if c in ("Previous", "SelectTrack")]
    assert fake.track == 1


def test_a_pause_during_a_replace_leaves_the_album_to_the_next_play(fake, output):
    """A Pause while HQPlayer takes an album drops the start the replace
    owes: HQPlayer stays stopped with the album, and the next Play starts its
    first track."""
    mgr, b = output
    n = _slow_adds(fake)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    assert _quick(b.pause)
    loading.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.STOPPED)
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/B/01.flac"


def test_a_pause_after_a_tap_during_a_replace_leaves_the_spot_at_the_tapped_track(
        fake, output, monkeypatch):
    """While HQPlayer takes a new queue the person taps a track of it, then
    pauses: nothing starts — HQPlayer stays stopped with the new queue, the
    spot at the tapped track — and the next Play starts that track."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    loading = _loading(mgr, _new_with_3_at_2(), play=True)
    _handing_over(fake, n)
    assert _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=3, track_id="track-3")))["ok"]
    assert _quick(b.pause)
    loading.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.STOPPED)
    assert b.play()
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING))
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac"


def test_a_tap_while_a_new_order_waits_its_turn_plays_the_tapped_track(fake, output,
                                                                       monkeypatch):
    """A new order is asked while HQPlayer still answers an earlier command
    (a slow volume change): the rebuild is numbered as it is asked, so a tap
    made while it waits its turn on the connection is the newer word — the
    tapped track plays, not the rebuild's resume of the one that played."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["Volume"] = 1.5
    n, came = len(fake.commands), len(fake.arrivals)
    volume = threading.Thread(target=lambda: b.set_volume(-10), daemon=True)
    volume.start()
    assert _wait(lambda: "Volume" in [c for _, c in fake.arrivals[came:]], timeout=5)
    reorder = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-2", "track-1", "track-3"])), daemon=True)
    reorder.start()
    assert _wait(lambda: b._inflight is not None, timeout=5)
    assert _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=2, track_id="track-2")))["starts"]["index"] == 1
    volume.join(10)
    reorder.join(10)
    _settled(fake)
    assert fake.playlist[0] == "file:///E:/Music/A/02.flac"
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
    assert ("SelectTrack", {"index": "1"}) in _start_sent(fake, n)


def test_a_rebind_before_the_playing_track_leaves_it_playing_and_a_play_then_starts_nothing(fake, output):
    """Track 2 plays; the file of slot 1 left the library. Its re-bound slot
    is the past: HQPlayer is rebuilt around nothing (until 2026-11-24 it was,
    its start at the track's second owed), track 2 plays on, and a Play made
    then starts nothing anew."""
    mgr, b = output
    with fake._lock:
        fake.track, fake.position = 2, 80.0
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2
                 and mgr._latest_status.get("position", 0) >= 81)
    n = len(fake.commands)
    with mgr._mutate_lock, b.mutation():              # as rebind_files does
        _move(mgr, 1, "E:/Music/B/01.flac", 10)
        b.queue_changed("rebind")
    b.queue_start()
    assert _quick(b.play)
    _settled(fake)
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                             "file:///E:/Music/A/03.flac"]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2 and fake.position >= 80
    assert not [c for c, _ in fake.commands[n:] if c in ("Stop", "PlaylistClear", "SelectTrack", "Seek")]


def test_a_tap_during_a_seamless_reorder_plays_the_tapped_track_at_its_new_slot(
        fake, output, monkeypatch):
    """Track 1 plays; the person swaps tracks 2 and 3 (the playing one stays:
    HQPlayer takes the new order around it, never stopping) and taps the
    second row while it does: the tap names track 2, which the new order
    holds third — HQPlayer plays it there."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    n = len(fake.commands)
    reorder = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-1", "track-3", "track-2"])), daemon=True)
    reorder.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    tapped = _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=2, track_id="track-2")))
    assert tapped["starts"] == {"index": 3, "track_id": "track-2", "position": 0}
    reorder.join(10)
    _settled(fake)
    assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac",
                             "file:///E:/Music/A/02.flac"]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 3


def test_a_pause_during_the_radios_clear_pauses_the_seed(fake, output):
    """The radio starts while track 1 plays (HQPlayer keeps it, clearing the
    rest); a Pause made while the clear is on its way pauses the seed once
    the radio's queue stands."""
    mgr, b = output
    fake.service["PlaylistClear"] = 0.5
    n, came = len(fake.commands), len(fake.arrivals)
    radio = threading.Thread(target=lambda: mgr.clear_for_radio(lambda: None, station=lambda: None), daemon=True)
    radio.start()
    assert _wait(lambda: "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert _quick(b.pause)
    radio.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PAUSED)
    assert fake.playlist == ["file:///E:/Music/A/01.flac"]
    assert [c for c, _ in fake.commands[n:] if c in ("Pause", "PlaylistClear")] == [
        "PlaylistClear", "Pause"]


def test_a_tap_held_by_a_replace_that_does_not_commit_is_said_with_its_refusal(
        fake, output, monkeypatch):
    """A replace that fails under the queue lock once HQPlayer took it (its
    step before the commit raises — the session rotation's is only a hand-over
    since B-283, so the failure is put there) commits nothing: a tap made
    while it handed HQPlayer the album names a track only that album holds —
    nothing is started on HQPlayer for it, and the replace's refusal says
    so: the route answers it with the refusal's words."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    failed = []

    def gone():
        raise RuntimeError("the database is away")

    def replace():
        try:
            mgr.replace_queue(_b_album(), play=True, archive=gone)
        except RuntimeError as e:
            failed.append(e)
    loading = threading.Thread(target=replace, daemon=True)
    loading.start()
    _handing_over(fake, n)
    assert _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=2, track_id="track-12")))["ok"]
    loading.join(10)
    assert failed
    _settled(fake)
    assert _start_sent(fake, n) == []
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    from playback.manager import said_with
    said = said_with(failed[0])
    assert said == "Song 12, played meanwhile, is not in the queue — not played", said
    from routers import player as player_router_mod
    assert player_router_mod._output_error(failed[0]).detail == (
        "the database is away — Song 12, played meanwhile, is not in the queue — not played")


# -- The intent clock: the order of the asks -------------------------------------
#
# An intent is numbered as it is asked and holds once its sequence has the
# command lock; a new queue and a rebuild supersede from their ask and
# withdraw that when the lock refuses them.


def test_a_number_that_holds_late_lowers_no_newer_one():
    """Two Plays asked in a row, the first's thread switched out between its
    ask and the lock: the second holds first. The first, holding after it,
    does not make the newer one unasked — a start made between the two stays
    superseded."""
    link = hl.HqpLink(("clock", 0), "127.0.0.1", 9)
    first = link.reserve()
    start = link.item("start", link.reserve())
    second = link.reserve()
    link.publish("transport", second)
    link.publish("transport", first)
    assert link.superseded(start) == "a newer request came first"


def test_a_new_queue_the_lock_refuses_is_withdrawn():
    """A new queue supersedes from its ask; withdrawn — the lock refused it —
    it supersedes nothing: a start older than it goes again."""
    link = hl.HqpLink(("clock", 0), "127.0.0.1", 9)
    start = link.item("start", link.accept("transport"))
    n = link.ask_early("queue")
    assert link.superseded(start) == "another queue plays"
    link.withdraw(n)
    assert link.superseded(start) is None


@pytest.mark.parametrize("edit", ["radio", "new order", "queue put together"])
def test_a_queue_edit_refused_while_hqplayer_builds_supersedes_nothing(fake, output,
                                                                      monkeypatch, edit):
    """A DSP change stops HQPlayer for a build and owes a resume of the track
    that played. The person starts a radio, drags the playing track (a new
    order HQPlayer takes afresh) or puts a queue together while it builds:
    refused at once, the queue as it was — and the change's resume goes all
    the same once the build is done."""
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.build("SetFilter", 2.0, answer="last", stops=True)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    asked = {"radio": lambda: mgr.clear_for_radio(lambda: None, station=lambda: None),
             "new order": lambda: player_router.reorder(
                 player_router.ReorderRequest(order=["track-2", "track-1", "track-3"])),
             "queue put together": lambda: mgr.replace_queue(
                 [_item(f"E:/Music/B/0{i}.flac", 10 + i) for i in range(1, 4)], play=False)}
    n = len(fake.commands)
    with pytest.raises((hl.Building, HTTPException)) as refused:
        asked[edit]()
    if isinstance(refused.value, HTTPException):
        assert refused.value.status_code == 409
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    # HQPlayer plays on while it builds, and stops once it is done
    assert _wait(lambda: ("SelectTrack", {"index": "1"}) in _start_sent(fake, n), timeout=8), \
        "the change's resume never went"
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1)


def test_a_play_asked_before_a_new_order_leaves_the_order_its_resume(fake, output,
                                                                     monkeypatch):
    """HQPlayer answers a Pause slowly — the command lock held. The person
    presses Play (it waits its turn), then drags the playing track down: a
    new order HQPlayer takes afresh, asked after the Play and waiting behind
    it. The Play is the older word: the new order's resume of the track
    that played still goes, and HQPlayer plays on."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["Pause"] = 1.5
    pausing = threading.Thread(target=b.pause, daemon=True)
    pausing.start()
    assert _wait(lambda: any(c == "Pause" for _, c in fake.arrivals), timeout=3)
    playing = threading.Thread(target=b.play, daemon=True)
    playing.start()
    assert _wait(lambda: len(_link().lock._waiting) == 1, timeout=3)      # its turn
    reordering = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-2", "track-1", "track-3"])), daemon=True)
    reordering.start()
    assert _wait(lambda: len(_link().lock._waiting) == 2, timeout=3)      # behind the Play
    pausing.join(5)
    playing.join(5)
    reordering.join(15)
    _settled(fake)
    assert fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (2, 1, 3)]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2, (
        fake.state, fake.track, _start_sent(fake))


def test_a_tap_while_the_reconverge_makes_its_uris_plays_the_tapped_track(fake, output,
                                                                        monkeypatch):
    """HQPlayer back stopped with an empty playlist: the reconverge gives it
    the queue afresh, making each slot's URI first (a cut, a transcode:
    seconds). A tap made then is held and answered with what it starts — and
    that track plays: the rebuild was numbered before it."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _stopped(mgr, fake)
    with fake._lock:
        fake.playlist, fake.track = [], 0                 # restarted: nothing held
    entered, go = threading.Event(), threading.Event()
    uri_for = b._uri_for

    def slow(item):
        if threading.current_thread().name == "hqp-reconverge" and not entered.is_set():
            entered.set()
            go.wait(10)
        return uri_for(item)
    monkeypatch.setattr(b, "_uri_for", slow)
    b.lose_mirror("HQPlayer came back with a different playlist (restarted?)")
    assert entered.wait(10), "the reconverge never made its URIs"
    tapped = _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=3, track_id="track-3")))
    go.set()
    assert _wait(lambda: not any(t.name == "hqp-reconverge" for t in threading.enumerate()))
    _settled(fake)
    assert fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 3, (
        tapped, fake.state, fake.track, _start_sent(fake))


@pytest.mark.parametrize("word", ["tap", "pause"])
def test_a_word_as_the_replace_hands_over_is_newer_than_it(fake, output, monkeypatch, word):
    """A replace that plays has begun holding words and is about to hand
    HQPlayer the new queue (its thread switched out right there): a word
    made then is newer than the replace — a tap plays the tapped track, a
    Pause leaves HQPlayer stopped instead of the album starting."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    entered, go = threading.Event(), threading.Event()
    afresh = b._afresh

    def switched_out(uris, intent, **kw):
        if intent == "queue" and not entered.is_set():
            entered.set()
            go.wait(10)
        return afresh(uris, intent, **kw)
    monkeypatch.setattr(b, "_afresh", switched_out)
    n = len(fake.commands)
    loading = _loading(mgr, _new_with_3_at_2(), play=True)
    assert entered.wait(10) and b._inflight is not None
    if word == "tap":
        said = _quick(lambda: player_router.jump(
            player_router.JumpRequest(index=3, track_id="track-3")))
        assert said["starts"] == {"index": 2, "track_id": "track-3", "position": 0}, said
    else:
        assert _quick(b.pause)
    go.set()
    loading.join(10)
    _settled(fake)
    if word == "tap":
        assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2, (
            fake.state, fake.track, _start_sent(fake, n))
    else:
        assert fake.state == int(PlaybackState.STOPPED), _start_sent(fake, n)


# -- A held word's own outcome ------------------------------------------------------
#
# The words a mutation held go once the queue stands — committed or not — as
# the same words would go then, each with an outcome of its own.


@pytest.mark.parametrize("busy", ["silent", "building"])
def test_a_word_held_during_the_radios_clear_answers_for_itself(fake, output, monkeypatch,
                                                                 busy):
    """The person presses Pause while the radio's clear is on its way, and
    HQPlayer is then busy — the clear left unanswered past its wait, or a
    filter change made right after that builds. The radio's queue is
    committed: the Pause's outcome is the Pause's, never the radio start's —
    the radio goes on, and a Pause that met a build goes once it is done."""
    mgr, b = output
    if busy == "silent":
        monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)
        _link().client.waits.update(hl._command_waits())
        fake.service["PlaylistClear"] = 1.5
    else:
        fake.service["PlaylistClear"] = 0.6
        fake.build("SetFilter", 2.0)
    out = {}

    def radio():
        try:
            out["gen"] = mgr.clear_for_radio(lambda: None, station=lambda: None)
        except Exception as e:
            out["error"] = e
    gen = mgr.queue.generation
    started = threading.Thread(target=radio, daemon=True)
    came = len(fake.arrivals)
    started.start()
    assert _wait(lambda: b._inflight is not None
                 and "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b.pause()
    if busy == "building":
        threading.Thread(target=lambda: hb.change_dsp({"filter": "f57"}), daemon=True).start()
    started.join(10)
    fake.service.pop("PlaylistClear", None)
    assert "error" not in out, out
    assert mgr.queue.generation != gen
    if busy == "building":
        assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=8), fake.state


def test_a_held_pause_a_newer_word_overtook_does_not_go(fake, output, monkeypatch):
    """A Pause held while HQPlayer takes a new order around the playing
    track; the order commits, and the person presses Play before the held
    Pause is carried out: the Play is the newer word — HQPlayer plays on."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    start = b.queue_start

    def play_first():
        if threading.current_thread() is reordering:
            assert b.play()                     # the newer word, made right after the commit
        return start()
    monkeypatch.setattr(b, "queue_start", play_first)
    n = len(fake.commands)
    reordering = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-1", "track-3", "track-2"])), daemon=True)
    reordering.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    assert _quick(b.pause)
    reordering.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING), [c for c, _ in fake.commands[n:]]
    assert "Pause" not in [c for c, _ in fake.commands[n:]]


def test_a_tap_read_while_a_mutation_ends_is_held_by_it(fake, output, monkeypatch):
    """A tap reads the words a replace holds and resolves its track while
    the replace ends: the replace's end waits for it, and carries it out —
    the tapped track plays, never a word lost to a mutation that ended."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    entered, go = threading.Event(), threading.Event()
    gap = b.gap
    tapper = {}

    def gap_held(item):
        if threading.current_thread() is tapper.get("t") and not entered.is_set():
            entered.set()
            go.wait(10)                         # the tap's thread switched out here
        return gap(item)
    monkeypatch.setattr(b, "gap", gap_held)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    said = {}
    t = threading.Thread(target=lambda: said.update(player_router.jump(
        player_router.JumpRequest(index=2, track_id="track-12"))), daemon=True)
    tapper["t"] = t
    t.start()
    assert entered.wait(10)
    loading.join(1.0)                           # the replace's end, if nothing holds it back
    go.set()
    t.join(10)
    loading.join(10)
    _settled(fake)
    assert said.get("ok"), said
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2, _start_sent(fake, n)


def test_pause_seek_play_during_a_press_plays_from_the_seek(fake, output):
    """Play, Pause, a Seek to 60 s and Play again, all while the press hands
    the queue over: the Seek gave the halted word its second, and the Play
    after it starts there."""
    mgr, b = output
    _pressing_slowly(mgr, b, fake, add=0.4)
    assert b.play()
    _adding(fake)
    assert b.pause()
    assert b.seek(60)
    assert b.play()
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
    assert ("Seek", {"position": "60"}) in _start_sent(fake), _start_sent(fake)


def test_pause_seek_play_during_a_replace_plays_from_the_seek(fake, output):
    """The same three words while a replace hands HQPlayer an album: its
    first track starts at 60 s."""
    mgr, b = output
    n = _slow_adds(fake)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    assert _quick(b.pause)
    assert _quick(lambda: b.seek(60))
    assert _quick(b.play)
    loading.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
    assert ("Seek", {"position": "60"}) in _start_sent(fake, n), _start_sent(fake, n)


def test_pause_seek_play_during_the_radios_clear_keeps_the_seek(fake, output):
    """The same while the radio's clear is on its way, the seed playing on:
    the seed plays at 60 s once the radio's queue stands."""
    mgr, b = output
    fake.service["PlaylistClear"] = 0.6
    n, came = len(fake.commands), len(fake.arrivals)
    radio = threading.Thread(target=lambda: mgr.clear_for_radio(lambda: None, station=lambda: None), daemon=True)
    radio.start()
    assert _wait(lambda: "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert _quick(b.pause)
    assert _quick(lambda: b.seek(60))
    assert _quick(b.play)
    radio.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING)
    assert ("Seek", {"position": "60"}) in [(c, a) for c, a in fake.commands[n:] if c == "Seek"], \
        [c for c, _ in fake.commands[n:]]


def test_a_tap_while_the_reconverge_reads_plays_the_tapped_track(fake, output, monkeypatch):
    """HQPlayer back stopped with an empty playlist: the reconverge reads it
    under the queue lock before it holds any word, and a tap made then is a
    play press. The reconverge yields to it — the press hands HQPlayer the
    queue — and the tapped track plays."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _stopped(mgr, fake)
    with fake._lock:
        fake.playlist, fake.track = [], 0
    entered, go = threading.Event(), threading.Event()
    get_playlist = HQPlayerClient.get_playlist

    def held_read(client, *a, **kw):
        out = get_playlist(client, *a, **kw)
        if threading.current_thread().name == "hqp-reconverge" and not entered.is_set():
            entered.set()
            go.wait(10)
        return out
    monkeypatch.setattr(HQPlayerClient, "get_playlist", held_read)
    b.lose_mirror("HQPlayer came back with a different playlist (restarted?)")
    assert entered.wait(10)
    said = _quick(lambda: player_router.jump(player_router.JumpRequest(index=3, track_id="track-3")))
    assert said["starts"] == {"index": 3, "track_id": "track-3", "position": 0}, said
    go.set()
    assert _wait(lambda: not any(t.name == "hqp-reconverge" for t in threading.enumerate()))
    _settled(fake)
    assert fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 3, (
        fake.state, fake.track, _start_sent(fake))


def test_a_tap_during_a_new_order_behind_a_tail_mirror_plays_the_tapped_track(
        fake, output, monkeypatch):
    """A tail mirror — HQPlayer reads track 2 at its third entry, an entry of
    its own before it — takes a new order behind the playing slot; the
    person taps track 4 meanwhile. HQPlayer's entries are no slots of the
    queue's: the tap goes as it would with nothing in flight, a play press —
    HQPlayer takes the queue and plays track 4, never its own entry 3."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _tail(mgr, b, fake)
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2, timeout=5)
    fake.service["PlaylistRemove"] = 0.4
    n = len(fake.commands)
    reorder = threading.Thread(target=lambda: player_router.reorder(player_router.ReorderRequest(
        order=["track-1", "track-2", "track-4", "track-3"])), daemon=True)
    reorder.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    assert b._inflight is not None
    assert _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=4, track_id="track-4")))["ok"]
    reorder.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/04.flac", (
        fake.playlist, fake.track, _start_sent(fake, n))


def test_a_pause_held_by_a_new_order_hqplayer_refuses_part_way_still_pauses(
        fake, output, monkeypatch):
    """Track 1 plays; the person swaps tracks 2 and 3 (HQPlayer plays on
    through it) and presses Pause meanwhile. HQPlayer refuses a step of the
    new order — the order is not changed — and the Pause, a word about the
    track that plays, still goes: the music stops."""
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    fake.refuse.add("A/02.flac")                    # the re-append of track 2
    n = len(fake.commands)
    failed = []

    def reorder():
        try:
            player_router.reorder(player_router.ReorderRequest(
                order=["track-1", "track-3", "track-2"]))
        except HTTPException as e:
            failed.append(e)
    t = threading.Thread(target=reorder, daemon=True)
    t.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    assert b._inflight is not None
    assert _quick(b.pause)
    t.join(10)
    assert failed and failed[0].status_code == 503
    _settled(fake)
    assert fake.state == int(PlaybackState.PAUSED), fake.state


def test_a_pause_held_by_a_new_queue_the_lock_refuses_still_pauses(fake, output):
    """A filter change holds the command lock while HQPlayer builds it,
    playing on; a queue is put together meanwhile (the assistant's) — it
    waits its turn — and the person presses Pause. The lock refuses the new
    queue (HQPlayer builds): its Stop never went, so the Pause, held
    meanwhile, goes once the build is done — the music stops instead of
    playing on."""
    mgr, b = output
    fake.build("SetFilter", 1.5, answer="last")
    changing = threading.Thread(target=lambda: hb.change_dsp({"filter": "f57", "filter1x": "f57"}),
                                daemon=True)
    changing.start()
    assert _wait(lambda: any(c == "SetFilter" for _, c in fake.arrivals), timeout=3)
    failed = []

    def replace():
        try:
            mgr.replace_queue(_b_album(), play=False)
        except Exception as e:
            failed.append(e)
    loading = threading.Thread(target=replace, daemon=True)
    loading.start()
    assert _wait(lambda: b._inflight is not None, timeout=3)
    assert _quick(b.pause)
    loading.join(10)
    changing.join(10)
    assert failed and isinstance(failed[0], hl.Building), (failed, fake.commands)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=8), fake.state


def test_a_press_asked_as_a_new_queue_begins_holding_words_is_one_of_them(fake, output,
                                                                         monkeypatch):
    """The playlist is no mirror, and the person taps the third row — a play
    press — just as a new queue begins holding words (the tap's thread
    switched out before the press registered): the press is one of the new
    queue's words, played where that queue holds the track — never a press
    the new queue then overtakes, nothing playing."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    b.lose_mirror("a filler's wait gave up", by="refusal")
    entered, go = threading.Event(), threading.Event()
    press = b._press
    tapper, said = {}, {}

    def switched_out(target, position, **kw):
        if threading.current_thread() is tapper.get("t") and not entered.is_set():
            entered.set()
            go.wait(10)
        return press(target, position, **kw)
    monkeypatch.setattr(b, "_press", switched_out)
    t = threading.Thread(target=lambda: said.update(player_router.jump(
        player_router.JumpRequest(index=3, track_id="track-3"))), daemon=True)
    tapper["t"] = t
    t.start()
    assert entered.wait(10)
    n = _slow_adds(fake)
    loading = _loading(mgr, _new_with_3_at_2(), play=True)
    assert _wait(lambda: b._inflight is not None, timeout=5)
    go.set()
    t.join(10)
    loading.join(10)
    _settled(fake)
    assert said.get("ok"), said
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (
        fake.playlist, fake.track, _start_sent(fake, n))


# -- A tap names its track (every output) -----------------------------------------
#
# The queue sheet sends the track a row showed with its slot: the jump route
# plays that track wherever the queue holds it now, and refuses one it no
# longer holds; HQPlayer holds a tap made while a "play next" or a removal
# moves its entries.


def test_a_tap_from_a_sheet_a_new_queue_overtook_plays_the_track_it_showed(fake, output,
                                                                          monkeypatch):
    """The sheet showed [1, 2, 3]; a new queue [2, 3, 4'] is played from
    another device, and the person taps the third row before the sheet
    refreshed: the tap names track 3, which the new queue holds second — it
    plays there, not the new queue's third track."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    mgr.replace_queue(_new_with_3_at_2(), play=True)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1)
    said = player_router.jump(player_router.JumpRequest(index=3, track_id="track-3"))
    assert said["ok"] and said["index"] == 2, said
    _settled(fake)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (said, fake.track)


def test_a_tap_on_a_track_the_queue_no_longer_holds_is_refused_in_words(fake, output,
                                                                       monkeypatch):
    """The sheet showed track 1 at its first row; a new queue without it was
    played meanwhile: the tap is refused in words, nothing started."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    mgr.replace_queue(_new_with_3_at_2(), play=True)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1)
    n = len(fake.commands)
    said = player_router.jump(player_router.JumpRequest(index=1, track_id="track-1"))
    assert said == {"ok": False, "index": 1, "refusal": "it is no longer in the queue"}, said
    assert _start_sent(fake, n) == []


def test_a_tap_names_its_track_on_any_output(monkeypatch):
    """Whatever the output, the slot the jump route hands it is the one that
    holds the track the sheet showed — the queue moved under the sheet."""
    from routers import player as player_router
    mgr = PlaybackManager()
    mgr.queue.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (2, 3, 1)])
    picked = []

    class Output:
        def select(self, index, track_id=None):
            picked.append(index)
            return True

        def pressing(self):
            return None
    monkeypatch.setattr(player_router, "manager", mgr)
    monkeypatch.setattr(mgr, "ensure_active", lambda: Output())
    assert player_router.jump(player_router.JumpRequest(index=1, track_id="track-1"))["ok"]
    assert picked == [3]


def test_a_tap_during_a_play_next_plays_the_tapped_track(fake, output, monkeypatch):
    """Track 1 plays; a track is queued to play next — HQPlayer takes it
    behind the playing entry, the entries after it moving down — and the
    person taps the third row meanwhile: track 3 plays, at its slot once the
    insert stands, never HQPlayer's entry 3."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    n = len(fake.commands)
    inserting = threading.Thread(target=lambda: mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
    inserting.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    said = _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=3, track_id="track-3")))
    assert said["ok"], said
    inserting.join(10)
    _settled(fake)
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-31", "track-2", "track-3"]
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (
        fake.playlist, fake.track, _start_sent(fake, n))


def test_a_tap_during_a_removal_plays_the_tapped_track(fake, output, monkeypatch):
    """Track 1 plays; the person removes track 2 — HQPlayer takes the
    removal, the entries after it moving up — and taps the third row
    meanwhile: track 3 plays, at its slot once the removal stands."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.6
    n, came = len(fake.commands), len(fake.arrivals)
    removing = threading.Thread(target=lambda: mgr.remove(2, "track-2"), daemon=True)
    removing.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    said = _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=3, track_id="track-3")))
    assert said["ok"], said
    removing.join(10)
    _settled(fake)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3"]
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (
        fake.playlist, fake.track, _start_sent(fake, n))


def test_a_tap_handed_on_while_a_removal_runs_finds_its_track_once_it_stands(fake, output,
                                                                            monkeypatch):
    """The route hands a tap on as the sheet sent it while a removal is in
    flight — the output finds the track among what it is handed — and the
    removal stands before HQPlayer reads the tap: HQPlayer finds track 3
    where the queue holds it now, never refuses the third row as gone."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.6
    n, came = len(fake.commands), len(fake.arrivals)
    select, handed = b.select, []

    def once_the_removal_stands(index, track_id=None):
        handed.append(index)
        removing.join(10)
        return select(index, track_id)
    monkeypatch.setattr(b, "select", once_the_removal_stands)
    removing = threading.Thread(target=lambda: mgr.remove(2, "track-2"), daemon=True)
    removing.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    said = player_router.jump(player_router.JumpRequest(index=3, track_id="track-3"))
    assert said["ok"], said
    assert handed == [3]                        # the route left the track to the output
    _settled(fake)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3"]
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (
        fake.playlist, fake.track, _start_sent(fake, n))


def test_a_tap_on_a_track_queued_twice_means_the_slot_nearest_the_row():
    """A track queued twice: the row tapped holds it — that slot; moved
    under the sheet, the slot nearest the row that holds it."""
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)]
              + [_item("E:/Music/A/01.flac", 1)])
    assert q.slot_of(4, "track-1") == 4
    assert q.slot_of(3, "track-1") == 4
    assert q.slot_of(2, "track-1") == 1
    assert q.slot_of(2, "track-9") is None
    assert q.slot_of(9, None) is None


# -- The mirror's readings: a reading HQPlayer gave, a judge that ran ------------


def test_a_play_next_hqplayer_reads_nothing_for_loses_the_mirror(fake, output, monkeypatch):
    """HQPlayer answers nothing to the PlaylistGet a "play next" begins with
    (busy): no reading is no shorter playlist — the insert is the queue's,
    the mirror lost, and HQPlayer gets the queue back at its next answer;
    never drift, which nothing mends."""
    mgr, b = output
    losses = b.mirror_losses
    _link().client.timeout = 0.5                      # a command's wait, shortened
    fake.service["PlaylistGet"] = 1.0                 # busy: the read goes unanswered
    try:
        assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    finally:
        del fake.service["PlaylistGet"]
        _link().client.timeout = hl.COMMAND_WAIT_S
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-31", "track-2", "track-3"]
    assert b._mirror == "lost" and b.mirror_losses == losses + 1, b._mirror
    assert _wait(lambda: fake.playlist == [
        "file:///E:/Music/A/01.flac", "file:///E:/Music/N/01.flac",
        "file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac"], timeout=8), fake.playlist


@pytest.mark.parametrize("moved", ["a slot's way in read again", "a stream landed"])
def test_a_new_order_is_taken_over_a_queue_whose_slots_did_not_move(fake, output,
                                                                    monkeypatch, moved):
    """Between the route's read and the apply the queue changed in a way that
    moves no slot — each slot's way in read again (a press's first step, a
    reconverge), or a stream landed for one: the new order is still the
    queue's to take, never refused as made on another queue."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def changed_first(plan):
        if moved == "a slot's way in read again":
            with mgr._mutate_lock:
                b._ways_in()
        else:
            assert mgr.queue.swap_play(mgr.queue.item_at(3), mgr.queue.item_at(3).play, None)
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", changed_first)
    said = player_router.reorder(player_router.ReorderRequest(
        order=["track-1", "track-3", "track-2"]))
    assert said["ok"]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3", "track-2"]


def test_an_entry_not_ours_is_judged_again_when_its_first_judge_read_nothing(
        fake, output, monkeypatch):
    """Another controller's entry is read while in step; the at-once judge's
    playlist read fails that tick (HQPlayer answers PlaylistGet with an
    error): the canary never judged, so the next answer asks again — the
    playlist is drifted before a tap selects into it."""
    mgr, b = output
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)        # no canary of its cadence
    fake.replies["PlaylistGet"] = '<PlaylistGet result="Error">busy</PlaylistGet>'
    n = len(fake.commands)
    with fake._lock:
        fake.playlist.append("file:///Elsewhere/theirs.flac")
        fake.track = len(fake.playlist)
    assert _wait(lambda: any(c == "PlaylistGet" for c, _ in fake.commands[n:]), timeout=5)
    del fake.replies["PlaylistGet"]
    assert _wait(lambda: b._mirror == "drift", timeout=5), b._mirror


def test_a_new_order_at_a_spot_on_a_gap_leaves_the_spot_on_its_item(
        fake, fake_b, two_libraries, monkeypatch):
    """Stopped at a spot on a gap — the slot the queue stood on, held only by
    the other HQPlayer — the person makes a new order: the spot stays on its
    item, the status the same track, Next counting from it."""
    mgr, settings_router, queue = two_libraries
    player_router = _routes_on(monkeypatch, mgr)
    mgr.queue.replace(queue + [_item("E:/Music/A/05.flac", 5)])
    mgr._last_slot = 3
    _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1", "port": fake_b.port})
    b = mgr.active
    assert _wait(lambda: mgr._latest_status.get("track_index") == 3)
    gap = mgr.queue.item_at(3)
    assert b._spot is not None and b._spot[0] is gap
    order = ["track-1", "track-3", "track-2", "track-5", "track-4"]
    player_router.reorder(player_router.ReorderRequest(order=order))
    assert [it.track_id for it in mgr.queue.snapshot()] == order
    assert b._spot is not None and b._spot[0] is gap, (b._spot and b._spot[0].track_id)


def test_a_new_order_behind_a_tail_entry_queued_twice_is_the_queues(fake, output,
                                                                    monkeypatch):
    """A tail mirror whose entry read is a file queued at two slots: which
    one HQPlayer reads is no verdict, so a new order behind it lands on no
    copy by a guess — like a removal there, it is the queue's, the mirror
    lost — never refused as an order HQPlayer did not take."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _tail(mgr, b, fake)
    assert mgr.append([_item("E:/Music/A/02.flac", 2)]) == 1          # track-2 queued again
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    held = list(fake.playlist)
    order = ["track-1", "track-2", "track-4", "track-3", "track-2"]
    said = player_router.reorder(player_router.ReorderRequest(order=order))
    assert said["ok"]
    assert [it.track_id for it in mgr.queue.snapshot()] == order
    assert fake.playlist == held and b._mirror == "lost"


def test_a_new_order_behind_a_tail_entry_hqplayer_moved_on_from_is_the_queues(fake, output,
                                                                              monkeypatch):
    """A tail mirror: a new order is planned behind the slot playing, and
    HQPlayer moves on to its next entry by itself before the edit reads it.
    The entry it reads is not the plan's, so the order lands nowhere by a
    guess: it is the queue's, the mirror lost — never refused as an order
    HQPlayer did not take."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _tail(mgr, b, fake)
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    held = list(fake.playlist)
    apply = mgr.apply_reorder

    def moved_on_first(plan):
        with fake._lock:                        # HQPlayer's own advance, not read yet
            fake.track, fake.position = 4, 0.0
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", moved_on_first)
    order = ["track-1", "track-2", "track-4", "track-3"]
    said = player_router.reorder(player_router.ReorderRequest(order=order))
    assert said["ok"]
    assert [it.track_id for it in mgr.queue.snapshot()] == order
    assert fake.playlist == held and b._mirror == "lost"


def test_a_new_order_hqplayer_is_too_busy_for_is_news_not_a_fault(fake, output, monkeypatch,
                                                                   caplog):
    """A new order refused while HQPlayer builds answers 409 — the output's
    own refusal, logged as news, never as a fault with its traceback."""
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.build("SetFilter", 2.0, answer="last")
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    with pytest.raises(HTTPException) as refused:
        player_router.reorder(player_router.ReorderRequest(
            order=["track-2", "track-1", "track-3"]))
    assert refused.value.status_code == 409
    assert not [r for r in caplog.records if r.name == "routers.player"
                and r.levelno >= logging.ERROR], caplog.text


def test_a_close_as_the_connection_passes_on_closes_no_socket_another_request_holds(
        fake, monkeypatch):
    """A request lets the connection go to the next one waiting for it, and
    the link is closed as that next request reads its answer. The socket is
    the next request's now: the first one, done with it, closes nothing
    under the reader — the read gets its answer, and no loss is counted."""
    link = _link()
    c = link.client
    with link.asking() as hqp:                   # the connection made
        assert hqp.get_status() is not None
    threads = {}
    a_holds, a_go = threading.Event(), threading.Event()
    gave, b_ready, b_go = threading.Event(), threading.Event(), threading.Event()
    read, wait_on = c._read_response, c._wait

    def holding(wait=None, on_late=None, keep=None):
        out = read(wait, on_late, keep)
        if threading.current_thread() is threads.get("a"):
            a_holds.set()                        # answered; the connection still its
            a_go.wait(5)
        return out

    def answer_there(sock, event, timeout):
        got = wait_on(sock, event, timeout)
        if (threading.current_thread() is threads.get("b") and got == "ready"
                and not b_ready.is_set()):
            b_ready.set()                        # B's answer is there, not read yet
            b_go.wait(5)
        return got
    monkeypatch.setattr(c, "_read_response", holding)
    monkeypatch.setattr(c, "_wait", answer_there)

    class Paused(hl.HqpLink):
        # A's look at the link's state once it let the connection go
        @property
        def state(self):
            if (threading.current_thread() is threads.get("a")
                    and sys._getframe(1).f_code.co_name == "_give"
                    and not self._conn._is_owned()):
                gave.wait(5)
            return self.__dict__["state"]

        @state.setter
        def state(self, value):
            self.__dict__["state"] = value
    link.__class__ = Paused
    out = {}

    def ask(name):
        with link.asking() as hqp:
            out[name] = hqp.get_status()
    threads["a"] = threading.Thread(target=ask, args=("a",), daemon=True)
    threads["b"] = threading.Thread(target=ask, args=("b",), daemon=True)
    threads["a"].start()
    assert a_holds.wait(5)
    threads["b"].start()
    assert _wait(lambda: bool(link._waiting), timeout=5)       # B waits its turn
    a_go.set()                                   # A lets the connection go
    assert b_ready.wait(5)                       # B holds it; its answer is there
    link.close("the node is stopping")
    gave.set()
    threads["a"].join(5)
    b_go.set()
    threads["b"].join(5)
    assert out.get("b") is not None and c.losses == 0, (out, c.losses)


# -- Held words go as they were held ---------------------------------------------------
#
# The words a person made while a queue mutation handed HQPlayer its playlist go
# under the number they were held with — never numbered again, never dropped by a
# word of their own — and a Next with nothing to start moves a spot, as it would
# on the queue as it stands.


def _said_by_queue_start(monkeypatch, b) -> list:
    """What each carry-out could not do, as queue_start answers it."""
    said, start = [], b.queue_start

    def recorded():
        out = start()
        said.append(out)
        return out
    monkeypatch.setattr(b, "queue_start", recorded)
    return said


@pytest.mark.parametrize("edit", ["radio", "new order"])
def test_a_pause_then_a_seek_held_by_a_mutation_that_plays_on_both_go(fake, output,
                                                                       monkeypatch, edit):
    """HQPlayer plays track 1 on through a mutation that never stops it — the
    radio's clear, or a seamless new order behind the playing track — and the
    person presses Pause, then drags the position to 60 s. Once the queue
    stands both go: HQPlayer paused, at 60 s."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n, came = len(fake.commands), len(fake.arrivals)
    if edit == "radio":
        fake.service["PlaylistClear"] = 0.6
        t = threading.Thread(target=lambda: mgr.clear_for_radio(lambda: None, station=lambda: None), daemon=True)
        t.start()
        assert _wait(lambda: "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    else:
        fake.service["PlaylistRemove"] = 0.4
        t = threading.Thread(target=lambda: player_router.reorder(
            player_router.ReorderRequest(order=["track-1", "track-3", "track-2"])), daemon=True)
        t.start()
        assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    assert b._inflight is not None
    assert _quick(b.pause)
    assert _quick(lambda: b.seek(60))
    t.join(10)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c in ("Pause", "Seek", "Play", "Stop")]
    assert fake.state == int(PlaybackState.PAUSED), (fake.state, sent)
    assert ("Seek", {"position": "60"}) in sent, sent


def test_a_held_pause_never_undoes_a_newer_play_waiting_its_turn(fake, output, monkeypatch):
    """A Pause held while HQPlayer takes a new order around the playing
    track; the order stands. Right then a slow volume change holds the
    command lock, and the person presses Play — asked after the Pause, it
    waits its turn. The held Pause is the older word: HQPlayer plays on."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    start, link, later = b.queue_start, _link(), {}

    def a_play_waits_its_turn():
        if threading.current_thread() is reordering:
            fake.service["Volume"] = 1.5
            threading.Thread(target=lambda: b.set_volume(-10), daemon=True).start()
            assert _wait(lambda: link.lock.owner is not None, timeout=3)      # the volume holds it
            p = threading.Thread(target=lambda: later.update(ok=b.play()), daemon=True)
            p.start()
            assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)     # the Play's turn
            later["t"] = p
        return start()
    monkeypatch.setattr(b, "queue_start", a_play_waits_its_turn)
    n = len(fake.commands)
    reordering = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-1", "track-3", "track-2"])), daemon=True)
    reordering.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    assert _quick(b.pause)
    reordering.join(15)
    later["t"].join(10)
    _settled(fake)
    sent = [c for c, _ in fake.commands[n:] if c in ("Pause", "Play", "Volume")]
    assert fake.state == int(PlaybackState.PLAYING), (fake.state, sent)


def test_a_held_seek_that_meets_a_build_after_its_pause_went_goes_after_it(fake, output,
                                                                           monkeypatch):
    """A Pause and a Seek held while HQPlayer takes a new order around the
    playing track. Carried out once the order stands: the Pause goes, and a
    DSP change made right then sets off a build the Seek meets — it goes
    once the build is done, its own Pause no newer word that drops it."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    n, came = len(fake.commands), len(fake.arrivals)
    reordering = threading.Thread(target=lambda: player_router.reorder(
        player_router.ReorderRequest(order=["track-1", "track-3", "track-2"])), daemon=True)
    reordering.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    assert _quick(b.pause)
    assert _quick(lambda: b.seek(30))
    fake.service["Pause"] = 0.5                 # the held Pause, carried out, answered slowly
    assert _wait(lambda: "Pause" in [c for _, c in fake.arrivals[came:]], timeout=10)
    fake.build("SetFilter", 2.0)                # a DSP change made right then builds
    answer = hb.change_dsp({"filter": "f57", "filter1x": "f57"})
    reordering.join(10)
    assert answer.get("building"), answer
    assert _wait(lambda: ("Seek", {"position": "30"}) in fake.commands[n:], timeout=8), (
        [c for c, _ in fake.commands[n:] if c not in _QUESTIONS])


def test_a_pause_the_lock_refuses_during_a_build_leaves_the_changes_resume(fake, output):
    """A filter change stops HQPlayer for its build and owes the resume of
    the track that played. The person presses Pause meanwhile: refused at
    once (HQPlayer builds) — a command the lock refuses supersedes nothing,
    and the change's resume goes once the build is done."""
    mgr, b = output
    fake.build("SetFilter", 2.0, answer="last", stops=True)
    assert hb.change_dsp({"filter": "f57", "filter1x": "f57"})["building"] is not None
    n = len(fake.commands)
    with pytest.raises(hl.Building):
        b.pause()
    assert _wait(lambda: ("SelectTrack", {"index": "1"}) in _start_sent(fake, n), timeout=8), \
        "the change's resume never went"
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1)


def test_a_pause_held_by_the_radios_clear_outlives_a_dsp_changes_resume(fake, output):
    """The person pauses while the radio's clear is on its way; a filter
    change made after it builds, and HQPlayer stops for the build. The change
    found HQPlayer playing only because the Pause was held: it resumes
    nothing, and the music stays stopped."""
    mgr, b = output
    fake.service["PlaylistClear"] = 0.6
    fake.build("SetFilter", 2.0, stops=True)
    radio = threading.Thread(target=lambda: mgr.clear_for_radio(lambda: None, station=lambda: None), daemon=True)
    came = len(fake.arrivals)
    radio.start()
    assert _wait(lambda: b._inflight is not None
                 and "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    n = len(fake.commands)
    assert b.pause()
    changing = threading.Thread(target=lambda: hb.change_dsp({"filter": "f57"}), daemon=True)
    changing.start()
    radio.join(10)
    changing.join(10)
    assert _wait(lambda: "SetFilter" in [c for c, _ in fake.commands[n:]], timeout=5)
    assert _wait(lambda: fake._silent_until <= fake.clock.monotonic(), timeout=8)    # the build is over
    _settled(fake)
    sent = [c for c, _ in fake.commands[n:] if c not in _QUESTIONS]
    assert fake.state != int(PlaybackState.PLAYING), (fake.state, sent)
    assert not [c for c in sent if c in ("SelectTrack", "Play")], sent


def test_a_next_during_a_play_next_at_a_spot_only_moves_the_spot(fake, listens, monkeypatch):
    """HQPlayer stopped at a spot on track 2; a track is queued to play next
    behind it, and the person presses Next while HQPlayer takes the insert:
    as at a spot with nothing in flight, the spot moves to the next slot —
    the new track — and nothing sounds."""
    mgr = _album(3)
    b = _attach(mgr)
    try:
        player_router = _stopped_at_spot(fake, mgr, monkeypatch)
        fake.service["PlaylistRemove"] = 0.6
        n, came = len(fake.commands), len(fake.arrivals)
        inserting = threading.Thread(target=lambda: mgr.append(
            [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
        inserting.start()
        assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
        assert b._inflight is not None
        assert _quick(player_router.next_track)["ok"]
        inserting.join(10)
        _settled(fake)
        assert [it.track_id for it in mgr.queue.snapshot()] == [
            "track-3", "track-2", "track-31", "track-1"]
        assert _start_sent(fake, n) == [] and fake.state == int(PlaybackState.STOPPED)
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 3, "position": 0})
    finally:
        b.shutdown()


def test_a_next_made_before_a_play_next_reads_hqplayer_at_a_spot_moves_the_spot(fake, listens,
                                                                               monkeypatch):
    """The same spot and insert; the person presses Next before the insert
    reads what HQPlayer plays. The read names the spot's track, never the
    one the Next moved to: the spot moves to the new track, nothing sounds."""
    mgr = _album(3)
    b = _attach(mgr)
    try:
        player_router = _stopped_at_spot(fake, mgr, monkeypatch)
        place = b._place_after
        said = {}

        def next_first(*a):
            if not said:
                t = threading.Thread(target=lambda: said.update(player_router.next_track()),
                                     daemon=True)
                t.start()
                t.join(5)
            return place(*a)
        monkeypatch.setattr(b, "_place_after", next_first)
        n = len(fake.commands)
        assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
        _settled(fake)
        assert said.get("ok"), said
        assert [it.track_id for it in mgr.queue.snapshot()] == [
            "track-3", "track-2", "track-31", "track-1"]
        assert _start_sent(fake, n) == [] and fake.state == int(PlaybackState.STOPPED)
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 3, "position": 0})
    finally:
        b.shutdown()


def test_a_next_during_a_paused_reorders_rebuild_only_moves_the_spot(fake, listens,
                                                                     monkeypatch):
    """Paused on slot 2 at 2:30; a new order needs a rebuild, which leaves
    HQPlayer stopped at the spot. Next pressed while HQPlayer takes it: the
    spot moves to the next slot, nothing sounds."""
    mgr = _album(3)
    player_router = _routes_on(monkeypatch, mgr)
    b = _attach(mgr)
    try:
        _paused_on_2_at_150(fake, mgr)
        n = _slow_adds(fake)
        reorder = threading.Thread(target=lambda: player_router.reorder(
            player_router.ReorderRequest(order=["track-3", "track-2", "track-1"])), daemon=True)
        reorder.start()
        _handing_over(fake, n)
        assert b._inflight is not None
        assert _quick(player_router.next_track)["ok"]
        reorder.join(10)
        _settled(fake)
        assert _start_sent(fake, n) == [] and fake.state == int(PlaybackState.STOPPED)
        assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 3, "position": 0})
    finally:
        b.shutdown()


def test_a_previous_while_a_restarted_hqplayer_gets_the_queue_back_moves_nothing(fake, output,
                                                                                monkeypatch):
    """HQPlayer restarted under the playing track — stopped, its playlist
    empty, no spot of ours — and the reconverge hands it the queue afresh;
    the person presses Previous meanwhile. Nothing to count from: the word
    moves nothing and starts nothing, and HQPlayer gets the queue back whole
    — never a fault answered 503."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    fake.restart()
    assert _poked(lambda: b, lambda: b._inflight is not None, timeout=10)
    assert _quick(player_router.previous_track)["ok"]
    _settled(fake)
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)])
    assert _start_sent(fake, n) == [] and fake.state == int(PlaybackState.STOPPED)


def test_a_restarted_hqplayer_gets_the_queue_back_once_the_manager_holds_its_status(fake, output,
                                                                                     monkeypatch):
    """B-282: the poller's pass starts the reconverge only after it says what
    it read — the hand-over holds a person's word until its end, and the
    word is decided on the status said last. Started first, a Previous
    pressed in that window read the track HQPlayer played before its restart
    ("playing" at 42 s: restart the track) and its Seek 0 reached the
    restarted HQPlayer after the hand-over. The restart's own status
    advances nothing: no slot, no start, the queue as it was."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    held = []
    start = hb.HqpBackend._start_reconverge

    def started(self, press=False):
        held.append((mgr._latest_status.get("state"), mgr._latest_status.get("track_index")))
        return start(self, press)
    monkeypatch.setattr(hb.HqpBackend, "_start_reconverge", started)
    queue = [it.track_id for it in mgr.queue.snapshot()]
    n = _slow_adds(fake)
    fake.restart()
    assert _poked(lambda: b, lambda: b._inflight is not None, timeout=10)
    assert held[0] == ("stopped", 0)
    assert _quick(player_router.previous_track)["ok"]
    _settled(fake)
    assert _wait(lambda: fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)])
    assert _start_sent(fake, n) == [] and fake.state == int(PlaybackState.STOPPED)
    assert [it.track_id for it in mgr.queue.snapshot()] == queue
    assert mgr._latest_status.get("state") == "stopped"


def test_a_tap_held_by_a_new_queue_hqplayer_refused_whole_is_said_with_its_refusal(
        fake, output, monkeypatch):
    """HQPlayer refuses every file of a new queue — nothing commits — and a
    tap made while it was handed the album names a track only that album
    holds: the replace is answered in HQPlayer's words, the tap's "not
    played" with them."""
    from playback.manager import QueueRefused
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.refuse.add("B/0")
    n = _slow_adds(fake)
    out = {}

    def replace():
        try:
            out["result"] = mgr.replace_queue(_b_album(), play=True)
        except Exception as e:
            out["error"] = e
    loading = threading.Thread(target=replace, daemon=True)
    loading.start()
    _handing_over(fake, n)
    assert _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=2, track_id="track-12")))["ok"]
    loading.join(10)
    _settled(fake)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    error = out.get("error")
    assert isinstance(error, QueueRefused) and "refused all 3 tracks" in str(error), out
    from playback.manager import said_with
    assert said_with(error) == "Song 12, played meanwhile, is not in the queue — not played"


def test_a_next_held_by_a_play_next_hqplayer_refused_whole_steps_on_the_queue_as_it_stands(
        fake, output, monkeypatch):
    """Track 1 plays; a track queued to play next is refused by HQPlayer —
    the queue takes nothing. Next pressed while HQPlayer took the insert
    steps on the queue as it stands: track 2 plays."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    fake.refuse.add("N/01.flac")
    came, out = len(fake.arrivals), {}
    inserting = threading.Thread(target=lambda: out.update(added=mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next")), daemon=True)
    inserting.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b._inflight is not None
    assert _quick(player_router.next_track)["ok"]
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 0, out
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"), (
        fake.state, fake.track, fake.playlist)


def test_seek_pause_play_during_the_radios_clear_keeps_the_seek(fake, output):
    """Seek to 60 s, Pause, Play while the radio's clear is on its way, the
    seed playing on: the Seek moved what plays, the Pause held it there, the
    Play resumed it — HQPlayer plays at 60 s."""
    mgr, b = output
    fake.service["PlaylistClear"] = 0.6
    n, came = len(fake.commands), len(fake.arrivals)
    radio = threading.Thread(target=lambda: mgr.clear_for_radio(lambda: None, station=lambda: None), daemon=True)
    radio.start()
    assert _wait(lambda: "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b._inflight is not None
    assert _quick(lambda: b.seek(60))
    assert _quick(b.pause)
    assert _quick(b.play)
    radio.join(10)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    assert fake.state == int(PlaybackState.PLAYING)
    assert ("Seek", {"position": "60"}) in sent, sent


def test_held_words_a_newer_word_overtook_do_not_go(fake, output):
    """Held words carried out once a newer word of the person's holds: none
    goes — not even a Play that would start a play press on a playlist that
    is no mirror (lost to a refusal, HQPlayer stopped), which no request
    gate sees before it."""
    mgr, b = output
    b.stop()
    _stopped(mgr, fake)
    b.lose_mirror("HQPlayer refused all 1 tracks", by="refusal")
    held = _link().accept("transport")          # the word's number, as it was held
    assert b.pause()                            # a newer word, sent at once
    n = len(fake.commands)
    b._send_words([(held, "Play", None)])
    _settled(fake)
    assert b._pressed is None
    assert not [c for c, _ in fake.commands[n:] if c not in _QUESTIONS], fake.commands[n:]


# The URIs failing ends the reconverge's thread with that error: the scenario's premise
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_rebuild_whose_uris_fail_leaves_no_number_pending(fake, output, monkeypatch):
    """HQPlayer back stopped with an empty playlist: the reconverge numbers its
    rebuild as it begins holding words, then makes each slot's URI — and that
    fails (a media port another process holds, in stream mode). Nothing was
    taken afresh, so no number of it stays pending: a start made before it,
    still owed, is not superseded by a rebuild that never was."""
    mgr, b = output
    _stopped(mgr, fake)
    with fake._lock:
        fake.playlist, fake.track = [], 0
    link = _link()
    uri_for, tried = b._uri_for, threading.Event()

    def media_port_taken(item):
        if threading.current_thread().name == "hqp-reconverge":
            tried.set()
            raise RuntimeError("media port 8830 is already in use by another process")
        return uri_for(item)
    monkeypatch.setattr(b, "_uri_for", media_port_taken)
    older = link.item("start", link.accept("transport"))    # a start owed from before
    b.lose_mirror("HQPlayer came back with a different playlist (restarted?)")
    assert tried.wait(10), "the reconverge never made its URIs"
    assert _wait(lambda: not any(t.name == "hqp-reconverge" for t in threading.enumerate()))
    assert link.superseded(older) is None, (link.superseded(older), link._pending)
    assert link._pending == {}, link._pending


# -- A new order names slots, on the output it was made for ----------------------------


@pytest.mark.parametrize("order", [["track-2", "track-1", "track-3"],    # a rebuild
                                   ["track-1", "track-3", "track-2"]])   # seamless
def test_a_new_order_planned_on_one_hqplayer_is_refused_on_another(fake, fake_b, output,
                                                                   monkeypatch, order):
    """A plays; a new order is planned while it does, and the person picks
    HQPlayer B before the order is applied. The plan's position and resume
    were A's: on B it is refused whole (409). B plays on where A was, as the
    switch carries it, and the refused order changes nothing there."""
    from fastapi import HTTPException
    mgr, b = output                                 # A plays slot 1
    settings_router = _picker(monkeypatch, fake)
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def switched_first(plan):
        _pick(settings_router, type="hqplayer", hqplayer={"host": "127.0.0.1",
                                                          "port": fake_b.port})
        assert mgr.active is not b
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", switched_first)
    try:
        with pytest.raises(HTTPException) as refused:
            player_router.reorder(player_router.ReorderRequest(order=order))
        assert refused.value.status_code == 409, refused.value.detail
        _settled(fake)
        assert fake_b.state == int(PlaybackState.PLAYING) and fake_b.track == 1, (
            fake_b.state, fake_b.track, fake_b.position)
        assert fake_b.playlist == [_A.format(i) for i in (1, 2, 3)], fake_b.playlist
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    finally:
        if mgr.active is not None:
            mgr.active.shutdown()


def test_a_new_order_over_a_rebind_that_cleared_a_track_moves_that_slot(fake, output,
                                                                       monkeypatch):
    """Between the route's read and the apply, slot 3's file left the
    library with its track — re-bound in place to a pass-through entry, its
    track id cleared. The new order names slots, not track ids: that slot
    goes where the order put it, and HQPlayer and the queue agree."""
    mgr, b = output                                 # playing slot 1 of 3
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def rebound_first(plan):
        with mgr._mutate_lock, b.mutation():         # as rebind_files does
            moved = mgr.queue.rebind(
                lambda items: [{"track_id": None, "media_file_id": None,
                                "source": {"kind": "uri", "uri": "file:///E:/Music/A/03.flac"}}
                               if i == 3 else None for i, _ in enumerate(items, start=1)],
                None)
            assert len(moved) == 1
            b.queue_changed("rebind")
        b.queue_start()
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", rebound_first)
    assert player_router.reorder(player_router.ReorderRequest(
        order=["track-1", "track-3", "track-2"]))["ok"]
    queue = [it.source.get("uri") or "file:///" + it.source["path"]
             for it in mgr.queue.snapshot()]
    assert queue == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac",
                     "file:///E:/Music/A/02.flac"], queue
    assert b._mirror == "step" and fake.playlist == queue, (fake.playlist, b._mirror)


def test_a_new_order_of_a_track_queued_from_two_rips_hands_each_rip(fake, output, monkeypatch):
    """Track 2 queued twice from two rips — another album's copy: the same
    track, another file. A new order hands HQPlayer each rip at the slot the
    order gives it, and HQPlayer and the queue agree."""
    mgr, b = output                                 # playing slot 1 of 3
    player_router = _routes_on(monkeypatch, mgr)
    other = QueueItem(track_id="track-2", media_file_id=22,
                      source={"kind": "file", "path": "E:/Music/C/02.flac", "format": "FLAC"},
                      title="Song 2", artist="Artist", album="Compilation")
    assert mgr.append([other]) == 1
    assert player_router.reorder(player_router.ReorderRequest(
        order=["track-1", "track-3", "track-2", "track-2"]))["ok"]
    queue = ["file:///" + it.source["path"] for it in mgr.queue.snapshot()]
    assert queue == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac",
                     "file:///E:/Music/A/02.flac", "file:///E:/Music/C/02.flac"], queue
    assert b._mirror == "step" and fake.playlist == queue, fake.playlist


def test_a_tap_on_the_second_copy_during_a_new_order_plays_that_copy(fake, output,
                                                                     monkeypatch):
    """Track 1 queued twice — [1, 2, 3, 1'], the first copy playing — and a
    seamless new order [1, 3, 2, 1'] goes to HQPlayer; the person taps the
    fourth row (the second copy) meanwhile: HQPlayer plays its fourth entry,
    never the playing first copy restarted."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    assert mgr.append([_item("E:/Music/A/01.flac", 1)], "end") == 1
    assert len(fake.playlist) == 4
    fake.service["PlaylistRemove"] = 0.4
    n = len(fake.commands)
    reorder = threading.Thread(target=lambda: player_router.reorder(player_router.ReorderRequest(
        order=["track-1", "track-3", "track-2", "track-1"])), daemon=True)
    reorder.start()
    assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=5)
    assert b._inflight is not None
    said = _quick(lambda: player_router.jump(
        player_router.JumpRequest(index=4, track_id="track-1")))
    reorder.join(10)
    _settled(fake)
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-3", "track-2", "track-1"]
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 4, (
        said, fake.track, _start_sent(fake, n))


def test_a_new_order_hqplayer_refuses_is_said_once_in_its_words(fake, output, monkeypatch,
                                                                caplog):
    """HQPlayer refuses a step of a new order: the route answers its words,
    and the refusal is logged once, as HQPlayer's answer — never again as a
    fault with a traceback."""
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.replies["PlaylistRemove"] = '<PlaylistRemove result="Error">busy</PlaylistRemove>'
    with pytest.raises(HTTPException) as refused:
        player_router.reorder(player_router.ReorderRequest(
            order=["track-1", "track-3", "track-2"]))
    assert refused.value.status_code == 503 and "did not take the new order" in str(
        refused.value.detail), refused.value.detail
    said = [r for r in caplog.records if "did not take the new order: busy" in r.getMessage()]
    assert len(said) == 1 and said[0].levelno == logging.WARNING, [
        (r.name, r.levelname, r.getMessage()) for r in said]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], caplog.text


# -- What HQPlayer did not answer, or moved on from, in step -----------------------------


def test_a_seamless_new_order_whose_removal_hqplayer_left_unanswered_is_the_queues(
        fake, output, monkeypatch):
    """In step, track 1 plays; the person swaps tracks 2 and 3. HQPlayer
    leaves the first removal unanswered within its wait, and carries it out
    once its silence is over: the new order is the queue's, the mirror lost,
    and HQPlayer gets the queue back at its next answer — never a refusal
    that leaves the queue in its old order and HQPlayer short of a track."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _link().client.timeout = 0.5                      # a command's wait, shortened
    fake.service["PlaylistRemove"] = 1.0              # busy: the removal goes unanswered
    try:
        said = player_router.reorder(player_router.ReorderRequest(
            order=["track-1", "track-3", "track-2"]))
    finally:
        del fake.service["PlaylistRemove"]
        _link().client.timeout = hl.COMMAND_WAIT_S
    assert said["ok"], said
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3", "track-2"]
    want = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac",
            "file:///E:/Music/A/02.flac"]
    assert _wait(lambda: fake.playlist == want and b._mirror == "step", timeout=10), (
        fake.playlist, b._mirror)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1


def test_a_reconverge_whose_removal_hqplayer_left_unanswered_is_due_again(fake, output,
                                                                        monkeypatch):
    """The mirror lost through a silence, HQPlayer playing an entry of ours:
    its next answer gives it the queue back behind that entry. HQPlayer
    leaves that removal unanswered too, and carries it out once its silence
    is over: the reconverge is due again, and HQPlayer ends with the queue
    behind what it plays."""
    mgr, b = output                                  # playing slot 1 of 3
    mgr.queue.append([_item("E:/Music/A/04.flac", 4)])
    with fake._lock:
        fake.playlist = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                         "file:///E:/Music/X/10.flac", "file:///E:/Music/A/03.flac"]
        fake.track, fake.state, fake.position = 2, int(PlaybackState.PLAYING), 10.0
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2)
    _link().client.timeout = 0.5                      # a command's wait, shortened
    fake.service["PlaylistRemove"] = 1.0              # busy: the removal goes unanswered
    n = len(fake.commands)
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
    try:
        assert _wait(lambda: any(c == "PlaylistRemove" for c, _ in fake.commands[n:]), timeout=8)
    finally:
        del fake.service["PlaylistRemove"]
        _link().client.timeout = hl.COMMAND_WAIT_S
    want = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
            "file:///E:/Music/A/03.flac", "file:///E:/Music/A/04.flac"]
    assert _poked(lambda: b, lambda: fake.playlist == want, timeout=15), (
        fake.playlist, b._mirror, b._reconverge_due)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2


def test_a_seamless_new_order_after_hqplayer_moved_on_never_stops_it(fake, output, monkeypatch):
    """In step: the new order is planned while HQPlayer reads slot 1, and
    HQPlayer moves on to track 2 by itself before the order goes. The entry it
    plays is never removed: the new order is the queue's, the mirror lost,
    and HQPlayer, playing on, gets what lies behind it at its next answer."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def moved_on_first(plan):
        with fake._lock:                            # HQPlayer's own advance, not read yet
            fake.track, fake.position = 2, 0.0
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", moved_on_first)
    said = player_router.reorder(player_router.ReorderRequest(
        order=["track-1", "track-3", "track-2"]))
    assert said["ok"] and said["interrupted"] is False, said
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3", "track-2"]
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"
    assert not [a for c, a in fake.commands if c == "PlaylistRemove"
                and a.get("index") == str(fake.track)], fake.commands


def test_a_rebuilt_new_order_after_hqplayer_moved_on_never_restarts_what_played(fake, output,
                                                                              monkeypatch):
    """In step, a new order that needs a rebuild is planned while slot 1 plays
    at 0:42; HQPlayer moves on to track 2 by itself before it goes. Nothing
    is rebuilt over the track it plays, nor the finished one started again:
    the new order is the queue's, the mirror lost, HQPlayer playing on."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def moved_on_first(plan):
        with fake._lock:                            # HQPlayer's own advance, not read yet
            fake.track, fake.position = 2, 0.0
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", moved_on_first)
    n = len(fake.commands)
    said = player_router.reorder(player_router.ReorderRequest(
        order=["track-2", "track-1", "track-3"]))
    assert said["ok"], said
    _settled(fake)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-2", "track-1", "track-3"]
    assert not [c for c, _ in fake.commands[n:] if c in ("Stop", "SelectTrack", "Seek")], [
        c for c, _ in fake.commands[n:] if c not in _QUESTIONS]
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"


def _moved_on_to_2_first(monkeypatch, fake, b, position=0.0):
    """HQPlayer moves on to track 2 by itself before a "play next" goes —
    after the status its anchor came from, not read yet."""
    insert = b.queue_insert_next

    def moved_on_first(items, anchor_index):
        with fake._lock:
            fake.track, fake.position = 2, position
        return insert(items, anchor_index)
    monkeypatch.setattr(b, "queue_insert_next", moved_on_first)
    return insert


def test_a_play_next_after_hqplayer_moved_on_goes_behind_what_it_plays(fake, output,
                                                                       monkeypatch):
    """In step, track 1 plays; a "play next" is anchored on the slot the last
    status named, and HQPlayer moves on to track 2 by itself before the
    insert goes: the track goes behind what HQPlayer reads — in HQPlayer and
    in the queue alike, the mirror in step — and the sound never stops."""
    mgr, b = output
    _moved_on_to_2_first(monkeypatch, fake, b)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"
    assert fake.playlist[fake.track] == "file:///E:/Music/N/01.flac", fake.playlist
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-31", "track-3"]
    assert b._mirror == "step"


def test_a_removal_after_a_play_next_hqplayer_moved_on_from_never_stops_the_music(
        fake, output, monkeypatch):
    """The same "play next", then the person removes the new track from the
    queue sheet: in step the removal goes by its slot — the new track leaves
    HQPlayer, and what plays plays on."""
    mgr, b = output
    insert = _moved_on_to_2_first(monkeypatch, fake, b)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    monkeypatch.setattr(b, "queue_insert_next", insert)
    slot = next(i for i, it in enumerate(mgr.queue.snapshot(), 1) if it.track_id == "track-31")
    assert mgr.remove(slot, track_id="track-31")
    assert fake.state == int(PlaybackState.PLAYING), (fake.state, fake.track, fake.playlist)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"
    assert "file:///E:/Music/N/01.flac" not in fake.playlist, fake.playlist


def test_a_tap_after_a_play_next_hqplayer_moved_on_from_plays_the_tapped_track(
        fake, output, monkeypatch):
    """The same "play next", then the person taps the new track's row: the
    new track plays — never the one HQPlayer had moved on to, started over."""
    mgr, b = output
    _moved_on_to_2_first(monkeypatch, fake, b, position=30.0)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    slot = next(i for i, it in enumerate(mgr.queue.snapshot(), 1) if it.track_id == "track-31")
    assert b.select(slot, "track-31")
    _settled(fake)
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/N/01.flac", (
        fake.track, fake.playlist)


def test_a_play_next_read_while_hqplayer_opens_the_next_entry_never_removes_it(
        fake, output, monkeypatch):
    """In step, track 1 plays; before a "play next" goes HQPlayer opens entry
    2 by itself — its Status says it plays and names no entry yet, which
    gives no verdict on what it reads: no reading. The entry it opens is
    never removed from under it; the insert is the queue's, the mirror
    lost."""
    mgr, b = output
    insert = b.queue_insert_next

    def opening_entry_2_first(items, anchor_index):
        with fake._lock:
            fake.track, fake.position, fake.opening = 2, 0.0, 50
        return insert(items, anchor_index)
    monkeypatch.setattr(b, "queue_insert_next", opening_entry_2_first)
    n = len(fake.commands)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    assert [c for c, _ in fake.commands[n:] if c == "PlaylistRemove"] == []
    assert fake.state == int(PlaybackState.PLAYING) and b._mirror == "lost", (
        fake.state, b._mirror, fake.playlist)


@pytest.mark.parametrize("order", [["track-1", "track-3", "track-2"],    # seamless
                                   ["track-2", "track-1", "track-3"]])   # a rebuild
def test_a_new_order_read_in_a_state_hqplayer_does_not_name_never_touches_what_it_starts(
        fake, output, monkeypatch, order):
    """In step, slot 1 plays at 0:42; before the new order goes HQPlayer is
    starting entry 2 by itself, its Status in a state the SDK does not name
    (Embedded said 5 while it started a play): no verdict on it — not
    stopped, not idle. The entry it starts is never removed, nor the
    finished track started again over it: the new order is the queue's, the
    mirror lost."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def starting_entry_2_first(plan):
        with fake._lock:
            fake.state, fake.track, fake.position = 5, 2, 0.0
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", starting_entry_2_first)
    n = len(fake.commands)
    player_router.reorder(player_router.ReorderRequest(order=order))
    _settled(fake)
    sent = [(c, a.get("index")) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    assert ("PlaylistRemove", "2") not in sent and "Stop" not in [c for c, _ in sent], sent
    assert [it.track_id for it in mgr.queue.snapshot()] == order


def test_a_rebuild_that_sends_nothing_leaves_no_failure_to_explain(fake, output, monkeypatch):
    """In step, a new order that needs a rebuild is planned while slot 1
    plays; HQPlayer moves on to track 2 before it goes, so the rebuild reads
    that in its sequence and sends nothing — HQPlayer plays on. Nothing
    failed: when the person then pauses, Now Playing offers no failed
    attempt to explain."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    apply = mgr.apply_reorder

    def moved_on_first(plan):
        with fake._lock:
            fake.track, fake.position = 2, 0.0
        return apply(plan)
    monkeypatch.setattr(mgr, "apply_reorder", moved_on_first)
    assert player_router.reorder(player_router.ReorderRequest(
        order=["track-2", "track-1", "track-3"]))["ok"]
    _settled(fake)
    assert _poked(lambda: b, lambda: (any(a.intent == "rebuild" for a in diag.attempts())),
                 timeout=5), "the rebuild's attempt never closed"
    with fake._lock:
        fake.state = int(PlaybackState.PAUSED)
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", timeout=5)
    assert mgr._latest_status.get("diagnosis") is None, mgr._latest_status.get("diagnosis")
    assert all(a.verdict["code"] != "unknown" for a in diag.attempts()), [
        (a.intent, a.end, a.verdict["code"]) for a in diag.attempts()]


@pytest.mark.parametrize("how", ["unanswered", "answered"])
def test_a_play_on_a_pause_whose_repair_hqplayer_left_unanswered_gets_the_queue_back(
        fake, output, monkeypatch, how):
    """A drifted playlist — [1, 2, x, 3] for the queue [1, 2, 3, 4] — HQPlayer
    paused on entry 2, ours. Play resumes it, and the repair behind the
    entry it reads begins. HQPlayer leaves the repair's first removal
    unanswered and carries it out once its silence is over: what it answers
    late it still does, so the playlist is lost through that silence and
    HQPlayer gets the queue behind what it plays back — never a drift,
    which nothing mends, over a playlist HQPlayer cut short meanwhile."""
    mgr, b = output                                  # playing slot 1 of 3
    mgr.queue.append([_item("E:/Music/A/04.flac", 4)])
    with fake._lock:
        fake.playlist = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
                         "file:///E:/Music/X/10.flac", "file:///E:/Music/A/03.flac"]
        fake.track, fake.state, fake.position = 2, int(PlaybackState.PAUSED), 10.0
    assert _wait(lambda: mgr._latest_status.get("state") == "paused"
                 and mgr._latest_status.get("track_index") == 2)
    b._drifted("an edit made outside this node")
    assert b._mirror == "drift"
    _link().client.timeout = 0.5                      # a command's wait, shortened
    fake.service["PlaylistRemove"] = 1.0 if how == "unanswered" else 0.0
    n = len(fake.commands)
    try:
        assert b.play()
        assert _wait(lambda: "file:///E:/Music/X/10.flac" not in fake.playlist, timeout=8)
    finally:
        del fake.service["PlaylistRemove"]
        _link().client.timeout = hl.COMMAND_WAIT_S
    want = ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
            "file:///E:/Music/A/03.flac", "file:///E:/Music/A/04.flac"]
    assert _poked(lambda: b, lambda: fake.playlist == want, timeout=10), (
        fake.playlist, b._mirror, b._lost_by, b._reconverge_due)
    assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2


@pytest.mark.parametrize("how", ["refused", "unanswered"])
def test_a_rebind_whose_playlist_hqplayer_did_not_give_loses_the_mirror(fake, how):
    """A playing HQPlayer; slot 3 re-bound to another copy. HQPlayer answers
    the convergence's Status but not its PlaylistGet: no reading is no empty
    playlist — the mirror is lost through a silence (HQPlayer gets the queue
    back at its next answer), never left "in step" over a file that left."""
    mgr = _album(4)
    b = _mirrored(mgr)
    fake.state, fake.track = int(PlaybackState.PLAYING), 1
    if how == "refused":
        fake.replies["PlaylistGet"] = '<PlaylistGet result="Error">busy</PlaylistGet>'
    else:
        _link().client.timeout = 0.5
        fake.service["PlaylistGet"] = 1.0
    try:
        _move(mgr, 3, "E:/Music/B/03.flac", 30)
        b.queue_changed("rebind")
    finally:
        fake.replies.pop("PlaylistGet", None)
        fake.service.pop("PlaylistGet", None)
        _link().client.timeout = hl.COMMAND_WAIT_S
    assert (b._mirror, b._lost_by) == ("lost", "silence"), (b._mirror, fake.playlist)


# -- A tap is resolved as its start goes --------------------------------------------------


def _tap_switched_out_after_its_check(monkeypatch, b, player_router, index, track_id,
                                      at=None):
    """A tap whose thread is switched out right after HqpBackend.select read
    that no mutation holds words (and that the slot is no gap: its first
    _unpark() call, next to that) — or at its first call of `at`, (an
    object, a method's name): returns (thread, the route's answer, release).
    Not at its gap() call: every status the tap's thread says on its way
    there asks the output's gap() of the slots after the playing one
    (PlaybackManager._at_end), under the locks it holds."""
    entered, go = threading.Event(), threading.Event()
    owner, name = at or (b, "_unpark")
    method = getattr(owner, name)
    tapper, said = {}, {}

    def held(*args, **kwargs):
        if threading.current_thread() is tapper.get("t") and not entered.is_set():
            entered.set()
            go.wait(10)
        return method(*args, **kwargs)
    monkeypatch.setattr(owner, name, held)
    t = threading.Thread(target=lambda: said.update(player_router.jump(
        player_router.JumpRequest(index=index, track_id=track_id))), daemon=True)
    tapper["t"] = t
    t.start()
    assert entered.wait(10)
    return t, said, go


def _intents_watched(b):
    """The intent of every attempt the trace holds: closed, closing, watched."""
    with b._att_lock:
        pending = list(b._closing) + ([b._attempt] if b._attempt is not None else [])
    return [a.intent for a in diag.attempts() + pending]


def test_a_tap_as_a_play_next_begins_plays_the_tapped_track(fake, output, monkeypatch):
    """The person taps the third row (track 3) just as a "play next" begins:
    the tap found no mutation holding words, and is switched out before its
    start goes; the play next then holds words and moves HQPlayer's entries
    under the slot, and the tap's start comes before the queue commits the
    insert. Track 3 plays, never HQPlayer's entry 3 of the moved playlist —
    and the start carried out is the attempt watched: the held tap opens
    none of its own, which would be judged with nothing sent."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    t, said, go = _tap_switched_out_after_its_check(monkeypatch, b, player_router, 3, "track-3")
    insert_after = mgr.queue.insert_after

    def once_the_tap_went(*args):
        t.join(10)                              # the queue commits after the tap's start
        return insert_after(*args)
    monkeypatch.setattr(mgr.queue, "insert_after", once_the_tap_went)
    n, came = len(fake.commands), len(fake.arrivals)
    inserting = threading.Thread(target=lambda: mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
    inserting.start()
    assert _wait(lambda: b._inflight is not None
                 and "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    go.set()
    t.join(10)
    inserting.join(10)
    _settled(fake)
    assert said.get("ok"), said
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-31", "track-2", "track-3"]
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (
        said, fake.playlist, fake.track, _start_sent(fake, n))
    watched = _intents_watched(b)
    assert "select" not in watched and b._attempt.intent == "play", watched


def test_a_tap_across_a_removal_that_committed_plays_the_tapped_track(fake, output,
                                                                      monkeypatch):
    """The queue [1, 2, 3, 4], track 1 playing; the person taps track 3 and,
    while the tap is switched out after its check, track 2 is removed and the
    removal commits. Track 3 plays — never the third slot of the queue as it
    now stands."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    assert mgr.append([_item("E:/Music/A/04.flac", 4)], "end") == 1
    assert fake.playlist[-1] == "file:///E:/Music/A/04.flac"
    t, said, go = _tap_switched_out_after_its_check(monkeypatch, b, player_router, 3, "track-3")
    n = len(fake.commands)
    assert mgr.remove(2, "track-2")
    go.set()
    t.join(10)
    _settled(fake)
    assert said.get("ok"), said
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-3", "track-4"]
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (
        said, fake.playlist, fake.track, _start_sent(fake, n))


def test_a_tap_as_the_playlist_stops_being_a_mirror_is_a_play_press(fake, output, monkeypatch):
    """The queue [1, 2, 3], track 1 playing, in step; the person taps track 3
    and, while the tap waits to ask for the command lock, an entry is added
    in HQPlayer's own window ahead of it: the canary finds the playlist
    drifted. The tap goes as a play press of track 3 — never HQPlayer's
    entry 3, which names no slot of the queue any more."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)              # the canary on every tick
    t, said, go = _tap_switched_out_after_its_check(monkeypatch, b, player_router, 3, "track-3",
                                                    at=(b._link, "command"))
    n = len(fake.commands)
    with fake._lock:
        fake.playlist.insert(1, "file:///Elsewhere/theirs.flac")
    assert _wait(lambda: b._mirror == "drift", timeout=5), b._mirror
    go.set()
    t.join(10)
    _settled(fake)
    assert said.get("ok"), said
    assert fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac", (
        said, fake.playlist, fake.track, _start_sent(fake, n))


def test_a_tap_on_a_renderer_while_a_removal_resyncs_names_its_track(monkeypatch):
    """A renderer (DLNA, the browser) plays the slot it is given and holds no
    words. Another device removes track 2 of [1, 2, 3, 4]; the removal has
    committed and the renderer re-syncs, the queue lock held. The person taps
    the third row of a sheet showing [1, 2, 3, 4] — track 3 — and track 3
    plays: the route hands such an output the slot that holds the track."""
    from routers import player as player_router
    mgr = PlaybackManager()
    mgr.queue.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3, 4)])
    played = []
    resyncing, done = threading.Event(), threading.Event()

    class Renderer:
        id = "dlna"
        holds_words = False

        def select(self, index, track_id=None):           # as DlnaBackend.select
            item = mgr.queue.item_at(index)
            if item is None:
                return False
            played.append(item.track_id)
            return True

        def pressing(self):
            return None

        def queue_remove(self, index):
            return True

        def queue_changed(self, kind, *, play=False, start=None):     # its re-sync, on its loop
            resyncing.set()
            done.wait(5)

        @contextmanager
        def mutation(self):
            yield

        def queue_start(self):
            return None
    r = Renderer()
    mgr._active = r
    monkeypatch.setattr(player_router, "manager", mgr)
    monkeypatch.setattr(mgr, "ensure_active", lambda: r)
    t = threading.Thread(target=lambda: mgr.remove(2, "track-2"), daemon=True)
    t.start()
    assert resyncing.wait(5)
    said = player_router.jump(player_router.JumpRequest(index=3, track_id="track-3"))
    done.set()
    t.join(5)
    assert played == ["track-3"], (said, played)


class _Behind(threading.Thread):
    """A thread of the test's that waits behind a command the fake holds
    (FakeHqp.hold): joining it lets the command go first. So what the test
    did before it waited for this thread happened while HQPlayer was still
    busy — whatever time that took, where a delay of 1.5 s had to outlast
    it."""

    def __init__(self, release, **kwargs):
        super().__init__(daemon=True, **kwargs)
        self._release = release

    def join(self, timeout=None):
        self._release()
        super().join(timeout)


def _a_slow_volume(b, link, fake) -> _Behind:
    """A volume change HQPlayer is busy with — the command lock held — until
    its thread is joined."""
    vol = _Behind(fake.hold("Volume"), target=lambda: b.set_volume(-10))
    vol.start()
    assert _wait(lambda: link.lock.owner is not None, timeout=3)
    return vol


def _a_tap_waiting_behind_a_slow_volume(b, link, fake):
    """A slow volume change holds the command lock, and a tap on the third
    row (track 3) — finding nothing in flight — waits its turn behind it:
    (the tap's thread, what it said, the volume's thread). The volume change
    ends once either thread is joined."""
    vol = _a_slow_volume(b, link, fake)
    said = {}

    def tap():
        # HqpBackend.select as the jump route calls it (its play gate would
        # ask HQPlayer a question behind the volume first)
        try:
            said["ok"] = b.select(3, "track-3")
        except Exception as e:                  # a 409, as the route answers it
            said["error"] = e
    tapper = _Behind(vol._release, target=tap)
    return tapper, said, vol


def test_a_tap_held_after_its_turn_never_overtakes_a_pause_made_after_it(fake, output):
    """Track 1 plays. A tap on the third row waits its turn behind a slow
    volume change; meanwhile a track is queued to play next — its hand-over
    holds the person's words — and the person presses Pause. Asked after the
    tap, the Pause is the newer word: the tap, held once it has the lock, is
    numbered as it was asked, and HQPlayer ends paused."""
    mgr, b = output
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    inserting = threading.Thread(target=lambda: mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
    inserting.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == 2, timeout=3)
    assert _quick(b.pause)
    tapper.join(10)
    inserting.join(10)
    vol.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PAUSED), (said, fake.state, fake.track)


def test_a_tap_pressed_after_its_turn_never_overtakes_a_pause_made_after_it(fake, output,
                                                                             monkeypatch):
    """The same tap waits its turn; an entry is added in HQPlayer's own
    window (the canary finds the playlist drifted) and the person presses
    Pause, which waits behind the tap. Under the lock the tap finds no
    mirror and becomes a play press — numbered as it was asked, so the
    Pause stays the newer word: HQPlayer ends paused, never playing the
    tapped track."""
    mgr, b = output
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)              # the canary on every tick
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    attached = b._check_attached

    def once_drifted():                         # the tap's sequence, the lock its own
        if threading.current_thread() is tapper:
            assert _wait(lambda: b._mirror == "drift", timeout=10)
        return attached()
    monkeypatch.setattr(b, "_check_attached", once_drifted)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    paused = {}
    pauser = threading.Thread(target=lambda: paused.update(ok=b.pause()), daemon=True)
    pauser.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    with fake._lock:
        fake.playlist.insert(1, "file:///Elsewhere/theirs.flac")
    tapper.join(10)
    pauser.join(10)
    vol.join(10)
    _settled(fake)
    assert fake.state == int(PlaybackState.PAUSED), (said, paused, fake.state, fake.track)


def test_a_tap_refused_under_the_lock_leaves_the_new_queues_start(fake, output, monkeypatch):
    """The person taps the third row (track 3) just as album B — which does
    not hold it — begins to load: the tap found no mutation holding words
    and is switched out after its check; album B's hand-over then holds
    words, and the tap, decided again under the lock, is refused. A tap
    refused there supersedes nothing — the words before stand: album B
    plays from its first track."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    t, said, go = _tap_switched_out_after_its_check(monkeypatch, b, player_router, 3, "track-3")
    replace = mgr.queue.replace

    def once_the_tap_was_answered(items):
        t.join(10)                              # the queue commits after the tap's answer
        return replace(items)
    monkeypatch.setattr(mgr.queue, "replace", once_the_tap_was_answered)
    loading = _loading(mgr, _b_album(), play=True)
    _handing_over(fake, n)
    assert b._inflight is not None
    go.set()
    loading.join(15)
    t.join(10)
    _settled(fake)
    assert said.get("ok") is False and "being loaded" in (said.get("refusal") or ""), said
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-11", "track-12", "track-13"]
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake)
                 and fake.playlist[fake.track - 1].endswith("B/01.flac"), timeout=5), (
        fake.state, fake.track, _start_sent(fake, n))


def test_a_tap_across_a_new_queue_that_committed_plays_its_track(fake, output, monkeypatch):
    """The person taps the third row (track 3) as the same album is started
    again — new slots, the same tracks: the tap is decided under the lock
    once the new queue committed, and finds its track there by the track,
    as its first check does: track 3 plays."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    n = _slow_adds(fake)
    t, said, go = _tap_switched_out_after_its_check(monkeypatch, b, player_router, 3, "track-3")
    gen0 = mgr.queue.generation
    cmd = b._cmd

    def after_the_commit(func, *args, **kw):
        if threading.current_thread() is t:
            assert _wait(lambda: b._inflight is None and mgr.queue.generation != gen0,
                         timeout=10)
        return cmd(func, *args, **kw)
    monkeypatch.setattr(b, "_cmd", after_the_commit)
    loading = _loading(mgr, [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)], play=True)
    _handing_over(fake, n)
    assert b._inflight is not None
    go.set()
    loading.join(15)
    t.join(10)
    _settled(fake)
    assert said.get("ok") and _wait(
        lambda: fake.state == int(PlaybackState.PLAYING)
        and fake.playlist[fake.track - 1].endswith("A/03.flac"), timeout=5), (
        said, fake.state, fake.track, _start_sent(fake, n))


def test_a_play_then_a_seek_held_by_a_clear_that_lost_the_mirror_start_at_the_seek(fake, output):
    """HQPlayer stopped on track 1; a radio begins (its clear reads no entry
    to keep: the mirror is lost) and the person presses Play, then drags the
    position to 60 s while the clear is on its way. Once the queue stands the
    Play is a play press — HQPlayer takes the queue afresh — and the Seek
    moves its start, as the same two words do outside a mutation: the start
    goes at 60 s."""
    mgr, b = output
    b.stop()
    _stopped(mgr, fake)
    fake.service["PlaylistClear"] = 0.6
    came = len(fake.arrivals)
    radio = threading.Thread(target=lambda: mgr.clear_for_radio(lambda: None, station=lambda: None), daemon=True)
    radio.start()
    assert _wait(lambda: b._inflight is not None
                 and "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    n = len(fake.commands)
    assert _quick(b.play)
    assert _quick(lambda: b.seek(60))
    radio.join(10)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    selects = [i for i, (c, _) in enumerate(sent) if c == "SelectTrack"]
    assert selects, sent
    assert ("Seek", {"position": "60"}) in sent[selects[-1]:], sent


def _a_play_next_hqplayer_refuses_whole(mgr, fake, out) -> threading.Thread:
    """A track queued to play next that HQPlayer refuses whole — the queue
    stays as it was — its hand-over under way."""
    fake.service["PlaylistRemove"] = 0.4
    fake.refuse.add("N/01.flac")
    came = len(fake.arrivals)
    inserting = threading.Thread(target=lambda: out.update(added=mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next")), daemon=True)
    inserting.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    return inserting


def test_next_twice_held_by_a_play_next_hqplayer_refused_whole_steps_twice(fake, output,
                                                                           monkeypatch):
    """Track 1 of [1, 2, 3, 4] plays; a "play next" HQPlayer refuses whole
    leaves the queue as it was. Next pressed twice meanwhile counts on the
    queue as it stands, from what HQPlayer plays: track 3."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    assert mgr.append([_item("E:/Music/A/04.flac", 4)], "end") == 1
    out = {}
    inserting = _a_play_next_hqplayer_refuses_whole(mgr, fake, out)
    assert b._inflight is not None
    assert _quick(player_router.next_track)["ok"]
    assert _quick(player_router.next_track)["ok"]
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 0, out
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/A/03.flac"), (
        fake.state, fake.track, fake.playlist)


def test_next_then_play_held_by_a_play_next_hqplayer_refused_whole_plays_the_next(
        fake, output, monkeypatch):
    """Track 1 of [1, 2, 3] plays; a "play next" HQPlayer refuses whole.
    Next, then Play, made meanwhile: the Play keeps the Next's count, which
    counts on the queue as it stands — track 2 plays."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    out = {}
    inserting = _a_play_next_hqplayer_refuses_whole(mgr, fake, out)
    assert b._inflight is not None
    assert _quick(player_router.next_track)["ok"]
    assert _quick(player_router.play)["ok"]
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 0, out
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"), (
        fake.state, fake.track, fake.playlist)


def test_a_next_held_by_a_removal_hqplayer_refused_counts_on_the_queue_as_it_stands(
        fake, output, monkeypatch):
    """Track 1 of [1, 2, 3] plays; the person removes track 2 and HQPlayer
    refuses the removal — the slot stays. Next pressed while HQPlayer was
    asked counts on the queue as it stands, from what HQPlayer plays: track
    2, never the track after it."""
    from playback.base import OutputRefused
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.6
    fake.replies["PlaylistRemove"] = '<PlaylistRemove result="Error">Not now</PlaylistRemove>'
    came, out = len(fake.arrivals), {}

    def removing():
        try:
            out["ok"] = mgr.remove(2, "track-2")
        except OutputRefused as e:
            out["error"] = e
    r = threading.Thread(target=removing, daemon=True)
    r.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b._inflight is not None
    assert _quick(player_router.next_track)["ok"]
    r.join(10)
    _settled(fake)
    fake.replies.pop("PlaylistRemove", None)
    assert isinstance(out.get("error"), OutputRefused), out
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-3"]
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"), (
        fake.state, fake.track, fake.playlist)


def test_next_then_a_seek_held_by_a_play_next_hqplayer_refused_whole_starts_at_the_seek(
        fake, output, monkeypatch):
    """... and Next, then a Seek to 0:30: the Seek keeps the Next's count on
    the queue as it stands — track 2 plays, from 0:30."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    out = {}
    inserting = _a_play_next_hqplayer_refuses_whole(mgr, fake, out)
    assert b._inflight is not None
    n = len(fake.commands)
    assert _quick(player_router.next_track)["ok"]
    assert _quick(lambda: b.seek(30))
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 0, out
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and not _mid_start(fake)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac"), (
        fake.state, fake.track, fake.playlist)
    sent = _start_sent(fake, n)
    assert ("Seek", {"position": "30"}) in sent, sent


def test_a_play_next_read_on_an_entry_not_the_queues_never_removes_it(fake, output,
                                                                       monkeypatch):
    """In step, track 1 plays; before a "play next" goes, another controller
    adds an entry and HQPlayer plays it — no tick has read it yet. The
    insert's own read names no slot of the queue's: the insert is the
    queue's, the mirror lost, and the entry HQPlayer plays is never removed
    from under it."""
    mgr, b = output
    insert = b.queue_insert_next

    def theirs_first(items, anchor_index):
        with fake._lock:
            fake.playlist.append("file:///Elsewhere/theirs.flac")
            fake.track, fake.position = 4, 0.0
        return insert(items, anchor_index)
    monkeypatch.setattr(b, "queue_insert_next", theirs_first)
    n = len(fake.commands)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    removed = [a.get("index") for c, a in fake.commands[n:] if c == "PlaylistRemove"]
    assert removed == [] and b._mirror == "lost", (removed, b._mirror, fake.playlist)
    assert fake.state == int(PlaybackState.PLAYING)
    assert fake.playlist[fake.track - 1] == "file:///Elsewhere/theirs.flac", fake.playlist


def test_a_play_next_read_in_a_state_hqplayer_does_not_name_edits_nothing(fake, output,
                                                                          monkeypatch):
    """In step, track 1 plays; before a "play next" goes, HQPlayer's Status
    says a state the SDK does not name on entry 1 (Embedded said 5 while it
    started a play): no reading — nothing is removed, the insert is the
    queue's and the mirror lost."""
    mgr, b = output
    insert = b.queue_insert_next

    def unnamed_first(items, anchor_index):
        with fake._lock:
            fake.state = 5
        return insert(items, anchor_index)
    monkeypatch.setattr(b, "queue_insert_next", unnamed_first)
    n = len(fake.commands)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    removed = [a.get("index") for c, a in fake.commands[n:] if c == "PlaylistRemove"]
    assert removed == [] and b._mirror == "lost", (removed, b._mirror, fake.playlist)


def test_a_next_held_by_a_play_next_hqplayer_took_after_moving_on_plays_the_new_track(
        fake, output, monkeypatch):
    """In step, track 1 of [1, 2, 3] plays. A "play next" is anchored on the
    slot the last status named, and HQPlayer moves on to track 2 by itself
    before the insert goes: the new track goes behind track 2, in HQPlayer
    and in the queue alike. The person presses Next while HQPlayer takes
    the insert — the route answers that the new track starts. Next from
    what plays is the new track; never track 2, the one HQPlayer plays,
    started over."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    fake.service["PlaylistRemove"] = 0.4
    insert = b.queue_insert_next

    def moved_on_first(items, anchor_index):
        with fake._lock:                    # HQPlayer's own advance, not read yet
            fake.track, fake.position = 2, 30.0
        return insert(items, anchor_index)
    monkeypatch.setattr(b, "queue_insert_next", moved_on_first)
    came, out = len(fake.arrivals), {}
    inserting = threading.Thread(target=lambda: out.update(added=mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next")), daemon=True)
    inserting.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b._inflight is not None
    n = len(fake.commands)
    said = _quick(player_router.next_track)
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 1, out
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-31", "track-3"]
    assert said.get("starts") == {"index": 3, "position": 0, "track_id": "track-31"}, said
    sent = _start_sent(fake, n)
    assert ("SelectTrack", {"index": "2"}) not in sent, (said, sent, fake.track, fake.position)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/N/01.flac"), (
        said, sent, fake.track, fake.playlist)


def test_a_next_held_by_a_play_next_run_hqplayer_moved_into_plays_the_runs_next_track(
        fake, output, monkeypatch):
    """In step, track 1 of [1, 2, 3] plays, and a "play next" run lands
    track by track — each insert anchored on the run's last track. Its
    first track is queued behind track 1; track 1 ends and HQPlayer moves
    on to it by itself — no status has read it — as the run's second track
    lands behind it, its anchor. The person presses Next while HQPlayer
    takes that second track: Next from what plays is the run's second
    track, never its first, the track HQPlayer plays, started over."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    n1 = mgr.queue.item_at(2)
    assert _wait(lambda: b._last_tick is not None and b._last_tick.queue_index == 1
                 and fake.playlist[1] == "file:///E:/Music/N/01.flac", timeout=5)
    fake.service["PlaylistRemove"] = 0.4
    insert = b.queue_insert_next

    def moved_on_first(items, anchor_index):
        with fake._lock:                    # HQPlayer's own advance, not read yet
            fake.track, fake.position = 2, 0.5
        return insert(items, anchor_index)
    monkeypatch.setattr(b, "queue_insert_next", moved_on_first)
    came, out = len(fake.arrivals), {}
    inserting = threading.Thread(target=lambda: out.update(added=mgr.append(
        [_item("E:/Music/N/02.flac", 32)], "next", after=n1)), daemon=True)
    inserting.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b._inflight is not None
    n = len(fake.commands)
    said = _quick(player_router.next_track)
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 1, out
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-31", "track-32", "track-2", "track-3"]
    assert said.get("starts") == {"index": 3, "position": 0, "track_id": "track-32"}, said
    sent = _start_sent(fake, n)
    assert ("SelectTrack", {"index": "2"}) not in sent, (said, sent, fake.track, fake.position)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/N/02.flac"), (
        said, sent, fake.track, fake.playlist)


def test_a_next_held_by_a_tail_play_next_run_hqplayer_moved_into_plays_the_runs_next_track(
        fake, output, monkeypatch):
    """The same run on a tail mirror: HQPlayer plays track 2 of [1, x, 2, 3,
    4] for the queue [1, 2, 3, 4]. The run's first track is queued behind
    track 2; HQPlayer moves on to it by itself — no status has read it — as
    the run's second track lands behind it. The person presses Next while
    HQPlayer takes that second track: Next from what plays, as the insert's
    own read of the tail finds it, is the run's second track."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _tail(mgr, b, fake)
    assert _wait(lambda: b._last_tick is not None and b._last_tick.queue_index == 2
                 and mgr._latest_status.get("track_index") == 2, timeout=5)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    n1 = mgr.queue.item_at(3)
    assert _wait(lambda: fake.playlist == [
        "file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac", "file:///E:/Music/A/02.flac",
        "file:///E:/Music/N/01.flac", "file:///E:/Music/A/03.flac", "file:///E:/Music/A/04.flac"]
        and b._mirror == "tail", timeout=5), (fake.playlist, b._mirror)
    assert _wait(lambda: b._last_tick is not None and b._last_tick.queue_index == 2
                 and mgr._latest_status.get("track_index") == 2, timeout=5)
    fake.service["PlaylistRemove"] = 0.4
    insert = b.queue_insert_next

    def moved_on_first(items, anchor_index):
        with fake._lock:                    # HQPlayer's own advance, not read yet
            fake.track, fake.position = 4, 0.5
        return insert(items, anchor_index)
    monkeypatch.setattr(b, "queue_insert_next", moved_on_first)
    came, out = len(fake.arrivals), {}
    inserting = threading.Thread(target=lambda: out.update(added=mgr.append(
        [_item("E:/Music/N/02.flac", 32)], "next", after=n1)), daemon=True)
    inserting.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b._inflight is not None
    n = len(fake.commands)
    said = _quick(player_router.next_track)
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 1, out
    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "track-1", "track-2", "track-31", "track-32", "track-3", "track-4"]
    assert said.get("starts") == {"index": 4, "position": 0, "track_id": "track-32"}, said
    sent = _start_sent(fake, n)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                 and 1 <= fake.track <= len(fake.playlist)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/N/02.flac"), (
        said, sent, fake.track, fake.playlist)


def test_a_next_held_by_a_tail_play_next_run_counts_from_the_track_hqplayer_still_plays(
        fake, output, monkeypatch):
    """The same tail and run, HQPlayer still on track 2 as the run's second
    track lands behind its first: the insert's read names track 2, never the
    anchor, and a Next held meanwhile starts the run's first track."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    _tail(mgr, b, fake)
    assert _wait(lambda: b._last_tick is not None and b._last_tick.queue_index == 2
                 and mgr._latest_status.get("track_index") == 2, timeout=5)
    assert mgr.append([_item("E:/Music/N/01.flac", 31)], "next") == 1
    n1 = mgr.queue.item_at(3)
    assert _wait(lambda: fake.playlist == [
        "file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac", "file:///E:/Music/A/02.flac",
        "file:///E:/Music/N/01.flac", "file:///E:/Music/A/03.flac", "file:///E:/Music/A/04.flac"]
        and b._mirror == "tail", timeout=5), (fake.playlist, b._mirror)
    fake.service["PlaylistRemove"] = 0.4
    came, out = len(fake.arrivals), {}
    inserting = threading.Thread(target=lambda: out.update(added=mgr.append(
        [_item("E:/Music/N/02.flac", 32)], "next", after=n1)), daemon=True)
    inserting.start()
    assert _wait(lambda: "PlaylistRemove" in [c for _, c in fake.arrivals[came:]], timeout=5)
    assert b._inflight is not None
    n = len(fake.commands)
    said = _quick(player_router.next_track)
    inserting.join(10)
    _settled(fake)
    assert out.get("added") == 1, out
    assert said.get("starts") == {"index": 3, "position": 0, "track_id": "track-31"}, said
    sent = _start_sent(fake, n)
    assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                 and 1 <= fake.track <= len(fake.playlist)
                 and fake.playlist[fake.track - 1] == "file:///E:/Music/N/01.flac"), (
        said, sent, fake.track, fake.playlist)


def test_a_removal_on_a_tail_mirror_stopped_on_an_entry_not_ours_removes_no_other(
        fake, output):
    """A tail mirror, [1, x, 2, 3, 4] for the queue [1, 2, 3, 4]. In
    HQPlayer's own window the person goes to x — no slot of the queue's —
    and stops there; then removes track 3 in Sautium. HQPlayer reads no
    slot of the queue's: no entry is guessed, never track 4 removed in its
    place — the removal is the queue's, the mirror lost, and HQPlayer,
    stopped there, takes the queue afresh at the poller's next tick."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert _wait(lambda: b._last_tick is not None and b._last_tick.queue_index == 2
                 and mgr._latest_status.get("track_index") == 2, timeout=5)
    with fake._lock:
        fake.track, fake.state, fake.position = 2, int(PlaybackState.STOPPED), 0.0
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped"
                 and b._last_tick is not None and b._last_tick.queue_index == 0, timeout=5), (
        mgr._latest_status, b._mirror)
    n = len(fake.commands)
    assert mgr.remove(3, "track-3")
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1", "track-2", "track-4"]
    assert _wait(lambda: b._mirror == "step" and fake.playlist == [
        "file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac",
        "file:///E:/Music/A/04.flac"], timeout=5), (b._mirror, fake.playlist)
    assert [c for c, _ in fake.commands[n:] if c == "PlaylistRemove"] == []


def test_a_removal_on_a_tail_mirror_stopped_within_the_tail_lands_on_its_own_track(
        fake, output):
    """The same tail mirror; in HQPlayer's own window the person goes back
    within the tail only — entry 4 playing, then entry 3 stopped, both
    behind x — and removes track 4 in Sautium. Stopped there HQPlayer still
    reads a slot of the queue's: the removal lands on its own entry, x and
    the mirror kept."""
    mgr, b = output
    _tail(mgr, b, fake)
    assert _wait(lambda: b._last_tick is not None and b._last_tick.queue_index == 2
                 and mgr._latest_status.get("track_index") == 2, timeout=5)
    for entry, state, slot, said in ((4, PlaybackState.PLAYING, 3, "playing"),
                                     (3, PlaybackState.STOPPED, 2, "stopped")):
        with fake._lock:
            fake.track, fake.state, fake.position = entry, int(state), 0.0
        assert _wait(lambda: b._last_tick is not None and b._last_tick.queue_index == slot
                     and mgr._latest_status.get("state") == said, timeout=5), (
            mgr._latest_status, b._mirror)
    assert mgr.remove(4, "track-4")
    with fake._lock:
        playlist = list(fake.playlist)
    assert playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac",
                        "file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac"], (
        b._mirror, playlist)
    assert b._mirror == "tail", b._mirror


def test_a_held_seek_never_moves_a_start_made_after_it(fake, output, monkeypatch):
    """HQPlayer stopped on track 1; a radio's clear loses the mirror; Play,
    then Seek 60, held meanwhile. Once the queue stands the Play becomes a
    play press and the Seek moves its start — but in the moment between the
    carry-out's check of the Seek and its move the person taps the seed's
    row (track 1, from its start: a start of their own on the press, newer
    than the Seek). The Seek, older, never gives the tap its second: the
    tapped track starts from 0 s."""
    mgr, b = output
    b.stop()
    _stopped(mgr, fake)
    fake.service["PlaylistClear"] = 0.6
    fake.service["PlaylistAdd"] = 0.3       # the press's hand-over takes a while
    came = len(fake.arrivals)
    seek_pressed = b._seek_pressed
    tapped = {}

    def tap_lands_first(seconds, *, word=None):
        if word is not None and not tapped:
            t = threading.Thread(target=lambda: tapped.update(ok=b.select(1, "track-1")),
                                 daemon=True)
            t.start()
            t.join(5)
        return seek_pressed(seconds, word=word)
    monkeypatch.setattr(b, "_seek_pressed", tap_lands_first)
    radio = threading.Thread(target=lambda: mgr.clear_for_radio(lambda: None, station=lambda: None), daemon=True)
    radio.start()
    assert _wait(lambda: b._inflight is not None
                 and "PlaylistClear" in [c for _, c in fake.arrivals[came:]], timeout=5)
    n = len(fake.commands)
    assert _quick(b.play)
    assert _quick(lambda: b.seek(60))
    radio.join(10)
    _settled(fake)
    sent = _start_sent(fake, n)
    assert tapped.get("ok"), tapped
    selects = [i for i, (c, _) in enumerate(sent) if c == "SelectTrack"]
    assert selects, sent
    assert ("Seek", {"position": "60"}) not in sent[selects[-1]:], (sent, fake.track,
                                                                    fake.position)


def _a_play_next_holding_words_behind(mgr, b, link):
    """A track queued to play next while the tap waits its turn: its
    hand-over holds the person's words, its sequence behind the tap's."""
    inserting = threading.Thread(target=lambda: mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
    inserting.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == 2, timeout=3)
    return inserting


def _shows_what_plays(mgr, b, fake) -> None:
    """The tap that yielded leaves no trace: the status — the queue sheet's
    active row, Now Playing — names the track HQPlayer plays, never the
    tapped one, and no play press is said to be under way."""
    def shown():
        s = mgr._latest_status
        item = mgr.queue.item_at(s.get("track_index") or 0)
        with fake._lock:
            reads = (fake.playlist[fake.track - 1]
                     if 1 <= fake.track <= len(fake.playlist) else None)
        return (s.get("state") == "playing" and item is not None
                and item.track_id != "track-3" and b._uri_of(item)[0] == reads
                and not s.get("rebuilding"))
    assert _wait(shown, timeout=5), (mgr._latest_status, fake.track, fake.playlist)


def test_a_play_made_while_a_tap_waited_its_turn_plays(fake, output):
    """HQPlayer is paused on track 1. A tap on the third row waits its turn
    behind a slow volume change; a track is queued to play next, and the
    person presses Play — made on what played, without the tap. The tap,
    the older word, yields: the Play goes, HQPlayer plays, and the screen
    shows what it plays — never the tapped track."""
    mgr, b = output
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", timeout=5)
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    inserting = _a_play_next_holding_words_behind(mgr, b, link)
    n = len(fake.commands)
    assert _quick(b.play)
    tapper.join(10)
    inserting.join(10)
    vol.join(10)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    assert fake.state == int(PlaybackState.PLAYING), (said, fake.state, fake.track, sent)
    _shows_what_plays(mgr, b, fake)


def test_a_seek_made_while_a_tap_waited_its_turn_goes(fake, output):
    """Track 1 plays. The same tap waits its turn; a track is queued to play
    next and the person drags the position to 60 s — on what plays. The tap
    yields: the Seek goes, never dropped with the tap, and the screen shows
    what plays."""
    mgr, b = output
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    inserting = _a_play_next_holding_words_behind(mgr, b, link)
    n = len(fake.commands)
    assert _quick(lambda: b.seek(60))
    tapper.join(10)
    inserting.join(10)
    vol.join(10)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    assert ("Seek", {"position": "60"}) in sent, (said, fake.state, fake.track, sent)
    _shows_what_plays(mgr, b, fake)


def _a_tap_whose_press_yields(b, fake, monkeypatch, act) -> tuple:
    """The same tap waits its turn; an entry is added in HQPlayer's own
    window (the canary finds the playlist drifted) and `act` — a word made
    on what played — waits behind the tap. Under the lock the tap finds no
    mirror and becomes a play press; the word goes first, so the press's
    only start is dead before it began. Run to the end: what the tap said,
    what the word returned, and what was sent from the edit on."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    attached = b._check_attached

    def once_drifted():
        if threading.current_thread() is tapper:
            assert _wait(lambda: b._mirror == "drift", timeout=10)
        return attached()
    monkeypatch.setattr(b, "_check_attached", once_drifted)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    done = {}
    actor = threading.Thread(target=lambda: done.update(ok=act()), daemon=True)
    actor.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    with fake._lock:
        fake.playlist.insert(1, "file:///Elsewhere/theirs.flac")
    n = len(fake.commands)
    tapper.join(10)
    actor.join(10)
    vol.join(10)
    _settled(fake)
    sent = [(c, a.get("index") or a.get("uri") or a.get("position")) for c, a in fake.commands[n:]
            if c not in _QUESTIONS]
    return said, done, sent


@pytest.mark.parametrize("word", ["seek", "play"])
def test_a_word_made_while_a_tap_waited_never_leaves_its_press_stopped(fake, output, monkeypatch,
                                                                       word):
    """The tap's press yields to a Seek, or — HQPlayer paused — to a Play
    (_a_tap_whose_press_yields). The press, its start dead before it began,
    rebuilds nothing: the music plays, and the screen shows it."""
    mgr, b = output
    if word == "play":
        assert b.pause()
        assert _wait(lambda: mgr._latest_status.get("state") == "paused", timeout=5)
    act = (lambda: b.seek(60)) if word == "seek" else b.play
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, act)
    assert fake.state == int(PlaybackState.PLAYING), (said, done, fake.state, fake.track,
                                                      b._spot, sent)
    assert "Stop" not in [c for c, _ in sent], sent
    _shows_what_plays(mgr, b, fake)


def _as_the_yielded_press_ends(b, monkeypatch, word) -> dict:
    """`word` made once the yielded tap's press decided to rebuild nothing
    and before it is over (_press_ended): what it returned."""
    ended = b._press_ended
    out = {}

    def word_first(press):
        if not out:
            t = threading.Thread(target=lambda: out.update(ok=word()), daemon=True)
            t.start()
            t.join(5)
        return ended(press)
    monkeypatch.setattr(b, "_press_ended", word_first)
    return out


def test_a_pause_made_as_a_yielded_press_ends_pauses(fake, output, monkeypatch):
    """The yielded tap's press has decided to rebuild nothing; before it is
    over the person presses Pause, on the music the Seek kept playing. The
    Pause goes on its own: never taken by a press over in all but its end
    — sent, HQPlayer paused, the route answering ok."""
    mgr, b = output
    paused = _as_the_yielded_press_ends(b, monkeypatch, b.pause)
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, lambda: b.seek(60))
    assert paused.get("ok"), paused
    assert ("Pause", None) in sent, sent
    assert fake.state == int(PlaybackState.PAUSED), (said, done, fake.state, fake.track, sent)


def test_a_tap_made_as_a_yielded_press_ends_plays_what_it_names(fake, output, monkeypatch):
    """The same moment, the person taps the second row: the track it names
    starts — never swallowed by the press that chose to rebuild nothing."""
    mgr, b = output
    tapped = _as_the_yielded_press_ends(b, monkeypatch, lambda: b.select(2, "track-2"))
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, lambda: b.seek(60))
    assert tapped.get("ok"), tapped

    def plays_track_2():
        with fake._lock:
            return (fake.state == int(PlaybackState.PLAYING)
                    and 1 <= fake.track <= len(fake.playlist)
                    and fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac")
    assert _wait(plays_track_2, timeout=5), (fake.state, fake.track, fake.playlist, sent)


def test_the_reconverge_a_yielded_press_arms_mends_the_playlist(fake, output, monkeypatch):
    """The yielded tap's press loses the mirror so that HQPlayer gets the
    queue back without a stop. The poller, woken by the loss, follows the
    queue before the press is over: it mends the drifted playlist all the
    same, never turned away by the press that chose to rebuild nothing."""
    mgr, b = output
    follow = b._follow_queue
    followed = threading.Event()

    def seen(*a, **kw):
        followed.set()
        return follow(*a, **kw)
    monkeypatch.setattr(b, "_follow_queue", seen)
    ended = b._press_ended

    def after_the_follow(press):
        assert followed.wait(5)
        return ended(press)
    monkeypatch.setattr(b, "_press_ended", after_the_follow)
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, lambda: b.seek(60))
    assert _wait(lambda: b._mirror in ("step", "tail"), timeout=5), (b._mirror, b._lost_by,
                                                                     fake.playlist, sent)
    assert fake.state == int(PlaybackState.PLAYING)
    assert "Stop" not in [c for c, _ in sent], sent


def _a_tap_held_after_a_play_on_what_played(mgr, b, fake) -> tuple:
    """HQPlayer is paused on track 1. A tap on the third row waits its turn;
    a track queued to play next holds the person's words, its hand-over slow
    — a Play made on what played, then the tap's turn: the older word, it
    yielded to the Play, held as nothing. (the threads to join, the command
    count before the words)."""
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", timeout=5)
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    fake.service["PlaylistAdd"] = 1.0
    inserting = _a_play_next_holding_words_behind(mgr, b, link)
    n = len(fake.commands)
    assert _quick(b.play)
    tapper.join(10)                                 # the tap's turn came
    assert b._inflight is not None and not b._inflight.starts, "the tap yielded"
    return (tapper, inserting, vol), n


@pytest.mark.parametrize("word", ["seek", "next"])
def test_a_word_after_the_play_a_held_tap_yielded_to_counts_from_what_played(fake, output, word):
    """A Seek to 60 s, or Next, made once the yielded tap is held: a start a
    newer word superseded takes no more words — they count from what played,
    and the tapped track never starts."""
    mgr, b = output
    threads, n = _a_tap_held_after_a_play_on_what_played(mgr, b, fake)
    assert _quick(lambda: b.seek(60) if word == "seek" else b.next())
    for t in threads:
        t.join(15)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    if word == "seek":
        assert ("Seek", {"position": "60"}) in sent and "SelectTrack" not in [c for c, _ in sent], sent
        _shows_what_plays(mgr, b, fake)
    else:
        def plays(path):
            with fake._lock:
                return (fake.state == int(PlaybackState.PLAYING) and 1 <= fake.track <= len(fake.playlist)
                        and fake.playlist[fake.track - 1] == path)
        # the track after what played: the one queued to play next
        assert _wait(lambda: plays("file:///E:/Music/N/01.flac"), timeout=8), (fake.track, fake.playlist,
                                                                               sent)


def _as_the_yielded_press_begins(b, monkeypatch, word) -> dict:
    """`word` made while the yielded tap's press prepares, before its first
    step — once the word it yielded to holds, its start dead: what it
    returned."""
    begin = b._press_begin
    out = {}

    def word_first(press):
        if not out:
            assert _wait(lambda: press.live(b._link) is None, timeout=5)
            t = threading.Thread(target=lambda: out.update(ok=word()), daemon=True)
            t.start()
            t.join(5)
        return begin(press)
    monkeypatch.setattr(b, "_press_begin", word_first)
    return out


def test_a_seek_made_while_a_yielded_press_prepares_seeks_what_plays(fake, output, monkeypatch):
    """The yielded tap's press is over in all but its decision; the person
    drags the position to 90 s, on what the earlier Seek kept playing. The
    press takes no word: the Seek goes on what plays — never a full
    hand-over to the tapped track at that second."""
    mgr, b = output
    sought = _as_the_yielded_press_begins(b, monkeypatch, lambda: b.seek(90))
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, lambda: b.seek(60))
    assert sought.get("ok"), sought
    assert ("Seek", "90") in sent and "Stop" not in [c for c, _ in sent], sent
    _shows_what_plays(mgr, b, fake)


def test_a_pause_made_while_a_yielded_press_prepares_pauses_what_plays(fake, output, monkeypatch):
    """The same moment, Pause: it goes on what plays, nothing rebuilt —
    HQPlayer paused, never stopped, and Now Playing on what it pauses, never
    the tapped track."""
    mgr, b = output
    paused = _as_the_yielded_press_begins(b, monkeypatch, b.pause)
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, lambda: b.seek(60))
    assert paused.get("ok"), paused
    assert ("Pause", None) in sent and "Stop" not in [c for c, _ in sent], sent

    def shown():
        st = mgr._latest_status
        item = mgr.queue.item_at(st.get("track_index") or 0)
        with fake._lock:
            reads = (fake.playlist[fake.track - 1]
                     if 1 <= fake.track <= len(fake.playlist) else None)
        return (fake.state == int(PlaybackState.PAUSED) and st.get("state") == "paused"
                and item is not None and item.track_id != "track-3" and b._uri_of(item)[0] == reads
                and not st.get("resume") and not st.get("rebuilding"))
    assert _wait(shown, timeout=5), (mgr._latest_status, fake.state, fake.track, sent)


def test_a_next_made_while_a_yielded_press_prepares_counts_from_what_plays(fake, output, monkeypatch):
    """The same moment, Next: it counts from what plays, never from the
    tapped track — track 2 starts (from track 3 the queue's end would keep
    the word, and nothing would go)."""
    mgr, b = output
    stepped = _as_the_yielded_press_begins(b, monkeypatch, b.next)
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, lambda: b.seek(60))
    assert stepped.get("ok"), stepped

    def plays_track_2():
        with fake._lock:
            return (fake.state == int(PlaybackState.PLAYING) and 1 <= fake.track <= len(fake.playlist)
                    and fake.playlist[fake.track - 1] == "file:///E:/Music/A/02.flac")
    assert _wait(plays_track_2, timeout=8), (fake.state, fake.track, fake.playlist, sent)


def _plays(fake, path) -> bool:
    with fake._lock:
        return (fake.state == int(PlaybackState.PLAYING) and 1 <= fake.track <= len(fake.playlist)
                and fake.playlist[fake.track - 1] == path)


def _reads(fake) -> tuple:
    with fake._lock:
        return fake.state, fake.track, list(fake.playlist)


def _a_play_next_holding_words_behind_a_waiting_tap(mgr, b, fake) -> tuple:
    """Track 1 plays; a tap on track 3 waits its turn behind a slow volume,
    and a play next whose adds take a second each begins: it holds words."""
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    fake.service["PlaylistAdd"] = 1.0
    inserting = threading.Thread(target=lambda: mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
    inserting.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == 2, timeout=3)
    return link, said, (tapper, inserting, vol)


@pytest.mark.parametrize("word", ["play", "next"])
def test_a_tap_that_waited_while_a_pause_was_held_yields_to_it(fake, output, word):
    """The tap's turn comes after the person's Pause, held: the tap yields
    to it, held as nothing. A Play after resumes what played; Next counts
    from it — never from the tapped track."""
    mgr, b = output
    link, said, threads = _a_play_next_holding_words_behind_a_waiting_tap(mgr, b, fake)
    assert _quick(b.pause)
    threads[0].join(10)                             # the tap's turn came
    assert b._inflight is not None and not b._inflight.starts, "the tap yielded"
    n = len(fake.commands)
    assert _quick({"play": b.play, "next": b.next}[word])
    for t in threads:
        t.join(15)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    want = "file:///E:/Music/A/01.flac" if word == "play" else "file:///E:/Music/N/01.flac"
    assert _wait(lambda: _plays(fake, want), timeout=8), (said, _reads(fake), sent)
    _shows_what_plays(mgr, b, fake)


@pytest.mark.parametrize("word", ["play", "seek", "next"])
def test_a_tap_that_waited_while_a_seek_went_on_what_plays_yields_to_it(fake, output, word):
    """A Seek asked behind the waiting tap, before the play next began, goes
    on what plays once its turn comes: the tap held before it yields, and
    the words held after count from what played."""
    mgr, b = output
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    sought = {}
    seeker = threading.Thread(target=lambda: sought.update(ok=b.seek(60)), daemon=True)
    seeker.start()
    assert _wait(lambda: len(link.lock._waiting) == 2, timeout=3)
    fake.service["PlaylistAdd"] = 1.0
    inserting = threading.Thread(target=lambda: mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
    inserting.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == 3, timeout=3)
    vol.join(15)                                        # the volume change ends: the turns come
    assert _wait(lambda: ("Seek", {"position": "60"}) in fake.commands, timeout=10)
    n = len(fake.commands)
    assert _quick({"play": b.play, "seek": lambda: b.seek(90), "next": b.next}[word])
    for t in (tapper, seeker, inserting, vol):
        t.join(15)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    assert sought.get("ok"), sought
    if word == "next":
        assert _wait(lambda: _plays(fake, "file:///E:/Music/N/01.flac"), timeout=8), (
            said, _reads(fake), sent)
        return
    assert not _plays(fake, "file:///E:/Music/A/03.flac"), (said, _reads(fake), sent)
    assert "SelectTrack" not in [c for c, _ in sent], sent
    _shows_what_plays(mgr, b, fake)


@pytest.mark.parametrize("tap", [True, False])
def test_a_stopping_mutation_a_pause_was_held_in_leaves_the_spot_on_what_played(fake, output,
                                                                                monkeypatch, tap):
    """A new order that needs a rebuild stops HQPlayer; the person pauses
    while it runs, a tap that waited its turn yielding to the Pause: the
    spot — Now Playing — stays on what played, and the next Play resumes
    it, as with no tap at all."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    link = _link()
    if tap:
        tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
        tapper.start()
        assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    else:
        vol = _a_slow_volume(b, link, fake)
    reordering = threading.Thread(target=lambda: player_router.reorder(player_router.ReorderRequest(
        order=["track-2", "track-1", "track-3"])), daemon=True)
    reordering.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == (2 if tap else 1),
                 timeout=5)
    assert _quick(b.pause)
    for t in ([tapper] if tap else []) + [vol, reordering]:
        t.join(15)
    _settled(fake)
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped"
                 and mgr._latest_status.get("track_id") == "track-1", timeout=8), (
        {k: mgr._latest_status.get(k) for k in ("state", "track_index", "track_id", "resume")},
        _reads(fake))
    n = len(fake.commands)
    assert b.play()
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    assert _wait(lambda: _plays(fake, "file:///E:/Music/A/01.flac"), timeout=5), (_reads(fake), sent)


def _spot_of(b):
    s = b._spot
    return None if s is None else (s[0].track_id, s[1])


@pytest.mark.parametrize("after", ["none", "pause", "play"])
def test_a_tap_that_waited_while_a_seek_moved_the_spot_yields_to_it(fake, output, monkeypatch, after):
    """Paused on track 1 at 42 s; a tap waits its turn while a new order
    that needs a rebuild runs — it owes no start, it leaves a spot — and
    the person drags to 90 s: held, it moves the spot's second. The tap,
    whose turn comes after, yields to it: the spot stays what played at
    90 s, and a Pause or a Play after counts from there."""
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    with fake._lock:
        fake.position = 41.0
    assert _wait(lambda: (mgr._latest_status.get("position") or 0) >= 42, timeout=5)
    assert b.pause()
    assert _wait(lambda: mgr._latest_status.get("state") == "paused", timeout=5)
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    fake.service["PlaylistAdd"] = 1.0
    reordering = threading.Thread(target=lambda: player_router.reorder(player_router.ReorderRequest(
        order=["track-2", "track-1", "track-3"])), daemon=True)
    reordering.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == 2, timeout=5)
    assert _quick(lambda: b.seek(90))                   # held: before the tap's turn
    tapper.join(10)                                     # the tap's turn came
    if after != "none":
        assert b._inflight is not None, "the rebuild still hands over"
        assert _quick({"pause": b.pause, "play": b.play}[after])
    for t in (reordering, vol):
        t.join(20)
    _settled(fake)
    if after == "play":
        assert _wait(lambda: _plays(fake, "file:///E:/Music/A/01.flac"), timeout=8), (_reads(fake), said)
        return
    assert _wait(lambda: _spot_of(b) == ("track-1", 90), timeout=5), (_spot_of(b), _reads(fake), said)


def test_a_tap_that_waited_while_a_next_moved_the_spot_yields_to_it(fake, output):
    """Stopped at a spot on track 1; a tap waits its turn while a play next
    holds the words, and the person presses Next — held at the spot, it
    moves it on. The tap, whose turn comes after, yields: nothing plays."""
    mgr, b = output
    assert b.stop()
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped", timeout=5)
    b._set_spot(mgr.queue.item_at(1), 42)
    assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 1, timeout=5)
    link = _link()
    tapper, said, vol = _a_tap_waiting_behind_a_slow_volume(b, link, fake)
    tapper.start()
    assert _wait(lambda: len(link.lock._waiting) == 1, timeout=3)
    fake.service["PlaylistAdd"] = 1.0
    inserting = threading.Thread(target=lambda: mgr.append(
        [_item("E:/Music/N/01.flac", 31)], "next"), daemon=True)
    inserting.start()
    assert _wait(lambda: b._inflight is not None and len(link.lock._waiting) == 2, timeout=5)
    assert _quick(b.next)                               # held at the spot, before the tap's turn
    for t in (tapper, inserting, vol):
        t.join(20)
    _settled(fake)
    assert not _plays(fake, "file:///E:/Music/A/03.flac"), (_spot_of(b), _reads(fake), said)
    assert fake.state == int(PlaybackState.STOPPED), (_spot_of(b), _reads(fake), said)


def test_a_held_pause_and_play_after_the_yielded_tap_resume_what_played(fake, output):
    mgr, b = output
    threads, n = _a_tap_held_after_a_play_on_what_played(mgr, b, fake)
    assert _quick(b.pause)
    assert _quick(b.play)
    for t in threads:
        t.join(15)
    _settled(fake)
    sent = [(c, a) for c, a in fake.commands[n:] if c not in _QUESTIONS]
    assert "SelectTrack" not in [c for c, _ in sent], sent
    assert _plays(fake, "file:///E:/Music/A/01.flac"), (_reads(fake), sent)


def test_a_play_made_while_a_yielded_press_prepares_resumes_what_played(fake, output, monkeypatch):
    mgr, b = output
    played = _as_the_yielded_press_begins(b, monkeypatch, b.play)
    said, done, sent = _a_tap_whose_press_yields(b, fake, monkeypatch, b.pause)
    assert played.get("ok"), played
    assert "Stop" not in [c for c, _ in sent], sent
    assert _wait(lambda: _plays(fake, "file:///E:/Music/A/01.flac"), timeout=5), (_reads(fake), sent)


def test_a_pause_during_a_play_press_still_hands_hqplayer_the_queue(fake, output):
    """A Pause made while a play press waits to begin halts it: the press
    rebuilds all the same — HQPlayer takes the queue — and nothing starts,
    HQPlayer stopped at the track the press was to start. Only a press none
    of whose starts is live, holding no Pause or Stop, rebuilds nothing."""
    mgr, b = output
    b.lose_mirror("HQPlayer took 0 of 1 appended tracks", by="refusal")
    fake.commands.clear()
    with mgr._mutate_lock:                           # a queue edit still committing
        assert b.select(3)                           # a tap: the press, waiting to begin
        assert b.pause()
    _settled(fake)
    assert "PlaylistAdd" in [c for c, _ in fake.commands], fake.commands
    assert fake.state == int(PlaybackState.STOPPED)
    assert _wait(lambda: mgr._latest_status.get("resume") == {"index": 3, "position": 0})


def _a_stop_answered_then_silent(monkeypatch, fake, link) -> None:
    """A Stop HQPlayer answers at once and then falls silent past its wait:
    the connection passes to the link's held Status, the command lock free."""
    monkeypatch.setattr(hl, "STOP_ANSWER_S", 0.6)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    link.client.waits.update(hl._command_waits())
    real = hl.HqpLink._end_scope

    def held_up(self):
        if threading.current_thread().name == "hqp-held-status":
            time.sleep(0.2)
        return real(self)
    monkeypatch.setattr(hl.HqpLink, "_end_scope", held_up)
    fake.build("Stop", 3.0, answer="first")                    # answered at once, then silent
    with link.command():
        assert link.client.stop()
    assert _wait(lambda: [c for _, c in fake.arrivals][-2:] == ["Stop", "Status"], timeout=3)


def test_a_command_refused_at_its_first_request_keeps_its_number(fake, monkeypatch):
    """A Play takes the free command lock and is refused at its first
    request — HQPlayer is not answering — with nothing sent. It held the
    lock: its number stands, and a start owed from before is superseded by
    it, never sent over the person's newer word."""
    link = _link()
    older = link.item("start", link.accept("transport"))       # a start owed from before
    _a_stop_answered_then_silent(monkeypatch, fake, link)
    with pytest.raises(hl.NotAnswering):
        with link.command("transport"):
            link.client.play()
    assert "Play" not in [c for _, c in fake.arrivals]
    assert link.superseded(older) is not None


def test_a_pause_refused_at_its_first_request_says_it_did_not_go(fake, output, monkeypatch):
    """The same silence behind the link's held Status, and the person
    presses Pause: the route answers that it did not go, in HQPlayer's
    state's words — never an ok over a Pause that was not sent."""
    from fastapi import HTTPException
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    link = b._link
    _a_stop_answered_then_silent(monkeypatch, fake, link)
    with pytest.raises(HTTPException) as e:
        player_router.pause()
    assert e.value.status_code == 409, e.value.detail
    assert e.value.detail == hl.NOT_ANSWERING, e.value.detail
    assert "Pause" not in [c for _, c in fake.arrivals]


# -- The assistant's filter and modulator tools (hqp_assistant) ----------------------
# Six tools, one route (GET /api/hqplayer/assistant/{tool}): the in-process
# handlers call its function, the MCP server reads it over HTTP — here its
# _backend_get answers with the same function. The atlas the route reads is
# the shipped file alone, of it what the site published.

_DATED = '"releases": {"9.4.1/pcm": "2001-05-06", "9.4.1/sdm": "2001-05-06"}'
_ASSISTANT_CALLS = (
    ("hqplayer_filter_facts", {"name": "demo-sinc-a"}),
    ("hqplayer_filter_facts", {"name": "Demo-Sinc-B"}),
    ("hqplayer_filter_facts", {"name": "sinc"}),
    ("hqplayer_compare", {"name_a": "demo-sinc-a", "name_b": "demo-sinc-b"}),
    ("hqplayer_differs_only_in", {"name": "demo-gauss-x", "axis": "length"}),
    ("hqplayer_ab_pair", {"axis": "length", "near": "demo-sinc-a"}),
    ("hqplayer_host_fit", {"name": "demo-sinc-a"}),
    ("hqplayer_atlas_link", {"name": "demo-sinc-a"}),
)


def _assistant(monkeypatch, fake, tmp_path, *, shipped=_DATED, overlay=True):
    """The HQPlayer screen's fake HQPlayer (_atlas_screen) for the six: the
    synthetic atlas as the node's own copy (`overlay`: True, or a document
    of its own), and at the shipped path with `shipped` for its releases
    (None: no file there); the six's MCP module, its backend reads answered
    by the route's function."""
    import importlib.util
    hqp_router = _atlas_screen(monkeypatch, fake, tmp_path, atlas=bool(overlay),
                               doc=overlay if isinstance(overlay, dict) else None)
    _picker(monkeypatch, fake)
    if shipped is not None:
        text = _ATLAS.read_text(encoding="utf-8").replace(
            '"releases": {"9.4.1/pcm": null, "9.4.1/sdm": null}', shipped)
        (tmp_path / "shipped.json").write_text(text, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("assistant_server_six", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    prefix = "/api/hqplayer/assistant/"

    def backend_get(path, params=None):
        assert path.startswith(prefix), path
        return hqp_router.assistant(path[len(prefix):], **(params or {}))
    monkeypatch.setattr(server, "_backend_get", backend_get)
    return hqp_router, server


def _mcp_says(server, name, args):
    import asyncio
    content, _ = asyncio.run(server.mcp.call_tool(name, args))
    return content[0].text


def _both_say(server, name, args):
    from tools.executor import execute_tool
    return execute_tool(name, args), _mcp_says(server, name, args)


def test_the_six_register_from_one_table_on_both_surfaces(fake, monkeypatch, tmp_path):
    import asyncio
    import hqp_assistant
    from tools import REGISTRY, ensure_definitions
    _, server = _assistant(monkeypatch, fake, tmp_path)
    ensure_definitions()
    listed = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for tool in hqp_assistant.TOOLS:
        reg = REGISTRY.get(tool.name)
        assert (reg.description, [(p.name, p.type, p.description, p.required, p.default) for p in reg.parameters]) \
            == (tool.description, [(p.name, "string", p.description, p.required, None if p.required else "")
                                   for p in tool.params])
        schema = listed[tool.name].inputSchema
        assert listed[tool.name].description == tool.description
        assert {k: v["description"] for k, v in schema["properties"].items()} == \
            {p.name: p.description for p in tool.params}
        assert schema.get("required", []) == [p.name for p in tool.params if p.required]


def test_both_surfaces_say_the_same_from_the_published_file(fake, monkeypatch, tmp_path):
    _, server = _assistant(monkeypatch, fake, tmp_path)
    for name, args in _ASSISTANT_CALLS:
        here, there = _both_say(server, name, args)
        assert here == there, (name, args)
        assert not here.startswith("Error"), here
    facts, _ = _both_say(server, "hqplayer_filter_facts", {"name": "demo-sinc-a"})
    assert facts.startswith("demo-sinc-a — a filter HQPlayer lists in PCM mode.\nMeasured on HQPlayer engine 9.4.1\n")
    assert "    −3 dB, kHz: 17.532" in facts
    assert facts.endswith("Measured properties: https://sautium.net/hqplayer/filters/demo-sinc-a/")


@pytest.mark.parametrize("shipped", [None, '"releases": {"9.4.1/pcm": null, "9.4.1/sdm": null}'])
def test_the_nodes_own_copy_and_an_undated_file_give_the_assistant_nothing(fake, monkeypatch, tmp_path, caplog,
                                                                          shipped):
    # The node's own copy holds the whole synthetic atlas, dated, a canary
    # where filter_facts would print it: the route never opens it, so nothing
    # of it reaches a tool, a log line or the support bundle's playback scope
    import logging
    caplog.set_level(logging.DEBUG)
    canary = "CANARY-c4-own-copy-7f3a"
    own = json.loads(_ATLAS.read_text(encoding="utf-8"))
    own["releases"] = {"9.4.1/pcm": "2001-05-06", "9.4.1/sdm": "2001-05-06"}
    own["engines"]["9.4.1"]["filters"]["demo-sinc-a"]["log_name"] = canary
    _, server = _assistant(monkeypatch, fake, tmp_path, shipped=shipped, overlay=own)
    said = [text for name, args in _ASSISTANT_CALLS for text in _both_say(server, name, args)]
    assert "Sautium has published no measurement of it." in said[0]
    every = "\n".join(said) + caplog.text + json.dumps(
        diag.bundle_view(diag.log_source(None, {}), {}), ensure_ascii=False)
    for token in (canary, "17.532", "12.346", "24.69", "Same output", "fictional", "Fictional", "sautium.net",
                  "Measured on HQPlayer engine", "the node's own atlas copy"):
        assert token not in every, token


def test_the_six_refuse_while_another_output_is_chosen_or_the_output_is_lent(fake, monkeypatch, tmp_path):
    from routers import settings as settings_router
    hqp_router, server = _assistant(monkeypatch, fake, tmp_path)
    monkeypatch.setattr(settings_router, "_read", lambda key: "dlna" if key == "output.type" else None)
    for name, args in _ASSISTANT_CALLS:
        here, there = _both_say(server, name, args)
        assert here == there and here.startswith("HQPlayer is not the active audio output (currently: dlna): ")
    monkeypatch.setattr(settings_router, "_read", lambda key: "hqplayer" if key == "output.type" else None)

    from playback.hqp_benchmark import LABEL
    held = ("The HQPlayer benchmark is running: HQPlayer's filters and modulators can be read again when it "
            "finishes.")

    class Lent:
        held = {"label": LABEL}
    monkeypatch.setattr(hqp_router, "manager", Lent())
    here, there = _both_say(server, "hqplayer_compare", {"name_a": "demo-sinc-a", "name_b": "demo-sinc-b"})
    assert here == there == held
    # Lent while it reads: the link says it is lent, the hold's words answer
    from contextlib import contextmanager
    later = types.SimpleNamespace(held=None)
    monkeypatch.setattr(hqp_router, "manager", later)

    class LentNow:
        @contextmanager
        def asking(self):
            later.held = {"label": LABEL}
            raise hl.Dropped("HQPlayer is lent to the benchmark")
            yield
    monkeypatch.setattr(hl, "selected", LentNow)
    assert hqp_router.assistant("compare", name_a="demo-sinc-a", name_b="demo-sinc-b")["text"] == held


def test_the_six_say_the_links_line_while_hqplayer_builds_and_when_it_is_gone(fake, monkeypatch, tmp_path):
    from contextlib import contextmanager
    hqp_router, server = _assistant(monkeypatch, fake, tmp_path)
    real = hl.selected

    class Builds:
        @contextmanager
        def asking(self):
            raise hl.Building(real(), {})
            yield
    monkeypatch.setattr(hl, "selected", Builds)
    here, there = _both_say(server, "hqplayer_atlas_link", {"name": "demo-sinc-a"})
    assert here == there == hl.BUILDING
    monkeypatch.setattr(hl, "selected", real)
    fake.close()
    # The first question after the close fails to connect and opens the
    # link's breaker: both surfaces then meet the same link
    assert hqp_router.assistant("atlas_link", name="demo-sinc-a")["text"].startswith("HQPlayer is not answering (")
    here, there = _both_say(server, "hqplayer_atlas_link", {"name": "demo-sinc-a"})
    assert here == there and here.startswith("HQPlayer is not answering ("), here


@pytest.mark.parametrize("how", ["silence", "unfinished"])
def test_the_six_read_on_through_a_silence_and_a_build_hqplayer_did_not_finish(fake, monkeypatch, tmp_path, how):
    # A reading is no command: refused only while HQPlayer builds, never
    # behind a Stop's silence or a build past its limit, which an answer
    # ends (the screen's card refuses there: link.refuse())
    _, server = _assistant(monkeypatch, fake, tmp_path)
    before = _both_say(server, "hqplayer_filter_facts", {"name": "demo-sinc-a"})
    link = hl.selected()
    if how == "silence":
        link.silent_since = time.monotonic()
    else:
        link.build.state = {"since": time.monotonic(), "command": "SetFilter", "silent": True,
                            "unfinished": True}
    assert _both_say(server, "hqplayer_filter_facts", {"name": "demo-sinc-a"}) == before
    assert before[0].startswith("demo-sinc-a — a filter HQPlayer lists in PCM mode.\nMeasured on HQPlayer engine")


def test_filter_facts_adds_the_rate_checks_lines_through_the_route(fake, output, monkeypatch, tmp_path):
    from hqp_rate_check import Sources
    mgr, b = output
    _assistant(monkeypatch, fake, tmp_path)
    hqp_router = _rate_screen(monkeypatch, fake, tmp_path, mgr, Sources({44100: 2, 48000: 1}, first=44100))
    said = hqp_router.assistant("filter_facts", name="demo-sinc-b")["text"].split("\n")
    # HQPlayer plays a track whose rate its Status does not say: both slots, as hqplayer_set_filter sets them
    at = said.index("With demo-sinc-b in both slots, 1x and Nx (the track's rate is known only once HQPlayer plays "
                    "it), at this output rate and queue:")
    assert said[at + 1] == ("  HQPlayer describes demo-sinc-b as 2^x up: 705.6 kHz is no power-of-two multiple of "
                            "48 kHz, so HQPlayer will stop on the 48 kHz tracks in the queue.")


def test_filter_facts_checks_the_filter_where_hqplayer_set_filter_sets_it(fake, output, monkeypatch, tmp_path):
    """Told no slot, hqplayer_set_filter sets the slot in use; filter_facts'
    rate check sets the name there too and says which in set_filter's own
    words — one answer from both surfaces (HQP-SLOTS-1, O1) —, an HQPlayer
    that reports no slots (5) named none, as set_filter's answer names none.
    The source heard is read once a call: the slot and compare's marks are of
    one source."""
    import assistant_queries as aq
    from hqp_rate_check import Sources
    mgr, b = output
    _, server = _assistant(monkeypatch, fake, tmp_path)
    hqp_router = _rate_screen(monkeypatch, fake, tmp_path, mgr, Sources({44100: 2, 48000: 1}, first=44100))
    fake.sources["A/01.flac"] = (48000, False)          # a 48 kHz track plays: the 1x slot is in use
    here, there = _both_say(server, "hqplayer_filter_facts", {"name": "demo-sinc-b"})
    assert here == there
    said = here.split("\n")
    at = said.index("With demo-sinc-b in the 1x slot (44.1 and 48 kHz sources; the one this track uses), at "
                    "this output rate and queue:")
    assert said[at + 1] == ("  HQPlayer describes demo-sinc-b as 2^x up: 705.6 kHz is no power-of-two multiple of "
                            "48 kHz, so HQPlayer will stop on the 48 kHz tracks in the queue.")
    heard = []
    real = hqp_router._source_heard
    monkeypatch.setattr(hqp_router, "_source_heard", lambda status: heard.append(status) or real(status))
    for tool, args in (("filter_facts", {"name": "demo-sinc-b"}), ("compare", {"name_a": "demo-sinc-a",
                                                                               "name_b": "demo-sinc-b"})):
        heard.clear()
        hqp_router.assistant(tool, **args)
        assert len(heard) == 1, tool
    out = hqp_router.set_filter(hqp_router.FilterRequest(name="demo-sinc-b"))
    assert (out["slot"], out["by"]) == ("1x", "playing")
    assert said[at].startswith(f"With demo-sinc-b in {aq.HQP_SLOTS[out['slot']][:-1]}; {aq.HQP_SLOT_BY[out['by']]}), ")
    # HQPlayer 5: no slots in its State
    fake.replies["State"] = _RATE_PCM[0].replace(' filter1x="5" filterNx="5"', "")
    here, there = _both_say(server, "hqplayer_filter_facts", {"name": "demo-sinc-b"})
    assert here == there
    said = here.split("\n")
    at = said.index("With demo-sinc-b as the filter, at this output rate and queue:")
    assert said[at + 1] == ("  HQPlayer describes demo-sinc-b as 2^x up: 705.6 kHz is no power-of-two multiple of "
                            "48 kHz, so HQPlayer will stop on the 48 kHz tracks in the queue.")
    here, there = _both_say(server, "hqplayer_compare", {"name_a": "demo-sinc-a", "name_b": "demo-sinc-b"})
    assert here == there and [line for line in here.split("\n") if line.endswith("at this output rate and queue:")] \
        == ["With demo-sinc-a as the filter, at this output rate and queue:",
            "With demo-sinc-b as the filter, at this output rate and queue:"]
    out = hqp_router.set_filter(hqp_router.FilterRequest(name="demo-sinc-a"))
    assert (out["slot"], out["by"]) == ("both", "unreported")
    assert "slot" not in aq.hqp_filter_text(out, "demo-sinc-a", "")


def test_compare_and_host_fit_read_this_hosts_own_speeds(fake, monkeypatch, tmp_path):
    import hqp_library
    from playback import hqp_load
    hqp_router, server = _assistant(monkeypatch, fake, tmp_path)
    fake.replies["GetRates"] = _RATE_PCM[1]
    # The endpoint's row keeps the engine its last sync saw; the speeds are
    # read under the one HQPlayer reports now
    monkeypatch.setattr(hqp_library, "endpoint_by_address",
                        lambda host, port: {"id": 7, "name": "fake", "hqp_engine": "9.3.0", "cuda": "off"})
    asked = {}

    def names(ctx):
        asked["names"] = ctx
        return {"filters": ["demo-sinc-a"], "shapers": ["none"], "rates": [705600, 11289600]}

    def fit(ctx, **kw):
        asked["fit"] = kw
        return {"thresholds": {"ok": 1.25, "no": 1.0, "dropout_speed": None}, "total": 1,
                "rows": [{"filter": "demo-sinc-a", "shaper": "none", "rate_out": 705600, "src_rate": 44100,
                          "src_channels": 2, "n": 2, "speed": 3.21, "class": "ok", "bench_settled": True,
                          "init_s": None, "dropout": False}]}
    monkeypatch.setattr(hqp_load, "names", names)
    monkeypatch.setattr(hqp_load, "fit", fit)
    here, there = _both_say(server, "hqplayer_host_fit", {"name": "DEMO-SINC-A", "rate": "705.6 kHz"})
    assert here == there == "\n".join([
        "On this HQPlayer — engine 9.4.1, CUDA off, PCM:",
        "  From a 44.1 kHz source:",
        "    705.6 kHz · none: runs at 3.21× (2 samples) — keeps up here (from 1.25×)",
        "These speeds are this HQPlayer's own, measured while it played and by its Benchmark."])
    assert asked["names"]["engine"] == "9.4.1" and asked["names"]["mode"] == "PCM"
    assert asked["fit"] == {"filter": "demo-sinc-a", "rate_out": 705600}
    # Another mode than HQPlayer's: its rate is one this host holds records at
    # there, never one of HQPlayer's list for the mode it is in
    here, there = _both_say(server, "hqplayer_host_fit", {"name": "demo-sinc-a", "rate": "DSD256", "mode": "sdm"})
    assert here == there and asked["names"]["mode"] == "SDM (DSD)" and asked["fit"]["rate_out"] == 11289600
    here, there = _both_say(server, "hqplayer_host_fit", {"name": "demo-sinc-a", "rate": "768 kHz"})
    assert here == there == ("This HQPlayer holds no record at “768 kHz” in PCM mode. The rates it holds records "
                             "at there: 705.6 kHz, DSD256.")
    here, there = _both_say(server, "hqplayer_host_fit", {"name": "demo-sinc-x"})
    assert here == there == ("This HQPlayer holds no record of “demo-sinc-x” in PCM mode: the Benchmark on the "
                             "HQPlayer screen measures what HQPlayer lists.")
    def headroom(ctx, **kw):
        asked["headroom"] = ctx
        return {"filters": {"demo-sinc-a": {"class": "tight", "speed": 1.1, "n": 1, "settled": False}},
                "shapers": {}, "rates": {}, "thresholds": {"ok": 1.25, "no": 1.0, "dropout_speed": None},
                "source": {"rate": 44100, "channels": 2}}
    monkeypatch.setattr(hqp_load, "headroom", headroom)
    monkeypatch.setattr(hqp_load, "file_source", lambda opener: (44100, 2))

    class Queued:
        held = active = None
        latest_status = {"track_index": 1}

        class queue:
            @staticmethod
            def item_at(i):
                return types.SimpleNamespace(opener=lambda: {"kind": "file", "path": "E:/Music/A/01.flac"})
    monkeypatch.setattr(hqp_router, "manager", Queued())
    text = hqp_router.assistant("compare", name_a="demo-sinc-a", name_b="demo-gauss-x")["text"].split("\n")
    at = next(i for i, line in enumerate(text) if line.startswith("On this HQPlayer, at "))
    assert text[at].endswith("with none, for a 44.1 kHz source:")
    assert text[at + 1:at + 3] == [
        "  demo-sinc-a runs at 1.10× (1 sample), the readings did not settle within 15 s — tight here "
        "(from 1× to 1.25×)",
        "  demo-gauss-x: not measured on this HQPlayer — the Benchmark on the HQPlayer screen measures it."]
    assert asked["headroom"]["engine"] == "9.4.1"
    # HQPlayer reporting no engine: the endpoint's last one
    fake.replies["GetInfo"] = '<GetInfo name="fake" product="Signalyst HQPlayer Fake" version="9" platform="Linux"/>'
    hqp_router.assistant("compare", name_a="demo-sinc-a", name_b="demo-gauss-x")
    assert asked["headroom"]["engine"] == "9.3.0"
    hqp_router.assistant("host_fit", name="demo-sinc-a")
    assert asked["names"]["engine"] == "9.3.0"


def test_hqplayer_taking_the_output_resumes_at_the_second_the_one_before_was_at(fake, listens):
    """An output switch to an HQPlayer it finds stopped hands it the second
    the output before it was at: its resume spot — Now Playing's "Stopped at
    … — Play resumes here" — and the play press selects the slot and seeks
    there, by the link's own way in. One it finds playing keeps its place."""
    mgr = _album(3)
    b = _attach(mgr)
    try:
        b.resume_at(2, 95.0)
        assert b._spot == (mgr.queue.item_at(2), 95)
        fake.commands.clear()
        assert b.play()
        assert _wait(lambda: ("Seek", {"position": "95"}) in fake.commands, timeout=8), fake.commands
        assert fake.state == int(PlaybackState.PLAYING) and fake.track == 2
    finally:
        b.shutdown()


def test_a_switch_away_from_a_playing_hqplayer_plays_on_at_its_second(fake, output, monkeypatch):
    """HQPlayer playing slot 1 at 0:42, the output switched to the browser:
    HQPlayer stops, and the play press that carries playing over waits for
    the tab that claims the output, at that second."""
    from routers import settings as settings_router
    import routers.player as player_router
    mgr, b = output
    saved = {"output.type": "hqplayer", "hqplayer.host": "127.0.0.1", "hqplayer.port": fake.port}
    monkeypatch.setattr(settings_router, "_read", lambda key: saved.get(key))
    monkeypatch.setattr(settings_router, "_write", lambda key, value: saved.__setitem__(key, value))
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(player_router, "manager", mgr)
    at = mgr._latest_status["position"]
    settings_router.put_output_prefs(settings_router.OutputPrefs(type="browser"))
    browser = mgr.active
    assert browser.id == "browser" and browser._pending_play_index == 1 and browser._position >= at
    assert _wait(lambda: fake.state == int(PlaybackState.STOPPED), timeout=8)


@pytest.mark.parametrize("legacy", [False, True])
def test_an_hqplayer_that_is_off_is_said_offline_at_every_press(fake, output, monkeypatch, legacy):
    """The play gate asks the output it believes gone too: HQPlayer closed,
    every Play says it is offline, and none attaches it again in between.
    Not asked once believed gone, the second press attached HQPlayer again
    and answered "Cannot connect", the third "offline" again — and with the
    output known by its endpoint alone (no output.type), every press after
    the first passed the gate and failed late (DLNA-N2's review, round 1)."""
    from fastapi import HTTPException
    from routers import settings as settings_router
    mgr, b = output
    player_router = _routes_on(monkeypatch, mgr)
    if legacy:
        monkeypatch.setattr(settings_router, "_read", lambda key: None)
    else:
        _picker(monkeypatch, fake)
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    fake.close()
    try:
        for _press in range(3):
            with pytest.raises(HTTPException) as e:
                player_router.play()
            assert e.value.status_code == 503 and "offline" in str(e.value.detail), e.value.detail
            assert mgr.active is b
    finally:
        if mgr.active is not None and mgr.active is not b:
            mgr.active.shutdown()


def test_a_play_while_hqplayer_is_off_makes_its_queue_and_his_play_plays_it(fake, play_route, monkeypatch):
    """B-485: HQPlayer closed at a tap — the track is his queue all the
    same: the queue before archived, nothing handed to HQPlayer, nothing
    attached, the deck at its start waiting for HQPlayer by name. A Play
    while it is still off is refused in today's words and the queue waits
    on; HQPlayer back starts nothing by itself; his Play asks it first,
    attaches it, hands it the queue and plays it."""
    from fastapi import HTTPException
    mgr, b, play, rotations = play_route
    player_router = _routes_on(monkeypatch, mgr)
    _picker(monkeypatch, fake)
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    fake.close()
    with pytest.raises(HTTPException) as e:
        play()
    assert e.value.status_code == 503
    detail = e.value.detail
    assert (detail["reason"], detail["queued"]) == ("output_down", True), detail
    assert "is offline" in detail["message"]
    assert rotations == [["track-1", "track-2", "track-3"]]
    assert [it.track_id for it in mgr.queue.snapshot()] == ["track-9"]
    assert mgr.active is None and b._gone
    st = mgr.latest_status
    assert (st["state"], st["track_id"], st["resume"]) == ("stopped", "track-9", {"index": 1, "position": 0.0})
    waiting = dict(st["waiting"])
    since = waiting.pop("since")
    assert since and waiting == {"output": "HQPlayer · fake", "kind": "hqplayer"}
    with pytest.raises(HTTPException) as again:
        player_router.play()
    assert again.value.status_code == 503 and "is offline" in again.value.detail, again.value.detail
    assert mgr.active is None and mgr.latest_status["waiting"]["since"] == since
    fake.come_back()
    fake.world.rest()
    assert mgr.active is None and fake.playlist == [] and fake.state == int(PlaybackState.STOPPED)
    assert mgr.latest_status["waiting"]["since"] == since
    try:
        assert player_router.play()["ok"]
        assert mgr.active is not None and mgr.active is not b
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                     and fake.playlist == ["file:///E:/Music/B/09.flac"])
        assert _wait(lambda: "waiting" not in mgr.latest_status)
    finally:
        if mgr.active is not None and mgr.active is not b:
            mgr.active.shutdown()


def test_a_queue_waiting_for_hqplayer_keeps_it_the_output_its_jobs_attach(fake, play_route, monkeypatch):
    """B-485: a queue waiting for HQPlayer leaves nothing attached, yet
    HQPlayer is the output picked — what it holds counts as here
    (active_hqp_endpoint), and the benchmark or a comparison started
    meanwhile attaches it through the play gate: refused in the gate's words
    while it is off; once it answers, attached, the queue handed over and
    nothing played."""
    from fastapi import HTTPException
    from playback import hqp_ab, hqp_benchmark
    from playback.manager import active_hqp_endpoint
    mgr, b, play, rotations = play_route
    _picker(monkeypatch, fake)
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    fake.close()
    with pytest.raises(HTTPException):
        play()
    assert mgr.active is None and active_hqp_endpoint() == 7
    with pytest.raises(hqp_benchmark.BenchmarkRefused, match="is offline"):
        hqp_benchmark.start()
    with pytest.raises(hqp_ab.Refused, match="is offline"):
        hqp_ab.open_sitting("pair")
    assert mgr.active is None and mgr.latest_status["waiting"]
    fake.come_back()
    fake.world.rest()
    try:
        mgr.attach_hqplayer()
        attached = mgr.active
        assert attached is not None and attached is not b and active_hqp_endpoint() == 7
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/B/09.flac"]
                     and "waiting" not in mgr.latest_status)
        assert fake.state == int(PlaybackState.STOPPED)
        mgr.attach_hqplayer()
        assert mgr.active is attached
    finally:
        if mgr.active is not None and mgr.active is not b:
            mgr.active.shutdown()


# ── the one switch the node's background work waits on (LISTEN-YIELD-1) ─────

def test_hqplayer_here_playing_is_the_listening_switch_and_its_pause_and_stop_clear_it(output, fake):
    """HQPlayer at an address of this machine (the fake at 127.0.0.1): its
    play sets the switch every background pass of the node waits on, its
    pause and its stop clear it — said by the status, never sampled."""
    from desktop.p2p import load_meter
    mgr, b = output
    assert load_meter.listening.active
    with fake._lock:
        fake.state = int(PlaybackState.PAUSED)
    assert _wait(lambda: not load_meter.listening.active)
    with fake._lock:
        fake.state = int(PlaybackState.PLAYING)
    assert _wait(lambda: load_meter.listening.active)
    with fake._lock:
        fake.state, fake.position = int(PlaybackState.STOPPED), 0.0
    assert _wait(lambda: not load_meter.listening.active)


def test_the_analysis_run_and_a_streams_analysis_wait_for_hqplayer_here_and_go_at_its_stop(
        output, fake, monkeypatch, tmp_path):
    """MODELS-RUN-1 through the real status funnel: HQPlayer here plays, so a
    person's analysis run waits at its seam holding no model, and a stream
    that landed waits in the spool holding none either; at HQPlayer's stop
    both go, each holding its models again."""
    pytest.importorskip("torch")
    import shutil
    import embeddings
    import model_cache
    import notary
    import provenance
    import text_embeddings
    import lyrics_embeddings
    import enrichment_embeddings
    import track_enrichment
    import uuid
    from canon import migrations
    from desktop.p2p import load_meter
    from streaming import enrichment
    mgr, b = output
    assert load_meter.listening.active
    for name, value in (("_holds", {m: [] for m in model_cache.MODELS}), ("_owed", set()),
                        ("_kept", False)):
        monkeypatch.setattr(model_cache, name, value)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(migrations, "normalize_artists", lambda db, pass1: {})
    monkeypatch.setattr(notary, "wake", lambda *a, **kw: None)
    monkeypatch.setattr(embeddings, "newest_file_id", lambda db: 0)
    batches, analysed, lines = [], [], []

    def sonic_pass(cancel_flag=None, **kw):
        if not cancel_flag():
            batches.append(tuple(model_cache.holders("clap")))
        return {"success": 1}
    monkeypatch.setattr(embeddings, "AudioEmbeddingGenerator",
                        lambda: types.SimpleNamespace(sonic_pass=sonic_pass))
    for module, name in ((text_embeddings, "generate_text_embeddings"),
                         (lyrics_embeddings, "generate_lyrics_embeddings"),
                         (enrichment_embeddings, "generate_all_enrichment_embeddings")):
        monkeypatch.setattr(module, name, lambda **kw: {})
    monkeypatch.setattr(provenance, "fingerprinter",
                        lambda: provenance.Fingerprinter("ok", "/usr/bin/fpcalc"))
    enricher = enrichment.PreviewEnricher(tmp_path)
    enricher._enrich = lambda *a: analysed.append(tuple(model_cache.holders("clap"))) or True

    def until(cond):
        deadline = time.monotonic() + 10
        while not cond():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.005)
    run = threading.Thread(target=track_enrichment.run_parallel_enrichment, daemon=True, kwargs=dict(
        skip_lyrics=True, skip_instruments=True, progress_cb=lines.append))
    try:
        run.start()
        track = str(uuid.uuid4())
        enricher.submit(track, b"the stream", (60.0,), False, "youtube")
        until(lambda: lines and lines[-1] == load_meter.LISTENING_WAIT)
        until(lambda: len(list(tmp_path.iterdir())) == 2)
        assert batches == [] and analysed == [] and model_cache.holders("clap") == []
        with fake._lock:
            fake.state, fake.position = int(PlaybackState.STOPPED), 0.0
        until(lambda: not load_meter.listening.active)
        run.join(10)
        until(lambda: analysed and not list(tmp_path.iterdir()))
        # the same edge woke both: each holds its own models again, whichever went first
        assert len(batches) == 1 and "the analysis run's audio half" in batches[0]
        assert "a stream's analysis" in analysed[0]
    finally:
        enricher.stop()


def test_an_hqplayer_on_another_machine_playing_takes_nothing_from_this_one(fake, listens, monkeypatch):
    """An Embedded box on the LAN (an address not this machine's) plays on
    its own CPU: its play holds nothing of the node's."""
    from desktop.p2p import load_meter
    from playback import manager as manager_mod
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)   # HQPlayer elsewhere: streams
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 41.0
        assert _wait(lambda: mgr._latest_status.get("state") == "playing")
        assert not load_meter.listening.active
    finally:
        b.shutdown()
