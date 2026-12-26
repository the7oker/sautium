"""
The HQPlayer link (2026-10-12): everything this node says to one
HQPlayer goes through its link — one per hqp_library.address_key, so this
machine's aliases are one link.

A link owns:
  * one connection to its own address (an HQPlayerClient whose requests all
    pass `request`, its gate), taken by each request for itself, from its
    send to its answer, in the order they came: a question goes between the
    requests of a command sequence. So at most one request from this node is
    outstanding at an HQPlayer — a command, the status poller, the HQPlayer
    screen, the play gate, the library, the assistants; an add whose answer it
    owes (below) aside, on a connection of its own, and the watch of
    HQPlayer's pushed Status (_Watch), which asks nothing — and nothing reaches
    it while it builds but the request whose answer is held. HQPlayer's one
    control thread answers in order anyway: two connections only sent
    requests into each other's silences. After a command whose silence may
    follow it (HANDOVER_COMMANDS: what sets off a build, a Stop's teardown)
    the connection passes to the sequence's next request, or to a Status the
    link holds itself: that silence never falls on a question with a short
    wait. A request left unanswered ends its sequence or question block: the
    rest of it is refused (NotAnswering), never sent into the same silence;
  * the command lock: one command sequence at a time, in the order they
    came; a person's command is refused at once while HQPlayer builds
    (Building, 409) or answers nothing past a short silence's wait
    (NotAnswering), never parked behind it; background work waits a build
    out (through);
  * its build watch (BuildWatch): HQPlayer answers nothing while it builds a
    setting, and the late answer of the command that set the build off is
    the build's end;
  * the intent clock: what a person or this node asked of it, in order. The
    order of intents is the order of the asks — each is numbered as it is
    asked — and an intent supersedes only from the moment its command
    sequence holds the command lock: one the lock refuses as busy takes a
    number it never publishes and supersedes nothing, while one refused at
    its first request, the lock its own (a build or a silence the link's
    held Status met), keeps its number — an older word never beats the
    person's newer one. A new queue and a rebuild supersede from their ask
    (a play press's hand-over is cut short at its next add) and withdraw
    that if their sequence never holds the lock — refused by it, or the
    hand-over that owns the number ended first. A sequence that decides
    under the lock whether it goes at all (a tap) holds only once it says so
    (hold_as): one it refuses supersedes nothing. An item — a start left for
    later, a resume, the rest of a DSP change, a Stop an output switch owed
    — is never sent once a newer intent of a kind that supersedes it holds
    (SUPERSEDED_BY), checked right before the bytes go;
  * the Stop a person's switch away owes it (the late Stop): sent at once,
    or once HQPlayer answers through a build or a silence;
  * the add HQPlayer owes it (_Owed): a PlaylistAdd whose answer did not
    come within its wait while HQPlayer answered the rest — it opens what it
    was given first, on that connection alone — is owed, not lost. Its
    answer is read on its own connection, with no limit of this node's, and
    nothing changes HQPlayer's playlist until it comes (Owed).

Life cycle: link_for creates a link on first use; the same HQPlayer keeps its
link; choosing another HQPlayer (choose) retires the old one — what its
detaching backend still sends and its late Stop go, then it closes, and
everything else it held gives up with why; the node stop closes every link
(close_all): every wait on HQPlayer — a read, a connect — is woken through its
client's wake channel and closes its own socket (a socket closed by a thread
that does not read it races the one that does: hqplayer_client.Waker), an
idle one is closed, and every waiter released.
"""

import datetime
import logging
import selectors
import socket
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, NamedTuple, Optional

from hqplayer_client import (ANSWER_LIMIT, HQPlayerClient, Interrupted, PlaybackState, Waker,
                             connect_address, open_connection, read_xml, redact_uri, wait_on)
logger = logging.getLogger(__name__)

# How long the playback waits out a build HQPlayer answers nothing through
# before it says HQPlayer is not answering: a person's own filter or rate,
# which between rate families can take minutes (358 s on the lab's 6.3.3)
# and longer. The benchmark's bound is its own (hqp_benchmark.BUILD_LIMIT_S:
# a minute, a test that marks what does not start in it).
BUILD_LIMIT_S = 600.0

# An answer later than this is HQPlayer building a setting. A PCM filter
# changed mid-play swaps without a silence, and a PCM start holds its answer
# for under half a second; an SDM start builds for a second and a half, a
# heavy SDM filter changed mid-play for ten (Desktop 6.2.4 on a laptop,
# 2026-10-11). A hot swap stays below it.
BUILDING_AFTER_S = 1.0
# A Stop is answered once the output is torn down: a second or two in PCM,
# about four with a matrix EQ on, up to about six in SDM at the highest rate
# with the longest filters. A short silence, never a build: more than twice
# the longest one measured, with room for outputs not measured (HQPlayer
# Embedded's ALSA). Past it, HQPlayer is not answering.
STOP_ANSWER_S = 15.0
# A command's answer otherwise, and a question's.
COMMAND_WAIT_S = 5.0
QUESTION_WAIT_S = 4.0
# The play gate's GetInfo: a live HQPlayer answers it at once.
PROBE_WAIT_S = 2.0
# What a silence may follow: the connection passes from one of them to the
# sequence's next request, or to a Status the link holds itself — never to
# a question with a short wait.
HANDOVER_COMMANDS = frozenset({"SetMode", "SetRate", "SetFilter", "SetShaping", "MatrixSetProfile",
                               "SetConvolution", "Play", "SelectTrack", "Next", "Previous",
                               "Stop", "PlaylistClear"})
# Of them, the silences that are no build: the output torn down, the playlist
# dropped around the entry read — waited out up to STOP_ANSWER_S.
SHORT_SILENCE_COMMANDS = frozenset({"Stop", "PlaylistClear"})
# What may set off a build, or meet the silence of one set off a moment
# before (a Seek right after the SelectTrack that starts a stopped HQPlayer):
# a late answer to one of them is a build.
BUILD_COMMANDS = (HANDOVER_COMMANDS - SHORT_SILENCE_COMMANDS) | {"Seek"}
# What HQPlayer may still carry out after its wait ran out while it answers
# the rest: a PlaylistAdd waits for HQPlayer to open the file or the stream it
# names, on its own connection — a stream fetched first, a drive spinning up
# (live, 45 s). Its answer is owed (_Owed).
OWED_COMMANDS = frozenset({"PlaylistAdd"})
# What changes HQPlayer's playlist: none goes while an add is owed — the add
# lands behind what HQPlayer holds when it is carried out
PLAYLIST_EDITS = frozenset({"PlaylistAdd", "PlaylistClear", "PlaylistRemove"})
# How many playlists the node's unanswered edits may leave possible (each may
# have been carried out or not) before what it left is not known
MAX_LISTINGS = 4
# A failed connect fails the next ones at its address fast for this long: a
# stalled control port would otherwise make every reconnect wait out the
# connect timeout. Another address is dialled at once.
CIRCUIT_COOLDOWN_S = 6.0
# An HQPlayer that cannot be reached is said once as it begins and once as it
# ends; while it lasts, said again after UNREACHABLE_SAID_AGAIN_S, doubling up
# to UNREACHABLE_SAID_AT_MOST_S — the poller tries it at every poll, and a line
# per try (5,760 a day) buried a night's stop. How a closed port fails depends
# on the host: on one Windows host it was refused at once from a Docker node
# and waited out the connect timeout from WSL, so the OS's own reason goes in
# the line.
UNREACHABLE_SAID_AGAIN_S = 60.0
UNREACHABLE_SAID_AT_MOST_S = 3600.0
# The watch of HQPlayer here while the node plays elsewhere (_Watch): HQPlayer
# pushes its Status about every half second while it plays (Desktop 6, the
# lab's play check, 2026-10-21) — a push stream silent this long while it
# said playing is HQPlayer not answering. A watch that lost HQPlayer dials
# again at an event, or after a pause growing from the first to the last.
PUSH_SILENCE_S = STOP_ANSWER_S
WATCH_PAUSE_FIRST_S = 15.0
WATCH_PAUSE_MOST_S = 300.0

UNFINISHED = "HQPlayer did not finish building the filter — restart HQPlayer"
BUILDING = "HQPlayer is building the filter — it takes commands again once it is done"
LOST = "HQPlayer went away during the build"
NOT_ANSWERING = "HQPlayer is not answering"
_ENDS = {"timeout": UNFINISHED, "lost": LOST}
# What a switch away tells the person when its Stop stays owed
STOP_OWED_BUILDING = ("HQPlayer is building the filter; if it still plays our track once the "
                      "build is done, Sautium stops it then")
STOP_OWED_SILENT = ("HQPlayer is not answering; if it still plays our track, Sautium stops it "
                    "as soon as it answers")


def _command_waits() -> Dict[str, float]:
    """How long a link's client waits for each answer, read when the link is
    made: a short silence's, and the build limit for what may set off a
    build — HQPlayer carries out a command given up on all the same, after
    the build, out of order."""
    return {**{c: STOP_ANSWER_S for c in SHORT_SILENCE_COMMANDS},
            **{c: BUILD_LIMIT_S for c in BUILD_COMMANDS}}


class Building(ConnectionError):
    """Refused while HQPlayer builds a setting (409): it answers nothing
    until the build is done, and a command sent into the silence would be
    carried out after it, out of order. Past the build limit the build is
    `unfinished`, and the person is told to restart HQPlayer. While the
    Status a switch away holds goes unanswered (the late Stop's quiet watch)
    it is no build of ours: the words are NOT_ANSWERING."""

    def __init__(self, link: "HqpLink", state: dict):
        super().__init__(NOT_ANSWERING if state.get("not_answering")
                         else UNFINISHED if state.get("unfinished") else BUILDING)
        self.link = link
        self.state = state


class GaveUp(ConnectionError):
    """Background work that waited for a build and does not go on: HQPlayer
    did not finish the build or went away during it (`failed`), or the work
    was no longer wanted — its link was let go (another HQPlayer, the node
    stopping), the queue moved on, the output changed."""

    def __init__(self, why: str, *, failed: bool):
        super().__init__(why)
        self.failed = failed


class Dropped(ConnectionError):
    """A request that does not go: a newer intent superseded the item it
    serves (SUPERSEDED_BY), or its link was let go or lent."""


class NotAnswering(ConnectionError):
    """HQPlayer takes the connection and answers nothing, with no build of
    this node's to explain it: busy, not offline (409)."""

    def __init__(self) -> None:
        super().__init__(NOT_ANSWERING)


class NotChosen(ConnectionError):
    """No HQPlayer is chosen, or the address is not one this node was ever
    pointed at: nothing is asked and nothing is dialled."""


NOT_CHOSEN = "No HQPlayer is chosen. Choose one in More › Audio output."


class Owed(NotAnswering):
    """Refused while HQPlayer owes the answer to an add (409): it is still
    opening what it was given, and what changes its playlist now would land
    around that add once it is carried out. Nothing is added again, added
    behind it or cleared until HQPlayer answers it or its connection ends."""

    def __init__(self, owed: "_Owed") -> None:
        ConnectionError.__init__(self, f"HQPlayer is still opening a track it was given at "
                                       f"{_moment(owed.since.at)} — its playlist changes once it "
                                       "answers")
        self.owed = owed


