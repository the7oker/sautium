"""Comparing filters by ear (backend/playback/hqp_ab.py) against a fake
HQPlayer that keeps time: each filter builds after a Play, plays its entry
at the clock's pace, pauses and resumes with a latency of its own, and
its sound leaves the "output" its output delay after the meter shows it —
the meter a port of its own sending frames a hop apart in 160 ms bursts:
the lead's mark (a frame far below any sound, not zero), the music, and
all-zero frames through a pause and the tail (AB-2 F12). The tests read the
silences off the fake's own output clock, never off Sautium's estimate
(AB-1-DESIGN §9: tests 1, 3, 11, 13–17; the logic's own in
test_hqp_ab_search.py).

The clock is shrunk — a lead of 0.4 s, a fragment of 0.5 s, delays of
0.3–0.9 s — and every rule is the product's.

It is also not the wall's: the sitting, the meter's reader and the fake
share one clock that moves only while all of them wait
(playback_clocks.VClock). What is timed here is tenths of a second, and a
process kept from running for one — a lab container under its memory cap —
was a slip, a replay or an end in words that the product made rightly and
a test read as its failure. On this clock a silence, a margin and a hold
keep their lengths and nothing else takes time, so a slip here is one the
test made: where an assertion allowed for the load's, it allows none."""

import math
import re
import socket
import struct
import sys
import threading
from dataclasses import dataclass, replace
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest  # noqa: E402

import playback_clocks  # noqa: E402

psycopg2 = pytest.importorskip("psycopg2")
np = pytest.importorskip("numpy")

from config import settings  # noqa: E402
from hqplayer_client import PlaybackState  # noqa: E402
from playback import hqp_ab, hqp_meter  # noqa: E402
from playback import hqp_ab_search as S  # noqa: E402
from playback import hqp_backend as hb  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from playback.hqp_backend import HqpBackend  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from streaming import service as streaming_service  # noqa: E402
from streaming.proxy import MediaProxy  # noqa: E402

from test_hqp_backend import GETINFO_5, FakeHqp, _fresh_links, _item, _wait  # noqa: E402
from test_hqp_load import PG, _make_db  # noqa: E402

DBNAME = "sautium_pytest_hqp_ab"
# The product's own read of the queue's entry, before the fixture stands a
# stub in for it (its own test reads the database)
_REAL_TRACK = hqp_ab._track
from playback import hqp_load as _hqp_load  # noqa: E402
_REAL_HEADROOM = _hqp_load.headroom

BINS = 129
FRAME_RATE = 5512.5
HOP = (BINS - 1) / FRAME_RATE          # 23.2 ms, HQPlayer's at 44.1 kHz
BURST = 0.16
METER_LAG = 0.02
# HQPlayer's own zeros on its meter before the source reaches it, from the
# build's end: a Pause sent at Play's answer, or at the first frame on an
# idle host, took hold there, before position 0 (the lab run of 2026-11-23,
# 32 of 32 pauses each way; AB-2 §12) — after a resume a few come again (the hold)
PRE_S = 0.25
# Through a pause HQPlayer sends its zeros at a cadence of their own: 61-80 a
# second against 41-46 while it plays (the same run)
PAUSE_HOP = 1 / 70


def _frame(level: float) -> bytes:
    re = np.zeros(BINS, "<f4")
    re[3] = level
    return (struct.pack("<IIIiffff", 1, 1, BINS, 16, FRAME_RATE / 2, HOP, 2.0, 0.0)
            + struct.pack("<ffff", 0.0, 0.0, -3.0, -3.0) + re.tobytes() + np.zeros(BINS, "<f4").tobytes())


# The mark's frame: a lead's tone at -126 dBFS is ~2.4e-7 on the meter
ZERO, MARK, SOUND = _frame(0.0), _frame(2.4e-7), _frame(0.1)
# A 16-bit TPDF dither's frame (its bins peak ~1.3e-6): sound, not the mark
QUIET = _frame(1.3e-6)
FRAMES = {"z": ZERO, "m": MARK, "s": SOUND, "q": QUIET}


@dataclass
class Params:
    b: float = 0.05            # Play → the first frame (the build)
    d: float = 0.3             # the output delay
    rl: float = 0.03           # a resume's latency
    rate: int = 705600
    extra: float = 0.0         # frames past the delay after the end (sinc-M's 2 s in the lab)
    hold_pause: bool = False   # a Pause during the build answered only at its end (the port busy)
    # A HQPlayer on which a Pause sent before the source takes hold this far
    # into it — inside the lead (the premise of AB-2 §13 Q7 not holding)
    pause_late: float = 0.0
    speed: float = 2.0         # its process_speed while it plays (a speed play reads it)
    d_said: bool = True        # Status gives its delay at all


class TimedHqp(FakeHqp):
    """FakeHqp taught time (the module docstring). Segments of what its
    engine does, by the clock: (t0, kind, position at t0, the filter's
    params, the entry: (uri, lead, total)) — kind 'build', 'preroll' (its
    zeros before the source), 'play', 'pause', 'hold' (a resume's latency),
    'tail' (all-zero frames after the end or a Stop), 'off'. Kept whole: the
    output is read off them after the test."""

    FILTERS = ["xla", "sinc-M", "ext2", "hires", "long-lp", "mp", "ringy"]
    STREAMING = ("preroll", "play", "pause", "hold", "tail")

    def __init__(self, clock, reads):
        super().__init__()
        self.clock = clock
        self.filter_names = list(self.FILTERS)
        self.slots = {"nx": 0, "x1": 0, "running": 0}
        self.params = {n: Params() for n in self.FILTERS}
        self.volume = -10.0
        self.out_rate = 705600         # its one listed output rate
        # An adaptive output rate (AB-5): the rate slot lists `out_rate`, a
        # ceiling, and a filter listed at it plays at this one. The model is
        # of what a sitting reads: the rate list while stopped, Status's
        # active_rate while it plays
        self.adaptive = None
        self.src_channels = 2          # what its Status says the source has
        # Auto listed first, before it (AB-4): State's rate is then the index
        # its SetRate last took — 0, Auto, until one is set
        self.auto = False
        self.rate_index = 0
        self.rate_answer_lost = False  # SetRate carried out, its answer an error
        self.rate_stuck = False        # SetRate answered and not carried out
        self.src_rate = 44100          # what its Status says it decodes
        self.volume_range = '<VolumeRange min="-60" max="0" enabled="1" adaptive="0"/>'
        self.seg = [(0.0, "off", 0.0, None, None)]
        self.entry = None              # (uri, lead, total) of the cut it holds
        self.cuts = {}                 # proxy token → (lead, length)
        self.sets = []                 # (time, nx, x1) of each SetFilter
        self.refuse = set()            # filters SetFilter refuses in the 1x slot
        self.refused = []              # the names of each SetFilter it refused
        self.refuse_volume = False     # Volume refused (a fixed volume)
        self.refuse_pause = False      # Pause refused
        self.balk = {}                 # filter -> Plays answered OK that start nothing
        self.refuse_play = {}          # filter -> the error its Play is refused with
        # Status through a build as an Embedded gives it: playing, nothing out
        # yet (hqp_benchmark._building) — a Desktop answers nothing there
        self.building_said = False
        self.adds = []                 # times of each cut's PlaylistAdd
        self.stream0 = None            # when the meter's stream of the entry began
        # The filter of each stream begun, in order (a test puts the one heard
        # before the sitting first), and what Status says of a stream before
        # its own figures, for how long from its first frame (AB-DELAY-1, the
        # records of 6.2.4 and 6.3.3): 'zero', a delay of 0; 'delay', the
        # delay of the filter before beside its own name and rate; 'answer',
        # name, rate and delay of the filter before
        self.began = []
        self.lag = None                # (what, seconds)
        self.status_s = 0.0            # how long each Status answer takes
        self.asked = []                # (asked, answered) of each Status of a cut
        self.waver = 0                 # µs every second answer's delay is longer by
        # The first seconds of the source, which HQPlayer sends its meter only
        # once it has filled its buffers with them, read by read at once
        self.rush = 0.0
        # The passage's own head: ('z', s) seconds of digital silence or
        # ('q', s) of dither at its start, after the lead (review round 1)
        self.quiet_head = None
        try:
            self.meter = _MeterPort(self, reads)
        except OSError:
            FakeHqp.close(self)
            raise

    # -- the engine's timeline -------------------------------------------------

    def _now_seg(self, t):
        return next(s for s in reversed(self.seg) if s[0] <= t)

    def pos_at(self, t):
        t0, kind, pos0, _, _ = self._now_seg(t)
        return pos0 + (t - t0) if kind == "play" else pos0

    def _future_cut(self, now):
        self.seg = [s for s in self.seg if s[0] <= now]

    def _running(self):
        return self.params[self.FILTERS[self.slots["x1"]]]

    def _ends(self, t0, pos0, f):
        total = self.entry[2]
        t_end = t0 + (total - pos0)
        self.seg += [(t_end, "tail", total, f, self.entry),
                     (t_end + f.d + f.extra, "off", total, f, self.entry)]

    def _play(self, now):
        _, kind, pos, f, _ = self._now_seg(now)
        if kind in ("off", "tail"):
            f = self._running()
            self.began.append(self.FILTERS[self.slots["x1"]])
            self._future_cut(now)
            start = now + f.b
            self.stream0 = start
            self.seg += [(now, "build", 0.0, f, self.entry), (start, "preroll", 0.0, f, self.entry),
                         (start + PRE_S, "play", 0.0, f, self.entry)]
            self._ends(start + PRE_S, 0.0, f)
        elif kind == "pause":
            self._future_cut(now)
            self.seg += [(now, "hold", pos, f, self.entry), (now + f.rl, "play", pos, f, self.entry)]
            self._ends(now + f.rl, pos, f)
        else:
            # A resume before a pause that takes hold later (pause_late): the
            # pause comes first, as HQPlayer takes its commands in order, and
            # the resume after its first zeros
            late = next((x for x in self.seg if x[1] == "pause" and x[0] > now), None)
            if late is not None:
                t0, _, pos, f, entry = late
                self._future_cut(t0)
                back = t0 + 2 * PAUSE_HOP
                self.seg += [(back, "hold", pos, f, entry), (back + f.rl, "play", pos, f, entry)]
                self._ends(back + f.rl, pos, f)

    def _source_at(self, now):
        """When the source reaches the meter in the play under way."""
        return next(t0 for t0, kind, *_ in self.seg if kind == "play" and t0 >= now)

    def build_end(self, now):
        _, kind, _, f, _ = self._now_seg(now)
        return self._source_at(now) - PRE_S if kind == "build" else None

    def _pause(self, now):
        _, kind, _, f, _ = self._now_seg(now)
        if kind in ("build", "preroll"):
            if f.pause_late:
                at = self._source_at(now) + f.pause_late
                self._future_cut(at)
                self.seg.append((at, "pause", f.pause_late, f, self.entry))
                return
            # before the source: it holds at position 0, from the build's end
            at = max(now, self._source_at(now) - PRE_S)
            self._future_cut(at)
            self.seg.append((at, "pause", 0.0, f, self.entry))
        elif kind == "play":
            pos = self.pos_at(now)
            self._future_cut(now)
            self.seg.append((now, "pause", pos, f, self.entry))

    def _stop(self, now):
        _, kind, _, f, _ = self._now_seg(now)
        if kind in ("off", "tail") or f is None:
            return
        pos = self.pos_at(now)
        self._future_cut(now)
        self.seg += [(now, "tail", pos, f, self.entry), (now + f.d, "off", pos, f, self.entry)]

    def frame_at(self, t):
        """None (no frame), or the frame at `t`: 's' the music, 'm' the lead's
        mark, 'z' all-zero (a pause, a resume's latency, the tail). Under the
        lock."""
        _, kind, _, _, entry = self._now_seg(t)
        if entry is None or kind not in self.STREAMING:
            return None
        if kind != "play" or self.pos_at(t) >= entry[2]:
            return "z"                  # HQPlayer's own zeros: before the source, a pause, the tail
        if self.pos_at(t) < entry[1]:
            return "m"
        if self.quiet_head is not None and self.pos_at(t) < entry[1] + self.quiet_head[1]:
            return self.quiet_head[0]
        return "s"

    def output(self, after=0.0):
        """[(on, off, filter params)]: the sound as it left the output, every
        play of a cut since `after`."""
        with self._lock:
            seg = list(self.seg)
        out = []
        for i, (t0, kind, pos0, f, entry) in enumerate(seg):
            if kind != "play" or entry is None or t0 < after:
                continue
            t1 = seg[i + 1][0] if i + 1 < len(seg) else float("inf")
            # the first sound: after the lead, and after a silent head of the passage
            head = self.quiet_head[1] if self.quiet_head is not None and self.quiet_head[0] == "z" else 0.0
            on = t0 + max(0.0, entry[1] + head - pos0)
            off = min(t1, t0 + (entry[2] - pos0))
            if on < off:
                out.append((on + f.d, off + f.d, f))
        return out

    # -- the control port ------------------------------------------------------

    MINE = {"State", "SetFilter", "GetModes", "GetRates", "SetRate", "VolumeRange", "Volume", "PlaylistAdd",
            "Play", "Pause", "Stop", "Status", "GetInfo"}

    def _dispatch(self, cmd, attrs):
        if cmd not in self.MINE:
            return super()._dispatch(cmd, attrs)
        self.clock.lagged()
        now = self.clock.monotonic()
        if cmd == "Status" and self.entry is not None:
            if self.status_s:
                self.clock.sleep(self.status_s, answer=True)
            self.asked.append((now, self.clock.monotonic()))
            now = self.clock.monotonic()
        if cmd == "PlaylistAdd":
            token = attrs["uri"].rsplit("/", 1)[-1]
            with self._lock:
                cut = self.cuts.get(token)
                if cut is not None:
                    self.commands.append((cmd, attrs))
                    self.adds.append(now)
                    self.entry = (attrs["uri"], cut[0], cut[0] + cut[1])
                    return '<PlaylistAdd result="OK"/>'
                if attrs.get("clear") == "1":
                    self.entry = None
                    self._future_cut(now)
                    self.seg.append((now, "off", 0.0, None, None))
            return super()._dispatch(cmd, attrs)
        with self._lock:
            ours = self.entry is not None
        if not ours and cmd in ("Play", "Pause", "Stop", "Status"):
            return super()._dispatch(cmd, attrs)
        if cmd == "Pause":
            with self._lock:
                self.commands.append((cmd, attrs))
                if self.refuse_pause:
                    return '<Pause result="Error">not now</Pause>'
                _, _, _, f, _ = self._now_seg(now)
                held = self.build_end(now) if f is not None and f.hold_pause else None
                self._pause(now)
            if held is not None:
                # Carried out as it arrived: only its answer waits for the
                # build's end (the port busy). Carried out after that wait,
                # at whatever the time was by then, it paused in the music
                # whenever the process was kept from running past the
                # build's end — a fault of the fake's, read as HQPlayer's
                self.clock.sleep(held - now, answer=True)
            return '<Pause result="OK"/>'
        with self._lock:
            self.commands.append((cmd, attrs))
            if cmd == "State":
                sl = self.slots
                return (f'<State mode="1" active_mode="0" rate="{self.rate_index}" active_rate="{self.out_rate}" '
                        f'filter="{sl["x1"]}" filter1x="{sl["x1"]}" filterNx="{sl["nx"]}" shaper="0" '
                        f'volume="{self.volume}" convolution="0" adaptive="0" invert="0" matrix_profile=""/>')
            if cmd == "SetFilter":
                x1 = int(attrs.get("value1x", self.slots["x1"]))
                if self.FILTERS[x1] in self.refuse:
                    self.refused.append(self.FILTERS[x1])
                    return '<SetFilter result="Error">Filter not available in this mode</SetFilter>'
                self.slots["nx"] = int(attrs["value"])
                self.slots["x1"] = int(attrs.get("value1x", self.slots["x1"]))
                self.sets.append((now, self.slots["nx"], self.slots["x1"]))
                return '<SetFilter result="OK"/>'
            if cmd == "GetModes":
                return ('<GetModes><ModesItem index="0" name="[source]" value="-1"/>'
                        '<ModesItem index="1" name="PCM" value="0"/></GetModes>')
            if cmd == "GetRates":
                if self.auto:
                    return (f'<GetRates><RatesItem index="0" rate="0"/>'
                            f'<RatesItem index="1" rate="{self.out_rate}"/></GetRates>')
                return f'<GetRates><RatesItem index="0" rate="{self.out_rate}"/></GetRates>'
            if cmd == "SetRate":
                if self.rate_stuck:
                    return '<SetRate result="OK"/>'
                self.rate_index = int(attrs["value"])
                return '<SetRate result="Error"/>' if self.rate_answer_lost else '<SetRate result="OK"/>'
            if cmd == "VolumeRange":
                return self.volume_range
            if cmd == "Volume":
                if self.refuse_volume:
                    self.refused.append("volume")
                    return '<Volume result="Error"/>'
                self.volume = float(attrs["value"])
                return '<Volume result="OK"/>'
            if cmd == "GetInfo":
                return (GETINFO_5 if self.protocol < 6 else
                        '<GetInfo name="fake" product="Signalyst HQPlayer Fake" '
                        'version="6" platform="Linux" engine="6.3.3"/>')
            if cmd == "Play":
                name = self.FILTERS[self.slots["x1"]]
                if name in self.refuse_play:
                    return f'<Play result="Error">{self.refuse_play[name]}</Play>'
                if self.balk.get(name):
                    self.balk[name] -= 1
                    return '<Play result="OK"/>'
                self._play(now)
                return '<Play result="OK"/>'
            if cmd == "Stop":
                self._stop(now)
                return '<Stop result="OK"/>'
            _, kind, _, f, entry = self._now_seg(now)
            state = {"build": 2, "preroll": 2, "play": 2, "hold": 2, "pause": 1}.get(kind, 0)
            uri = entry[0] if entry is not None and kind != "off" else ""
            name, d, rate = self.FILTERS[self.slots["x1"]], 0.0, 705600
            if f is not None:
                d, rate = f.d if state and f.d_said else 0.0, f.rate
            if self.lag is not None and state and len(self.began) > 1 and now < self.stream0 + self.lag[1]:
                was = self.params[self.began[-2]]
                d = 0.0 if self.lag[0] == "zero" else was.d
                if self.lag[0] == "answer":
                    name, rate = self.began[-2], was.rate
            us = int(d * 1e6) + (self.waver * (len(self.asked) % 2) if d else 0)
            delay = f' output_delay="{us}"' if self.six_readings else ""
            if self.adaptive is not None and rate == self.out_rate:
                rate = self.adaptive
            length = entry[2] if entry is not None else 0
            idle = self.building_said and kind == "build"
            return (f'<Status state="{state}" track="{1 if uri else 0}" position="{round(self.pos_at(now), 2)}" '
                    f'length="{length}" volume="{self.volume}" tracks_total="1" '
                    f'process_speed="{0 if idle else f.speed if f is not None else 2.0}" '
                    f'input_fill="0.9" output_fill="{0 if idle else 0.9}" active_mode="PCM" '
                    f'active_filter="{name}" active_shaper="none" '
                    f'active_rate="{rate}"{delay}><metadata artist="" album="" song="" genre="" '
                    f'uri="{self._uri_out(uri)}" samplerate="{self.src_rate}" bits="24" channels="{self.src_channels}" sdm="0"/>'
                    f'</Status>')

    def close(self):
        self.meter.close()
        super().close()


class _MeterPort:
    """HQPlayer's meter port at the control port + 1: every connection gets
    the stream's frames, a hop apart from the moment the stream starts (the
    build's end), sent in bursts of BURST from that moment, METER_LAG after
    the burst's last position — as the lab's captures showed HQPlayer's: a
    resume from a pause at the first frame spread by 69 ms in PCM, which a
    burst clock of its own would not give.

    A source of the fake's clock: each burst goes out when the clock
    reaches the moment it is due, whole and alone — a sender on a timer of
    its own, kept from running, sent the bursts it had missed as one, and
    the reader took their frames for one read's."""

    def __init__(self, fake, reads):
        self.fake, self.reads = fake, reads
        self._srv = socket.socket()
        self._srv.bind(("127.0.0.1", fake.port + 1))
        self._srv.listen(8)
        self._conns = []
        self._lock = threading.Lock()
        # The stream it sends, the time of its next frame, the stream it saw end
        self._s0 = self._t = self._over = None
        threading.Thread(target=self._accept, daemon=True).start()
        fake.clock.source(self)

    def _accept(self):
        while True:
            try:
                c, (_, port) = self._srv.accept()
            except OSError:
                return
            with self._lock:
                self._conns.append((c, port))
            self.reads.accepted(port)

    def _next(self):
        """When the stream's next frame is due, or None: no stream, or it is
        over. Under the fake's lock."""
        fake = self.fake
        if fake.stream0 not in (self._s0, self._over):
            self._s0 = fake.stream0
            self._t = None if self._s0 is None else self._s0 + HOP
        if self._s0 is None:
            return None
        if fake.frame_at(self._t) is None:
            assert fake._now_seg(self._t)[1] == "off", fake._now_seg(self._t)
            self._s0, self._over = None, self._s0       # the stream is over: its frames stop
            return None
        at = fake.pos_at(self._t)
        if fake._now_seg(self._t)[1] == "play" and at < fake.rush:
            # a frame a read, one behind the other, as the records show them
            return self._t + fake.rush - at + METER_LAG + at / HOP * 1e-3
        return self._s0 + math.ceil((self._t - self._s0) / BURST - 1e-9) * BURST + METER_LAG

    def due(self):
        with self.fake._lock:
            return self._next()

    def fire(self, now):
        data = []
        with self.fake._lock:
            while (due := self._next()) is not None and due <= now:
                data.append(FRAMES[self.fake.frame_at(self._t)])
                self._t += PAUSE_HOP if self.fake._now_seg(self._t)[1] == "pause" else HOP
        if not data:
            return
        blob = b"".join(data)
        with self._lock:
            for c, port in list(self._conns):
                self.reads.sending(port, len(data))
                try:
                    c.sendall(blob)
                except OSError:
                    self._conns.remove((c, port))

    def close(self):
        self._srv.close()
        with self._lock:
            for c, _ in self._conns:
                c.close()


def _timed_fake(clock, reads):
    for _ in range(20):
        try:
            return TimedHqp(clock, reads)
        except OSError:
            continue        # its port + 1 was taken: another pair
    raise RuntimeError("no free port pair for the fake HQPlayer and its meter")


# -- the atlas, the speeds and the track, as the sitting reads them ------------------------

# name → (phase, cutoff over Nyquist, ringing in source samples): each far
# from xla on one axis
AXES = {"xla": ("linear", 0.95, 300), "sinc-M": ("linear", 0.99, 9000),
        "ext2": ("minimum", 0.95, 320), "hires": ("linear", 0.80, 280),
        "long-lp": ("intermediate", 0.94, 2000), "mp": ("minimum", 0.90, 600),
        "ringy": ("linear", 0.96, 30000)}


class _Found:
    def __init__(self, name):
        self.name = name
        phase, cut, ring = AXES[name]
        self.state = "measured"
        f3 = cut * 22.05
        here = {"phase": phase, "f_3db_khz": f3, "pre_ring_ms_100": ring / 2 / 44.1,
                "post_ring_ms_100": ring / 2 / 44.1}
        self.entry = {"name": name, "contexts": {"1x-44.1k-705.6k": here, "1x-48k-768k": here}}


class StubAtlas:
    twins = {}

    def engine_for(self, engine, kind=None, **kw):
        return "6.3.3"

    def speaks_of(self, engine, kind, **kw):
        return True

    def lookup(self, kind, name, engine, mode, **kw):
        return _Found(name) if name in AXES else None

    def identical(self, found):
        gid = self.twins.get(found.name)
        return ({"id": gid, "members": []}, {}) if gid else None


@dataclass
class Ab:
    fake: TimedHqp
    mgr: PlaybackManager
    conn: object
    endpoint_id: int
    taps: list
    clock: playback_clocks.VClock

    def q(self, sql, *params):
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def phase(self):
        return hqp_ab.view()["phase"]

    def wait(self, pred, timeout=60.0):
        """`pred` holds within `timeout` of the sitting's clock, which moves
        only here: what the test does next, it does to a sitting at rest."""
        return self.clock.until(pred, timeout)

    def wait_phase(self, *phases, timeout=60.0):
        assert self.wait(lambda: self.phase() in phases, timeout), hqp_ab.view()
        return hqp_ab.view()

    def finish(self):
        """The chain run to its result: an end that asks (filters still
        unheard after every axis closed) is answered with no more listening."""
        v = self.wait_phase("end", "result", "break", "ended")
        if v["phase"] == "end":
            hqp_ab.command("end", more=False)
            v = self.wait_phase("result", "ended")
        return v

    def side(self, a):
        """The side to tap for `a`: a side itself ('a', 'b', 'same'), or the
        candidate's outcome in the chain's step now ('better', 'worse') —
        read off the sitting, which the sheet never shows."""
        if a in ("a", "b", "same"):
            return a
        if a in ("1", "2"):                 # the pair's, by the order heard
            return "a" if a == "1" else "b"
        step = hqp_ab._sitting.chain.pending
        return "a" if (a == "better") == (step.plays[0] == step.name) else "b"

    def answer(self, a, timeout=60.0):
        """The tap `a` once the step asks for one. A sitting that ended
        instead is tapped nothing — the tap would be refused, and the
        refusal would stand in the test's report for how the sitting ended."""
        assert self.wait(lambda: (hqp_ab.view().get("step") or {}).get("answerable")
                         or hqp_ab.view()["phase"] != "testing", timeout), hqp_ab.view()
        if hqp_ab.view()["phase"] != "testing":
            return
        self.taps.append(self.clock.monotonic())
        hqp_ab.command("answer", answer=self.side(a))
        assert self.wait(lambda: not (hqp_ab.view().get("step") or {}).get("answerable")
                         or hqp_ab.view()["phase"] != "testing", 5)

    def begin(self, go=True, timeout=120.0):
        """Start tapped: the warm-up of what was chosen (AB-5), then the
        test — or the first screen again, with its line, when nothing is left
        to compare with. What the warm-up left out is said first (`dropped`):
        passed with its tap unless `go` is False. Returns the view where it
        stopped."""
        self.taps.append(self.clock.monotonic())
        self.n0 = len(hqp_ab._sitting.fragments)
        seq = hqp_ab.view()["seq"]
        hqp_ab.command("begin")

        def over():
            v = hqp_ab.view()
            return (v["phase"] in ("testing", "dropped", "end", "result", "break", "ended")
                    or (v["phase"] == "ready" and v["seq"] > seq and v["say"] is not None))
        assert self.wait(over, timeout), hqp_ab.view()
        v = hqp_ab.view()
        if v["phase"] == "dropped" and go:
            hqp_ab.command("go")
            self.wait_phase("testing", "result", "ended", timeout=10)
        return v

    def t_test(self):
        """When the test began: the anchor of its first fragment — every
        play of the warm-up was over by then (now, where it played none)."""
        played = hqp_ab._sitting.fragments[self.n0:]
        return played[0]["anchor"] if played else self.clock.monotonic()


