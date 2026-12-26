"""
Why didn't it play? — the HQPlayer output's playback diagnostics
(docs/HQPLAYER_INTEGRATION.md § "Diagnostics").

Every play intent on the HQPlayer output — play, a jump, next/previous, a
queue replaced with play, a rebuild that resumes, the resume after a DSP
change — is one ATTEMPT, and so is HQPlayer's own advance onto an entry it
stops before (`advance`): what Sautium handed HQPlayer for that slot and how
(a path it opens, a stream from the media proxy, a phantom preview), every
command and HQPlayer's answer to it, the status for ten seconds after the
first transport command (an advance: from its first stopped tick to its
deadline), what HQPlayer's meter stream showed meanwhile (the start
signal, started), what the media proxy saw for that file's token, and a VERDICT:
one of a fixed set of causes, with a sentence and the owner's next step. The last 20 are kept in memory and never in the database — a trace
holds paths and track identities, which are content: it leaves the process
only through the local API (whole) and a support warrant's `playback` scope
(paths cut to their last two components).

HQPlayer's own log names what the protocol does not. It is read on demand —
the Diagnostics screen, an attempt the protocol does not explain, a warrant
— and followed only while an advance attempt waits for its deadline, from
the offset at its first stopped tick, on this machine only (LogFollower).

Every moment a trace keeps — the client's stamps, the poller's ticks, the
meter's frames, the media proxy's requests, its own — is on the monotonic
clock, so its windows and every comparison in it are read off one clock that
a step of the wall clock (a VM's time sync) does not move (B-272); the wall
clock stamps only when an attempt began (`Attempt.at`), for a person.

This module holds the data and the rules; playback.hqp_backend feeds it. The
lock is a LEAF lock: held only to change or copy memory, never across a
socket, the database, a file, HTTP or a thread start (failing_run() is read
through the notices snapshot, which every page's stream waits for).
"""

import copy
import logging
import os
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional

import hqp_rate_check as rc
from hqp_atlas import rate_name
from hqplayer_client import CommandOutcome, redact_path, redact_uri, uri_to_file_path
from playback.base import new_id as _new_id

logger = logging.getLogger(__name__)

OBSERVE_S = 10.0       # watched this long after the first transport command
FETCH_WINDOW_S = 5.0   # an http hand-over HQPlayer has not fetched by then never reached us
# ... and up to this long while HQPlayer is still making the start — it says
# it plays, or its control port is silent, and the position has not moved: a
# long filter initialises for seconds before any audio leaves (sinc-MGa at
# DSD256 on a laptop's CPU: 5–7 s, the port answering no Status meanwhile —
# observed 2026-10-03; the WSL2 hop flaps for seconds while music plays on).
START_LIMIT_S = 60.0
# A status asked this soon after a start's first command that says paused, on
# the take from before it, is no word of the start yet (Attempt._paused):
# Desktop's first answers after its own Next, within a quarter second, are half
# the entry before's (playback.hqp_backend._runs_on). The poller's next read,
# a second on, is past it
UNSAID_S = 1.0
# HQPlayer's own advance onto an entry of another rate: at the end of the one
# before it stops on no entry (track 0, its track_serial one more), plays out
# the tail, then builds the next entry or refuses it — the tail up to 1.71 ×
# the output delay (an output delay of 3.05 s: decided at +5.2 s, playing at
# +6.2 s; Desktop 6.2.4, 2026-10-18), a build up to ten seconds (a heavy SDM
# filter changed mid-play, 2026-10-11). Judged at the first stopped tick +
# ADVANCE_DELAYS × the last playing tick's output delay + ADVANCE_BUILD_S;
# with no output delay reported, ADVANCE_DELAY_S (the largest measured,
# rounded up), and the trace says so.
ADVANCE_DELAYS = 2
ADVANCE_BUILD_S = 11.0
ADVANCE_DELAY_S = 3.5
# ... and only from an entry's last seconds — its status read up to a second
# before the stop, the position HQPlayer refreshes once a second, the length
# in whole seconds: a click elsewhere in its window takes an entry of the
# owner's choosing, not the next
ADVANCE_END_S = 5.0
# A status and the meter's sound are put side by side within this: the
# frames come in bursts every 160 ms, and a status is timed by when its
# question went (started)
METER_SLACK_S = 0.5
# ... and sound that resumes this long after the quiet before it began, a
# session's first among it, begins a run of its own
# (playback.hqp_meter.RUN_GAP_S)
METER_GAP_S = 0.5
RING_SIZE = 20
LEDGER_SIZE = 2048
LOG_LINES = 200

HTTP_MODES = frozenset({"stream", "cut", "transcode", "preview"})
TRANSPORT = frozenset({"Play", "SelectTrack", "Next", "Previous"})
ON_AN_ENTRY = frozenset({"playing", "paused"})
STEP_COMMANDS = TRANSPORT | {"Stop", "Pause", "Seek", "PlaylistClear", "PlaylistRemove"}
# Sent from outside an attempt's own intent, these end it: the owner moved on
# — a stop or a pause, a DSP change (HQPlayer may stop the transport for its
# build: 6.2.3 on Windows did), a playlist emptied or replaced. Appends (a
# filler streaming an album in) and seeks or volume do not.
OWNER_COMMANDS = frozenset({"Stop", "Pause", "PlaylistClear", "SetMode", "SetFilter",
                            "SetShaping", "SetRate", "SetConvolution", "MatrixSetProfile"})
PROXY_ERRORS = frozenset({401, 403, 404, 500, 502, 504})

_lock = threading.Lock()
_ring: deque = deque(maxlen=RING_SIZE)
_ledger: "OrderedDict[str, dict]" = OrderedDict()   # handed URI → how and with what outcome
_by_slot: "OrderedDict[tuple, str]" = OrderedDict()  # slot key → the URI it was last handed as
_run_key = None
_follower: Optional["LogFollower"] = None   # the newest advance's log reader


# -- The hand-over ledger ---------------------------------------------------------
# What each URI HQPlayer holds stands for, and how its PlaylistAdd ended — an
# attempt on a playlist mirrored minutes ago still knows how its slot got there.

def mode_of(uri: str) -> str:
    if uri.startswith("file://"):
        return "path"
    if "/file/" in uri:
        return "stream"
    if "/preview/" in uri:
        return "preview"
    return "foreign"


def note_handover(uri: str, key: tuple, item, mode: str) -> None:
    entry = {"uri": uri, "ts": time.monotonic(), "mode": mode, "track_id": item.track_id,
             "media_file_id": item.media_file_id, "title": item.title,
             "artist": item.artist, "format": item.opener().get("format"),
             "length": item.duration_seconds, "ok": None, "result": None, "message": ""}
    with _lock:
        _ledger.pop(uri, None)
        _ledger[uri] = entry
        _by_slot.pop(key, None)
        _by_slot[key] = uri
        while len(_ledger) > LEDGER_SIZE:
            _ledger.popitem(last=False)
        while len(_by_slot) > LEDGER_SIZE:
            _by_slot.popitem(last=False)


def note_add(uri: str, ok: bool, result: Optional[str], message: str) -> None:
    """The FINAL outcome of handing `uri` to HQPlayer (after any retry)."""
    with _lock:
        entry = _ledger.get(uri)
        if entry is None:
            # Re-appended from HQPlayer's own playlist (queue_insert_next).
            entry = _ledger[uri] = {"uri": uri, "ts": time.monotonic(), "mode": mode_of(uri),
                                    "track_id": None, "media_file_id": None,
                                    "title": "", "artist": ""}
        entry.update(add_ts=time.monotonic(), ok=ok, result=result, message=message)


def handover(uri: Optional[str]) -> Optional[dict]:
    if not uri:
        return None
    with _lock:
        entry = _ledger.get(uri)
        return dict(entry) if entry else None


def handover_like(same) -> Optional[dict]:
    """The newest hand-over whose URI names the same entry as `same` says —
    HQPlayer reports a URI back in its own form (Desktop 6: `file://E:/…`,
    two slashes; escaped brackets), never byte for byte as it was handed."""
    with _lock:
        entries = list(_ledger.items())
    return next((dict(e) for uri, e in reversed(entries) if same(uri)), None)


def handed_uri(key: tuple) -> Optional[str]:
    with _lock:
        return _by_slot.get(key)


# -- Attempts ---------------------------------------------------------------------

