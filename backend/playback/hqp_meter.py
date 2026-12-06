"""
HQPlayer's meter stream — the peaks behind the peak meter on the HQPlayer
screen (a gain-staging tool, opened from the Volume row).

The wire, from Signalyst's control SDK (`clMeterInterface`, hqp-control 6.0.1)
and live captures on Desktop 6.2.3 (2026-10-07). The client connects to the
control port + 1 (HQPlayer's default; its HQPLAYER_METERPORT can move it)
and sends nothing; HQPlayer streams frames:

    header   <IIIiffff  version (1), channels, xformLength, xformBits,
                        bandwidth, xformTime, xformGain, reserved
    per channel, in channel order:
             <ffff      peakMax, peak, rms, rmsMax — dB
             xformLength float32, twice — Re and Im of the block's spectrum

Frames are cut at the SOURCE rate, a hop of 1024 samples (43 a second at
44.1 kHz), and sent in bursts every 160 ms, ~20 ms after HQPlayer's reported
position passes them. While HQPlayer is paused they carry silence; while it
is stopped none come, so a quiet socket is not a dead one — TCP keepalive
finds a peer that vanished.

HQPlayer's own levels are taken AFTER its limiter: with an over its peak
reads 0.00 dB however far the music goes past (2026-10-07), so they cannot
say by how much. The spectra can: each is the 2048-point FFT of a periodic-
Hann-windowed block of the source itself — before adaptive gain, volume and
the limiter — scaled 2/N with Im negated, blocks a hop apart. An inverse FFT
and an overlap-add give the source back (to float32 precision against the
FLAC), so the meter rebuilds it, takes its true peak (4× oversampled) and
adds the gain HQPlayer applies ahead of the limiter — the volume and the
track's adaptive gain, from the status poller (`set_gain`; none while it
names no track, and then no reading). A reading covers READING_S of the
source rebuilt. Where nothing is limited this agrees with HQPlayer's own
peak burst for burst (MAD 0.013 dB); above 0 dBTP it is the over HQPlayer's
limiter takes away. A gain stage not in that sum (convolution, an EQ) is
not in the reading.

The stream costs HQPlayer an FFT per frame and the link ~0.7 MB/s per
44.1 kHz of source rate, so the socket exists only while an HQPlayer
backend is attached and someone wants it: a page with the meter open, or
a play attempt's start window (watch — hqp_diagnostics.started reads the
start off the frames, playback.hqp_backend holds the window from the
intent, or HQPlayer's own advance, to the attempt's close). A page states its interest through PUT /api/hqplayer/meter for
the /api/events connection it holds; the interest dies with that
connection, and a reconnect of the same page takes the registration over
(the browser renderer's rule). One thread owns the socket and does every
connect, read and close; everyone else changes state under the lock and
wakes it. It connects on edges only — an attach, a page's interest, a
start window, HQPlayer coming back to the status poller, one retry when a
stream that delivered frames drops — never on a timer: a port that refuses
while the control port answers is reported and left alone, and a start
window does not ask it again until the next attach or return.

For the start windows the thread keeps what the stream showed (seen): its
sessions — when each opened, gave its first frame and closed — and the
runs of sound in them: frames whose spectra are not all zero, no further
apart than RUN_GAP_S. All-zero frames are silence: HQPlayer sends them
while it pauses, through the tail it plays out after an entry's end — a
while after Status says stopped — and for a source's digital silence. The
source is rebuilt only while a page wants readings.

A run's `start` is the arrival of the read that held its first sounding
frame — up to a 160 ms burst late; its `onset` is that frame's own time,
the read's arrival less the hops of the frames after it in the read (the
lab run of AB-1, 2026-11-17: the frame's time is the start's clock to a σ
of 12–23 ms in PCM). A comparison by ear (playback.hqp_ab) taps the stream
itself (tap): every read's arrival, hop and each of its frames' largest
bin, told on the meter's thread while the tap lasts — the tap holds the socket open
as a start window does.
"""

import asyncio
import logging
import selectors
import socket
import struct
import threading
import time
from collections import deque
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
from scipy.signal import resample_poly

from hqplayer_client import Interrupted, Waker, connect_address, open_connection, wait_on