@pytest.fixture(scope="module")
def dsn():
    admin, nb = _make_db(DBNAME)
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
    nb._drop_database(admin, DBNAME)
    admin.close()


@pytest.fixture
def ab(dsn, tmp_path, monkeypatch):
    import db_pool
    import hqp_atlas
    import hqp_library
    from playback import hqp_load
    from playback import manager as manager_mod
    from playback import substitute
    from routers import settings as settings_router
    from streaming import transcode
    pool = psycopg2.pool.ThreadedConnectionPool(1, 8, dsn=dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(dsn, options="-c timezone=UTC")
    conn.autocommit = True
    clock, reads = playback_clocks.virtual(monkeypatch)
    fake = _timed_fake(clock, reads)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE hqp_endpoints CASCADE")
        cur.execute("""INSERT INTO hqp_endpoints (name, host, port, product, hqp_name, hqp_engine, cuda)
                       VALUES ('fake', '127.0.0.1', %s, 'Signalyst HQPlayer Fake', 'fake', '6.3.3', 'full')
                       RETURNING id""", (fake.port,))
        endpoint_id = cur.fetchone()[0]
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    monkeypatch.setattr(settings, "hqplayer_port", fake.port)
    monkeypatch.setattr(settings, "media_proxy_advertised_host", "127.0.0.1")
    proxy = MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"k")
    monkeypatch.setattr(streaming_service, "_proxy", proxy)
    _fresh_links()
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.2)
    monkeypatch.setattr(hb, "_notify_notices", lambda: None)
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    monkeypatch.setattr(hqp_library, "request_sync", lambda host, port, first: None)
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [None] * len(items))
    monkeypatch.setattr(settings_router, "_read", lambda key: "hqplayer" if key == "output.type" else None)
    # The clock shrunk, every rule the product's
    monkeypatch.setattr(S, "LEAD_MIN_S", 0.4)
    monkeypatch.setattr(S, "MARGIN_S", 0.2)
    monkeypatch.setattr(hqp_ab, "QUIET_S", 0.2)
    monkeypatch.setattr(hqp_ab, "LENGTH_MIN_S", 0.2)
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 0.5)
    monkeypatch.setattr(hqp_ab, "WARM_S", 0.3)
    monkeypatch.setattr(hqp_ab, "PACE_S", 0.2)
    # The track: an owned file here (its own test reads the database)
    monkeypatch.setattr(hqp_ab, "_track", lambda mgr: {
        "track_id": None, "title": "Song 1", "artist": "Artist", "path": str(tmp_path / "song.flac"),
        "offset": 0.0, "length": 120.0, "rate": 44100, "channels": 2})

    def cut(path, start, length, *, lead, fade):
        out = tmp_path / f"cut-{start:.3f}-{length:.3f}-{lead:.3f}.flac"
        out.write_bytes(b"fLaC")
        fake.cuts[proxy.file_token(str(out))] = (lead, length)
        return str(out)
    monkeypatch.setattr(transcode, "flac_fragment_path_for_file", cut)

    # The benchmark's signal (a speed play's, AB-3): an entry the fake plays for 120 s
    def signal(rate):
        path = tmp_path / f"pink_{rate}.flac"
        path.write_bytes(b"fLaC")
        fake.cuts[proxy.file_token(str(path))] = (0.0, 120.0)
        fake.src_rate = rate
        return path
    from playback import hqp_benchmark
    monkeypatch.setattr(hqp_benchmark, "ensure_signal", signal)
    monkeypatch.setattr(hqp_atlas, "read", lambda shipped, overlay: StubAtlas())
    speeds = {n: {"class": "ok", "speed": 2.0} for n in TimedHqp.FILTERS}
    monkeypatch.setattr(hqp_load, "headroom", lambda ctx, **kw: {"filters": speeds})
    mgr = PlaybackManager()
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: None)
    mgr.queue.replace([_item((tmp_path / "song.flac").as_posix(), 1)])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = HqpBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    mgr._active = b
    b.start()
    r = Ab(fake, mgr, conn, endpoint_id, [], clock)
    r.speeds = speeds
    yield r
    hqp_ab.close()
    s = hqp_ab._sitting
    if s is not None and s.thread is not None:
        s.thread.join(30)
        assert not s.thread.is_alive(), "the sitting's thread outlived its test"
    hqp_ab._sitting = None
    if mgr.active is not None:
        mgr.active.shutdown()
    _fresh_links()
    hqp_meter.meter.detach()
    # What the stream showed is stamped by this test's clock, which ran
    # ahead of the real one: a start window of a later test would read it
    with hqp_meter.meter._cond:
        hqp_meter.meter._sessions.clear()
        hqp_meter.meter._runs.clear()
    fake.close()
    conn.close()
    pool.closeall()


def _silences(r: Ab, after: float):
    """Each fragment's silence as the fake's output sounded it, measured
    from the sitting's own anchor for it — the end of the sound before as
    the sitting read it, or the tap as it took it — beside the P it was
    played at: [(silence, P)]. A fragment the sitting caught as slipped is
    left out: it plays that step again (B-119: measured from the test's own
    tap, stamped before the sitting took the answer, and from the fake's own
    end, the two clocks parted by up to 0.46 s under the lab's load — the
    sitting's resume had not)."""
    out = [on for on, _, _ in r.fake.output(after)]
    frags = [f for f in hqp_ab._sitting.fragments if f["anchor"] >= after]
    assert len(out) == len(frags), (out, frags)
    return [(on - f["anchor"], f["silence_s"]) for on, f in zip(out, frags) if not f["slipped"]]


def _before_test(monkeypatch, fn):
    """`fn(sitting)` once the warm-up after the choice is over, before the
    test's first step: where a test changes the fake by what was measured."""
    for name in ("_test_pair", "_test_chain"):
        real = getattr(hqp_ab.Sitting, name)
        monkeypatch.setattr(hqp_ab.Sitting, name, lambda self, real=real: (fn(self), real(self))[1])


def _put_backs_over():
    """Every put-back of a sitting cut short has ended: nothing more of one
    can reach HQPlayer."""
    for t in threading.enumerate():
        if t.name == "hqp-ab-recover":
            t.join(10)
            assert not t.is_alive(), "a put-back did not end"


def _said(gaps):
    return ", ".join(f"{g:.3f} (P {p:.2f})" for g, p in gaps)


def _p(*names, ref=None):
    """The P a step playing `names` (compared with `ref`) gets from the
    sitting's timings now."""
    s = hqp_ab._sitting
    return S.silence([s.timings[n] for n in names], s.lead_s,
                     s.timings[ref] if ref is not None else None)


# -- the warm-up and the silence (tests 1, 11) ------------------------------------------------

def _chain_gaps(r: Ab, after: float):
    """Each chain fragment since `after` as the fake's output sounded it:
    (the filter's params, its silence from the sitting's anchor, the
    sitting's own reading of it, its own need — from the anchor to its
    PlaylistAdd, then its build, HQPlayer's zeros before the source, the
    cut's lead and its output delay)."""
    s = hqp_ab._sitting
    out = r.fake.output(after)
    frags = [f for f in s.fragments if f["anchor"] >= after]
    assert len(out) == len(frags), (out, frags)
    rows = []
    for (on, _, f), fr in zip(out, frags):
        add = max(a for a in r.fake.adds if a < on)
        rows.append((f, on - fr["anchor"], fr["out_onset"] - fr["anchor"],
                     add - fr["anchor"] + f.b + PRE_S + s.lead_s + f.d))
    return rows


def test_the_chain_plays_each_fragment_as_soon_as_hqplayer_can_its_silence_its_own(ab):
    """The owner, 2026-12-08: Find my filter no longer aligns the silence —
    each fragment starts as soon as HQPlayer can after the sound before it
    is out (no pause, no step-wide P), so two filters that build unalike
    are heard after unequal silences, each its own need; the silence heard
    is kept on the duel and no fragment is a slip."""
    fake = ab.fake
    for i, name in enumerate(TimedHqp.FILTERS):          # every filter builds unlike the others
        fake.params[name] = Params(b=0.05 + 0.3 * i, d=0.3 + 0.1 * i, extra=0.1 * (i % 2))
    before = fake.volume
    hqp_ab.open_sitting("chain")
    v = ab.wait_phase("ready")
    assert v["silence_s"] is None
    ab.begin()
    # the warm-up, after the choice: lowered once for all of it, and back
    vols = [a["value"] for c, a in fake.commands if c == "Volume"]
    assert vols == ["-60.0", str(before)] and fake.volume == before
    for a in ("same", "same", "same", "same", "same", "same"):
        if ab.phase() != "testing":
            break
        ab.answer(a)
    ab.finish()
    rows = _chain_gaps(ab, ab.t_test())
    assert len(rows) >= 4
    said = ", ".join(f"{heard:.3f}/{read:.3f}/{need:.3f}" for _, heard, read, need in rows)
    # what the sitting read is what was heard, and that is the filter's own need
    assert all(abs(read - heard) <= 0.15 for _, heard, read, _ in rows), said
    assert all(-0.01 <= heard - need <= 0.15 for _, heard, _, need in rows), said
    seconds = [heard for _, heard, _, _ in rows[1::2]]       # each after the sound before it
    assert max(seconds) - min(seconds) > 0.5, said             # unequal: no alignment
    assert all(f["resume"] is None and not f["slipped"] for f in hqp_ab._sitting.fragments)
    assert [a["value"] for c, a in fake.commands if c == "Volume"] == vols
    row = ab.q("SELECT ended::text, slipped, silence_s::float FROM hqp_ab_sittings")
    assert row[0][:2] == ("done", 0)
    assert ab.q("SELECT count(*) FROM hqp_ab_slips WHERE NOT warm") == [(0,)]
    # each duel keeps the silence each side was heard after, and no P
    duels = ab.q("SELECT silence_s, gap_first_s::float, gap_second_s::float FROM hqp_ab_duels ORDER BY n")
    assert duels and all(p is None and g1 is not None and g2 is not None for p, g1, g2 in duels)
    assert row[0][2] >= max(max(g1, g2) for _, g1, g2 in duels) - 0.01


def test_a_sitting_on_an_hqplayer_5_is_kept_on_the_row_the_registry_gave_it(ab):
    """HQP5-COMPAT-1 (B-253): an HQPlayer 5 — no LibraryGetHash — is
    registered as a 6 is, and a comparison by ear on it is kept on that row,
    under its engine. Its Status here gives the output delay a sitting times
    its fragments by (the next test: one that gives none)."""
    import hqp_library
    fake = ab.fake.as_5(readings=True)
    ab.q("DELETE FROM hqp_endpoints RETURNING id")
    ep = hqp_library.register("127.0.0.1", fake.port)
    assert ep is not None
    ab.mgr.active.endpoint_forgotten()
    hqp_ab.open_sitting("pair", "sinc-M")
    ab.wait_phase("ready")
    ab.begin()
    for a in ("same", "same", "same", "same", "same", "same"):
        if ab.phase() != "testing":
            break
        ab.answer(a)
    ab.wait_phase("result", "ended")
    assert ab.q("SELECT hqp_endpoint_id, engine FROM hqp_ab_sittings") == [(ep["id"], "5.36.3")]
    assert not {c for c, _ in fake.commands} & {"LibraryGetHash", "GetJunkFilters", "SetJunkFilter"}


def test_a_sitting_on_an_hqplayer_5_that_gives_no_output_delay_ends_in_words(ab):
    """A sitting times its fragments by HQPlayer's output delay: on an
    HQPlayer whose Status gives none it ends saying so — a refusal in words
    on its row's screen, never an error, the row registered all the same."""
    import hqp_library
    fake = ab.fake.as_5()
    ab.q("DELETE FROM hqp_endpoints RETURNING id")
    assert hqp_library.register("127.0.0.1", fake.port) is not None
    ab.mgr.active.endpoint_forgotten()
    hqp_ab.open_sitting("pair", "sinc-M")
    ab.begin()
    v = ab.wait_phase("ended")
    assert "output delay" in str(v.get("note")), v


def test_a_build_slower_than_its_warm_up_plays_on_and_its_pair_round_is_not_counted(ab, monkeypatch):
    """AB-3: a pause that lands after its resume was due is resumed at once —
    the round is never played again — its silence long by the lateness and
    kept on the duel; the pair's round is answered and kept uncounted, said
    so, its order heard again first, and the later steps' P grown."""
    fake = ab.fake
    hqp_ab.open_sitting("pair", "sinc-M")
    s = hqp_ab._sitting
    read = []

    def slower(s):
        read.append(_p(s.yours, "sinc-M"))
        fake.params["sinc-M"] = Params(b=read[0] + 0.5)      # its pause lands after its resume was due
    _before_test(monkeypatch, slower)
    ab.begin()
    p = read[0]
    ab.answer("1")
    assert ab.wait(lambda: (hqp_ab.view().get("say") or {}).get("line") == hqp_ab.UNEVEN, 30)
    assert len(s.fragments) <= 3                       # round 1's two, nothing played again
    ab.answer("same")
    ab.answer("same")
    v = ab.wait_phase("result")
    rows = ab.q("SELECT slipped, silence_s::float FROM hqp_ab_sittings")
    assert rows[0][0] == 1 and rows[0][1] > p
    duels = ab.q("SELECT first_name, second_name, counted, silence_s::float, gap_first_s::float, "
                 "gap_second_s::float FROM hqp_ab_duels ORDER BY n")
    assert [d[2] for d in duels] == [False, True, True]
    assert duels[1][:2] == duels[0][:2]                # its order heard again first
    late = duels[0][4] if duels[0][0] == "sinc-M" else duels[0][5]
    assert late > duels[0][3] + 0.3                    # heard after a longer silence, as it was
    assert len(s.fragments) == 6
    assert v["result"]["uneven"] == "1 round not counted: the pauses came out uneven."


def test_a_pause_landing_late_moves_the_resume_and_never_the_sound(ab, monkeypatch):
    """The sitting's thread woken late on a fragment's first frame: its pause,
    sent at Play's answer, held before the source all the same (§13 Q7), and
    the resume, timed from the later of that and the first frame, keeps the
    silence."""
    real = hqp_ab.Sitting._wait
    late = []

    def woken_late(self, pred, limit, what):
        got = real(self, pred, limit, what)
        if what == "frame of the passage" and self.phase == "testing" and len(late) < 2:
            late.append(what)
            ab.clock.sleep(0.15)    # the lead played on further
        return got
    monkeypatch.setattr(hqp_ab.Sitting, "_wait", woken_late)
    monkeypatch.setattr(S, "MARGIN_S", 0.4)     # the late wake well inside it: no slip
    hqp_ab.open_sitting("pair", "ext2")
    ab.begin()
    for a in ("1", "2"):
        if ab.phase() != "testing":
            break
        ab.answer(a)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    gaps = _silences(ab, ab.t_test())
    assert len(late) == 2, _said(gaps)
    # timed from the warm-up's pause, each late one would be 0.15 s short
    assert all(abs(g - at) <= 0.08 for g, at in gaps), _said(gaps)


def test_a_slow_build_falls_inside_the_silence_and_the_pair_hears_it_equal(ab):
    """§9 test 1's slow side: a filter that takes 1.2 s from Play to its
    first frame (an SDM build's place) against one that takes 0.05 s — the
    build is paid in the paused lead, so both sides get the same silence."""
    fake = ab.fake
    fake.params["ext2"] = Params(b=1.2, d=0.6, rl=0.04)
    hqp_ab.open_sitting("pair", "ext2")
    ab.begin()
    for a in ("1", "2", "1", "2"):
        if ab.phase() != "testing":
            break
        ab.answer(a)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    gaps = _silences(ab, ab.t_test())
    assert len(gaps) >= 6, _said(gaps)
    assert all(abs(g - at) <= 0.15 for g, at in gaps), _said(gaps)


# -- AB-2: the silence per step, the 10 s cap, the pause's true position -------------------

def _run_pair(ab, answers=("1", "2")):
    """The pair started and answered, then stopped: when its test began."""
    ab.begin()
    for a in answers:
        if ab.phase() != "testing":
            break
        ab.answer(a)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    return ab.t_test()


def test_a_second_tried_and_changed_stretches_no_round(ab):
    """B-131: P per step from its own filters — a slow second the person
    chose and then changed keeps no round waiting; since AB-5 it never
    plays at all: only what the choice at Start plays is warmed."""
    ab.fake.params["sinc-M"] = Params(b=1.5)
    hqp_ab.open_sitting("pair", "sinc-M")
    ab.wait_phase("ready")
    hqp_ab.command("form", form="pair", second="ext2")
    assert ab.wait(lambda: hqp_ab.view()["second"] == "ext2" and hqp_ab.view()["phase"] == "ready", 60)
    s = hqp_ab._sitting
    gaps = _silences(ab, _run_pair(ab))
    assert gaps, _said(gaps)
    assert "sinc-M" not in s.timings and ab.fake.FILTERS.index("sinc-M") not in {x1 for _, _, x1 in ab.fake.sets}
    assert all(at < 1.5 for _, at in gaps), _said(gaps)
    assert all(abs(g - at) <= 0.15 for g, at in gaps), _said(gaps)
    assert all(p < 1.5 for (p,) in ab.q("SELECT silence_s::float FROM hqp_ab_duels"))


def test_a_slow_probe_lengthens_only_the_silence_before_it(ab):
    """B-131 in the chain, unaligned since 2026-12-08: a candidate that
    builds 0.8 s against 0.05 s is heard after a longer silence, and no
    other fragment waits for it."""
    ab.fake.params["hires"] = Params(b=0.8)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    assert "hires" in hqp_ab._sitting.pool
    ab.begin()
    for _ in range(S.CHAIN_STEPS):
        if ab.phase() != "testing":
            break
        ab.answer("same")
    ab.finish()
    # like against like: a step's first fragment follows the tap, its second
    # the sound before it — the slow one against the others heard in its place
    rows = ab.q("SELECT first_name, second_name, second_first, gap_first_s::float, gap_second_s::float "
                "FROM hqp_ab_duels ORDER BY n")
    heard = [(name, place, gap) for ref, probe, probe_first, g_ref, g_probe in rows
             for name, place, gap in ((probe, 0 if probe_first else 1, g_probe),
                                      (ref, 1 if probe_first else 0, g_ref))]
    slow = [(place, gap) for name, place, gap in heard if name == "hires"]
    assert slow, rows                           # the search's order is its own: the same each run
    for place, gap in slow:
        others = [g for name, at, g in heard if name != "hires" and at == place]
        assert others and gap > max(others) + 0.5, heard


def test_a_candidate_over_the_start_cap_leaves_with_its_reason(ab, monkeypatch):
    """B-131: a probe whose start (Play to its first frame, the build in it)
    is over START_MAX_S leaves the sitting with its reason; the rest goes on."""
    monkeypatch.setattr(S, "START_MAX_S", 0.8)
    ab.fake.params["hires"] = Params(b=1.0)
    hqp_ab.open_sitting("chain")
    v = ab.begin(go=False)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped"
    assert "hires" not in s.pool and "hires" not in s.search.pool and "hires" not in s.timings
    why = {r["name"]: r["why"] for r in v["chain"]["left_out"]}
    assert why["hires"] == "Takes too long to start here to compare it"
    # said once, before the first step, and the rest goes on at his tap
    assert v["dropped"] == [{"name": "hires", "why": why["hires"], "speed": None, "line": None}]
    assert v["own_slow"] is None
    hqp_ab.command("go")
    ab.wait_phase("testing")


def test_the_pairs_second_over_the_cap_is_cleared_with_its_reason(ab, monkeypatch):
    monkeypatch.setattr(S, "START_MAX_S", 0.8)
    ab.fake.params["sinc-M"] = Params(b=1.0)
    hqp_ab.open_sitting("pair", "sinc-M")
    v = ab.begin()
    # refused after the choice, naming it and why: the first screen again
    assert v["phase"] == "ready" and v["second"] is None
    assert v["say"]["line"] == ("sinc-M cannot be compared here: takes too long to start here to compare it. "
                                "Choose another.")
    assert "sinc-M" in {r["name"] for r in v["seconds"]["left_out"]}


def test_their_own_filter_over_the_cap_keeps_the_sitting_and_says_its_pauses_are_long(ab, monkeypatch):
    monkeypatch.setattr(S, "START_MAX_S", 0.8)
    ab.fake.params["xla"] = Params(b=1.0)          # theirs: slot 0
    hqp_ab.open_sitting("pair", "ext2")
    t0 = _run_pair(ab)
    v = hqp_ab.view()
    assert v["second"] == "ext2"
    assert v["own_slow"] is not None and v["own_slow"] >= 0.9
    gaps = _silences(ab, t0)
    assert gaps and all(at > 1.0 + S.LEAD_MIN_S for _, at in gaps), _said(gaps)
    assert all(abs(g - at) <= 0.15 for g, at in gaps), _said(gaps)


def _needs(s, name):
    return search_need(s, s.timings[s.yours], s.timings[name])


def search_need(s, a, b):
    return S.need(a, b, s.form, s.lead_s)


def test_a_candidate_whose_pause_beside_theirs_passes_the_bound_leaves_with_its_reason(ab, monkeypatch):
    """AB-3 § 0.19 (the design session, 2026-12-09): a candidate whose
    silence with their filter, read from the warm-up, is over SILENCE_MAX_S
    leaves the sitting, with the pause in its reason; the rest goes on."""
    monkeypatch.setattr(S, "SILENCE_MAX_S", 2.5)
    ab.fake.params["hires"] = Params(d=2.5)
    hqp_ab.open_sitting("chain")
    v = ab.begin(go=False)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped" and [d["name"] for d in v["dropped"]] == ["hires"]
    assert "hires" not in s.pool and "hires" not in s.search.pool and "hires" not in s.timings
    why = {r["name"]: r["why"] for r in v["chain"]["left_out"]}
    assert why["hires"].startswith("Its delay here makes the pause "), why
    assert why["hires"].endswith(" s: too long to compare by ear"), why
    assert float(why["hires"].split("pause ")[1].split(" s")[0]) > 2.5, why
    assert s.pool and all(_needs(s, n) <= 2.5 for n in s.pool), {n: _needs(s, n) for n in s.pool}
    assert v["own_long"] is None


def test_the_pairs_second_over_the_pause_bound_is_cleared_with_its_reason(ab, monkeypatch):
    monkeypatch.setattr(S, "SILENCE_MAX_S", 3.0)
    ab.fake.params["sinc-M"] = Params(d=2.5)
    hqp_ab.open_sitting("pair", "sinc-M")
    v = ab.begin()
    assert v["phase"] == "ready" and v["second"] is None
    assert v["say"]["line"].startswith("sinc-M cannot be compared here: its delay here makes the pause "), v["say"]
    assert v["say"]["line"].endswith(" s: too long to compare by ear. Choose another."), v["say"]
    assert "sinc-M" in {r["name"] for r in v["seconds"]["left_out"]}


def test_their_own_filter_over_the_pause_bound_keeps_the_sitting_and_says_so(ab, monkeypatch):
    """Their filter's own need over the bound: the sitting goes on and says
    so up front (`own_long`); a candidate is then held to the bound by its
    own need alone — beside theirs every one would pass it."""
    monkeypatch.setattr(S, "SILENCE_MAX_S", 2.5)
    ab.fake.params["xla"] = Params(d=2.5)          # theirs: slot 0
    ab.fake.params["hires"] = Params(d=2.5)
    hqp_ab.open_sitting("chain")
    v = ab.begin(go=False)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped"
    assert v["own_long"] is not None and v["own_long"] > 2.5
    assert "hires" not in s.pool
    assert s.pool and all(search_need(s, s.timings[n], s.timings[n]) <= 2.5 for n in s.pool)


def test_a_second_left_for_the_pairs_pause_stays_in_the_chain_its_need_there_within(ab, monkeypatch):
    """Review round 1, M1: the bound is read in the form that asked — a
    second out of the pair (two of its resumes and ends in a round) is the
    chain's when its need there is within; asked for again as the pair's
    second, the refusal says its pause (M2)."""
    monkeypatch.setattr(S, "SILENCE_MAX_S", 3.6)
    ab.fake.params["sinc-M"] = Params(d=2.5)
    hqp_ab.open_sitting("pair", "sinc-M")
    v = ab.begin()
    s = hqp_ab._sitting
    assert v["second"] is None and "sinc-M" in {r["name"] for r in v["seconds"]["left_out"]}
    hqp_ab.command("form", form="chain")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "chain" and hqp_ab.view()["phase"] == "ready", 60)
    assert "sinc-M" in s.pool
    hqp_ab.command("form", form="pair", second="sinc-M")
    said = "sinc-M cannot be compared here: its delay here makes the pause "
    assert ab.wait(lambda: (hqp_ab.view()["say"] or {}).get("line", "").startswith(said), 60), hqp_ab.view()["say"]
    assert float(hqp_ab.view()["say"]["line"][len(said):].split(" s")[0]) > 3.6, hqp_ab.view()["say"]


def test_their_filters_slow_first_play_is_measured_again_after_another(ab, monkeypatch):
    """§3.2, Q2: the warm-up's first play follows whatever HQPlayer held —
    a build across rate families no fragment pays. Over the cap, their
    start is taken again after another filter's play."""
    monkeypatch.setattr(S, "START_MAX_S", 0.8)
    fake = ab.fake
    real = fake._play
    first = []

    def slow_first(now):
        _, kind, _, _, _ = fake._now_seg(now)
        if kind in ("off", "tail") and not first:
            first.append(now)
            fake.params["xla"] = Params(b=1.2)
            real(now)
            fake.params["xla"] = Params()
            return
        real(now)
    fake._play = slow_first
    hqp_ab.open_sitting("pair", "ext2")
    ab.begin()
    v = hqp_ab.view()
    s = hqp_ab._sitting
    assert first and v["own_slow"] is None, s.timings
    assert s.timings[s.yours].start < 0.8
    # played again: theirs, ext2, theirs
    assert v["warm"]["of"] == 3