@dataclass
class Attempt:
    intent: str
    # HQPlayer's entry it should play — never the queue's slot, which the
    # gaps move away from it (playback.hqp_backend.Entry); None = read off HQPlayer
    slot: Optional[int] = None
    uris: Optional[list] = None          # what this intent handed, in playlist order
    items: Optional[list] = None         # their queue items (a replace: the queue still holds the old ones)
    id: int = field(default_factory=_new_id)
    # Through the module's `time` at each attempt, as every other stamp here
    # is read: bound once (default_factory=time.monotonic), it kept the clock
    # of the class's definition beside whatever stands in for the module's
    started: float = field(default_factory=lambda: time.monotonic())
    # ...and when that was by the wall clock: the trace's time of day, never
    # a moment anything here is compared with
    at: float = field(default_factory=lambda: time.time())
    t0: Optional[float] = None           # its first transport command
    # When its entry was taken: its first transport command went onto the
    # connection, or HQPlayer's own advance was seen (started)
    take: Optional[float] = None
    # ...and the same moment by the wall clock (CommandOutcome.at less the
    # round trip; the advance's tick's TrackStatus.at): where the meter's
    # length of the entry counts from it (_ran_out)
    take_at: Optional[float] = None
    # What HQPlayer's meter stream showed, as the latest tick read it
    # (playback.hqp_meter.HqpMeter.seen): its sessions and runs of sound
    # since the attempt began, and when that tick was asked for; None while
    # no tick brought it
    meter: Optional[dict] = None
    meter_at: Optional[float] = None
    steps: list = field(default_factory=list)
    adds: dict = field(default_factory=lambda: {"count": 0, "failed": []})
    ticks: list = field(default_factory=list)
    misses: list = field(default_factory=list)
    error: Optional[str] = None          # raised before a command reached HQPlayer
    end: Optional[str] = None            # window | hard | owner | superseded | shutdown | refused
    facts: Optional[dict] = None
    verdict: Optional[dict] = None
    hqp_log: Optional[dict] = None
    # A failure HQPlayer has since gone past — answered (an `unreachable`),
    # or played that very slot (note_playing): it explains nothing any more.
    cleared: bool = False
    stop_asked: bool = False             # its stop at the start was judged (stopped_at_start)
    # HQPlayer's own advance (advance()): the entry before, the take's
    # track_serial, the output delay its deadline counts and the deadline,
    # its log — None not followed (no log here), "followed", "lost" (a read
    # that failed, a file cut short), "hung" (an earlier reader still hangs:
    # none started) — and the refusal it named (heard): the trace's "advance"
    advance: Optional[dict] = None
    follower: Optional["LogFollower"] = None
    # The Seeks HQPlayer took while it was watched — its start's own (a
    # resume's), and anyone's since (sought) — as (when answered, the
    # second): the position each sets is no audio leaving (started)
    seeks: list = field(default_factory=list)
    # HQPlayer's track_serial before its first transport command: the
    # latest status read before it, else the one read before it was watched;
    # None where HQPlayer names none (HQPlayer 5). A start HQPlayer has yet
    # to take leaves it so (_yet_to_take)
    serial_before: Optional[int] = None
    # HQPlayer stood on an entry, playing or paused, as the command was sent
    # — the same latest status before it — as before HQPlayer's own advance:
    # a stop with the serial moved is then the tail of that entry and the
    # build of the next (_stopped_after_take)
    from_entry: bool = False
    # When its own Stop before its start went (its bytes): a status asked
    # before it says nothing of what the start goes to (_before_command)
    stop_sent: Optional[float] = None
    # What its start is for, where the node knows it (aim): the queue item
    # and the second it starts at — its start's own, or the entry HQPlayer's
    # own advance moves on to, from 0
    target: Optional[tuple] = None
    # The number of a person's Play, or a tap, taken for this start, a Next or
    # a Previous (under_way): kept until HQPlayer plays, and sent where it
    # stays paused instead (play_due)
    play: Optional[int] = None
    # A start that took HQPlayer back from another controller, which held it
    # as the start was asked for — a play press, a new queue played
    # (playback.hqp_backend._press, replace_queue): a Stop the node did not
    # send while it starts is that controller's (verdict); and whether that
    # controller held it paused (its own Stop follows its Pause: Roon's, 5 s
    # after it)
    taken_back: bool = False
    held_paused: bool = False

    def record(self, o: CommandOutcome) -> None:
        """A command this intent sent, with HQPlayer's answer."""
        command = o.during or o.command
        with _lock:
            if command == "PlaylistAdd":
                self.adds["count"] += 1
                if o.failed and len(self.adds["failed"]) < 5:
                    self.adds["failed"].append({"uri": o.attributes.get("uri", ""),
                                                "result": o.result, "message": o.message})
                return
            if command not in STEP_COMMANDS and not o.failed:
                return
            if command == "Stop" and not o.failed and self.t0 is None:
                # Its own Stop before its start (a new queue's, a play
                # press's): the start goes to a stopped HQPlayer
                self.from_entry = False
                self.stop_sent = o.sent or o.ts
            if command in TRANSPORT and self.t0 is None:
                self.t0 = o.ts
                self.take = o.sent or o.ts
                self.take_at = o.at - (o.ts - self.take)
            if command == "SelectTrack" and o.result == "OK":
                self.slot = int(o.attributes.get("index") or 0) or self.slot
            if command == "Seek" and not o.failed:
                self.seeks.append((o.ts, float(o.attributes.get("position") or 0)))
            self.steps.append({"ts": o.ts, "command": command, "result": o.result,
                               "message": o.message, "attributes": dict(o.attributes)})

    def aim(self, item, second: float = 0.0) -> None:
        """The queue item its start is for, and the second (target)."""
        with _lock:
            self.target = (item, float(second))

    def sought(self, o: CommandOutcome) -> None:
        """A Seek HQPlayer took from outside this intent while it is watched
        — the person's, made while the start was under way: the start goes
        on at its second (target)."""
        with _lock:
            second = float(o.attributes.get("position") or 0)
            self.seeks.append((o.ts, second))
            if self.target is not None:
                self.target = (self.target[0], second)

    def refused(self, command: str, message: str) -> None:
        """A command that never reached HQPlayer (no connection to send it on)."""
        with _lock:
            self.error = self.error or f"{command}: {message}"
            self.steps.append({"ts": time.monotonic(), "command": command, "result": "refused",
                               "message": message, "attributes": {}})

    def tick(self, status, state: str, read_at: float, meter: Optional[dict] = None) -> None:
        """A status the poller asked for at `read_at`, when its bytes went
        onto the connection, and what the meter stream had shown by then
        (`meter`: HqpMeter.seen, kept from the attempt's beginning on). One
        asked before t0 — the outcome of the attempt's first transport
        command, HQPlayer's answer or the moment the client gave up on it;
        an advance's, when its own first stopped status was asked for — is
        no tick of the attempt: it says what HQPlayer held before the
        command, which another thread may send between the poller's
        questions — its track_serial is the one before (serial_before), and
        whether it stood on an entry (from_entry). The attempt's own sequence
        may hand it the status it read before its command, too."""
        with _lock:
            if meter is not None:
                self.meter, self.meter_at = _since(meter, self.started), read_at
            if self._before_command(status, state, read_at):
                return
            self.ticks.append(tick_of(status, state, read_at))
            if state == "playing":
                self.play = None
            follower = self.follower
        if follower is not None:
            follower.wake()

    def asked_before(self, status, state: str, read_at: float) -> None:
        """A status a poller's tick asked for at `read_at`, the tick having
        begun before this attempt was watched (a tick ticks the attempt it
        took at its top): what HQPlayer held before the command where it was
        asked before t0, else nothing — never a tick of it."""
        with _lock:
            self._before_command(status, state, read_at)

    def _before_command(self, status, state: str, read_at: float) -> bool:
        """Was the status asked for at `read_at` asked before t0? Kept then
        as what HQPlayer held before the command (serial_before,
        from_entry). The link carries one request at a time from its bytes
        to its answer (HqpLink._take): bytes that went before the command's
        outcome went before the command's own. Called under _lock."""
        if self.t0 is not None and read_at >= self.t0:
            return False
        if status.track_serial is not None:
            self.serial_before = status.track_serial
        if self.stop_sent is None or read_at > self.stop_sent:
            self.from_entry = state in ON_AN_ENTRY
        return True

    def stopped_at_start(self) -> bool:
        """The first tick since the transport command that says HQPlayer
        stopped at 0 s, nothing having played yet: how a rate HQPlayer
        refuses looks — it takes the Play and stops at once. True once: the
        close's questions are asked then, and an attempt the rate check
        names a stop for, without a hedge and not as one that may come,
        closes at that tick (end "refused") instead of at the window
        (names_cause). Never while HQPlayer has yet to take the start
        (_yet_to_take): it decides after its build."""
        with _lock:
            # An advance stops by its first tick: HQPlayer decides after its tail
            if (self.stop_asked or self.t0 is None or self.advance is not None or not self.ticks
                    or started(self._of_its_own(), None, self.meter, self.take, self.seeks)
                    or self._yet_to_take()):
                return False
            last = self.ticks[-1]
            if last["state"] != "stopped" or last["position"] > 0:
                return False
            self.stop_asked = True
            return True

    def miss(self, message: str, *, silent: bool = False) -> None:
        """A status read that got nothing: `silent` when HQPlayer took it and
        did not answer (busy building), not when it refused or closed."""
        with _lock:
            if self.t0 is not None:
                self.misses.append({"ts": time.monotonic(), "message": message, "silent": silent})

    def intent_done(self, exc: Optional[BaseException]) -> None:
        """The intent returned: a fact that settles it now — a command that
        never reached HQPlayer, the FINAL answer to a transport command being
        a refusal (the last answer of each command counts), or no transport
        command sent at all — closes it on the next poller pass instead of
        after the window."""
        with _lock:
            if exc is not None and self.error is None:
                self.error = str(exc) or type(exc).__name__
            hard = (self.error is not None or self.t0 is None
                    or _final_refusal(self.steps) is not None)
            if hard and self.end is None:
                self.end = "hard"

    def request_end(self, why: str) -> None:
        with _lock:
            if self.end is None:
                self.end = why

    def supersede(self) -> None:
        """Taken over, as this pass's read found: it ends superseded — also
        where its window ran out by that same read (`due` is asked first in
        a pass, and its end stands for good). What HQPlayer holds at that
        read is the other controller's, never what this start is judged on:
        with the window left standing, a takeover read one poll's back-off
        late was judged "HQPlayer could not play it" on the other
        controller's entry. An end of another kind — a refusal, the owner's
        — stands."""
        with _lock:
            if self.end in (None, "window"):
                self.end = "superseded"

    def due(self, now: float) -> Optional[str]:
        """Why it closes now, or None while it is still watching: the
        window — an advance's deadline — and past it a start HQPlayer is
        still making (see START_LIMIT_S) — judged before the audio leaves, a
        play that initialises for seven seconds read as nothing explaining
        it. Before either, one HQPlayer never answered (_unanswered)."""
        with _lock:
            if self.end is not None:
                return self.end
            if self.t0 is None:
                return None
            if not self._unanswered():
                if now < (self.advance["deadline"] if self.advance else self.t0 + OBSERVE_S):
                    return None
                if now < self.t0 + START_LIMIT_S and self._starting():
                    return None
            self.end = "window"
            return self.end

    def _starting(self) -> bool:
        """No start yet, and HQPlayer's last word was silence — it took the
        read and said nothing (a build) — or, at the latest tick, sound ran
        on the meter (HQPlayer sounds, and has yet to say what), or it said
        it plays, or a state its SDK does not name (Embedded said 5 while it
        started a play), or it has yet to take the start (_yet_to_take: a
        build it answers through). Refused or closed is HQPlayer away, judged
        at the window; an entry it left still named by then, a start it never
        made. Called under _lock."""
        ticks = self._of_its_own()
        if (started(ticks, self._serial(), self.meter, self.take, self.seeks)
                or (self.ticks and (not ticks or ticks[-1] is not self.ticks[-1]))):
            return False
        last_tick = ticks[-1] if ticks else None
        last_miss = self.misses[-1] if self.misses else None
        if last_miss is not None and (last_tick is None or last_miss["ts"] > last_tick["ts"]):
            return last_miss.get("silent", False)
        runs = (self.meter or {}).get("runs")
        if runs and self.meter_at - runs[-1]["last"] <= METER_SLACK_S:
            return True
        return last_tick is not None and (last_tick["state"] in ("playing", "unknown")
                                          or self._yet_to_take())

    def _unanswered(self) -> bool:
        """HQPlayer never answered this start's last command — the wait ran
        out, or its connection ended — and answers again: stopped, or playing
        on what it played, nothing of the start played and its take not
        moved. No answer is to come, so no press waits for this start any
        more: the next one makes it anew. HQPlayer may build it all the same,
        which is what any start whose window ran out leaves
        (HqpBackend._unheard). Called under _lock."""
        sent = [s for s in self.steps if s["command"] in TRANSPORT]
        last, own = self.ticks[-1] if self.ticks else None, self._of_its_own()
        return (bool(sent) and sent[-1]["result"] == "lost" and last is not None
                and last["ts"] >= sent[-1]["ts"] and last["state"] in ("stopped", "playing")
                and last.get("serial") == self.serial_before
                and not any(t["state"] == "playing" for t in own))

    def _yet_to_take(self) -> bool:
        """Has HQPlayer yet to take this play's start — one it was sent as a
        Play or a SelectTrack? Stopped at its latest tick, nothing played,
        its track_serial still the one from before the command: a start it
        builds first while it answers — Desktop 6.2.4, a heavy SDM filter on
        CUDA, answered the Play at once and said stopped, track 0, the
        serial unchanged, until its engine ran (2026-10-21). A start it
        takes moves the serial, one it refuses at once too. Unknown where
        HQPlayer names no serial, and for a Next or a Previous sent to a
        stopped HQPlayer, never seen. Called under _lock."""
        last = self.ticks[-1] if self.ticks else None
        return (self.advance is None and last is not None and last["state"] == "stopped"
                and self.serial_before is not None and last.get("serial") == self.serial_before
                and not any(t["state"] == "playing" for t in self._of_its_own())
                and any(s["command"] in ("Play", "SelectTrack") for s in self.steps))

    def _stopped_after_take(self) -> bool:
        """Did HQPlayer stop this start once it had taken it — refused it, or
        stopped from its own window or another controller? Taken once it said
        it plays the take — a status past serial_before: the entry it played
        before the command is none of it — or, sent to a stopped HQPlayer,
        once the serial moved: it moves it as it takes a start there or
        refuses one. From an entry it played or paused on, a stop with the
        serial moved and nothing of the take played is HQPlayer between the
        two — the tail of the one before, then the build of the next, as on
        its own advance (from_entry) — and the attempt's own close ends it.
        Till 2026-12-26 one from a pause was read as its refusal: a Play
        pressed there went to an HQPlayer on no entry, which starts its list
        from the top. Called under _lock."""
        last = self.ticks[-1] if self.ticks else None
        if last is None or last["state"] != "stopped":
            return False
        if any(t["state"] == "playing" and (self.serial_before is None or t.get("serial") != self.serial_before)
               for t in self.ticks):
            return True
        return (not self.from_entry and self.serial_before is not None
                and last.get("serial") not in (None, self.serial_before))

    def snapshot(self) -> dict:
        with _lock:
            out = {"intent": self.intent, "started": self.started, "t0": self.t0, "take": self.take,
                   "take_at": self.take_at,
                   "meter": copy.deepcopy(self.meter),
                   "end": self.end, "error": self.error, "slot": self.slot,
                   "uris": list(self.uris) if self.uris else None,
                   "steps": copy.deepcopy(self.steps), "adds": copy.deepcopy(self.adds),
                   "ticks": copy.deepcopy(self.ticks), "misses": list(self.misses),
                   "seeks": list(self.seeks), "serial_before": self.serial_before,
                   "from_entry": self.from_entry}
            if self.advance is not None:
                out["advance"] = dict(self.advance)
            if self.taken_back:
                out["taken_back"] = True
            if self.held_paused:
                out["held_paused"] = True
            return out

    def play_due(self) -> Optional[int]:
        """The Play taken for this start (under_way), once, where HQPlayer
        stands paused instead: a paused HQPlayer may move at its own Next or
        Previous and stay paused, or play — its Status says."""
        with _lock:
            n = self.play if self._paused() else None
            if n is not None:
                self.play = None
            return n

    def _paused(self) -> bool:
        """Does HQPlayer, as its latest tick read it, stand paused — a Pause
        made in its own window, a Next it took and stays paused at: no start?
        Not said yet by a status right behind its command (UNSAID_S) that
        names the take from before it. Called under _lock."""
        last = self.ticks[-1] if self.ticks else None
        return last is not None and last["state"] == "paused" and (
            self.serial_before is None or last.get("serial") != self.serial_before
            or last["ts"] >= self.t0 + UNSAID_S)

    def moved(self) -> bool:
        """HQPlayer started it: audio left (started)."""
        with _lock:
            return started(self._of_its_own(), self._serial(), self.meter, self.take, self.seeks)

    def under_way(self, of: Optional[tuple] = None, *, past_window: bool = False,
                  play: Optional[int] = None) -> bool:
        """Its start is under way: nothing ended it, HQPlayer has not started
        it (started), nor stands paused (_paused), nor
        stopped what it took (_stopped_after_take): a stop where it has yet
        to take the start is its build (_yet_to_take), one between the entry
        it played and the next its tail and build. `of`: (a queue item, a
        second), and the start is that very one (target) — the item by
        identity, a track queued twice being two. `past_window`: its window
        run out is no end here — asked by the pass whose read ran it out,
        of what that read found (a takeover: supersede). `play`: the number
        of a person's Play, or a tap, that is this start then: kept where
        HQPlayer may yet stay paused (play_due) — at its own Next or
        Previous, never at a start the node sent it a Play for: paused
        then, somebody paused it."""
        with _lock:
            ended = self.end is not None and not (past_window and self.end == "window")
            if (ended or self._paused() or self._stopped_after_take()
                    or (of is not None and (self.target is None or self.target[0] is not of[0]
                                            or self.target[1] != float(of[1])))
                    or started(self._of_its_own(), self._serial(), self.meter, self.take, self.seeks)):
                return False
            if play is not None and self.advance is None and not any(
                    s["command"] in ("Play", "SelectTrack") for s in self.steps):
                self.play = play
            return True

    def heard_at(self, serial: Optional[int]) -> Optional[float]:
        """When the meter heard the start of the take `serial` names
        (heard_start) — HQPlayer may move on to another entry inside the
        window — or None. A serial None (HQPlayer 5 reports none) is any
        take of the window."""
        with _lock:
            return heard_start(self.ticks, serial, self.meter, self.take)

    def _of_its_own(self) -> list:
        """Its ticks but those of the entry it left: sent to another entry,
        HQPlayer may say it plays that one, on the take before the command
        (serial_before), for a status or more. Called under _lock."""
        jumped = any(s["command"] == "SelectTrack" for s in self.steps)
        if not jumped or self.serial_before is None:
            return self.ticks
        return [t for t in self.ticks if t["state"] != "playing" or t["track"] == self.slot
                or t.get("serial") != self.serial_before]

    def _serial(self) -> Optional[int]:
        """An advance's take; None for a play. Called under _lock."""
        return self.advance["serial"] if self.advance else None

    def follow(self, info: dict, wake_poller) -> None:
        """Follow HQPlayer's log on this machine while this advance waits
        for its deadline (LogFollower) — stopped as it closes. While an
        earlier advance's reader is still alive (an open on a mount that
        dropped hangs), none is started: this one has its deadline alone,
        and the trace says so."""
        global _follower
        with _lock:
            if _follower is not None and _follower.alive():
                self.advance["log"] = "hung"
                return
            self.follower = _follower = LogFollower(self, info, wake_poller)
        self.follower.start()

    def heard(self, line: str, rate_in: Optional[int]) -> None:
        """HQPlayer's log refused this advance's rate combination
        (LogFollower), with the rate its engine took in as that refusal names
        it or its own "Rate:" line before it, read since the stop: it closes
        at the poller's next pass, as refused."""
        with _lock:
            self.advance["line"] = line
            self.advance["rate_in"] = rate_in
            if self.end is None:
                self.end = "refused"

    def following(self, state: str) -> None:
        """Its log "followed" from the stop's offset, or "lost" on a read
        that failed: the trace says which (LogFollower)."""
        with _lock:
            self.advance["log"] = state