# Which newer intents supersede an item of each kind.
# The kinds: transport — play, pause, stop, next, previous, jump, seek; queue
# — a new queue (a replace; a radio is none: it keeps the track a start goes
# to, CanonicalQueue.replaced_since); rebuild — HQPlayer's playlist taken
# afresh (a reorder, a re-bind); start — a start-like item made (a start or a
# resume); dsp — a DSP change; switch — the output switched away from this
# link; attach — this link attached again. A play press's own rebuild
# ("press") goes whatever the person says meanwhile — their words decide
# only which start follows it — and only a new queue or a switch away drops
# it (a press no start of which is live by then, holding no Pause or Stop,
# rebuilds nothing: HqpBackend._press_once).
SUPERSEDED_BY = {
    "start": frozenset({"transport", "queue", "rebuild", "start", "switch"}),
    "resume": frozenset({"transport", "queue", "rebuild", "start", "dsp", "switch"}),
    "press": frozenset({"queue", "switch"}),
    "late_stop": frozenset({"attach"}),
    "dsp_knob": frozenset({"dsp", "switch"}),
}
_WHY = {"transport": "a newer request came first", "queue": "another queue plays",
        "rebuild": "the queue was taken afresh", "start": "a newer start came first",
        "dsp": "a newer DSP change came first", "switch": "the output was switched away",
        "attach": "HQPlayer is the output again"}


@dataclass
class Item:
    """What a command sequence serves: its kind, the number of the intent it
    came from, and — for a resume — the queue generation it was made for."""
    kind: str
    n: int
    queue: Any = None
    generation: Optional[int] = None


class BuildWatch:
    """A link's build watch. HQPlayer answers nothing on its control port
    while it builds a setting — a filter, a modulator, a rate, every start —
    and carries out what was sent meanwhile once it is done. The link's
    client meets a build as a late answer (BUILDING_AFTER_S) to one of
    BUILD_COMMANDS or to the <Status/> held after a Set* (change_dsp), and
    waits it out up to BUILD_LIMIT_S; the build ends where that answer comes.
    A new connection says nothing — HQPlayer accepts and starts them all
    through a build — and the meter's first frame comes after the answer.
    While it lasts, `state` says since when — by the monotonic clock: how
    long it lasts is read off it, and the pages take it for the build's
    name — and after which command: the link refuses commands and questions
    (Building), background work waits for its end (through), and the player
    status carries it. Past BUILD_LIMIT_S it is `unfinished` until HQPlayer
    answers a request again. A held answer
    whose connection breaks (EOF, a reset, keepalive or TCP_USER_TIMEOUT)
    ends no build: HQPlayer went away or restarted, and the poller asks
    again and reads its return as any other. It watches the Status the late
    Stop holds the same way, quietly: a silence there is no build of ours —
    said as not answering, never building — and past the build limit
    HQPlayer is not answering. An Embedded box answers all
    through its builds, saying it plays with nothing out yet
    (hqp_benchmark._building): the poller reports that as a build too, with
    nothing to refuse."""

    after = BUILDING_AFTER_S
    commands = BUILD_COMMANDS

    def __init__(self, link: "HqpLink") -> None:
        self._link = link
        self._lock = threading.Lock()
        # Every change wakes the background work waiting a build out (wait_out)
        self._changed = threading.Condition(self._lock)
        self.state: Optional[dict] = None
        # The latest DSP change that went through a build — its outcome on the
        # player status, for a refusal its caller was not there to hear: an
        # id no restart repeats, and the attachment it was made in
        self.last_change: Optional[dict] = None
        # The builds begun so far, when the latest began, and how the latest
        # to end ended: (its number, how)
        self._builds = 0
        self._began = 0.0
        self._ended: tuple = (0, None, False)
        # What waits to hear a build begin (waking)
        self._wake_on_build: set = set()

    def begin(self, command: str, attributes: Dict[str, str]) -> Callable[[str], None]:
        """A command's answer is late: HQPlayer builds. Told by the client on
        the thread that waits for the answer, holding the connection."""
        # The Status a switch away holds (the late Stop): a silence no build
        # of ours explains — HQPlayer not answering, never "building"
        quiet = getattr(self._link._local, "late", False)
        with self._lock:
            self._builds += 1
            n, self._began = self._builds, time.monotonic()
            self.state = {"since": self._began, "command": command, "silent": True}
            if quiet:
                self.state["not_answering"] = True
            wake = list(self._wake_on_build)
            self._changed.notify_all()
        if quiet:
            logger.info("HQPlayer is not answering the Status a switch away holds — commands "
                        "wait for its answer")
        else:
            logger.info("HQPlayer is building (after %s) — commands wait for it", command)
        for event in wake:
            event.set()
        self._link._build_began()
        return lambda how: self._end(n, how)

    def _end(self, n: int, how: str) -> None:
        with self._lock:
            if self.state is None or self._link.state == "closed":
                return
            since = self.state["since"]
            quiet = bool(self.state.get("not_answering"))
            self.state = ({**self.state, "unfinished": True}
                          if how == "timeout" and not quiet else None)
            self._ended = (n, how, quiet)
            self._changed.notify_all()
        if quiet:
            if how == "timeout":
                self._link._not_answering("the Status a switch away held", BUILD_LIMIT_S)
            self._link._build_ended(how)
            return
        if how == "answered":
            logger.info("HQPlayer answered again after building %.1f s", time.monotonic() - since)
        elif how == "timeout":
            logger.warning("HQPlayer did not finish building the filter")
        else:
            logger.warning("HQPlayer's connection broke during the build — it went away "
                           "or restarted, and is asked again")
        self._link._build_ended(how)

    def last_end(self) -> Optional[str]:
        """How the latest build to end ended: 'answered', 'timeout', 'lost';
        None before any."""
        return self._ended[1]

    def answering(self, building: bool) -> None:
        """The poller's reading of an Embedded box: building while it says it
        plays with nothing out yet, over as soon as it does not."""
        with self._lock:
            if building and self.state is None:
                self.state = {"since": time.monotonic(), "command": None, "silent": False}
            elif not building and self.state is not None and not self.state["silent"]:
                self.state = None

    def answered(self) -> None:
        """HQPlayer answered a request on the link — anyone's: a build it did
        not finish is over."""
        with self._lock:
            if self.state is not None and self.state.get("unfinished"):
                self.state = None

    @property
    def count(self) -> int:
        """The builds begun so far: one begun during a request means its
        silence was a build's, watched — never a silence of its own."""
        return self._builds

    def silent(self) -> Optional[dict]:
        """The build HQPlayer is silent in — one it did not finish included
        — if one is on; not an Embedded box's answering build."""
        state = self.state
        return state if state is not None and state["silent"] else None

    def building(self) -> Optional[dict]:
        """The silent build in progress, not one past the limit."""
        state = self.silent()
        return state if state is not None and not state.get("unfinished") else None

    def refuse(self) -> None:
        state = self.silent()
        if state is not None:
            raise Building(self._link, state)

    def wake_waiters(self) -> None:
        """What background work waits on beside the build changed — the
        output was detached, the link let go: each wait looks again."""
        with self._lock:
            self._changed.notify_all()

    def wait_out(self, until: Callable[[], bool] = lambda: False) -> Optional[GaveUp]:
        """Where background work refused by a build (Building) waits for its
        end: the watch's event, never a poll, bounded by the build's own
        limit. None once the wait is over — HQPlayer answered again, or
        `until` says the work need not wait (it goes elsewhere now, or was
        called off) — else why the work gives up: HQPlayer did not finish
        building or went away during the build (failed), or the link was let
        go. `until` is asked under the watch's lock: cheap and lock-free."""
        with self._lock:
            n = self._builds
            deadline = self._began + BUILD_LIMIT_S + self.after
            while self._ended[0] < n and not until() and self._link._waitable():
                left = deadline - time.monotonic()
                if left <= 0:
                    return GaveUp(UNFINISHED, failed=True)
                self._changed.wait(left)
            if not self._link._waitable():
                return GaveUp(self._link.why or "HQPlayer was let go", failed=False)
            if self._ended[0] < n:
                return None
            _, how, quiet = self._ended
            why = NOT_ANSWERING if quiet and how == "timeout" else _ENDS.get(how)
            return GaveUp(why, failed=True) if why else None

    @contextmanager
    def waking(self, event: threading.Event):
        """`event` is set when a build begins while the block runs — the DSP
        change answering its caller at once."""
        with self._lock:
            self._wake_on_build.add(event)
        try:
            yield
        finally:
            with self._lock:
                self._wake_on_build.discard(event)

    def report(self, applied: dict, failed: dict, attachment: Optional[int]) -> None:
        """A DSP change that went through a build: its outcome rides the
        player status (`dsp_change`) of the attachment it was made in."""
        with self._lock:
            self.last_change = {"id": uuid.uuid4().hex, "attachment": attachment,
                                "applied": applied, "failed": failed}
        self._link._poke()


class _CommandLock:
    """A link's command lock: one command sequence at a time, in the order
    they came — and none while HQPlayer builds, or answers nothing past a
    short silence. A caller
    is refused at once (Building, NotAnswering), never parked for minutes
    behind the command that met it; one already parked is woken and refused
    when it begins. A command behind a short silence (a Stop's teardown)
    waits for it. A detach goes on without the lock while a build, a
    teardown or the Stop a switch away owes holds it (detaching)."""

    def __init__(self, link: "HqpLink") -> None:
        self._link = link
        self._cond = threading.Condition()
        self._held = False
        self.owner: Optional[int] = None
        # Held by the Stop a switch away owes (_LateStop): the link's own
        # work, which outlives the backend — a detach never waits for it
        self._late = False
        # Who waits for it, in the order they came: a volume change pressed
        # while a new queue is handed over goes once the hand-over is done,
        # before anything asked after it
        self._waiting: deque = deque()

    def __enter__(self) -> "_CommandLock":
        me = threading.get_ident()
        with self._cond:
            self._waiting.append(me)
            try:
                while True:
                    self._link._check_state()
                    self._link.refuse()
                    if not self._held and self._waiting[0] == me:
                        self._held = True
                        self.owner = me
                        self._late = getattr(self._link._local, "late", False)
                        return self
                    self._cond.wait()
            finally:
                self._waiting.remove(me)
                self._cond.notify_all()         # the next in line looks again

    def __exit__(self, *exc) -> bool:
        with self._cond:
            self._held = False
            self.owner = None
            self._late = False
            self._cond.notify_all()
        return False

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    @contextmanager
    def detaching(self):
        """For a backend's detach — an output switch, the benchmark's hold,
        the app stopping: the lock once the command on its way is answered,
        never a build's wait, nor a teardown's (a Stop or a PlaylistClear of
        ours HQPlayer answers once its output is down — sent, or waiting its
        turn on the connection), nor the Stop a switch away owes. With a
        build on, or one that begins while this waits, such a teardown, or
        that Stop holding the lock — its Status and its answer — the detach
        goes on without the lock: the build stays watched, the Stop is the
        link's own work, and what the sequence waiting it out serves is
        superseded by a person's switch, or refused once the link is lent or
        closed."""
        with self._cond:
            while (self._held and not self._late and self._link.teardown is None
                   and self._link.teardown_due is None
                   and self._link.build.silent() is None
                   and self._link.state != "closed"):
                self._cond.wait()
            took = not self._held
            if took:
                self._held = True
                self.owner = threading.get_ident()
        try:
            yield
        finally:
            if took:
                self.__exit__()