def _held_at_the_first_frame(ab, monkeypatch, times=2, hold=0.15):
    """F12 as HQP-BENCH-63 §14.5 saw it under load, made exact (B-119's
    method): the sitting's thread woken late on a test fragment's first frame
    AND the meter's reader held there — the frames wait in the kernel's
    buffer, then come in one late read: the reader is held a burst longer
    than the sitting, so the burst due meanwhile is that read (held `hold`
    alone, shorter than a burst, it was late for none). The first `times`
    test fragments, each thread counting its own: read off one list, the
    reader's count raced the sitting's append."""
    held, reads_held = [], []
    real_wait = hqp_ab.Sitting._wait

    def late_wait(self, pred, limit, what):
        got = real_wait(self, pred, limit, what)
        if what == "frame of the passage" and self.phase == "testing" and len(held) < times:
            held.append(ab.clock.monotonic())
            ab.clock.sleep(hold)
        return got
    monkeypatch.setattr(hqp_ab.Sitting, "_wait", late_wait)
    real_read = hqp_ab.Sitting._on_read

    def held_read(self, at, hop, levels):
        first = not self._reads
        real_read(self, at, hop, levels)
        if first and self.phase == "testing" and len(reads_held) < times:
            reads_held.append(at)
            ab.clock.sleep(hold + BURST)      # on the meter's thread: the reads behind it wait
    monkeypatch.setattr(hqp_ab.Sitting, "_on_read", held_read)
    return held


def test_a_sitting_and_reader_held_at_the_first_frame_move_no_silence(ab, monkeypatch):
    """F12 (§13 Q7): the Pause goes out at Play's answer, so it takes hold
    before the source whatever the sitting's thread and the meter's reader
    then do — no silence short or long, no slip. At the first frame (the
    trigger before) a pause sent that late takes hold inside the lead."""
    held = _held_at_the_first_frame(ab, monkeypatch)
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    gaps = _silences(ab, _run_pair(ab))
    assert len(held) == 2
    assert hqp_ab._sitting.slipped == 0, _said(gaps)
    assert all(abs(g - at) <= 0.08 for g, at in gaps), _said(gaps)
    # the pause took hold at the lead's start: every pause segment at position 0
    assert {round(pos, 6) for _, kind, pos, _, _ in ab.fake.seg if kind == "pause"} == {0.0}


def test_a_pause_whose_answer_a_build_holds_still_holds_before_the_source(ab):
    """The lab saw HQPlayer's answer to a Pause sent during a build come up
    to 4.2 s later (7 of 32): the pause still held at position 0, and the
    resume waits for both the answer and the build's end."""
    ab.fake.params["ext2"] = Params(b=0.6, hold_pause=True)
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    gaps = _silences(ab, _run_pair(ab))
    assert gaps and all(abs(g - at) <= 0.15 for g, at in gaps), _said(gaps)


def test_a_pause_taking_hold_inside_the_lead_ends_the_sitting_said_by_the_mark(ab):
    """§13 Q8, AB-3: a marked frame before the resume — the pause took hold
    inside the lead — is a slip counted with its cause, and ends the sitting
    in words: its timing cannot be kept. Answers given before it stand —
    and show, since AB-5, as a Stop's do, with why it ended."""
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    ab.begin()
    ab.answer("1")
    once = _late_pause_once(ab, 0.1)
    v = ab.wait_phase("result", "ended", timeout=90)
    causes = [c for (c,) in ab.q("SELECT cause::text FROM hqp_ab_slips ORDER BY n")]
    assert once and causes == ["mark"], causes
    assert v["ended"] == "failed" and v["note"] == hqp_ab.HELD_THEN_NOT
    assert v["phase"] == "result" and v["result"]["form"] == "pair"
    assert v["say"]["line"] == hqp_ab.HELD_THEN_NOT          # a whole sentence of its own
    assert ab.q("SELECT count(*), max(slipped) FROM hqp_ab_duels, hqp_ab_sittings") == [(1, 1)]


def test_a_hqplayer_whose_pause_never_holds_before_the_source_stops_in_words(ab):
    """§13 Q8's addition: on a HQPlayer where every pause takes hold inside
    the lead, the test's first fragment slips by the mark and the sitting
    stops in words blaming HQPlayer — no filter left out as late. (The
    warm-up resumes at once, before the source is due: only the test's
    fragments can see it.)"""
    for n in TimedHqp.FILTERS:
        ab.fake.params[n] = Params(pause_late=0.1)
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    ab.begin()
    v = ab.wait_phase("ended", timeout=90)
    assert v["ended"] == "failed" and v["note"] == hqp_ab.NEVER_HOLDS
    assert "late" not in hqp_ab._sitting.screened.left_out
    assert ab.q("SELECT count(*), bool_and(NOT warm), min(cause::text), max(cause::text) FROM hqp_ab_slips") == [
        (1, True, "mark", "mark")]
    assert ab.q("SELECT count(*) FROM hqp_ab_duels")[0][0] == 0


def test_a_passage_that_starts_in_digital_silence_or_dither_holds_and_sounds(ab):
    """Review round 1, H1 and M3: the passage's own digital silence after the
    lead is never taken for a pause held inside it, and a dithered quiet
    start (16-bit TPDF, bins ~1.3e-6) is sound, not the mark."""
    for head in ("z", "q"):
        ab.fake.quiet_head = (head, 0.2)
        hqp_ab.open_sitting("pair", "ext2")
        ab.wait_phase("ready")
        gaps = _silences(ab, _run_pair(ab))
        assert hqp_ab.view()["phase"] == "result" and gaps, (head, hqp_ab.view()["note"])
        # never a pause held in the lead, nor the music before the resume
        causes = [c for (c,) in ab.q("SELECT cause::text FROM hqp_ab_slips WHERE sitting_id = %s",
                                       hqp_ab._sitting.row)]
        assert causes == [], (head, causes)
        assert all(abs(g - at) <= 0.15 for g, at in gaps), (head, _said(gaps))
        hqp_ab.close()


def test_a_warm_up_after_a_filter_at_another_rate_settles_on_theirs_first(ab, monkeypatch):
    """Review round 1, M4: a play after one at another output rate would pay
    the switch back in its start — their filter plays once between,
    unmeasured, so nothing after is left out as slow or measured long."""
    monkeypatch.setattr(S, "START_MAX_S", 0.8)
    fake = ab.fake
    fake.params["ringy"] = Params(rate=768000)
    real = fake._play
    last = []

    def switch_back(now):
        _, kind, _, _, _ = fake._now_seg(now)
        if kind in ("off", "tail"):
            f = fake._running()
            back = bool(last) and last[-1] != f.rate
            last.append(f.rate)
            if back:                              # a rate change paid at this Play
                fake.params[fake.FILTERS[fake.slots["x1"]]] = Params(**{**f.__dict__, "b": 1.0})
                real(now)
                fake.params[fake.FILTERS[fake.slots["x1"]]] = f
                return
        real(now)
    fake._play = switch_back
    hqp_ab.open_sitting("chain")
    v = ab.begin(go=False)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped" and [d["name"] for d in v["dropped"]] == ["ringy"]
    assert "ringy" not in s.pool and s.left_rates.get("ringy") == 768000
    assert "long_start" not in s.screened.left_out, s.screened.left_out
    assert all(t.start < 0.8 for t in s.timings.values()), s.timings
    assert v["own_slow"] is None


def _late_pause_once(ab, late):
    """The next test fragment's pause takes hold `late` s into the source."""
    fake = ab.fake
    once = []
    real = fake._pause

    def late_once(now):
        _, kind, _, f, _ = fake._now_seg(now)
        if kind in ("build", "preroll") and not once and hqp_ab._sitting.phase == "testing":
            once.append(now)
            f2 = Params(**{**f.__dict__, "pause_late": late})
            fake.seg = [x if x[3] is not f else (x[0], x[1], x[2], f2, x[4]) for x in fake.seg]
        real(now)
    fake._pause = late_once
    return once


def test_a_pause_that_does_not_hold_is_stopped_at_its_first_frame_not_heard_through(ab, monkeypatch):
    """Review round 2, M1: a pause that did not hold before the source — here
    it would take hold only in the music — is seen at the first frame of the
    source the meter shows during the silence (the lead's mark), and the
    fragment is stopped then: its music never reaches the output, nor plays
    through the silence to its resume."""
    monkeypatch.setattr(S, "MARGIN_S", 1.5)               # a silence long enough to tell
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    fake = ab.fake
    stops = []
    real_stop = fake._stop
    fake._stop = lambda now: (stops.append(now), real_stop(now))[1]
    t0 = ab.clock.monotonic()
    once = _late_pause_once(ab, S.LEAD_MIN_S + 0.1)       # past the lead: in the music
    _run_pair(ab)
    assert once and ab.q("SELECT cause::text FROM hqp_ab_slips WHERE NOT warm") == [("mark",)]
    source = once[0] + Params().b + PRE_S                  # when that fragment's source began
    # stopped before the music would have left HQPlayer, and before anything
    # of that fragment was heard
    assert any(once[0] < t < source + S.LEAD_MIN_S for t in stops), (once, stops, source)
    heard = [(on, off) for on, off, _ in fake.output(t0) if once[0] < on < source + S.LEAD_MIN_S + 1.0]
    assert heard == [], heard


def test_the_track_s_own_channels_are_what_the_screen_reads_speeds_by(ab, monkeypatch, tmp_path):
    """Review round 3: the speeds measured here are by source channels — the
    queue's entry read from the database carries a 5.1 file's six, and the
    screen asks for the speeds of six."""
    from playback.queue import QueueItem
    from playback import hqp_load
    song = tmp_path / "six.flac"
    song.write_bytes(b"fLaC")
    with ab.conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (gen_random_uuid(), 'Six') RETURNING id")
        track = cur.fetchone()[0]
        cur.execute("INSERT INTO albums (id, title) VALUES (gen_random_uuid(), 'Six') RETURNING id")
        album = cur.fetchone()[0]
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                    (album, str(tmp_path)))
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, sample_rate, "
                    "bit_depth, channels, duration_seconds) VALUES (%s, %s, %s, 'FLAC', 44100, 24, 6, 120) "
                    "RETURNING id", (track, cur.fetchone()[0], str(song)))
        mf = cur.fetchone()[0]
    ab.conn.commit()

    class M:
        latest_status = {"track_index": 1}
        spot = staticmethod(lambda: None)

        class queue:
            @staticmethod
            def item_at(i):
                return QueueItem(track_id=str(track), media_file_id=mf,
                                 source={"kind": "file", "path": str(song), "format": "FLAC"})
    got = _REAL_TRACK(M)
    assert got["channels"] == 6 and got["rate"] == 44100
    asked = []
    real = hqp_load.headroom
    monkeypatch.setattr(hqp_load, "headroom", lambda ctx, **kw: (asked.append(kw), real(ctx, **kw))[1])
    monkeypatch.setattr(hqp_ab, "_track", lambda mgr: {**got, "title": "Six", "artist": "A"})
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    assert asked and all(kw.get("src_channels") == 6 for kw in asked), asked


def test_a_pause_hqplayer_refuses_ends_the_sitting_in_words(ab):
    ab.fake.refuse_pause = True
    hqp_ab.open_sitting("pair", "ext2")
    ab.begin()
    v = ab.wait_phase("ended", timeout=60)
    assert v["ended"] == "failed" and v["note"] == "HQPlayer refused to pause the passage (not now)", v["note"]


def test_the_chains_step_names_no_filter_and_nothing_is_said_or_written_on_a_pick(ab):
    """AB-5 (the owner, 2026-12-10): Find my filter is blind. A step's view
    carries A and B — no filter's name, nothing of which side is his — in an
    order drawn per step; "Play both" plays them in that order again; a pick
    says nothing, and what a crash would put back stays his own (the row's
    `champion`). The step's number counts every step played, the focus check
    like any other (review round 1: a number that stood still on a check
    said the last answer was for the one to beat)."""
    fake = ab.fake
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    s = hqp_ab._sitting
    names = set(TimedHqp.FILTERS)
    firsts, kinds, ns = [], [], []
    for a in ("better", "same", "worse", "worse", "better", "same"):
        if ab.phase() != "testing":
            break
        _answerable(ab)
        v = hqp_ab.view()
        st = v["step"]
        assert set(st) == {"n", "answerable", "replay", "labels"} and st["labels"] == ["A", "B"]
        assert v["say"] is None and v["result"] is None
        assert ab.q("SELECT champion FROM hqp_ab_sittings") == [("xla",)]
        ns.append(st["n"])
        assert not names & {str(x) for x in (v["sounding"] or {}).values()}
        step = s.chain.pending
        assert set(step.plays) == {step.ref, step.name} and step.ref == s.chain.champion
        kinds.append(step.kind)
        firsts.append(step.plays[0] == step.ref)
        if len(kinds) == 1:
            n, sets = len(s.fragments), len(fake.sets)
            hqp_ab.command("replay", side="both")
            _answerable(ab)
            # "Play both": the same two, in the same order
            assert len(s.fragments) == n + 2
            assert [fake.FILTERS[x1] for _, _, x1 in fake.sets[sets:]] == list(step.plays)
        ab.answer(a)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    # after "worse" the same two again (the focus check); every other step a new candidate
    assert kinds[:5] == ["next", "next", "next", "check", "next"], kinds
    assert ns == list(range(1, len(ns) + 1)), ns
    duels = ab.q("SELECT first_name, second_name, second_first, check_step FROM hqp_ab_duels ORDER BY n")
    # by role, whatever the order heard: the one to beat, then the candidate
    assert [d[2] for d in duels] == [not f for f in firsts[:len(duels)]]
    assert duels[0][0] == "xla" and duels[3][:2] == duels[2][:2] and duels[3][3]
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.FILTERS[fake.slots["x1"]] == "xla"


def test_a_slow_build_s_slip_is_recorded_as_late_and_a_resume_that_moved_as_the_check(ab, monkeypatch):
    """§13 Q9: each slip says what read it — a build slower than its warm-up
    ('late'), a resume's way to the output that changed ('check')."""
    hqp_ab.open_sitting("pair", "sinc-M")
    ab.wait_phase("ready")
    s = hqp_ab._sitting

    def changed(s):
        ab.fake.params["sinc-M"] = Params(b=_p(s.yours, "sinc-M") + 0.5)
        ab.fake.params[s.yours] = Params(rl=0.4)
    _before_test(monkeypatch, changed)
    _run_pair(ab, ("1", "same", "same"))
    # one each — which came first is the first round's draw — both played
    # on, the round uncounted: the sitting went on to its result
    slips = ab.q("SELECT filter, cause::text, warm FROM hqp_ab_slips")
    assert sorted(slips) == sorted([("sinc-M", "late", False), (s.yours, "check", False)]), slips
    assert hqp_ab.view()["phase"] == "result" and ab.q("SELECT count(*) FROM hqp_ab_duels")[0][0] == 3


def test_the_app_stopping_mid_sitting_puts_hqplayer_back(ab):
    fake = ab.fake
    before = fake.volume
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    hqp_ab.shutdown(20)
    assert not hqp_ab.running()
    assert fake.FILTERS[fake.slots["x1"]] == "xla" and fake.volume == before
    assert ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("failed", False)]


def test_the_app_stopping_after_a_no_difference_swap_puts_his_own_filter_back(ab):
    """Review round 2 (AB-4 item 4): his filter replaced on "no difference"
    alone, then the app stopped — the lighter one stayed in HQPlayer, and
    the row named it for a put-back after a crash. However the sitting
    ends, his own comes back unless he took the lighter one at the end."""
    for n in TimedHqp.FILTERS:
        ab.speeds[n] = {"class": "ok", "speed": 2.0 if n == "xla" else 5.0}
    fake = ab.fake
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    ab.answer("same")
    assert ab.wait(lambda: hqp_ab._sitting.chain.champion != "xla", 60)
    assert ab.q("SELECT champion FROM hqp_ab_sittings") == [("xla",)]
    hqp_ab.shutdown(20)
    assert fake.FILTERS[fake.slots["x1"]] == "xla"
    assert ab.q("SELECT ended::text, owed, champion FROM hqp_ab_sittings") == [("failed", False, "xla")]


def test_auto_hqplayer_will_not_take_back_twice_is_left_to_the_person_and_said(ab):
    """Review round 2 (AB-4 item 5): HQPlayer answering SetRate and staying
    at the rate the sitting set kept the row owed at every answer, and no
    comparison could open. The same two refusals as a filter's close it,
    the notice naming the output rate."""
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion,
                                                    set_rate, before_rate)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'hires', 1, 0)""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("hires")
    fake.volume = -10.0
    fake.auto, fake.rate_index, fake.rate_stuck = True, 1, True
    tries = []

    def again():
        tries.append("again")
        hqp_ab.recover(ab.endpoint_id, hl.selected(), again=again)
    hqp_ab.recover(ab.endpoint_id, hl.selected(), again=again)
    assert _wait(lambda: ab.q("SELECT ended::text, owed, refused_rate FROM hqp_ab_sittings")
                 == [("left", False, True)], 10)
    _put_backs_over()
    assert len(tries) == 1 and hqp_ab.owed(ab.endpoint_id) is None
    notice = hqp_ab.refused_notice()
    assert notice["data"]["rate"] is True and notice["data"]["filter"] is None


def test_the_track_the_person_was_hearing_tails_out_before_the_warm_up(ab):
    """Review round 1, H1: the person taps Compare while listening. HQPlayer
    sends all-zero frames through its output delay after the Stop; taken
    for the first warm-up play's own, they would pause it before it began."""
    fake = ab.fake
    assert _wait(lambda: fake.playlist, 10)                 # the queue mirrored at the attach
    with fake._lock:
        now = ab.clock.monotonic()
        f = Params(d=1.5, extra=1.0)
        fake.entry = (fake.playlist[0], 0.0, 300.0)
        fake.stream0 = now
        fake.seg.append((now, "play", 10.0, f, fake.entry))
        fake._ends(now, 10.0, f)
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    ab.begin()
    s = hqp_ab._sitting
    assert ab.phase() == "testing" and s.slipped == 0 and s.lead_s < 0.8, (s.lead_s, s.timings)
    assert ab.q("SELECT count(*) FROM hqp_ab_slips") == [(0,)]


def test_a_pair_switched_to_find_my_filter_leaves_out_one_at_another_rate(ab):
    """Review round 1, M2: the chain's pool chosen from a pair loses a
    filter at another output rate, whichever form asked. The switch cuts the
    passage with no lead, and its warm-up reads every timing unpaused
    (2026-12-08); back to the pair, the lead returns. Since AB-5 a switch
    plays nothing: the form started is the one warmed up."""
    ab.fake.params["ringy"] = Params(rate=768000)
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    pair_cut, n = s.cut, len(ab.fake.commands)
    hqp_ab.command("form", form="chain")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "chain" and hqp_ab.view()["phase"] == "ready", 60)
    assert s.lead_s == 0.0 and s.cut != pair_cut and s.timings == {}
    assert ab.q("SELECT lead_s::float FROM hqp_ab_sittings") == [(0.0,)]
    hqp_ab.command("form", form="pair", second="ext2")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "pair" and hqp_ab.view()["phase"] == "ready", 60)
    assert s.lead_s == S.LEAD_MIN_S and s.cut == pair_cut
    hqp_ab.command("form", form="chain")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "chain" and hqp_ab.view()["phase"] == "ready", 60)
    assert not [c for c, _ in ab.fake.commands[n:] if c in ("Play", "PlaylistAdd", "SetFilter")]
    v = ab.begin(go=False)
    assert v["phase"] == "dropped" and [d["name"] for d in v["dropped"]] == ["ringy"]
    assert "ringy" not in s.pool and "ringy" not in s.search.pool
    assert set(s.timings) == {s.yours, *s.pool} and all(t.r == 0 for t in s.timings.values())
    assert "Pause" not in [c for c, _ in ab.fake.commands[n:]]
    hqp_ab.command("go")
    ab.wait_phase("testing")
    for a in ("same", "same", "same"):
        if ab.phase() != "testing":
            break
        ab.answer(a)
    v = ab.finish()
    assert v["ended"] in ("done", None) or v["phase"] == "result", v


def test_an_answer_is_taken_once_while_one_is_awaited_and_only_in_its_form(ab):
    """Review round 1, M8: an answer before the step is heard, a second one
    for the same step, and one that is none of A, B and no difference (the
    pair's 1 and 2 before AB-5) are refused."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.command("answer", answer="same")             # the fragments still play
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.command("answer", answer="1")                # the pair's, before AB-5
    assert ab.wait(lambda: (hqp_ab.view().get("step") or {}).get("answerable"), 60)
    hqp_ab.command("answer", answer="same")
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.command("answer", answer="same")             # a second device's, a duplicate
    assert ab.wait(lambda: ab.q("SELECT count(*) FROM hqp_ab_duels")[0][0] == 1, 10)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.q("SELECT count(*) FROM hqp_ab_duels")[0][0] == 1


# -- swaps and put back (tests 6, 13) --------------------------------------------------------------

def test_a_candidate_preferred_reaches_his_slot_only_by_his_tap_at_the_end(ab):
    """AB-5 C4 (the owner, 2026-12-10): nothing is said and nothing written
    on a pick. A Stop leaves his own filter in HQPlayer — the row's put-back
    names it throughout — and the result offers the winner so far, with its
    speed beside his: "Make it my filter" writes the slot, once."""
    fake = ab.fake
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    ab.answer("better")
    s = hqp_ab._sitting
    champ = s.chain.champion
    assert champ != "xla" and hqp_ab.view()["say"] is None
    assert ab.q("SELECT champion FROM hqp_ab_sittings") == [("xla",)]
    hqp_ab.command("stop")
    v = ab.wait_phase("result")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.FILTERS[fake.slots["x1"]] == "xla" and fake.slots["nx"] == 0
    r = v["result"]
    assert (r["picked"], r["make"], r["lighter"]) == (champ, True, False)
    assert r["head"] == f"So far you preferred {champ}."
    assert r["sub"] == "It runs at 2.0× here; yours, xla, at 2.0×."
    assert r["keep_first"]              # C4: cut short, "Keep mine" is the default
    assert ab.q("SELECT ended::text, owed, champion, picked FROM hqp_ab_sittings") == [
        ("stopped", False, "xla", champ)]
    hqp_ab.adopt()
    assert fake.FILTERS[fake.slots["x1"]] == champ and fake.slots["nx"] == 0
    assert hqp_ab.view()["result"]["made"] and not hqp_ab.view()["result"]["make"]
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.adopt()


def test_the_pair_puts_back_his_own_filter_and_the_volume(ab):
    fake = ab.fake
    before = fake.volume
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    hqp_ab.command("learn")
    assert ab.wait(lambda: hqp_ab.view()["learned"] == 1, 30)
    ab.begin()
    ab.answer("2")
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.FILTERS[fake.slots["x1"]] == "xla" and fake.volume == before
    assert ab.q("SELECT ended::text, learn_plays, form::text FROM hqp_ab_sittings") == [("stopped", 1, "pair")]
    # the output came back to the queue
    assert ab.wait(lambda: isinstance(ab.mgr.active, HqpBackend) and ab.mgr.held is None, 10)


def test_a_sitting_the_process_died_in_is_put_back_at_the_next_answer(ab):
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion,
                                                    last_set)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'hires', 'ringy')""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("ringy")       # a candidate, at the warm-up's level
    fake.volume = -60.0
    hqp_ab.recover(ab.endpoint_id, hl.selected())
    assert _wait(lambda: ab.q("SELECT ended::text FROM hqp_ab_sittings")[0][0] == "failed", 10)
    assert fake.FILTERS[fake.slots["x1"]] == "hires" and fake.volume == -10.0


@pytest.mark.parametrize("names_entry", ["status", "playlist", "neither"])
def test_a_sitting_that_died_in_a_speed_play_stops_its_signal_before_the_volume_comes_back(
        ab, monkeypatch, tmp_path, names_entry):
    """Review round 1, M1 (AB-3): a speed play cut short leaves the
    benchmark's 120 s signal playing at the warm-up's level — the put-back
    stops it before the owner's volume comes back; on a build whose Status
    names no entry (HQPlayer 5), by the playlist (review round 2, N3); with
    no entry named either way (PlaylistGet unanswered), stopped all the same
    (round 3, L3)."""
    import dataclasses
    import hqplayer_client
    from playback import hqp_benchmark
    monkeypatch.setattr(hqp_benchmark, "_SIGNAL_DIR", tmp_path)
    if names_entry == "neither":
        monkeypatch.setattr(hqplayer_client.HQPlayerClient, "get_playlist", lambda self: [])
    if names_entry != "status":
        status = hqplayer_client.HQPlayerClient.get_status
        monkeypatch.setattr(hqplayer_client.HQPlayerClient, "get_status",
                            lambda self, *a, **kw: (lambda st: st and replace(st, uri=""))(
                                status(self, *a, **kw)))
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion,
                                                    last_set)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'hires', 'ringy')""", (ab.endpoint_id,))
    uri = hqp_benchmark._signal_uri(hqp_benchmark.ensure_signal(48000))
    with fake._lock:
        fake.playlist = [uri]
        fake.track = 1
        fake.state = int(PlaybackState.PLAYING)
    fake.volume = -60.0
    fake.commands.clear()
    hqp_ab.recover(ab.endpoint_id, hl.selected())
    assert _wait(lambda: ab.q("SELECT ended::text FROM hqp_ab_sittings")[0][0] == "failed", 10)
    sent = [c for c, _ in fake.commands]
    assert "Stop" in sent and sent.index("Stop") < sent.index("Volume"), sent
    assert fake.state == int(PlaybackState.STOPPED) and fake.volume == -10.0


def test_a_put_back_hqplayer_refuses_twice_is_left_to_the_person_and_said_once(ab):
    # AB-1-DESIGN §17: the same refusal twice closes the row as left — no
    # third SetFilter, nothing owed — and one report names what to set:
    # the filter and the volume both, when HQPlayer took neither
    from routers import settings as settings_router
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion,
                                                    last_set)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'hires', 'ringy')""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("ringy")
    fake.volume = -60.0
    fake.refuse, fake.refuse_volume = {"hires"}, True
    tries = []

    def again():                    # the poller's next answer
        tries.append("again")
        hqp_ab.recover(ab.endpoint_id, hl.selected(), again=again)
    hqp_ab.recover(ab.endpoint_id, hl.selected(), again=again)
    assert _wait(lambda: ab.q("SELECT ended::text, owed, refused_filter, refused_volume FROM hqp_ab_sittings")
                 == [("left", False, "hires", -10)], 10)
    hqp_ab.recover(ab.endpoint_id, hl.selected(), again=again)     # nothing owed: nothing sent
    _put_backs_over()
    assert fake.refused == ["volume", "hires", "volume", "hires"] and len(tries) == 1
    assert fake.FILTERS[fake.slots["x1"]] == "ringy"
    notice = hqp_ab.refused_notice()
    assert notice["data"] == {"filter": "hires", "volume": -10.0, "rate": False, "mode": "pcm", "slot": "1x",
                              "hqplayer": "fake"}
    assert "hqplayer.ab_refused" in settings_router._REPORTS      # gone once seen: said once