def tick_of(status, state: str, read_at: float) -> dict:
    """One status read as an attempt's trace keeps it, at the time it was
    asked for."""
    return {"ts": read_at, "state": state, "track": status.track_index,
            "position": status.position, "length": status.length,
            "speed": status.process_speed, "in_fill": status.input_fill,
            "out_fill": status.output_fill, "tracks_total": status.tracks_total,
            "mode": status.active_mode, "filter": status.active_filter,
            "shaper": status.active_shaper, "rate": status.active_rate,
            "src_rate": status.src_rate, "sdm": status.src_sdm, "serial": status.track_serial}


def started(ticks: list, serial: Optional[int] = None, meter: Optional[dict] = None,
            take: Optional[float] = None, seeks=()) -> bool:
    """The start signal, asked of this one place by every attempt, a play's
    and an advance's. `meter` is what HQPlayer's meter stream showed (its
    runs of sound: playback.hqp_meter.HqpMeter.seen), `take` when the
    attempt's entry was taken. A new entry has started when
    - a status says HQPlayer plays an entry it names while sound runs, and
      the sound goes on METER_SLACK_S past it; or
    - sound begins after the take, after a quiet the meter watched for
      METER_GAP_S or more, and lasts that long — for an advance, with no
      status of another take read before it;
    never on the meter alone: the entry before HQPlayer's own advance, or
    the one a jump leaves, sounds on for a moment past the take, while a
    status may already name the next, and a socket opened about then meets
    that sound at once. Or HQPlayer said it
    played and the position moved: audio left, a source's digital silence
    too, which the meter shows as none. A position that has not moved
    judges nothing where the meter heard the start: one may stay at 0 for
    seconds while the meter shows sound. Nor does one a Seek set (`seeks`,
    the attempt's): a resume's start puts it at its second, and a Seek made
    while HQPlayer builds moves it with no audio leaving. For an advance, a
    status counts only on its take (`serial`: HQPlayer's track_serial at its
    first stopped tick) — a Play of that entry afterwards takes it again, one
    more, and is an attempt of its own."""
    return heard_start(ticks, serial, meter, take) is not None or _moved(_playing(ticks, serial), seeks)


def heard_start(ticks: list, serial: Optional[int] = None, meter: Optional[dict] = None,
                take: Optional[float] = None) -> Optional[float]:
    """When the meter heard the start (started's meter clauses), on its
    clock (time.monotonic()): the earliest run of sound that makes one — from the
    take where that run began before it (the entry a jump left sounding on
    into the new one). None while the meter heard none: a position that
    moved says that audio left, not when."""
    runs = (meter or {}).get("runs") or ()
    heard = [r["start"] if take is None else max(r["start"], take) for r in runs
             if any(r["start"] - METER_SLACK_S <= t["ts"] <= r["last"] - METER_SLACK_S
                    for t in _playing(ticks, serial) if t["track"] >= 1)]
    if take is not None:
        heard += [r["start"] for r in runs if _resumed(r, take) and not _other_take(ticks, serial, r)]
    return min(heard, default=None)