class _LateStop:
    """The Stop an output switch owes HQPlayer — the one a switch away
    sends, on its own thread; the switch waits for its first outcome (the
    Stop sent, or not needed) at most BUILDING_AFTER_S, never more. HQPlayer
    — undriven beside the new output — stops if it plays or pauses an entry
    of what it was given before the switch (`ours`), once it answers: at
    once, after a build it is in, or after a silence no build explains — its
    Status held up to the build limit, as a build's answer is, and nothing
    else of this node sent meanwhile. No answer by then: no Stop. It
    outlives the backend that owed it and a retiring link; a newer attach
    of the link supersedes it, a closed link drops it — a stopping node
    leaves HQPlayer as it is — and a connection that broke drops it, with no
    reconnect for it."""

    def __init__(self, link: "HqpLink", item: Item, ours: Callable[[Any], bool]):
        self.link = link
        self.item = item
        self.ours = ours
        self.decided = threading.Event()

    def _send(self) -> bool:
        with self.link.command(item=self.item):
            return self.link._stop_if_ours(self.ours, self.decided)

    def run(self) -> None:
        link = self.link
        link._local.late = True
        try:
            if background("HQPlayer not stopped after the output switch", self._send,
                          needed=lambda: link.superseded(self.item),
                          until=lambda: link.superseded(self.item) is not None):
                logger.info("HQPlayer stopped — the output had been switched away")
        finally:
            self.decided.set()
            link._local.late = False
            with link._state_lock:
                if link._late_stop is self:
                    link._late_stop = None
            link._close_if_retired()
            link._let_go_if_undriven()


def _listings_after(listings: list, edit: str, attributes: Dict[str, str]) -> list:
    """What an edit HQPlayer carries out makes of each of `listings`
    (HqpLink.listings)."""
    if edit == "PlaylistClear":
        return []               # it spares the entry HQPlayer plays: which, is not known here
    if edit == "PlaylistRemove":
        at = int(attributes["index"])
        return [held[:at - 1] + held[at:] for held in listings]
    if attributes.get("clear") == "1":
        return [[attributes["uri"]]]
    return [held + [attributes["uri"]] for held in listings]


class _Owed:
    """The answer HQPlayer owes to an add this node gave up waiting for
    (HQPlayerClient `owed`). HQPlayer opens what a PlaylistAdd names before
    it adds it, on that request's connection alone, and answers the others
    meanwhile: a re-read playlist lacked the add, the reconverge sent it
    again — nine times in 45 s — and HQPlayer carried out every one (live).
    The answer is read on its connection, on a thread of its own, with no
    limit of this node's: it ends with HQPlayer's answer — taken, or refused
    in its words — or with the connection (closed or reset; a dead peer is
    found by the connection's keepalive); a link that closes lets it go
    ("dropped"). A HQPlayer that neither answers nor closes is a hung one,
    and stays owed: `view` says since when."""

    def __init__(self, link: "HqpLink", attributes: Dict[str, str], sock: socket.socket,
                 buffer: bytes):
        self.link = link
        self.uri = attributes.get("uri", "")
        self.since = _since_now()
        self.sock = sock
        self.buffer = bytearray(buffer)
        self.waker = Waker()
        # "taken", "refused" (`message` HQPlayer's words), "closed" (no
        # answer: `message` why), "dropped" (the link let it go)
        self.outcome: Optional[str] = None
        self.message = ""

    def view(self) -> dict:
        return {"entry": redact_uri(self.uri), "since": _moment(self.since.at)}

    def run(self) -> None:
        try:
            self.outcome, self.message = self._answer()
        finally:
            self.sock.close()
            self.waker.close()
            self.link._owed_ended(self)

    def _answer(self) -> tuple:
        while (nl := self.buffer.find(b"\n")) < 0:
            if wait_on(self.sock, selectors.EVENT_READ, None, self.waker) == "woken":
                return "dropped", self.link.why or "HQPlayer was let go"
            try:
                chunk = self.sock.recv(1 << 16)
            except OSError as e:
                return "closed", str(e)
            if not chunk:
                return "closed", "closed by HQPlayer"
            self.buffer += chunk
        try:
            answer = read_xml(bytes(self.buffer[:nl]))
        except ET.ParseError as e:
            return "closed", f"unreadable answer: {e}"
        if answer.get("result") == "OK":
            return "taken", ""
        return "refused", (answer.text or "").strip() or f"HQPlayer: {answer.get('result')}"

    def drop(self) -> None:
        self.waker.wake()


class _Watch:
    """HQPlayer's own word on its transport, while this node plays elsewhere
    (HQP-HERE-1): one connection of its own that sends `<Status
    subscribe="1"/>` and nothing after it — no command, no question —
    and reads what HQPlayer pushes: the status at once, then a line at each
    change of its transport and about every half second while it plays,
    whoever drives it (Roon, HQPlayer Client, another node).
    `on_playing(watch, playing)` is called at each change of "HQPlayer
    plays", on the watch's thread.

    Its word ends with a push that is not PLAYING, with the connection (the
    process quit or restarted), with a push stream silent PUSH_SILENCE_S
    while it said playing, with `lost` (HQPlayer's DAC left), and with
    `stop`. A dial that fails, or a subscribe HQPlayer takes and does not
    answer within QUESTION_WAIT_S (wedged, as when its DAC went while it
    played: B-231), is never followed by a dial at once: the next comes at
    an event (`nudge`) or after a pause growing from WATCH_PAUSE_FIRST_S to
    WATCH_PAUSE_MOST_S. Its losses are said once as they begin and once at
    their end; each try between is debug."""

    def __init__(self, link: "HqpLink", on_playing: Callable[["_Watch", bool], None]):
        self.link = link
        self.on_playing = on_playing
        self.waker = Waker()
        self._lock = threading.Lock()
        self._stopping = False
        self._nudged = False
        self._dropped: Optional[str] = None
        self.connected = False
        self.playing = False
        self._lost_since: Optional[float] = None     # monotonic: the line says how long
        # Since when its pushes stop while it plays, until a change it pushes
        self._quiet_since: Optional[float] = None
        self.ended = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="hqp-watch")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
        self.waker.wake()

    def nudge(self) -> None:
        """Something says HQPlayer may answer again: a watch waiting out its
        pause dials now; a connected one goes on. It ends a `lost` not yet met."""
        with self._lock:
            if self.connected or self._stopping:
                return
            self._nudged = True
            self._dropped = None
        self.waker.wake()

    def lost(self, why: str) -> None:
        """HQPlayer cannot be playing (its DAC left): the word is cleared and
        the connection let go now — a wedged HQPlayer would push nothing more.
        One that comes while a dial is on its way is met once it connects."""
        with self._lock:
            if self._stopping:
                return
            self._dropped = why
        self.waker.wake()

    def _woken(self) -> str:
        """What a wake-up was for: "stop", "drop", "nudge" or "" (spent)."""
        self.waker.take()
        with self._lock:
            if self._stopping:
                return "stop"
            if self._dropped is not None:
                return "drop"
            if self._nudged:
                self._nudged = False
                return "nudge"
            return ""

    def _wait(self, sock: socket.socket, event: int, timeout: Optional[float]) -> str:
        return wait_on(sock, event, timeout, self.waker)

    def _say(self, playing: bool) -> None:
        if playing != self.playing:
            self.playing = playing
            self.on_playing(self, playing)

    def _run(self) -> None:
        pause = WATCH_PAUSE_FIRST_S
        try:
            while True:
                how, reached = self._session()
                if how == "stop":
                    return
                if reached:
                    pause = WATCH_PAUSE_FIRST_S
                if how == "again":
                    continue
                got = self._pause(pause)
                if got == "stop":
                    return
                pause = WATCH_PAUSE_FIRST_S if got == "nudge" else min(pause * 2, WATCH_PAUSE_MOST_S)
        except Exception:
            logger.exception("the watch of HQPlayer at %s:%d failed", self.link.host, self.link.port)
        finally:
            self._say(False)
            self.ended.set()
            self.waker.close()

    def _pause(self, seconds: float) -> str:
        """Wait out a pause: "stop", "nudge", or "" when it ran out."""
        deadline = time.monotonic() + seconds
        with selectors.DefaultSelector() as sel:
            sel.register(self.waker, selectors.EVENT_READ)
            while True:
                if not sel.select(max(deadline - time.monotonic(), 0.0)):
                    return ""
                got = self._woken()
                if got in ("stop", "nudge"):
                    return got

    def _session(self) -> tuple:
        """One connection's life: ("stop" | "again" | "lost", reached)."""
        link = self.link
        at = (link.host, link.port)
        if link.state != "open" or not link._may_dial(at):
            return "stop", False
        try:
            sock = open_connection((connect_address(at[0]), at[1]), 2.0, self._wait)
        except Interrupted:
            return ("stop", False) if self._woken() == "stop" else ("again", False)
        except OSError as e:
            self._lost(at, str(e) or type(e).__name__)
            return "lost", False
        with self._lock:
            self.connected = True
            dropped = self._dropped
        reached = False
        pushes = 0              # the pushes after the subscribe's answer, this session
        try:
            if dropped is not None:
                self._lost(at, dropped)
                return "lost", False
            sock.sendall(b'<Status subscribe="1"/>')
            buf = bytearray()
            while True:
                timeout = (QUESTION_WAIT_S if not reached
                           else PUSH_SILENCE_S if self.playing else None)
                got = self._wait(sock, selectors.EVENT_READ, timeout)
                if got == "woken":
                    woke = self._woken()
                    if woke == "stop":
                        return "stop", reached
                    if woke == "drop":
                        self._lost(at, self._dropped or "let go")
                        return "lost", reached
                    continue
                if got == "timeout":
                    build = link.build.building()
                    if build is not None and not build.get("not_answering"):
                        continue        # HQPlayer builds a setting of ours: silent, not wedged
                    if not reached:
                        self._lost(at, "took the connection and answered nothing")
                        return "lost", False
                    # Its pushes stopped while it said playing: wedged, or an
                    # HQPlayer that pushes no cadence — paced as a dial that
                    # failed, said once for the stretch (not "heard again" at
                    # each subscribe it answers)
                    self._silent_stretch(at)
                    return "lost", False
                chunk = sock.recv(1 << 16)
                if not chunk:
                    self._lost(at, "closed the connection")
                    return "lost", reached
                buf += chunk
                while (nl := buf.find(b"\n")) >= 0:
                    line = bytes(buf[:nl]).strip()
                    del buf[:nl + 1]
                    state = _pushed_state(line)
                    if state is None:
                        continue
                    if not reached:
                        reached = True
                        self._reached(at)
                    if state != PlaybackState.PLAYING or pushes:
                        self._quiet_since = None    # a change pushed, or a cadence: its pushes flow
                    pushes += 1
                    self._say(state == PlaybackState.PLAYING)
                if len(buf) > ANSWER_LIMIT:
                    self._lost(at, "a line past the answer limit")
                    return "lost", reached
        except OSError as e:
            self._lost(at, str(e) or type(e).__name__)
            return "lost", reached
        finally:
            with self._lock:
                self.connected = False
                self._dropped = None
            sock.close()
            self._say(False)

    def _silent_stretch(self, at: tuple) -> None:
        if self._quiet_since is None:
            self._quiet_since = time.monotonic()
            logger.warning("HQPlayer at %s:%d pushed nothing for %.0f s while it played — wedged, "
                           "or it pushes no cadence: the node's background work does not wait for it "
                           "meanwhile", *at, PUSH_SILENCE_S)
        else:
            logger.debug("HQPlayer at %s:%d: its pushes stopped again while it played", *at)

    def _lost(self, at: tuple, why: str) -> None:
        if self._lost_since is None:
            self._lost_since = time.monotonic()
            logger.warning("HQPlayer at %s:%d: its transport is not heard (%s) — the node's "
                           "background work does not wait for its plays until it is", *at, why)
        else:
            logger.debug("HQPlayer at %s:%d: its transport still not heard (%s)", *at, why)

    def _reached(self, at: tuple) -> None:
        if self._quiet_since is not None:
            logger.debug("HQPlayer at %s:%d answered its subscribe again", *at)
            return
        if self._lost_since is not None:
            away = datetime.timedelta(seconds=round(time.monotonic() - self._lost_since))
            self._lost_since = None
            logger.info("HQPlayer at %s:%d: its transport heard again after %s", *at, away)
        else:
            logger.info("HQPlayer at %s:%d: its transport is heard while the node plays elsewhere", *at)