def test_a_live_put_back_refused_then_refused_at_the_attach_is_left(ab):
    # §17's own path: the sitting's put-back refused (the first), and the
    # attach that takes the output back at the hold's release refused alike
    # (the second) — the row, ended stopped, closes as left
    fake = ab.fake
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    ab.begin()
    _answerable(ab)
    if fake.FILTERS[fake.slots["x1"]] == "xla":             # the round ended on his own:
        ab.answer("same")                                   # the block's other order ends on the candidate
        _answerable(ab)
    assert fake.FILTERS[fake.slots["x1"]] != "xla"          # a candidate in the slot
    fake.refuse = {"xla"}
    hqp_ab.command("stop")
    ab.wait_phase("ended", "result")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert _wait(lambda: ab.q("SELECT ended::text, owed, refused_filter FROM hqp_ab_sittings")
                 == [("left", False, "xla")], 10)
    hqp_ab.recover(ab.endpoint_id, hl.selected())          # nothing owed: nothing sent
    _put_backs_over()
    assert fake.refused == ["xla", "xla"]


def test_a_volume_refused_alike_is_the_same_within_a_reads_step():
    # The live put-back holds HQPlayer's float, the row its NUMERIC(6,2)
    hqp_ab._refusals.pop(-1, None)
    assert not hqp_ab._refused_again(-1, (None, -10.004, False))
    assert hqp_ab._refused_again(-1, (None, -10.0, False))
    assert not hqp_ab._refused_again(-1, ("hires", -10.0, False))
    # the output rate a sitting set, still held (AB-4): a refusal of its own
    assert not hqp_ab._refused_again(-1, ("hires", -10.0, True))
    hqp_ab._refusals.pop(-1, None)


def test_a_put_back_paused_on_the_sittings_own_fragment_is_put_back(ab):
    # The narrow pass's H1: the connection lost past the link's reconnects
    # while HQPlayer paused on the fragment, and HQPlayer then answers PAUSED
    # on it — the sitting's own entry, never another controller's: put back
    fake = ab.fake
    from streaming import service as streaming_service
    proxy = streaming_service.get_proxy()
    token = proxy.register_file("/tmp/ab-fragment.flac", "audio/flac")
    uri = proxy.file_url(token)
    with fake._lock:
        fake.entry = (uri, 0.4, 0.9)
        fake.seg.append((ab.clock.monotonic(), "pause", 0.4, Params(), fake.entry))
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion,
                                                    last_set, ended, ended_at, owed)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'hires', 'ringy', 'stopped', now(), TRUE)""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("ringy")       # the candidate, at the warm-up's level
    fake.volume = -60.0
    assert ab.mgr.active.reads_foreign(ab.mgr.active._link.client.get_status())
    with pytest.raises(hqp_ab.Refused, match="still putting HQPlayer back"):
        hqp_ab.open_sitting("pair", "ext2")
    assert _wait(lambda: ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("stopped", False)], 10)
    assert fake.FILTERS[fake.slots["x1"]] == "hires" and fake.volume == -10.0


def test_two_put_backs_of_one_row_send_one_setfilter_never_a_third(ab):
    # The narrow pass's M1: the live put-back refused (the first), then two
    # recoveries that both read the row owed (the attach's, a door tap's) —
    # the one sends the second and closes the row, the other, its row read
    # before that close, sends nothing
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, champion, last_set, ended, ended_at,
                                                    owed)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               'hires', 'ringy', 'stopped', now(), TRUE)""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("ringy")
    fake.refuse = {"hires"}
    link = hl.selected()
    stale = hqp_ab.owed(ab.endpoint_id)
    hqp_ab._refusals[stale["id"]] = hqp_ab._refusal(          # the live put-back's
        {"filterNx": 0, "filter1x": TimedHqp.FILTERS.index("ringy"), "volume": -10.0},
        (0, TimedHqp.FILTERS.index("hires")), "hires", None, None)
    for _ in range(2):
        hqp_ab._recover(dict(stale), link, lambda: None)
    assert fake.refused == ["hires"]
    assert ab.q("SELECT ended::text, owed, refused_filter FROM hqp_ab_sittings") == [("left", False, "hires")]


def test_another_app_taking_hqplayer_leaves_it_as_it_is_and_names_his_filter_owed_back(ab):
    """AB-4 O6 (the design session, 2026-12-09): another controller took
    HQPlayer after "no difference" let the lighter filter in. Nothing is
    written to it (AB-1 §2.4) — but the row names what it left there, his
    own owed back on his tap, and one report says so."""
    from routers import settings as settings_router
    for n in TimedHqp.FILTERS:
        ab.speeds[n] = {"class": "ok", "speed": 2.0 if n == "xla" else 5.0}
    fake = ab.fake
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    ab.answer("same")
    assert ab.wait(lambda: hqp_ab._sitting.chain.champion != "xla", 60)
    _answerable(ab)                     # the sitting waits: nothing of its own goes to HQPlayer
    with fake._lock:                    # another app plays through HQPlayer
        now = ab.clock.monotonic()
        fake.entry = ("http://another-app.invalid/track.flac", 0.0, 300.0)
        fake.seg.append((now, "play", 0.0, Params(), fake.entry))
    hqp_ab.command("stop")
    ab.wait_phase("ended", "result")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    # what the sitting set last — the lighter one or the step's probe — left as it is
    lighter = fake.FILTERS[fake.slots["x1"]]
    assert lighter != "xla"
    assert ab.q("SELECT ended::text, owed, left_on, champion FROM hqp_ab_sittings") == [
        ("left", False, lighter, "xla")]
    notice = hqp_ab.left_on_notice()
    assert notice["data"] == {"left_on": lighter, "yours": "xla", "slot": "1x", "mode": "pcm", "hqplayer": "fake"}
    assert "hqplayer.ab_left_on" in settings_router._REPORTS


def test_a_dsp_change_from_elsewhere_ends_it_as_left_and_nothing_is_put_back(ab):
    fake = ab.fake
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    fake.slots["x1"] = TimedHqp.FILTERS.index("mp")         # HQPlayer's own window
    hqp_ab.command("learn")
    ab.wait_phase("ended")
    assert hqp_ab.view()["ended"] == "left"
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.FILTERS[fake.slots["x1"]] == "mp"
    assert ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("left", False)]


def test_a_window_change_while_it_waits_is_left_and_its_stop_sends_nothing(ab, monkeypatch):
    # §2.4: the filter or the volume changed in HQPlayer's window while the
    # sheet waits — the Stop that ends the sitting writes nothing over it
    from playback import hqp_benchmark
    fake = ab.fake
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    fake.slots["x1"] = TimedHqp.FILTERS.index("mp")
    fake.volume = -20.0
    sent, real = [], hqp_benchmark._Link.__call__

    def told(self, name, *a, **k):          # the sitting's own connection, not the backend's attach
        sent.append(name)
        return real(self, name, *a, **k)
    monkeypatch.setattr(hqp_benchmark._Link, "__call__", told)
    hqp_ab.command("stop")
    ab.wait_phase("ended")
    assert hqp_ab.view()["ended"] == "left"
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert [n for n in sent if n in ("stop", "set_filter", "set_volume")] == [], sent
    assert fake.FILTERS[fake.slots["x1"]] == "mp" and fake.volume == -20.0
    assert ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("left", False)]


def test_a_sheet_left_from_another_sitting_stops_nothing_of_a_new_one(ab):
    hqp_ab.open_sitting("pair", "ext2")
    v = ab.wait_phase("ready")
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.command("stop", sitting="a sitting before")
    assert hqp_ab.close("a sitting before") == {"phase": "idle"}
    assert hqp_ab.view()["phase"] == "ready"
    hqp_ab.command("stop", sitting=v["key"])
    ab.wait_phase("ended")


def test_a_sitting_still_owed_is_put_back_before_another_reads_yours(ab):
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion,
                                                    last_set)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'hires', 'ringy')""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("ringy")       # the last sitting's candidate, lowered
    fake.volume = -60.0
    with pytest.raises(hqp_ab.Refused, match="still putting HQPlayer back"):
        hqp_ab.open_sitting("pair", "ext2")
    assert _wait(lambda: ab.q("SELECT ended::text FROM hqp_ab_sittings")[0][0] == "failed", 10)
    assert fake.FILTERS[fake.slots["x1"]] == "hires" and fake.volume == -10.0


def test_a_person_s_dsp_change_closes_a_sitting_cut_short_as_left(ab):
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, champion)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'hires')""",
                    (ab.endpoint_id,))
    hqp_ab.left_by_person("127.0.0.1", ab.fake.port)
    assert ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("left", False)]
    assert hqp_ab.owed(ab.endpoint_id) is None


def test_a_database_failing_costs_the_left_record_never_the_persons_change(ab, monkeypatch, caplog):
    # Called beside hqp_benchmark.left_by_person inside the person's DSP
    # change and their switch away: a raise there would undo what they did
    import psycopg2

    def down(*a, **k):
        raise psycopg2.OperationalError("server closed the connection unexpectedly")
    monkeypatch.setattr(hqp_ab, "db_execute", down)
    hqp_ab.left_by_person("127.0.0.1", ab.fake.port)
    assert "not recorded as left" in caplog.text


# -- hidden, no listen, refused (tests 12, 15, 16) ------------------------------------------------

def test_while_it_sits_no_surface_names_a_filter_and_nothing_is_a_listen(ab, monkeypatch):
    from routers import hqplayer as hqp_router
    monkeypatch.setattr(hqp_router, "manager", ab.mgr)
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    state = hqp_router.get_state(dsp=True)
    assert state.get("held") == hqp_ab.LABEL and "state" not in state and "filters" not in state
    assert ab.mgr.held["label"] == "Comparing filters"
    hqp_ab.command("learn")
    assert ab.wait(lambda: hqp_ab.view()["learned"] == 1, 30)
    hqp_ab.close()
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    from playback import tracker
    assert tracker.written(10)
    assert ab.q("SELECT count(*) FROM listening_history")[0][0] == 0


def test_a_filter_at_another_output_rate_is_left_out_with_its_reason(ab):
    ab.fake.params["ringy"] = Params(rate=768000)
    hqp_ab.open_sitting("pair", "ringy")
    ab.wait_phase("ready")
    v = ab.begin()
    assert v["phase"] == "ready" and v["second"] is None
    assert v["say"]["line"] == ("ringy cannot be compared here: it plays at 768 kHz here, and your DAC's "
                                "display would show it. Choose another.")
    assert any(x["name"] == "ringy" and "plays at" in x["why"] for x in v["seconds"]["left_out"])
    # the slot held it last, left out or not: Stop puts the person's own back
    yours = hqp_ab._sitting.yours
    hqp_ab.command("stop")
    ab.wait_phase("ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert hqp_ab.view()["ended"] == "stopped" and ab.fake.FILTERS[ab.fake.slots["x1"]] == yours


def test_a_stop_while_a_candidate_warms_puts_the_persons_filter_back(ab):
    fake = ab.fake
    yours = fake.FILTERS[fake.slots["x1"]]
    before = fake.volume
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    hqp_ab.command("begin")
    # a candidate in the slot, warming: set, not yet measured
    assert ab.wait(lambda: (s := hqp_ab._sitting) is not None and s.set_now not in (None, yours)
                 and s.set_now not in s.timings, 60), hqp_ab.view()
    hqp_ab.command("stop")
    ab.wait_phase("ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert hqp_ab.view()["ended"] == "stopped", hqp_ab.view()
    assert fake.FILTERS[fake.slots["x1"]] == yours and fake.volume == before
    assert ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("stopped", False)]


def test_a_track_from_a_stream_or_the_hqplayers_library_is_refused_in_words():
    from playback.queue import QueueItem
    for src, where in (({"kind": "hqp", "path": "/x.flac", "format": "FLAC", "endpoint": 1},
                        "the HQPlayer's own library"),
                       ({"kind": "proxy", "token": "t"}, "a stream")):
        class M:
            latest_status = {"track_index": 1}
            spot = staticmethod(lambda: None)

            class queue:
                @staticmethod
                def item_at(i):
                    return QueueItem(track_id=None, media_file_id=None, source=src)
        with pytest.raises(hqp_ab.Refused, match=where):
            hqp_ab._track(M)


# -- the record stays home (test 17) --------------------------------------------------------------

def test_no_path_that_leaves_the_node_names_the_record():
    root = BACKEND.parent
    # the share export, the seed, the sync's serve, pull, walk and carry, the
    # diagnostics a warrant collects and their protocol
    paths = ["backend/share.py", "backend/seed_export.py", "backend/seed_import.py",
             "backend/routers/sync.py", "backend/routers/peer_diag.py", "backend/routers/support.py",
             "desktop/p2p/sync_queries.py", "desktop/p2p/sync_server.py", "desktop/p2p/sync_walk.py",
             "desktop/sync_client.py", "desktop/p2p/diag_events.py", "desktop/p2p/diag_protocol.py",
             "desktop/p2p/diag_worker.py", "desktop/diag_bundle.py", "backend/diag_node.py"]
    for rel in paths:
        assert "hqp_ab_" not in (root / rel).read_text(encoding="utf-8"), rel


@pytest.mark.parametrize("bits,layout,ch", [(16, "stereo", 2), (24, "stereo", 2), (16, "mono", 1), (24, "5.1", 6)])
def test_the_fragment_is_the_passage_faded_after_its_lead_of_the_mark(tmp_path, bits, layout, ch):
    """AB-2 F12: the lead is the 24-bit pattern 0, +4, 0, -4 exactly (no
    dither) on every channel, the cut 24-bit whatever the source, its channel
    layout the source's (review round 1, L7), the music its samples."""
    import shutil
    import subprocess
    if shutil.which("ffmpeg") is None:
        pytest.skip("no ffmpeg")
    from streaming import transcode
    src = tmp_path / "tone.flac"
    fmt = ["-sample_fmt", "s16"] if bits == 16 else ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"]
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=1000:sample_rate=44100:duration=5", "-af", f"aformat=channel_layouts={layout}",
                    *fmt, str(src)], check=True)
    old = transcode._CACHE_DIR
    transcode._CACHE_DIR = tmp_path / "cache"
    try:
        out = transcode.flac_fragment_path_for_file(str(src), 1.0, 2.0, lead=1.0, fade=0.02)
    finally:
        transcode._CACHE_DIR = old

    def pcm(path, *args):
        raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *args, "-i", path, "-f", "s32le", "-"],
                             check=True, capture_output=True).stdout
        return np.frombuffer(raw, "<i4").reshape(-1, ch).astype(np.int64)
    x = pcm(out)
    assert len(x) == 3 * 44100
    lead = x[:44100] // 256
    assert (x[:44100] % 256 == 0).all()
    assert (lead == np.tile([0, 4, 0, -4], 44100 // 4 + 1)[:44100, None]).all()
    music = x[44100:]
    source = pcm(str(src), "-ss", "1.0", "-t", "2.0")
    fade = int(0.02 * 44100) + 2
    assert np.array_equal(music[fade:-fade], source[fade:len(music) - fade])
    c = int(np.abs(music).max(axis=0).argmax())                           # a channel the tone is in
    assert abs(music[10, c]) < abs(music[2000:4000, c]).max() / 8          # faded in
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=bits_per_raw_sample,channel_layout",
                            "-of", "csv=p=0", out], capture_output=True, text=True).stdout.strip()
    assert probe.split(",") == ["24", layout] or sorted(probe.split(",")) == sorted(["24", layout])


def test_the_chains_cut_has_no_lead_the_passage_from_its_first_sample(tmp_path):
    """2026-12-08: the chain's cut (_lead: none) is the passage alone, faded
    in over 20 ms from its first sample — nothing before the music."""
    import shutil
    import subprocess
    if shutil.which("ffmpeg") is None:
        pytest.skip("no ffmpeg")
    from streaming import transcode
    src = tmp_path / "tone.flac"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=1000:sample_rate=44100:duration=5", str(src)], check=True)
    old = transcode._CACHE_DIR
    transcode._CACHE_DIR = tmp_path / "cache"
    try:
        out = transcode.flac_fragment_path_for_file(str(src), 1.0, 2.0, lead=hqp_ab._lead("chain"),
                                                    fade=hqp_ab.FADE_S)
    finally:
        transcode._CACHE_DIR = old
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", out, "-f", "s32le", "-"],
                         check=True, capture_output=True).stdout
    x = np.frombuffer(raw, "<i4").astype(np.int64)
    src_raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", "1.0", "-t", "2.0", "-i",
                              str(src), "-f", "s32le", "-"], check=True, capture_output=True).stdout
    source = np.frombuffer(src_raw, "<i4").astype(np.int64)
    fade = int(0.02 * 44100) + 2
    assert len(x) == 2 * 44100 and hqp_ab._lead("pair") == S.LEAD_MIN_S
    assert np.array_equal(x[fade:-fade], source[fade:len(x) - fade])
    assert abs(x[10]) < abs(x[2000:4000]).max() / 8                       # faded in at once


# -- an empty pool says why (HQP-BENCH-63 §6, B-120) ------------------------------------

NOT_TESTED = ("No filter is speed-tested on this computer for PCM on HQPlayer 6.3.3 yet: run the "
              "Benchmark, then compare.")


def _marks(monkeypatch, filters, refused=None):
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", lambda ctx, **kw: {
        "filters": filters, "refused": {"filters": refused or {}, "shapers": {}}})


def test_no_filter_speed_tested_here_is_said_with_the_benchmark_as_the_way(ab, monkeypatch, tmp_path):
    """B-120: no filter measured for this engine, CUDA state and mode —
    where no speed play can read one during the sitting (AB-4; since AB-5 a
    multichannel track too short to be read on itself), the cause, and the
    Benchmark as the way; the pair's list says the same in place of "one
    you choose", and each left out says why it cannot be tried."""
    _marks(monkeypatch, {})
    monkeypatch.setattr(hqp_ab, "_track", lambda mgr: {
        "track_id": None, "title": "Song 1", "artist": "Artist", "path": str(tmp_path / "song.flac"),
        "offset": 0.0, "length": 20.0, "rate": 44100, "channels": 6})
    with pytest.raises(hqp_ab.Refused) as e:
        hqp_ab.open_sitting("chain")
    assert (str(e.value), e.value.code, e.value.way) == (NOT_TESTED, "chain", "benchmark")
    v = hqp_ab.open_sitting("pair")
    assert v["seconds"]["list"] == [] and v["seconds"]["empty"] == {"words": NOT_TESTED, "way": "benchmark"}
    assert {r["why"] for r in v["seconds"]["left_out"]} == {
        "Speed not tested on this computer, and it cannot be measured during a comparison here: "
        "the benchmark has no test signal for this track's format, and the track is too short to measure on"}


def test_with_no_filter_speed_tested_here_the_sitting_opens_and_each_speed_is_read_first(ab, monkeypatch):
    """AB-4 item 2: where a speed play can read them, no mark here is no
    reason to leave a filter out — the chain opens on every one, each read
    before it plays."""
    _marks(monkeypatch, {})
    v = hqp_ab.open_sitting("chain")
    assert v["chain"]["left_out"] == [] and v["chain"]["to_hear"] > 0
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    # said before Start: every one it plays is measured first, and how long that takes
    prep = hqp_ab.view()["prep"]
    assert prep["measured"] == prep["plays"] == 1 + len(s.pool)
    assert (prep["lo_s"], prep["hi_s"]) == (round(prep["measured"] * (11 + 2)), round(prep["measured"] * (21 + 6)))
    assert ab.q("SELECT count(*) FROM hqp_dsp_samples WHERE source = 'sitting'") == [(0,)]
    v = ab.begin(timeout=600)
    assert v["phase"] == "testing" and v["dropped"] == []
    read = ab.q("SELECT filter FROM hqp_dsp_samples WHERE source = 'sitting'")
    assert {f for f, in read} == {s.yours, *s.pool}
    # read now: nothing left to measure, and the next range is this HQPlayer's own
    assert hqp_ab.view()["prep"] == {"measured": 0, "may_measure": 0, "plays": 0, "lo_s": 0, "hi_s": 0}


def test_every_other_filter_too_slow_here_is_said_as_that(ab, monkeypatch):
    _marks(monkeypatch, {n: {"class": "no", "speed": 0.6} for n in TimedHqp.FILTERS})
    with pytest.raises(hqp_ab.Refused) as e:
        hqp_ab.open_sitting("chain")
    assert (str(e.value), e.value.way) == ("Every other filter is too slow here at 705.6 kHz.", None)