def _moved(playing: list, seeks=()) -> bool:
    """The position these playing statuses read moved: audio left. It moves
    from where the take began, 0, or from the second the newest Seek before
    a status set — read by the statuses asked after that Seek's answer
    (`seeks`: (answered, second)); a status asked before it says nothing of
    it, the link answering one request at a time."""
    runs, rest, origin = [], list(playing), 0.0
    for answered, second in sorted(seeks):
        runs.append((origin, [t for t in rest if t["ts"] < answered]))
        rest, origin = [t for t in rest if t["ts"] >= answered], second
    runs.append((origin, rest))
    return any(any(t["position"] >= origin + 1.0 for t in run)
               or (len(run) >= 2 and run[-1]["position"] > run[0]["position"])
               for origin, run in runs)


def _playing(ticks: list, serial: Optional[int]) -> list:
    return [t for t in ticks if t["state"] == "playing" and (serial is None or t.get("serial") == serial)]


def _resumed(run: dict, take: float) -> bool:
    """Sound that began after the take, after a quiet the meter watched for
    METER_GAP_S or more (from the sound before it, or its session's open),
    and lasted as long: a burst a stalled stream delivers at once is the
    sound from before the stall, never a start."""
    return (run["start"] > take and run["start"] - run["since"] >= METER_GAP_S
            and run["last"] - run["start"] >= METER_GAP_S)


def _other_take(ticks: list, serial: Optional[int], run: dict) -> bool:
    """For an advance (`serial`, its take), a status of another take read
    before `run` began: that sound is the other take's."""
    return serial is not None and any(t.get("serial") not in (None, serial) and t["ts"] <= run["start"]
                                      for t in ticks)


def _since(meter: dict, at: float) -> dict:
    """What the meter showed from `at` on: the sessions open then or since,
    the runs of sound that lasted to it or began after."""
    return {"sessions": [dict(x) for x in meter["sessions"] if x["closed"] is None or x["closed"] >= at],
            "runs": [dict(r) for r in meter["runs"] if r["last"] >= at]}


def advance(entry: int, serial: int, output_delay: Optional[float], now: float, at: float) -> Attempt:
    """HQPlayer's own advance from `entry`, seen at its first stopped tick
    (`now`, the same moment by the wall clock `at`, its track_serial `serial`): an
    attempt on the entry after it, watched from that tick to its deadline
    (ADVANCE_DELAYS)."""
    delay = output_delay or ADVANCE_DELAY_S
    return Attempt(intent="advance", slot=entry + 1, t0=now, take=now, take_at=at, from_entry=True,
                   advance={"from": entry, "serial": serial, "output_delay": delay,
                            "delay_assumed": not output_delay,
                            "deadline": now + ADVANCE_DELAYS * delay + ADVANCE_BUILD_S,
                            "log": None, "line": None, "rate_in": None})


class LogFollower:
    """HQPlayer's log on this machine, followed while an advance attempt
    waits for its deadline: from the log's size at the first stopped tick, a
    refused rate combination HQPlayer writes closes the attempt at once
    (Attempt.heard, then `wake_poller`). Its own thread finds and opens the
    file once and, woken by each status tick (wake), reads only the bytes
    appended since — a partial last line waits for the next tick; the
    poller never touches the file (an open on a mount that dropped can hang
    for minutes), and while one hangs no other is started (Attempt.follow).
    Any trouble — no log, a refused read, a file shorter than at the stop
    (cut or rotated) — ends the following quietly, with one line in our
    log: the deadline judges the attempt."""

    def __init__(self, attempt: Attempt, info: dict, wake_poller) -> None:
        self._attempt, self._info, self._wake_poller = attempt, dict(info or {}), wake_poller
        self._tick = threading.Event()
        self._stopped = False
        self._thread: Optional[threading.Thread] = None
        self.offset = None              # how far into the file it has read

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="hqp-log-follow")
        self._thread.start()

    def alive(self) -> bool:
        return self._thread is None or self._thread.is_alive()

    def wake(self) -> None:
        self._tick.set()

    def stop(self) -> None:
        self._stopped = True
        self._tick.set()

    def _run(self) -> None:
        att = self._attempt.id
        try:
            path, note, _ = _local_log(self._info)
            if path is None:
                logger.info("HQPlayer's log not followed for attempt %d: %s", att, note)
                return
            with open(path, "rb") as f:
                self.offset = f.seek(0, os.SEEK_END)
                self._attempt.following("followed")
                rest, taken = b"", None
                while True:
                    self._tick.wait()
                    self._tick.clear()
                    if self._stopped:
                        return
                    size = os.fstat(f.fileno()).st_size
                    if size < self.offset:
                        self._attempt.following("lost")
                        logger.info("HQPlayer's log not followed further for attempt %d: "
                                    "shorter than at its stop", att)
                        return
                    chunk = f.read(size - self.offset)
                    self.offset += len(chunk)
                    *lines, rest = (rest + chunk).split(b"\n")
                    for raw in lines:
                        line = raw.decode("utf-8", "replace").rstrip("\r")
                        took = _RATE_IN.search(line)
                        if took:
                            taken = int(took.group(1))
                        refused = _REFUSAL.search(line)
                        if refused:
                            self._attempt.heard(line, _rate_taken(refused, taken))
                            self._wake_poller()
                            return
        except (OSError, ET.ParseError) as e:
            if self.offset is None:
                logger.info("HQPlayer's log not followed for attempt %d: %s", att, e)
            else:
                self._attempt.following("lost")
                logger.info("HQPlayer's log not followed further for attempt %d: %s", att, e)


def close(attempt: Attempt, facts: dict) -> bool:
    """Judge a finished attempt — an advance with the refusal its log named
    while it waited — and keep it; an advance HQPlayer played, or one another
    action took over, is not kept: the ring holds what failed. Returns
    whether the failing run (failing_run) changed — the notices channel is
    woken on that."""
    if attempt.follower is not None:
        attempt.follower.stop()
    with _lock:
        advance = dict(attempt.advance) if attempt.advance is not None else None
    if advance is not None:
        # what the follower heard after the facts were read is the trace's too:
        # the log read after this judges by the trace (attach_log)
        facts = {**facts, "advance": advance}
    heard = _refusal_heard(advance)
    v = verdict(facts, {"cause": heard} if heard else None)
    with _lock:
        attempt.facts = facts
        attempt.verdict = v
        if attempt.advance is not None and v["code"] in ("played", "interrupted"):
            return False
        _ring.append(attempt)
    return _run_changed()


def record_unreachable(message: str, context: dict) -> bool:
    """A play intent that never reached HQPlayer — the play-intent gate's
    GetInfo got no answer. Kept as a closed attempt of its own."""
    attempt = Attempt(intent="play", error=message, end="hard")
    now = time.monotonic()
    return close(attempt, {"intent": "play", "started": attempt.started, "t0": None,
                           "closed": now, "end": "hard", "error": message, "slot": None,
                           "expected_uri": None, "mode": None, "handover": None,
                           "steps": [], "adds": {"count": 0, "failed": []}, "ticks": [],
                           "misses": [], "proxy": None, "playlist": None,
                           "item": None, "context": context})


_NO_RATE_LINE = re.compile(r"No suitable output rate for (\d+)[^\n]*")


def other_reason(log: Optional[dict]) -> Optional[str]:
    """The node's sentence for why HQPlayer refused another controller's
    track — the refusal its log named; None where it names none (ROON-COEX
    §6.1 P7: the node's words, HQPlayer's own line in the Why sheet)."""
    cause = (log or {}).get("cause") or {}
    line = cause.get("line") or ""
    if cause.get("code") == "no_output_rate":
        m = _NO_RATE_LINE.search(line)
        return f"no output rate for {rate_name(int(m.group(1)))} in its output family" if m else None
    if cause.get("code") == "rate_filter":
        m = _REFUSAL.search(line)
        src = m.group("src") if m else None
        return (f"its filter is not possible at {rate_name(int(src))}" if src
                else "its filter is not possible at that rate")
    return None


def other_cause(log: Optional[dict]) -> Optional[str]:
    """Which setting a refusal of another controller's track names
    (other_reason), as a rate_refused verdict's `cause` names it for the
    node's own: the "filter" its rate does not fit, or the output "rate" its
    family has none for — the picker a toast's "HQPlayer settings" opens
    (BACKLOG B-89). None where the log names neither."""
    return {"rate_filter": "filter", "no_output_rate": "rate"}.get(((log or {}).get("cause") or {}).get("code"))


def record_other_refused(uri: Optional[str], log: dict, reason: str) -> Attempt:
    """A track of another controller's that HQPlayer refused while that
    controller held it — the takeover the node judged on a playlist not its
    own (ROON-COEX F7) — kept as a closed attempt of its own (§6.1 P7): its
    verdict says HQPlayer refused the other app's track, the node's sentence
    for the cause, HQPlayer's own line in the log beside it — never one of
    the node's plays (failing_run leaves it out). Returns the attempt."""
    attempt = Attempt(intent="other", end="hard")
    now = time.monotonic()
    attempt.facts = {"intent": "other", "started": attempt.started, "t0": None, "closed": now, "end": "hard",
                     "error": None, "slot": None, "uri": uri, "expected_uri": uri, "mode": None, "handover": None,
                     "steps": [], "adds": {"count": 0, "failed": []}, "ticks": [], "misses": [],
                     "proxy": None, "playlist": None, "item": None, "context": {}}
    attempt.verdict = {"code": "other_refused", "title": "HQPlayer refused the other app's track",
                       "sentence": f"HQPlayer refused the other app's track: {reason}.",
                       "next": "The other app decides what it plays; Play in Sautium takes HQPlayer back."}
    attempt.hqp_log = log
    with _lock:
        _ring.append(attempt)
    return attempt


def attach_log(attempt: Attempt, log: dict) -> bool:
    """HQPlayer's log, read after the attempt closed. A verdict the protocol
    left without a cause, or a refused rate, is judged again with it: the
    log's line can name the refusal, and is quoted. An advance that closed
    on the refusal its log named since its stop keeps that line as the log's
    cause, on the sheet as in the verdict: the tail read now finds its cause
    by the file's add, which a queue handed over at once logged before every
    play. The new verdict replaces the old in place — the Diagnostics list,
    the sheet, Now Playing's offer; no new toast. Returns whether the failing
    run changed.

    The verdict read, the judgment and the write are one moment under the
    lock (B-9): a late start (late_start) or a slot heard playing
    (note_playing) that comes meanwhile is judged after it, never written
    over — `played` stays, and a cleared attempt is not judged again."""
    with _lock:
        facts = attempt.facts
        heard = _refusal_heard((facts or {}).get("advance"))
        if heard:
            log = {**log, "cause": heard}
        attempt.hqp_log = log
        code = (attempt.verdict or {}).get("code")
        if (facts is None or attempt.cleared
                or code not in ("not_played", "unknown", "rate_refused", "other_stopped")):
            return False
        attempt.verdict = verdict(facts, log)
    return _run_changed()