logger = logging.getLogger(__name__)

_HEAD = struct.Struct("<IIIiffff")
_LEVELS = struct.Struct("<ffff")
VERSION = 1
# Bounds of a header worth waiting for: a foreign or corrupt one must not
# make the read buffer grow without end. 32 channels × 16 385 bins is a
# 4.2 MB frame; HQPlayer sends 1025 bins.
MAX_CHANNELS = 32
MAX_BINS = 16385
# Below this a rebuilt peak is silence: no needle reads it.
SILENT_DB = -120.0

CONNECT_TIMEOUT_S = 3.0
# A reading per this much of the source rebuilt — HQPlayer's own burst, and
# 6.25 readings a second whatever TCP does to the bursts on the way.
READING_S = 0.16
# Readings a page's stream may leave untaken — ~5 s while its generator does
# not run (a blocked loop, a send the OS has stopped taking) — before the
# page loses its interest; it is told, and asks again if it still wants.
PAGE_BACKLOG = 32
# Sound further apart than this begins a run of its own: HQPlayer sends a
# burst every 160 ms while it plays, silence (all-zero frames) through a
# pause and an entry's tail, and nothing while it builds or is stopped
RUN_GAP_S = 0.5
# What the stream showed is kept this far back: a start window reads its own
SESSIONS_KEPT = 8
RUNS_KEPT = 32


class MeterProtocolError(ValueError):
    """What arrived on the meter port is not HQPlayer's meter stream."""


def parse_frames(view: memoryview) -> Tuple[List[Tuple[float, np.ndarray]], int, int]:
    """The complete frames at the start of `view`: each one's source rate
    and spectra (a complex (channels, bins) array); the bytes they took; and
    the size of the incomplete frame that follows (0 when no header has
    arrived yet). A header is checked before its body is waited for: the
    version, sane bounds, and a hop (xformTime at the source rate) of half
    the FFT — the layout the rebuild relies on."""
    frames = []
    pos = 0
    end = len(view)
    while end - pos >= _HEAD.size:
        version, channels, bins, _bits, bandwidth, xform_time, *_ = _HEAD.unpack_from(view, pos)
        if version != VERSION or not 0 < channels <= MAX_CHANNELS or not 1 < bins <= MAX_BINS:
            raise MeterProtocolError(
                f"not an HQPlayer meter frame (version {version}, {channels} channels, {bins} bins)")
        if abs(xform_time * 2 * bandwidth - (bins - 1)) > 0.5:
            raise MeterProtocolError(
                f"an unknown meter layout: a hop of {xform_time * 2 * bandwidth:.1f} samples "
                f"for a {2 * (bins - 1)}-point FFT")
        stride = _LEVELS.size + 8 * bins
        size = _HEAD.size + channels * stride
        if end - pos < size:
            return frames, pos, size
        spectra = np.empty((channels, bins), dtype=np.complex128)
        at = pos + _HEAD.size + _LEVELS.size
        for c in range(channels):
            re = np.frombuffer(view, "<f4", bins, at)
            im = np.frombuffer(view, "<f4", bins, at + 4 * bins)
            spectra[c].real = re
            spectra[c].imag = -im
            at += stride
        frames.append((2.0 * bandwidth, spectra))
        pos += size
    return frames, pos, 0


class SourceRebuild:
    """The source, rebuilt from the frames' spectra one frame at a time, and
    its true peak. The window halves sum to one at a hop of N/2 (periodic
    Hann), so a frame completes the hop before it."""

    # Samples of context either side of the 4× interpolation: the samples
    # nearest a gap wait for the next frames rather than read against zeros.
    CONTEXT = 64

    def __init__(self, channels: int, bins: int) -> None:
        self.shape = (channels, bins)
        self.n = 2 * (bins - 1)
        self.hop = self.n // 2
        self._tail = np.zeros((channels, self.hop))
        self._left = np.zeros((channels, self.CONTEXT))
        self._pending: List[np.ndarray] = []

    def add(self, spectra: np.ndarray) -> None:
        block = np.fft.irfft(spectra * (self.n / 2), n=self.n, axis=1)
        self._pending.append(self._tail + block[:, :self.hop])
        self._tail = block[:, self.hop:]

    @property
    def pending(self) -> int:
        """Samples rebuilt and not yet in a peak."""
        return sum(b.shape[1] for b in self._pending)

    def peaks(self) -> Optional[np.ndarray]:
        """The true peak (linear, 4× oversampled) per channel of the samples
        completed since the last call, but for the last CONTEXT, which wait
        for theirs; None until a hop's worth arrived."""
        if not self._pending:
            return None
        new = np.concatenate(self._pending, axis=1)
        m = new.shape[1]
        if m <= self.CONTEXT:
            return None
        c = self.CONTEXT
        seg = np.concatenate((self._left, new), axis=1)
        up = resample_poly(seg, 4, 1, axis=1)
        peak = np.abs(up[:, 4 * c:4 * m]).max(axis=1)
        self._left = seg[:, m - c:m]
        self._pending = [seg[:, m:]]
        return peak