def _earlier_sitting(ab, engine, duels, *, fresh=False, at="2026-12-09 12:00+00"):
    """A chain sitting of the context before this one, with its duels."""
    sid = ab.q("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                               from_s, length_s, tolerance_s, started_at, ended_at, ended,
                                               fresh)
                  VALUES (%s, %s, 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, %s, %s, 'done', %s)
                  RETURNING id""", ab.endpoint_id, engine, at, at, fresh)[0][0]
    for n, (axis, first, second, answer, swapped) in enumerate(duels, 1):
        ab.q("""INSERT INTO hqp_ab_duels (sitting_id, n, first_name, second_name, answer, axis, swapped)
                VALUES (%s, %s, %s, %s, %s::hqp_ab_answer, %s::hqp_ab_axis, %s) RETURNING n""",
             sid, n, first, second, answer, axis, swapped)
    return sid


def test_earlier_answers_never_block_and_start_again_forgets_them(ab):
    """AB-4 item 1 (the owner, 2026-12-09: "an earlier 'no difference' is
    no reason to block testing"): a context whose every axis was heard as no
    difference opened on "Nothing left to compare yours with". Now it opens,
    its history said as lines; a winner of an earlier build is heard first;
    "Start again" forgets them, as hints too, from this sitting on."""
    yours = "xla"                  # the fake's 1x slot
    _earlier_sitting(ab, "6.3.2", [("cutoff", yours, "sinc-M", "second", True)], at="2026-12-08 12:00+00")
    _earlier_sitting(ab, "6.3.3", [("phase", yours, "ext2", "same", True), ("cutoff", "ext2", "hires", "same", True),
                                   ("ringing", "hires", "ringy", "same", True)])
    v = hqp_ab.open_sitting("chain")
    assert v["chain"]["history"] == [
        "9 Dec: phase — no difference heard; where it cuts — no difference heard; how long it rings — "
        "no difference heard",
        "8 Dec, HQPlayer 6.3.2: where it cuts — you picked the new one"]
    s = hqp_ab._sitting
    assert s.search.first == ["sinc-M"] and s.pool[0] == "sinc-M"
    assert s.search.rank == {"phase": S.SAME_BEFORE, "cutoff": S.SAME_BEFORE, "ringing": S.SAME_BEFORE}
    ab.wait_phase("ready")
    hqp_ab.command("fresh")
    ab.wait(lambda: hqp_ab.view()["phase"] == "ready" and hqp_ab.view()["chain"]["history"] == [], 60)
    # one tap, said once done (the design session, 2026-12-09)
    assert (hqp_ab.view()["say"] or {}).get("line") == hqp_ab.FRESH
    assert s.search.first == [] and set(s.search.rank.values()) == {S.UNASKED}
    assert ab.q("SELECT fresh FROM hqp_ab_sittings WHERE id = %s", s.row) == [(True,)]
    hqp_ab.close()
    hqp_ab.open_sitting("chain")
    assert hqp_ab.view()["chain"]["history"] == [] and hqp_ab._sitting.search.first == []


def _end(ab):
    assert ab.wait(lambda: ab.phase() in ("end", "result", "ended") or (hqp_ab.view().get("step") or {})
                   .get("answerable"), 120), hqp_ab.view()
    return ab.phase()


def test_no_difference_alone_ends_on_his_own_with_the_lighter_one_offered_and_he_can_keep_listening(ab):
    """AB-4 item 4, as AB-5 ends it: "no difference" at every step closed
    every axis and left a lighter filter as the one to beat, which he never
    picked. With filters still unheard the end offers to keep listening;
    the result names the lighter one with its speed beside his and offers
    it — his own stays in HQPlayer unless he takes it."""
    for n in TimedHqp.FILTERS:
        ab.speeds[n] = {"class": "ok", "speed": 2.0 if n == "xla" else 5.0}
    fake = ab.fake
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    while _end(ab) == "testing":
        ab.answer("same")
    assert ab.phase() == "end"
    end = hqp_ab.view()["end"]
    s = hqp_ab._sitting
    assert s.chain.champion != "xla" and set(end) == {"more", "unheard"}
    assert end["more"] and end["unheard"] > 0
    heard = {d.second for d in s.chain.duels}
    hqp_ab.command("end", more=True)
    assert _end(ab) == "testing"
    assert s.chain.pending.probe.name not in heard
    while _end(ab) == "testing":
        ab.answer("same")
    r = ab.finish()["result"]
    lighter = s.chain.champion
    assert (r["picked"], r["make"], r["lighter"]) == (lighter, True, True)
    assert r["head"] == f"You heard no difference between yours, xla, and {lighter}."
    assert r["sub"] == f"{lighter} is lighter here: it runs at 5.0×, yours at 2.0×."
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.FILTERS[fake.slots["x1"]] == "xla"
    assert ab.q("SELECT champion, picked FROM hqp_ab_sittings") == [("xla", "xla")]
    hqp_ab.adopt()
    assert fake.FILTERS[fake.slots["x1"]] == lighter
    assert ab.q("SELECT champion, picked FROM hqp_ab_sittings") == [("xla", lighter)]


def test_a_stop_after_swaps_on_no_difference_alone_puts_his_own_back(ab):
    for n in TimedHqp.FILTERS:
        ab.speeds[n] = {"class": "ok", "speed": 2.0 if n == "xla" else 5.0}
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    ab.answer("same")
    assert hqp_ab._sitting.chain.champion != "xla"
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"


def test_a_break_never_leaves_him_on_a_filter_no_difference_alone_put_in_his_place(ab):
    """Review round 1 (AB-4 item 4): the lighter one took his filter's place
    on "no difference", a check passed, then one failed — the break kept the
    faster one in HQPlayer without asking. His own stays, and the break
    offers the lighter one as every end does (AB-5)."""
    for n in TimedHqp.FILTERS:
        ab.speeds[n] = {"class": "ok", "speed": 2.0 if n == "xla" else 5.0}
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    for a in ("same", "worse", "worse", "worse", "same"):       # the 3rd and the 5th: the same two again
        if ab.phase() != "testing":
            break
        ab.answer(a)
    v = ab.wait_phase("break")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"
    assert ab.q("SELECT champion FROM hqp_ab_sittings") == [("xla",)]
    r = v["result"]
    assert r["break"] and r["lighter"] and r["make"] and r["picked"] == hqp_ab._sitting.chain.champion != "xla"
    assert r["keep_first"]
    assert ab.q("SELECT check_step, counted FROM hqp_ab_duels ORDER BY n") == [
        (False, True), (False, True), (True, True), (False, False), (True, False)]


def test_an_output_rate_whose_answer_was_lost_is_put_back_all_the_same(ab):
    """Review round 1 (AB-4 item 5): HQPlayer carried the SetRate out and its
    answer said otherwise — the sitting ended before its first cut and put
    nothing back, and its row held nothing for recover. The row says what
    to put back before the send; the put-back sets Auto again."""
    fake = ab.fake
    fake.auto, fake.rate_answer_lost = True, True
    hqp_ab.open_sitting("pair", "ext2", rate=1)
    ab.wait_phase("ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.rate_index == 0
    assert ab.q("SELECT set_rate, before_rate, owed FROM hqp_ab_sittings") == [(1, 0, False)]


def test_a_filter_left_out_by_its_speed_can_be_tried_and_the_play_decides(ab, monkeypatch):
    """AB-4 item 2: "Try it" reads the speed of a filter left out by one —
    kept, it joins both forms and the chain hears it first; a refusal is
    never tried."""
    _marks(monkeypatch, {n: {"class": "ok", "speed": 2.0} for n in TimedHqp.FILTERS if n not in ("long-lp", "ringy")}
           | {"long-lp": {"class": "no", "speed": 0.9}}, refused={"ringy": "refused"})
    v = hqp_ab.open_sitting("chain")
    offers = {r["name"]: r["try"] for r in v["chain"]["left_out"]}
    assert offers == {"long-lp": True, "ringy": False}
    ab.wait_phase("ready")
    hqp_ab.command("try", filter="ringy")
    assert ab.wait(lambda: ((hqp_ab.view()["say"] or {}).get("line") or "").startswith("ringy cannot be tried here"),
                   30), hqp_ab.view()
    ab.fake.params["long-lp"].speed = 3.0
    hqp_ab.command("try", filter="long-lp")
    assert ab.wait(lambda: (hqp_ab.view()["say"] or {}).get("line")
                   == "long-lp keeps up here, so it is in the comparison now.", 120), hqp_ab.view()
    s = hqp_ab._sitting
    assert s.search.first[0] == "long-lp" and "long-lp" in s.timings
    assert "long-lp" in {f["name"] for f in hqp_ab.view()["seconds"]["list"]}
    assert {r["name"] for r in hqp_ab.view()["chain"]["left_out"]} == {"ringy"}


def test_a_heavy_start_at_a_priors_key_is_said_there_and_can_be_tried(ab, monkeypatch):
    """Q-M3 (the design session, 2026-12-09): a start over the build limit
    at an earlier build's key keeps the filter out of what the sitting plays
    on its own (AB-3, a Pi's memory) — said at that key and build, with
    "Try it", his deliberate act; one at this build and key stays out."""
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)

    def build(engine, speeds, asked):
        ab.q("UPDATE hqp_endpoints SET hqp_engine = %s WHERE id = %s RETURNING id", engine, ab.endpoint_id)
        for name, speed in speeds.items():
            _mark(ab, name, speed, rate_out=705600, src_rate=44100)
        run = ab.q("""INSERT INTO hqp_benchmark_runs (hqp_endpoint_id, hqp_engine, mode, points_planned,
                             pre_mode, pre_rate, pre_filter, pre_filter1x, pre_shaper, pre_volume, cuda,
                             convolution)
                      SELECT id, %s, 'PCM', 1, 0, 0, 0, 0, 0, -3.0, cuda, FALSE
                        FROM hqp_endpoints WHERE id = %s RETURNING id""", engine, ab.endpoint_id)[0][0]
        for name, result in asked.items():
            ab.q("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate, src_channels,
                                                      result)
                    VALUES (%s, 705600, %s, 's0', 44100, 2, %s) RETURNING id""", run, name, result)
    build("6.3.2", {"xla": 2.0}, {"ringy": "slow_start"})
    build("6.3.3", {n: 2.0 for n in TimedHqp.FILTERS if n not in ("ringy", "mp")}, {"mp": "slow_start"})
    v = hqp_ab.open_sitting("chain")
    left = {r["name"]: (r["why"], r["try"]) for r in v["chain"]["left_out"]}
    assert left == {"ringy": ("Took too much to build at 44.1 kHz → 705.6 kHz on 6.3.2", True),
                    "mp": ("Over a minute to start here", False)}, left
    assert ab.q("SELECT count(*) FROM hqp_dsp_samples WHERE source = 'sitting' AND filter = 'ringy'") == [(0,)]
    ab.wait_phase("ready")
    hqp_ab.command("try", filter="ringy")
    assert ab.wait(lambda: (hqp_ab.view()["say"] or {}).get("line")
                   == "ringy keeps up here, so it is in the comparison now.", 120), hqp_ab.view()
    assert {r["name"] for r in hqp_ab.view()["chain"]["left_out"]} == {"mp"}


def test_a_tried_filter_whose_identical_output_is_a_candidate_is_not_heard_twice(ab, monkeypatch):
    """Review round 1 (AB-4 item 2): "Try it" put a filter into the chain
    beside a candidate of its identical group, heard once each. One of a
    group stands for it: the tried one joins the pair's list, and the chain
    says it is the same output."""
    monkeypatch.setattr(StubAtlas, "twins", {"sinc-M": "g1", "long-lp": "g1"})
    _marks(monkeypatch, {n: {"class": "ok", "speed": 2.0} for n in TimedHqp.FILTERS if n != "long-lp"}
           | {"long-lp": {"class": "no", "speed": 0.9}})
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.fake.params["long-lp"].speed = 3.0
    hqp_ab.command("try", filter="long-lp")
    assert ab.wait(lambda: (hqp_ab.view()["say"] or {}).get("line")
                   == "long-lp keeps up here, so it is in the comparison now.", 120), hqp_ab.view()
    s = hqp_ab._sitting
    assert "long-lp" not in {f.name for f in s.screened.candidates} and "long-lp" not in s.pool
    assert "long-lp" in {f["name"] for f in hqp_ab.view()["seconds"]["list"]}
    assert {r["name"]: r["try"] for r in hqp_ab.view()["chain"]["left_out"]} == {"long-lp": False}


def test_a_try_that_fails_says_why_and_leaves_the_filter_listed(ab, monkeypatch):
    """Review round 3: a speed play that left the filter out said nothing,
    the list it was read in closed by the tap; and one HQPlayer refused
    took it off both lists, so it could be neither seen nor tried again."""
    _marks(monkeypatch, {n: {"class": "ok", "speed": 2.0} for n in TimedHqp.FILTERS if n not in ("long-lp", "mp")}
           | {"long-lp": {"class": "no", "speed": 0.9}, "mp": {"class": "no", "speed": 0.9}})
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.fake.params["long-lp"].speed = 0.8
    hqp_ab.command("try", filter="long-lp")
    assert ab.wait(lambda: (hqp_ab.view()["say"] or {}).get("line")
                   == "long-lp: Too slow here, measured just now: 0.8×", 120), hqp_ab.view()
    ab.fake.refuse = {"mp"}
    hqp_ab.command("try", filter="mp")
    assert ab.wait(lambda: ((hqp_ab.view()["say"] or {}).get("line") or "").startswith("HQPlayer refused the filter")
                   and ab.phase() == "ready", 120), hqp_ab.view()
    offers = {r["name"]: r["try"] for r in hqp_ab.view()["chain"]["left_out"]}
    assert offers == {"long-lp": True, "mp": True}, offers


def test_find_my_filter_refused_at_the_open_opens_once_a_try_takes_one_in(ab, monkeypatch):
    """Review round 3: with every other filter too slow the chain was
    refused at the open and stayed off for the sitting, though "Try it"
    could give it a candidate. The view says the refusal while it stands."""
    _marks(monkeypatch, {n: {"class": "no", "speed": 0.9} for n in TimedHqp.FILTERS if n != "xla"}
           | {"xla": {"class": "ok", "speed": 2.0}})
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.open_sitting("chain")
    v = hqp_ab.open_sitting("pair")
    assert v["chain"]["refused"]["message"] == "Every other filter is too slow here at 705.6 kHz."
    assert "long-lp" in {r["name"] for r in v["chain"]["left_out"] if r["try"]}
    ab.wait_phase("ready")
    ab.fake.params["long-lp"].speed = 3.0
    hqp_ab.command("try", filter="long-lp")
    assert ab.wait(lambda: (hqp_ab.view()["say"] or {}).get("line")
                   == "long-lp keeps up here, so it is in the comparison now.", 120), hqp_ab.view()
    chain = hqp_ab.view()["chain"]
    assert chain["refused"] is None and chain["to_hear"] == 1
    hqp_ab.command("form", form="chain")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "chain" and ab.phase() == "ready", 120), hqp_ab.view()


def test_a_filter_the_picker_shows_dropping_out_is_said_as_that(ab, monkeypatch):
    """One verdict (the design session, 2026-12-09): a key whose benchmark
    point dropped out is class 'no' in the picker, and A/B says it drops out
    — never "slow" for a filter the picker shows green."""
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    for name in TimedHqp.FILTERS:
        _mark(ab, name, 5.05 if name != "mp" else 1.3, rate_out=705600, src_rate=44100,
              dropout=name == "mp")
    v = hqp_ab.open_sitting("chain")
    why = {r["name"]: r["why"] for r in v["chain"]["left_out"]}
    assert why == {"mp": "Drops out here: it fell behind at 1.3×"}
    hr = hqp_load.headroom(hqp_load.context(hqp_ab._sitting.ep, mode="PCM", state={}),
                           rate_out=705600, filter="xla", shaper="s0", src_rate=44100, src_channels=2)
    assert hr["filters"]["mp"]["class"] == "no" and hr["filters"]["mp"]["dropout"]
    assert hr["filters"]["sinc-M"]["class"] == "ok"


def test_stopped_at_auto_offers_both_ways_and_a_chosen_rate_is_put_back(ab):
    """AB-4 item 5: HQPlayer stopped at Auto refused with text and a Done
    button. Now the refusal carries HQPlayer's rates; one chosen is set for
    the sitting and Auto put back at its end."""
    fake = ab.fake
    fake.auto = True
    with pytest.raises(hqp_ab.Refused) as e:
        hqp_ab.open_sitting("pair", "ext2")
    assert e.value.code == "auto_rate" and str(e.value) == hqp_ab.AUTO_STOPPED
    assert e.value.rates == [{"index": 1, "rate": 705600, "words": "705.6 kHz"}]
    v = hqp_ab.open_sitting("pair", "ext2", rate=1)
    assert v["context"]["rate_out"] == 705600
    ab.wait_phase("ready")
    assert fake.rate_index == 1
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.rate_index == 0
    assert ab.q("SELECT set_rate, before_rate FROM hqp_ab_sittings") == [(1, 0)]


def test_play_on_the_first_screen_plays_his_filter_alone_in_either_form(ab):
    """AB-4 item 8 (the owner, 2026-12-09: "the main screen's Play plays the
    current filter: its purpose is to find the passage and warm up the
    ear"): the pair's Play played both, 1 then 2, and with no second chosen
    it played nothing (item 7). Now it plays his filter alone, a second
    chosen or not; 1 and 2 belong to the test."""
    fake = ab.fake
    hqp_ab.open_sitting("pair")
    ab.wait_phase("ready")
    for second in (None, "ext2"):
        if second:
            hqp_ab.command("form", form="pair", second=second)
            assert ab.wait(lambda: hqp_ab.view()["second"] == second and ab.phase() == "ready", 60)
        n, adds = len(fake.sets), len(fake.adds)
        learned = hqp_ab.view()["learned"]
        hqp_ab.command("learn")
        assert ab.wait(lambda: hqp_ab.view()["learned"] == learned + 1 and ab.phase() == "ready", 60)
        assert {x1 for _, _, x1 in fake.sets[n:]} <= {fake.FILTERS.index("xla")}, fake.sets[n:]
        assert len(fake.adds) - adds == 1
    assert ab.q("SELECT learn_plays FROM hqp_ab_sittings") == [(2,)]


def test_a_filter_over_10_minutes_to_start_is_left_out_with_its_reason(ab, monkeypatch):
    """HQP-BENCH-63 §3.2, §12.2: a combination that took over a minute to
    start here is left out of both forms, said as that — never "not
    measured"; a rung its
    ladder answered for reads as its class (too slow: slower than at a
    rate)."""
    marks = {n: {"class": "ok", "speed": 2.0} for n in TimedHqp.FILTERS if n not in ("ringy", "mp")}
    marks["mp"] = {"class": "no", "speed": None, "implied_from": 352800}
    _marks(monkeypatch, marks, refused={"ringy": "slow_start"})
    v = hqp_ab.open_sitting("chain")
    why = {r["name"]: r["why"] for r in v["chain"]["left_out"]}
    assert why["ringy"] == "Over a minute to start here"
    assert why["mp"] == "Too slow here: slower than at 352.8 kHz"
    assert {r["name"] for r in v["seconds"]["left_out"]} >= {"ringy", "mp"}


# -- AB-3: replays, play-on, the twin and the speed play, the pool following the answers ------

def _answerable(ab):
    assert ab.wait(lambda: (hqp_ab.view().get("step") or {}).get("answerable")
                   and (hqp_ab.view().get("step") or {}).get("replay"), 60), hqp_ab.view()


def test_a_side_played_again_on_demand_is_counted_on_its_duel_at_the_steps_silence(ab):
    """Q8–Q10: while a round waits for its answer, "▶ B" plays the second
    side again — from the tap, at the round's P at least — and "Both
    again" both; the duel counts each side's replays. An answer tapped
    during a replay is taken once the replay is over."""
    hqp_ab.open_sitting("pair", "ext2")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    ab.begin()
    t0 = ab.t_test()
    _answerable(ab)
    p = s.silence_s
    hqp_ab.command("replay", side="second")
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.command("replay", side="first")         # one at a time
    _answerable(ab)
    assert len(s.fragments) == 3 and s.silence_s >= p
    hqp_ab.command("replay", side="both")
    ab.taps.append(ab.clock.monotonic())
    hqp_ab.command("answer", answer="a")                # during the replay: taken after it
    assert ab.wait(lambda: len(ab.q("SELECT 1 FROM hqp_ab_duels")) == 1, 60)
    assert len(s.fragments) == 5                        # the replay played to its end
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.q("SELECT replays_first, replays_second, answer::text FROM hqp_ab_duels") == [(1, 2, "first")]
    gaps = _silences(ab, t0)
    assert all(abs(g - at) <= 0.15 for g, at in gaps), _said(gaps)
    assert all(at >= p - 1e-9 for _, at in gaps), _said(gaps)


def test_the_chain_replays_unaligned_sends_no_pause_and_its_next_silence_starts_after_the_replay(ab):
    """2026-12-08 (review): a side of the chain played again plays as soon
    as HQPlayer can, its silence said (`gaps`), no slip; nothing in a chain
    sitting — its warm-ups included — sends a Pause; an answer tapped during
    the replay starts the next step's silence where the replay was last
    heard, so that silence is measured whole; one over 5 s says W20."""
    fake = ab.fake
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    fake.params[s.yours] = Params(b=5.2)               # its silence over LONG_SILENCE_S
    ab.begin()
    _answerable(ab)
    assert hqp_ab.view()["long_silence"] and max(s.gaps) > S.LONG_SILENCE_S
    hqp_ab.command("replay", side="second")
    _answerable(ab)
    assert len(s.fragments) == 3 and len(s.gaps) == 1
    replay = s.fragments[-1]
    hqp_ab.command("replay", side="second")
    hqp_ab.command("answer", answer="same")             # during the replay: taken after it
    assert ab.wait(lambda: len(ab.q("SELECT 1 FROM hqp_ab_duels")) == 1, 60)
    assert ab.wait(lambda: len(s.fragments) >= 5, 60)    # the next step's first
    heard_out = s.heard_out
    assert heard_out is not None and abs(s.fragments[4]["anchor"] - heard_out) < 1e-6
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended", "break")
    assert all(f["resume"] is None and not f["slipped"] for f in s.fragments) and replay["silence_s"] is None
    assert "Pause" not in [c for c, _ in fake.commands]
    assert ab.q("SELECT count(*) FROM hqp_ab_slips") == [(0,)]
    # the side heard second, played again twice: counted on the filter that was (AB-5: by role)
    assert ab.q("SELECT CASE WHEN second_first THEN replays_first ELSE replays_second END, "
                "replays_first + replays_second FROM hqp_ab_duels") == [(2, 2)]


def _said_of_the_sound(ab, monkeypatch):
    """What the hold's progress says of each fragment's sound, as it is
    pushed: [(the clock then, the progress)]."""
    pushed = []
    real = ab.mgr.update_hold

    def update(**progress):
        pushed.append((ab.clock.monotonic(), progress))
        real(**progress)
    monkeypatch.setattr(ab.mgr, "update_hold", update)
    return pushed


@pytest.mark.parametrize("form, d", [("pair", 0.3), ("chain", 0.3), ("chain", 0.02)])
def test_each_sound_is_said_by_its_number_and_the_moment_it_leaves_the_output(ab, monkeypatch, form, d):
    """AB-BAR-1 (the owner, 2026-12-26: the bar ran behind the sound). The
    status pushed as a fragment's sound shows says which play it is and when
    its sound leaves the output, with the sitting's clock at that moment; a
    view read at any time says the same with its own. A sound already out
    when it is said (a short output delay) is said as that, never as one
    starting now; two plays alike are two plays."""
    fake = ab.fake
    for name in TimedHqp.FILTERS:
        fake.params[name] = Params(d=d)
    pushed = _said_of_the_sound(ab, monkeypatch)
    hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    ab.begin()
    t0 = ab.t_test()
    _answerable(ab)
    mid = 0
    for _ in range(2):                                  # the same side twice: alike but for the number
        n = len(s.fragments)
        hqp_ab.command("replay", side="second")
        assert ab.wait(lambda: len(s.fragments) > n and s.sounding and s.sounding["which"], 20)
        said = s.sounding
        ab.wait(lambda: ab.clock.monotonic() > said["at_s"] + 0.1, 5)
        v = hqp_ab.view()                               # a sheet opened in the middle of it
        if v["sounding"] is not None:
            mid += 1
            assert v["sounding"] == said and 0.1 <= v["clock_s"] - said["at_s"] < s.length_s + 0.2
        _answerable(ab)
        assert hqp_ab.view()["sounding"] is None        # it is over: nothing sounds
    assert mid                                          # at least one was read as it sounded
    sounds = [(at, p) for at, p in pushed if p["sounding"] and p["sounding"]["which"]
              and p["sounding"]["which"] != "yours"]
    outs = [on for on, _, _ in fake.output(t0)]
    assert len(sounds) == len(outs) == 4
    plays = [p["sounding"]["play"] for _, p in sounds]
    assert plays == list(range(plays[0], plays[0] + 4))
    assert [p["sounding"]["which"] for _, p in sounds] == ["A", "B", "B", "B"]
    for (at, p), on in zip(sounds, outs):
        assert abs(p["clock_s"] - at) < 0.01 and p["sounding"]["length_s"] == s.length_s
        assert abs(p["sounding"]["at_s"] - on) <= 0.1, (p, on)          # the meter's burst and hop
        if d < 0.1:
            assert p["sounding"]["at_s"] < p["clock_s"]
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert pushed[-1][1]["sounding"] is None and hqp_ab.view()["sounding"] is None


# -- AB-DELAY-1: a play's output delay is what Status says last of that play ------------------

def _unlike_delays(fake):
    """Every filter an output delay of its own, the one heard before the
    sitting the longest (engine 6.5.0, 2026-12-27: 3.27 s said of a
    filter whose own is 1.0)."""
    for i, name in enumerate(TimedHqp.FILTERS):
        fake.params[name] = Params(d=0.4 + 0.15 * i)
    fake.began = ["ringy"]


def _last_said(pushed, since):
    """Where each heard play's sound was said to be at last: {play: at_s}."""
    return {p["sounding"]["play"]: p["sounding"]["at_s"] for at, p in pushed
            if at >= since and p["sounding"] and p["sounding"]["which"]}


@pytest.mark.parametrize("form", ["chain", "pair"])
@pytest.mark.parametrize("what", ["zero", "delay", "answer"])
@pytest.mark.parametrize("lag", ["in the warm-up", "past it"])
def test_a_filters_output_delay_is_never_the_one_status_says_of_the_filter_before(
        ab, monkeypatch, form, what, lag):
    """Status lags a play's start: the delay it gives there is 0, or the
    filter's before. The warm-up takes its play's last word; where that is
    still not the filter's, the first play heard corrects it — its bar at
    once, the sitting's figure for every play after it, a pair's round that
    ran by it said uneven and not counted."""
    fake = ab.fake
    _unlike_delays(fake)
    past = lag == "past it"
    if past:
        monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 1.2)
    # a warm-up's stream is 0.55 s before its source ends (0.95 with the lead)
    fake.lag = (what, 0.3 if not past else 0.65 if form == "chain" else 1.1)
    if past and what != "delay":
        # nothing said of a warm-up's own filter: no timing at all (its own test)
        fake.lag = (what, 0.45)
    pushed = _said_of_the_sound(ab, monkeypatch)
    hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    ab.begin()
    t0 = ab.t_test()
    for a in (("same",) * 3 if form == "chain" else ("1", "2", "1")):
        if ab.phase() == "testing":
            ab.answer(a)
    played = {f for f in set(fake.began[1:]) if any(p is fake.params[f] for _, _, p in fake.output(t0))}
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    outs = fake.output(t0)
    assert len(played) >= 2 and len(outs) >= 6
    for name in played if past else s.timings:
        assert s.timings[name].d == pytest.approx(fake.params[name].d, abs=1e-3), name
    # the bar of each sound, as it was last said, and the silence kept with it
    said = _last_said(pushed, t0)
    assert len(said) == len(outs)
    for at_s, (on, _, _), fr in zip(said.values(), outs, s.fragments[-len(outs):]):
        assert abs(at_s - on) <= 0.1 and abs(fr["out_onset"] - on) <= 0.1, (at_s, on)
    if form == "pair":
        gaps = _silences(ab, t0)
        assert len(gaps) >= 4 and all(abs(g - at) <= 0.15 for g, at in gaps), _said(gaps)
        if not past:
            assert ab.q("SELECT count(*) FROM hqp_ab_slips") == [(0,)] and len(gaps) == len(outs)


def test_the_bar_of_the_passage_learned_goes_by_its_own_filters_delay(ab, monkeypatch):
    """"Learn the passage" plays before any warm-up: its bar waits for the
    first delay Status gives of the play, and a truer one moves it — the
    same play, said again."""
    fake = ab.fake
    _unlike_delays(fake)
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 1.2)
    own = fake.params["xla"].d
    for what, firsts in (("zero", 0.0), ("delay", fake.params["ringy"].d - own), ("answer", 0.0)):
        fake.lag = (what, 0.65)
        with monkeypatch.context() as m:
            pushed = _said_of_the_sound(ab, m)
            hqp_ab.open_sitting("chain")
            ab.wait_phase("ready")
            fake.began = ["ringy"]
            t0 = ab.clock.monotonic()
            hqp_ab.command("learn")
            ab.wait_phase("learning")
            v = ab.wait_phase("ready", "ended")
            assert v["phase"] == "ready", v["note"]
            (on, _, _), = fake.output(t0)
            said = [p["sounding"] for _, p in pushed if p["sounding"] and p["sounding"]["which"]]
            assert len({x["play"] for x in said}) == 1, said
            assert abs(said[0]["at_s"] - firsts - on) <= 0.1 and abs(said[-1]["at_s"] - on) <= 0.1, (said, on)
            assert len(said) == (2 if firsts else 1)
            hqp_ab.close()


def test_a_filter_at_another_rate_is_known_by_its_own_answer_not_by_the_one_before(ab):
    """The output rate comes with the delay: a whole answer of the filter
    before made one at another rate pass for theirs, and the next one leave
    for it."""
    fake = ab.fake
    _unlike_delays(fake)
    fake.params["mp"].rate = 352800
    fake.lag = ("answer", 0.3)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    s = hqp_ab._sitting
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert s.left_rates == {"mp": 352800}
    assert {n: t.rate for n, t in s.timings.items()} == {n: 705600 for n in s.timings}


def test_a_filter_status_never_gives_a_delay_of_leaves_and_theirs_ends_the_sitting(ab):
    """No answer of three warm-up plays says the filter's own output delay:
    a candidate leaves with the timing's reason and the rest goes on; without
    their own filter's nothing can be compared, and the sheet says why."""
    fake = ab.fake
    _unlike_delays(fake)
    fake.params["mp"].d_said = False
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    s = hqp_ab._sitting
    assert hqp_ab.view()["phase"] == "testing", hqp_ab.view()["note"]
    assert "mp" not in s.timings and "mp" in s.screened.left_out["late"] and len(s.timings) > 2
    assert fake.began.count("mp") == hqp_ab.WARM_TRIES
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    hqp_ab.close()
    fake.params["xla"].d_said = False
    for form in ("chain", "pair"):
        hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
        ab.wait_phase("ready")
        hqp_ab.command("begin")
        v = ab.wait_phase("ended")
        assert v["ended"] == "failed" and v["note"] == "HQPlayer did not report its output delay (HQPlayer 6 does)"
        hqp_ab.close()


@pytest.mark.parametrize("form", ["chain", "pair"])
def test_a_warm_ups_last_try_plays_the_whole_passage_for_a_status_that_lags_past_the_cut(ab, monkeypatch, form):
    """Three tries of the same short cut fail alike where Status gives a
    delay of 0 for longer than it plays: the last plays the passage whole,
    so a sitting HQPlayer can be compared in is not refused."""
    fake = ab.fake
    _unlike_delays(fake)
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 1.2)
    fake.lag = ("zero", 1.1)
    hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
    ab.wait_phase("ready")
    ab.begin()
    s = hqp_ab._sitting
    assert hqp_ab.view()["phase"] == "testing", hqp_ab.view()["note"]
    assert "late" not in s.screened.left_out and len(s.timings) >= 2
    for name, t in s.timings.items():
        assert t.d == pytest.approx(fake.params[name].d, abs=1e-3) and fake.began.count(name) >= hqp_ab.WARM_TRIES
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")


def _pushes(pushed, since):
    """Each heard play's moments as they were said: {play: [(when, at_s)]}."""
    out = {}
    for at, p in pushed:
        if at >= since and p["sounding"] and p["sounding"]["which"]:
            out.setdefault(p["sounding"]["play"], []).append((at, p["sounding"]["at_s"]))
    return out


def _slow_status(ab, monkeypatch, form, seconds, d=None):
    """The test's first step played with each Status answer taking `seconds`
    from the end of the warm-up on: when it began, what was pushed, and the
    asks since."""
    fake = ab.fake
    _unlike_delays(fake)
    if d is not None:
        fake.params.update({n: Params(d=d) for n in fake.params})
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 1.2)
    pushed = _said_of_the_sound(ab, monkeypatch)
    _before_test(monkeypatch, lambda s: (setattr(fake, "status_s", seconds), fake.asked.clear()))
    hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
    ab.wait_phase("ready")
    ab.begin()
    t0 = ab.t_test()
    _answerable(ab)
    fake.status_s = 0.0
    said, outs, asked = _pushes(pushed, t0), fake.output(t0), list(fake.asked)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    return said, outs, asked