def _pushed_state(line: bytes) -> Optional[int]:
    """The `state` of one pushed <Status> line, or None for any other line."""
    if not line:
        return None
    try:
        element = read_xml(line)
    except ET.ParseError:
        return None
    if element.tag != "Status":
        return None
    try:
        return int(element.get("state", ""))
    except ValueError:
        return None


def _closed(sock: socket.socket) -> bool:
    """Has this idle connection ended — the peer closed it, or it was shut
    under us? A peek that waits for nothing, with no select: no descriptor
    is too large to look at, and a closed socket is an answer, never a
    ValueError."""
    try:
        timeout = sock.gettimeout()
        sock.setblocking(False)
        try:
            return sock.recv(1, socket.MSG_PEEK) == b""
        finally:
            sock.settimeout(timeout)
    except BlockingIOError:
        return False            # nothing to read: alive
    except OSError:
        return True


def _moment(t: float) -> str:
    """A wall-clock moment as the link's lines name it."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


class _Since(NamedTuple):
    """When something of the link began: `at` by the wall clock, the moment
    a line names (_moment), and `began` by the monotonic one, which how long
    it lasted is measured on — a step of the wall clock in between (a VM's
    time sync) moves the moment named, never the length (B-272)."""
    at: float
    began: float

    def seconds(self) -> float:
        return time.monotonic() - self.began

    def lasted(self) -> datetime.timedelta:
        return datetime.timedelta(seconds=round(self.seconds()))


def _since_now() -> _Since:
    return _Since(time.time(), time.monotonic())


def _tries(n: int) -> str:
    return f"{n} try" if n == 1 else f"{n} tries"


class _Scope:
    """A command sequence's or a question block's hold on the link
    (HqpLink.command, HqpLink.asking): once a request of it went unanswered
    with no build of ours behind the silence, the rest of it is refused."""

    __slots__ = ("silent",)

    def __init__(self) -> None:
        self.silent = False


# The slot passed on to the Status a link holds itself, before its thread
# takes it (HqpLink._end_scope)
_HELD = object()


class HqpLink:
    """Everything this node says to one HQPlayer (see the module docstring).
    Its identity is fixed (`key`, this machine's aliases one); the address
    it dials is the alias chosen last (readdress)."""

    # The commands whose answer the link reads on past their wait (owe)
    owes = OWED_COMMANDS

    def __init__(self, key: tuple, host: str, port: int):
        self.key = key
        self.host = host
        self.port = port
        # Whether this HQPlayer is on this machine (hqp_library.is_here of the
        # address dialled), decided at the link's events alone — made (the
        # key's own answer), chosen (readdress), attached, a connection made
        # (_reached: HQPlayer's return; an address that left the machine
        # ends the connection) — and read between them: a queue's every item
        # asks it (_stream_mode), and on a launcher the answer reads the
        # interfaces (B-362). Written under _here_lock, with the address it
        # answers for (decide_here)
        self.here = key[0] == "here"
        self._here_lock = threading.Lock()
        # The take HQPlayer 6 named at the last answer a backend attached to
        # it read, and the connections HQPlayer had ended by then: the next
        # attachment counts its restart (HqpBackend._counted_afresh) and its
        # return from them — a re-attach while it is away (the play gate)
        # keeps the word its return gives, whether HQPlayer answers again
        # before the new poller's first read or after it (B-356). A person's
        # switch away, or another HQPlayer chosen, ends them (release,
        # retire) until the next attach — a poller still running past the
        # switch writes them no more: what HQPlayer did meanwhile is no
        # return of this node's (saw_answer, under _take_lock)
        self.serial_seen: Optional[int] = None
        self.losses_seen: Optional[int] = None
        self._take_kept = True
        self._take_lock = threading.Lock()
        # The person's own acts of looking at this address going on now (the
        # picker's scan, "Add device by address": probing()): while one
        # lasts the link may dial an address neither chosen nor registered
        # (_may_dial)
        self._probes = 0
        self.build = BuildWatch(self)
        self.lock = _CommandLock(self)
        self.client = HQPlayerClient(host=host, port=port, timeout=COMMAND_WAIT_S,
                                     waits=_command_waits(), late=self.build, owed=self,
                                     gate=self)
        self.client.on_outcome = self._route_outcome
        self.client.reads = self._read
        # open → retiring (another HQPlayer was chosen) → closed
        self.state = "open"
        self.why: Optional[str] = None
        self.lent = False
        # The backend driving this HQPlayer, while one is attached: hears the
        # answers (its playback trace), the build's changes (its poller) —
        # and the number its attach took
        self.attached = None
        self.attachment: Optional[int] = None
        # A library with no hash (an HQPlayer 5) is read whole once a link:
        # at its first answer to a backend (HqpBackend._library_check)
        self.library_looked = False
        # The files this HQPlayer refused while it took the rest of their
        # batch, as (queue slot, the way in it refused): gaps of this output
        # until its next full mirror — kept by the link, which every backend
        # attached to this HQPlayer shares, never by one of them
        self.refusals: list = []
        # Every URI the attachments over since this HQPlayer's playlist was
        # last cleared for a queue handed it (HqpBackend._given): the next
        # attach knows by them a stopped HQPlayer's playlist for the node's
        # own (HqpBackend._left_here). A closed link hands them to the one made
        # after it (link_for): another HQPlayer was chosen meanwhile, and this
        # one keeps its playlist all the while
        self.left: frozenset = frozenset()
        # HQPlayer's playlist entry by entry as the node's own edits left it,
        # each URI as handed: begun by an add that clears, moved by the answer
        # to each edit, never by a playlist read (left_so). More than one
        # while an edit went unanswered; none while it is not known — nothing
        # handed since the node started, a run on a connection of its own, a
        # clear that spares the entry playing. Handed on as `left` is
        self.listings: list = []
        self._state_lock = threading.Lock()
        self._late_stop: Optional[_LateStop] = None
        # The add HQPlayer owes (_Owed), until its answer or its connection's
        # end; told to whoever waits for it under its condition
        self.owed: Optional[_Owed] = None
        self._owed_cond = threading.Condition()
        # The connection: the thread whose request holds it, the threads
        # waiting for it in the order they came, and the one a hand-over
        # left it to (a thread id, or _HELD) with the command that did
        self._conn = threading.Condition()
        self._owner: Optional[int] = None
        self._waiting: deque = deque()
        self._reserved: Any = None
        self._after: Optional[str] = None
        # How many playlist edits went onto the connection, counted by the
        # request that holds it: a read of HQPlayer's playlist and a Status
        # read with this count the same between them saw no edit of ours
        # land between the two (the poller's canary)
        self.edits = 0
        # Since when HQPlayer has answered nothing past a short silence's
        # wait: people's commands are refused, questions go on, and its next
        # answer ends it
        self.silent_since: Optional[float] = None
        # The command whose short silence the request on the connection may
        # be in (a Stop's teardown — SHORT_SILENCE_COMMANDS): no detach waits
        # for it — nor for one waiting its turn on the connection (teardown_due,
        # set and cleared by that request alone)
        self.teardown: Optional[str] = None
        self.teardown_due: Optional[str] = None
        self._local = threading.local()
        self._clock = 0
        # The newest number of each kind that holds, and the early ones still
        # asking for the command lock: number → kind
        self._latest: Dict[str, int] = {}
        self._pending: Dict[int, str] = {}
        # The person's words asked and still waiting their turn on the
        # command lock (word_waiting): their numbers
        self._asking: set = set()
        # The address the last failed connect dialled, until when the next
        # ones there fail fast, since when every connect there has failed
        # (None: reached; _Since — a line says the moment, and the time away
        # from it), the tries since, and when it is said again. The holder
        # alone dials (_connect) and touches them.
        self._unreachable_at: Optional[tuple] = None
        self._unreachable_until = 0.0
        self._unreachable_since: Optional[_Since] = None
        self._unreachable_tries = 0
        self._unreachable_gap = 0.0
        self._unreachable_said_next = 0.0
        # The OS's reason the last failed connect gave (refused, timed out):
        # what a circuit it opened stands for (hqp_here.look)
        self.unreachable_why = ""
        # An HQPlayer that takes the connection and answers nothing with no
        # build of ours behind it — wedged, as when its DAC went while it
        # played (B-231): since when (_Since), the tries since, and when
        # it is said again — once as it begins, then at the doubling interval
        # an unreachable one is said at, the client quiet meanwhile
        self._mute_since: Optional[_Since] = None
        self._mute_tries = 0
        self._mute_gap = 0.0
        self._mute_said_next = 0.0
        # HQPlayer's own word on its transport while the node plays elsewhere
        # (_Watch), held by hqp_here for the HQPlayer on this machine
        self.watcher: Optional[_Watch] = None

    def __repr__(self) -> str:
        return f"HqpLink({self.host}:{self.port}, {self.state})"

    # -- the intent clock -------------------------------------------------------

    def accept(self, kind: str) -> int:
        """An intent this link takes at once — a word a play press or a
        queue mutation holds, the press itself, a switch, an attach — takes
        the next number of its clock and holds from now (publish)."""
        n = self.reserve()
        self.publish(kind, n)
        return n

    def reserve(self) -> int:
        """The clock's next number, taken as a command sequence is asked —
        its place in the order of the asks. It supersedes nothing until it
        holds (publish)."""
        with self._state_lock:
            self._clock += 1
            return self._clock

    def publish(self, kind: str, n: int) -> None:
        """The intent numbered `n` holds from now; background work waiting
        a build out looks again whether it is still wanted."""
        with self._state_lock:
            self._pending.pop(n, None)
            self._latest[kind] = max(self._latest.get(kind, 0), n)
        self.build.wake_waiters()

    def ask_early(self, kind: str) -> int:
        """A new queue's or a rebuild's number, as it is asked — before it
        waits for the command lock: it supersedes from now (a play press's
        hand-over is dropped at its next add instead of being waited out),
        published once its sequence holds the lock, withdrawn if it never
        does — the lock refuses it (command), or the hand-over that owns it
        ends first (HqpBackend._handing)."""
        with self._state_lock:
            self._clock += 1
            n = self._clock
            self._pending[n] = kind
        self.build.wake_waiters()
        return n

    def hold_as(self, intent: str, n: int, item: str) -> None:
        """A command sequence asked with no intent of its own that decided,
        holding the command lock, to go (a tap): its number, taken as it was
        asked (reserve), holds from now, and each of its requests serves
        `item` — dropped once a newer intent supersedes it. One that decides
        not to go supersedes nothing."""
        self.publish(intent, n)
        self._local.item = self.item(item, n)

    def withdraw(self, n: int) -> None:
        """An early number whose sequence never held the command lock — the
        lock refused it, or its hand-over ended first: it supersedes nothing
        from now (a no-op once it was published)."""
        with self._state_lock:
            self._pending.pop(n, None)

    def word_waiting(self) -> bool:
        """Does a person's word that would change what starts — a transport
        intent (a Pause, a Stop, a Seek, Next, Previous), a tap — still wait
        its turn on the command lock, asked and not holding it yet? A word
        that would be decided as it is asked is decided behind it instead. A
        Play is none: at its turn it is the start under way, or the newest
        word, and goes."""
        with self._state_lock:
            return bool(self._asking)

    def newest(self, *kinds: str) -> int:
        """The newest number that holds among intents of `kinds` (0: none)."""
        with self._state_lock:
            return max((self._latest.get(kind, 0) for kind in kinds), default=0)

    def item(self, kind: str, n: int, *, queue: Any = None,
             generation: Optional[int] = None) -> Item:
        """What a command sequence serves, made for the intent numbered `n`.
        A start-like item is the newest start from the moment it is made: an
        older one still waiting is superseded by it."""
        if kind in ("start", "resume"):
            self._mark("start", n)
        return Item(kind, n, queue, generation)

    def _mark(self, kind: str, n: int) -> None:
        with self._state_lock:
            self._latest[kind] = max(self._latest.get(kind, 0), n)

    def serving(self) -> Optional[Item]:
        """The item this thread's command sequence serves, if one (command,
        hold_as)."""
        return getattr(self._local, "item", None)

    def superseded(self, item: Item) -> Optional[str]:
        """Why `item` must not be sent any more, or None."""
        with self._state_lock:
            return self._superseded(item)

    def _superseded(self, item: Item) -> Optional[str]:
        """superseded, under the state lock."""
        by = SUPERSEDED_BY[item.kind]
        for kind in by:
            if self._latest.get(kind, 0) > item.n:
                return _WHY[kind]
        for n, kind in self._pending.items():
            if n > item.n and kind in by:
                return _WHY[kind]
        if item.generation is not None and item.queue.replaced_since(item.generation):
            return _WHY["queue"]
        return None

    # -- the connection -----------------------------------------------------------

    def _waitable(self) -> bool:
        """May work wait on this link? Not once it closed; a retiring link
        waits only for its late Stop."""
        return self.state == "open" or (self.state == "retiring"
                                        and getattr(self._local, "late", False))

    def _check_state(self) -> None:
        """Nothing goes out on a closed or lent link, and on a retiring one
        only the Stop it owes (a late_stop item): the new HQPlayer's link
        mirrors the whole queue at its attach."""
        if self.state == "closed":
            raise Dropped(self.why or "HQPlayer was let go")
        if self.lent:
            raise Dropped("HQPlayer is lent to the benchmark")
        if self.state == "retiring":
            item = getattr(self._local, "item", None)
            if item is None or item.kind != "late_stop":
                raise Dropped(self.why or "another HQPlayer was chosen")

    def refuse(self) -> None:
        """A person's command to this HQPlayer is refused now — while it
        builds a setting or did not finish one (Building: restart HQPlayer),
        or answers nothing past a short silence (NotAnswering) — never parked
        behind it. The one rule every gate keeps: the command lock, the
        assistants' tools, the routes. Lent to the benchmark is the
        manager's to name (OutputHeld names the job)."""
        self.build.refuse()
        self._refuse_if_silent()

    def busy(self) -> Optional[str]:
        """What refuse() would say, in the person's words, or None."""
        try:
            self.refuse()
        except (Building, NotAnswering) as e:
            return str(e)
        return None

    def _refuse_if_silent(self) -> None:
        """A command is refused while HQPlayer answers nothing past a short
        silence's wait (silent_since): never parked behind it. The Stop a
        switch away owes goes all the same — its Status waits for HQPlayer
        (_LateStop)."""
        if self.silent_since is not None and not getattr(self._local, "late", False):
            raise NotAnswering()

    def _take(self) -> Optional[str]:
        """Hold the connection for one request: the caller is its only user
        until _give. In turn behind the requests that came before it — first,
        when a hand-over left it to this thread: then the command that handed
        it over is returned, whose silence may fall on this request. Refused
        once the wait turns into a build (past the build limit questions go
        again: HQPlayer may be back), or its question block is no longer
        wanted (asking's `until`)."""
        me = threading.get_ident()
        with self._conn:
            self._waiting.append(me)
            try:
                while True:
                    self._check_state()
                    until = getattr(self._local, "until", None)
                    if until is not None and until():
                        raise Dropped("its question is no longer asked")
                    state = self.build.building()
                    if state is not None:
                        raise Building(self, state)
                    if self._owner is None and (self._reserved == me or (
                            self._reserved is None and self._waiting[0] == me)):
                        after = self._after if self._reserved == me else None
                        self._owner, self._reserved = me, None
                        return after
                    self._conn.wait()
            except BaseException:
                if self._reserved == me:
                    # What the hand-over kept it for does not go: the others may
                    self._reserved = None
                # Whoever is behind it in the line may be first now
                self._conn.notify_all()
                raise
            finally:
                self._waiting.remove(me)

    def _give(self, hand_over: Optional[str] = None) -> None:
        """Let the connection go — or, after `hand_over`, a command whose
        silence may follow it, keep it for this thread's next request. A link
        closed while this request held it outside a wait — nothing to wake —
        has its socket closed here, by the thread that held it — read while
        it still held it: a close after the next request took the socket
        is that request's to meet."""
        with self._conn:
            closed = self.state == "closed"
            self._owner = None
            if hand_over is not None:
                self._reserved, self._after = threading.get_ident(), hand_over
            self._conn.notify_all()
        if closed:
            self.client.disconnect()

    @contextmanager
    def _scope(self):
        """This thread's command sequence or question block: its requests
        share one fate (_Scope), and when it ends a connection a hand-over
        kept for it goes to a Status the link holds itself (_end_scope)."""
        if getattr(self._local, "scope", None) is not None:
            yield
            return
        self._local.scope = _Scope()
        try:
            yield
        finally:
            self._local.scope = None
            self._end_scope()

    def _end_scope(self) -> None:
        """The sequence sent its last request. A connection a hand-over kept
        for it — a silence may follow its last command — goes to a Status the
        link holds itself, in the background (_hold): the silence falls on
        that, never on a question with a short wait. A link nothing drives
        keeps no socket (a probe's, a library's, the HQPlayer screen's look
        at the pick while the node plays elsewhere — HQP-HERE-1 Q10)."""
        me = threading.get_ident()
        after = None
        with self._conn:
            if self._reserved == me:
                self._reserved, after = _HELD, self._after
            elif (self._owner is None and self._reserved is None and not self._waiting
                  and self.attached is None and self._late_stop is None):
                # (a request waiting its turn takes this socket: the last lets it go)
                self.client.disconnect()
        if after is not None:
            threading.Thread(target=self._hold, args=(after,), daemon=True,
                             name="hqp-held-status").start()

    def _hold(self, after: str) -> None:
        """The Status the link holds after `after` when its sequence sent
        nothing more. After a build command it is watched up to the build
        limit: the watch says building, and its answer ends the build. After
        a short silence (a Stop's teardown, a PlaylistClear) it waits up to
        STOP_ANSWER_S, past which HQPlayer is not answering."""
        me = threading.get_ident()
        with self._conn:
            if self._reserved is not _HELD:
                return              # a close or a lend let the connection go meanwhile
            self._reserved = me
        short = after in SHORT_SILENCE_COMMANDS
        try:
            with self._scope():
                # Past a short silence's wait HQPlayer is not answering — said
                # by the request before the connection goes on
                self.client.get_status(wait=STOP_ANSWER_S if short else BUILD_LIMIT_S,
                                       watched=not short)
        except (BrokenPipeError, ConnectionError, OSError) as e:
            # Let go, lent, or another request's silence already: nothing held
            logger.debug("HQPlayer's Status after %s not held: %s", after, e)

    def _mute(self, command: str) -> None:
        """HQPlayer took the connection and answered nothing to `command`,
        with no build of ours to explain it: said once as it begins, then
        after UNREACHABLE_SAID_AGAIN_S doubling up to
        UNREACHABLE_SAID_AT_MOST_S — the client's own lines for each try
        quiet meanwhile — and its end said with how long it lasted
        (_answered). The tries come at the poller's pace, the same as an
        HQPlayer that does not take the connection."""
        now = time.monotonic()
        if self._mute_since is None:
            self._mute_since, self._mute_tries = _since_now(), 1
            self._mute_gap = UNREACHABLE_SAID_AGAIN_S
            self._mute_said_next = now + self._mute_gap
            self.client.quiet = True
            logger.warning("HQPlayer at %s:%d takes the connection and answers nothing (%s) since %s",
                           self.host, self.port, command, _moment(self._mute_since.at))
            return
        self._mute_tries += 1
        if now >= self._mute_said_next:
            self._mute_gap = min(self._mute_gap * 2, UNREACHABLE_SAID_AT_MOST_S)
            self._mute_said_next = now + self._mute_gap
            logger.warning("HQPlayer at %s:%d answers nothing since %s, %s", self.host, self.port,
                           _moment(self._mute_since.at), _tries(self._mute_tries))

    def _answered(self) -> None:
        """HQPlayer answered a request: a build it did not finish is over,
        and so is a silence past a short silence's wait, and a wedge (_mute)."""
        if self._mute_since is not None:
            logger.info("HQPlayer at %s:%d answers again after %s (silent since %s, %s)", self.host,
                        self.port, self._mute_since.lasted(), _moment(self._mute_since.at),
                        _tries(self._mute_tries))
            self._mute_since = None
            self.client.quiet = False
        self.build.answered()
        if self.silent_since is not None:
            self.silent_since = None
            logger.info("HQPlayer at %s:%d answers again", self.host, self.port)
            self._poke()

    def _not_answering(self, command: str, waited: float) -> None:
        """HQPlayer answered nothing to `command` within the `waited` seconds
        it was given (a short silence's wait, or the build limit of the
        Status a switch away held): not answering — never a build. People's
        commands are refused with that line, the ones waiting for it woken;
        questions go on, and the next answer ends it."""
        if self.silent_since is None:
            self.silent_since = time.monotonic()
            logger.warning("HQPlayer did not answer within %g s of %s — it is not answering",
                           waited, command)
        self.lock.wake()
        with self._conn:
            self._conn.notify_all()
        self._poke()

    @contextmanager
    def asking(self, until: Optional[Callable[[], bool]] = None):
        """A block of this thread's questions — the poller's tick, the
        HQPlayer screen's reads, a probe: each takes the connection for
        itself, and one HQPlayer leaves unanswered ends the block. `until`:
        a question still waiting for the connection once it says so is not
        asked (Dropped) — a detached backend's poller, woken by wake_askers,
        never waits behind the Stop a switch away owes."""
        outer = getattr(self._local, "until", None)
        self._local.until = until
        try:
            with self._scope():
                yield self.client
        finally:
            self._local.until = outer

    def wake_askers(self) -> None:
        """Every request waiting for the connection looks again whether it
        is still wanted (asking's `until`)."""
        with self._conn:
            self._conn.notify_all()

    @contextmanager
    def request(self, command: str):
        """The client's gate, around every request it sends. Refused when an
        earlier request of its sequence or block went unanswered, and — in a
        command sequence — while HQPlayer is in a build it did not finish or
        answers nothing past a short silence. The connection is taken for
        the request alone (_take), a dropped socket reconnected; its bytes
        pass `sending`. One that takes it from a hand-over waits as the
        command that handed it over may make it: watched up to the build
        limit after what may set off a build, up to STOP_ANSWER_S after a
        short silence's command. After it: an answer ends what HQPlayer was
        silent in; a silence no build of ours explains ends the sequence, and
        past a short silence's wait HQPlayer is not answering — said before
        the connection goes to anyone else; after a command a silence may
        follow, the connection passes on (_give, _end_scope)."""
        me = threading.get_ident()
        scope = getattr(self._local, "scope", None)
        if scope is not None and scope.silent:
            raise NotAnswering()
        if command in PLAYLIST_EDITS:
            self.refuse_edits()
        item = getattr(self._local, "item", None)
        if item is not None:
            why = self.superseded(item)
            if why is not None:
                raise Dropped(why)      # not even dialled for; `sending` has the last word
        if self.lock.owner == me:
            # A sequence whose own build HQPlayer did not finish sends
            # nothing more into its silence
            self.refuse()
        due = command if command in SHORT_SILENCE_COMMANDS and self.lock.owner == me else None
        if due is not None:
            # A Stop or a clear of a sequence, waiting its turn on the
            # connection (behind a question in a silence): a teardown to come
            self.teardown_due = due
            self.lock.wake()
        try:
            after = self._take()
        finally:
            if due is not None:
                self.teardown_due = None
        builds = self.build.count
        hand_over = None
        try:
            if self.lock.owner == me:
                self._refuse_if_silent()        # it began while this one waited its turn
            self._connect()
            c = self.client
            c.timed_out = False
            short = command if command in SHORT_SILENCE_COMMANDS else (
                after if after in SHORT_SILENCE_COMMANDS else None)
            if short is not None:
                self.teardown = short
                self.lock.wake()            # a detach waiting for the lock goes on
            if after is not None:
                c.inherit(STOP_ANSWER_S if after in SHORT_SILENCE_COMMANDS else BUILD_LIMIT_S,
                          watched=after not in SHORT_SILENCE_COMMANDS)
            if command in PLAYLIST_EDITS:
                self.edits += 1
            yield
            if c.answered:
                self._answered()
                if command in HANDOVER_COMMANDS:
                    hand_over = command
            elif c.timed_out and self.build.count == builds:
                # An add owed is HQPlayer opening what it was given; a short
                # silence (a Stop's teardown) has its own word past its wait
                if not c.kept and short is None:
                    self._mute(command)
                if scope is not None:
                    scope.silent = True
                if short is not None and not c.kept:
                    # (an add owed is HQPlayer opening what it was given — it
                    # answers the rest: no silence of its)
                    self._not_answering(short, STOP_ANSWER_S)
        finally:
            self.teardown = None
            self._give(hand_over)
        if hand_over is not None and scope is None:
            self._end_scope()

    @contextmanager
    def sending(self):
        """Around a request's bytes: the link's state and the item this
        thread serves checked under the lock an intent is accepted and a
        close is made under — an intent accepted after the check is newer
        than the bytes that went, and nothing goes once the link closed."""
        with self._state_lock:
            self._check_state()
            item = getattr(self._local, "item", None)
            if item is not None:
                why = self._superseded(item)
                if why is not None:
                    raise Dropped(why)
            yield
        sent = getattr(self._local, "sent", None)
        if sent is not None:
            sent.set()          # the switch away goes on once its Stop went

    def _connect(self) -> None:
        """A live socket for the holder: one the peer closed while idle is
        found before the send (_closed), a dropped one reconnected — never
        once the link closed. The address is read once: a readdress may come
        during the dial, and what the dial comes to is the address dialled's —
        a failure opens the breaker there for CIRCUIT_COOLDOWN_S and says
        HQPlayer unreachable there (_unreachable)."""
        c = self.client
        sock = c.socket
        if sock is not None and _closed(sock):
            logger.info("HQPlayer at %s:%d closed the connection — reconnecting",
                        self.host, self.port)
            c.losses += 1
            c.disconnect()
        if c.socket is not None:
            return
        at = (self.host, self.port)
        if not self._may_dial(at):
            raise NotChosen(f"HQPlayer at {at[0]}:{at[1]} is not one this node was pointed at")
        if self._circuit_open(at):
            raise ConnectionError(f"HQPlayer at {at[0]}:{at[1]} unreachable (circuit open)")
        sock = c.dial(at)
        if sock is None:
            with self._state_lock:
                if self.state == "closed":
                    # let go while it connected (the close woke the connect)
                    raise Dropped(self.why or "HQPlayer was let go")
            self._unreachable(at, c.refusal())
            raise ConnectionError(f"Cannot connect to HQPlayer at {at[0]}:{at[1]}")
        self._reached(at)
        with self._state_lock:
            if self.state == "closed":
                sock.close()
                raise Dropped(self.why or "HQPlayer was let go")
            c.use(sock, at)

    def _circuit_open(self, at: tuple) -> bool:
        """A connect to `at` fails fast: one there failed less than
        CIRCUIT_COOLDOWN_S ago (_unreachable)."""
        return at == self._unreachable_at and time.monotonic() < self._unreachable_until

    def _unreachable(self, at: tuple, why: str) -> None:
        """A connect to `at` failed (`why`, the OS's reason): the breaker
        opens there, and HQPlayer is said unreachable there once as it begins
        — an address chosen meanwhile is a new start — then after
        UNREACHABLE_SAID_AGAIN_S, doubling up to UNREACHABLE_SAID_AT_MOST_S;
        every other try is debug."""
        now = time.monotonic()
        new = self._unreachable_since is None or self._unreachable_at != at
        self._unreachable_at, self._unreachable_until = at, now + CIRCUIT_COOLDOWN_S
        self.unreachable_why = why
        if new:
            self._unreachable_since = _since_now()
            self._unreachable_tries = 1
            self._unreachable_gap = UNREACHABLE_SAID_AGAIN_S
            self._unreachable_said_next = now + self._unreachable_gap
            logger.warning("HQPlayer at %s:%d unreachable since %s: %s", *at,
                           _moment(self._unreachable_since.at), why)
            return
        self._unreachable_tries += 1
        if now >= self._unreachable_said_next:
            self._unreachable_gap = min(self._unreachable_gap * 2, UNREACHABLE_SAID_AT_MOST_S)
            self._unreachable_said_next = now + self._unreachable_gap
            logger.warning("HQPlayer at %s:%d unreachable since %s, %s: %s", *at,
                           _moment(self._unreachable_since.at), _tries(self._unreachable_tries), why)
        else:
            logger.debug("HQPlayer at %s:%d still unreachable: %s", *at, why)

    def answered_elsewhere(self) -> None:
        """HQPlayer answered on another connection of this machine's (the
        host agent's, after a restart it made): the breaker a refusal opened
        meanwhile closes, and the next request dials at once."""
        self._unreachable_until = 0.0

    def _reached(self, at: tuple) -> None:
        """A connect to `at` went through: whether HQPlayer is this machine's
        is decided again (decide_here), the breaker closes, and an HQPlayer
        unreachable until now is said back, with how long it was away — or,
        reached at once at an address chosen since, said reached there, with
        how long the one before failed (one that failed there first is an
        episode of its own, _unreachable)."""
        self.decide_here(at)
        self._unreachable_until = 0.0
        self.unreachable_why = ""
        watcher = self.watcher
        if watcher is not None:
            watcher.nudge()
        since = self._unreachable_since
        if since is None:
            return
        self._unreachable_since = None
        away = since.lasted()
        before, tries = self._unreachable_at, _tries(self._unreachable_tries)
        if before == at:
            logger.info("HQPlayer at %s:%d back after %s (unreachable since %s, %s)",
                        *at, away, _moment(since.at), tries)
        else:
            logger.info("HQPlayer at %s:%d reached; at %s:%d it was unreachable for %s (since %s, "
                        "%s)", *at, *before, away, _moment(since.at), tries)

    @contextmanager
    def command(self, intent: Optional[str] = None, *, item: Any = None,
                number: Optional[int] = None, word: Optional[int] = None):
        """A command sequence: the command lock (refused while HQPlayer
        builds — Building — or answers nothing past a short silence —
        NotAnswering), each of its requests taking the connection for
        itself. `intent`, a person's or this node's, takes the clock's next
        number as it is asked, before it waits for the lock, and holds once
        the lock is ours (yielded): its place is the order of the asks, and
        a sequence the lock refuses supersedes nothing. `number`: one taken
        earlier for it — a new queue's or a rebuild's (ask_early), which
        supersedes from its ask and is withdrawn when the lock refuses it
        (and by the hand-over that owns it, on any exit before it held).
        `item` is what the sequence serves — an Item made earlier (a start
        left for later, a resume, an owed Stop), or a kind, made here for
        `intent`: each of its requests is dropped once a newer intent
        supersedes it (Dropped). A transport intent waiting its turn is a
        person's word waiting (word_waiting), and so is `word`: the number a
        tap took as it was asked, which holds only once it goes (hold_as)."""
        outer = getattr(self._local, "item", None)
        if isinstance(item, Item):
            self._local.item = item
        n = number if number is not None else self.reserve() if intent is not None else None
        asking = n if intent == "transport" else word
        if asking is not None:
            with self._state_lock:
                self._asking.add(asking)
        held = False
        try:
            with self.lock, self._scope():
                held = True
                if asking is not None:
                    with self._state_lock:
                        self._asking.discard(asking)
                if intent is not None:
                    self.publish(intent, n)
                else:
                    n = getattr(item, "n", None)
                if isinstance(item, str):
                    self._local.item = self.item(item, n)
                yield n
        finally:
            self._local.item = outer
            if not held and asking is not None:
                with self._state_lock:
                    self._asking.discard(asking)
            if not held and number is not None:
                self.withdraw(number)

    # -- the add HQPlayer owes (_Owed) -------------------------------------------------

    def left_so(self, uris: list) -> bool:
        """Is `uris`, HQPlayer's playlist as read, exactly what the node's own
        edits left there? Any other holds somebody's edit, and what the node
        left is not known from then on, till it hands the queue over whole."""
        if uris in self.listings:
            return True
        self.listings = []
        return False

    def owe(self, command: str, attributes: Dict[str, str], sock: socket.socket,
            buffer: bytes) -> None:
        """The client gave up waiting for the answer to an add (OwedAnswers):
        it is owed — read on its own connection, the mirror told (owes), and
        nothing changes HQPlayer's playlist until it comes (refuse_edits)."""
        owed = _Owed(self, attributes, sock, buffer)
        with self._state_lock:
            if self.state == "closed":
                sock.close()
                return
            with self._owed_cond:
                self.owed = owed
        logger.warning("HQPlayer has not answered the add of %s — its answer is read on its own "
                       "connection, and nothing changes its playlist until it comes",
                       redact_uri(owed.uri))
        threading.Thread(target=owed.run, daemon=True, name="hqp-owed").start()
        b = self.attached
        if b is not None:
            b.owes(owed)

    def _read(self, status) -> None:
        """A status this link's client read, before anyone sees it: the
        attached backend's to read (HqpBackend.read)."""
        b = self.attached
        if b is not None:
            b.read(status)

    def _owed_ended(self, owed: _Owed) -> None:
        """The owed add's answer came, or its connection ended: said, the
        backend told (it judges the playlist again), and every wait for it
        let go."""
        b = self.attached
        try:
            if b is not None and owed.outcome != "dropped":
                # Told while it is still owed: a refusal's gap is the queue's
                # before a reconverge may run
                b.owed_ended(owed)
        finally:
            with self._owed_cond:
                if self.owed is owed:
                    self.owed = None
                self._owed_cond.notify_all()
        took = owed.since.seconds()
        what = redact_uri(owed.uri)
        if owed.outcome == "taken":
            logger.info("HQPlayer answered the add of %s %.0f s after it was sent: taken", what, took)
        elif owed.outcome == "refused":
            logger.warning("HQPlayer answered the add of %s %.0f s after it was sent: refused (%s)",
                           what, took, owed.message)
        elif owed.outcome == "closed":
            logger.warning("HQPlayer ended the connection of the add of %s %.0f s after it was sent, "
                           "unanswered (%s) — its playlist is read to see whether it took it",
                           what, took, owed.message)
        if owed.outcome != "dropped":
            self._poke()

    def refuse_edits(self) -> None:
        """A change of HQPlayer's playlist is refused while an add is owed
        (Owed) — before anything of it is sent: a new queue's Stop would go
        and its playlist not."""
        owed = self.owed
        if owed is not None:
            raise Owed(owed)

    def wait_owed(self, until: Callable[[], bool]) -> None:
        """Until no add is owed — or `until` says the wait is over, looked at
        whenever the owed add ends, the link is detached from or closes.
        Background work that hands HQPlayer the queue waits here, never on
        HQPlayer's control port."""
        with self._owed_cond:
            while self.owed is not None and not until():
                self._owed_cond.wait()

    def _wake_owed_waiters(self) -> None:
        with self._owed_cond:
            self._owed_cond.notify_all()

    def ask_raw(self, xml: str, wait: float, limit: Optional[int] = None) -> bytes:
        """One raw request — the library's LibraryGet, its hash, GetInfo for a
        registration — answered as the line of bytes HQPlayer sent, of at
        most `limit` bytes (the client's ANSWER_LIMIT by default)."""
        with self.asking() as c:
            return c.raw(xml, wait) if limit is None else c.raw(xml, wait, limit)

    # -- the build's moments --------------------------------------------------------

    def _build_began(self) -> None:
        self.lock.wake()
        with self._conn:
            self._conn.notify_all()
        self._poke()

    def _build_ended(self, how: str) -> None:
        b = self.attached
        if how == "lost" and b is not None:
            b._lost_sight()
        watcher = self.watcher
        if watcher is not None and how == "answered":
            # HQPlayer answers again: a watch that lost it to the build's
            # silence (a subscribe in its pause) dials now, not at its pause's end
            watcher.nudge()
        self._poke()

    def _poke(self) -> None:
        b = self.attached
        if b is not None:
            b.poke()

    def _route_outcome(self, outcome) -> None:
        edit = outcome.during or outcome.command
        if edit in PLAYLIST_EDITS and outcome.result != "Error" and outcome.sent is not None:
            after = _listings_after(self.listings, edit, outcome.attributes)
            after = after if not outcome.failed else self.listings + after
            self.listings = after if len(after) <= MAX_LISTINGS else []
        b = self.attached
        if b is not None:
            b._on_outcome(outcome)

    # -- life cycle ------------------------------------------------------------------

    def attach(self, backend) -> int:
        """`backend` drives this HQPlayer now: an attach intent, which
        supersedes the Stop a switch away owed it. Returns its number — the
        attachment."""
        self.decide_here()
        with self._take_lock:
            self._take_kept = True
        self.attached = backend
        self.attachment = self.accept("attach")
        return self.attachment

    def saw_answer(self, losses: int, serial: Optional[int]) -> None:
        """The attached backend had an answer, the client's losses at it
        (losses_seen) and HQPlayer 6's take, where it names one (serial_seen)."""
        with self._take_lock:
            if self._take_kept:
                self.losses_seen = losses
                if serial is not None:
                    self.serial_seen = serial

    def _end_take(self) -> None:
        with self._take_lock:
            self.serial_seen = self.losses_seen = None
            self._take_kept = False

    def detach(self, backend) -> None:
        """`backend` drives this HQPlayer no more — an output switch, the
        play gate attaching it again, a benchmark's hold, the node stopping.
        Only a person's switch away supersedes what was made for its
        attachment, and it says so in release — or in retire, another
        HQPlayer picked by address: a re-attach and a hold supersede nothing
        (a run's owed put-back stays owed)."""
        if self.attached is backend:
            self.attached = self.attachment = None
            self.build.last_change = None    # the outcome of a change was that attachment's
        self._wake_owed_waiters()
        self._close_if_retired()
        self._let_go_if_undriven()

    def release(self, ours: Optional[Callable[[Any], bool]]) -> Optional[str]:
        """A person switched the output away from this HQPlayer (switch): what
        was made for its attachment is superseded — a start or a resume left
        for later, the rest of a DSP change, a run's owed put-back — and it
        stops if it plays or pauses an entry of what it was given (`ours`;
        None: believed off the network, no Stop) — the one late Stop
        (_LateStop), on its own thread. The switch waits for its first
        outcome — the Stop sent, or not needed — at most BUILDING_AFTER_S,
        and returns at once while HQPlayer is known to build: the Stop then
        stays owed, and what the person is told comes back. Past the build
        limit HQPlayer is left as it is."""
        self._end_take()
        n = self.accept("switch")
        if ours is None:
            return None
        stop = self.item("late_stop", n)
        state = self.build.silent()
        if state is not None and state.get("unfinished"):
            logger.warning("HQPlayer not stopped at the output switch: %s", UNFINISHED)
            return None
        late = _LateStop(self, stop, ours)
        with self._state_lock:
            # One owed by an earlier switch was superseded by the attach since
            self._late_stop = late
        threading.Thread(target=late.run, daemon=True, name="hqp-late-stop").start()
        if state is None and late.decided.wait(BUILDING_AFTER_S):
            return None
        state = self.build.silent() if state is None else state
        return (STOP_OWED_BUILDING if state is not None and not state.get("not_answering")
                else STOP_OWED_SILENT)

    def _stop_if_ours(self, ours: Callable[[Any], bool], decided: threading.Event) -> bool:
        """Stop, if HQPlayer plays or pauses an entry of ours — judged on its
        Status, held up to the build limit (a silence it is in is waited
        out; nothing else goes meanwhile). `decided` is set the moment the
        Stop's bytes go, or once it is not needed."""
        c = self.client
        status = c.get_status(wait=BUILD_LIMIT_S, watched=True)
        if status is None:
            logger.warning("HQPlayer did not answer the Status a switch away held%s — not "
                           "stopped", " within the build limit" if c.timed_out else "")
            return False
        if status.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            decided.set()
            return False
        if not ours(status):
            logger.info("HQPlayer plays something that is not ours — left playing")
            decided.set()
            return False
        self._local.sent = decided
        try:
            stopped = c.stop()
        finally:
            self._local.sent = None
        if stopped:
            return True
        logger.warning("HQPlayer did not take the Stop: %s", redact_uri(c.refusal()))
        return False

    def lend(self) -> None:
        """Lent to the benchmark, which drives HQPlayer on its own connection:
        nothing of this link goes out meanwhile. A request already sent is
        answered first — the run's connection is then the address's only
        sender; a connection kept for a next request or a held Status is let
        go."""
        with self._state_lock:
            self.lent = True
        with self._conn:
            self._reserved = None
            self._conn.notify_all()
            while self._owner is not None:
                self._conn.wait()
        self.build.wake_waiters()

    def reclaim(self) -> None:
        with self._state_lock:
            self.lent = False
            self.listings = []

    def retire(self, why: str) -> None:
        """Another HQPlayer was chosen: the backend still attached here sends
        what its detach needs, a late Stop owed here runs, and then the link
        closes; everything else gives up with `why`."""
        with self._state_lock:
            if self.state != "open":
                return
            self.state, self.why = "retiring", why
        self._end_take()
        with self._conn:
            self._conn.notify_all()
        self.lock.wake()
        self.accept("switch")
        self._close_if_retired()

    def unretire(self) -> None:
        """Chosen again before it closed: the same HQPlayer, the same link."""
        with self._state_lock:
            if self.state == "retiring":
                self.state, self.why = "open", None

    def _close_if_retired(self) -> None:
        if self.state == "retiring" and self.attached is None and self._late_stop is None:
            self.close(self.why or "another HQPlayer was chosen")

    def _let_go_if_undriven(self) -> None:
        """No backend drives this HQPlayer and no Stop is owed it: the idle
        request connection goes — the only connection a node keeps to an
        HQPlayer it does not play to is the watch (HQP-HERE-1 Q10: the master
        held one a whole evening after its output moved). Closed here only
        while no request holds it or is kept it, as _end_scope closes one; a
        request that holds it closes it at its scope's end."""
        with self._conn:
            if (self.attached is None and self._late_stop is None
                    and self._owner is None and self._reserved is None and not self._waiting):
                self.client.disconnect()

    def watch(self, on_playing: Callable[["_Watch", bool], None]) -> "_Watch":
        """Start a watch of HQPlayer's transport on a connection of its own
        (_Watch); one at a time — the one before stops. It ends with the link."""
        watcher = _Watch(self, on_playing)
        with self._state_lock:
            before, self.watcher = self.watcher, watcher
            closed = self.state == "closed"
        if before is not None:
            before.stop()
        watcher.start()
        if closed:
            watcher.stop()
        return watcher

    def unwatch(self, watcher: "_Watch") -> None:
        with self._state_lock:
            if self.watcher is watcher:
                self.watcher = None
        watcher.stop()

    def close(self, why: str) -> None:
        """Cancel everything: waiters and owed items give up with `why`. The
        request that holds the connection is woken (HQPlayerClient.close) and
        its own thread closes the socket — a socket closed by a thread that
        does not read it races the one that does; one no request holds is
        closed here, nothing able to take it any more (the state is closed
        first, under the lock a connect takes to use a socket)."""
        with self._state_lock:
            if self.state == "closed":
                return
            self.state, self.why = "closed", why
            self._late_stop = None
            owed = self.owed
            watcher = self.watcher
        if owed is not None:
            owed.drop()
        if watcher is not None:
            watcher.stop()
        with self._conn:
            self._reserved = None
            idle = self._owner is None
            self._conn.notify_all()
        self.lock.wake()
        self.build.wake_waiters()
        if idle:
            self.client.disconnect()
        self.client.close()

    def _selected(self) -> bool:
        return selected() is self

    def _may_dial(self, at: tuple) -> bool:
        """The net under every caller's own rule (routes and tools ask
        hqp_library.driven or the registry first): a control connection goes
        only to the HQPlayer the person chose, one the registry holds (a
        library they imported, a box they added), or an address their own
        look is probing. A caller that slipped past its rule fails here,
        loudly, before the dial — on 2026-11-22 the Library screen of a node
        with no HQPlayer chosen connected to the default address at every
        wake of its stream."""
        with _probe_lock:
            probed = self._probes > 0
        if probed or self._selected():
            return True
        import hqp_library
        return hqp_library.endpoint_by_address(*at) is not None

    def readdress(self, host: str, port: int) -> None:
        """Dial the alias chosen last (the same HQPlayer, `key`): on a Docker
        node the host's address replaces a container loopback that reaches
        nothing. A live connection stays until it ends, a dial on its way
        goes on to the alias it dials (_connect), and the attached backend's
        meter follows the alias at once. Chosen, the same alias included,
        whether it is this machine's is decided again (decide_here)."""
        if (host, port) == (self.host, self.port):
            self.decide_here()
            return
        with self._here_lock:
            self.host, self.port = host, port
        self.client.host, self.client.port = host, port
        self.decide_here()
        logger.info("HQPlayer's link dials %s:%d from now on", host, port)
        attached = self.attached
        if attached is not None:
            attached.readdressed()          # its meter follows the alias

    def decide_here(self, at: Optional[tuple] = None) -> None:
        """Decide `here` — at one of the link's events, never per request —
        for `at`, the address a connection reached, or the one dialled; the
        answer stands only while the link still dials that address: a choice
        made while it was read (readdress, a route's thread) decides its
        own, and the read here, done outside the lock, never lands over it.
        An answer its key no longer gives moves the link to the key it
        gives (_rekey): an address that left this machine, or came back to
        it, the HQPlayer driven keeping its one link (B-368)."""
        import hqp_library
        at = at or (self.host, self.port)
        here = hqp_library.is_here(at[0])
        with self._here_lock:
            if at != (self.host, self.port):
                return
            self.here = here
        if (self.key[0] == "here") != here:
            _rekey(self, at, here)

    # -- the play gate ----------------------------------------------------------------

    def probe(self) -> Optional[str]:
        """The play gate: protocol-level liveness at play-intent time — None
        once a GetInfo is answered within PROBE_WAIT_S naming a product, else
        why HQPlayer is offline (refused, reset, closed, an answer naming no
        product). A bare TCP connect proves nothing — HQPlayer Embedded's
        trial stop keeps the port open and closes every connection at once
        (seen live), and HQPlayer Desktop listens only once its audio engine
        is up. A build — one in progress or past the limit — is busy
        (Building), and so is a connection taken and left unanswered
        (NotAnswering)."""
        self.build.refuse()
        try:
            with self.asking() as c:
                info = c.get_info(wait=PROBE_WAIT_S)
                silent = info is None and c.timed_out
                why = c.refusal()
        except (Building, Dropped):
            raise
        except (BrokenPipeError, ConnectionError, OSError) as e:
            return str(e)
        if info is not None and info.get("product"):
            return None
        if silent:
            raise NotAnswering()
        return why if info is None else "answered without naming a product"