def _keepalive(sock: socket.socket) -> None:
    """hqplayer_client's timers: a peer gone without a reset is found in
    ~35 s, the only liveness signal a stopped HQPlayer's silence leaves."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt, val in (("TCP_KEEPIDLE", 20), ("TCP_KEEPINTVL", 5),
                     ("TCP_KEEPCNT", 3), ("TCP_KEEPALIVE", 20)):
        if hasattr(socket, opt):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
            except OSError:
                pass  # platform exposes the constant but rejects it


class Connection:
    """One /api/events connection of a page: what it has yet to send. Lives
    on that connection's event loop — `offer` and `drain` run there."""

    def __init__(self, meter: "HqpMeter", tab: str, evt: asyncio.Event,
                 loop: asyncio.AbstractEventLoop) -> None:
        self._meter = meter
        self.tab = tab
        self.evt = evt
        self.loop = loop
        self._pending: deque = deque()

    def offer(self, msg: dict) -> None:
        if len(self._pending) >= PAGE_BACKLOG:
            # The page stopped reading. Its interest goes, and the page is
            # told when it reads again — it asks anew if it still wants.
            self._pending.clear()
            self._pending.append({"state": "dropped"})
            self.evt.set()
            self._meter._withdraw(self)
            return
        self._pending.append(msg)
        self.evt.set()

    def drain(self) -> List[dict]:
        out = list(self._pending)
        self._pending.clear()
        return out

    def send(self, msg: dict) -> None:
        """Thread-safe: queue `msg` on this connection's loop."""
        self.loop.call_soon_threadsafe(self.offer, msg)


class _Page:
    __slots__ = ("conn", "on", "seq")

    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.on = False
        self.seq = -1