@pytest.mark.parametrize("form", ["chain", "pair"])
def test_a_bar_whose_figure_is_known_waits_for_no_answer_of_status(ab, monkeypatch, form):
    """The onset is the meter's and the figure the sitting's: said before
    Status is asked, so an HQPlayer slow to answer makes no bar late — the
    later the shorter a filter's delay, which would tell the two apart."""
    said, outs, _ = _slow_status(ab, monkeypatch, form, 1.0)
    assert len(said) == len(outs) == 2
    for ((at, at_s), *more), (on, _, _) in zip(said.values(), outs):
        assert not more and at < on and abs(at_s - on) <= 0.1, (at, at_s, on)


@pytest.mark.parametrize("form", ["chain", "pair"])
def test_status_is_asked_again_a_while_after_its_answer_however_long_that_took(ab, monkeypatch, form):
    """Counted from the ask, an HQPlayer slower than the pace was asked again
    the moment it answered, all through the sound's way to the output."""
    said, _, asked = _slow_status(ab, monkeypatch, form, 0.2, d=1.5)
    after = [nxt - answered for (_, answered), (nxt, _) in zip(asked, asked[1:])
             if any(says[0][0] <= answered and nxt < says[0][1] for says in said.values())]
    assert len(after) >= 4 and min(after) >= 0.1 - 1e-6, after


@pytest.mark.parametrize("form", ["chain", "pair"])
def test_a_figure_a_whole_play_stood_behind_never_moves_a_bar_again(ab, monkeypatch, form):
    """Status giving the delay of the filter before at EVERY play's start,
    past the sound: a filter's first play heard is corrected inside it, and
    no later one is touched — a bar that jumped at each play would tell a
    long filter from a short one."""
    fake = ab.fake
    _unlike_delays(fake)
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 3.0)
    fake.lag = ("delay", 1.6 if form == "chain" else 2.6)      # the pair's runs while it holds its silence
    pushed = _said_of_the_sound(ab, monkeypatch)
    hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    ab.begin()
    t0 = ab.t_test()
    _answerable(ab)
    for side in ("second", "both", "first"):
        hqp_ab.command("replay", side=side)
        _answerable(ab)
    outs = [o for o in fake.output(t0) if o[1] - o[0] > 1.0]
    said = list(_pushes(pushed, t0).values())
    assert len(said) == len(outs) == 6
    seen, moved = set(), 0
    for says, (on, _, f) in zip(said, outs):
        assert abs(says[-1][1] - on) <= 0.1, (says, on)
        if id(f) in seen:
            assert len(says) == 1 and says[0][0] < on, (says, on)
        else:
            moved += len(says) > 1
        seen.add(id(f))
    assert len(seen) == 2 and moved
    assert all(s.timings[n].d == pytest.approx(p.d, abs=1e-3) for n, p in fake.params.items() if id(p) in seen)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")


@pytest.mark.parametrize("form", ["chain", "pair"])
def test_a_delay_that_wavers_by_less_than_a_bar_shows_is_said_once(ab, monkeypatch, form):
    fake = ab.fake
    _unlike_delays(fake)
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 1.2)
    fake.waver = 23
    pushed = _said_of_the_sound(ab, monkeypatch)
    hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
    ab.wait_phase("ready")
    ab.begin()
    t0 = ab.t_test()
    _answerable(ab)
    said = _pushes(pushed, t0)
    assert len(said) == 2 and all(len(says) == 1 for says in said.values()), said
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")


def test_long_pauses_is_not_said_of_a_silence_a_plays_own_delay_took_back(ab, monkeypatch):
    """A silence reckoned over 5 s by a warm-up's wrong delay and corrected
    inside its play: the line, once said, stays for the sitting — so only for
    a silence that is so at its play's end."""
    fake = ab.fake
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 1.2)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    s = hqp_ab._sitting

    def wrong(s):
        s.timings.update({n: replace(t, d=6.0) for n, t in s.timings.items()})
        fake.params["before"] = Params(d=6.0)
        fake.began, fake.lag = ["before"], ("delay", 0.9)
    _before_test(monkeypatch, wrong)
    hqp_ab.command("begin")
    seen = []
    assert ab.wait(lambda: (seen.append((max(s.gaps, default=0.0), hqp_ab.view()["long_silence"])),
                            hqp_ab.view()["phase"] == "testing"
                            and (hqp_ab.view()["step"] or {}).get("answerable"))[1], 60)
    assert any(gap > 5.0 and said for gap, said in seen)
    assert max(s.gaps) < 5.0 and not hqp_ab.view()["long_silence"], s.gaps
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")


@pytest.mark.parametrize("form", ["chain", "pair"])
def test_a_sound_is_timed_by_its_frames_pace_not_by_when_the_first_ones_came(ab, monkeypatch, form):
    """HQPlayer sends the first ~0.3 s of a source at once, when its buffers
    are full: a play begun with no lead was said that much late, its silence
    that much long. The pair's lead is that stretch: nothing of it moves."""
    fake = ab.fake
    monkeypatch.setattr(hqp_ab, "PACE_S", 0.5)
    monkeypatch.setattr(hqp_ab, "WARM_S", 0.8)
    monkeypatch.setattr(hqp_ab, "LENGTH_DEFAULT_S", 1.2)
    fake.rush = 0.3
    for name in TimedHqp.FILTERS:
        fake.params[name] = Params(d=1.0)
    pushed = _said_of_the_sound(ab, monkeypatch)
    hqp_ab.open_sitting(form, "ext2" if form == "pair" else None)
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    ab.begin()
    t0 = ab.t_test()
    _answerable(ab)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    said, outs = _last_said(pushed, t0), fake.output(t0)
    assert len(said) == len(outs) == 2
    for at_s, (on, _, _) in zip(said.values(), outs):
        assert abs(at_s - on) <= 0.06, (at_s, on)
    for (on, _, _), fr in zip(outs, s.fragments):
        assert abs(fr["out_onset"] - on) <= 0.06
    if form == "pair":
        gaps = _silences(ab, t0)
        assert all(abs(g - at) <= 0.1 for g, at in gaps), _said(gaps)


def test_a_build_slower_than_its_warm_up_is_no_slip_in_the_chain(ab, monkeypatch):
    """2026-12-08: the chain has no silence to miss — a build slower than
    the warm-up measured is heard as a longer silence, kept on the duel:
    nothing recorded as a slip, nothing said, and the duel counts."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    _before_test(monkeypatch, lambda s: ab.fake.params.__setitem__(s.yours, Params(b=1.5)))
    ab.begin()
    _answerable(ab)
    assert len(s.fragments) == 2 and not any(f["slipped"] for f in s.fragments)
    assert hqp_ab.view()["say"] is None and len(s.gaps) == 2
    ab.answer("same")
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.q("SELECT count(*) FROM hqp_ab_slips WHERE NOT warm") == [(0,)]
    assert ab.q("SELECT counted, replays_first + replays_second, gap_first_s > 1.5 FROM hqp_ab_duels") == [
        (True, 0, True)]
    assert ab.q("SELECT slipped FROM hqp_ab_sittings") == [(0,)]


def test_every_chain_step_plays_both_back_to_back_and_the_pool_is_warmed_between_steps(ab, monkeypatch):
    """Q15: with one filter warmed up front, the ones the answers reach next
    are warmed before the step that plays them — between two steps, never
    between a step's two fragments — and every step plays its two (AB-5:
    the one to beat and a candidate), each as soon as HQPlayer can."""
    monkeypatch.setattr(S, "POOL_MAX", 1)
    log, ahead = [], []
    real = hqp_ab.Sitting._fragment

    def logged(self, name, anchor, silence_s=None, *, warm=False, **kw):
        log.append("warm" if warm else "test")
        if warm and "test" in log:
            ahead.append((self.phase, self.ahead))
        return real(self, name, anchor, silence_s, warm=warm, **kw)
    monkeypatch.setattr(hqp_ab.Sitting, "_fragment", logged)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    first = []
    _before_test(monkeypatch, lambda s: first.append(s.warmed))
    s = hqp_ab._sitting
    t0 = ab.clock.monotonic()
    ab.begin()
    assert first == [(2, 2)]                            # Start's warm-up: theirs and the first probe
    steps = []
    for a in ("better", "same", "worse", "worse", "better"):
        # between steps it may be warming the next ones
        assert ab.wait(lambda: ab.phase() in ("result", "ended")
                       or (hqp_ab.view().get("step") or {}).get("replay"), 60)
        if ab.phase() != "testing":
            break
        step = s.chain.pending
        steps.append((step.ref, step.name, list(step.plays)))
        ab.answer(a)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    # each step: the one to beat and a candidate, in the step's order
    assert len(steps) >= 3 and all(set(plays) == {ref, name} and ref != name for ref, name, plays in steps)
    assert len(s.timings) > 2                           # warmed as the answers reached them
    # no warm-up play inside a step: each step's two fragments follow each other
    test = [k for k, x in enumerate(log) if x == "test"]
    assert "warm" in log[test[0]:], log
    # ... with the test's screen kept, its progress line saying so
    assert ahead and set(ahead) == {("testing", True)}, ahead
    assert all(test[k + 1] == test[k] + 1 for k in range(0, len(test) - 1, 2)), log
    assert not any(f["slipped"] for f in s.fragments if f["anchor"] >= t0), s.fragments


def _twin_room(ab, monkeypatch, tmp_path, *, out_rate):
    """A 48 kHz stereo track at `out_rate` (768 kHz: within its family; 705.6
    kHz: across), the screen reading the database's marks."""
    from playback import hqp_load
    fake = ab.fake
    fake.out_rate = out_rate
    for n in TimedHqp.FILTERS:
        fake.params[n].rate = out_rate
    monkeypatch.setattr(hqp_ab, "_rate_fixed", lambda: True)    # its adaptive output rate off
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    monkeypatch.setattr(hqp_ab, "_track", lambda mgr: {
        "track_id": None, "title": "Song 48", "artist": "Artist", "path": str(tmp_path / "song.flac"),
        "offset": 0.0, "length": 120.0, "rate": 48000, "channels": 2})


def _mark(ab, name, speed, *, rate_out, src_rate, dropout=None):
    from playback import hqp_load
    hqp_load.write(hqp_load.Sample(
        endpoint_id=ab.endpoint_id, source="benchmark", mode="PCM", rate_out=rate_out, filter=name,
        shaper="s0", matrix_profile=None, convolution=False, adaptive=False, src_rate=src_rate,
        src_bits=24, src_channels=2, src_sdm=False, process_speed=speed, dropout=dropout,
        settled=True))


def test_a_48k_tracks_filters_are_offered_whatever_their_twin_says_and_read_before_they_play(
        ab, monkeypatch, tmp_path):
    """B-319 Q1–Q5, Q10, and AB-4 item 2 (the owner, 2026-12-09: no filter
    dropped on a guess): a 48 kHz track with no mark at its own key — every
    filter is offered with no speed, the one its 44.1 kHz twin finds slow
    too; the speed play decides. Chosen, each is read before it plays — the
    benchmark's signal, the meter closed — and written as a 'sitting' sample
    at the track's own key: one too slow leaves, one that keeps up stays,
    with its speed."""
    _twin_room(ab, monkeypatch, tmp_path, out_rate=768000)
    ab.fake.params["sinc-M"].speed = 0.8
    ab.fake.params["long-lp"].speed = 2.5
    # the meter closed for every reading: a DSP sample is never written while it is open
    metered = []
    real = hqp_ab.Sitting._speed

    def speed(self, name, uri, token):
        v = real(self, name, uri, token)
        metered.append(hqp_meter.meter.metering())
        return v
    monkeypatch.setattr(hqp_ab.Sitting, "_speed", speed)
    for name, speed in (("sinc-M", 3.0), ("long-lp", 3.0), ("ext2", 1.2)):
        _mark(ab, name, speed, rate_out=705600, src_rate=44100)
    v = hqp_ab.open_sitting("pair")
    listed = {f["name"]: f for f in v["seconds"]["list"]}
    assert set(listed) == set(TimedHqp.FILTERS) - {hqp_ab._sitting.yours}
    assert all(f["prior"] and f["speed"] is None for f in listed.values())
    assert v["seconds"]["left_out"] == []
    ab.wait_phase("ready")
    hqp_ab.command("form", form="pair", second="sinc-M")
    assert ab.wait(lambda: hqp_ab.view()["second"] == "sinc-M" and hqp_ab.view()["phase"] == "ready", 60)
    # nothing is measured for a choice: only what Start plays (AB-5)
    assert ab.q("SELECT count(*) FROM hqp_dsp_samples WHERE source = 'sitting'") == [(0,)]
    assert hqp_ab.view()["prep"]["measured"] == 2
    v = ab.begin(timeout=240)
    # refused after the choice, naming it, its own measured speed and the line it missed
    assert v["phase"] == "ready" and v["second"] is None
    assert v["say"]["line"] == ("sinc-M cannot be compared here: it runs at 0.8× on this computer, and "
                                f"{hqp_ab._sitting.line['no']:.1f}× is what keeps up. Choose another.")
    hqp_ab.command("form", form="pair", second="long-lp")
    assert ab.wait(lambda: hqp_ab.view()["phase"] == "ready" and hqp_ab.view()["second"] == "long-lp", 120)
    assert hqp_ab.view()["prep"]["measured"] == 1           # his own was read
    t0 = _run_pair(ab, ("1",))
    got = ab.q("SELECT filter, round(process_speed::numeric, 1)::float, rate_out, src_rate, run_id "
               "FROM hqp_dsp_samples WHERE source = 'sitting' ORDER BY id")
    s = hqp_ab._sitting
    assert got == [(s.yours, 2.0, 768000, 48000, None), ("sinc-M", 0.8, 768000, 48000, None),
                   ("long-lp", 2.5, 768000, 48000, None)]
    # read where a benchmark point is: the key's rollup is covered by it
    assert ab.q("SELECT filter FROM hqp_dsp_speed WHERE src_rate = 48000 AND bench_at IS NOT NULL "
                "ORDER BY filter") == sorted([(s.yours,), ("sinc-M",), ("long-lp",)])
    assert {f["name"]: f["speed"] for f in hqp_ab.view()["seconds"]["list"]}["long-lp"] == 2.5
    assert metered == [False, False, False]
    gaps = _silences(ab, t0)
    assert gaps and all(abs(g - at) <= 0.15 for g, at in gaps), _said(gaps)


def test_across_rate_families_a_48k_track_keeps_the_exact_rule(ab, monkeypatch, tmp_path):
    """Q3: a conversion across rate families (48 kHz → 705.6 kHz) reads no
    twin — the slow, memory-heavy asynchronous builds — and nothing is
    measured there during a comparison (AB-6, B-360). The words say what he
    can do: the Benchmark asks only rates of the source's family, so it is
    no way on (the design session, 2026-12-10)."""
    _twin_room(ab, monkeypatch, tmp_path, out_rate=705600)
    for name in ("sinc-M", "long-lp"):
        _mark(ab, name, 3.0, rate_out=652800, src_rate=44100)
    v = hqp_ab.open_sitting("pair")
    assert v["seconds"]["list"] == []
    assert v["seconds"]["empty"] == {"way": None, "words": (
        "No filter's speed is known on this computer for 48 kHz → 705.6 kHz, and none can be measured "
        "during a comparison: the track converts across rate families. Choose an output rate of the "
        "track's own family, or turn on adaptive output rate, then compare.")}
    assert {r["why"] for r in v["seconds"]["left_out"]} == {
        "Its speed cannot be measured during a comparison here: the track converts across rate families "
        "(48 kHz → 705.6 kHz). Choose an output rate of the track's own family, or turn on adaptive output "
        "rate, and it can be."}
    assert ab.q("SELECT count(*) FROM hqp_dsp_samples WHERE source = 'sitting'") == [(0,)]


def test_where_no_play_can_read_it_a_prior_measured_slow_is_said_at_its_key(ab, monkeypatch, tmp_path):
    """Review round 2 (the brief: "sinc-MG: slow here at 5.05× on 6.4.0"):
    where no speed play can read a filter (here a conversion across rate
    families), a prior measured too slow left it out as "Speed not tested
    on this computer". It is said as what was measured, where."""
    _twin_room(ab, monkeypatch, tmp_path, out_rate=705600)
    ab.q("UPDATE hqp_endpoints SET hqp_engine = '6.3.2' WHERE id = %s RETURNING id", ab.endpoint_id)
    _mark(ab, "sinc-M", 1.2, rate_out=705600, src_rate=48000)
    ab.q("UPDATE hqp_endpoints SET hqp_engine = '6.3.3' WHERE id = %s RETURNING id", ab.endpoint_id)
    v = hqp_ab.open_sitting("pair")
    left = {r["name"]: (r["why"], r["try"]) for r in v["seconds"]["left_out"]}
    assert left["sinc-M"] == ("Too slow here: 1.20×, read at 48 kHz → 705.6 kHz on 6.3.2, and it cannot be "
                              "measured during a comparison here: the track converts across rate families", True)


def test_right_after_an_engine_update_an_earlier_builds_marks_admit_and_each_is_read_once(ab, monkeypatch):
    """Q17 (the owner, 2026-12-08): the marks are keyed by the engine build,
    so after an update every one was an earlier build's and the chain found
    nothing to compare. Since AB-4 no prior leaves a filter out: the chain
    opens with the one too slow on the earlier build and the one only
    another major measured; HQPlayer's own refusal at the key stands; and
    every filter the sitting plays is read once, written for the build it
    runs now."""
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)

    def marks(engine, speeds):
        ab.q("UPDATE hqp_endpoints SET hqp_engine = %s WHERE id = %s RETURNING id", engine, ab.endpoint_id)
        for name, speed in speeds.items():
            _mark(ab, name, speed, rate_out=705600, src_rate=44100)
    marks("6.3.2", {n: 2.0 for n in TimedHqp.FILTERS if n not in ("mp", "ringy")} | {"mp": 0.9})
    marks("5.36.3", {"ringy": 3.0})
    marks("6.3.3", {})
    # this build's own word at the track's key (the design session, round 3):
    # a refusal keeps ext2 out; hires never started — ambiguous, its prior admits it
    run = ab.q("""INSERT INTO hqp_benchmark_runs (hqp_endpoint_id, hqp_engine, mode, points_planned,
                         pre_mode, pre_rate, pre_filter, pre_filter1x, pre_shaper, pre_volume, cuda,
                         convolution)
                  SELECT id, '6.3.3', 'PCM', 2, 0, 0, 0, 0, 0, -3.0, cuda, FALSE
                    FROM hqp_endpoints WHERE id = %s RETURNING id""", ab.endpoint_id)[0][0]
    for name, result in (("ext2", "refused"), ("hires", "unstarted")):
        ab.q("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate, src_channels,
                                                  result)
                VALUES (%s, 705600, %s, 's0', 44100, 2, %s) RETURNING id""", run, name, result)
    v = hqp_ab.open_sitting("chain")
    why = {r["name"]: r["why"] for r in v["chain"]["left_out"]}
    assert set(why) == {"ext2"}, why
    assert why["ext2"] == "HQPlayer refuses it at this setting"
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    ab.begin(timeout=600)
    for a in ("better", "same", "worse", "better", "same", "same", "same"):
        assert ab.wait(lambda: ab.phase() in ("result", "ended", "break", "end")
                       or (hqp_ab.view().get("step") or {}).get("replay"), 120)
        if ab.phase() != "testing":
            break
        ab.answer(a)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended", "break")
    read = ab.q("SELECT filter, count(*), min(hqp_engine) FROM hqp_dsp_samples WHERE source = 'sitting' "
                "GROUP BY filter")
    assert {f for f, _, _ in read} == set(s.timings) and len(read) >= 3
    assert all(n == 1 and e == "6.3.3" for _, n, e in read), read


def test_a_speed_play_that_reads_nothing_leaves_the_filter_and_a_stop_in_one_puts_back(
        ab, monkeypatch, tmp_path):
    """Review round 1 (AB-3): a reading with no speed, or with no status that
    named its source, leaves the filter as unread (A3-13); a Stop during a
    speed play stops HQPlayer, gives the volume back and ends the sitting."""
    _twin_room(ab, monkeypatch, tmp_path, out_rate=768000)
    for name in ("sinc-M", "long-lp"):
        _mark(ab, name, 3.0, rate_out=705600, src_rate=44100)
    real = hqp_ab.Sitting._speed

    def speed(self, name, uri, token):
        v = real(self, name, uri, token)
        return {**v, "status": None} if name == "sinc-M" else v
    monkeypatch.setattr(hqp_ab.Sitting, "_speed", speed)
    hqp_ab.open_sitting("pair")
    ab.wait_phase("ready")
    hqp_ab.command("form", form="pair", second="sinc-M")
    assert ab.wait(lambda: hqp_ab.view()["second"] == "sinc-M" and hqp_ab.view()["phase"] == "ready", 60)
    v = ab.begin(timeout=240)
    assert v["phase"] == "ready" and v["second"] is None
    assert v["say"]["line"] == ("sinc-M cannot be compared here: its speed could not be read here just now. "
                                "Choose another.")
    assert ab.q("SELECT count(*) FROM hqp_dsp_samples WHERE source = 'sitting' AND filter = 'sinc-M'") == [(0,)]
    before = hqp_ab._sitting.volume

    def stopped_in(self, name, uri, token):
        hqp_ab.command("stop")
        return real(self, name, uri, token)
    monkeypatch.setattr(hqp_ab.Sitting, "_speed", stopped_in)
    hqp_ab.command("form", form="pair", second="long-lp")
    assert ab.wait(lambda: hqp_ab.view()["second"] == "long-lp" and hqp_ab.view()["phase"] == "ready", 60)
    hqp_ab.command("begin")
    ab.wait_phase("ended", "result")
    assert ab.wait(lambda: ab.fake.state == int(PlaybackState.STOPPED) and ab.fake.volume == before, 30), \
        (ab.fake.state, ab.fake.volume, before)



# -- AB-5: the rate that plays, and a source with no test signal ------------------------------

def test_under_an_adaptive_output_rate_the_comparison_is_at_the_rate_his_filter_plays_at(ab, monkeypatch):
    """The owner, 2026-12-10 (§ 0.4), Q1: with HQPlayer stopped its rate slot
    lists a ceiling, and under an adaptive output rate the track plays under
    it. The sitting was read at the listed rate: its marks, its family and
    every candidate's "plays at another rate" were of a key nothing plays
    at. His own filter's first play says the rate; the context is read
    again at it before any candidate is chosen, and the sheet says so."""
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    fake = ab.fake
    fake.adaptive = 352800
    for name in TimedHqp.FILTERS:                       # the benchmark's marks: at the listed rate
        _mark(ab, name, 3.0, rate_out=705600, src_rate=44100)
    v = hqp_ab.open_sitting("chain")
    assert v["context"]["rate_out"] == 705600 and v["rate_note"] is None
    # by the marks at the listed rate nothing is owed; at the rate it plays
    # every filter may be, so the time says "up to" (review round 1)
    prep = v["prep"]
    assert prep["measured"] == 0 and prep["may_measure"] == prep["plays"] > 1
    assert prep["hi_s"] == round(prep["plays"] * (21 + 6)) and prep["lo_s"] == round(prep["plays"] * 2)
    v = ab.begin(timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "testing" and v["dropped"] == []
    assert v["context"]["rate_out"] == 352800
    assert v["rate_note"] == ("HQPlayer plays this track at 352.8 kHz, not 705.6 kHz: the comparison is at "
                              "352.8 kHz.")
    # no candidate left as "at another rate": they play where his does
    assert "other_rate" not in s.screened.left_out and s.left_rates == {}
    assert s.pool and all(t.rate == 352800 for t in s.timings.values())
    # each read at the key that plays, his own among them — none on the listed rate's marks
    read = ab.q("SELECT filter, rate_out FROM hqp_dsp_samples WHERE source = 'sitting'")
    assert {f for f, _ in read} == set(s.timings) and {r for _, r in read} == {352800}
    for a in ("same", "same"):
        ab.answer(a)
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert fake.FILTERS[fake.slots["x1"]] == "xla"


def test_play_on_the_first_screen_says_the_rate_and_opens_what_the_listed_one_closed(ab, monkeypatch, tmp_path):
    """Q1: a 44.1 kHz track with the rate slot at 768 kHz reads as a
    conversion across rate families — nothing measurable, Find my filter
    closed. Under an adaptive output rate it plays at 705.6 kHz: his Play of
    the passage is the first play, and the context follows it at once."""
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    fake = ab.fake
    fake.out_rate, fake.adaptive = 768000, 705600
    for n in TimedHqp.FILTERS:
        fake.params[n].rate = 768000
    v = hqp_ab.open_sitting("pair")
    assert v["context"]["fractional"] and v["seconds"]["list"] == []
    # said as what it is before any play: the rate slot's rate, and the way on
    unseen = ("HQPlayer's rate slot lists 768 kHz, across rate families from this track (44.1 kHz), where no "
              "filter's speed can be measured during a comparison. Play the passage once: if HQPlayer picks "
              "another rate as it plays, the comparison follows it.")
    assert v["chain"]["refused"]["message"] == unseen and v["seconds"]["empty"] == {"words": unseen, "way": None}
    ab.wait_phase("ready")
    assert ab.q("SELECT fractional FROM hqp_ab_sittings") == [(True,)]
    hqp_ab.command("learn")
    assert ab.wait(lambda: hqp_ab.view()["learned"] == 1 and ab.phase() == "ready", 60)
    v = hqp_ab.view()
    assert v["rate_note"] == ("HQPlayer plays this track at 705.6 kHz, not 768 kHz: the comparison is at "
                              "705.6 kHz.")
    assert not v["context"]["fractional"] and v["context"]["rate_out"] == 705600
    assert v["chain"]["refused"] is None and v["chain"]["left_out"] == []
    assert len(v["seconds"]["list"]) == len(TimedHqp.FILTERS) - 1
    assert ab.q("SELECT fractional FROM hqp_ab_sittings") == [(False,)]
    # the other form's time is of the rate that plays: its filters counted again
    hqp_ab.command("form", form="chain")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "chain" and ab.phase() == "ready", 60)
    assert ab.begin(timeout=600)["phase"] == "testing"


def test_a_candidate_at_another_rate_leaves_at_its_speed_play_before_any_timing_play(ab, monkeypatch):
    """Q1: a candidate's rate is read at its first play. One owed a speed
    play that plays at another rate than his leaves there, said with its
    rate — its mark written at the key it played at, no timing play spent on
    it — and his own plays once after it, so the next start pays no switch."""
    _marks(monkeypatch, {})
    fake = ab.fake
    fake.params["ringy"] = Params(rate=768000)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(go=False, timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped"
    assert v["dropped"] == [{"name": "ringy", "speed": None, "line": None, "why": (
        "Left out: it plays at 768 kHz here, and your DAC's display would show it.")}]
    assert ab.q("SELECT rate_out FROM hqp_dsp_samples WHERE source = 'sitting' AND filter = 'ringy'") == [(768000,)]
    ringy = fake.FILTERS.index("ringy")
    assert sum(1 for _, _, x1 in fake.sets if x1 == ringy) == 1         # its speed play alone
    after = [fake.FILTERS[x1] for t, _, x1 in fake.sets
             if t > next(t for t, _, x1 in fake.sets if x1 == ringy)]
    timed = [n for n in after if n in s.timings]
    assert "ringy" not in s.timings and all(t.start < 1.0 for t in s.timings.values()), s.timings
    assert timed, after


def test_a_multichannel_track_has_its_filters_measured_on_the_track_itself(ab, monkeypatch, tmp_path):
    """AB-5 Q5 (a), the design session 2026-12-10: the benchmark makes no
    signal for a multichannel source, so no speed could be read there and a
    node without marks had nothing to compare. The speed play is a stretch
    of the track itself, at the warm-up's level, written at the track's key."""
    from playback import hqp_benchmark, hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    monkeypatch.setattr(hqp_ab, "_track", lambda mgr: {
        "track_id": None, "title": "Six", "artist": "Artist", "path": str(tmp_path / "song.flac"),
        "offset": 0.0, "length": 120.0, "rate": 44100, "channels": 6})
    fake = ab.fake
    fake.src_channels = 6
    signals = []
    monkeypatch.setattr(hqp_benchmark, "ensure_signal", lambda rate: signals.append(rate))
    v = hqp_ab.open_sitting("chain")
    assert v["chain"]["refused"] is None and v["chain"]["left_out"] == [] and v["prep"]["measured"] > 1
    v = ab.begin(timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "testing" and signals == []
    assert (0.0, hqp_ab.SPEED_CUT_MAX_S) in fake.cuts.values()
    # at the warm-up's level: lowered before the first play
    sent = [(c, a) for c, a in fake.commands if c in ("Volume", "Play")]
    assert sent[0][0] == "Volume" and float(sent[0][1]["value"]) == -60.0, sent[:3]
    read = ab.q("SELECT filter, src_channels, rate_out FROM hqp_dsp_samples WHERE source = 'sitting'")
    assert {f for f, _, _ in read} == {s.yours, *s.pool} and {(c, r) for _, c, r in read} == {(6, 705600)}


def test_a_candidate_measured_too_slow_is_listed_once_with_its_speed_before_the_first_step(ab, monkeypatch):
    """The owner, 2026-12-10 (§ 1): "too-slow ones dropped, each dropped
    listed with its measured speed" — once, before the first step, beside
    the line that keeps up; the test waits for his tap, and the result does
    not say it again."""
    _marks(monkeypatch, {})
    ab.fake.params["ringy"].speed = 0.8
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.command("go")            # only while the list waits for it
    v = ab.begin(go=False, timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped" and v["step"] is None
    assert v["dropped"] == [{"name": "ringy", "speed": 0.8, "line": s.line["no"],
                             "why": "Too slow here, measured just now: 0.8×"}]
    assert ab.q("SELECT round(process_speed::numeric, 2)::float FROM hqp_dsp_samples "
                "WHERE source = 'sitting' AND filter = 'ringy'") == [(0.8,)]
    played = len(s.fragments)
    assert not ab.wait(lambda: ab.phase() != "dropped" or len(s.fragments) > played, 3)
    hqp_ab.command("go")
    ab.wait_phase("testing")
    ab.answer("same")
    hqp_ab.command("stop")
    v = ab.wait_phase("result", "ended")
    assert v["result"]["dropped"] == [] and "ringy" not in [h["name"] for h in v["result"]["heard"]]


def test_one_a_warm_up_between_steps_leaves_out_is_said_with_the_result(ab, monkeypatch):
    """AB-5: a candidate the answers reach later is measured between two
    steps; too slow, it leaves there. Nothing interrupts the listening for
    it: the result says it, with its speed."""
    _marks(monkeypatch, {})
    monkeypatch.setattr(S, "POOL_MAX", 1)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "testing" and v["dropped"] == []
    for n in TimedHqp.FILTERS:
        if n not in s.timings:
            ab.fake.params[n].speed = 0.8
    for _ in range(8):
        assert ab.wait(lambda: ab.phase() != "testing"
                       or (hqp_ab.view().get("step") or {}).get("replay"), 600)
        if ab.phase() != "testing":
            break
        assert hqp_ab.view()["dropped"] == []
        ab.answer("same")
    if ab.phase() == "testing":
        hqp_ab.command("stop")
    v = ab.finish()
    later = v["result"]["dropped"]
    assert later and v["dropped"] == []
    assert {(d["speed"], d["line"]) for d in later} == {(0.8, s.line["no"])}
    assert not {d["name"] for d in later} & {h["name"] for h in v["result"]["heard"]}


def test_the_time_getting_ready_takes_is_this_hqplayers_own_measured_plays(ab, monkeypatch):
    """The owner, 2026-12-10: "a range, never a guess dressed as a figure".
    Where this HQPlayer has measured plays in the mode, a speed play's span
    is theirs — the 10th to the 90th percentile of Play until the readings
    settled — not the stand-in used on a node with none."""
    from playback import hqp_load
    _marks(monkeypatch, {})
    for k, settle in enumerate((3.0, 4.0, 5.0, 6.0, 7.0)):
        hqp_load.write(hqp_load.Sample(
            endpoint_id=ab.endpoint_id, source="benchmark", mode="PCM", rate_out=352800, filter=f"f{k}",
            shaper="s0", matrix_profile=None, convolution=False, adaptive=False, src_rate=44100,
            src_bits=24, src_channels=2, src_sdm=False, process_speed=2.0, dropout=None,
            settled=True, init_s=2.0, settle_s=settle))
    v = hqp_ab.open_sitting("chain")
    prep = v["prep"]
    assert prep["measured"] == prep["plays"] > 1
    assert (prep["lo_s"], prep["hi_s"]) == (round(prep["measured"] * (5.4 + 2)), round(prep["measured"] * (8.6 + 6)))


# -- review round 1 ----------------------------------------------------------------------------

def test_the_default_at_the_end_is_the_winner_only_when_the_sitting_ran_to_its_end(ab):
    """C4 (the owner, 2026-12-10): "Stop with a winner so far opens the same
    end, default Keep mine". Run to its end, the end's first button is the
    winner's; cut short (its own tests: a Stop, a break) it is his own."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    for a in ("better",) + ("same",) * 12:
        assert ab.wait(lambda: ab.phase() != "testing"
                       or (hqp_ab.view().get("step") or {}).get("replay"), 120)
        if ab.phase() != "testing":
            break
        ab.answer(a)
    v = ab.finish()
    r = v["result"]
    assert v["phase"] == "result" and r["make"] and not r["lighter"]
    assert r["head"] == f"You preferred {r['picked']}." and r["keep_first"] is False