def note_answered() -> bool:
    """HQPlayer answered a status read: an `unreachable` run ends here — the
    condition ends when its source does. Returns whether the run changed."""
    with _lock:
        newest = next((a for a in reversed(_ring)
                       if a.verdict and a.verdict["code"] != "interrupted"), None)
        if newest is None or newest.cleared or newest.verdict["code"] != "unreachable":
            return False
        newest.cleared = True
    return _run_changed()


def late_start(tick: dict, generation: int, meter: Optional[dict] = None) -> bool:
    """HQPlayer started an advance's entry after its deadline judged it, on
    that same take (track_serial as at its first stopped tick) — the start
    signal (started) says so, of this tick and what the meter stream has
    shown (`meter`: HqpMeter.seen): the attempt becomes `played` and its
    failure is cleared. A Play of that entry is another take, an attempt of
    its own, and changes nothing here. Returns whether the failing run
    changed."""
    with _lock:
        late = [a for a in _ring
                if a.advance is not None and a.verdict
                and a.verdict["code"] not in ("played", "interrupted")
                and a.advance["serial"] == tick.get("serial")
                and (a.facts or {}).get("generation") == generation
                and started([tick], a.advance["serial"], meter and _since(meter, a.started), a.take,
                            a.seeks)]
        for a in late:
            a.verdict = _v("played", a.facts, late_s=round(tick["ts"] - a.t0, 1))
            a.cleared = True
    return bool(late) and _run_changed()


def note_playing(slot: int, generation: int) -> bool:
    """HQPlayer plays this slot of this queue, its position moving and its
    speed keeping up: a failure judged on that very slot explains nothing
    any more — it is cleared, Now Playing stops offering it and a failing
    run ends. Without this, the end of an album brought back a failure from
    its start: a failed attempt is held back only while something plays.
    Returns whether the run changed."""
    with _lock:
        # Every failure judged on this slot of this queue, not the newest
        # alone: an unreachable attempt closed after it (a Play pressed again
        # while HQPlayer was still silent) kept the failure for good
        failed = [a for a in _ring
                  if a.verdict and not a.cleared
                  and a.verdict["code"] not in ("played", "interrupted")
                  and (a.facts or {}).get("slot") == slot
                  and (a.facts or {}).get("generation") == generation]
        if not failed:
            return False
        for a in failed:
            a.cleared = True
    return _run_changed()


# -- What HQPlayer refused of a batch ------------------------------------------------
# One notice per batch it refused files of — never one per track: what (the
# album, or the first track) and how many; the notices channel words the
# causes it may have. A batch it takes whole ends it.

_refused: Optional[dict] = None


def note_refused(items: list, total: int, *, stream: bool) -> bool:
    """HQPlayer refused `items` of a batch of `total` tracks it was handed.
    Returns whether the notices changed: a batch is a notice of its own."""
    global _refused
    albums = {it.album for it in items}
    what = items[0].album if len(albums) == 1 and items[0].album else items[0].title
    with _lock:
        _refused = {"since": _iso(time.time()), "what": what, "count": len(items),
                    "total": total, "stream": stream}
    return True


def note_taken() -> bool:
    """HQPlayer took a batch whole: the last refusal's notice is over.
    Returns whether the notices changed."""
    global _refused
    with _lock:
        changed, _refused = _refused is not None, None
    return changed


def refused() -> Optional[dict]:
    with _lock:
        return dict(_refused) if _refused else None


def failing_run() -> Optional[dict]:
    """Three or more closed attempts in a row ending in the same failure — a
    dead output, as opposed to one track that would not play. Another
    controller's refused track is none of the node's plays (record_other_refused),
    and a start another controller stopped (other_stopped) no failure of the
    output: passed over, as one another action took over is."""
    with _lock:
        closed = [(a.verdict, a.at, a.cleared) for a in reversed(_ring)
                  if a.verdict and a.intent != "other"]
    run: list = []
    for v, started, cleared in closed:
        if v["code"] in ("interrupted", "other_stopped"):
            continue
        if v["code"] == "played" or cleared or (run and v["code"] != run[0][0]["code"]):
            break
        run.append((v, started))
    if len(run) < 3:
        return None
    return {"code": run[0][0]["code"], "title": run[0][0]["title"],
            "next": run[0][0]["next"], "count": len(run), "since": _iso(run[-1][1])}


def _run_changed() -> bool:
    global _run_key
    run = failing_run()
    key = (run["code"], run["since"], run["count"]) if run else None
    with _lock:
        changed = key != _run_key
        _run_key = key
    return changed


def attempts() -> list:
    with _lock:
        return list(reversed(_ring))


def find(attempt_id: int) -> Optional[Attempt]:
    with _lock:
        return next((a for a in _ring if a.id == attempt_id), None)


def summary(a: Attempt) -> dict:
    with _lock:
        f = a.facts or {}
        item = f.get("item") or {}
        return {"id": a.id, "started": _iso(a.at), "intent": a.intent,
                "slot": f.get("slot"), "title": item.get("title") or "",
                "artist": item.get("artist") or "", "mode": f.get("mode"),
                "verdict": dict(a.verdict) if a.verdict else None}


def public(a: Attempt, *, redact: bool) -> dict:
    with _lock:
        d = {"id": a.id, "started": _iso(a.at), "intent": a.intent, "end": a.end,
             "verdict": copy.deepcopy(a.verdict), "facts": copy.deepcopy(a.facts),
             "hqp_log": copy.deepcopy(a.hqp_log)}
    return _redacted(d) if redact else d


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# -- The verdict --------------------------------------------------------------------

def _final_refusal(steps: list) -> Optional[dict]:
    """The transport command whose LAST answer was a refusal, if any."""
    last: dict = {}
    for s in steps:
        if s["command"] in TRANSPORT:
            last[s["command"]] = s
    return next((s for s in last.values() if s["result"] == "Error"), None)


def _other_stopped(f: dict, log: Optional[dict], owner: bool) -> bool:
    """Was a take-back stopped by the controller it took HQPlayer from? A
    start asked for while another controller held HQPlayer (taken_back),
    HQPlayer stopped at its latest tick, a Stop to explain it — that
    controller held HQPlayer paused (its own Stop due), or HQPlayer started
    it (its audio left) before it stopped — and nothing of the node's or
    HQPlayer's own explains it: no newer intent of the node's (owner), no Stop of the node's
    after its start, no refusal in HQPlayer's answers (the add, a transport
    command, an entry not kept), no cause in its log nor one the rate check
    names without a hedge — that controller's own Stop (Roon's, 5 s after its
    Pause: ROON-COEX §6.2 P6). HQPlayer stopping a take-back from a playing
    controller at once is no Stop of anyone's."""
    steps, ticks, pl = f.get("steps") or [], f.get("ticks") or [], f.get("playlist") or {}
    if not (f.get("taken_back") and ticks and ticks[-1]["state"] == "stopped") or owner:
        return False
    if not f.get("held_paused") and not started(ticks, None, f.get("meter"), f.get("take"), f.get("seeks") or ()):
        # One PLAYING answer at 0 s is how a start HQPlayer refuses may look
        # (playback.hqp_backend._spot_played): only its audio leaving shows it took it
        return False
    starts = [s["ts"] for s in steps if s["command"] in TRANSPORT]
    if starts and any(s["command"] == "Stop" and s["ts"] > max(starts) for s in steps):
        return False
    if (f.get("handover") or {}).get("ok") is False or _final_refusal(steps) is not None:
        return False
    if pl.get("read") and f.get("expected_uri") and pl.get("expected_present") is False:
        return False
    if names_cause(f.get("rate")):
        return False
    return not ((log or {}).get("cause") or {}).get("code")


def _load(ticks: list) -> Optional[dict]:
    """The host could not keep up: slower than real time on three ticks in
    a row (a single dip — a seek, a burst of other load — plays through), or
    the output buffer draining while the input held (a draining INPUT is a
    starving stream, not the DSP). The first two seconds are start-up."""
    playing = [t for t in ticks if t["state"] == "playing"]
    if not playing:
        return None
    late = [t for t in playing if t["ts"] >= playing[0]["ts"] + 2.0]
    run: list = []
    for t in late:
        run = run + [t["speed"]] if t.get("speed") and 0 < t["speed"] < 1.0 else []
        if len(run) >= 3:
            return {"speed": round(min(run), 2)}
    outs = [t["out_fill"] for t in late if t.get("out_fill") is not None]
    # A negative input fill is no input buffer at all: HQPlayer reads a file
    # it opened itself (-1, measured on Desktop 6.2.3) — nothing to starve.
    ins = [t["in_fill"] for t in late if t.get("in_fill") is not None and t["in_fill"] >= 0]
    tail = outs[-3:]
    if (len(tail) == 3 and all(b < a for a, b in zip(tail, tail[1:]))
            and tail[-1] < 0.1 * max(outs) and (not ins or min(ins[-3:]) >= 0.5 * max(ins))):
        return {"output_fill": tail[-1]}
    return None


def _heard(meter: Optional[dict], take: Optional[float]) -> list:
    """The meter's runs of sound of the take's entry (`meter`: what the
    stream showed, started): those that went on METER_GAP_S past the take
    (`take`) — sound that stopped within it is the entry a jump left."""
    if take is None:
        return []
    return [r for r in (meter or {}).get("runs") or () if r["last"] - take >= METER_GAP_S]


def _ran_out(tick: dict, meter: Optional[dict] = None, take: Optional[float] = None,
             moved: bool = True, take_at: Optional[float] = None) -> bool:
    """The entry the last playing `tick` read ran out: the position near its
    end — or, where no status saw its position move (`moved`), the meter
    heard the entry's length: its sound from its first after the take to
    the last that began by that tick, the silences between included
    (_heard). A build or a tail before the entry's first sound is none of
    it; sound the take did not stop counts from the take (`take_at`, its
    wall clock). A position that moves judges the end itself. Which runs
    count is read on the monotonic clock, as every window here; their
    length, a span of minutes held against the entry's own, on the wall's
    (the runs' `start_at`/`last_at`): a VM's monotonic clock runs slow by
    its rate error (WSL2 after the host slept: 4.9 %, a 300 s entry heard
    as ~285 s), which its time sync corrects on the wall alone (B-285 O1)."""
    length = tick.get("length")
    if not length:
        return False
    if tick["position"] >= length - 2.0:
        return True
    runs = [r for r in _heard(meter, take) if r["start"] <= tick["ts"] + METER_SLACK_S]
    if moved or not runs:
        return False
    first = min(runs, key=lambda r: r["start"])
    began = take_at if take > first["start"] else first["start_at"]
    return max(r["last_at"] for r in runs) - began >= length - 2.0


