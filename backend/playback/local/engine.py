"""
The local playback engine: ffmpeg decode → ring buffer → sounddevice.

Threading model (strict ownership):

  * player-loop (one daemon thread) — the ONLY owner of playback state:
    ffmpeg lifecycles, track sequencing, stream open/close, position
    emits (1 Hz while playing, from our own frame counters — no external
    process is polled). Commands arrive on a queue.SimpleQueue: its put
    never waits, as an audio thread's word needs.
  * decode-pump (one daemon thread per live ffmpeg) — reads stdout in
    64 KiB chunks into the ring buffer, blocks when the ring is full.
  * PortAudio callback (real-time, not ours) — consumes the ring through
    a pointer-arithmetic-only mutex, applies volume (100 = untouched
    samples, bit-perfect), counts frames; an underrun outputs silence and
    increments a counter instead of ever blocking.
  * uvicorn request threads — post Command objects; never touch state.

A card that ends under its stream (unplugged, switched off, taken by another
app's exclusive mode) is said by PortAudio's finished callback, which only
posts to the loop. Not every driver says it (an ASIO one just stops calling):
the loop's own tick counts how long no callback came while it plays. Either
way playback stops at the second it reached, the spot held for the next Play,
which looks for the same card by name — never another one in its place.

Gapless: when the current ffmpeg hits EOF the loop immediately probes and
spawns the next queue item; same rate/channels feed the same ring (truly
seamless). A rate/channel change parks a pending switch, lets the ring
drain while commands stay responsive, then reopens the stream at the new
rate (small audible gap at the boundary — this engine never resamples).
A queue edit that puts another track after the playing one takes the ring
back to that boundary: what is decoded there is what plays next.

No DSD. No resampling. PCM in the file is PCM on the wire.
"""

import logging
import queue as queue_lib
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

from config import settings

from playback.base import PlaybackStatus, WalkedPast, new_id
from playback.local import devices as devices_mod
from playback.queue import CanonicalQueue, QueueItem, place_behind

logger = logging.getLogger(__name__)

try:
    import sounddevice as sd
except Exception:
    sd = None

_RING_SECONDS = 8.0        # ring capacity
_PREFILL_SECONDS = 1.0     # buffered audio required before the stream starts
_PREFILL_TIMEOUT = 10.0
_PUMP_CHUNK = 65536        # bytes per ffmpeg stdout read
_TICK = 0.25               # the loop's wait for a command
# How long a card that plays may ask for nothing before it is taken as gone.
# Its buffers are a fraction of a second; the rest is for a driver that starts
# late (a receiver locking to the signal, a DAC waking with the machine).
_STILL_LIMIT = 5.0
_INVALID_SAMPLE_RATE = -9997    # PortAudio's paInvalidSampleRate

# Streams whose close failed (Core Audio: the stop of a dead device's unit
# fails, and Pa_CloseStream then leaves the unit as it is). The system may
# still call them, so the objects that hold their callbacks are never let go.
_unclosed: list = []