def test_the_end_says_which_one_he_preferred_when_a_lighter_one_took_its_place(ab):
    """Review round 1: X preferred, then "no difference" between X and a
    faster Y — Y is the one to beat and the one offered, and the end said
    "You preferred Y". It says what he answered."""
    for n in TimedHqp.FILTERS:
        ab.speeds[n] = {"class": "ok", "speed": 2.0 if n == "xla" else 5.0}
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin()
    s = hqp_ab._sitting
    _answerable(ab)
    x = s.chain.pending.name
    for f in [*s.all_filters, s.search.by_name[x]]:
        if f.name == x:
            object.__setattr__(f, "speed", 3.0)     # the next one, at 5.0×, is over 10 % faster
    ab.answer("better")
    _answerable(ab)
    y = s.chain.pending.name
    assert s.chain.pending.ref == x
    ab.answer("same")
    hqp_ab.command("stop")
    v = ab.wait_phase("result")
    r = v["result"]
    assert r["picked"] == y and r["make"] and not r["lighter"]
    assert r["head"] == f"So far you preferred {x}, and heard no difference between it and {y}."
    assert r["sub"] == f"{y} is the lighter of the two here: it runs at 5.0×, {x} at 3.0×; yours, xla, at 2.0×."
    assert {h["name"]: h["tag"] for h in r["heard"]} == {"xla": "yours", x: "better", y: "lighter"}


def test_a_second_chosen_under_two_filters_says_nothing_in_find_my_filter(ab, monkeypatch):
    """Review round 1: a second chosen for the pair, then Find my filter —
    when the chain's warm-up left that filter out, the pair's refusal
    ("… Choose another.") showed over the chain's steps."""
    _marks(monkeypatch, {})
    ab.fake.params["ringy"].speed = 0.8
    hqp_ab.open_sitting("pair", "ringy")
    ab.wait_phase("ready")
    hqp_ab.command("form", form="chain")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "chain" and ab.phase() == "ready", 60)
    v = ab.begin(go=False, timeout=600)
    assert v["phase"] == "dropped" and [d["name"] for d in v["dropped"]] == ["ringy"]
    assert v["say"] is None and v["second"] is None


def test_a_filter_hqplayer_refuses_at_start_leaves_by_name_and_the_rest_goes_on(ab):
    """Review round 1: a refusal in Start's warm-up — HQPlayer would not set
    a candidate — ended the whole sitting as failed. The candidate leaves,
    with HQPlayer's own word, and the rest is compared."""
    ab.fake.refuse = {"ringy"}
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(go=False, timeout=600)
    assert v["phase"] == "dropped" and [d["name"] for d in v["dropped"]] == ["ringy"]
    assert v["dropped"][0]["why"] == "HQPlayer refused it just now (Filter not available in this mode)"
    assert v["dropped"][0]["speed"] is None
    hqp_ab.command("go")
    ab.wait_phase("testing")
    ab.answer("same")
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"
    why = {r["name"]: r["why"] for r in hqp_ab.view()["chain"]["left_out"]}
    assert why["ringy"] == "HQPlayer refused it just now (Filter not available in this mode)"


def test_the_pairs_second_hqplayer_refuses_is_refused_by_name_and_the_sheet_stays(ab):
    """Review round 1 (the brief: "one that cannot keep up gets a refusal
    naming it and why"): the same refusal in the pair's warm-up names the
    second and leaves the first screen open for another."""
    ab.fake.refuse = {"ringy"}
    hqp_ab.open_sitting("pair", "ringy")
    ab.wait_phase("ready")
    v = ab.begin(timeout=600)
    assert v["phase"] == "ready" and v["second"] is None
    assert v["say"]["line"] == ("ringy cannot be compared here: HQPlayer refused it just now (Filter not "
                                "available in this mode). Choose another.")
    assert "ringy" not in [f["name"] for f in v["seconds"]["list"]]
    hqp_ab.command("stop")
    ab.wait_phase("ended", "result")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"


def test_his_first_play_that_paid_a_build_is_measured_again_at_the_rate_that_plays(ab, monkeypatch):
    """Review round 1: his filter's first play says the rate and may pay a
    cold build. The re-key at that play skipped the second measure of his
    start, so the build stayed his start: said as slow, and in every
    silence beside him."""
    monkeypatch.setattr(S, "START_MAX_S", 0.8)
    fake = ab.fake
    fake.adaptive = 352800
    real, cold = fake._play, []

    def first_cold(now):
        _, kind, _, _, _ = fake._now_seg(now)
        if kind in ("off", "tail") and not cold and fake.slots["x1"] == 0:
            cold.append(now)
            f = fake.params["xla"]
            fake.params["xla"] = Params(**{**f.__dict__, "b": 1.5})
            real(now)
            fake.params["xla"] = f
            return
        real(now)
    fake._play = first_cold
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(timeout=600)
    s = hqp_ab._sitting
    assert cold and v["phase"] in ("testing", "dropped") and v["context"]["rate_out"] == 352800
    assert v["own_slow"] is None and s.timings[s.yours].start < 0.8, s.timings[s.yours]


def test_a_sitting_that_died_on_its_first_screen_writes_no_filter_over_a_change_in_hqplayers_window(ab):
    """Review round 1: the sheet now waits on its first screen with the row
    open and nothing set. A row with no `last_set` and nothing being sent
    never wrote the slot, so its recovery puts no filter back — a change
    made in HQPlayer's window meanwhile is the person's."""
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'xla')""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("mp")          # his change, in HQPlayer's window
    hqp_ab.recover(ab.endpoint_id, hl.selected())
    assert _wait(lambda: ab.q("SELECT ended::text, owed FROM hqp_ab_sittings")[0] == ("failed", False), 10)
    assert fake.FILTERS[fake.slots["x1"]] == "mp" and fake.sets == []


# -- review round 2 -----------------------------------------------------------------------------

def test_the_filter_being_sent_is_on_the_row_before_hqplayer_hears_it(ab, monkeypatch):
    """Review round 2: a sitting's first SetFilter can be a candidate's (its
    speed play, his own filter holding a mark; a "Try it"), and the row's
    mark was written only after HQPlayer's answer. The name goes on the row
    before the send, every time."""
    notes = []
    real = hqp_ab.Sitting._note_row

    def note(self, **cols):
        notes.append((dict(cols), len(ab.fake.sets)))
        real(self, **cols)
    monkeypatch.setattr(hqp_ab.Sitting, "_note_row", note)
    _marks(monkeypatch, {"xla": {"class": "ok", "speed": 3.0}})      # his own holds a mark: no play of his first
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin(timeout=600)
    sets = list(ab.fake.sets)
    sent = [(c["sending"], n) for c, n in notes if c.get("sending")]
    assert sent and sent[0][0] != "xla", sent[:3]
    assert [name for name, _ in sent[:len(sets)]] == [TimedHqp.FILTERS[x1] for _, _, x1 in sets]
    assert [n for _, n in sent[:len(sets)]] == list(range(len(sets)))     # each before its own SetFilter
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)


def test_a_sitting_that_died_with_its_first_filter_sent_puts_his_own_back(ab):
    """Review round 2: the send carried out, its answer never read — the row
    has no `last_set`, and the slot holds the candidate. Before, such a row
    was closed as put back with the candidate left in his slot."""
    fake = ab.fake
    with ab.conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    from_s, length_s, tolerance_s, before_filter_nx,
                                                    before_filter_1x, before_volume, muted_to, champion, sending)
                       VALUES (%s, '6.3.3', 'pcm', '1x', FALSE, 'chain', 0, 10, 0.15, 'xla', 'xla',
                               -10, -60, 'xla', 'ringy')""", (ab.endpoint_id,))
    fake.slots["x1"] = TimedHqp.FILTERS.index("ringy")
    hqp_ab.recover(ab.endpoint_id, hl.selected())
    assert _wait(lambda: ab.q("SELECT ended::text, owed FROM hqp_ab_sittings")[0] == ("failed", False), 10)
    assert fake.FILTERS[fake.slots["x1"]] == "xla"


def test_a_failure_that_is_no_filters_own_ends_the_sitting_and_blames_no_candidate(ab, monkeypatch):
    """Review round 2: a play that fails for HQPlayer's own reason — no
    frame from the meter, no answer — was pinned on the candidate being
    warmed, and then on the next. Only HQPlayer's refusal to set a filter is
    that filter's; anything else ends the sitting, with no filter left out
    unheard."""
    _marks(monkeypatch, {})
    real = hqp_ab.Sitting._speed

    def speed(self, name, uri, token):
        if name != self.yours:
            raise hqp_ab.Refused("HQPlayer's meter showed no frame of the passage")
        return real(self, name, uri, token)
    monkeypatch.setattr(hqp_ab.Sitting, "_speed", speed)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", timeout=600)
    assert v["ended"] == "failed" and v["note"] == "HQPlayer's meter showed no frame of the passage"
    assert v["dropped"] == [] and "refused_now" not in s.screened.left_out and not s._gone
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"


def test_a_filter_hqplayer_refuses_between_two_steps_leaves_and_is_said_with_the_result(ab, monkeypatch):
    """Review round 2: the same refusal in a warm-up between two steps ended
    the sitting as failed, its answers shown nowhere. The filter leaves as
    it does at Start."""
    monkeypatch.setattr(S, "POOL_MAX", 1)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "testing"
    ab.fake.refuse = {n for n in TimedHqp.FILTERS if n not in s.timings}
    assert ab.fake.refuse
    for _ in range(8):
        assert ab.wait(lambda: ab.phase() != "testing"
                       or (hqp_ab.view().get("step") or {}).get("replay"), 600)
        if ab.phase() != "testing":
            break
        ab.answer("same")
    if ab.phase() == "testing":
        hqp_ab.command("stop")
    v = ab.finish()
    assert v["ended"] != "failed", v["note"]
    later = v["result"]["dropped"]
    assert later and {d["name"] for d in later} <= ab.fake.refuse
    assert {d["why"] for d in later} == {"HQPlayer refused it just now (Filter not available in this mode)"}


def test_a_failure_inside_the_test_shows_what_was_answered(ab):
    """Review round 2: HQPlayer failing at a step ended the sitting with one
    line and no result, though nothing is in his slot before his tap since
    AB-5: the answers were offered nowhere. They show as a Stop's do, his
    own first, with why it ended."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(timeout=600)
    assert v["phase"] == "testing"
    ab.answer("same")
    _answerable(ab)
    # every filter is warmed (the fake lists fewer than a pool holds): the
    # next step that sets one of them is where HQPlayer fails
    ab.fake.refuse = set(TimedHqp.FILTERS) - {"xla"}
    for _ in range(S.CHAIN_STEPS):
        if ab.phase() != "testing":
            break
        ab.answer("same")
    v = ab.wait_phase("result", "ended", timeout=600)
    assert v["phase"] == "result" and v["ended"] == "failed"
    assert v["say"]["line"].startswith("The comparison stopped: HQPlayer refused the filter")
    assert v["result"]["keep_first"] and [h["tag"] for h in v["result"]["heard"]][0] == "yours"
    assert len(v["result"]["heard"]) >= 2
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"


def test_long_pauses_stays_said_for_the_rest_of_a_chain_sitting(ab):
    """Review round 1, tested in round 2: the line came and went with a
    step's own silences, which told the step with the slow filter from the
    next. Once said in the chain, it stays."""
    fake = ab.fake
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    quick = fake.params[s.yours]
    fake.params[s.yours] = Params(b=5.2)
    ab.begin()
    _answerable(ab)
    assert hqp_ab.view()["long_silence"]
    fake.params[s.yours] = quick
    ab.answer("same")
    assert ab.wait(lambda: (hqp_ab.view().get("step") or {}).get("n") == 2
                   and hqp_ab.view()["step"]["replay"], 120), hqp_ab.view()
    assert s.gaps and max(s.gaps) <= S.LONG_SILENCE_S, s.gaps
    assert hqp_ab.view()["long_silence"]
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)


def _second_gone_at_the_rate_that_plays(ab, monkeypatch):
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    ab.fake.adaptive = 352800
    for name in TimedHqp.FILTERS:
        _mark(ab, name, 3.0, rate_out=705600, src_rate=44100)
    _mark(ab, "ringy", 0.8, rate_out=352800, src_rate=44100)          # too slow at the rate that plays
    hqp_ab.open_sitting("pair", "ringy")
    ab.wait_phase("ready")


def test_a_second_gone_with_the_rate_that_plays_is_said_and_the_pair_waits_for_another(ab, monkeypatch):
    """AB-5 (Q1): the second chosen for the pair is not in the list at the
    rate his filter plays at. The pair says so and stays on its first
    screen."""
    _second_gone_at_the_rate_that_plays(ab, monkeypatch)
    v = ab.begin(timeout=600)
    assert v["phase"] == "ready" and v["second"] is None
    assert v["say"]["line"] == "ringy is not in the list at 352.8 kHz: choose again."
    hqp_ab.command("stop")
    ab.wait_phase("ended", "result")
    assert ab.wait(lambda: ab.mgr.held is None, 20)


def test_a_second_gone_with_the_rate_that_plays_is_named_on_no_blind_step(ab, monkeypatch):
    """Review round 2: Find my filter, with that second still held from the
    other form, showed "ringy is not in the list…" over every blind step."""
    _second_gone_at_the_rate_that_plays(ab, monkeypatch)
    hqp_ab.command("form", form="chain")
    assert ab.wait(lambda: hqp_ab.view()["form"] == "chain" and ab.phase() == "ready", 60)
    v = ab.begin(timeout=600)
    assert v["phase"] == "testing" and v["context"]["rate_out"] == 352800
    assert v["say"] is None and v["second"] is None
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)


# -- review round 3 -----------------------------------------------------------------------------