def _dsp_changed(ticks: list) -> bool:
    """Someone changed the DSP while the track was loaded — HQPlayer may
    stop the transport for the build (6.2.3 on Windows did; 6.2.4 plays
    on), so a stop that follows is the owner's, whoever made the change
    (HQPlayer's own window included). Only ticks of a loaded track count:
    before it loads, the previous track's rate shows."""
    loaded = {(t["mode"], t["filter"], t["shaper"], t["rate"]) for t in ticks
              if t["track"] >= 1 and t["length"] and t["filter"]}
    return len(loaded) > 1


def verdict(f: dict, log: Optional[dict] = None) -> dict:
    """The cause, from the facts an attempt gathered (playback.hqp_backend
    _finalize; the shape the fixtures in tests/fixtures/hqp_traces record)
    and HQPlayer's log once it was read (attach_log). Positive evidence of
    playback is weighed before any absence of evidence: a Next onto a track
    HQPlayer pre-buffered for gapless sends no new GET, and a playlist that
    drifted mid-append is still ours."""
    steps, ticks = f.get("steps") or [], f.get("ticks") or []
    t0 = f.get("t0") or f["started"]
    adv = f.get("advance") or {}
    # An advance's entry is asked for once HQPlayer takes it, after the tail
    fetch_by = adv.get("deadline") or t0 + FETCH_WINDOW_S
    pl = f.get("playlist") or {}
    mode = f.get("mode")
    ho = f.get("handover") or {}
    since = (ho.get("ts") or f["started"]) - 1.0
    hits = ([h for h in f["proxy"] if h["ts"] >= since]
            if mode in HTTP_MODES and f.get("proxy") is not None else None)
    playing = [t for t in ticks if t["state"] == "playing"]
    seeks = f.get("seeks") or ()
    began = (started(ticks, adv.get("serial"), f.get("meter"), f.get("take"), seeks)
             and (not pl.get("read") or (pl.get("at_slot_ours")
                                         and (not f.get("expected_uri") or pl.get("at_slot_expected"))))
             and (hits is None or any(h.get("bytes", 0) > 0 for h in hits)))
    # a start the meter saw and no status called playing, or none naming an
    # entry, has no stop of its own to judge
    named = [t for t in playing if t["track"] >= 1]
    last = named[-1] if named else None
    # whether its position moved: the statuses from the entry's first sound
    # after the take on (_heard), on the take (an advance's serial) — one of
    # the entry a jump left, read before it, moves nothing
    heard = _heard(f.get("meter"), f.get("take"))
    since = max(f["take"], min(r["start"] for r in heard)) - METER_SLACK_S if heard else None
    moved = _moved([t for t in _playing(ticks, adv.get("serial")) if since is None or t["ts"] >= since], seeks)
    stopped_after = (began and last is not None and ticks[-1]["state"] == "stopped"
                     and not _ran_out(last, f.get("meter"), f.get("take"), moved, f.get("take_at")))
    owner = f["end"] in ("owner", "superseded", "shutdown") or _dsp_changed(ticks)
    if began:
        load = _load(ticks)
        if load:
            return _v("too_slow", f, **load)
        # A stop the owner caused (or another intent) is not HQPlayer giving up.
        if not stopped_after or owner:
            return _v("played", f)

    # A command that never got an answer explains a play that did not start —
    # never one that did: a lost answer to a Stop before a good Play is noise.
    lost = next((s for s in steps if s["result"] in ("refused", "lost")), None)
    if f.get("error") or lost:
        return _v("unreachable", f, message=f.get("error") or lost["message"])

    # HQPlayer holds something not ours where it plays: another controller
    # (Roon) drives it, and our file is simply not asked for — read before
    # the proxy's silence could be taken for a network fault.
    if pl.get("read") and pl.get("at_slot") and not pl.get("at_slot_ours"):
        return _v("external", f)

    if hits is not None:
        bad = next((h for h in hits if (h.get("status") or 0) in PROXY_ERRORS), None)
        if bad:
            return _v("proxy_error", f, status=bad["status"])

    if hits is not None:
        add_failed = ho.get("ok") is False
        watched = f["closed"] >= fetch_by
        if not began and (add_failed or watched) and not any(h["ts"] <= fetch_by for h in hits):
            return _v("no_fetch", f)

    # After no_fetch: HQPlayer asks for a stream at its Play, so one it never
    # asked for in the whole window watched is no other app's Stop
    if _other_stopped(f, log, owner):
        return _v("other_stopped", f)

    if ho.get("ok") is False:
        if ho.get("result") in ("refused", "lost"):
            return _v("unreachable", f, message=ho.get("message") or "")
        return _v("rejected", f, quote=ho.get("message") or None)
    refusal = _final_refusal(steps)
    if refusal:
        return _v("rejected", f, quote=refusal["message"] or None, command=refusal["command"])
    if pl.get("read") and f.get("expected_uri") and pl.get("expected_present") is False:
        return _v("rejected", f, not_kept=True)
    # ...or holds entries not ours with nothing telling the attempt's own
    # stands where it plays. A file beside our entry — one added in HQPlayer's
    # own window — is no other controller driving it: a refusal of our own
    # next track there is HQPlayer's, said below
    if pl.get("foreign") and not pl.get("at_slot_ours"):
        return _v("external", f)
    # Paused at the end — in HQPlayer's own window, or a Next it took while
    # paused and stayed so: nothing it could not play
    if owner or (ticks and ticks[-1]["state"] == "paused"):
        return _v("interrupted", f)
    # Stopped at the end — or an advance closed on the refusal its log named,
    # which a filter HQPlayer builds first follows with a playing status at
    # 0 s that the close can meet before the stop
    if ticks and not began and (ticks[-1]["state"] == "stopped" or (adv and f["end"] == "refused")):
        refused = _rate_refused(f, log)
        if refused is not None:
            return _v("rate_refused", f, **refused)
    if ticks and (not playing or ticks[-1]["state"] == "stopped"):
        return _v("not_played", f, stopped_after=stopped_after)
    return _v("unknown", f)


# HQPlayer's lines for a refused rate combination (_CAUSES rate_filter finds
# them in the log): before the engine starts, the source's rate over the
# output rate; from a filter it built first (sinc-medium, 6.2.4), no rates
_REFUSAL = re.compile(r"Requested filter not possible with this rate combination(?: (?P<src>\d+)/(?P<out>\d+))?"
                      r"[^\n]*|(?P<built>clHQPlayerEngine::Execute\(\): lInRate > lOutRate)")
# The rate the engine takes in, as it starts: a PCM source's own, or the PCM
# rate HQPlayer converts a DSD track to ("Rate: 176400, block size: …")
_RATE_IN = re.compile(r"\bRate: (\d+), block size")


def _rate_taken(refusal: "re.Match", taken: Optional[int]) -> Optional[int]:
    """The rate the engine took in for a refusal: the one its line names
    before the engine starts, or — only from a filter it built, the engine
    having started — `taken`, its own "Rate:" line of that play."""
    if refusal.group("src"):
        return int(refusal.group("src"))
    return taken if refusal.group("built") else None


def _refusal_heard(advance: Optional[dict]) -> Optional[dict]:
    """The cause an advance closed on, as its log follower heard it since the
    stop: the refusal and the rate its engine took in (Attempt.heard)."""
    line = (advance or {}).get("line")
    if not line:
        return None
    cause = classify([line])
    return {**cause, "rate_in": advance.get("rate_in") or cause["rate_in"]}


def rate_facts(inputs: "rc.Inputs", source: Optional[int], queue: Optional[Mapping[int, int]],
               dsd: bool = False) -> dict:
    """The rate check's inputs as an attempt's facts keep them (JSON: the
    traces record them, a warrant's playback scope carries them whole), with
    the PCM rates of the queue from the attempt's slot to its end — tracks
    by rate, None when they were not read. `dsd`: the source is a DSD
    track's own rate."""
    f = inputs.nx
    return {"inputs": {"mode": inputs.mode, "rate": inputs.rate, "adaptive": inputs.adaptive,
                       "filter": {"name": f.name, "ratio": f.ratio, "up": f.up} if f else None,
                       "rates": list(inputs.rates), "modulator": inputs.modulator,
                       "refused": {str(r): fs for r, fs in inputs.refused.items()},
                       "engine": inputs.engine, "measured": inputs.measured},
            "source": source, "dsd": dsd,
            "queue": {str(r): n for r, n in queue.items()} if queue is not None else None}


def _rate_check(rate: Optional[dict], source: Optional[int],
                of_dsd: Optional[int] = None) -> Optional["rc.Check"]:
    """The rate check over an attempt's one source, by the filter HQPlayer
    ran it with (both slots, its own choice); None without its inputs. The
    rate its fix names is the queue's to say: one only when every PCM track
    from the attempt's slot to the queue's end is refused, all of one
    family (hqp_rate_check._fix_rate) — none when the facts hold no queue.
    `of_dsd`: a DSD track's own rate, `source` the PCM rate HQPlayer's log
    named it converted the track to — judged in PCM mode alone, where that
    was measured, and with no rate to pick."""
    d = (rate or {}).get("inputs")
    if not d or not source or (of_dsd and d["mode"] != "pcm"):
        return None
    f = d["filter"]
    filt = rc.Filter(f["name"], f["ratio"], f["up"]) if f else None
    inputs = rc.Inputs(d["mode"], d["rate"], d["adaptive"], filt, filt, tuple(d["rates"]), d["modulator"],
                       {int(r): fs for r, fs in d["refused"].items()}, d["engine"], d["measured"])
    fix = None
    if rate.get("queue") and not of_dsd:
        ahead = {int(r): n for r, n in rate["queue"].items()}
        ahead.setdefault(source, 1)
        fix = rc.check(inputs, rc.Sources(ahead, first=source)).fix_rate
    return rc.stopped(inputs, rc.Sources({source: 1}, first=source, of_dsd=of_dsd))._replace(fix_rate=fix)


def names_cause(rate: Optional[dict]) -> bool:
    """Whether the rate check names, without a hedge, why an attempt's track
    stopped at its start — the attempt then closes at once
    (Attempt.stopped_at_start). A hedged claim, the adaptive output rate not
    known, waits for the window: HQPlayer may yet pick a rate it reaches. So
    does an "up" filter not tried under the source's rate, which only may
    stop; so does a DSD track: the rate it reaches the filter at is
    HQPlayer's log's to name."""
    rate = rate or {}
    check = None if rate.get("dsd") else _rate_check(rate, rate.get("source"))
    return bool(check and not check.hedged and any(g.why != "may" for g in check.groups))