# -- background work through a build ------------------------------------------------

def through(action: Callable[[], Any], *, needed: Callable[[], Optional[str]] = lambda: None,
            until: Callable[[], bool] = lambda: False) -> Any:
    """Background work's one way through a build — a filler's add, the Stop
    an output switch left, HQPlayer following a re-bind, the resume after a
    DSP change, a start left behind a build: `action` refused because
    HQPlayer builds (Building) waits for the end of that link's build
    (BuildWatch.wait_out, cut short when `until` says so) holding no lock,
    and goes again once `needed` finds nothing against it — the queue moved
    on, the output changed. A build HQPlayer did not finish, or went away
    during, gives the work up (GaveUp, `failed`, with why); so does a link
    let go, or `needed`'s reason (not failed). A play intent is refused at
    once instead (409): someone is waiting for it."""
    while True:
        why = needed()
        if why is not None:
            raise GaveUp(why, failed=False)
        try:
            return action()
        except Building as e:
            gave_up = e.link.build.wait_out(until)
            if gave_up is not None:
                raise gave_up


def background(what: str, action: Callable[[], Any], *,
               needed: Callable[[], Optional[str]] = lambda: None,
               until: Callable[[], bool] = lambda: False) -> Any:
    """`action` through a build (through), as background work no caller
    waits for: what ends it short is logged as `what` — a build HQPlayer did
    not finish or a connection that broke as a warning, work no longer
    wanted or a link that did not send it as news. Returns what `action`
    returned, or None when it did not go."""
    try:
        return through(action, needed=needed, until=until)
    except GaveUp as e:
        (logger.warning if e.failed else logger.info)("%s: %s", what, e)
    except Dropped as e:
        logger.info("%s: %s", what, e)
    except (BrokenPipeError, ConnectionError, OSError) as e:
        logger.warning("%s: %s", what, e)
    return None