class HqpMeter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pages: Dict[str, _Page] = {}
        # (host, meter port) of the attached HqpBackend; bumped on every
        # attach and detach so a connect that raced one is dropped.
        self._target: Optional[Tuple[str, int]] = None
        self._generation = 0
        self._due = False
        self._sock: Optional[socket.socket] = None
        # What ends the session's waits — its connect, its reads — from the
        # thread that stops it: the session closes its own socket
        self._waker: Optional[Waker] = None
        self._connecting = False
        self._unavailable: Optional[dict] = None
        self._last: Optional[dict] = None
        # dB HQPlayer applies ahead of its limiter (set_gain); None until the
        # status poller has said
        self._gain_db: Optional[float] = None
        self._thread: Optional[threading.Thread] = None
        # The start windows that want the stream (watch), and what it showed
        # them (seen): the sessions, the current one, and the runs of frames,
        # the newest last
        self._watches: set = set()
        self._sessions: deque = deque(maxlen=SESSIONS_KEPT)
        self._current: Optional[dict] = None
        self._runs: deque = deque(maxlen=RUNS_KEPT)
        # Told on the meter's thread of each run's first frame: the status
        # poller's wake-up (attach)
        self._on_run = None
        # Told of every read of frames (tap), by key
        self._taps: Dict[object, Callable] = {}

    # -- the HqpBackend's lifecycle --------------------------------------------

    def attach(self, host: str, port: int, on_run=None) -> int:
        """An HQPlayer backend attached: its meter lives at host:port, and
        `on_run` is told of each run's first sound. Returns the attachment's
        number, which its start windows name (watch)."""
        with self._cond:
            self._target = (host, port)
            self._on_run = on_run
            self._generation += 1
            self._unavailable = None
            self._last = None
            self._gain_db = None
            self._due = True
            self._ensure_thread()
            self._cond.notify()
            return self._generation

    def detach(self) -> None:
        """The backend went (an output switch, a benchmark's hold, a new
        address): the socket closes, pages keep their interest for the
        next attach, and its start windows end with it."""
        with self._cond:
            self._target = None
            self._watches.clear()
            self._taps.clear()
            self._on_run = None
            self._generation += 1
            self._unavailable = None
            self._last = None
            self._due = False
            self._stop_locked()
            self._publish_locked(self._state_locked())

    def hqplayer_back(self) -> None:
        """The status poller found HQPlayer again after losing it."""
        with self._cond:
            if self._sock is None and not self._connecting and self._target is not None:
                self._unavailable = None
                self._due = True
                self._cond.notify()

    def metering(self) -> bool:
        """The socket is open — HQPlayer is computing meters for us."""
        return self._sock is not None

    def watch(self, key, attachment: int) -> None:
        """A play attempt's start window wants the stream (`key`: its id) for
        the attachment it was made in (attach's number): one of a backend
        detached since is no window, and would hold the next attachment's
        socket open. It connects unless the socket is open or on its way, or
        the port was unavailable at this attach: a start window is no retry
        of a port that refused (hqplayer_back and an attach are)."""
        with self._cond:
            if attachment != self._generation or self._target is None:
                return
            self._watches.add(key)
            if (self._sock is None and not self._connecting and self._target is not None
                    and self._unavailable is None):
                self._due = True
                self._ensure_thread()
                self._cond.notify()

    def unwatch(self, key) -> None:
        """The start window `key` is over: its attempt closed. Nothing
        happens for one that never watched or was let go."""
        with self._cond:
            if key not in self._watches:
                return
            self._watches.discard(key)
            if not self._wanted_locked():
                self._stop_locked()

    def tap(self, key, attachment: int, fn: Callable[[float, float, Tuple[float, ...]], None]) -> bool:
        """`fn(at, hop_s, levels)` is told of every read of frames for the
        attachment `attachment` (attach's number), on the meter's thread,
        until untap or a detach: when the read arrived (time.monotonic()), the
        hop between its frames in seconds, and for each frame in order its
        largest bin's magnitude (0.0: an all-zero frame). The tap wants the
        stream as a start window does — and is a fresh edge: it connects even
        after a port that refused (the person asked for it now). False when
        that attachment is gone."""
        with self._cond:
            if attachment != self._generation or self._target is None:
                return False
            self._taps[key] = fn
            if self._sock is None and not self._connecting:
                self._unavailable = None
                self._due = True
                self._ensure_thread()
                self._cond.notify()
            return True

    def untap(self, key) -> None:
        with self._cond:
            if self._taps.pop(key, None) is not None and not self._wanted_locked():
                self._stop_locked()

    def seen(self) -> dict:
        """What the stream showed (hqp_diagnostics.started): its sessions —
        when each opened, gave its first frame of any kind (None: none yet),
        closed (None: open) — and the runs of sound in them, each with
        `since`, when the quiet before it began: the sound before it, or its
        session's open for a session's first run. Times are time.monotonic(),
        the clock every moment of the playback road is compared on (B-272) —
        but a run's `start_at` and `last_at`, its first and last frames by
        the wall clock: the meter's length of an entry is a span of minutes
        held against the entry's own (hqp_diagnostics._ran_out, B-285 O1)."""
        with self._cond:
            return {"sessions": [{k: s[k] for k in ("open", "first", "closed")} for s in self._sessions],
                    "runs": [{k: r[k] for k in ("since", "start", "onset", "last", "frames", "start_at", "last_at")}
                             for r in self._runs]}

    def set_gain(self, gain_db: Optional[float]) -> None:
        """What HQPlayer applies ahead of its limiter, from every status
        tick: its volume plus the track's adaptive gain. None while it names
        no track (stopped): no reading is made at a gain not known for what
        plays next, and the last one, made before, is not shown again."""
        with self._cond:
            self._gain_db = gain_db
            if gain_db is None:
                self._last = None

    # -- pages (the /api/events generator and PUT /api/hqplayer/meter) ---------

    def register(self, tab: str, evt: asyncio.Event,
                 loop: asyncio.AbstractEventLoop) -> Connection:
        """A page's event stream (re)connected. A newer connection of the
        same page takes the registration over with its interest; the old
        one, if still open, hears nothing more."""
        conn = Connection(self, tab, evt, loop)
        with self._cond:
            page = self._pages.get(tab)
            if page is None:
                self._pages[tab] = _Page(conn)
            else:
                page.conn = conn
                if page.on:
                    self._snapshot_locked(conn)
            self._ensure_thread()
        return conn

    def unregister(self, conn: Connection) -> None:
        with self._cond:
            page = self._pages.get(conn.tab)
            if page is None or page.conn is not conn:
                return
            del self._pages[conn.tab]
            if not self._wanted_locked():
                self._stop_locked()

    def want(self, tab: str, on: bool, seq: int) -> bool:
        """A page's wish, in the page's own order (`seq`). False when the
        page holds no event stream — it asks again once one is open."""
        with self._cond:
            page = self._pages.get(tab)
            if page is None:
                return False
            if seq <= page.seq:
                return True
            page.seq = seq
            was_on = page.on
            page.on = on
            if on:
                if self._sock is None and not self._connecting and self._target is not None:
                    # also a Retry: a page asking while the port is
                    # unavailable is a fresh edge — and the snapshot below
                    # says so, not the failure before it
                    self._unavailable = None
                    self._due = True
                    self._cond.notify()
                if not was_on:
                    self._snapshot_locked(page.conn)
            elif not self._wanted_locked():
                self._stop_locked()
            return True

    def _withdraw(self, conn: Connection) -> None:
        with self._cond:
            page = self._pages.get(conn.tab)
            if page is None or page.conn is not conn or not page.on:
                return
            page.on = False
            if not self._wanted_locked():
                self._stop_locked()

    # -- internals ---------------------------------------------------------------

    def _ensure_thread(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="hqp-meter")
            self._thread.start()

    def _wanted_locked(self) -> bool:
        return self._paging_locked() or bool(self._watches) or bool(self._taps)

    def _paging_locked(self) -> bool:
        return any(p.on for p in self._pages.values())

    def _state_locked(self) -> dict:
        if self._target is None:
            return {"state": "waiting"}
        if self._sock is not None:
            return {"state": "open"}
        if self._unavailable is not None:
            return dict(self._unavailable)
        return {"state": "connecting"}

    def _snapshot_locked(self, conn: Connection) -> None:
        conn.send(self._state_locked())
        if self._sock is not None and self._last is not None:
            conn.send(self._last)

    def _publish_locked(self, msg: dict) -> None:
        for page in self._pages.values():
            if page.on:
                page.conn.send(msg)

    def _stop_locked(self) -> None:
        # The session's wait is woken, and the session closes its own socket:
        # one closed by a thread that does not read it races the reader
        # (hqplayer_client's Waker). A session no longer open is let go.
        self._sock = None
        if self._waker is not None:
            self._waker.wake()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not (self._due and self._target is not None and self._wanted_locked()):
                    self._cond.wait()
                self._due = False
                self._connecting = True
                target, generation = self._target, self._generation
                try:
                    # Published with the connect: a stop at any moment of it wakes it
                    self._waker = waker = Waker()
                except OSError as e:
                    # A wake channel the OS refuses (its descriptor limit) is
                    # a failed session: said below, the thread lives on
                    waker, refused = None, f"no wake channel: {e}"
                else:
                    self._publish_locked({"state": "connecting"})
            if waker is None:
                self._fail(generation, "error", target[1], refused)
                continue
            try:
                self._session(target, generation, waker)
            except Exception as e:
                # The meter's one thread outlives any session: what broke
                # this one is logged and shown, and the next wish connects.
                logger.exception("HQPlayer meter session failed")
                self._fail(generation, "error", target[1], f"{type(e).__name__}: {e}")

    def _session(self, target: Tuple[str, int], generation: int, waker: Waker) -> None:
        try:
            self._connected(target, generation, waker)
        finally:
            with self._cond:
                if self._waker is waker:
                    self._waker = None
            waker.close()

    def _connected(self, target: Tuple[str, int], generation: int, waker: Waker) -> None:
        host, port = target
        session, level = None, logging.DEBUG

        def wait(sock: socket.socket, event: int, timeout: Optional[float]) -> str:
            return wait_on(sock, event, timeout, waker)
        try:
            sock = open_connection((connect_address(host), port), CONNECT_TIMEOUT_S, wait)
        except Interrupted:
            # Stopped while it connected: the newest wish may want the meter
            # again — a page turned it off and on — and asks for a connection
            with self._cond:
                self._connecting = False
                if (generation == self._generation and self._target is not None
                        and self._wanted_locked()):
                    self._due = True
                    self._cond.notify()
            return
        except ConnectionRefusedError:
            self._fail(generation, "refused", port, f"{host}:{port} refused the connection")
            return
        except (socket.timeout, TimeoutError):
            self._fail(generation, "timeout", port, f"no answer from {host}:{port}")
            return
        except (OSError, UnicodeError) as e:      # UnicodeError: a name IDNA cannot encode
            self._fail(generation, "unreachable", port, f"{host}:{port}: {e}")
            return
        try:
            try:
                sock.settimeout(None)
                _keepalive(sock)
            except OSError as e:                  # reset before it was set up
                self._fail(generation, "lost", port, f"{host}:{port}: {e}")
                return
            with self._cond:
                self._connecting = False
                if generation != self._generation or not self._wanted_locked():
                    return
                # Wanted now: a stop's wake-up given while it connected was
                # undone by a newer wish, and is spent here — never read as
                # the stream's end
                waker.take()
                self._sock = sock
                self._current = session = {"open": time.monotonic(), "first": None, "closed": None}
                self._sessions.append(session)
                # a reconnect edge that came while connecting is spent here
                self._due = False
                self._publish_locked({"state": "open"})
                # a page's meter is a lifecycle; a start window's, per play
                level = logging.INFO if self._paging_locked() else logging.DEBUG
            logger.log(level, "HQPlayer meter stream open (%s:%d)", host, port)
            delivered, ended = self._read(sock, wait)
        finally:
            with self._cond:
                self._connecting = False
                deliberate = self._sock is not sock
                if not deliberate:
                    self._sock = None
                    self._last = None
                if session is not None:
                    session["closed"] = time.monotonic()
                    if self._current is session:
                        self._current = None
            sock.close()
        if deliberate:
            logger.log(level, "HQPlayer meter stream closed")
            return
        if ended is not None and ended[0] == "protocol":
            self._fail(generation, "protocol", port, ended[1])
        elif delivered:
            # It was flowing: one immediate attempt — a restarting meter
            # server answers it, a quitting HQPlayer refuses it.
            with self._cond:
                if generation == self._generation:
                    self._due = True
                    self._cond.notify()
            logger.info("HQPlayer meter stream ended (%s) — reconnecting once",
                        ended[1] if ended else "closed by HQPlayer")
        elif ended is not None:
            self._fail(generation, "lost", port, f"{host}:{port}: {ended[1]}")
        else:
            self._fail(generation, "closed", port, f"{host}:{port} closed the meter connection")

    def _read(self, sock: socket.socket, wait) -> Tuple[bool, Optional[Tuple[str, str]]]:
        """Read until the stream ends or the session is stopped (`wait` woken):
        (frames seen, how it ended — None for an end of stream or a stop,
        ("lost", the error) for a connection that failed, ("protocol", why)
        for what is not a meter stream). Every frame's arrival goes into the
        runs (_came); while a page wants readings, one goes out per READING_S
        of the source rebuilt."""
        buf = bytearray(1 << 20)
        view = memoryview(buf)
        fill = 0
        delivered = False
        rebuild = None
        while True:
            if wait(sock, selectors.EVENT_READ, None) == "woken":
                return delivered, None
            try:
                n = sock.recv_into(view[fill:])
            except OSError as e:
                return delivered, ("lost", str(e) or type(e).__name__)
            at = time.monotonic()
            if n == 0:
                return delivered, None
            fill += n
            try:
                frames, used, need = parse_frames(view[:fill])
            except MeterProtocolError as e:
                return delivered, ("protocol", str(e))
            if frames:
                delivered = True
                # each frame's largest bin: 0.0 exactly for HQPlayer's all-zero
                # frames (a pause, a tail), a comparison's lead mark far below
                # any sound (hqp_ab) — the taps class them, the runs count non-zero
                levels = tuple(float(np.abs(spectra).max()) for _, spectra in frames)
                sounds = tuple(lv > 0.0 for lv in levels)
                rate, spectra = frames[0]
                hop = (spectra.shape[1] - 1) / rate
                began, paging, taps = self._came(sock, at, sounds, hop)
                if began is not None:
                    began()
                for fn in taps:
                    fn(at, hop, levels)
                if not paging:
                    rebuild = None      # a page that turns the meter on later starts afresh
                for rate, spectra in frames if paging else ():
                    if rebuild is None or rebuild.shape != spectra.shape:
                        rebuild = SourceRebuild(*spectra.shape)
                    rebuild.add(spectra)
                    if rebuild.pending >= READING_S * rate:
                        self._reading(sock, rebuild.peaks())
            if used:
                buf[:fill - used] = buf[used:fill]     # same length: allowed while viewed
                fill -= used
            if need > len(buf):
                buf = buf[:fill] + bytearray(need - fill)
                view = memoryview(buf)

    def _came(self, sock: socket.socket, at: float, sounds: Tuple[bool, ...],
              hop: float) -> Tuple[Optional[Callable], bool, List[Callable]]:
        """Frames came in one read at `at`, `sounds` saying which are not all
        zero, `hop` seconds apart: the session's newest run of sound goes
        on, or one begins — RUN_GAP_S or more after the sound before it, or
        the session's first — its onset the first sounding frame's own time.
        Returns whom to tell that one began (attach's `on_run`, taken under
        the lock: a detach clears it), whether a page wants readings — while
        none does, the last reading goes: a page that turns the meter on
        later is never shown one from before — and the taps to tell of the
        read."""
        with self._cond:
            if self._sock is not sock:
                return None, False, []
            paging = self._paging_locked()
            taps = list(self._taps.values())
            if not paging:
                self._last = None
            session = self._current
            if session["first"] is None:
                session["first"] = at
            sound = sum(sounds)
            if not sound:
                return None, paging, taps
            wall = time.time()
            run = self._runs[-1] if self._runs and self._runs[-1]["session"] is session else None
            if run is not None and at - run["last"] < RUN_GAP_S:
                run["last"], run["last_at"] = at, wall
                run["frames"] += sound
                return None, paging, taps
            after = len(sounds) - 1 - sounds.index(True)
            self._runs.append({"session": session, "since": run["last"] if run is not None else session["open"],
                               "start": at, "onset": at - after * hop, "last": at, "frames": sound,
                               "start_at": wall, "last_at": wall})
            return self._on_run, paging, taps

    def _reading(self, sock: socket.socket, peaks: Optional[np.ndarray]) -> None:
        floor = 10 ** (SILENT_DB / 20)
        with self._cond:
            gain = self._gain_db
            if peaks is None or gain is None or self._sock is not sock:
                return
            # `g` names the gain the reading was made with: a volume step
            # shows in it, and a hold kept across it would mix two volumes
            reading = {"p": [round(float(20 * np.log10(p)) + gain, 1) if p > floor else None
                             for p in peaks],
                       "g": round(gain, 2)}
            self._last = reading
            self._publish_locked(reading)

    def _fail(self, generation: int, reason: str, port: int, detail: str) -> None:
        with self._cond:
            self._connecting = False
            if generation != self._generation:
                return
            self._unavailable = {"state": "unavailable", "reason": reason,
                                 "port": port, "detail": detail}
            self._publish_locked(self._unavailable)
        # refused, silent or closed: HQPlayer away or not listening — what a
        # meter meets in normal life; the rest is something going wrong
        level = logging.INFO if reason in ("refused", "timeout", "closed", "unreachable") else logging.WARNING
        logger.log(level, "HQPlayer meter unavailable (%s): %s", reason, detail)


meter = HqpMeter()