def _rate_refused(f: dict, log: Optional[dict]) -> Optional[dict]:
    """rate_refused's words for an attempt that never moved and stopped: the
    rate check's cause, the filter's or the modulator's, and HQPlayer's line
    when its log was read — or that line alone; None with neither. The
    source is the slot's rate as HQPlayer reported it, its file row gave
    it or a provider's stream's bytes declare it (_facts), else the rate the
    log names its engine took in (classify's
    `rate_in`); a DSD track's, that rate alone — the PCM rate HQPlayer
    converted it to, never its DSD rate: none named, and only the line
    speaks."""
    cause = (log or {}).get("cause") or {}
    line = {"rate_filter": _REFUSAL, "no_output_rate": _NO_RATE_LINE}.get(cause.get("code"))
    line = line.search(cause.get("line") or "") if line else None
    rate = f.get("rate") or {}
    of_dsd = rate.get("source") if rate.get("dsd") else None
    rate_in = cause.get("rate_in") if line else None
    source = rate_in if of_dsd else rate.get("source") or rate_in
    check = _rate_check(rate, source, of_dsd)
    if check is None:
        mode = rc.mode_kind(next((t["mode"] for t in reversed(f.get("ticks") or []) if t.get("mode")), None))
        check = rc.check(rc.Inputs(mode, 0, None, None, None), rc.Sources({}))
    said = line.group(0) if line else None
    words = rc.verdict(check, source, said, dsd=of_dsd)
    if words is None:
        return None
    return {**words, "cause": rc.verdict_cause(check, said)}


def dsp_line(f: dict) -> str:
    t = next((t for t in reversed(f.get("ticks") or []) if t.get("filter") or t.get("mode")), None)
    matrix = ((f.get("context") or {}).get("dsp") or {}).get("matrix_profile")
    parts = [t["mode"], t["filter"], t["shaper"], rate_name(t["rate"]) if t["rate"] else ""] if t else []
    if matrix:
        parts.append(f"matrix {matrix}")
    return " · ".join(p for p in parts if p)


def _v(code: str, f: dict, **detail) -> dict:
    ctx = f.get("context") or {}
    media = ctx.get("media_url") or "the media proxy"
    hqp = ctx.get("hqplayer") or "its address"
    dsp = dsp_line(f)
    mode = f.get("mode")
    quote = detail.get("quote")
    if code == "unreachable":
        title = "HQPlayer did not answer"
        sentence = f"Sautium could not reach HQPlayer's control port at {hqp} ({detail['message']})."
        nxt = ("Start HQPlayer, or check that it runs at that address. An HQPlayer "
               "Embedded in trial mode stops every 30 minutes and must be restarted.")
    elif code == "played":
        title, sentence, nxt = "Played", "HQPlayer played it.", ""
    elif code == "too_slow":
        title = "HQPlayer cannot keep up"
        how = (f"processing ran at {detail['speed']}× real time" if "speed" in detail
               else "its output buffer ran dry while the input kept up")
        sentence = f"It started, but {how} — the host is too slow for this DSP setting{f' ({dsp})' if dsp else ''}."
        nxt = ("Choose a lighter filter or modulator, or a lower output rate, on the "
               "HQPlayer screen.")
    elif code == "proxy_error":
        status = detail["status"]
        title = "Sautium's media server could not serve it"
        if status == 404:
            sentence = (f"HQPlayer asked for the file and the media server answered 404: the "
                        "file was not registered — this happens right after Sautium restarts, "
                        "before the queue is restored.")
            nxt = "Press play again."
        elif status == 500:
            sentence = ("HQPlayer asked for the file and the media server answered 500: the "
                        "file is missing on this machine, or its CUE cut failed.")
            nxt = "Check that the music folder is mounted and the file still exists, then rescan."
        elif status in (502, 504):
            sentence = (f"The stream's provider {'failed' if status == 502 else 'timed out'} "
                        f"(HTTP {status}) when HQPlayer asked for it.")
            nxt = "Try again later, or play another copy."
        else:
            sentence = (f"The media server answered {status}, which its file URLs never do — "
                        "a bug in Sautium.")
            nxt = "Report it (More → Support)."
    elif code == "no_fetch":
        title = "HQPlayer never asked for the file"
        sentence = (f"HQPlayer was handed the file's address on Sautium's media server and "
                    f"never asked for it — it cannot reach {media}.")
        port = media.rsplit(":", 1)[-1]
        nxt = (f"Check that HQPlayer's machine is on the same network as this one, that a "
               f"firewall on this computer lets TCP {port} in, and on a Docker node that "
               f"port {port} is forwarded to the container.")
    elif code == "rejected":
        title = "HQPlayer refused the file"
        if detail.get("not_kept"):
            sentence = ("HQPlayer accepted the file but did not keep it in its playlist — it "
                        "could not open it.")
        elif quote and "Empty transport" in quote:
            sentence = "HQPlayer's playlist was empty when Play arrived: the file was not taken."
        elif quote:
            sentence = f"HQPlayer refused it: “{quote}”."
        else:
            sentence = "HQPlayer refused it without saying why."
        if mode == "held":
            nxt = ("This copy lives in HQPlayer's own library and is no longer at that path — "
                   "rescan its library (HQPlayer screen → Library → Rescan).")
        elif mode == "path":
            nxt = "Check that the file exists and that HQPlayer can read that drive."
        else:
            nxt = "HQPlayer's log names the reason."
    elif code == "external":
        title = "Another controller is driving HQPlayer"
        sentence = ("HQPlayer's playlist holds entries Sautium did not put there — another app "
                    "(Roon?) or HQPlayer's own window is in control.")
        nxt = "Press Play here to take HQPlayer back — that stops the other app's playback."
    elif code == "not_played":
        title = "HQPlayer could not play it"
        got = "fetched the stream" if mode in HTTP_MODES else "opened the file"
        if detail.get("stopped_after"):
            sentence = f"HQPlayer {got} and started, then stopped on its own."
        else:
            sentence = (f"HQPlayer {got} but never started playing — a decoding problem, or "
                        "the output could not open at the required rate.")
        nxt = f"HQPlayer's log names the reason.{f' DSP: {dsp}.' if dsp else ''}"
    elif code == "other_stopped":
        # ROON-COEX §6.2 P6
        title = "Another app stopped HQPlayer"
        sentence = ("Another app that also controls HQPlayer stopped it just after Sautium took it "
                    "back — Roon sends its own Stop a few seconds after it pauses.")
        nxt = "Press Play to resume where it was."
    elif code == "rate_refused":
        # hqp_rate_check's words (_rate_refused), its cause kind beside them
        title, sentence, nxt = detail.pop("title"), detail.pop("sentence"), detail.pop("next")
    elif code == "interrupted":
        title = "Interrupted"
        sentence = "Another action took over before it could play."
        nxt = ""
    else:
        title = "No clear cause"
        sentence = "Nothing Sautium saw explains it."
        nxt = "HQPlayer's log may say more."
    out = {"code": code, "title": title, "sentence": sentence, "next": nxt}
    out.update({k: v for k, v in detail.items() if v is not None})
    if dsp and code in ("too_slow", "not_played", "rate_refused", "unknown"):
        out["dsp"] = dsp
    return out


# -- Redaction ------------------------------------------------------------------------

_TEXT_TOKEN = re.compile(r'(https?://[^\s/"]+/(?:stream/)?(?:file|preview)/)([A-Za-z0-9_-]{7,})')
# A path as HQPlayer prints one: a file:// URI, a UNC share, a drive path, or
# any absolute POSIX path two folders deep — running to a quote or the end of
# the line. Not inside a word or a URL (`…:8830/file/…`, `-1/0`).
_TEXT_PATH = re.compile(
    r'file://[^"\n]*'
    r'|\\\\[^\\\s"]+\\[^"\n]*'
    r'|(?<![\w/:.\\])(?:[A-Za-z]:[\\/]|/(?:[^/\s"]+/){2,})[^"\n]*')
_PATH_KEYS = frozenset({"uri", "expected_uri", "at_slot", "path", "where"})
_TEXT_KEYS = frozenset({"message", "quote", "sentence", "line", "note", "error"})
_TOKEN_KEYS = frozenset({"token"})        # the capability that serves a file


def redact_text(text: str) -> str:
    """Paths and media tokens inside free text — a log line, an error
    message — cut like redact_uri; a path runs to a quote or the line's end,
    as HQPlayer prints them."""
    text = _TEXT_TOKEN.sub(lambda m: m.group(1) + m.group(2)[:6] + "…", text)

    def cut(m) -> str:
        s = m.group(0)
        scheme, path = ("file://", s[7:]) if s.startswith("file://") else ("", s)
        # A folder's last two parts are an artist and an album: only a file
        # keeps them, and a folder (no dot in its last part) is only a path
        if "." not in re.split(r"[\\/]+", path.rstrip("\\/"))[-1]:
            return scheme + "[path]"
        return scheme + redact_path(path)
    return _TEXT_PATH.sub(cut, text)