# -- the registry --------------------------------------------------------------------

_links: Dict[tuple, HqpLink] = {}
_registry_lock = threading.Lock()
# Why the node let every link go (close_all): a link asked for after it is
# closed from the start — a hold's release re-attaching the output while the
# node stops sends nothing.
_closed_why: Optional[str] = None
# The key of the HQPlayer this node drives: the link that retires when the
# owner chooses another (choose)
_chosen: Optional[tuple] = None
# Guards every link's count of probes (probing): its own lock — the scan
# takes it on the event loop, where a link's state lock may be held across a
# send
_probe_lock = threading.Lock()


def _key(host: str, port: int) -> tuple:
    import hqp_library
    return hqp_library.address_key(host, port)


def link_for(host: str, port: int) -> HqpLink:
    """The link of the HQPlayer at this address — this machine's aliases are
    one — made on first use; a closed one is made afresh. The chosen link
    while it dials that very address, never keyed again: whether an address
    is this machine's may change under it (the interfaces, B-362), and the
    HQPlayer it reaches keeps its one link, which decides that at its own
    events (HqpLink.here) — a second link would be a second connection to
    it, and another HQPlayer to the output switch (manager._same_hqplayer).
    A link registered under this machine's key that dials an address the
    machine no longer has is that address's HQPlayer now, never this
    machine's: asked for by another of its aliases — before any event of
    its own has moved it (HqpLink.decide_here) — it moves to its address's
    key and the alias gets a link of its own (_rekey, B-368). That look
    reads the interfaces only while the link registered dials an alias
    other than the one asked."""
    with _registry_lock:
        link = _links.get(_chosen) if _chosen is not None else None
        if link is not None and link.state != "closed" and (link.host, link.port) == (host, port):
            return link
    key = _key(host, port)
    with _registry_lock:
        link = _links.get(key)
        dials = None if link is None or link.state == "closed" else (link.host, link.port)
    if dials is not None and dials != (host, port):
        import hqp_library
        here = hqp_library.is_here(dials[0])
        if hqp_library.address_key(*dials, here=here) != key:
            _rekey(link, dials, here)
    with _registry_lock:
        link = _links.get(key)
        if link is None or link.state == "closed":
            closed, link = link, HqpLink(key, host, port)
            _links[key] = link
            if closed is not None:
                link.left, link.listings = closed.left, closed.listings
            if _closed_why is not None:
                link.close(_closed_why)
        return link