def _probe(src: str) -> Optional[tuple[int, int, Optional[float]]]:
    """(sample_rate, channels, duration|None) of the first audio stream, via
    ffprobe. None when the source can't be probed (missing file, dead URL)."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=sample_rate,channels:format=duration",
             "-of", "csv=p=0:nk=1", "-i", src],
            capture_output=True, text=True, timeout=10)
        lines = [l for l in out.stdout.strip().splitlines() if l]
        rate_str, ch_str = lines[0].split(",")[:2]
        duration = None
        if len(lines) > 1:
            try:
                duration = float(lines[1])
            except ValueError:
                duration = None
        return int(rate_str), int(ch_str), duration
    except Exception as e:
        logger.error("probe failed for %s: %s", src, e)
        return None


class _Ring:
    """Interleaved int32 ring buffer. One producer (decode-pump), one
    consumer (PortAudio callback). The mutex only guards pointer math —
    microseconds — so the RT callback never waits on a slow holder."""

    def __init__(self, capacity_frames: int, channels: int):
        self._buf = np.zeros((capacity_frames, channels), dtype=np.int32)
        self._capacity = capacity_frames
        self._lock = threading.Lock()
        self._read = 0          # absolute frame counters (monotonic)
        self._write = 0
        self.closed = False     # producer done — drain, then CallbackStop
        self.ended = False      # the callback was told so (end): the stream is over
        self.calls = 0          # how often the card asked for audio
        self.dead = False       # let go: whatever card still asks gets silence

    def available_read(self) -> int:
        with self._lock:
            return self._write - self._read

    def write(self, frames: np.ndarray, stop: threading.Event) -> int:
        """Write up to len(frames); returns frames accepted (pump loops) —
        none of a producer told to stop."""
        with self._lock:
            if stop.is_set():
                return 0
            free = self._capacity - (self._write - self._read)
            n = min(free, len(frames))
            if n == 0:
                return 0
            pos = self._write % self._capacity
            first = min(n, self._capacity - pos)
            self._buf[pos:pos + first] = frames[:first]
            if n > first:
                self._buf[:n - first] = frames[first:n]
            self._write += n
            return n

    def read_into(self, out: np.ndarray) -> int:
        """Fill `out` from the ring; returns frames delivered (the caller
        zero-fills the rest). Callback-side."""
        with self._lock:
            self.calls += 1
            if self.dead:
                return 0
            avail = self._write - self._read
            n = min(avail, len(out))
            if n:
                pos = self._read % self._capacity
                first = min(n, self._capacity - pos)
                out[:first] = self._buf[pos:pos + first]
                if n > first:
                    out[first:n] = self._buf[:n - first]
                self._read += n
            return n

    def end(self) -> bool:
        """Drained with no more to come? For good once said: the stream ends
        with the callback that hears it. Callback-side."""
        with self._lock:
            if self.closed and self._write == self._read:
                self.ended = True
            return self.ended

    def reopen(self) -> bool:
        """More is to come after all: taken unless the stream ended already."""
        with self._lock:
            if self.ended:
                return False
            self.closed = False
            return True

    def rewind(self, frame: int, stop: threading.Event) -> bool:
        """Forget what was written from `frame` on, its producer told to
        `stop` in the same step — unless the card has read some of it."""
        with self._lock:
            if self._read > frame:
                return False
            stop.set()
            self._write, self.closed = min(self._write, frame), False
            return True

    @property
    def frames_read(self) -> int:
        with self._lock:
            return self._read


@dataclass
class Command:
    kind: str                        # play|pause|stop|select|seek|seed|slot_ready|volume|resync|stream_over|quit
    index: Optional[int] = None      # seed: 1-based queue slot
    item: Optional[QueueItem] = None  # seed: the slot's track; select, slot_ready: the track meant
    seconds: Optional[float] = None  # seek target; seed, select: the second play starts at
    level: Optional[float] = None    # volume 0..100
    run: Optional[int] = None        # stream_over: the start of the stream that ended (Engine._run)


class Engine:
    """See module docstring. Public methods are thread-safe command posts;
    everything else runs on the player-loop thread."""

    def __init__(self, queue: CanonicalQueue, emit: Callable[[PlaybackStatus], None],
                 device_id: Optional[str], exclusive: bool):
        self._queue = queue
        self._emit = emit
        self._device_id = device_id
        self._exclusive = exclusive
        self._commands: "queue_lib.SimpleQueue[Command]" = queue_lib.SimpleQueue()
        self._thread: Optional[threading.Thread] = None
        self._running = False

        # player-loop state
        self._state = "stopped"          # stopped|loading|paused|playing
        # The track playback is on, sounding or not. With nothing open it is
        # the spot the next play starts, at `_resume`: another output's, taken
        # over; one that waits for its stream, or was paused in that wait; one
        # its card left; a Stop's. `_index` is where it sits (_follow).
        self._current: Optional[QueueItem] = None
        self._index = 0                  # 1-based; 0 = nothing selected
        self._length: float = 0.0
        self._position_offset = 0.0      # seek base of the active track
        self._resume = 0.0               # the second the next play starts the slot at
        # The start waits: the slot's stream is on its way
        # (playback.substitute); slot_ready sends it on.
        self._waits = False
        # The track being opened: the status still names the one before it
        # until this one sounds, or the start comes to nothing
        self.opens: Optional[QueueItem] = None
        # The spot is of a playback its card ended, or whose card did not
        # open: what the status says of it besides — the event of a card that
        # went; nothing of a refusal, said as `error`.
        self._held: Optional[dict] = None
        self._volume: float = 100.0
        self._error: Optional[str] = None
        # The tracks walked past (WalkedPast.event), by the start or the last
        # line-up: said until the next of them, whatever the state does
        self._skipped: Optional[dict] = None

        # audio pipeline (player-loop owned)
        self._stream = None
        # Counts the stream's starts and our own stops: what a finished
        # callback says is of the start it names, one our own stop caused
        # names none that plays.
        self._run = 0
        self._from_pause = False         # this start is a paused stream's
        self._calls = 0                  # the ring's `calls` as last looked at...
        self._calls_from = 0             # ...and at this start
        self._still = 0.0                # seconds they have not moved
        self._looked = 0.0
        # The card of the playback under way (device_id): what reopens it — a
        # seek, a rate change — opens this one, though "the system's default"
        # is another by now.
        self._card: Optional[str] = None
        self._stream_rate = 0
        self._stream_channels = 0
        self._ring: Optional[_Ring] = None
        self._ffmpeg: Optional[subprocess.Popen] = None
        self._pump: Optional[threading.Thread] = None
        self._pump_stop = threading.Event()
        self._written_lock = threading.Lock()
        self._written_frames = 0         # producer-side total on this stream
        self._pending_switch: Optional[int] = None   # queue index awaiting a
        #                                              rate-change stream reopen
        # Frame accounting on the CURRENT stream: (queue_index, start_frame,
        # length_s, item), the playing track's first. The callback's read
        # counter walks these to derive the playing slot and in-track position.
        # An entry is known by its place here alone: a track that gave no
        # frames (a seek to its end, a file cut short) has the start of the
        # one after it, and an edit may leave two of them one slot number.
        self._boundaries: list[tuple[int, int, float, QueueItem]] = []
        # The queue's slots before the playing track, as they stood at its
        # start or the last edit, and the unplayable ones the line-up passed
        # over since that start
        self._head: list[QueueItem] = []
        self._passed: list[QueueItem] = []
        self._underruns = 0

    # -- public (any thread) -------------------------------------------------

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="local-player-loop")
        self._thread.start()

    def shutdown(self) -> None:
        self._running = False
        self._commands.put(Command("quit"))
        if self._thread:
            self._thread.join(timeout=5)

    def post(self, kind: str, **kw) -> None:
        self._commands.put(Command(kind, **kw))

    @property
    def state(self) -> str:
        return self._state

    @property
    def volume(self) -> float:
        return self._volume

    # -- player loop -----------------------------------------------------------

    def _loop(self) -> None:
        if sys.platform == "win32":
            # WASAPI and ASIO are COM-based and PortAudio opens the device on
            # the CALLING thread — without COM initialized here, WASAPI fails
            # with CO_E_NOTINITIALIZED. Apartment-threaded (0x2) specifically:
            # ASIO drivers are legacy STA COM objects and refuse to load under
            # MTA ("Failed to load ASIO driver"); WASAPI works in either.
            import ctypes
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)
        last_emit = 0.0
        self._emit_status()   # announce the idle backend as soon as it attaches
        while self._running:
            try:
                cmd = self._commands.get(timeout=_TICK)
            except queue_lib.Empty:
                cmd = None
            try:
                if cmd:
                    self._handle(cmd)
                self._watch_card()
                self._advance()
                now = time.monotonic()
                if self._state == "playing" and now - last_emit >= 0.95:
                    self._emit_status()
                    last_emit = now
            except Exception:
                logger.exception("player-loop error")
                self._teardown_pipeline()
                self._set_state("stopped", error="internal player error")
        self._teardown_pipeline()

    def _handle(self, cmd: Command) -> None:
        if cmd.kind == "quit":
            self._running = False
        elif cmd.kind == "play":
            self._resync_index()            # an edit whose word comes behind this press
            if self._state == "paused" and self._stream is not None:
                self._from_pause = True
                try:
                    self._start_stream()
                except Exception as e:
                    self._card_over(f"it did not start again: {e}")
                    return
                self._set_state("playing")
            elif self._state != "playing":
                self._start_at(self._index or 1, seek_to=self._resume)
        elif cmd.kind == "pause":
            if self._state == "playing" and self._stream is not None:
                self._stop_stream()
                self._set_state("paused")
            elif self._waits:
                self._waits = False
                self._set_state("paused")
        elif cmd.kind == "stop":
            self._teardown_pipeline()
            self._resume, self._waits, self._held = 0.0, False, None
            self._set_state("stopped")
        elif cmd.kind == "select":
            order = self._queue.snapshot()
            slot = next((n for n, it in enumerate(order, 1) if it is cmd.item), None)
            if slot is not None:        # removed since the press: there is nothing to start
                self._start_at(slot, seek_to=cmd.seconds or 0.0, order=order)
        elif cmd.kind == "seek":
            self._seek(cmd.seconds or 0.0)
        elif cmd.kind == "seed":
            # An output switch's spot: shown paused there, nothing opened
            # until the play press, which starts the slot at that second
            self._on(cmd.index, cmd.item, at=cmd.seconds or 0.0)
            self._set_state("paused")       # held, at 0 s as at any second
        elif cmd.kind == "slot_ready":
            # The parked slot's stream landed, or it is unplayable here:
            # the start goes on — there, or past it
            if self._waits and cmd.item is self._current:
                self._start_again(self._resume)
        elif cmd.kind == "volume":
            self._volume = max(0.0, min(100.0, cmd.level))
            self._emit_status()
        elif cmd.kind == "resync":
            self._resync_index()
            self._emit_status()     # by the slots as they are now, moved by this look or by one before it
        elif cmd.kind == "stream_over":
            if (cmd.run == self._run and self._state == "playing"
                    and self._ring is not None and not self._ring.ended):
                self._card_over("the stream ended")

    # -- pipeline ------------------------------------------------------------------

    def _start_at(self, index: int, seek_to: float = 0.0,
                  order: Optional[list[QueueItem]] = None) -> None:
        """(Re)start playback from queue slot `index` (1-based) of `order`,
        the queue it was looked up in (None: as it is now). Skips unplayable
        tracks forward, stopping loudly after the failure cap."""
        self._resume, self._waits, self._held = 0.0, False, None
        self._teardown_pipeline()
        walked, self._skipped = WalkedPast(), None
        # An edit since that look says so behind this start, and is followed
        # from here
        order = self._queue.snapshot() if order is None else order
        while True:
            if not 1 <= index <= len(order):
                self._set_state("stopped")
                return
            self.opens = item = order[index - 1]
            if (item.opener() or {}).get("kind") == "pending":
                # Its stream is on its way (playback.substitute): the start
                # waits on the slot, slot_ready sends it on — walked past, an
                # output switch's play skipped every slot only a stream serves
                self._on(index, item, at=seek_to, order=order)
                self._waits = True
                self._set_state("loading")
                return
            src = self._source_url(item)
            probed = _probe(src) if src else None
            if probed is not None:
                break
            logger.error("track unplayable, skipping slot %d", index)
            seek_to = 0.0
            stop, self._skipped = walked.add(item), walked.event
            if stop:
                self._set_state("stopped")
                return
            now = self._queue.snapshot()
            index, order = place_behind(order[:index], now) + 1, now
        rate, channels, duration = probed

        cue_start = item.opener().get("cue_start") or 0.0
        cue_end = item.opener().get("cue_end")
        cue_dur = (cue_end - cue_start) if cue_end is not None else None
        # Named before the card is opened: what a refusal holds (_hold)
        self._on(index, item, at=seek_to, order=order)
        self._length = self._length or cue_dur or duration or 0.0
        if not self._open_stream(rate, channels):
            return
        self._position_offset = seek_to
        self._boundaries = [(index, 0, self._length, item)]
        self._spawn_ffmpeg(src, rate, channels, seek_to,
                           cue_start=cue_start, cue_dur=cue_dur)
        if not self._prefill_and_start():
            return
        self._resume = 0.0
        self._set_state("playing")

    def _start_again(self, at: float) -> None:
        """The current track started at that second, where it sits by now —
        what took its place, from its top, where the queue let it go."""
        order = self._follow()
        slot = min(self._index, len(order))
        stays = slot > 0 and order[slot - 1] is self._current
        self._start_at(slot, seek_to=at if stays else 0.0, order=order)

    def _prefill_and_start(self) -> bool:
        """Block (player-loop only) until ~1 s of audio is buffered — or the
        decoder already finished / timed out — then start the callback so it
        never starves at t=0. WASAPI surfaces format rejections at START, not
        open — fail loudly with the device error in the status."""
        target = int(_PREFILL_SECONDS * self._stream_rate)
        deadline = time.monotonic() + _PREFILL_TIMEOUT
        while (self._ring.available_read() < target
               and self._ffmpeg is not None and self._ffmpeg.poll() is None
               and time.monotonic() < deadline):
            time.sleep(0.02)
        self._from_pause = False
        try:
            self._start_stream()
        except Exception as e:
            logger.error("stream start failed (rate=%d exclusive=%s): %s",
                         self._stream_rate, self._exclusive, e)
            self._hold(error=f"device start failed: {e}")
            return False
        return True

    def _start_stream(self) -> None:
        self._run += 1
        self._calls = self._calls_from = self._ring.calls
        self._still = 0.0
        with devices_mod.pa_lock:
            self._stream.start()

    def _stop_stream(self) -> None:
        self._run += 1
        with devices_mod.pa_lock:
            self._stream.stop()

    def _source_url(self, item: QueueItem) -> Optional[str]:
        # What THIS output opens (QueueItem.play, playback.substitute): a rip
        # here, or the proxy's stream. A slot of any other kind — a URI an
        # HQPlayer's playlist held, a file the library let go — is nothing
        # this output opens, as for the DLNA and browser outputs: ffmpeg
        # would open whatever such a string names.
        src = item.opener()
        if src["kind"] == "file":
            return settings.translate_to_local_path(src["path"])
        if src["kind"] == "proxy":
            from streaming import service as streaming_service
            proxy = streaming_service.get_proxy()
            return proxy.url_for(src["token"]) if proxy else None
        return None

    def _spawn_ffmpeg(self, src: str, rate: int, channels: int, seek_to: float,
                      cue_start: float = 0.0, cue_dur: Optional[float] = None) -> None:
        """cue_start/cue_dur bound a CUE image slice: the decode starts at
        cue_start (+ seek) and stops after the slice, so ffmpeg EOF drives the
        same gapless advance as a real file ending — positions stay
        track-relative because the output starts AT the slice."""
        ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
        cmd = [ffmpeg, "-v", "error"]
        abs_ss = cue_start + seek_to
        if abs_ss > 0:
            cmd += ["-ss", f"{abs_ss:.3f}"]
        cmd += ["-i", src]
        if cue_dur is not None:
            cmd += ["-t", f"{max(0.0, cue_dur - seek_to):.3f}"]
        cmd += ["-f", "s32le", "-acodec", "pcm_s32le",
                "-ac", str(channels), "-ar", str(rate), "pipe:1"]
        self._ffmpeg = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)
        self._pump_stop.clear()
        self._pump = threading.Thread(
            target=self._pump_loop,
            args=(self._ffmpeg, self._ring, channels, self._pump_stop),
            daemon=True, name="local-decode-pump")
        self._pump.start()

    def _pump_loop(self, proc: subprocess.Popen, ring: _Ring, channels: int,
                   stop: threading.Event) -> None:
        frame_bytes = 4 * channels
        pending = b""
        while not stop.is_set():
            chunk = proc.stdout.read(_PUMP_CHUNK)
            if not chunk:
                break
            pending += chunk
            usable = len(pending) - (len(pending) % frame_bytes)
            if not usable:
                continue
            frames = np.frombuffer(pending[:usable], dtype=np.int32).reshape(-1, channels)
            pending = pending[usable:]
            offset = 0
            while offset < len(frames) and not stop.is_set():
                wrote = ring.write(frames[offset:], stop)
                if wrote == 0:
                    time.sleep(0.05)   # ring full — playback will drain it
                    continue
                offset += wrote
                with self._written_lock:
                    self._written_frames += wrote

    def _open_stream(self, rate: int, channels: int) -> bool:
        """Create the ring + PortAudio stream at (rate, channels) — NOT yet
        started; _prefill_and_start does that once audio is buffered. A card
        that does not open is looked for once more, by its name in a fresh
        list: one that went and came back while nothing played is there, at
        another index. One that is not there is gone; any other refusal is
        said as it stands — a rate the card has not (exclusive mode) at once."""
        if sd is None:
            self._hold(error="sounddevice unavailable")
            return False
        ring = _Ring(int(_RING_SECONDS * rate), channels)

        def callback(outdata, frames, _time_info, status_flags):
            if status_flags.output_underflow:
                self._underruns += 1
            out = np.frombuffer(outdata, dtype=np.int32).reshape(-1, channels)
            got = ring.read_into(out)
            if got < frames:
                out[got:] = 0
                if got == 0 and ring.end():
                    raise sd.CallbackStop
            vol = self._volume
            if vol < 100.0:
                # Software volume — float scale, truncate back to int32.
                # At 100 this branch never runs: bit-perfect passthrough.
                np.multiply(out, vol / 100.0, out=out, casting="unsafe")

        def finished():
            # On a thread of PortAudio's, or in our own call to stop it: only
            # said. One late from a stream let go is of nobody's.
            if self._ring is ring:
                self.post("stream_over", run=self._run)

        try:
            try:
                stream = self._open_card(rate, channels, callback, finished)
            except LookupError:
                raise
            except Exception as e:
                if e.args[1:2] == (_INVALID_SAMPLE_RATE,):
                    raise
                logger.warning("the sound card did not open, looked for again: %s", e)
                devices_mod.device_lost()
                stream = self._open_card(rate, channels, callback, finished)
        except LookupError as e:
            logger.warning("the sound card is not there: %s", e)
            self._hold()
            return False
        except Exception as e:
            logger.error("stream open failed (%s ch=%d rate=%d exclusive=%s): %s",
                         self._card or self._device_id, channels, rate, self._exclusive, e)
            self._hold(error=f"device open failed: {e}")
            return False

        self._ring = ring
        self._stream = stream
        self._stream_rate = rate
        self._stream_channels = channels
        self._underruns = 0
        with self._written_lock:
            self._written_frames = 0
        return True

    def _open_card(self, rate: int, channels: int, callback: Callable, finished: Callable):
        """The stream on the card, resolved and opened under one lock: a
        rescan in between would number the devices anew, and the index open
        another card."""
        with devices_mod.pa_lock:
            device_index = devices_mod.resolve_device(self._card or self._device_id)
            device = sd.query_devices(device_index)
            hostapi = sd.query_hostapis(device["hostapi"])["name"]
            extra = None
            if hostapi == "Windows WASAPI":
                # Shared mode MUST auto-convert: the OS mixer accepts only the
                # device mix format (typically 48k float), and a native-rate
                # int32 stream fails at stream.start() with
                # AUDCLNT_E_UNSUPPORTED_FORMAT. Bit-perfect shared doesn't exist
                # anyway — exclusive is the bit-perfect path, native format only.
                extra = (sd.WasapiSettings(exclusive=True) if self._exclusive
                         else sd.WasapiSettings(auto_convert=True))
            # latency="high": a music player wants scheduling slack, not
            # monitoring latency. Default (driver-preferred) ASIO buffers are
            # 5-10 ms — GIL contention from background enrichment/prewarm
            # blows those deadlines and stutters the first minute after boot.
            stream = sd.RawOutputStream(
                samplerate=rate, channels=channels, dtype="int32",
                device=device_index, callback=callback, finished_callback=finished,
                latency="high", extra_settings=extra)
            # Only one that opened: the second look for "the system's default"
            # takes the default of now, not the card that went
            self._card = f"{hostapi}::{device['name']}"
            devices_mod.stream_opened()
            return stream

    # -- the card's end ------------------------------------------------------------

    def _watch_card(self) -> None:
        """Player-loop tick, the net under the finished callback: a card whose
        driver says nothing as it goes stops asking for audio. Only time the
        loop was awake counts, one tick at most: a machine that slept, or a
        track that opened slowly, is no still card."""
        now = time.monotonic()
        since, self._looked = now - self._looked, now
        ring = self._ring
        if self._state != "playing" or ring is None or ring.ended:
            return
        if ring.calls != self._calls:
            self._calls, self._still = ring.calls, 0.0
            return
        self._still += min(since, _TICK)
        if self._still >= _STILL_LIMIT:
            self._card_over(f"it asked for no audio for {_STILL_LIMIT:.0f} s")

    def _card_over(self, how: str) -> None:
        """The card ended under the playing track: stopped there, the spot
        held. One that was gone before a paused stream was started again — it
        never asked for audio since — is opened anew for that press: the card
        may be back, where the old stream is dead for good."""
        # Silent from here: the output unit of a Mac may go on, on another card
        self._ring.dead = True
        devices_mod.device_lost()
        self._walk_boundaries()
        at = self._position()
        if self._from_pause and self._ring.calls == self._calls_from:
            logger.info("the sound card went while paused (%s): opened again", how)
            self._start_again(at)
            return
        logger.warning("the sound card is gone (%s): stopped at slot %d, %.1f s",
                       how, self._index, at)
        self._hold()

    def _hold(self, error: Optional[str] = None) -> None:
        """Stopped where playback stood, for the next play to start there: the
        card is gone — an event, told once — or it refused (`error`). Said
        before the stream is let go: the abort of one whose card is gone may
        wait on its thread (WASAPI exclusive, up to 10 s)."""
        event = {"id": new_id(), "kind": "gone"} if error is None else None
        self._resume = self._position()
        self._held = {"output_event": event} if event is not None else {}
        self._set_state("stopped", error=error)
        self._teardown_pipeline()

    # -- progression --------------------------------------------------------------

    def _advance(self) -> None:
        """Player-loop tick: line up the next decode on ffmpeg EOF (gapless
        or pending rate switch), walk track boundaries against the callback's
        read counter, finish naturally when the closed ring drains."""
        if self._ring is None or self._state == "stopped":
            return

        # Current decode finished → queue up the next track.
        if (self._state == "playing"
                and self._ffmpeg is not None and self._ffmpeg.poll() is not None):
            if self._pump is not None:
                self._pump.join(timeout=2)
            self._ffmpeg = None
            self._line_up_next()

        # Read before the walk: what drained the ring is walked, however short
        # the track it began and ended with
        drained = self._ring.available_read() == 0
        self._walk_boundaries()

        # Pending rate switch: wait (non-blocking — we re-check every tick)
        # for the ring to drain, then reopen at the new rate.
        if self._pending_switch is not None:
            if self._state == "playing" and drained:
                with self._queue.reading():         # an edit's word may still be behind
                    self._renumber()
                    order = self._queue.snapshot()
                self._start_at(self._pending_switch, order=order)
            return

        if self._ring.closed and drained:
            self._teardown_pipeline()
            self._set_state("stopped")

    def _walk_boundaries(self, place: int = 0) -> None:
        """Consumed frames → current slot + position; `place`: an entry the
        card is known to have begun. What is before the playing one is over."""
        consumed = self._ring.frames_read
        while place + 1 < len(self._boundaries) and consumed >= self._boundaries[place + 1][1]:
            place += 1
        if place:
            self._head += [b[3] for b in self._boundaries[:place]]
            self._boundaries = self._boundaries[place:]
            self._index, _start, self._length, self._current = self._boundaries[0]
            self._position_offset = 0.0
            self._emit_status()

    def _line_up_next(self) -> None:
        """After the current ffmpeg finished: find the next playable queue
        item; same format → gapless append into the live ring, different
        format, or a stream still to come → park a pending switch; end of
        queue → close the ring. Looked at again after an edit, a track this
        run passed over already is no news: it is told of once."""
        walked, told, self._skipped = WalkedPast(), self._skipped, None
        index = (self._boundaries[-1][0] + 1) if self._boundaries else self._index + 1
        while True:
            item = self._queue.item_at(index)
            if item is None:
                self._ring.closed = True
                return
            if (item.opener() or {}).get("kind") == "pending":
                # Its stream is still on its way: what is in the ring plays
                # out, and the slot is started there, or waited on (_start_at)
                self._pending_switch = index
                return
            src = self._source_url(item)
            probed = _probe(src) if src else None
            if probed is not None:
                break
            logger.error("track unplayable, skipping slot %d", index)
            stop = walked.add(item)
            if not any(item is it for it in self._passed):
                self._passed.append(item)
                told = walked.event
            self._skipped = told
            if stop:
                self._ring.closed = True
                return
            index += 1
        rate, channels, duration = probed
        if rate == self._stream_rate and channels == self._stream_channels:
            cue_start = item.opener().get("cue_start") or 0.0
            cue_end = item.opener().get("cue_end")
            cue_dur = (cue_end - cue_start) if cue_end is not None else None
            with self._written_lock:
                start = self._written_frames
            self._boundaries.append(
                (index, start, item.duration_seconds or cue_dur or duration or 0.0, item))
            self._spawn_ffmpeg(src, rate, channels, 0.0,
                               cue_start=cue_start, cue_dur=cue_dur)
        else:
            self._pending_switch = index

    def _seek(self, seconds: float) -> None:
        if self._index < 1:
            return
        if self._ring is None and (self._state != "stopped" or self._held is not None):
            # Nothing open to seek in: the second the spot starts at moves
            self._resume = max(0.0, seconds)
            self._emit_status()
            return
        was_playing = self._state == "playing"
        self._start_again(max(0.0, seconds))
        if not was_playing and self._stream is not None:
            self._stop_stream()
            self._set_state("paused")

    def _resync_index(self) -> None:
        """The canonical queue mutated: re-locate the current item by object
        identity (queue mutations move item refs, never copy them), decode
        again what follows it now where the ring holds another track, un-close
        a drained tail when new items were appended past it. If the current
        item was removed, what took its slot — the last slot, of the queue's
        last track — plays where it was playing, and waits for the next play
        where it was not."""
        if self._current is None:
            return
        self._renumber()
        if self._ring is not None:
            self._walk_boundaries()     # the card may have gone on since the last tick
        while True:
            located = self._queue.index_of(self._current)
            if located is None:
                if self._state == "playing":
                    self._start_again(0.0)
                else:
                    slot = min(self._index, len(self._queue))
                    self._teardown_pipeline()
                    self._on(slot, self._queue.item_at(slot))
                    self._set_state("stopped")
                return
            self._index = located
            if self._ring is None:
                return
            place = self._overtaken()
            if place is None:
                break
            if self._take_back(place):
                return
            # The card began that one meanwhile: it, or one behind it, is the
            # playing track, and the queue is looked at from there. Each look
            # is at a shorter list than the last, so there is a last one
            self._walk_boundaries(place)
        # End-of-queue reached but items were appended behind it (radio
        # refill, queue-tracks): reopen the tail while the stream is alive, a
        # paused one too: its Play goes on with what the ring holds.
        if self._ring.closed and self._ffmpeg is None:
            last = self._boundaries[-1][0] if self._boundaries else self._index
            if self._queue.item_at(last + 1) is not None:
                if self._ring.reopen():
                    self._line_up_next()
                elif self._state == "playing":
                    # The stream ended before this tick saw it: started as one
                    # at another rate is, by the loop's next look (_advance)
                    self._pending_switch = last + 1

    def _on(self, index: int, item: Optional[QueueItem], at: float = 0.0,
            order: Optional[list[QueueItem]] = None) -> None:
        """Playback is on that slot, by its track, from that second — the slot
        of `order`, the queue it was looked up in (None: as it is now)."""
        self._index, self._current = index, item
        self._length = (item.duration_seconds or 0.0) if item is not None else 0.0
        self._resume, self._waits, self._held = at, False, None
        order = self._queue.snapshot() if order is None else order
        self._head, self._passed = order[:max(0, index - 1)], []

    def _follow(self) -> list[QueueItem]:
        """`_index` where the current track sits now, sounding or held — one
        the queue let go at the slot of what took its place — in the queue it
        gives back."""
        order = self._queue.snapshot()
        self._index = (next((n for n, it in enumerate(order, 1) if it is self._current), None)
                       or place_behind(self._head, order) + 1)
        self._head = order[:self._index - 1]
        return order

    def _renumber(self) -> None:
        """Each track in the ring, the playing one first, at the slot it sits
        in now — one the queue let go at the slot of what took its place."""
        self._follow()
        slot = self._index
        for j, (_was, start, length, item) in enumerate(self._boundaries):
            at = self._queue.index_of(item)
            slot = at or slot
            self._boundaries[j] = (slot, start, length, item)
            slot += at is not None
        if self._pending_switch is not None:
            self._pending_switch = self._past(slot)

    def _past(self, slot: int) -> int:
        """`slot`, or the first after it the line-up has not passed over."""
        while (item := self._queue.item_at(slot)) is not None and any(item is it for it in self._passed):
            slot += 1
        return slot

    def _overtaken(self) -> Optional[int]:
        """The place of the first track the ring holds behind the playing one
        that the queue no longer has right there — removed, moved, another put
        between."""
        follows = self._index
        for place, b in enumerate(self._boundaries[1:], 1):
            follows = self._past(follows + 1)
            if self._queue.item_at(follows) is not b[3]:
                return place
        return None

    def _take_back(self, place: int) -> bool:
        """The ring is taken back to where the entry at `place` begins, and
        what follows now decoded there: a track that took a removed one's
        place was passed over, the one after it played. Not once the card has
        read some of it."""
        start = self._boundaries[place][1]
        if not self._ring.rewind(start, self._pump_stop):
            return False
        self._stop_decode()
        self._boundaries, self._pending_switch = self._boundaries[:place], None
        self._written_frames = start
        self._line_up_next()
        return True

    # -- state/status ---------------------------------------------------------------

    def _stop_decode(self) -> None:
        self._pump_stop.set()
        if self._ffmpeg is not None:
            try:
                self._ffmpeg.kill()
            except Exception:
                pass
            self._ffmpeg = None
        if self._pump is not None:
            self._pump.join(timeout=2)
            self._pump = None

    def _teardown_pipeline(self) -> None:
        if self._ring is not None:
            self._ring.dead = True
        self._stop_decode()
        if self._stream is not None:
            self._run += 1
            stream, self._stream = self._stream, None
            with devices_mod.pa_lock:
                try:
                    stream.abort()
                    stream.close(ignore_errors=False)
                except Exception as e:
                    logger.warning("the sound card's stream did not close: %s", e)
                    _unclosed.append(stream)
                devices_mod.stream_closed()
        self._ring = None
        self._stream_rate = 0
        self._stream_channels = 0
        self._boundaries = []
        self._pending_switch = None
        if self._underruns:
            logger.warning("local playback: %d underruns this stream", self._underruns)

    def _position(self) -> float:
        if self._ring is None:
            return self._resume
        played = max(0, self._ring.frames_read - self._boundaries[0][1])
        return self._position_offset + played / float(self._stream_rate or 1)

    def _set_state(self, state: str, error: Optional[str] = None) -> None:
        self._state = state
        self._error = error
        if state == "stopped":
            self._card = None
        if error:
            logger.error("local playback: %s", error)
        self._emit_status()
        self.opens = None

    def _emit_status(self) -> None:
        extra = {}
        if self._error:
            extra["error"] = self._error
        if self._skipped:
            extra["skipped"] = self._skipped
        if self._underruns:
            extra["underruns"] = self._underruns
        if self._held is not None:
            extra["resume"] = {"index": self._index, "position": self._resume, "item": self._current}
            extra["away"] = True        # the listen goes on with the play that starts here
            extra.update(self._held)
        self._emit(PlaybackStatus(
            state=self._state,
            position=self._position(),
            length=self._length if self._index >= 1 else 0.0,
            queue_index=self._index if self._index >= 1 else 0,
            volume=self._volume,
            extra=extra,
            item=self._current if self._index >= 1 else None,
        ))