def _redacted(obj, key: Optional[str] = None):
    if isinstance(obj, dict):
        return {k: _redacted(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        if key == "lines":
            return [redact_text(line) for line in obj]
        return [_redacted(v) for v in obj]
    if isinstance(obj, str):
        if key in _PATH_KEYS:
            return redact_uri(obj)
        if key in _TEXT_KEYS:
            return redact_text(obj)
        if key in _TOKEN_KEYS:
            return obj[:6] + "…"
    return obj


# -- HQPlayer's own log ----------------------------------------------------------------
# `<mark> YYYY/MM/DD HH:MM:SS <text>` on Desktop and Embedded alike, in
# HQPlayer's local time — which is not this node's (the Docker node runs UTC),
# so an attempt's lines are found by its URI, never by time.

_NOISE = re.compile(
    r"clUPnP::OnRequest\(\): clString::ToUInt\(\)"
    r"|NAA output (?:network Audio IPv6 support disabled|discovery from |discovered 0 Network Audio Adapters)"
    r"|Initializing processing for matrix pipeline|Matrix pipeline \d+:"
    r"|invalid album gain|clNetEngine::Disco\(\)"
    r"|Meter connection from |Metering (?:started|ended) from |Metering (?:enabled|disabled)"
    r"|^. \d{4}/\d\d/\d\d \d\d:\d\d:\d\d \t")

# Causes HQPlayer's log names — every pattern was seen in the maintainer's
# Desktop 5/6 and Embedded logs; anything else is shown raw.
_CAUSES = [
    ("file_not_found", re.compile(r"AddURI\(.*CreateFile\(.*cannot find the (?:path|file) specified"),
     "HQPlayer could not find the file at that path."),
    ("proxy_404", re.compile(r"AddURI\(.*GetHead\(\): 404|404 for range request"),
     "HQPlayer asked Sautium's media server for the file and got 404."),
    ("unsupported_stream", re.compile(r"AddURI\(\): unknown mime type"),
     "HQPlayer does not play this kind of stream."),
    ("fetch_failed", re.compile(r"GetHead\(\).*socket error"),
     "HQPlayer could not connect to Sautium's media server."),
    ("empty_transport", re.compile(r"Empty transport"),
     "HQPlayer's playlist was empty when Play arrived."),
    ("device_busy", re.compile(r"snd_pcm_open\(\): Device or resource busy"),
     "The audio device is busy — another program holds it."),
    ("device_missing", re.compile(r"snd_pcm_open\(\): No such device|ASIOInit\(\).*No device is connected"),
     "The audio device was not found — is the DAC on and connected?"),
    ("naa_lost", re.compile(r"NAA output .*not connected to adapter|NAA output network timeout"
                            r"|Audio Adapter keepalive", re.I),
     "HQPlayer lost its Network Audio Adapter."),
    # The filter or the modulator: the line names neither (rate_refused tells them apart)
    ("rate_filter", _REFUSAL, rc.LOG_CAUSE),
    # Desktop 6.1.1: a source rate the output family holds no rate for (ROON-COEX, day 1's A8)
    ("no_output_rate", re.compile(r"No suitable output rate for \d+"),
     "HQPlayer's output family has no rate for the source's rate."),
    ("format_rejected", re.compile(r"StartAudioClient\(\): no formats available"),
     "The output device accepts none of the formats HQPlayer offered."),
    ("decode_failed", re.compile(r"FLAC__STREAM_DECODER_SEEK_ERROR"),
     "HQPlayer could not decode the stream."),
    ("open_failed", re.compile(r"SetTransport\(\): failed"),
     "HQPlayer could not open the file."),
]


# HQPlayer's line at every add to its playlist, whoever made it (Desktop 6:
# "Playlist add URI: <the URI>", recorded 2026-11-02 and 11-10) — a track it
# refuses is refused at its Play, after that line
ADD_LINE = "Playlist add URI"


def _noise(line: str) -> bool:
    return bool(_NOISE.search(line))


def classify(lines: list, uri: Optional[str] = None) -> Optional[dict]:
    """The cause the log names for this attempt: the first one from the last
    line that mentions its file onward (HQPlayer logs the URI it was handed,
    and why it refused it, on the add); when no line names the file, the
    NEWEST cause — the log is read right after the attempt, and an older one
    belongs to some earlier play. A refused rate is a play's, never an add's:
    a queue handed over at once logged every add before any play, so from
    the add on it is the newest one. It carries the rate the engine took in
    (`rate_in`, _rate_taken): its line's, or — from a filter HQPlayer built —
    the engine's own "Rate:" line of that play, after any refusal before it
    — the PCM rate HQPlayer converted a DSD track to."""
    needles = _needles(uri)
    start = next((i for i in range(len(lines) - 1, -1, -1)
                  if any(n in lines[i] for n in needles)), None) if needles else None
    at = range(start, len(lines)) if start is not None else range(len(lines) - 1, -1, -1)
    for i in at:
        for code, rx, sentence in _CAUSES:
            m = rx.search(lines[i])
            if not m:
                continue
            if code == "rate_filter" and start is not None:
                i, m = next((j, r) for j in range(len(lines) - 1, i - 1, -1)
                            for r in (_REFUSAL.search(lines[j]),) if r)
            cause = {"code": code, "sentence": sentence, "line": lines[i]}
            if code == "rate_filter":
                play = next((j + 1 for j in range(i - 1, (start or 0) - 1, -1) if _REFUSAL.search(lines[j])),
                            start or 0)
                taken = next((int(r.group(1)) for r in map(_RATE_IN.search, reversed(lines[play:i])) if r), None)
                cause["rate_in"] = _rate_taken(m, taken)
            return cause
    return None


def _needles(uri: Optional[str]) -> list:
    if not uri:
        return []
    if uri.startswith("file://"):
        path = uri_to_file_path(uri)
        return [path, path.replace("/", "\\")]
    m = re.search(r"/(?:file|preview)/([^?/#]+)", uri)
    return [m.group(1)] if m else [uri]


def local_log_dir() -> Optional[Path]:
    from config import settings
    if settings.hqplayer_data_dir:
        return Path(settings.hqplayer_data_dir)
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "HQPlayer"
    if sys.platform == "darwin":
        return Path.home() / ".hqplayer"
    return None


def log_source(link, info: dict) -> dict:
    """Where the log of the HQPlayer `link` drives can be read from: a file on
    this machine (as the link decided, HqpLink.here; none chosen counts as
    here), the web interface of an Embedded box, or nowhere from here."""
    import hqp_library
    if link is None or link.here:
        d = local_log_dir()
        return {"kind": "local", "where": str(d) if d else None}
    if hqp_library.is_embedded((info or {}).get("product")):
        return {"kind": "web", "where": f"http://{link.host}:8088/log"}
    return {"kind": "none", "where": None}


def read_log(source: dict, info: dict, uri: Optional[str] = None) -> dict:
    """The last LOG_LINES meaningful lines of HQPlayer's log, read now, and the
    cause they name. Opens only HQPlayer's settings.xml and its log file."""
    out = {"source": source["kind"], "where": source.get("where"), "read_at": _iso(time.time()),
           "lines": [], "cause": None, "note": None}
    if source["kind"] == "none":
        import hqp_library
        major = hqp_library.version_major((info or {}).get("version"))
        name = f"HQPlayer{major}Desktop.log" if major else "HQPlayer<version>Desktop.log"
        out["note"] = (f"HQPlayer runs on another computer; its log is there — on Windows "
                       f"%LOCALAPPDATA%\\HQPlayer\\{name}, on Linux and macOS ~/.hqplayer/{name}, "
                       "written while logging is on in HQPlayer's settings.")
        return out
    try:
        if source["kind"] == "local":
            out["lines"], out["note"], where = _read_local(info)
            out["where"] = where or out["where"]
        else:
            out["lines"] = _read_web(source["where"])
    except Exception as e:      # a file or a box outside this process: say what failed
        logger.warning("HQPlayer log not readable (%s): %s", source["kind"], e)
        out["note"] = f"HQPlayer's log could not be read: {e}"
    out["cause"] = classify(out["lines"], uri)
    return out


_MOUNT_HINT = ("On a Docker node, set HQPLAYER_DATA_DIR in .env to HQPlayer's folder on the "
               "host (on Windows %LOCALAPPDATA%\\HQPlayer, on Linux and macOS ~/.hqplayer) and "
               "recreate the container.")


def _local_log(info: dict) -> tuple:
    """This machine's HQPlayer log: (path, note, where) — no path, and the
    note saying why, when there is none to read."""
    d = local_log_dir()
    if d is None:
        return None, f"No HQPlayer folder is known on this machine. {_MOUNT_HINT}", None
    import hqp_library
    major = hqp_library.version_major((info or {}).get("version"))
    path = d / f"HQPlayer{major}Desktop.log" if major else None
    if path is None or not path.is_file():
        logs = sorted(d.glob("HQPlayer*Desktop.log"), key=lambda p: p.stat().st_mtime,
                      reverse=True)
        path = logs[0] if logs else None
    settings_xml = d / "settings.xml"
    if settings_xml.is_file():
        node = ET.parse(settings_xml).getroot().find(".//log")
        if node is not None and node.get("enabled") == "0":
            return None, "HQPlayer's log is off — turn logging on in HQPlayer's settings.", str(d)
    elif path is None:
        return None, f"Nothing of HQPlayer's in {d}. {_MOUNT_HINT}", str(d)
    if path is None:
        return None, f"No HQPlayer log in {d}.", str(d)
    return path, None, str(path)


def _read_local(info: dict) -> tuple:
    path, note, where = _local_log(info)
    return (_tail(path) if path is not None else []), note, where


def _tail(path: Path, want: int = LOG_LINES, cap: int = 4 * 1024 * 1024) -> list:
    """The last `want` meaningful lines, read backwards in blocks — HQPlayer's
    log only grows (hundreds of MB on a busy Desktop)."""
    kept: list = []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = pos = f.tell()
        rest = b""
        while pos > 0 and end - pos < cap and len(kept) < want:
            step = min(65536, pos)
            pos -= step
            f.seek(pos)
            lines = (f.read(step) + rest).split(b"\n")
            rest = lines[0] if pos > 0 else b""
            for raw in reversed(lines[1:] if pos > 0 else lines):
                line = raw.decode("utf-8", "replace").rstrip("\r")
                if line and not _noise(line):
                    kept.append(line)
                    if len(kept) >= want:
                        break
    return list(reversed(kept))


def _read_web(url: str, cap: int = 2 * 1024 * 1024) -> list:
    """The Embedded web interface's plain-text log page — verified 2026-10-02
    against HQPlayer OS (Embedded 6.1.0, engine 6.2.3): no login, the whole
    log since hqplayerd started."""
    import requests
    chunks: deque = deque()
    size = 0
    with requests.Session() as session:
        session.trust_env = False           # a LAN address: past any proxy (desktop/proxies.py)
        r = session.get(url, timeout=5, stream=True)
        r.raise_for_status()
        for chunk in r.iter_content(65536):
            chunks.append(chunk)
            size += len(chunk)
            while size > cap and len(chunks) > 1:
                size -= len(chunks.popleft())
    lines = b"".join(chunks).decode("utf-8", "replace").splitlines()
    return [line for line in lines if line and not _noise(line)][-LOG_LINES:]


# What names a track in a trace — kept on the node, as its file's name is
# (diag_protocol.scrub_personal cuts that to its extension as it leaves).
_TRACK_NAMES = ("title", "artist", "album")


def _by_id(attempt: dict) -> dict:
    """A trace as it leaves: its track named by its ids, format and length."""
    facts = attempt.get("facts") or {}
    for key in ("item", "handover"):
        if facts.get(key):
            facts[key] = {k: v for k, v in facts[key].items() if k not in _TRACK_NAMES}
    return attempt


def bundle_view(source: dict, info: dict) -> dict:
    """Everything the `playback` warrant scope carries: every trace — its
    track named by its ids, format and length, never by its title, artist or
    album, even when the person sends it —, the client's failed commands and
    a fresh tail of HQPlayer's log, every path cut to its last two
    components. The moments in a trace (its facts' `started`, `t0`,
    `closed`, a step's time) and a failed command's `ts`/`sent` are this
    process's monotonic clock, to be compared with each other; the
    attempt's own `started` and a failed command's `at` are times of day."""
    from hqplayer_client import HQPlayerClient
    return _redacted({
        "attempts": [_by_id(public(a, redact=False)) for a in attempts()],
        "failing": failing_run(),
        "client_errors": HQPlayerClient.last_errors(),
        "log": read_log(source, info),
    })