def _rekey(link: HqpLink, dials: tuple, here: bool) -> None:
    """`link` dials `dials`, whose answer to "this machine's?" is `here` now,
    and its key says otherwise: an address that left this machine, or came
    back to it (B-368). It goes to the key that answer gives — the chosen
    link even where another link holds that key, for the HQPlayer driven
    keeps its one link (that other, nothing driving it, retires); a link not
    chosen finding that key held retires itself. `here` itself stays the
    link's events' to decide (HqpLink.decide_here). Nothing moves if the
    link left the registry, or the address it dials changed meanwhile:
    checked and moved under the link's address lock, which readdress takes
    to write the address."""
    global _chosen
    import hqp_library
    moved = hqp_library.address_key(*dials, here=here)
    gone = None
    with _registry_lock:
        key = link.key
        if moved == key or _links.get(key) is not link:
            return
        with link._here_lock:
            if (link.host, link.port) != dials:
                return
            del _links[key]
            chosen = _chosen == key
            there = _links.get(moved)
            if chosen or there is None or there.state == "closed":
                _links[moved] = link
                gone = there if there is not None and there.state != "closed" else None
            else:
                gone = link
            if chosen:
                _chosen = moved
            link.key = moved
    logger.info("HQPlayer's link to %s:%d is %s from now on", dials[0], dials[1],
                "this machine's" if here else "that address's, no longer this machine's")
    if gone is not None:
        gone.retire("another link is this HQPlayer's")