def test_a_refusal_in_the_warm_up_still_holds_the_others_to_the_pauses_bound(ab, monkeypatch):
    """Review round 3: the refusal cut the warm-up short and its retry
    skipped those already timed, so one whose silence beside his passes the
    bound stayed in the pool. The refusal is taken inside the warm-up: both
    leave, each with its own reason."""
    monkeypatch.setattr(S, "SILENCE_MAX_S", 2.5)
    ab.fake.params["hires"] = Params(d=2.5)
    ab.fake.refuse = {"ringy"}
    # hires timed before the refusal: the order the retry skipped it in
    monkeypatch.setattr(hqp_ab.random, "sample", lambda xs, k: sorted(xs, key=lambda n: n != "hires"))
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(go=False, timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped"
    why = {d["name"]: d["why"] for d in v["dropped"]}
    assert set(why) == {"hires", "ringy"}, why
    assert why["hires"].startswith("Its delay here makes the pause ")
    assert why["ringy"] == "HQPlayer refused it just now (Filter not available in this mode)"
    assert s.pool and not {"hires", "ringy"} & set(s.pool) and "hires" not in s.timings


def test_with_nothing_left_out_the_test_begins_by_itself(ab):
    """C7: the screen that lists what the warm-up left out shows only when
    it left something out; otherwise Start goes to the first step, and
    "go" has nothing to answer."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(go=False, timeout=600)
    assert v["phase"] == "testing" and v["dropped"] == []
    with pytest.raises(hqp_ab.Refused):
        hqp_ab.command("go")
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)


@pytest.mark.parametrize("refused, owed", [
    (None, "silent"),                       # HQPlayer did not answer
    (("xla", None, False), "refused"),      # it answered, and would not take the filter
    ((None, -10.0, False), None),           # the volume alone refused: his filter is back
])
def test_a_filter_hqplayer_did_not_take_back_is_said_at_the_result_and_no_pick_is_offered(ab, monkeypatch,
                                                                                          refused, owed):
    """Review rounds 3 and 4: with HQPlayer gone quiet at the end the result
    still said "Nothing changed in HQPlayer" and offered the pick, while the
    filter last played sat in his slot until the put-back at HQPlayer's
    next answer. Said by its cause — silent, or refusing the filter — and
    not at all where only the volume was refused (the report's)."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin(timeout=600)
    ab.answer("better")
    _answerable(ab)

    def not_put_back(self):
        self.refused = refused
        return False
    monkeypatch.setattr(hqp_ab.Sitting, "_put_back", not_put_back)
    hqp_ab.command("stop")
    v = ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    r = hqp_ab.view()["result"]
    assert v["phase"] == "result" and r.get("owed") == owed and r["make"] is (owed is None)


def test_hqplayer_failing_before_any_answer_ends_the_sitting_with_its_line_alone(ab):
    """Review round 3: with nothing answered there is no result to show —
    the pair's had none, the chain's said "Your filter stays" over the
    failure."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(timeout=600)
    assert v["phase"] == "testing"
    _answerable(ab)
    ab.fake.refuse = set(TimedHqp.FILTERS) - {"xla"}
    hqp_ab.command("replay", side="both")
    v = ab.wait_phase("ended", "result", timeout=600)
    assert v["phase"] == "ended" and v["ended"] == "failed" and v["result"] is None
    assert v["note"].startswith("HQPlayer refused the filter")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"


def test_a_speed_play_that_stops_once_is_started_again_and_only_a_second_stop_takes_the_filter_out(ab, monkeypatch):
    """The design session, 2026-12-10 (O7): a candidate leaves unread only
    by the benchmark's own standard — stopped again after its one re-Play,
    never having moved. A transient stop takes none out."""
    _marks(monkeypatch, {})
    ab.fake.balk = {"ringy": 1, "hires": 2}
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(go=False, timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped"
    assert [(d["name"], d["why"]) for d in v["dropped"]] == [("hires", hqp_ab.WORDS["unread"])]
    assert "ringy" in s.pool and "ringy" in s.timings
    read = {f for f, in ab.q("SELECT filter FROM hqp_dsp_samples WHERE source = 'sitting'")}
    assert "ringy" in read and "hires" not in read
    assert ab.fake.balk == {"ringy": 0, "hires": 0}


# -- review round 4 -----------------------------------------------------------------------------

def test_a_speed_play_cut_short_once_it_ran_ends_the_sitting_and_blames_no_candidate(ab, monkeypatch):
    """Review round 4: Settle's own endings that are "not the DSP falling
    behind" — stopped, starved, silent once it ran — left the candidate as
    unread, though they say nothing of the filter (the benchmark measures
    such a point again). Only HQPlayer's answer at Play is the filter's."""
    _marks(monkeypatch, {})
    real = hqp_ab.Sitting._speed

    def speed(self, name, uri, token):
        v = real(self, name, uri, token)
        return v if name == self.yours else {"failed": "it stopped at 3.50× — not the DSP falling behind"}
    monkeypatch.setattr(hqp_ab.Sitting, "_speed", speed)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", timeout=600)
    assert v["ended"] == "failed"
    assert v["note"] == "A filter's speed could not be measured: it stopped at 3.50× — not the DSP falling behind"
    assert v["dropped"] == [] and not s._gone and "unread" not in s.screened.left_out
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"


def test_a_filter_hqplayer_refused_leaves_no_mark_of_a_send(ab, monkeypatch):
    """Review rounds 3 and 4: the name on the row before the send is taken
    off at HQPlayer's error answer — the slot is as it was, and that filter
    set in HQPlayer's window later is the person's, not the sitting's to
    write over."""
    ab.fake.refuse = {"ringy"}
    # ringy last: no later set of the warm-up clears the mark for it
    monkeypatch.setattr(hqp_ab.random, "sample", lambda xs, k: sorted(xs, key=lambda n: n == "ringy"))
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    v = ab.begin(go=False, timeout=600)
    s = hqp_ab._sitting
    assert v["phase"] == "dropped" and ab.fake.refused == ["ringy"]
    assert s.sending is None and s.set_now != "ringy"
    assert ab.q("SELECT sending, last_set FROM hqp_ab_sittings")[0] == (None, s.set_now)


@pytest.mark.parametrize("mark, said", [
    ({"class": "ok", "speed": 2.0}, "That is under half your filter's speed here."),
    ({"class": "tight", "speed": 1.2}, "That is close to what this computer keeps up with."),
])
def test_the_end_says_what_the_winner_costs_by_the_costly_rule(ab, mark, said):
    """C5 (the owner, 2026-12-10): "Today's costly rule still decides what
    the end says about cost" — the sentence itself was asserted nowhere."""
    for n in TimedHqp.FILTERS:
        ab.speeds[n] = {"class": "ok", "speed": 5.0} if n == "xla" else dict(mark)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin(timeout=600)
    ab.answer("better")
    _answerable(ab)
    hqp_ab.command("stop")
    v = ab.wait_phase("result")
    r = v["result"]
    assert r["picked"] not in (None, "xla") and r["make"]
    assert r["sub"] == f"It runs at {mark['speed']:.1f}× here; yours, xla, at 5.0×. {said}"


def test_a_pick_hqplayer_refuses_is_not_said_as_made(ab):
    """Review round 4: the DSP change reports a refused knob and raises
    nothing; the sheet then said "X is your filter now" beside HQPlayer's
    refusal. Not made: offered still."""
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.begin(timeout=600)
    ab.answer("better")
    _answerable(ab)
    hqp_ab.command("stop")
    v = ab.wait_phase("result")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    champ = v["result"]["picked"]
    ab.fake.refuse = {champ}
    out = hqp_ab.adopt()
    assert out["failed"] and ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"
    r = hqp_ab.view()["result"]
    assert r["make"] and not r.get("made")
    ab.fake.refuse = set()
    hqp_ab.adopt()
    assert hqp_ab.view()["result"]["made"] and ab.fake.FILTERS[ab.fake.slots["x1"]] == champ


def test_hqplayer_going_quiet_in_a_speed_play_ends_the_sitting_and_blames_no_candidate(ab, monkeypatch):
    """Review round 3, tested after the verifier: five Status reads with no
    answer during a candidate's speed play are HQPlayer's failure — the
    sitting ends, and no filter is left out as unread."""
    _marks(monkeypatch, {})
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    s = hqp_ab._sitting
    real, quiet = s.link, {"left": 5}

    class Quiet:
        def __call__(self, method, *args, **kw):
            if method == "get_status" and quiet["left"] and ab.fake.FILTERS[ab.fake.slots["x1"]] != "xla":
                quiet["left"] -= 1
                return None
            return real(method, *args, **kw)

        def __getattr__(self, name):
            return getattr(real, name)
    s.link = Quiet()
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", timeout=600)
    assert v["ended"] == "failed" and v["note"].startswith("HQPlayer stopped reporting its status")
    assert quiet["left"] == 0 and v["dropped"] == [] and not s._gone
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"


# -- the live sitting of 2026-12-11 (AB-5b) ---------------------------------------------------------

class _Building:
    """The sitting's link while HQPlayer builds a filter in silence for
    `seconds` from its Play's answer, as the lab's HQPlayer 6.4.2 did: each
    ask waits the link's whole answer wait and ends as the link's own
    _Silent (its connection replaced) — or is answered inside that wait,
    once the build is over. What was sent into the silence HQPlayer carries
    out when it is free. `name`: the filter that builds so, or the first
    that is not their own."""

    def __init__(self, ab, name=None, seconds=48.0, restarted=None, gone=None, runs=0.0):
        self.ab, self.name, self.seconds = ab, name, seconds
        # `runs`: it plays that long first and then sticks — no build's silence
        # `gone`: that many seconds from Play it is gone for good, past the
        # link's reconnect pauses (the kernel ended it and nothing starts it):
        # powered off as the sitting finds it gone, so the attach at the
        # hold's release finds no HQPlayer either and the put-back stays
        # owed — answered there, it was put back under the test's read (B-526)
        self.runs, self.gone, self.gone_at, self.since = runs, gone, None, 0.0
        # restarted out of the build that many seconds from Play — or
        # "limit": as the ask after the first silent one ends, the build
        # limit's last on a 45 s link. The connection closes under the ask
        # in flight, HQPlayer is back stopped, what was sent into the
        # silence gone with the old process
        self.restarted = restarted
        self.real = hqp_ab._sitting.link
        self.until, self.restart_at, self.late, self.silent = None, None, [], []
        hqp_ab._sitting.link = self

    def __call__(self, method, *args, **kw):
        from playback import hqp_benchmark as bench
        fake, clock = self.ab.fake, self.ab.clock
        self._if_gone(method)
        if self.until is not None and self.since <= clock.monotonic() < self.until:
            wait = self.real.c.waits.get({"get_status": "Status", "pause": "Pause"}.get(method),
                                         self.real.c.timeout)
            ends = min(t for t in (self.until, self.restart_at, self.gone_at) if t is not None)
            clock.sleep(min(wait, ends - clock.monotonic()))
            self._if_gone(method)
            if (self.restarted == "limit" and self.silent
                    or self.restart_at is not None and clock.monotonic() >= self.restart_at):
                self.until, self.restart_at, self.restarted, self.late = clock.monotonic(), None, None, []
                fake._stop(clock.monotonic())
                self.real.c.losses += 1
                raise bench._Reopened(f"{method}: connection closed")
            if clock.monotonic() < self.until:
                self.silent.append((method, round(wait)))
                if method != "get_status":
                    self.late.append((method, args, kw))
                raise bench._Silent(f"{method}: no answer within {wait:.0f} s")
        for late in self.late:
            self.real(late[0], *late[1], **late[2])
        self.late = []
        playing = fake.FILTERS[fake.slots["x1"]]
        builds = (method == "play" and self.until is None
                  and (playing == self.name or (self.name is None and playing != "xla")))
        if builds:
            self.name = playing
            if not self.runs:
                fake.params[playing].b = self.seconds
        out = self.real(method, *args, **kw)
        if builds:
            self.since = clock.monotonic() + self.runs
            self.until = self.since + self.seconds
            if isinstance(self.restarted, float):
                self.restart_at = clock.monotonic() + self.restarted
            if self.gone is not None:
                self.gone_at = clock.monotonic() + self.gone
            fake.params[playing].b = 0.05       # built once, it starts at once the next time
        return out

    def _if_gone(self, method):
        from playback import hqp_benchmark as bench
        if self.gone_at is not None and self.ab.clock.monotonic() >= self.gone_at:
            self.ab.fake.close()
            raise bench._Lost(f"{method}: connection refused")

    def __getattr__(self, name):
        return getattr(self.real, name)


def _one_silent_build(ab, monkeypatch, name=None, seconds=48.0, **kw):
    """A sitting at its first screen whose link meets one silent build; the
    benchmark's wait reads the sitting's clock."""
    from playback import hqp_benchmark
    monkeypatch.setattr(hqp_benchmark, "time", ab.clock)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    return _Building(ab, name, seconds, **kw)


def test_a_filter_hqplayer_builds_in_silence_is_waited_for_and_read(ab, monkeypatch):
    """The live sitting of 2026-12-11: poly-sinc-mp built for 48 s with
    HQPlayer answering nothing, the link's 45 s ran out and the sitting
    ended "Status: no answer within 45 s". A build's silence is waited out
    as a benchmark point's is; the filter is read and stays."""
    _marks(monkeypatch, {})
    link = _one_silent_build(ab, monkeypatch, seconds=48.0)
    v = ab.begin(go=False, timeout=900)
    assert v["phase"] == "testing" and v["dropped"] == [], v
    assert link.silent == [("get_status", 45)]
    assert link.name in hqp_ab._sitting.pool
    assert link.name in {f for f, in ab.q("SELECT filter FROM hqp_dsp_samples WHERE source = 'sitting'")}
    assert ab.q("SELECT count(*) FROM hqp_ab_slow_starts") == [(0,)]


def test_a_filter_silent_past_the_build_limit_leaves_with_its_mark_and_is_not_asked_again(ab, monkeypatch):
    """The same sitting's third try: poly-sinc-long-mp built for 153 s, the
    sitting ended, and with no mark left every later one met it again. Past
    the benchmark's build limit the filter leaves as a start over that
    limit — measured, this build's own answer at this key — the sitting
    goes on once HQPlayer answers, and a later sitting reads the mark."""
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    link = _one_silent_build(ab, monkeypatch, seconds=153.0)
    told = []
    publish = hqp_ab.Sitting._publish

    def published(self):
        told.append(self.building)
        publish(self)
    monkeypatch.setattr(hqp_ab.Sitting, "_publish", published)
    v = ab.begin(go=False, timeout=1800)
    slow = link.name
    # the limit is the benchmark's minute on the sitting's 45 s link too: the
    # ask after the one that met the silence waits what is left of it
    assert link.silent[:3] == [("get_status", 45), ("get_status", 15), ("get_status", 45)]
    assert v["phase"] == "dropped", v
    assert [(d["name"], d["why"]) for d in v["dropped"]] == [(slow, hqp_ab.WORDS["slow_start"])]
    said = [b for i, b in enumerate(told) if i == 0 or b != told[i - 1]]
    assert said == [None, "long", "left", None], said
    (name, end, build_s), = ab.q("SELECT filter, build_end::text, build_s FROM hqp_ab_slow_starts")
    assert (name, end) == (slow, "answered") and 150 <= build_s <= 154
    assert slow not in {f for f, in ab.q("SELECT filter FROM hqp_dsp_samples WHERE source = 'sitting'")}
    hqp_ab.command("go")
    ab.wait_phase("testing")
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    hqp_ab.close()
    sets = len(ab.fake.sets)
    v = hqp_ab.open_sitting("chain")
    assert {"name": slow, "why": hqp_ab.WORDS["slow_start"], "try": False} in v["chain"]["left_out"]
    ab.wait_phase("ready")
    ab.begin(timeout=900)
    index = TimedHqp.FILTERS.index(slow)
    assert all(x1 != index for _, _, x1 in ab.fake.sets[sets:])
    assert ab.q("SELECT count(*) FROM hqp_ab_slow_starts") == [(1,)]


@pytest.mark.parametrize("when, marked", [("inside the limit", []), ("past it", [None])])
def test_a_stop_in_a_builds_silence_ends_the_wait_and_their_filter_goes_back_at_hqplayers_answer(
        ab, monkeypatch, when, marked):
    """The wait for a silent HQPlayer has no bound of its own past the
    limit (a build may run for minutes): a Stop ends it at its next ask —
    with no answer of the build's when it came inside the limit, and with
    the mark, its end unseen, past it. Their filter's put-back is the
    silent HQPlayer's to take: here it answers while the put-back asks."""
    _marks(monkeypatch, {})
    link = _one_silent_build(ab, monkeypatch, seconds=153.0)
    hqp_ab.command("begin")
    assert ab.wait(lambda: link.silent if when == "inside the limit" else hqp_ab.view()["building"] == "left", 600)
    hqp_ab.command("stop")
    v = ab.wait_phase("result", "ended", timeout=1800)
    assert v["ended"] == "stopped", v
    assert [end for end, in ab.q("SELECT build_end::text FROM hqp_ab_slow_starts")] == marked
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    _put_backs_over()
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla" and ab.fake.volume == -10.0
    assert ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("stopped", False)]


@pytest.mark.parametrize("at", [50.0, "limit", 100.0])
def test_hqplayer_restarted_out_of_a_build_ends_the_sitting_and_the_filter_reads_too_heavy(ab, monkeypatch, at):
    """The benchmark's standard (BENCH-GUARD-1 Gap 2): a connection closed
    under a long silence and HQPlayer back stopped is a restart out of the
    build — the kernel's, for memory, or the person's. The sitting ends,
    never a "Try it" going on against it; the mark reads "Ended HQPlayer
    here" at the next one. Inside the limit, past it, or at its last ask
    (round 2: the wait past the limit began anew there, the closed
    connection forgotten, and read the restart as a build that ended)."""
    from playback import hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    _one_silent_build(ab, monkeypatch, name="ext2", seconds=153.0, restarted=at)
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", "dropped", "testing", timeout=1800)
    assert (v["phase"], v["ended"]) == ("ended", "failed"), v
    note = re.fullmatch(r"HQPlayer was restarted after (\d+) s of silence building it", v["note"])
    after = 60.0 if at == "limit" else at
    assert note and after - 2 <= int(note[1]) <= after + 2, v["note"]
    (name, end, build_s), = ab.q("SELECT filter, build_end::text, build_s FROM hqp_ab_slow_starts")
    assert (name, end) == ("ext2", "ended") and after - 2 <= build_s <= after + 2
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    hqp_ab.close()
    v = hqp_ab.open_sitting("chain")
    assert {"name": "ext2", "why": hqp_ab.WORDS["too_heavy"], "try": False} in v["chain"]["left_out"]


def test_hqplayer_restarted_under_a_speed_play_that_ran_ends_the_sitting_and_leaves_no_mark(ab, monkeypatch):
    """Stuck once it played, then restarted: no build, so no start's answer
    is kept — and the link's own failure, where it read as a speed that
    could not be measured and a "Try it" went on against the restarted
    HQPlayer (review round 2)."""
    _marks(monkeypatch, {})
    _one_silent_build(ab, monkeypatch, name="ext2", seconds=153.0, runs=3.0, restarted=55.0)
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", "dropped", "testing", timeout=1800)
    assert (v["phase"], v["ended"]) == ("ended", "failed"), v
    assert re.fullmatch(r"HQPlayer was restarted after \d+ s of silence building it", v["note"]), v["note"]
    assert ab.q("SELECT count(*) FROM hqp_ab_slow_starts") == [(0,)]
    assert ab.wait(lambda: ab.mgr.held is None, 20)


def test_hqplayer_gone_in_a_build_ends_the_sitting_with_that_and_is_asked_nothing_more_by_the_warm_up(ab, monkeypatch):
    """Gone past the reconnect pauses out of a long silence: ended in the
    build (the kernel's end for memory on a box whose unit does not restart
    it). The warm-up's own Stop and volume are not sent after it — they
    waited an answer out and their failure took the note's place (review
    round 2); the put-back is owed."""
    _marks(monkeypatch, {})
    _one_silent_build(ab, monkeypatch, name="ext2", seconds=153.0, gone=50.0)
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", "dropped", "testing", timeout=1800)
    assert (v["phase"], v["ended"]) == ("ended", "failed"), v
    assert re.fullmatch(r"HQPlayer went away after \d+ s of silence building it \(get_status: connection refused\)",
                        v["note"]), v["note"]
    assert ab.q("SELECT filter, build_end::text FROM hqp_ab_slow_starts") == [("ext2", "ended")]
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.q("SELECT ended::text, owed FROM hqp_ab_sittings") == [("failed", True)]


def test_a_build_that_ends_stopped_has_its_speed_play_made_again(ab, monkeypatch):
    """HQPlayer out of a build's silence stopped — built, and its Play gone
    with the wait: the speed play is made again from its start, once, as
    the benchmark makes its point again; the filter is read and stays."""
    _marks(monkeypatch, {})
    link = _one_silent_build(ab, monkeypatch, name="ext2", seconds=48.0)
    ab.fake.balk = {"ext2": 1}
    v = ab.begin(go=False, timeout=900)
    assert v["phase"] == "testing" and v["dropped"] == [], v
    assert link.silent == [("get_status", 45)] and "ext2" in hqp_ab._sitting.pool
    assert "ext2" in {f for f, in ab.q("SELECT filter FROM hqp_dsp_samples WHERE source = 'sitting'")}


@pytest.mark.parametrize("form, seconds, silent", [
    # one rule in both forms: an ask whose answer wait ends at the bound goes
    # unanswered — the chain's Status, asked 45 s from Play; the pair's Pause
    ("chain", 153.0, [("get_status", 45), ("get_status", 45)]),
    ("chain", 100.0, [("get_status", 45)]),
    ("pair", 153.0, [("pause", 90), ("get_status", 45)]),
    ("pair", 100.0, [("pause", 90)]),
])
def test_a_filter_of_known_speed_silent_in_its_build_at_the_bound_leaves_with_its_mark(
        ab, monkeypatch, form, seconds, silent):
    """The sibling of the live sitting's silence (AB-5b): a candidate whose
    speed is known at the key has no speed play, so its first play is the
    timing play — where a build past FIRST_FRAME_S ended the sitting on a
    meter that showed nothing, the put-back sent into the silence, and
    every later sitting the same. Silent through the bound, it leaves with
    the slow-start mark, which holds beside its measured speed; a later
    sitting does not meet it. A build that ends ten seconds past the bound
    is marked as one that ends a minute past it, in the chain as in the
    pair (the chain's Status waited the link's 45 s from the bound, and a
    build of 90 to 135 s answered it: no mark)."""
    from playback import hqp_benchmark, hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    monkeypatch.setattr(hqp_benchmark, "time", ab.clock)
    for name in TimedHqp.FILTERS:
        _mark(ab, name, 2.0, rate_out=705600, src_rate=44100)
    hqp_ab.open_sitting(form, *(["ext2"] if form == "pair" else []))
    ab.wait_phase("ready")
    link = _Building(ab, "ext2" if form == "pair" else None, seconds)
    if form == "pair":
        hqp_ab.command("begin")

        def refused():
            v = hqp_ab.view()
            return v["phase"] == "ended" or (v["phase"] == "ready" and v["say"] is not None)
        assert ab.wait(refused, 1800), hqp_ab.view()
        v = hqp_ab.view()
        assert v["phase"] == "ready" and v["second"] is None, v
        assert v["say"]["line"] == "ext2 cannot be compared here: over a minute to start here. Choose another."
    else:
        v = ab.begin(go=False, timeout=1800)
        assert v["phase"] == "dropped", v
        assert [(d["name"], d["why"]) for d in v["dropped"]] == [(link.name, hqp_ab.WORDS["slow_start"])]
    slow = link.name
    assert link.silent == silent
    (name, build_end, build_s), = ab.q("SELECT filter, build_end::text, build_s FROM hqp_ab_slow_starts")
    assert (name, build_end) == (slow, "answered") and seconds - 3 <= build_s <= seconds + 16
    assert ab.q("SELECT count(*) FROM hqp_dsp_samples WHERE source = 'sitting'") == [(0,)]      # no speed play
    if form == "chain":
        hqp_ab.command("go")
        ab.wait_phase("testing")
    hqp_ab.command("stop")
    ab.wait_phase("result", "ended")
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla"
    hqp_ab.close()
    sets = len(ab.fake.sets)
    v = hqp_ab.open_sitting("chain")
    assert {"name": slow, "why": hqp_ab.WORDS["slow_start"], "try": False} in v["chain"]["left_out"]
    assert slow in {r["name"] for r in v["seconds"]["left_out"]}
    ab.wait_phase("ready")
    ab.begin(timeout=900)
    assert all(x1 != TimedHqp.FILTERS.index(slow) for _, _, x1 in ab.fake.sets[sets:])


@pytest.mark.parametrize("how, marks", [("silent", [("xla", "answered")]), ("says so", [])])
def test_their_own_filter_not_started_at_its_timing_plays_bound_ends_the_sitting(ab, monkeypatch, how, marks):
    """Their own filter's speed known, its build met in the timing play:
    nothing can be compared with it here, and the sitting ends saying so
    once HQPlayer answers — with the start's mark where HQPlayer was silent
    in it, none where it answered that it was still building."""
    from playback import hqp_benchmark, hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    monkeypatch.setattr(hqp_benchmark, "time", ab.clock)
    for name in TimedHqp.FILTERS:
        _mark(ab, name, 2.0, rate_out=705600, src_rate=44100)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    if how == "silent":
        _Building(ab, "xla", 153.0)
    else:
        ab.fake.building_said, ab.fake.params["xla"].b = True, 153.0
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", "dropped", "testing", timeout=1800)
    assert (v["phase"], v["ended"], v["note"]) == ("ended", "failed", hqp_ab.OWN_SLOW_START.format(name="xla")), v
    assert ab.q("SELECT filter, build_end::text FROM hqp_ab_slow_starts") == marks
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla" and ab.fake.volume == -10.0


def test_an_hqplayer_that_answers_still_building_at_the_bound_leaves_the_filter_this_sitting_alone(ab, monkeypatch):
    """An Embedded answers through a build: playing, nothing out yet. Past
    the bound that is the benchmark's `unstarted`, which an output that
    stopped starting anything answers too (round 2: a mark on it kept the
    filter out of every later sitting on an answer the benchmark itself
    asks again). The filter leaves this sitting and nothing is kept."""
    from playback import hqp_benchmark, hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    monkeypatch.setattr(hqp_benchmark, "time", ab.clock)
    for name in TimedHqp.FILTERS:
        _mark(ab, name, 2.0, rate_out=705600, src_rate=44100)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.fake.building_said, ab.fake.params["ext2"].b = True, 153.0
    v = ab.begin(go=False, timeout=1800)
    assert v["phase"] == "dropped", v
    assert [(d["name"], d["why"]) for d in v["dropped"]] == [("ext2", hqp_ab.WORDS["long_start"])]
    assert ab.q("SELECT count(*) FROM hqp_ab_slow_starts") == [(0,)]
    hqp_ab.command("go")
    assert ab.wait_phase("testing")["phase"] == "testing"


def test_a_first_frame_that_comes_late_from_an_hqplayer_that_answers_is_no_slow_start(ab, monkeypatch):
    """A mark keeps a filter out of every later sitting at its key, so it
    is written on HQPlayer's silence through the bound alone. Answering
    within it and playing, with its frame a little past it (a source slow
    to come), the start is the timing's to say: too long to compare this
    time, and played again the next."""
    from playback import hqp_benchmark, hqp_load
    monkeypatch.setattr(hqp_load, "headroom", _REAL_HEADROOM)
    monkeypatch.setattr(hqp_benchmark, "time", ab.clock)
    for name in TimedHqp.FILTERS:
        _mark(ab, name, 2.0, rate_out=705600, src_rate=44100)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.fake.params["ext2"].b = 100.0        # the fake answers through it: playing, its meter not yet
    v = ab.begin(go=False, timeout=1800)
    assert v["phase"] == "dropped", v
    assert [(d["name"], d["why"]) for d in v["dropped"]] == [("ext2", hqp_ab.WORDS["long_start"])]
    assert ab.q("SELECT count(*) FROM hqp_ab_slow_starts") == [(0,)]


def test_their_own_filter_silent_past_the_build_limit_ends_the_sitting_saying_so(ab, monkeypatch):
    """Nothing can be compared with a filter that does not start within the
    limit. The sitting ends once HQPlayer answers again — a put-back sent
    into that silence would be owed, and its failure would be the note."""
    _marks(monkeypatch, {})
    _one_silent_build(ab, monkeypatch, name="xla", seconds=153.0)
    hqp_ab.command("begin")
    assert ab.wait(lambda: hqp_ab.view()["building"] == "own", 600), hqp_ab.view()
    assert hqp_ab.view()["phase"] == "warming"
    v = ab.wait_phase("ended", timeout=600)
    assert (v["ended"], v["note"]) == ("failed", hqp_ab.OWN_SLOW_START.format(name="xla"))
    assert ab.q("SELECT filter, build_end::text FROM hqp_ab_slow_starts") == [("xla", "answered")]
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla" and ab.fake.volume == -10.0


@pytest.mark.parametrize("how, why", [
    ("stops", "it stopped without playing — its log says why"),
    ("refuses", "it refused to play it (No suitable output rate)"),
])
def test_their_own_filter_hqplayer_does_not_play_ends_the_sitting_at_once_with_its_reason(ab, monkeypatch, how, why):
    """The live sitting's first try: on a modulator with which HQPlayer plays
    no 44.1 kHz source ("No suitable output rate for 44100" in its log) every
    speed play stopped without playing, their own first — and the sitting
    went on to their filter's timing play and ended 90 s later on "HQPlayer's
    meter showed no frame of the passage"."""
    _marks(monkeypatch, {})
    if how == "stops":
        ab.fake.balk = {"xla": 2}
    else:
        ab.fake.refuse_play = {"xla": "No suitable output rate"}
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    t0, adds = ab.clock.monotonic(), len(ab.fake.adds)
    hqp_ab.command("begin")
    v = ab.wait_phase("ended", "testing", "dropped", timeout=600)
    assert (v["phase"], v["ended"]) == ("ended", "failed"), v
    assert v["note"] == hqp_ab.OWN_NOT_PLAYED.format(name="xla", why=why)
    assert ab.clock.monotonic() - t0 < 30 and len(ab.fake.adds) <= adds + 1      # no timing play of it
    assert ab.wait(lambda: ab.mgr.held is None, 20)
    assert ab.fake.FILTERS[ab.fake.slots["x1"]] == "xla" and ab.fake.volume == -10.0


def test_a_warm_up_that_fails_never_shows_the_first_screen_again(ab, monkeypatch):
    """The live sitting of 2026-12-11: while the put-back waited for a
    silent HQPlayer the sheet showed the first screen for a minute, Start
    and all — the warm-up's own end set the phase back before the sitting
    was ended. A phase left is not gone back to."""
    _marks(monkeypatch, {})
    real, put_back, seen = hqp_ab.Sitting._speed, hqp_ab.Sitting._put_back, []

    def speed(self, name, uri, token):
        v = real(self, name, uri, token)
        return v if name == self.yours else {"failed": "it stopped at 3.50× — not the DSP falling behind"}

    def putting(self):
        seen.append(hqp_ab.view()["phase"])
        return put_back(self)
    monkeypatch.setattr(hqp_ab.Sitting, "_speed", speed)
    monkeypatch.setattr(hqp_ab.Sitting, "_put_back", putting)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    hqp_ab.command("begin")
    ab.wait_phase("ended", timeout=600)
    assert seen == ["warming"]


@pytest.mark.parametrize("tap, screen", [("try", "warming"), ("learn", "learning")])
def test_a_try_it_or_a_play_that_ends_the_sitting_never_shows_the_first_screen_again(ab, monkeypatch, tap, screen):
    """The same from the first screen's other two plays (the verifier): a
    "Try it" plays their own filter first, and HQPlayer not playing it at
    this setting is the sitting's end there too — never a line beside a
    Start that would meet the same; ▶ Play's failure likewise. The first
    screen is set by what goes on at it, never by what failed."""
    _marks(monkeypatch, {n: {"class": "ok", "speed": 2.0} for n in TimedHqp.FILTERS if n not in ("xla", "long-lp")}
           | {"long-lp": {"class": "no", "speed": 0.9}})
    put_back, seen = hqp_ab.Sitting._put_back, []

    def putting(self):
        seen.append(hqp_ab.view()["phase"])
        return put_back(self)
    monkeypatch.setattr(hqp_ab.Sitting, "_put_back", putting)
    hqp_ab.open_sitting("chain")
    ab.wait_phase("ready")
    ab.fake.refuse_play["xla"] = "No suitable output rate"
    hqp_ab.command(tap, **({"filter": "long-lp"} if tap == "try" else {}))
    v = ab.wait_phase("ended", timeout=600)
    assert v["ended"] == "failed" and "No suitable output rate" in v["note"], v
    if tap == "try":
        assert v["note"] == hqp_ab.OWN_NOT_PLAYED.format(name="xla", why="it refused to play it (No suitable output rate)")
    assert seen == [screen]