@contextmanager
def probing(host: str, port: int):
    """The person is looking at this address (the picker's scan, "Add device
    by address", the library CLI's --host): for the block its link may dial
    it though nothing chose or registered it yet (HqpLink._may_dial) — and
    no longer: an address once looked at is not one the node was pointed at,
    and a link nothing drives keeps no socket past its question (_end_scope),
    so the next request to it must dial."""
    link = link_for(host, port)
    with _probe_lock:
        link._probes += 1
    try:
        yield link
    finally:
        with _probe_lock:
            link._probes -= 1


def selected() -> Optional[HqpLink]:
    """The link of the HQPlayer the person chose (hqp_library.driven), None
    while none is chosen. The start's first ask takes it as the chosen one
    through choose: it dials the address saved from then on — a link
    another alias of the same HQPlayer made first (a library row's, the
    picker's) would follow that alias out of this machine (_rekey) while
    the pick stays."""
    import hqp_library
    address = hqp_library.driven()
    if address is None:
        return None
    with _registry_lock:
        unchosen = _chosen is None
    return choose(*address) if unchosen else link_for(*address)


def chosen() -> HqpLink:
    """The chosen HQPlayer's link for a caller that needs one: NotChosen
    where none is — the one refusal of every route and tool that would
    otherwise ask an HQPlayer nobody picked."""
    link = selected()
    if link is None:
        raise NotChosen(NOT_CHOSEN)
    return link


def choose(host: str, port: int) -> HqpLink:
    """The owner chose the HQPlayer at this address: its link — the same one,
    if it was chosen before and has not closed yet, dialling the alias
    chosen now — and the link of the HQPlayer chosen before retires. Every
    other link goes on: a library sync of another box, the picker's
    probes."""
    global _chosen
    while True:
        link = link_for(host, port)
        with _registry_lock:
            # moved off its key meanwhile by an event of its own (_rekey) —
            # and retired, if another link held the key it went to: ask again
            if _links.get(link.key) is not link:
                continue
            before, _chosen = _chosen, link.key
            old = _links.get(before) if before is not None and before != link.key else None
        break
    link.unretire()
    # Chosen first: the alias's answer read again here may move the link
    # (_rekey), and the chosen one keeps its key's place
    link.readdress(host, port)
    if old is not None:
        old.retire("another HQPlayer was chosen")
    return link


def stopping() -> Optional[str]:
    """Why the node let every link go (close_all), once it is stopping."""
    with _registry_lock:
        return _closed_why


def close_all(why: str) -> None:
    """The node is stopping: every link closes — its waiters and owed items
    give up, a request it holds is woken and closes its own socket — and so
    does the meter's session."""
    global _closed_why
    with _registry_lock:
        _closed_why = why
        links = list(_links.values())
    for link in links:
        link.close(why)
    from playback import hqp_meter
    hqp_meter.meter.detach()
