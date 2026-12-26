"""
HQPlayer output: the playback backend that drives one HQPlayer, and the
resilient playlist-add primitives every HQPlayer queue write goes through.

Everything this node says to that HQPlayer goes through its link
(playback.hqp_link): one connection, one request on it at a time — the
status poller's questions and the commands alike — the command lock that
refuses a person's command while HQPlayer builds a setting, the build watch,
and the intent clock that drops an item a newer intent superseded. The
backend takes the selected HQPlayer's link at construction; another address
is another link.

HQPlayer's playlist is the canonical queue without its gaps, in the same
order: a gap is a slot this HQPlayer does not hold — nothing it can open (a
file held only in another HQPlayer's library, one that left the library), or
a file it refused while it took the rest of its batch. A gap stays in the
queue, named in its playlist, and is never handed to HQPlayer; it belongs to
the slot on this output, read again at every mirroring. A queue slot and
HQPlayer's entry are told apart by type (Entry), and the layout (_Layout) is
the one translation between them.

Where HQPlayer runs decides how a track reaches it, read off its address
(`_stream_mode`, since 2026-09-28 — nothing to configure): an HQPlayer on
THIS machine (loopback, the Docker host, one of our own addresses) shares
the disks and opens an owned file as a file:// URI at the stored path; one
anywhere else — a Desktop on another computer, an HQPlayer Embedded box on
the LAN — gets every owned file as an http URL on the media proxy, as a
DLNA renderer does, with no path in common with this node. CUE slices, m4a
transcodes and phantom previews are http URLs either way. Media URLs name
the address HQPlayer can reach us at (streaming.media_host), never a fixed
one.
"""

import logging
import re
import threading
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, NamedTuple, Optional
from urllib.parse import urlsplit

import psycopg2

import hqp_atlas
import hqp_rate_check
from config import settings
from hqplayer_client import (DSP_KNOBS, STATUS_READINGS, HQPlayerClient, PlaybackState, TrackStatus,
                             file_path_to_uri, redact_uri, uri_to_file_path, volume_refused)

from playback import hqp_diagnostics as diag
from playback import hqp_link
from playback import hqp_load
from playback import hqp_meter
from playback import queue as queue_mod
from playback.base import (Capabilities, OutputRefused, PlaybackStatus, PlayerBackend,
                           ReorderPlan, new_id)
from playback import hqp_ab
from playback import hqp_benchmark
from playback.hqp_benchmark import _building
from playback.hqp_link import (NOT_ANSWERING, QUESTION_WAIT_S, UNFINISHED, Building, Dropped,
                               GaveUp, HqpLink, Item, NotAnswering, Owed, background, through)
from playback.queue import CanonicalQueue, QueueItem, place_behind

logger = logging.getLogger(__name__)


def _notify_notices() -> None:
    from db_pool import db_execute
    db_execute("NOTIFY sautium_notices")


def change_dsp(knobs: Dict[str, Any], whole: bool = False) -> Dict[str, Any]:
    """The one DSP change path — the HQPlayer screen's /config and the
    assistant's DSP tools — on the selected HQPlayer's link, as one intent
    (dsp). Each knob's Set*, in DSP_KNOBS' order, then a <Status/> held on
    the same connection until HQPlayer answers: a build ends there —
    HQPlayer answers a Set* before it builds and falls silent on the command
    after it, or holds the Set*'s own answer — and the next knob goes only
    then. A filter (`filter`, `filter1x`) and a shaper are given by name and
    sent as the index HQPlayer's list gives that name right before its Set*
    (_DspChange._knob): a name it does not list now is refused in words and
    nothing is sent for it. `slot` ("1x" or "nx") with `filter` alone sets
    that one of HQPlayer's two filter slots, the other sent as State reports
    it in the same sequence (B-264). A refused knob is reported in HQPlayer's words
    and the rest still go; a held Status HQPlayer did not answer — a build it did not finish, a
    connection that broke — an output lent meanwhile, and a newer intent that
    supersedes the rest of the change (another DSP change, a switch away:
    SUPERSEDED_BY) end the change there, the knobs after it reported as not
    sent. When HQPlayer builds past BUILDING_AFTER_S the change answers at
    once: what was taken and refused so far, what is still to go, and the
    build; the rest is carried out behind the answer and its outcome rides
    the player status (BuildWatch.report). Built, a change made while
    HQPlayer played resumes the spot it played if HQPlayer came back
    stopped, and leaves one that plays on alone. The spot is read in the
    change's own command sequence, before its first knob, against the
    queue as it is then (_spot_of): an entry the queue does not hold —
    another controller's, or the old queue's while a replace still adds —
    is not ours to resume. Raises OutputHeld or Dropped while the output is
    lent (or its link let go), Building while HQPlayer builds, NotAnswering
    while it answers nothing past a short silence. `whole`: the answer
    waits for the change's end, its builds included — for a caller with no
    person waiting (the put-back after a restart, which reads HQPlayer back
    only then)."""
    return _DspChange(hqp_link.chosen(),
                      {k: v for k, v in knobs.items() if v is not None}).answer(whole)


# The knobs a change names, with the list each name is read from
_NAMED = {"filter": ("filters", "get_filters"), "shaper": ("shapers", "get_shapers")}


class _Unanswered(Exception):
    """A question a DSP change asks between its knobs went unanswered."""


class _DspChange:
    """change_dsp's run: a thread of its own, so the caller can be answered
    the moment a build begins (BuildWatch.waking)."""

    def __init__(self, link: HqpLink, knobs: Dict[str, Any]):
        self.link = link
        # The attachment the change is made in: its outcome is shown there only
        self.attachment = link.attachment
        self.knobs = knobs
        # (queue item, second, queue generation) HQPlayer played when the
        # change began: where it resumes if the change leaves it stopped
        self.spot: Optional[tuple] = None
        # The backend that resume is a start of, still to be carried out while
        # the change lasts (HqpBackend._carry)
        self.resumes: Optional["HqpBackend"] = None
        self.n: Optional[int] = None
        self.applied: Dict[str, Any] = {}
        self.failed: Dict[str, str] = {}
        self.error: Optional[Exception] = None
        self.done = False
        self.ready = threading.Event()
        self.finished = threading.Event()

    def answer(self, whole: bool = False) -> Dict[str, Any]:
        threading.Thread(target=self._run, daemon=True, name="hqp-dsp-change").start()
        (self.finished if whole else self.ready).wait()
        if self.done and self.error is not None:
            raise self.error
        if self.done:
            return {"ok": not self.failed, "applied": dict(self.applied),
                    "failed": dict(self.failed), "building": None, "pending": []}
        return {"ok": None, "applied": dict(self.applied), "failed": dict(self.failed),
                "building": self.link.build.state, "pending": self._pending()}

    def _pending(self) -> list:
        return [k for k in DSP_KNOBS if k in self.knobs
                and k not in self.applied and k not in self.failed]

    def _not_sent(self, why: str) -> None:
        self.failed.update({k: f"not sent: {why}" for k in self._pending()})

    def _run(self) -> None:
        try:
            self._carry_out()
        finally:
            if self.resumes is not None:
                self.resumes._carried()
            self.finished.set()

    def _carry_out(self) -> None:
        from playback.manager import OutputHeld, manager
        link = self.link
        status = None
        try:
            with link.command("dsp", item="dsp_knob") as self.n, link.build.waking(self.ready):
                # Checked under the lock the hold detaches the backend under:
                # a change that passed it is through before a run sends
                # anything — unless the detach went on through a build of
                # the change's own, asked again after each knob
                if manager.held is not None:
                    raise OutputHeld(manager.held)
                # The person's change: a run cut short here owes its put-back
                # no more — written where it happens, not only on the link
                hqp_benchmark.left_by_person(link.host, link.port, "a DSP change came first")
                hqp_ab.left_by_person(link.host, link.port)
                hqp = link.client
                backend = link.attached
                self.spot = self._spot_of(backend, hqp.get_status())
                if self.spot is not None:
                    self.resumes = backend
                    backend._carry()
                try:
                    for knob in DSP_KNOBS:
                        try:
                            one = self._knob(hqp, knob)
                        except _Unanswered as e:
                            self._not_sent(str(e))
                            break
                        if one is None:
                            continue
                        for knob, taken, refusal in hqp.set_knobs(one):
                            if taken is None:
                                self.failed[knob] = refusal
                            else:
                                self.applied.update(taken)
                        status = hqp.get_status(wait=hqp_link.BUILD_LIMIT_S, watched=True)
                        why = (UNFINISHED if status is None and hqp.timed_out
                               else f"HQPlayer did not answer ({hqp.refusal()})" if status is None
                               else str(OutputHeld(manager.held)) if manager.held is not None
                               else None)
                        if why is not None:
                            self._not_sent(why)
                            break
                except (Building, Dropped) as e:
                    # Its own build HQPlayer did not finish, or a newer intent
                    # took over the knobs still to go
                    status = None
                    self._not_sent(str(e))
        except Exception as e:      # the caller's to answer: refused, held, or HQPlayer away
            self.error = e
        finally:
            built = self.ready.is_set()
            self.done = True
            self.ready.set()
        if self.error is not None:
            if built:
                logger.warning("HQPlayer DSP change ended after a build: %s", self.error)
            return
        if built:
            link.build.report(dict(self.applied), dict(self.failed), self.attachment)
        backend = manager.active
        if backend is not None and backend.id == "hqplayer" and backend.link is link:
            backend._rate_event("state", "again")   # the held rate check reads the new setting
        if self.spot is not None and status is not None and status.state == PlaybackState.STOPPED:
            self._resume(*self.spot)

    def _rate_by_hz(self, hqp: HQPlayerClient) -> Optional[Dict[str, Any]]:
        """A rate named in Hz (`rate_in_hz`: the put-back after a restart), sent as the index HQPlayer's list gives
        it here, after the mode: the list moves with no mode moved — 48k DSD, the SDM pack, the device (B-32) — and
        an index read before a restart names another rate after it."""
        rows = hqp.get_rates()
        if rows is None and not hqp.answered:
            raise _Unanswered(f"HQPlayer did not answer ({hqp.refusal()})")
        if rows is None:
            self.failed["rate"] = f"HQPlayer did not list its rates ({hqp.refusal()})"
            return None
        index = next((r["index"] for r in rows if r["rate"] == self.knobs["rate"]), None)
        if index is None:
            hz = self.knobs["rate"]
            self.failed["rate"] = f"HQPlayer does not list {'its Auto rate' if hz == 0 else f'{hz} Hz'} now"
            return None
        return {"rate": index}

    def _knob(self, hqp: HQPlayerClient, knob: str) -> Optional[Dict[str, Any]]:
        """The Set* `knob` asks for, its value as HQPlayer takes it — or None
        when the change does not name it, names what HQPlayer does not list
        now (recorded in `failed`), or names the filter both slots hold
        already (recorded in `applied`: sent, it would only make HQPlayer
        build the same filter again — B-60's second tap). A filter (with its
        1x slot) and a shaper are named, and their index is HQPlayer's list
        read here, in the change's own sequence, after the knobs before them:
        an index is a place in the list of the mode HQPlayer is in, and the
        list moves — PCM and SDM number the same filter differently, and
        HQPlayer 6.2's aclean filters moved 21 others by three. An index the
        screen read when it was drawn named another filter by the time it
        was sent. Raises _Unanswered when HQPlayer answered no list or State
        here: the change ends as at a held Status it did not answer."""
        if knob not in self.knobs:
            return None
        if knob == "rate" and self.knobs.get("rate_in_hz"):
            return self._rate_by_hz(hqp)
        names = _NAMED.get(knob)
        if names is None:
            return {knob: self.knobs[knob]}
        rows = getattr(hqp, names[1])()
        if rows is None and not hqp.answered:
            raise _Unanswered(f"HQPlayer did not answer ({hqp.refusal()})")
        if rows is None:
            self.failed[knob] = f"HQPlayer did not list its {names[0]} ({hqp.refusal()})"
            return None
        index = {r["name"]: r["index"] for r in rows}
        one = {}
        for k in (knob, "filter1x") if knob == "filter" else (knob,):
            if k not in self.knobs:
                continue
            if self.knobs[k] not in index:
                self.failed[knob] = f"HQPlayer does not list {self.knobs[k]} now"
                return None
            one[k] = index[self.knobs[k]]
        if knob == "filter":
            # The slots as HQPlayer reports them set — never State's `filter`,
            # the one its engine still runs for a moment after a pick
            state = hqp.get_state()
            if state is None and not hqp.answered:
                raise _Unanswered(f"HQPlayer did not answer ({hqp.refusal()})")
            slot = self.knobs.get("slot")
            if slot is not None:
                # One slot: HQPlayer has no command for one, so the other goes
                # with it as State reports it here, in this sequence — one its
                # own window set a moment ago stays. An unset 1x is sent as
                # HQPlayer's SDK sends it, `value` alone; what HQPlayer makes
                # of that has not been measured (EVENING-FIX-1 §3.3 item 7).
                if state is None or not state["slots_reported"]:
                    self.failed[knob] = (
                        f"HQPlayer did not report its state ({hqp.refusal()})" if state is None
                        else "HQPlayer does not report its 1x and Nx filters apart, so one cannot be set alone")
                    return None
                if slot == "1x":
                    one = {"filter": state["filterNx"], "filter1x": one["filter"]}
                elif state["filter1x"] >= 0:
                    one["filter1x"] = state["filter1x"]
            if (state is not None and state["slots_reported"] and one["filter"] == state["filterNx"]
                    and one.get("filter1x", state["filter1x"]) == state["filter1x"]):
                self.applied.update(one)
                return None
        return one

    def _spot_of(self, backend: Optional["HqpBackend"], status) -> Optional[tuple]:
        """What HQPlayer plays as the change begins, read in its command
        sequence — a slot of the queue as it is now, named by what its entry
        is (_playing) — with its second and the queue's generation; None
        while it plays nothing of the queue, the output driving it is
        another than `backend`, or it plays only because a queue mutation
        holds the person's Pause or Stop (halt_owed): no resume over it."""
        from playback.manager import manager
        if (status is None or status.state != PlaybackState.PLAYING
                or backend is None or manager.active is not backend
                or backend.halt_owed()):
            return None
        playing = backend._playing(status)
        if playing is None or playing[1] is None or playing[2]:
            return None
        return playing[1], int(status.position), manager.queue.generation

    def _resume(self, entry: QueueItem, position: int, generation: int) -> None:
        """HQPlayer came back stopped from a change made while it played (an
        HQPlayer that stops the transport for a build and never restarts it):
        back to the spot, as an item of the change (resume) — dropped once a
        newer intent supersedes it, or the queue it was made for was
        replaced, or the output is no longer this HQPlayer. Behind the
        change's answer: a build begun meanwhile (the owner's next change) is
        waited out."""
        from playback.manager import manager
        link = self.link
        backend = manager.active
        item = link.item("resume", self.n, queue=manager.queue, generation=generation)

        def needed() -> Optional[str]:
            if manager.active is not backend or getattr(backend, "_link", None) is not link:
                return "the output changed"
            return link.superseded(item)
        # Nobody to raise to: its attempt (the playback trace) holds what went wrong
        if background("playback not resumed after a DSP change",
                      lambda: backend.resume_after_rebuild(item, entry, position),
                      needed=needed, until=lambda: needed() is not None):
            logger.info("resumed playback after a DSP change (at %d s)", position)


def _in_playlist(hqp: HQPlayerClient, uris: list) -> bool:
    """Does HQPlayer's playlist hold every one of `uris`, entries handed to it
    before one of its connections ended — a file handed twice, twice? An add
    that LANDED with its answer lost is there, and must not be added again;
    what a batch had added is there unless HQPlayer restarted. False when the
    playlist can't be read; the link's own refusals end the sequence it
    serves. A request of the caller's command sequence."""
    def entries(of: list) -> Counter:
        return Counter(_token_of(u) or _as_handed_uri(u) for u in of)
    try:
        held = [t.get("uri") or "" for t in (hqp.get_playlist() or [])]
    except (Building, Dropped):
        raise
    except (BrokenPipeError, ConnectionError, OSError):
        return False
    return entries(held) >= entries(uris)


# The verdicts of a start that never sounded through a fault — HQPlayer's,
# its link's or the node's stream: logged as warnings, as rate_refused is
# (B-465). Not one another controller took over or stopped, one that played
# late, or one whose end nothing tells (unknown): those stay info.
_NOT_SOUNDED = frozenset({"not_played", "rejected", "no_fetch", "proxy_error", "unreachable"})


def _poll_interval(failures: int) -> float:
    """Seconds to the next status read: 1 while HQPlayer answers, then 2, 4,
    8, 15. The exponent stops where the cap does: a float power overflows
    past 2**1023, and a night with HQPlayer switched off — a miss every
    ~17 s — got there and killed the poller (OverflowError, 2026-10-04)."""
    return 1.0 if failures <= 0 else min(2.0 ** min(failures, 4), 15.0)


def _add_uris_with_retry(link: HqpLink, uris: list[str], *, clear_first: bool = False,
                         behind: Optional[tuple] = None) -> tuple[list, int]:
    """Append URIs to the HQPlayer playlist, one PlaylistAdd each. MUST be
    called inside a command sequence on `link` (HqpLink.command); its
    refusals — a build, an item superseded, a link let go — end the batch
    there and are raised.

    `playlist_add` returns False (it does not raise) when the control socket
    is down, so a plain `for` loop silently drops tracks while the endpoint
    still reports success — exactly the failure that made a Queue action add
    only the one track that landed before HQPlayer stalled. Here every add
    is accounted for: taken; refused in HQPlayer's words — final, the same
    file is refused again, and its connection stays; or lost with a
    connection that broke — then the playlist is looked at first, since an
    add that LANDED with its answer lost must not be added twice, and it is
    sent once more on a fresh one. A silence ends the batch: every add after
    it would wait out the same silence (a Pi 5 playing a setting it could not
    keep up with answered nothing for minutes, and a queue of 19 took five
    of them to fail). So does an add whose answer HQPlayer owes (HqpLink.owe):
    it is no loss, and nothing is added behind it until it is answered.

    A batch stands on the run of HQPlayer that took its first entry: once
    HQPlayer ended a connection since (HQPlayerClient.losses), its playlist
    is read, and one without what it had taken is a restart's — the batch
    ends there with nothing of it handed over, for HQPlayer to get the queue
    back; added to on, it would be a queue without its first tracks, and a
    start by place another track. `behind`: the hand-over this batch goes on
    with — (losses as it began, the URIs HQPlayer took of it).

    Returns one flag per URI, in order — taken or not — and where the batch
    stopped because HQPlayer did not answer or could not be reached: the
    URIs from that index on were not handed over (len(uris) when none was
    left; a refusal is no such stop — what is False before it was refused).

    `clear_first=True` issues clear=True on the first URI (replace-queue
    semantics), and on each after it until HQPlayer takes one: a file it
    refuses clears nothing, and what follows must not land behind the
    playlist it held. Once one is taken the rest append, so a mid-batch
    reconnect never re-clears already-added tracks.
    """
    taken: list = []
    refused = 0
    unsent = len(uris)
    owed = False
    # HQPlayer's connections ended as the batch's first entry went, and as its
    # playlist was read since: taken before the request, which another thread's
    # may find the connection ended right after
    run, before = behind or (None, [])
    for i, uri in enumerate(uris):
        clear = clear_first and not any(taken)
        ok = answered = False
        result, refusal = None, ""
        for attempt in (1, 2):
            silent = False
            hqp = link.client
            ended = hqp.losses
            try:
                ok = hqp.playlist_add(uri, clear=clear)
                if not ok:
                    # Read now: the playlist check below replaces it.
                    result, refusal = _refusal(hqp)
                    answered, silent, owed = hqp.answered, hqp.timed_out, hqp.kept
            except (Building, Dropped):
                raise
            except NotAnswering as e:
                ok, silent, owed = False, True, isinstance(e, Owed)
                result, refusal = "lost", str(e)
            except (BrokenPipeError, ConnectionError, OSError) as e:
                ok = False
                result, refusal = "refused", str(e)
            if ok or answered or silent:
                break
            if attempt == 1 and not clear and _in_playlist(hqp, [uri]):
                # Its connection broke under it, yet it LANDED: a re-add
                # would DUPLICATE the track — preview URIs are unique, so a
                # present URI means the first add took
                ok = True
                break
        diag.note_add(uri, ok, None if ok else result, "" if ok else refusal)
        taken.append(ok)
        if ok and run is None:
            run = ended
        elif ok and hqp.losses != run:
            run = hqp.losses
            if not _in_playlist(hqp, before + [u for u, t in zip(uris, taken) if t]):
                logger.warning("HQPlayer restarted while it was handed %d tracks — what it had taken "
                               "is gone", len(uris))
                return [False] * len(uris), 0
        if ok:
            continue
        if owed:
            # Owed, not lost (HqpLink.owe): nothing goes behind it
            unsent = i
            break
        logger.warning("playlist_add failed: %s — %s", redact_uri(uri), refusal)
        if not answered:
            # Not a refusal: HQPlayer did not answer, or could not be reached
            unsent = i
            break
        refused += 1
    # Each reason the batch is short is told: the silence that stopped it,
    # and what HQPlayer refused before it
    if unsent < len(uris):
        logger.warning("HQPlayer has not answered an add — %d of %d tracks wait for its answer"
                       if owed else "HQPlayer is not answering — %d of %d tracks were not handed over",
                       len(uris) - unsent, len(uris))
    if refused and _stream_mode():
        logger.warning(
            "HQPlayer refused %d of %d media URLs — an HQPlayer elsewhere "
            "fetches them from us, so that usually means it cannot reach %s:%d (a firewall, or the wrong "
            "LAN address in MEDIA_PROXY_ADVERTISED_HOST / SAUTIUM_HOST_IPS)",
            refused, len(uris), hqp_media_host(), settings.media_proxy_port)
    return taken[:unsent] + [False] * (len(uris) - unsent), unsent


def _refusal(hqp: HQPlayerClient) -> tuple:
    """(result, reason) of the client's latest refusal, as the ledger keeps it."""
    return (hqp.last_error.result if hqp.last_error else None), hqp.refusal()


def _add_one(hqp: HQPlayerClient, uri: str, *, clear: bool = False) -> bool:
    """A PlaylistAdd whose answer is final as it stands (the seamless reorder
    does not retry), kept in the hand-over ledger."""
    ok = hqp.playlist_add(uri, clear=clear)
    result, message = (None, "") if ok else _refusal(hqp)
    diag.note_add(uri, ok, result, message)
    return ok


def _hqp_safe(link: HqpLink, action, command: str) -> Optional[bool]:
    """Run one HQPlayer command (stop / play / clear / remove) of a command
    sequence on `link` tolerantly: nothing is raised but the link's own
    refusals — a build, an item a newer intent superseded, a link let go —
    which end the sequence; a connection it could not have is HQPlayer not
    taking it. Frames a resilient multi-add so a churning control port can't
    abort the whole operation at its stop()/play() bookends before the add
    even runs. Returns whether HQPlayer took it: False, it refused it, logged
    in its words, and a mirror step it did not take leaves its playlist no
    mirror — the caller says so; None, it did not say — a silence, or a
    connection that ended or could not be had — and what it did with it is
    not known (since 2026-12-25). A command that could not be sent is a step
    of the play intent it served — it never reached HQPlayer, so its client
    heard nothing."""
    try:
        hqp = link.client
        if action(hqp):
            return True
        logger.warning("HQPlayer did not take %s: %s", command,
                       diag.redact_text(hqp.refusal()))
        return False if hqp.answered else None
    except (Building, Dropped):
        raise
    except (BrokenPipeError, ConnectionError, OSError) as e:
        attached = link.attached
        if attached is not None:
            attached._refused(command, str(e))
        return None


def _slot_key(item: QueueItem) -> tuple:
    """What a slot is, as the hand-over ledger indexes it (a QueueItem is no
    dict key): the track, the file, and the way this output opens it."""
    src = _way_in(item)
    return (item.track_id, item.media_file_id,
            src.get("path") or src.get("token") or src.get("uri"), src.get("cue_start"))


# Why a slot is a gap when HQPlayer refused its file while it took the rest
# of the batch: it stays one until the next full mirror hands it over again
REFUSED_HERE = "this HQPlayer did not open it"
# What a start waits on (_park) when the slot's stream is still to come, not
# a stream's bytes the budget dropped: no media proxy token is ever this
_PENDING = "\x00pending"


@dataclass(frozen=True, order=True)
class Entry:
    """A place in HQPlayer's playlist, 1-based — never a queue slot: a slot
    HQPlayer does not hold (a gap) has no entry, and the entries after it sit
    that much earlier. One comes from a slot through the layout
    (_Layout.entry), or from what HQPlayer says of its own playlist — the
    entry its status reads, a place in what PlaylistGet listed; only _select
    and _remove hand one to the client."""
    n: int

    def __add__(self, k: int) -> "Entry":
        return Entry(self.n + k)

    @staticmethod
    def read(status) -> Optional["Entry"]:
        """The entry HQPlayer's status names, if it names one."""
        return Entry(status.track_index) if status.track_index >= 1 else None


class _Layout:
    """The queue as this HQPlayer holds it — its slots in order, the gaps
    left out — and the one translation between a queue slot and HQPlayer's
    entry. A slot whose stream (or an owned file's preparation) is still on
    its way is never held, and nothing from the horizon on is: `cut`, the
    slot HQPlayer's playlist ends before (HqpBackend._horizon)."""

    def __init__(self, items: list, gap: Callable[[QueueItem], Optional[str]],
                 cut: Optional[int] = None):
        self.items = items
        self.cut = cut
        self.slots = [s for s, it in enumerate(items, 1)
                      if (cut is None or s < cut) and gap(it) is None
                      and it.opener().get("kind") != "pending"]
        self.handed = [items[s - 1] for s in self.slots]
        self._names: Optional[set] = None

    def names(self, reading: tuple) -> bool:
        """Does a reading name a slot HQPlayer holds (_reads_item)? The names
        are gathered once a layout: a playlist of thousands is asked about
        entry by entry, against a queue as long."""
        if self._names is None:
            self._names = set().union(*map(_names_of, self.handed))
        return not self._names.isdisjoint(_names_read(reading))

    def entry(self, slot: Optional[int]) -> Optional[Entry]:
        """HQPlayer's entry for the queue's `slot`; None for a gap."""
        i = bisect_left(self.slots, slot) if slot is not None else len(self.slots)
        return Entry(i + 1) if i < len(self.slots) and self.slots[i] == slot else None

    def slot(self, entry: Optional[Entry]) -> Optional[int]:
        """The queue's slot at HQPlayer's `entry`; None past its last one."""
        return (self.slots[entry.n - 1]
                if entry is not None and 1 <= entry.n <= len(self.slots) else None)

    def near(self, entry: Entry) -> int:
        """The slot to look for HQPlayer's `entry` from: its own, or the last
        one HQPlayer holds when the entry lies past it (1 for none)."""
        return self.slot(Entry(min(entry.n, len(self.slots)))) or 1

    def held(self, slot: int, by: int = 1) -> Optional[int]:
        """The first slot HQPlayer holds from `slot` on, going `by`."""
        while 1 <= slot <= len(self.items):
            if self.entry(slot) is not None:
                return slot
            slot += by
        return None

    def behind(self, q: int) -> list:
        """The slots HQPlayer holds after the queue's slot `q`, in order."""
        return self.handed[bisect_right(self.slots, q):]

    def before(self, q: int) -> list:
        """The slots HQPlayer holds before the queue's slot `q`, in order."""
        return self.handed[:bisect_left(self.slots, q)]

    def upto(self, q: int) -> int:
        """How many of HQPlayer's entries hold the queue's slots up to `q`,
        `q` included — what goes after slot `q` goes after that many."""
        return bisect_right(self.slots, q)

    def kept(self) -> "_Layout":
        """This layout with every slot's way in as it stands now, held: what
        HQPlayer was handed, for a check made once a rebuild's preamble has
        read the ways in again — written into the queue's items in place."""
        kept = _Layout.__new__(_Layout)
        kept.items, kept.cut, kept.slots = [replace(it) for it in self.items], self.cut, self.slots
        kept.handed = [kept.items[s - 1] for s in self.slots]
        kept._names = None
        return kept


def _select(h: HQPlayerClient, entry: Entry) -> bool:
    """SelectTrack: the one way a place in HQPlayer's playlist reaches it to
    start there — never a queue slot."""
    if not isinstance(entry, Entry):
        raise TypeError(f"SelectTrack takes HQPlayer's entry, not {entry!r}")
    return h.select_track(entry.n)


def _remove(h: HQPlayerClient, entry: Entry) -> bool:
    """PlaylistRemove: the one way a place in HQPlayer's playlist reaches it
    to remove — never a queue slot."""
    if not isinstance(entry, Entry):
        raise TypeError(f"PlaylistRemove takes HQPlayer's entry, not {entry!r}")
    return h.playlist_remove(entry.n)


_TOKEN = re.compile(r"/(?:file|preview)/([^?/#]+)")


def _token_of(uri: str) -> Optional[str]:
    m = _TOKEN.search(uri)
    return m.group(1) if m else None


def _under_contract(uri: str) -> bool:
    """Is `uri` one handed under the media proxy's stream contract
    (streaming.proxy.stream_url)?"""
    from streaming.proxy import under_contract
    return under_contract(uri)


# From what difference between a stream's own length and the length HQPlayer
# reports a take found playing is read as begun at a second
# (HqpBackend._read_found):
# past what the grain of Status's length — unknown below a second — could
# make of a take that plays from its top.
_FOUND_FROM = 1.5


class _Begun:
    """The take a start at a second made of a streamed entry. HQPlayer
    cannot seek in a stream it was told no length of (the stream contract),
    so such a start is the entry opened anew with the media proxy serving
    it from that second — and HQPlayer then counts the take's position and
    length from the stream's first sample. `second` is what the node adds to
    both (HqpBackend.read). The take is the first one read after the start
    went (`sent`) that plays the entry's stream and is newer than the take
    read last before it (`after`); it is this take's readings while HQPlayer
    names that take — its own answers, and the answers in transit that still
    give its position and length under the next entry's URI (_runs_on).
    While it waits for its take, the media proxy holds the second for the
    entry's next opening (MediaProxy.begin_at): the two stand and fall
    together, so whenever that opening comes, its take is read so — and only
    that opening's: `opened` is how many openings of the token the proxy had
    served before the start (MediaProxy.opened); a newer one that carried no
    word (HQPlayer opening the entry again from its top: the start's own
    Play after an opening that failed, read 2026-12-01) is a take of the
    track from its top, and this one is over (served). `length`: the track's
    own length, the slot's — what the take's length reads as (HQPlayer's,
    after an opening from a second, is that stream's for a FLAC but the
    entry's from its add for a DSF or a WAV, read 2026-11-30/12-01). `before`:
    the take such a start made earlier, which HQPlayer may still answer with
    until this one's is read."""

    def __init__(self, token: str, entry: int, second: float, after: Optional[int],
                 before: Optional["_Begun"] = None, *, opened: Optional[int] = None,
                 length: Optional[float] = None):
        self.token, self.second, self.after = token, second, after
        self.before = before
        self.opened, self.track_length = opened, length
        self.sent = False
        self.take: Optional[int] = None
        self.bound = False
        # The take's last own reading, as HQPlayer gave it: its place in the
        # playlist (a queue edit moves it under the take), length, position
        self.index, self.length, self.position = entry, 0.0, 0.0

    def served(self, opened: tuple) -> Optional[bool]:
        """Did the opening HQPlayer reads now carry this take's word —
        `opened` the proxy's (openings, the second the newest began at)? None:
        no opening since the start yet; True for a take an attach found (the
        proxy of a process that served it is gone)."""
        if self.opened is None:
            return True
        count, began = opened
        if count <= self.opened:
            return None
        return began > 0

    def reads(self, status) -> Optional[bool]:
        """Is `status` a reading of this take? None: not now — the start has
        not gone, HQPlayer still answers with what it held before it, or it
        rests stopped on the take; False: no more — it reads a later take."""
        busy = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        uri = status.uri or ""
        token = _token_of(uri) if _under_contract(uri) else None
        serial = status.track_serial
        if not self.bound:
            if not self.sent or not busy:
                return None
            if serial is not None and self.after is not None and serial <= self.after:
                return None
            if token != self.token:
                return None
            self.take, self.bound, self.before = serial, True, None
        elif serial is None:
            # HQPlayer 5 names no take: the entry's own stream, while it plays
            if token != self.token or not busy:
                return False
        elif serial != self.take:
            # In transit: the next entry's URI and take over this take's own
            # track index, length and position running on — nothing else is
            return (busy and serial == self.take + 1 and token != self.token
                    and status.track_index == self.index
                    and status.length == self.length > 0 and status.position >= self.position)
        elif not busy:
            return None
        if status.track_index >= 1:
            self.index = status.track_index
        if status.length > 0:
            self.length = status.length
        self.position = status.position
        return True


def _as_handed_uri(uri: str) -> str:
    """A URI of HQPlayer's playlist in the form it was handed in: HQPlayer
    writes a file's with escapes of its own."""
    path = _uri_file_path(uri)
    return file_path_to_uri(path) if path is not None else uri


def _uris(playlist: list) -> list:
    """What HQPlayer's playlist holds, each URI in the form it was handed in."""
    return [_as_handed_uri(t.get("uri") or "") for t in playlist]


class _Found(NamedTuple):
    """HQPlayer's playlist as a person's Play found it (_uris), and how far
    the node's own repair behind that Play may have come: its first `kept`
    entries stay, the rest go one by one, then `adds` come. Any other
    playlist was made since, and the Play is no word on it (left)."""
    uris: list
    kept: int
    adds: list

    def left(self, uris: list) -> bool:
        rest = uris[self.kept:]
        gone = len(self.uris) - len(rest)
        return uris[:self.kept] == self.uris[:self.kept] and (
            rest == self.adds[:len(rest)] or (gone >= self.kept and rest == self.uris[gone:]))


def _same_entry(a: str, b: str) -> bool:
    """Do two playlist URIs name the same entry — HQPlayer reports a
    file:// URI with its own escapes, a media URL by the host it was given."""
    if a.startswith("file://") and b.startswith("file://"):
        return _uri_file_path(a) == _uri_file_path(b)
    ta, tb = _token_of(a), _token_of(b)
    if ta or tb:
        return ta == tb
    return a == b


def _stream_mode() -> bool:
    """Streams, unless the HQPlayer driven runs on this very machine — as its
    link decided at its last event (HqpLink.here): a mounted share is an
    extra setup on the HQPlayer side for bytes the proxy hands over just the
    same, so it is not a mode. None chosen counts as here, as the Host guard
    says of an unset address."""
    link = hqp_link.selected()
    return link is not None and not link.here


def _as_stream(path: str) -> bool:
    """Is an owned file handed as a stream rather than by its path: every one
    to an HQPlayer elsewhere, and to one on this machine a `.fla` — a FLAC
    under a suffix HQPlayer is not known to open; the proxy says its type."""
    return _stream_mode() or path.lower().endswith(".fla")


def hqp_media_host() -> str:
    """The address HQPlayer is handed inside media URLs — picked for the
    machine it runs on (streaming.media_host), never a fixed advertised
    host: an HQPlayer Embedded box on the LAN cannot reach 127.0.0.1."""
    from streaming.media_host import media_host_for_name
    return media_host_for_name(settings.hqplayer_host)


def answers_the_gate(link: HqpLink, context: Callable[[], dict]) -> bool:
    """The play gate's question to HQPlayer (HqpLink.probe) — of the output
    attached (HqpBackend.reachable), or, with none attached, before one is
    (PlaybackManager._attach_again): whether it answered GetInfo naming a
    product. Busy is raised — a build (Building), a connection taken and
    left unanswered (NotAnswering) — and offline is False. A play intent the
    gate stops here never reaches HQPlayer: an attempt of its own in the
    playback trace, closed at once, `context` its facts."""
    def stopped(why: str) -> None:
        if diag.record_unreachable(f"GetInfo: {why}", context()):
            _notify_notices()
    try:
        why = link.probe()
    except NotAnswering as e:
        stopped(str(e))
        raise
    if why is None:
        return True
    stopped(why)
    return False


def _library_uri(db_path: str) -> str:
    """The file:// URI HQPlayer opens for a stored path — the path itself:
    an HQPlayer handed file:// URIs runs on this machine."""
    return file_path_to_uri(db_path)


def _library_db_path(uri: str) -> Optional[str]:
    """Inverse of `_library_uri`: the stored media_files.file_path behind a
    file:// URI HQPlayer reports — percent-escapes undone (HQPlayer escapes
    brackets in the URIs it returns). None for anything that is not a file."""
    if not uri.startswith("file://"):
        return None
    return uri_to_file_path(uri).replace("\\", "/")


def _uri_file_path(uri: str) -> Optional[str]:
    """The path behind a file:// URI as HQPlayer reports it, escapes undone,
    forward slashes — the identity of a file held in HQPlayer's own library
    (no library-root remap: that path IS where HQPlayer opens it)."""
    if not uri.startswith("file://"):
        return None
    return uri_to_file_path(uri).replace("\\", "/")


# The owned formats an HQPlayer elsewhere is handed as they are. Any other
# (MP3, WAV, AIFF, APE, WavPack, TTA, Ogg) goes as a FLAC of the whole file
# (as_handed); an m4a has a road of its own (streaming.local).
_RAW_STREAMS = frozenset({"FLAC", "DSF", "DFF"})


def as_handed(src: dict) -> dict:
    """An owned file's way in (kind "file") as an HQPlayer is handed it. For
    an HQPlayer on another machine — every file a stream — a file that is no
    FLAC and no DSD is the cut of all of it, [0, its end), from its add on,
    by the road a CUE slice takes (the lane's cut — a FLAC in the transcode
    cache, or a WAV's frames counted and the WAV served as ffmpeg decodes it):
    HQPlayer keeps the reader it picked for an entry at its add (read
    2026-11-30: an MP3 entry fed a FLAC at a later opening ends in 8 ms, "MP3
    stream format changed"), so the entry is from the first what a start at
    a second can be served as by its own bytes — a FLAC for 16- and 24-bit
    PCM, a WAV of the plain layout of 32-bit float samples for a lossy or a
    float source, of 32-bit integers for a 32-bit integer one
    (transcode.cut_path). DSD is never made PCM for it: a DFF goes as it is
    and does not begin at a second (B-192), and so does a DSD WavPack."""
    if src.get("kind") != "file" or src.get("cue_start") is not None or not _stream_mode():
        return src
    from streaming.local import TRANSCODE_FORMATS
    fmt = (src.get("format") or "").upper()
    if not fmt or fmt in _RAW_STREAMS or fmt in TRANSCODE_FORMATS:
        return src
    return {**src, "cue_start": 0.0, "cue_end": None}


def _way_in(item: QueueItem) -> dict:
    """What this HQPlayer opens for a slot, as it is handed it: the slot's
    way in (QueueItem.opener) through as_handed — the one reading of it for
    every word about an owned file here (its URI, its token, its identity in
    the mirror check and in the hand-over ledger), so none reads the file
    where another reads its cut."""
    return as_handed(item.opener())


def _http_served(item: QueueItem) -> bool:
    """Does this slot reach HQPlayer as an http URL rather than a file it
    opens itself? Then HQPlayer's own tags for it are not authoritative (it
    may know the track only as 'HTTP stream') and its playlist URI carries a
    token, not a path."""
    src = _way_in(item)
    if src["kind"] == "proxy":
        return True
    if src["kind"] == "hqp":
        return False
    if src["kind"] != "file":
        return src.get("uri", "").startswith("http")
    if src.get("cue_start") is not None:
        return True
    from streaming.local import TRANSCODE_FORMATS
    if (src.get("format") or "").upper() in TRANSCODE_FORMATS:
        return True
    return _as_stream(src["path"])


def _register_owned(item: QueueItem, proxy) -> str:
    """Register the owned bytes behind `item` with the media proxy and
    return the token /file/ serves them under — a CUE slice as its cut, a
    plain file as itself. Idempotent (the tokens are deterministic), so the
    busy attach calls it for a restored queue and the playlist a running
    HQPlayer still holds resolves again after a backend restart."""
    from streaming.proxy import MIME_BY_FORMAT
    # What this HQPlayer opens: the slot's own file, or the copy its way in
    # names (a streamed track whose copy here is a CUE slice)
    src = _way_in(item)
    container_path = settings.translate_to_local_path(src["path"])
    # A cut is served as what it is made as (transcode.cut_mime); this, its
    # source's own type, is what a cut that goes as it is is served as
    mime = MIME_BY_FORMAT.get((src.get("format") or "").upper(),
                              "application/octet-stream")
    if src.get("cue_start") is not None:
        return proxy.register_file(
            container_path, mime,
            start=src["cue_start"], end=src.get("cue_end"),
            tags={"title": item.title, "artist": item.artist,
                  "album": item.album, "track": item.track_number})
    return proxy.register_file(container_path, mime)


def _slot_identity(uri: str, proxy) -> Optional[tuple]:
    """(db_path, cue_start) behind a URI in HQPlayer's playlist: a file://
    path through the library-root remap, an owned /file/{token} through the
    proxy's registry. None for previews, transcodes and foreign items."""
    if uri.startswith("file://"):
        path = _library_db_path(uri)
        return (path, None) if path else None
    if proxy is not None and "/file/" in uri:
        token = uri.rsplit("/file/", 1)[-1].split("?", 1)[0]
        entry = proxy.file_entry(token)
        if entry is None:
            return None
        return (settings.translate_to_host_path(entry.path), entry.start)
    return None


def _handed(uri: str) -> Optional[tuple]:
    """("track", track_id, media_file_id) for a URI Sautium handed over for a
    track — still the slot's track after the slot was re-bound to another
    copy. HQPlayer reports a file as file://E:/…, so the form it was handed
    in is asked too; an entry with no track (a pass-through, or one
    queue_insert_next re-appended from HQPlayer's own playlist) says nothing."""
    keys = [uri]
    if uri.startswith("file://"):
        keys.append(file_path_to_uri(_uri_file_path(uri)))
    for key in keys:
        e = diag.handover(key)
        if e is not None and (e["track_id"] is not None or e["media_file_id"] is not None):
            return ("track", e["track_id"], e["media_file_id"])
    return None


def _reading(uri: str, proxy, ours: str) -> Optional[tuple]:
    """What a URI names by itself: ("file", path, cue_start) for a file://
    path or an owned /file/ token, ("track", track_id, media_file_id) for a
    /preview/ stream (a phantom's, or an m4a transcoded from its file), and
    ("uri", uri, None) for any other address — another node's media proxy or
    a NAS path among them: a token counts only at `ours`, the address this
    backend hands HQPlayer. None for a token at ours this process does not
    know (a stream of an earlier session): nothing can be said."""
    if uri.startswith("file://"):
        return ("file", _uri_file_path(uri), None)
    token = _token_of(uri)
    if token is None or proxy is None or urlsplit(uri).netloc != ours:
        return ("uri", uri, None)
    if "/file/" in uri:
        entry = proxy.file_entry(token)
        return ("file", settings.translate_to_host_path(entry.path), entry.start) if entry else None
    meta = proxy.preview_meta(token)
    return ("track", meta["track_id"], meta["media_file_id"]) if meta else None


def _names_read(reading: tuple) -> set:
    """The names a reading gives, any of which is a queue item's (_names_of)."""
    kind, a, b = reading
    if kind == "track":
        return {name for name in (("track", a), ("media", b)) if name[1] is not None}
    if kind == "uri":
        return {("uri", _token_of(a) or a)}
    return {("path", a) if b is None else ("cut", a, b)}


def _names_of(item: QueueItem) -> set:
    """What a reading may name this queue item by: its track, by the track's
    UUID or the file a transcode was made from, and the file it opens here —
    a CUE slice by its start, the whole image when the cut failed — or the
    address it was queued as."""
    names = {("track", item.track_id), ("media", item.media_file_id)}
    src = _way_in(item)
    path = src["path"] if src["kind"] in ("file", "hqp") else None
    if src["kind"] == "uri":
        names.add(("uri", _token_of(src["uri"]) or src["uri"]))
        path = _uri_file_path(src["uri"])
    if path is not None:
        names |= {("path", path), ("cut", path, src.get("cue_start"))}
    return names


def _reads_item(reading: tuple, item: QueueItem) -> bool:
    """Is what a reading names this queue item?"""
    return not _names_of(item).isdisjoint(_names_read(reading))


def _entry_in(status, playlist: list) -> Optional["Entry"]:
    """The entry HQPlayer reads as `status` finds it, placed in `playlist` —
    its playlist as PlaylistGet listed it in the same command sequence or
    tick, no edit of the node's between the two: where the URI the Status
    names stands, the nearest its track index where it stands more than
    once. Never by that index alone where a URI names the entry: HQPlayer's
    answers can give an index that lags the entry they name (Desktop 6's
    answers in transit), and an edit counted from a stale index lands on
    another entry — the removal of the one after it taken for the one it
    plays, left in HQPlayer to play untracked (B-502). Where the Status
    names no URI (HQPlayer 5, a raw stream named bare) its index places it;
    one that names no entry, or a URI the playlist does not hold, places
    none."""
    reads = Entry.read(status)
    if reads is None or not status.uri:
        return reads
    found = next((j for j in _outward(reads.n, len(playlist))
                  if _same_entry(playlist[j - 1].get("uri") or "", status.uri)), None)
    return Entry(found) if found is not None else None


def _outward(idx: int, n: int):
    """The slots 1..n, nearest to `idx` first."""
    for d in range(max(idx - 1, n - idx) + 1):
        for j in ((idx - d, idx + d) if d else (idx,)):
            if 1 <= j <= n:
                yield j


def _owned_play_uri(item: QueueItem, host: str) -> str:
    """HQPlayer URI for an owned track.

    A CUE slice always rides the media proxy as a cached FLAC cut — the raw
    path would play the whole disc image; the only fallback is that whole
    image, loudly logged (the fetch lane made the cut before the slot was
    handed: playback.substitute). An m4a (MP4 container: HQPlayer decodes
    neither AAC nor ALAC) is handed as the lane's transcode, a stream of its
    own, and reaches here only as the raw file — streaming off, or the
    transcode failed. Everything else is a file:// URI at the path an
    HQPlayer on this machine opens itself, or /file/{token} on the media
    proxy for one anywhere else and for a `.fla` (_as_stream). `host` is the proxy address HQPlayer
    reaches. Every URL of the media proxy goes under its stream contract:
    told a length, HQPlayer's HTTP reader breaks the stream's end
    (streaming.proxy). A file an HQPlayer elsewhere is not handed as it is
    goes as the cut of all of it (as_handed)."""
    from streaming.proxy import stream_url
    src = _way_in(item)
    db_path, file_format = src["path"], src.get("format")

    def whole_file_uri() -> str:
        """The file itself — for a CUE slice, the raw image (cut failed)."""
        if not _as_stream(db_path):
            return _library_uri(db_path)
        from streaming import service as streaming_service
        from streaming.proxy import MIME_BY_FORMAT
        proxy = streaming_service.ensure_proxy()
        mime = MIME_BY_FORMAT.get((file_format or "").upper(),
                                  "application/octet-stream")
        tok = proxy.register_file(settings.translate_to_local_path(db_path), mime)
        return stream_url(proxy.file_url(tok, host=host))

    if src.get("cue_start") is not None:
        from streaming import service as streaming_service
        from streaming import transcode
        container_path = settings.translate_to_local_path(db_path)
        tags = {"title": item.title, "artist": item.artist,
                "album": item.album, "track": item.track_number}
        try:
            proxy = streaming_service.ensure_proxy()
            # Produce EAGERLY — _uri_for runs OUTSIDE a command sequence by contract,
            # and HQPlayer probes the URI synchronously at ADD time: the cut
            # must exist (a WAV cut's frames be counted) before the command
            # socket ever sees the URL.
            transcode.cut_path(container_path, src["cue_start"], src.get("cue_end"), tags)
        except Exception as e:
            logger.error("the cut [%s, %s) not made — playing the whole file: %s",
                         src.get("cue_start"), src.get("cue_end"), diag.redact_text(str(e)))
            return whole_file_uri()
        return stream_url(proxy.file_url(_register_owned(item, proxy), host=host))

    # An m4a reaches here only where nothing transcodes it (streaming off, or
    # its transcode failed): the lane makes the transcode, in the queue's
    # order, and the slot is handed as that stream (playback.substitute)
    return whole_file_uri()

# -- The HQPlayer output backend ------------------------------------------------

STATE_NAMES = {
    PlaybackState.STOPPED: "stopped",
    PlaybackState.PAUSED: "paused",
    PlaybackState.PLAYING: "playing",
    PlaybackState.STOPREQ: "stopping",
}

# A single status read can stall past the socket timeout — the WSL2→Windows
# hop to HQPlayer routinely does, and container-network blips (DHT announce
# windows) stall it for tens of seconds while the AUDIO stream itself rides
# through on its long-lived connection. Blanking the status tears down the
# whole Now Playing UI mid-music, so the last-known-good status keeps being
# served until this many polls fail in a row (~30 s with the 2,4,8,15 s
# backoff), then "disconnected" is emitted.
STATUS_FAILURE_THRESHOLD = 5
# A silent build after one of these is a start's: the held rate check names
# its setting and source (HqpBackend._long_build)
_START_COMMANDS = frozenset({"Play", "SelectTrack", "Next", "Previous", "Seek"})

# Every N poll ticks: read HQPlayer's playlist and compare against the
# canonical queue (drift canary). One-way mirror per §2.6 — an edit made in
# HQPlayer's own window marks the playlist drifted and is logged; nothing
# reconciles it on its own, and the next play press hands the queue over
# again. What plays is not the canary's to say: every tick checks the entry
# HQPlayer reads (_playing).
DRIFT_CHECK_EVERY = 30

# The node's commands that make HQPlayer take an entry — a start, or a DSP
# setting it may rebuild the transport for: a take that moved with none of
# them sent since the tick before is read against the playlist at that tick
# (_unexplained_take). Any other command moving it costs one read, never a
# wrong verdict.
_TAKES = diag.TRANSPORT | (diag.OWNER_COMMANDS - {"Stop", "Pause", "PlaylistClear"})

# With the meter stream closed, a filter whose start takes seconds keeps
# Status's position standing still until about a second past the output
# delay HQPlayer reports, counted from the take's start — from the start
# itself, or from the meter's close when a start window held it open: the
# clock (_Clock) runs from the start it heard to that delay and this much
# more — a position that stands still after it is a stall
CLOCK_SLACK_S = 2.0

# How far past the time elapsed since the entry before was last read its
# position may have run in an answer that still gives that entry's reading
# under the next one's URI (_runs_on): Status's position and the clock
# step apart by a poll's jitter, never by a second
RUN_ON_SLACK_S = 1.0
# How long, from the first, answers may still give the entry before's reading
# (_runs_on): Desktop's transit lasted two answers within a quarter second;
# a take misjudged once is read as it stands after this
RUN_ON_MAX_S = 2.0


class _Clock:
    """Where the entry HQPlayer plays is while its Status's position stands
    still inside the stretch a filter whose start takes seconds keeps it so:
    one take of one entry (`take`: Status's track_serial and URI), from the
    start the meter heard (`since`) to the longest output delay Status gave
    for the take (ADVANCE_DELAY_S while it gave none) and CLOCK_SLACK_S past
    it (`until`). Inside it the clock runs from where it was last set — by a
    Status position that moved, Status's taking over as soon as it moves, or
    a Seek — and holds while HQPlayer pauses, where the last tick that found
    HQPlayer playing read it: the Pause came after that tick, at most a poll
    later. After `until` it runs no further: a position standing still then
    is a stall, never a listen."""

    def __init__(self, take: tuple, since: float, status: float, delay: Optional[float]):
        self.take = take
        self.since = since                          # the start the meter heard
        self.position, self.at = 0.0, since         # it read `position` at `at`
        self.status = status                        # the Status position it last met
        self.delay = delay                          # the longest output delay Status gave
        self.marked = 0.0                           # the newest Seek it knows of (sent at)
        self.held = False
        self.playing_at = since                     # the last tick that found HQPlayer playing

    @property
    def until(self) -> float:
        return self.since + (self.delay or diag.ADVANCE_DELAY_S) + CLOCK_SLACK_S

    def read(self, at: float) -> float:
        if self.held:
            return self.position
        return self.position + max(min(at, self.until) - self.at, 0.0)

    def set(self, position: float, at: float) -> None:
        self.position, self.at = position, at

    def hold(self, at: float) -> None:
        self.position, self.held = self.read(at), True

    def run(self, at: float) -> None:
        self.at, self.held = at, False


class _Refusal(str):
    """HQPlayer's words for a command it did not take, and the play attempt
    whose step that command was (None: no intent watched it) — the attempt
    whose diagnosis says the same words (refused_attempt)."""
    attempt: Optional[diag.Attempt] = None


def _worded(words: Optional[str], attempt: Optional[diag.Attempt]) -> Optional[str]:
    if words is None:
        return None
    refusal = _Refusal(words)
    refusal.attempt = attempt
    return refusal


@dataclass
class _Passing:
    """A slot the queue let go while HQPlayer reads it (queue_remove): the
    track plays out, the queue already without it, and the node knows it
    for its own until HQPlayer passes that entry — no external edit, and no
    listen cut short (HqpBackend._plays_out). `item` the slot; `head` the
    queue's slots before it as it went — it stands behind the last of them
    still queued (HqpBackend._out_at), and behind it HQPlayer holds the
    queue from there: what an edit, the canary, the repair, a play next and
    a radio count from; `take` its Status's track_serial there (None:
    HQPlayer 5 names none) and `entry` the entry it reads — kept as HQPlayer
    renumbers it (a radio's clear makes it the first), the take naming it
    meanwhile; `read_at` when the removal's own Status was asked for — a
    tick asked before it says nothing of it."""
    item: QueueItem
    head: tuple
    take: Optional[int]
    entry: "Entry"
    read_at: float


class _Read(NamedTuple):
    """What a tail edit's own Status read (HqpBackend._tail_read): the slot
    HQPlayer reads and its entry — or, `out`, the node's own removal
    playing out at that entry, behind `slot` of the queue's slots — the
    take's track_serial, and when that Status was asked for."""
    slot: int
    entry: "Entry"
    out: bool
    take: Optional[int]
    asked: float


class _Listen(NamedTuple):
    """The node's own listen as the last tick that read it found it
    (HqpBackend._note_listen): its queue item, the second handed on, the
    take's track_serial (None: HQPlayer 5 names none), when that tick was
    asked for, whether it was in its last seconds, its entry's length —
    HQPlayer's, else the queue item's; 0 where neither knows it — and
    whether HQPlayer's playlist was the queue's mirror then; whether its
    position moved on that take since it began (the spend's evidence), the
    spot's generation then, HQPlayer's entry it was read at (its place
    in HQPlayer's playlist, 1-based; 0 where the status named none), and
    when that tick's answer came by the wall clock (TrackStatus.at: the
    span an HQPlayer 5's entry plays out in is measured on it, _ended)."""
    item: QueueItem
    second: float
    take: Optional[int]
    at: float
    near_end: bool
    length: float
    in_step: bool
    moved: bool
    spot_gen: int
    entry: int = 0
    wall: Optional[float] = None


class _RefusalReads(NamedTuple):
    """HQPlayer's log read for the other app's refused tracks while the
    takeover's spot stands (HqpBackend._read_refusal_again, ROON-COEX §6.1
    P13): the playlist the reads are over for — a row named its refusal, or
    a second read found none (None before one is) —, the take at the last
    read, the spot's generation they go on under (carried along by the
    person's Seek), the read under way (its token, None between reads), and
    the playlist a first read found no refusal for."""
    final: Optional[list]
    take: Optional[int]
    gen: int
    reading: Optional[object]
    unnamed: Optional[list]


@dataclass
class _Start:
    """A start a play press — or a queue mutation in flight — holds: a Play,
    a tap, Next, Previous or a Seek made while it runs, or a DSP change's
    resume. `item` is its intent — superseded as any start is
    (SUPERSEDED_BY) — `target` its track by identity, never by slot,
    `position` the second it starts at, `following` the queue from the
    target on as it stood (the target removed meanwhile, the next one still
    queued starts), and `held` the spot it spends once HQPlayer takes it.
    `owed`: a Play asking again for the start a queue mutation owes (the
    replace's first track, the rebuild's track at its second) — that start
    goes as the mutation owes it, numbered as the Play. `steps`: a start
    Next or Previous made counting from a mutation's base, by how many slots
    — counted again on the queue as it stands (a "play next" HQPlayer
    refused whole, a removal it refused, left it as it was), and kept by a
    Play or a Seek made after it."""
    item: Item
    target: QueueItem
    position: int
    following: list
    held: Optional[tuple]
    owed: bool = False
    steps: Optional[int] = None


@dataclass(frozen=True)
class _Parked:
    """A start that waits in the node for its stream's bytes (_park): its
    track by identity, the second it starts at, the intent it serves — a
    newer one that supersedes it lets it go — the stream's token, whether
    it goes as a play press: HQPlayer holds the entry in a shape it must be
    handed again in, or was never handed the queue this start is of (a
    start that waits before it takes HQPlayer from another controller:
    _press, queue_replace), and only a hand-over afresh gives it — and
    whether it was asked while another controller held HQPlayer (a takeover
    then is no newer word than it: _taken_over)."""
    item: QueueItem
    second: int
    start: Item
    token: str              # _PENDING: the slot's stream is still to come (slot_ready)
    press: bool = False
    under_another: bool = False


class _Words:
    """A person's play intents held by the work that carries them out at
    its end — a play press, a queue mutation in flight: each start and each
    Pause and Stop, numbered as it came. At the end the newest one no newer
    intent superseded goes."""

    def __init__(self):
        self.starts: list = []
        # The numbers of the Pauses and Stops made meanwhile
        self.halts: list = []
        # The second a Seek gave the newest word when that word was a Pause
        # or a Stop: the spot left takes it
        self.halt_second: Optional[int] = None

    def newest(self) -> Optional[_Start]:
        """The start of the newest intent — by its number, not by when it
        joined: a DSP change's resume joins a press with the change's own."""
        return max(self.starts, key=lambda s: s.item.n) if self.starts else None

    def live(self, link: HqpLink) -> Optional[_Start]:
        """The newest start, unless a newer intent superseded it — every
        older one a newer start superseded already."""
        start = self.newest()
        return start if start is not None and link.superseded(start.item) is None else None

    def halted(self) -> bool:
        """Was a Pause or a Stop the newest word?"""
        start = self.newest()
        return bool(self.halts) and (start is None or max(self.halts) > start.item.n)


class _Press(_Words):
    """A play press under way on a playlist that is no mirror: HQPlayer
    takes the queue afresh once (`item`, its rebuild — superseded only by a
    new queue or a switch away), and at its end the newest start made
    meanwhile goes, unless a newer intent superseded it."""

    def __init__(self, item: Item, generation: int, spot_gen: int, taken_back: bool = False,
                 held_paused: bool = False):
        super().__init__()
        self.item = item
        self.generation = generation
        # The spot's generation when it began: a spot it leaves is put only
        # where no start was taken nor a spot set since
        self.spot_gen = spot_gen
        # Its rebuild's Stop went: HQPlayer is stopped whatever follows
        self.stopped = False
        # What HQPlayer took of it, and its connections ended as it began
        # (_add_uris_with_retry: `behind`)
        self.took: tuple = (0, [])
        # Begun while another controller held HQPlayer (_taken): a Stop the
        # node did not send while its start goes is that controller's
        # (diag.Attempt.taken_back, ROON-COEX §6.2 P6) — and whether it held
        # it paused (its own Stop due: diag.Attempt.held_paused)
        self.taken_back = taken_back
        self.held_paused = held_paused


class _InFlight(_Words):
    """A queue mutation in flight — a replace, a reorder, a re-bind's or the
    reconverge's rebuild, the radio's clear — while it hands HQPlayer its
    playlist: the person's play intents made meanwhile are held as a play
    press holds them, and carried out once the queue stands (queue_start).
    A word names a track, never a slot, among `items` — what HQPlayer is
    handed, the queue's once committed. `stops`: the mutation stops HQPlayer
    (a replace, a rebuild), else it plays on (a seamless reorder, the
    radio's clear). `base`: the track and second the words count from while
    none has made a start — the start the mutation owes when `owes`."""

    def __init__(self, items: list, *, stops: bool, base: Optional[tuple], owes: bool):
        super().__init__()
        self.items = items
        self.stops = stops
        self.base = base
        self.owes = owes
        # A Seek moved the base's second on a mutation that owes no start:
        # the spot it leaves takes it
        self.base_moved = False
        # The Plays and Seeks made with no start to count from (a mutation
        # that leaves HQPlayer playing, or knows no track it stood on), as
        # (number, command, second): none names a track — they act in order
        # once the queue stands
        self.plain: list = []
        # The newest Pause's or Stop's command: sent once the queue stands
        # unless the mutation's own Stop stopped HQPlayer (`stopped`)
        self.halt_command: Optional[str] = None
        self.stopped = False
        # The numbers of the person's words that went on what plays meanwhile
        # — asked before the mutation began, their turn came behind it (_cmd)
        self.went: list = []
        # The numbers of held words that moved the spot the mutation leaves —
        # a Seek of its second, a Next or a Previous at it — and took no start
        self.moved: list = []

    def halted(self) -> bool:
        """Was a Pause or a Stop the newest word — newer than every start and
        every word that names no track?"""
        if not self.halts:
            return False
        start = self.newest()
        return max(self.halts) > max([start.item.n if start is not None else 0]
                                     + [n for n, _, _ in self.plain])

    def leading(self) -> Optional[_Start]:
        """The newest start, unless a word that names no track came after it
        — one held, or one that went on what plays meanwhile: a start a newer
        word superseded takes no more words. A tap that waited its turn while
        a Play or a Seek was made on what played yielded to them, and the
        words after count from what played."""
        start = self.newest()
        if start is not None and any(n > start.item.n for n in
                                     [n for n, _, _ in self.plain] + self.went):
            return None
        return start

    def yielded(self, n: int) -> bool:
        """Has a word newer than a start numbered `n` come already — held
        (a start, a Pause or a Stop, a word that names no track) or gone on
        what plays? A tap that waited its turn meanwhile yields to it: held
        now, it would lead the words after, or leave the spot, on a track
        the person moved on from."""
        return any(m > n for m in [w[0] for w in self.plain] + self.halts + self.went + self.moved
                   + [s.item.n for s in self.starts])

    def index(self, item: QueueItem) -> Optional[int]:
        """`item`'s place (1-based) among what HQPlayer is handed."""
        return next((i for i, it in enumerate(self.items, 1) if it is item), None)


# _Press's first step found HQPlayer's playlist the queue's again: no rebuild
_IN_STEP = object()

# What a mirror is lost through that the reconverge mends by itself: HQPlayer
# gets the queue at its next answer, once no start is on its way into it
_GETS_IT_BACK = ("silence", "restart", "owed", "behind")


class HqpBackend(PlayerBackend):
    """HQPlayer output: the selected HQPlayer, driven through its link
    (playback.hqp_link), taken once at construction. Status acquisition = 1 s
    poll, asked on the link's one connection like every other request — the
    control protocol cannot push; documented boundary exception to the
    no-polling rule (HARDWARE-TIERS §2.6). The canonical queue is mirrored
    one-way INTO HQPlayer's native playlist via the queue_* hooks."""

    id = "hqplayer"
    holds_words = True
    # What the play-intent gate tells the user when reachable() says no.
    offline_hint = ("start HQPlayer, or pick another output in Settings → "
                    "Audio output (an HQPlayer Embedded in trial mode stops "
                    "every 30 minutes and must be restarted)")

    def __init__(self, emit, queue: CanonicalQueue):
        super().__init__(emit)
        self._link: HqpLink = hqp_link.chosen()
        self._queue = queue
        self._endpoint_row: dict = {}
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._failures = 0
        # Silences past a build HQPlayer did not finish: no failures, but the
        # poller backs off on them all the same
        self._silent_misses = 0
        # The connections HQPlayer had ended (the link's client) when the
        # poller last had an answer — at the start, the link's last answer
        # (losses_seen), read by the attachment before: one more since is
        # HQPlayer back — a restart drops the connection — never a reconnect
        # of our own. As the attach began to hand it the queue, where it did
        self._losses: Optional[int] = None
        # HQPlayer restarted: every status says so (`restarted`) until one is
        # said with HQPlayer sounding or holding a track, or stopped with the
        # queue handed back — no one's stop of the listen, and no end of the
        # queue's (B-286)
        self._restarted = False
        # What HQPlayer's playlist is to the canonical queue:
        #   "step"  its mirror;
        #   "tail"  its mirror from the entry it reads to its end, the part
        #           before differing — what follows goes to HQPlayer, a
        #           person's next action that picks a slot rebuilds it;
        #   "lost"  the queue took what the node has not handed HQPlayer —
        #           a silence, or a start on its way that a hand-over would
        #           stop (`_lost_by`): HQPlayer gets the queue at its next
        #           answer that lets it (_reconverge, once per loss); through
        #           a refusal of everything, the next play press tries again;
        #   "drift" what HQPlayer's list was read to be, edited outside this
        #           node, or a mirror step HQPlayer refused: never reconciled
        #           on its own — the play press re-mirrors.
        # Its entry names our slot through the layout only "in step";
        # elsewhere what the entry it reads is does (_playing).
        self._mirror = "step"
        self._lost_by: Optional[str] = None
        # What the mirror was when it was lost: only a tail mirror's playlist
        # holds HQPlayer's own entries beside ours, and only a drift's is the
        # person's own — lost amid the repair behind a Play, and by no word
        # that hands HQPlayer a list of the node's own (_follow_queue)
        self._lost_from = "step"
        # HQPlayer is to get the queue back at its next answer, and as whose
        # word: "loss", the node's own, made by a loss through a silence or an
        # owed add; "press", a person's Play's still to carry out — it repairs
        # a drift too, and takes out what another put there (_repair_tail).
        # None once a hand-over of the queue went (its outcome says what is
        # next), a play press takes it on, or HQPlayer holds a drifted
        # playlist made since the Play: it is no word on that one (_found).
        # One owner at a time: a press under way, else the mutations whose
        # words and starts are still to be carried out, or a DSP change's
        # resume (_carrying, under _press_lock: queue_start, the threads it
        # leaves, _DspChange), else a start on its way into a stopped HQPlayer
        # (_start_on_its_way), else the reconverge (_follow_queue asks).
        # Under _mirror_lock
        self._reconverge_due: Optional[str] = None
        # What the Play still to carry out found HQPlayer holding; and the
        # playlist as last judged (_judge_mirror) or read behind a Play
        self._found = _Found([], 0, [])
        self._listed: list = []
        self._carrying = 0
        self._left_to_carry = False     # a reconverge left it to them: their end asks for it (_carried)
        self._reconverging = False      # one reconverge at a time (_start_reconverge)
        self._reconverge_lock = threading.Lock()
        # The losses so far (a play press holding the queue meanwhile none)
        self.mirror_losses = 0
        # Every change of the mirror's state goes under this lock and counts
        # (_move_mirror): a verdict read at one count is never applied over a
        # change made since — the canary's stale "in step" undid a loss
        self._mirror_lock = threading.Lock()
        self._mirror_moves = 0
        self._drift_logged = False
        # The entry not ours (its URI, the queue's version) the canary last
        # judged at once (_foreign_in_step)
        self._foreign_judged: Optional[tuple] = None
        # When the node last sent a command HQPlayer took that makes it take
        # an entry (_TAKES), by the clock the poller's reads are stamped on;
        # and a take that moved without one, read at every tick until the
        # canary judged it (_unexplained_take)
        self._took_at = 0.0
        self._take_unread = False
        # The node's own listen as the last tick that read it found it
        # (_Listen) while HQPlayer played or paused a slot of ours; and when
        # the node last sent a Stop HQPlayer took, and a command that moves
        # its transport (diag.TRANSPORT, a Seek): another controller taking
        # HQPlayer after that reading, with neither of the node's between,
        # cut the listen there (_note_listen) — one of them ended it
        # (_ended). The poller's alone
        self._listen: Optional[_Listen] = None
        self._stopped_at = 0.0
        self._moved_at = 0.0
        # The queue item whose listen another controller cut (_note_listen):
        # the play tracker holds that listen — a takeover is a pause for it
        # (ROON-COEX F6) — until HQPlayer plays or pauses an entry of ours
        # again, or the item leaves the queue (_listen_held). The poller's alone
        self._cut: Optional[QueueItem] = None
        # A takeover's verdict left the spot — its cut listen's, or the slot
        # after a track that had played out (_takeover_spot) — and HQPlayer has
        # played or paused no entry of ours since: a playlist it rests on
        # meanwhile is that controller's, whatever the spot names
        # (_rests_on_another, _step). And the id of the event of a takeover
        # that left a spot, a start that waited among them (_taken_over), and
        # of a take-back the other controller stopped, as (its attempt's id,
        # the event's, minted at its verdict): what the status says while
        # their state stands (_output_event). The poller's alone to write
        self._takeover = False
        self._took_event: Optional[int] = None
        self._stopped_event: Optional[tuple] = None
        # Whether the playlist the canary last read holds an entry the node
        # never gave HQPlayer (_judge_mirror): another controller's — until it
        # is the queue's again or empty, whatever the queue takes meanwhile.
        # The poller's to write; a press reads it while the mirror drifts (_step)
        self._edited = False
        # Whether HQPlayer still holds a playlist not ours that the attach
        # found (_mirror_on_attach): nothing in it was put there by this node,
        # not even an entry the queue names too (_rests_on_another)
        self._found_theirs = False
        # Whether the last tick that gave a verdict found HQPlayer playing or
        # pausing an entry not ours — another controller holding it — whatever
        # the status presents meanwhile, and when that tick was asked for: the
        # poller's alone to write; and when the node last cleared HQPlayer's
        # playlist itself (a new queue's hand-over, a press's rebuild), which
        # ends such a hold read before it (_taken); and whether it found it
        # paused there: the other controller's own Stop follows its Pause
        # (Roon's, 5 s after it: ROON-COEX §10.2 A3, §12.1)
        self._held_by_another = False
        self._held_paused = False
        self._held_read_at = 0.0
        # Whether that tick found HQPlayer stopped: a playlist not ours is
        # not ours to add to then, whatever entry it rests on (_rests_on_another)
        self._held_stopped = False
        self._cleared_at = 0.0
        # The queue item that tick found HQPlayer reading, or resting at a
        # spot on (None: nothing of ours) — the poller's own reading again,
        # never the status's item: a start that waits for its stream names
        # the slot it waits on (_rests_on_another)
        self._read_ours: Optional[QueueItem] = None
        # Every URI this attachment handed HQPlayer since its last full mirror
        # (a clear: what it held before is gone): an entry it reads that is
        # one of them is ours at a switch away (_reads_any)
        self._given: set = set()
        # The words held while a queue mutation hands HQPlayer its playlist
        # (_InFlight): set as its hand-over begins, let go as the mutation
        # ends (mutation); under _press_lock
        self._inflight: Optional[_InFlight] = None
        # The number of a Pause or a Stop a queue mutation held, until it
        # went (halt_owed); under _press_lock
        self._halt_n: Optional[int] = None
        # The last verdict of _playing, by (the URI HQPlayer names, its
        # entry, the slot the layout gives it, the queue's version, playing or
        # paused or neither): a foreign entry played for an hour is looked
        # for in the queue once, not every second.
        self._verdict: Optional[tuple] = None
        # Lost sight of HQPlayer (a dropped socket, failed polls): its
        # playlist is read on the first answer, and the flag stays raised
        # until that read succeeds, so one failed PlaylistGet right after a
        # restart cannot let an empty playlist pass as an external edit.
        self._verify_mirror = False
        # Whether what made that read due may have been a restart (_verify_return)
        self._return_may_be_restart = False
        self._verify_lock = threading.Lock()
        self._gone = False
        # The proxy address HQPlayer reaches, fixed per attach: a DNS + route
        # lookup once, not per queued item.
        self._url_host = hqp_media_host()
        # (queue item, second) the next play press starts at: after an output
        # switch that found HQPlayer stopped (resume_at), or once HQPlayer
        # took the queue afresh while not playing (_converge_mirror,
        # _rebuild) — a paused HQPlayer is left stopped there, never played
        # to be paused again. It names the item, not a slot (_spot_at): an
        # insert or a removal before it moves its index, an append after it
        # nothing, and it goes with its item — the queue keeps item objects
        # through a reorder, a re-bind and a radio clear. A start taken
        # erases it; a command refused, as busy or by HQPlayer, leaves it.
        self._spot: Optional[tuple] = None
        self._spot_lock = threading.Lock()
        # The take a start at a second made of a streamed entry (_Begun) and
        # the take HQPlayer named last (read)
        self._begun: Optional[_Begun] = None
        self._begun_lock = threading.Lock()
        self._take_seen: Optional[int] = None
        # A seek made while HQPlayer rests paused on a streamed entry: (the
        # take, its token, the second). Nothing is sent while it rests, and
        # the Play that resumes opens the entry anew from that second
        # (_owed_on); till then the paused take reads there
        self._owed: Optional[tuple] = None
        # This node's last start HQPlayer took, until a status names its
        # entry playing: (the entry, its stream's token or None, the take
        # read last before it) — a Seek made while HQPlayer still opens it
        # moves the second that start begins at (_seek_on)
        self._aim: Optional[tuple] = None
        # What the media proxy answered a start's preparation: (token, the
        # second asked, the second its stream truly begins at)
        self._true_second: Optional[tuple] = None
        # A start of a streamed slot that stopped a paused HQPlayer first
        # (_start_on): (the slot's item, its second) until HQPlayer plays it
        # or the start is over — stopped inside it, the slot is loading
        self._restart: Optional[tuple] = None
        # A start of a streamed slot whose bytes are out of the media proxy's
        # RAM, or whose stream is still to come: it waits here for them,
        # never on HQPlayer's control thread (_park, _land)
        self._parked: Optional[_Parked] = None
        # The horizon: the first slot after the one HQPlayer was handed the
        # queue from whose stream (or an owned file's preparation) was still
        # on its way — HQPlayer's playlist ends before it, and nothing of the
        # queue from it on is HQPlayer's until it lands, when what follows it
        # up to the next such slot is appended (_extend_horizon). An item,
        # not a slot: an edit before it moves its index. None: HQPlayer holds
        # the queue to its end. Set by every full mirror (_place_horizon) and
        # every edit that changes what lies behind the playing slot.
        self._horizon: Optional[QueueItem] = None
        self._horizon_removed: Optional[int] = None     # the slot it stood at (queue_remove)
        self._extending = False                         # the safety net's extension runs
        # Slots whose stream (or preparation) came after HQPlayer was handed
        # the queue past them — behind the playhead, or before the horizon:
        # HQPlayer does not hold them, so neither does the layout, until the
        # next full mirror (stream_arriving). Never a gap: nothing is wrong
        # with them, and a tap there hands HQPlayer the queue from it.
        self._late: list = []
        self._late_lock = threading.Lock()      # the lane marks, a full mirror resets
        # The streams whose bytes landed in another shape than HQPlayer was
        # handed them in, where no repair could hand them again in place: the
        # next hand-over that reads the playlist does (_first_reshaped)
        self._reshaped: set = set()
        # Moves on with every spot set and every start taken: a start that
        # did not go puts its spot back only if nothing moved it since it was
        # owed (_put_back)
        self._spot_gen = 0
        # A start HQPlayer answered nothing to past the build limit, given up
        # on: (its track, the spot's generation then), judged at HQPlayer's
        # next answer (_judge_start)
        self._unjudged: Optional[tuple] = None
        # The spot's generation the rest rule left it at (_rests_on_its_start),
        # a restart (_keep_the_place) or a press that failed (_put_back) —
        # carried along by a move of the person's: _step, seek — and when, and
        # whether the take HQPlayer plays was made by a command of the node's
        # (None: no take seen to move yet): HQPlayer playing another entry of
        # ours on a take no command of the node's made since spends it
        # (_spot_played)
        self._rest_gen, self._rest_left = -1, 0.0
        self._take_by_node: Optional[bool] = None
        # The take HQPlayer 6 named at its last answer — kept through a
        # silence and a restart, and from the attachment before (its link's:
        # a re-attach while HQPlayer is away counts its return from it) — and
        # the one it named before a return: counting on from it, HQPlayer did
        # not restart, whatever it holds (_judge_mirror). The poller's alone
        self._serial_seen: Optional[int] = self._link.serial_seen
        self._serial_before_return: Optional[int] = None
        # HQPlayer's own word at a return that it restarted while away — its
        # take counted afresh at the return's answer — said on the first
        # answer said after it alone (`afresh`), the word an open stop kept
        # through the silence is judged by (tracker, B-356)
        self._restart_told = False
        # Another controller's track HQPlayer refused at F7's verdict, as its
        # log named it (ROON-COEX §6.1 P7): (its attempt's id, the node's
        # sentence, the spot's generation it was read under, the playlist it
        # was read on, the setting it names: diag.other_cause) — said beside
        # the takeover's spot while that spot stands (_status)
        self._other_refused: Optional[tuple] = None
        self._verdict_playlist: list = []
        # Where HQPlayer's log was read for the other app's refused tracks
        # under the takeover's spot (_RefusalReads, _read_refusal_again, §6.1
        # P13). Under _spot_lock
        self._refusal_read: Optional[_RefusalReads] = None
        # A start HQPlayer did not play whose close met a reading that says
        # nothing yet (no entry named, a stop under way): (its attempt, its
        # track, its second), judged at the next reading that says it
        # (_judge_rest). The poller's alone
        self._rest_due: Optional[tuple] = None
        # HQPlayer was found stopped at the attach (its queue mirrored), so
        # the slot an output switch keeps is a spot (resume_at)
        self._stopped_at_attach = False
        # The play press under way (_press): every play intent made meanwhile
        # is one of its starts, the newest one going at its end
        self._pressed: Optional[_Press] = None
        self._press_lock = threading.Lock()
        # Which attachment of the link this backend is (HqpLink.attach): a DSP
        # change's outcome is shown only to the attachment it was made in
        self._attachment: Optional[int] = None
        # The latest status emitted: what the poller says again, with the
        # build, while HQPlayer is building and answers nothing.
        self._last_tick: Optional[PlaybackStatus] = None
        # The latest status said (_say) — a tick, a silence, a disconnection —
        # and whether it said a start under way: the poller's alone
        self._said: Optional[PlaybackStatus] = None
        self._said_starting = False
        # A long build HQPlayer went away in: its word, said with the next
        # status (BENCH-GUARD-1 C4d), then gone
        self._build_lost: Optional[dict] = None
        # The silent build said long here, and its word: (its `since`, the facts)
        self._long_said: Optional[tuple] = None
        # The position on the clock of the take HQPlayer plays (_clocked):
        # the poller's alone; and this node's newest Seek HQPlayer took, as
        # (second, sent at, the attempt whose start sent it — None for the
        # person's own), which it reads (_on_outcome)
        self._clock: Optional[_Clock] = None
        self._seek_mark: Optional[tuple] = None
        # The take the last tick read, (track_serial, URI), when the tick
        # before it was asked for — the take began after that — and when the
        # first tick that read it was (_clocked)
        self._take: tuple = (None, 0.0, 0.0)
        self._take_read = 0.0
        # The last answer whose position and length were its own entry's, as
        # (track index, URI, position, length, track_serial, read at) — what an
        # answer that moved on runs on from (_runs_on), and when the first
        # answer that ran on from it was read: the poller's alone
        self._own: Optional[tuple] = None
        self._run_on_since: Optional[float] = None
        # The node's own removal of the slot HQPlayer reads, which plays out
        # (queue_remove): _Passing, until HQPlayer passes that entry — set by
        # a removal, let go by the poller or a full hand-over, under its lock
        self._passing: Optional[_Passing] = None
        self._passing_lock = threading.Lock()
        # The play intent being watched (playback.hqp_diagnostics), and the
        # ones an intent superseded or the owner ended, waiting for the
        # poller to judge them.
        self._attempt: Optional[diag.Attempt] = None
        self._closing: list = []
        self._att_lock = threading.Lock()
        # The meter's number for this backend's attachment (HqpMeter.attach):
        # an attempt's start window names it, so a window opened after a
        # detach holds no later attachment's socket open
        self._meter_attachment = 0
        # The intent each thread is carrying out: two can overlap (a Next
        # pressed while a replace still adds), and each one's commands are its
        # own steps — never the owner ending the other.
        self._local = threading.local()
        self._last_closed: Optional[diag.Attempt] = None
        # The queue's track the last status that named one read: its place in
        # HQPlayer's playlist is another after an edit (_here)
        self._last_read: Optional[QueueItem] = None
        # The tick before this one, as (status, playing): HQPlayer's own
        # advance is told by the two (_advance); and when it was asked for
        self._before: Optional[tuple] = None
        self._before_at = 0.0
        # A start HQPlayer may still be making though no attempt watches it, as
        # an attempt's target (what it goes to, None where not known): one whose
        # window ran out unheard — HQPlayer 5 builds past it, and names no take
        # to tell by — or its own move past the end of an entry with another
        # after it. Until HQPlayer plays or pauses again, or was restarted
        # (_start_on_its_way)
        self._unheard: Optional[tuple] = None
        # HQPlayer's own advance a radio's clear read before any tick did
        # (_heads_for): the item it played, which that clear took from the
        # queue, and the one it moves on to, which the radio kept
        self._went_on: Optional[tuple] = None
        # The entry the reconverge found HQPlayer on with no place in the
        # queue to go on from (_stands): it stays due till HQPlayer leaves it
        self._stands_on: Optional[tuple] = None
        # The latest status HQPlayer answered the poller, as (status, its
        # state's name), kept under _att_lock the moment it is in — while
        # `_before` waits for its tick's end: what an attempt watched from
        # then on knows HQPlayer held before its first command (_watch)
        self._asked: Optional[tuple] = None
        # The rate check this backend holds for the queue it plays
        # (hqp_rate_check), the notice's source: what an event asks the next
        # tick to read — "state", "lists", or nothing but judging again —
        # None while nothing is due (the attach asks both), and how many
        # events were raised, so that one raised while its questions are
        # asked stays due; the State and the lists it last read, and what a
        # tick read with the queue generation it was read for, waiting for a
        # tick's judgement — kept over a tick that ends before it; whether
        # HQPlayer refused one of the lists at the last read (the check
        # parked), and whether that park's first play of a slot of ours has
        # asked again; the check, its generation and the slot it was judged
        # from; the notice's onset and what the notices channel serves
        self._rate_lock = threading.Lock()
        self._rate_due: Optional[set] = {"state", "lists"}
        self._rate_events = 0
        self._rate_reads: Optional[tuple] = None
        # This machine's HQPlayer's settings.xml as read when the lists were
        # (hqp_library.local_engine, one object a version of the file)
        self._rate_settings = None
        self._rate_pending: Optional[tuple] = None
        self._rate_refused = False
        self._rate_woken = False
        self._rate_check: Optional[hqp_rate_check.Check] = None
        self._rate_gen: Optional[int] = None
        self._rate_slot: Optional[int] = None
        self._rate_onset: Optional[tuple] = None
        # The source rates a "may" of the check named that HQPlayer was heard
        # playing, by the setting (Check.key) and engine they were heard at
        self._rate_heard: Dict[tuple, frozenset] = {}
        # The take of the slot a "may" names (queue, slot, setting,
        # track_serial), the position its first status read and when that
        # status was asked: its first second counts from there, and a Seek
        # sent after it starts the take anew
        self._rate_take: Optional[tuple] = None
        self._rate_served: Optional[dict] = None
        self._info: dict = {}
        # When a listen leaves a DSP sample (playback.hqp_load).
        self._sampler = hqp_load.Sampler()
        # Set by shutdown: from then on no command of this instance reaches
        # HQPlayer (_check_attached, under the command lock), and no poller
        # starts (start, under _life).
        self._detached = False
        self._life = threading.Lock()
        # A cut-short benchmark run is put back once HQPlayer answers: at the
        # attach if GetInfo did, else at the first status that does
        self._recover_due = False
        # What HQPlayer says of itself is asked with the poller's first
        # answer when the attach could not ask it (a build)
        self._info_due = False
        # HQPlayer's active configuration profile by name (None: none, or it
        # answers neither ConfigurationGet nor ConfigurationList — HQPlayer 5,
        # Embedded's older builds), asked after the poller's first answer
        # after the attach and again after an event that may have changed it:
        # HQPlayer back (a profile load restarts Embedded's daemon), and what
        # its Status says it runs (`_active_seen`: mode, filter, shaper, rate)
        # moving. A profile that changes none of those (only the output
        # device) waits for the next such event. Only shown.
        self._configuration: Optional[str] = None
        self._configuration_due = True
        self._active_seen: Optional[tuple] = None
        # Whether its last read was answered: one that answered neither call
        # is asked again only when HQPlayer comes back (another build may)
        self._configuration_answers = True
        self._configuration_silences = 0

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        link = self._link
        # Attached: the Stop a switch away owed HQPlayer is superseded
        self._attachment = link.attach(self)
        if link.state == "closed":
            return              # the node is stopping (hqp_link.close_all): nothing to start
        owed = link.owed
        if owed is not None:
            # An add HQPlayer owes since an attachment before this one: no
            # mirror, and nothing handed to it, until it answers
            self.owes(owed)
        # HQPlayer builds and answers nothing: no question is put to it now —
        # each would wait out its timeout — and what it holds is read once
        # it answers (the poller's mirror check), never replaced in its
        # silence. GetInfo then comes with its first answer.
        building = link.build.silent() is not None
        if not building:
            try:
                with link.asking() as hqp:
                    self._info = hqp.get_info(wait=QUESTION_WAIT_S) or {}
            except Building:
                building = True
            except (BrokenPipeError, ConnectionError, OSError) as e:
                logger.info("HQPlayer GetInfo at attach failed: %s", e)
        if self._detached:
            return              # switched away while the attach waited on HQPlayer
        self._note_info()
        if self._info:
            self._recover()
        else:
            self._recover_due = True
            self._info_due = building
        if building:
            self._verify_return()
        else:
            self._stopped_at_attach = self._mirror_on_attach()
        self._library_check(answered=bool(self._info))
        with self._life:
            # shutdown() detaches under this lock: past it, a poller started
            # here is one it stops — never one nothing stops
            if self._detached:
                return
            # Where its meter stream lives: the control port + 1 (Signalyst's
            # SDK). Opened only while a page has the meter open or a play
            # attempt's start window wants it (_watch, _advance); each run of
            # frames it shows wakes the poller
            self._meter_attachment = hqp_meter.meter.attach(link.host, link.port + 1, self._sound_began)
            seen = link.losses_seen
            if seen is not None or self._losses is None:
                self._losses = link.client.losses if seen is None else seen
            self._running = True
            self._thread = threading.Thread(target=self._poll_loop, daemon=True,
                                            name="hqp-status-poller")
            self._thread.start()
        logger.info("HQPlayer status poller started")

    def _mirror_on_attach(self) -> bool:
        """Output switch with a live queue (§2.6): HQPlayer becomes the
        mirror of the canonical queue — afresh, no autoplay, the user presses
        play; what it refuses of it follows the mirror's rules (_remirror).
        Without this the switch left HQPlayer's playlist empty and the play
        button dead. Skipped while HQPlayer is actively PLAYING/PAUSED (a
        backend restart mid-listening — clearing would cut live audio): its
        playlist is judged instead (_judge_at_attach), the node's own only
        where it is entry by entry what the node left. Stopped, it is read
        first, and one that holds an entry this node never gave it
        (_left_here) is somebody's own list, put together in HQPlayer's
        window or by another controller: nothing is sent, the mirror drifts
        as at a return, and the person's first Play takes HQPlayer. An empty
        one, and the node's own — an older queue's too — takes the queue.
        One that leaves the Status unanswered, or builds meanwhile, is left
        to the poller's mirror check at its first answer, as at an attach
        during a build — never cleared into its silence; its playlist
        unanswered, the mirror is lost until that check. Runs
        off any queue mutation: the output change and the play gate take the
        queue lock before the attach. Returns whether HQPlayer was found stopped, the
        slot the queue stands at a spot then (resume_at): it took the queue,
        or takes it once it answers an add it owes, or at that Play."""
        if self._adopt_hqp_playlist() or not len(self._queue):
            return False
        try:
            with self._link.asking() as hqp:
                st = hqp.get_status(wait=QUESTION_WAIT_S)
        except Building:
            st = None
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.info("HQPlayer's Status at attach: %s", e)
            st = None
        if st is None or not st.state.known:
            self._verify_return()
            return False
        if st.state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            self._register_serving()
            self._read_found(st)
            self._judge_at_attach(st)
            return False
        try:
            with self._link.asking() as hqp:
                playlist = hqp.get_playlist()
                read = hqp.last_error is None
        except Building:
            read = False
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.info("HQPlayer's playlist at attach: %s", e)
            read = False
        if not read:
            # Whose it is is not known: no word of the queue's goes to it, and
            # a Play takes HQPlayer whole, till an answer is judged as a return's
            self._verify_return()
            self.lose_mirror("HQPlayer's playlist was not read at the attach")
            return True
        if playlist:
            # The queue's own streams are known by their tokens then, and
            # play from HQPlayer's window too
            self._register_serving()
        if not self._left_here(playlist):
            self._found_theirs = self._edited = True
            self._drifted(f"HQPlayer rests on a playlist of {len(playlist)} that Sautium did not "
                          "put there: left as it is until a Play here")
            # Play starts the queue, never what HQPlayer rests on: the queue's
            # first slot, unless the output before stood on another (resume_at)
            self._set_spot(self._queue.item_at(1), 0)
            return True
        # What the attachments before this left there is this one's too, till
        # the clear is taken (_cleared): an add that never landed leaves it
        self._given.update(_as_handed_uri(t.get("uri") or "") for t in playlist)
        self._losses = self._link.client.losses     # a restart from here on is read as one
        try:
            self._remirror()
            return True             # what it did not get of it, it gets at its next answer
        except Building:
            self._verify_return()
        except Owed:
            # Found stopped: its slot is the spot, the queue goes to it once it
            # answers the add it owes
            return True
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.warning("canonical mirror on attach failed: %s", e)
        return False

    def _left_here(self, playlist: list) -> bool:
        """Is what a stopped HQPlayer holds at the attach this node's to
        replace: nothing, or nothing but entries it gave? By itself an entry
        is known as a stream at this node's media proxy (of any session: no
        one else hands that address), a file of the queue's at an address the
        node had before (its token is made under this node's secret), or one
        the attachments before this left there (HqpLink.left: the queue was
        replaced while another output played). A file the queue names, held
        here or a gap, may as well be the person's own choice from the same
        library: it counts where the list starts as the queue does or ends as
        the queue ends — so does all a mirror leaves: whole, short of what
        the queue took since, or a tail behind entries of before. A file
        handed before this process began that the queue names no more is
        theirs."""
        from streaming import service as streaming_service
        layout, proxy = self._layout(), streaming_service.get_proxy()

        def known(uri: str) -> bool:
            return (self._from_here(uri) or _as_handed_uri(uri) in self._link.left
                    or (uri.startswith("http") and _slot_identity(uri, proxy) is not None))

        def names(uri: str, held: set) -> bool:
            return any(not held.isdisjoint(_names_read(r)) for r in self._readings(uri))
        uris = [t.get("uri") or "" for t in playlist]
        strange = [u for u in uris if not known(u)]
        if not strange:
            return True
        ends = ((uris[0], layout.items[:1] + layout.handed[:1]),
                (uris[-1], layout.items[-1:] + layout.handed[-1:]))
        if not any(known(u) or names(u, set().union(*map(_names_of, slots))) for u, slots in ends):
            return False
        queued = set().union(*map(_names_of, layout.items))
        return all(names(u, queued) for u in strange)

    def _verify_return(self, *, may_be_restart: bool = True) -> None:
        """HQPlayer's playlist is read at its next answer and judged
        (_judge_mirror), the flag up until a verdict stands. `may_be_restart`:
        whether what made the read due may have been a restart — a return
        with a restart's evidence, an attach, a build's broken answer — the
        reading that has a stopped HQPlayer's playlist of the node's own, or
        an empty one, give way to the queue. Only ever raised here, both lowered
        together by the verdict, under one lock: a read due that may be a
        restart's stays so till judged, whatever answers late meanwhile, and
        the pair is never half of a raise another thread made (a build's
        broken answer). A raise that lands between the poller's read and its
        verdict is lowered with it, as before this pair: what broke the
        build ended the connection, and the next answer raises it again."""
        with self._verify_lock:
            if may_be_restart:
                self._return_may_be_restart = True
            self._verify_mirror = True

    @staticmethod
    def _counted_afresh(status, before: Optional[int]) -> Optional[bool]:
        """HQPlayer 6's own word on a restart: its take (`track_serial`)
        counts on within one run and afresh in the next, so one lower than
        `before` (a take read earlier) is a restart's — True — and one
        counting on from it is none — False. None where it says nothing:
        HQPlayer 5 names no take, and nothing taken yet has nothing to count
        on from."""
        if status.track_serial is None or not before:
            return None
        return status.track_serial < before

    def _judge_at_attach(self, status) -> None:
        """HQPlayer plays or pauses at the attach — on through a backend
        restart, or for another controller: what it holds is the canary's to
        judge, now, before anything of this attachment uses it. A tap landing
        ahead of the poller's first answer selected into a playlist that was
        not the queue's (another controller's: its entry played). Unread, the
        poller reads it at its first answer."""
        try:
            with self._link.asking() as hqp:
                playlist = hqp.get_playlist()
                read = hqp.last_error is None
        except Building:
            read = False
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.info("HQPlayer's playlist at attach: %s", e)
            read = False
        if not read or not self._judge_mirror(playlist, status, expect=self._mirror_moves):
            self._verify_return()

    def _note_info(self) -> None:
        """What HQPlayer said of itself goes on its endpoint row: the build
        a DSP sample is valid for, the machine when it is this one."""
        ep_id = self.endpoint_id
        if ep_id is not None and self._info:
            import hqp_library
            try:
                # this machine's by the link's own decision, never the pick's
                # (the global one moves first at a switch)
                hqp_library.note_info(ep_id, self._info, here=self._link.here)
            except psycopg2.Error as e:
                logger.warning("HQPlayer's GetInfo not recorded: %s", e)

    def _ask_configuration(self, link) -> None:
        """The active profile's name, on the poller's tick in a block of its
        own: a Get HQPlayer leaves unanswered ends that block alone — never
        the tick's own questions — and is no miss of HQPlayer's. Unanswered,
        it is one busy just now (a start, a rate change: when what it runs
        moves) — the name held stands, asked at the next event — or, twice
        in a row, a build that ignores the call. Answered with neither name — refused, or a build
        that does not know them — it is asked again only when HQPlayer comes
        back. A build in progress or a detach leaves it due."""
        try:
            with link.asking(until=lambda: not self._running) as hqp:
                name = self._read_configuration(hqp)
                silent = name is None and hqp.timed_out
        except (Building, Dropped):
            return
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.debug("HQPlayer's configuration profile not read: %s", e)
            name, silent = None, False
        self._configuration_due = False
        if silent:
            # Twice in a row, it is taken for a build that ignores the call:
            # each ask would cost the tick the whole wait
            self._configuration_silences += 1
            if self._configuration_silences >= 2:
                # what it named before may be gone: nothing is shown on a guess
                self._configuration_answers = False
                self._configuration = None
            return
        self._configuration_silences = 0
        self._configuration_answers = name is not None
        self._configuration = name or None

    @staticmethod
    def _read_configuration(hqp: HQPlayerClient) -> Optional[str]:
        """The active configuration profile's name — "" for none —
        ConfigurationGet's, else ConfigurationList's `active`; never the list
        after a Get HQPlayer left unanswered, which would wait as long again.
        None when HQPlayer answers neither."""
        name = hqp.configuration_get(wait=QUESTION_WAIT_S)
        if name is None and not hqp.timed_out:
            listed = hqp.configuration_list(wait=QUESTION_WAIT_S)
            name = listed["active"] if listed is not None else None
        return name

    def _recover(self) -> None:
        """A benchmark run cut short left HQPlayer lowered and on its test
        settings: put back on this link the next time HQPlayer answers — at
        the attach, before anything reads its playlist, when the poller sees
        it come back, and at the poller's next answer after a put-back
        HQPlayer did not take (hqp_benchmark.recover). A failure costs the
        recovery, never the attach or the poll."""
        if self.endpoint_id is None:
            return
        try:
            hqp_benchmark.recover(self.endpoint_id, self._link, gave=self.gave,
                                  again=self._recover_later)
        except (OSError, RuntimeError, psycopg2.Error) as e:
            logger.warning("benchmark recovery failed: %s", e)
        try:
            hqp_ab.recover(self.endpoint_id, self._link, again=self._recover_later)
        except psycopg2.Error as e:
            logger.warning("comparison recovery failed: %s", e)

    def _recover_later(self) -> None:
        self._recover_due = True

    def _write_sample(self, status, dsp: dict) -> None:
        """A listen's DSP sample. A database that cannot take it costs the
        sample, never the poll: it is not HQPlayer failing. An endpoint that
        took none is looked up again — forgotten meanwhile, or not yet told
        its build."""
        ep_id = self.endpoint_id
        if ep_id is None:
            return
        try:
            if hqp_load.write(hqp_load.Sample.of(status, dsp, endpoint_id=ep_id)) is None:
                self._endpoint_row = {}
        except psycopg2.Error as e:
            logger.warning("DSP sample not written: %s", e)

    def readdressed(self) -> None:
        """The link dials another alias of this HQPlayer (HqpLink.readdress):
        the meter stream, at the control port + 1, goes there too — unless
        this backend let go meanwhile (shutdown): its meter is detached, and
        a start window of its own would hold the next one's socket open."""
        with self._life:
            if self._detached:
                return
            self._meter_attachment = hqp_meter.meter.attach(self._link.host, self._link.port + 1,
                                                            self._sound_began)

    def _sound_began(self) -> None:
        """The meter heard a run of sound begin: the attempt watched, if
        any, is judged again at once (diag.started). With none, the poller
        keeps its pace and its back-off."""
        if self._attempt is not None:
            self.poke()

    def _library_check(self, *, answered: bool) -> None:
        """An HQPlayer we just attached to or that just came back may have
        rescanned its library: hqp_library re-checks it off this thread — a
        6 by its hash; a library with no hash (an HQPlayer 5) is read whole
        at its link's first answer alone, never at a re-attach (a hold's
        end, the play gate's) or a return (a missed poll is one) — and syncs
        only the library the owner synced there before."""
        import hqp_library
        link = self._link
        first = answered and not link.library_looked
        if answered:
            link.library_looked = True
        hqp_library.request_sync(link.host, link.port, first=first)

    def shutdown(self) -> None:
        link = self._link
        with link.lock.detaching(), self._life:
            # A command already on its way is answered before the lock is
            # ours — but never waited out through a build, nor the Stop a
            # switch away owes: that goes on watched and ends on its own, and
            # what its sequence still had to send is dropped by what made the
            # detach — a person's switch away (release) or the hold's lend; on
            # the play gate's re-attach it sends its rest (the gate re-attaches
            # only after a probe HQPlayer left unanswered). A sequence begun
            # later by whoever took this backend before the switch (a play
            # intent) is refused (_detached).
            self._detached = True
        # A start at a second whose take never came: its second at the media
        # proxy is read by no one after this backend — it waits for nothing
        with self._begun_lock:
            waiting, self._begun = self._begun, None
        if waiting is not None and not waiting.bound:
            from streaming import service as streaming_service
            proxy = streaming_service.get_proxy()
            if proxy is not None:
                proxy.begin_at(waiting.token, 0)
        # The poller stops: a question of its still waiting for the
        # connection is not asked, and one HQPlayer has yet to answer is not
        # waited for — whatever it hears acts on nothing (_poll_loop)
        self._running = False
        self._wake.set()
        link.wake_askers()
        if link.attached is self:
            hqp_meter.meter.detach()
        link.left |= self._given
        link.detach(self)
        with self._att_lock:
            att, self._attempt = self._attempt, None
            if att is not None:
                att.request_end("shutdown")
                self._closing.append(att)
        self._settle(None, None)
        logger.info("HQPlayer status poller stopped")

    def release(self) -> Optional[str]:
        """A person switched away from it: HQPlayer stops if it plays or
        pauses an entry this node gave it, at once, or once it answers
        (HqpLink.release): the switch waits a moment at most — believed off
        the network, it gets no Stop, the switch away said on its link all
        the same. Returns what the person is told when the Stop stays
        owed."""
        given = self._layout()
        told = self._link.release(None if self._gone else
                                  lambda status: self._reads_any(status, given))
        # A run cut short here owes its put-back no more: written where the
        # person switched, so no later answer or restart puts it back
        hqp_benchmark.left_by_person(self._link.host, self._link.port,
                                     "the output was switched away")
        hqp_ab.left_by_person(self._link.host, self._link.port)
        return told

    def _reads_any(self, status, given: _Layout) -> bool:
        """Does HQPlayer read an entry this node gave it — one this
        attachment handed it since its last full mirror (_handed_here: a slot
        removed since from a playlist that is no mirror is still ours), or a
        slot of the queue as it stands at the switch, never as it is once the
        Stop goes? With nothing that names the entry (no URI from this
        build) its place stands while the playlist was our mirror."""
        if self._handed_here(status.uri):
            return True
        readings = self._readings(status.uri)
        if not readings:
            reads = Entry.read(status)
            return self._mirror == "step" and given.slot(reads) is not None
        return any(_reads_item(r, it) for r in readings for it in given.handed)

    def gave(self, uri: str, layout: Optional["_Layout"] = None) -> bool:
        """Is `uri` an entry this node gave HQPlayer — one it handed from
        here (_from_here), or one that names a slot of the queue as it stands
        (`layout`: the queue's, read once for a whole playlist)?"""
        if self._from_here(uri):
            return True
        layout = layout or self._layout()
        return any(layout.names(r) for r in self._readings(uri))

    def _from_here(self, uri: str) -> bool:
        """Did this node hand HQPlayer `uri`: this attachment since its last
        full mirror, or as a stream at this node's own media proxy (one of an
        earlier session too, its token no longer registered: no one else
        hands that address)?"""
        if self._handed_here(uri):
            return True
        from streaming import service as streaming_service
        proxy = streaming_service.get_proxy()
        # The proxy's port, or — at a boot, HQPlayer attached before the proxy
        # starts — the one it is configured to serve on (it serves there or
        # not at all)
        port = proxy.port if proxy is not None else settings.media_proxy_port
        return _token_of(uri) is not None and urlsplit(uri).netloc == f"{self._url_host}:{port}"

    def _handed_here(self, uri: Optional[str]) -> bool:
        """Did this attachment hand this HQPlayer `uri` since its last full
        mirror — in HQPlayer's own escapes too? Never the process's ledger of
        every file ever handed: one handed before a new queue, and played now
        by another controller, is not ours to stop."""
        if not uri:
            return False
        return uri in self._given or _as_handed_uri(uri) in self._given

    def gap(self, item: QueueItem) -> Optional[str]:
        """Why this HQPlayer does not hold the slot — nothing here it can
        open, as the slot's way in says (playback.substitute: held in another
        HQPlayer's library, its file gone), or it refused the file while it
        took the rest of the batch (REFUSED_HERE) — or None: it holds it."""
        src = item.opener()
        if src["kind"] == "unplayable":
            return src["reason"]
        if any(item is it and key == _slot_key(item) for it, key in self._link.refusals):
            return REFUSED_HERE
        return None

    def _layout(self, items: Optional[list] = None) -> _Layout:
        """The queue — or `items`, a new order of it — as HQPlayer holds it,
        up to its horizon."""
        # Read under the queue's lock, the one a landing and its late mark take
        # together (Lane._settle): no slot is seen landed and unmarked
        with self._queue.reading():
            items = self._queue.snapshot() if items is None else items
            late = self._late
            gap = (lambda it: "late" if any(it is x for x in late) else self.gap(it)) if late else self.gap
            return _Layout(items, gap, self._horizon_at(items))

    def _horizon_at(self, items: list) -> Optional[int]:
        """The slot of `items` HQPlayer's playlist ends before: the horizon's,
        None when there is none — or `items` does not hold it."""
        h = self._horizon
        if h is None:
            return None
        return next((s for s, it in enumerate(items, 1) if it is h), None)

    def _place_horizon(self, items: list, start: Optional[QueueItem]) -> None:
        """A full mirror of `items` that plays from `start` (None: the first):
        the horizon is the first slot from it on whose stream is still to
        come. A slot before it on its way too is a gap of the layout (never
        held), and one that lands is left out until the next full mirror
        (slot_ready)."""
        at = next((i for i, it in enumerate(items) if it is start), 0) if start is not None else 0
        with self._queue.reading(), self._late_lock:
            self._horizon = next((it for it in items[at:] if it.opener().get("kind") == "pending"),
                                 None)
            self._late = []

    def _horizon_state(self) -> tuple:
        """What a full mirror is about to replace, for _restore_horizon: the
        horizon, the late slots, and the slots on their way now."""
        with self._queue.reading():
            pending = [it for it in self._queue.snapshot() if it.opener().get("kind") == "pending"]
            return self._horizon, self._late, pending

    def _restore_horizon(self, saved: tuple) -> None:
        """A full mirror that did not commit: the queue that stays keeps the
        horizon HQPlayer holds it by. Late, before it, is what was late then
        and every slot on its way then that has landed since — whatever the
        failed mirror's own horizon made of the marks meanwhile; nothing at
        or past the restored horizon is late (its landing appends it)."""
        horizon, late, pending = saved
        with self._queue.reading(), self._late_lock:
            self._horizon = horizon
            items = self._queue.snapshot()
            cut = self._horizon_at(items)
            before = items[:cut - 1] if cut is not None else items
            landed = [it for it in pending if it.opener().get("kind") != "pending"]
            self._late = [it for it in before
                          if any(it is x for x in late) or any(it is x for x in landed)]

    def _ways_in(self, items: Optional[list] = None, *, plays_on: Optional[QueueItem] = None) -> None:
        """How this HQPlayer opens each slot, read again at every mirroring
        (playback.substitute.native_plays): a copy that came back is handed
        over, one that left is a gap — the queue's own slots, read outside
        the queue's own lock and applied under it (CanonicalQueue.reresolve:
        a CUE slice's look for its cut is a stat on a disk that may answer
        slowly, B-243; nothing of it lands once this backend is detached: a
        detach through a build does not wait the mirror out, and the next
        output's attach reads every slot for itself), or `items` it does not
        hold yet (a new queue, an append).
        `plays_on`: the slot HQPlayer goes on playing at its second once the
        mirror is done (a rebuild around it) keeps its way in — one read
        under it would be that slot started over another way, or, a stream
        still to come, not started at all; it is read once HQPlayer leaves
        it (PlaybackManager._reach_follows)."""
        from playback.substitute import native_plays

        def resolve(its: list) -> list:
            return native_plays(its, self.id, self.endpoint_id)
        if items is None:
            self._queue.reresolve(resolve, hold=plays_on, live=lambda: not self._detached)
            return
        for it, play in zip(items, resolve(items)):
            it.play = play

    def capabilities(self) -> Capabilities:
        return Capabilities(volume=True, volume_kind="db", seek=True, gapless=True)

    def healthy(self) -> bool:
        """Believed on the network. A playlist that is no mirror is no
        health matter: the play press rebuilds it (_press), and a switch
        away still owes the Stop."""
        return not self._gone

    def reachable(self, waiting=nullcontext) -> bool:
        """The play gate, on the link (HqpLink.probe): HQPlayer answered
        GetInfo naming a product — one address, so nothing found elsewhere
        is waited on (`waiting` unused). Busy is raised — a build (Building), a
        connection taken and left unanswered (NotAnswering) — and offline is
        False, said in the playback trace either way. While this backend's
        play press drives HQPlayer, or a queue mutation hands it its
        playlist, it is reachable: a question would only wait behind their
        Stop and adds."""
        if self._inflight is not None or self._live(self._pressed) is not None:
            return True
        return answers_the_gate(self._link, self._context)

    def _register_serving(self) -> None:
        """HQPlayer holds a playlist through a backend restart, playing or
        stopped: left alone, but the restored queue's owned files are
        registered with the proxy again so the /file/ URLs it still holds
        resolve — the tokens are deterministic, so they are the very same
        ones."""
        from streaming.local import TRANSCODE_FORMATS
        items = [it for it in self._queue.snapshot()
                 if it.opener()["kind"] == "file" and _http_served(it)
                 and (it.opener().get("format") or "").upper() not in TRANSCODE_FORMATS]
        if not items:
            return
        from streaming import service as streaming_service
        try:
            proxy = streaming_service.ensure_proxy()
        except RuntimeError as e:
            logger.warning("owned files not re-registered for HQPlayer: %s", e)
            return
        from streaming.proxy import MIME_BY_FORMAT
        for it in items:
            _register_owned(it, proxy)
            raw = it.opener()
            if _way_in(it) is not raw:
                # A playlist kept from before such a file was handed as a
                # cut names the file itself: it plays on to its next mirror
                proxy.register_file(settings.translate_to_local_path(raw["path"]),
                                    MIME_BY_FORMAT.get((raw.get("format") or "").upper(),
                                                       "application/octet-stream"))
        logger.info("re-registered %d owned file(s) for the playlist HQPlayer holds",
                    len(items))

    def resume_at(self, index: int, position: float = 0.0) -> None:
        # HQPlayer owns its playlist pointer, and a select fired straight
        # after the attach mirror does not stick (verified live) — defer it
        # to the play press, where select+play is the proven jump sequence,
        # and its seek to the second the output before it was at. Only for
        # an HQPlayer the attach found stopped: one that plays or builds
        # keeps its own place.
        item = self._queue.item_at(index)
        if self._stopped_at_attach and item is not None:
            self._set_spot(item, int(position))

    def _set_spot(self, item: QueueItem, position: int) -> None:
        with self._spot_lock:
            self._spot = (item, position)
            self._spot_gen += 1

    def _bytes_away(self, item: Optional[QueueItem]) -> Optional[str]:
        """The token of the media proxy's stream `item` opens while its bytes
        are out of RAM and come back with a fetch (MediaProxy.bytes_away) —
        _PENDING while its stream (or an owned file's preparation) is still to
        come — else None: a file, a stream in hand, one whose fetch failed —
        its GET answers at once, with the error the start's attempt then
        says."""
        src = item.opener() if item is not None else {}
        if src.get("kind") == "pending":
            return _PENDING
        if src.get("kind") != "proxy":
            return None
        from streaming import service as streaming_service
        proxy = streaming_service.get_proxy()
        return src["token"] if proxy is not None and proxy.bytes_away(src["token"]) else None

    def _park(self, item: QueueItem, second: float, token: str,
              start: Optional[Item] = None, *, press: bool = False) -> bool:
        """A start of a streamed slot whose bytes are out of RAM: HQPlayer
        would open the entry and wait out the fetch on its control thread —
        live, 32.8 s of silence on a tap, the person's next tap refused as
        busy. It waits here instead, serving `start` — the intent it was
        asked as; a person's word of its own when none: the fetch asked for
        at the head of the fetch queue, Now Playing "loading" the slot
        (_status_of) while what plays plays on, and the start goes once the
        fetch ends (_land) — the bytes in, or its error met. A newer word
        supersedes it (a tap, Next, Previous, Pause, Stop, a new queue); a
        Play while it waits is its own; a Seek moves its second. `press`: it
        goes as a play press, whatever the mirror says by then (_Parked)."""
        from streaming import service as streaming_service
        if start is None:
            start = self._link.item("start", self._link.accept("transport"),
                                    queue=self._queue, generation=self._queue.generation)
        with self._spot_lock:
            if self._parked is not None and self._parked.start.n > start.n:
                return True         # a newer start waits already: this one is over
            self._parked = _Parked(item, int(second), start, token, press=press,
                                   under_another=self._taken())
        proxy = streaming_service.get_proxy()
        logger.info("HQPlayer: slot %s waits for its stream", self._queue.index_of(item))
        self.poke()
        if token == _PENDING:
            # Its stream is the fetch lane's: the status names this slot from
            # now (loading), and the lane's window counts from it
            pending = (item.play or {}).get("token")
            if pending and proxy is not None:
                proxy.demand(pending)
            if item.opener().get("kind") != "pending":
                self._land_item(item)   # landed, or failed, before the park stood
            return True
        proxy.demand(token)
        if not proxy.bytes_away(token):
            self._land(token)       # in, or failed, before the park stood: it goes now
        return True

    def _parked_now(self) -> Optional[_Parked]:
        """The start that waits for its stream while it may still go: its
        track in the queue, no newer intent over it — one that may not is let
        go here."""
        with self._spot_lock:
            park = self._parked
            if park is not None and (self._queue.index_of(park.item) is None
                                     or self._link.superseded(park.start) is not None):
                park = self._parked = None
            return park

    def _land(self, token: str) -> None:
        """The fetch of the stream `token` ended (stream_landed, stream_failed,
        or between a park's look and its standing): a start parked on it
        goes, on a thread of its own."""
        self._waits_no_more(lambda park: park.token == token)

    def _land_item(self, item: QueueItem) -> None:
        """The slot `item`'s stream is no longer to come — it landed, or it
        failed (slot_ready): a start parked on it goes — its stream, or past
        it, on a thread of its own."""
        self._waits_no_more(lambda park: park.token == _PENDING and park.item is item)

    def _waits_no_more(self, landed: Callable[[_Parked], bool]) -> None:
        """The parked start goes, if `landed` says it is the one: still to be
        carried out (_carrying) from before it is parked no more, so no
        hand-back finds it nowhere between the two."""
        self._carry()
        try:
            with self._spot_lock:
                park = self._parked
                if park is None or not landed(park):
                    return
                self._parked = None
            self._carry_later(lambda: self._start_parked(park))
        finally:
            self._carried()

    def stream_arriving(self, item: QueueItem) -> None:
        """The lane is about to make `item`'s stream (or preparation) its way
        in — the slot was pending, so HQPlayer was never handed it. Unless it
        is the horizon's slot (its landing is an append, _extend_horizon) or
        lies past the horizon (the layout ends before it anyway), HQPlayer
        does not hold it: marked late before any reader can count it — a
        canary tick, a tap, a step between the landing and the backend's
        hearing of it."""
        if item is self._horizon:
            return
        items = self._queue.snapshot()
        at = next((s for s, it in enumerate(items, 1) if it is item), None)
        cut = self._horizon_at(items)
        if at is None or (cut is not None and at > cut):
            return
        with self._late_lock:
            if not any(item is it for it in self._late):
                self._late = self._late + [item]

    def slot_ready(self, index: int, item: Optional[QueueItem] = None) -> None:
        """A slot's stream landed, or it was found unplayable here (the fetch
        lane): at the horizon, HQPlayer's playlist takes it and what follows
        it up to the next slot still to come — an append at its end, gapless
        while it plays (_extend_horizon); then a start parked on it goes. As
        background work under the queue lock: a build met is waited out."""
        from playback.manager import manager
        item = item or self._queue.item_at(index)
        if item is None:
            return

        def step() -> None:
            if item is self._horizon:
                self._extend_horizon()

        def go() -> None:
            try:
                background("HQPlayer did not take the slot that streamed in",
                           lambda: manager.mirror_step(self, step),
                           needed=lambda: "HQPlayer was detached" if self._detached else None,
                           until=lambda: self._detached)
            finally:
                self._land_item(item)
                self.poke()
        threading.Thread(target=go, daemon=True, name="hqp-horizon").start()

    def _extend_horizon(self) -> None:
        """The horizon's slot landed or failed: HQPlayer's playlist, which ends
        right before it, takes it — a failed one is a gap, skipped — and every
        slot after it up to the next one still to come, by PlaylistAdd at its
        end; the horizon moves there (_move_horizon). Under the queue lock."""
        h = self._horizon
        items = self._queue.snapshot()
        at = self._horizon_at(items)
        if h is None or at is None or h.opener().get("kind") == "pending":
            return
        self._move_horizon(items, at, beyond=True)

    def _move_horizon(self, items: list, at: int, *, beyond: bool) -> None:
        """The horizon moves on from the queue's slot `at` — past it
        (`beyond`: it landed or failed), or from it (the horizon's slot was
        removed, and `at` is where it stood): to the next slot still to come,
        and HQPlayer's playlist takes what lies between by PlaylistAdd at its
        end — on a playlist that is the queue's (in step, or a tail mirror,
        whose end is the queue's too): any other is handed what the layout
        then holds by the reconverge or the play press. Under the queue
        lock."""
        start = at if beyond else at - 1
        with self._queue.reading(), self._late_lock:
            self._horizon = next((it for it in items[start:] if it.opener().get("kind") == "pending"),
                                 None)
            # from the old horizon's slot on nothing is late: what of it the
            # layout holds now is appended here
            after = items[at - 1:]
            self._late = [it for it in self._late if not any(it is x for x in after)]
        if self._mirror not in ("step", "tail"):
            return
        layout = self._layout(items)
        new = [items[s - 1] for s in layout.slots if s >= at]
        if not new:
            return
        uris = [self._uri_for(it) for it in new]
        try:
            taken, unsent = self._cmd(lambda c: _add_uris_with_retry(self._link, uris))
        except NotAnswering:
            taken, unsent = [False] * len(uris), 0
        self.poke()
        if self._took(new, taken, unsent, "that streamed in"):
            logger.info("HQPlayer's playlist takes %d slot(s) that streamed in (the horizon %s)",
                        len(new), "at slot %d" % self._horizon_at(self._queue.snapshot())
                        if self._horizon is not None else "gone")

    def _start_parked(self, park: _Parked) -> None:
        """A parked start goes, as the intent it serves — dropped once a newer
        one superseded it — a build it meets waited out (background): at the
        slot's entry on a playlist in step, else — or when HQPlayer must be
        handed the entry again first — as a play press, which sends an
        HQPlayer another controller holds nothing where nothing from the
        slot on opens (_press)."""
        link = self._link

        def go() -> None:
            index = self._queue.index_of(park.item)
            if index is None:
                return
            if self.gap(park.item) is not None:
                # Its stream failed: walked past, onto the next slot this
                # HQPlayer may hold — a wait again while that one's is still to
                # come
                beyond = next((it for it in self._queue.snapshot()[index:]
                               if self.gap(it) is None), None)
                if beyond is not None and beyond.opener().get("kind") == "pending":
                    self._park(beyond, 0, _PENDING, start=park.start, press=park.press)
                    return
            if (self.gap(park.item) is None and park.item.opener().get("kind") != "pending"
                    and self._layout().entry(index) is None):
                # Beyond the horizon (a tap past it, a slot left out behind
                # the playhead): whatever the mirror, HQPlayer is handed the
                # queue from it afresh
                self._press(park.item, park.second, item=park.start, afresh=True)
                return
            if park.press or self._mirror != "step" or self._live(self._pressed) is not None:
                # A start that goes as a press (_Parked.press): whatever the
                # mirror, the press takes the queue afresh
                self._press(park.item, park.second, item=park.start, afresh=park.press)
                return
            start = self._prepared(self._start_point(index, park.second))
            if start is None:
                return
            with self._intent("select", slot=start[0].n) as att:
                # Aimed as it is watched: the window keeps the bytes for it
                # until HQPlayer reads them (_start_target)
                att.aim(park.item, park.second)
                self._start_entry(*start, fallback=False, item=park.start)
        background(f"HQPlayer: the start of slot {self._queue.index_of(park.item)} that "
                   "waited for its stream did not go", go,
                   needed=lambda: link.superseded(park.start)
                   or ("HQPlayer was detached" if self._detached else None),
                   until=lambda: self._detached or link.superseded(park.start) is not None)
        self.poke()

    def stream_landed(self, token: str, reshaped: bool) -> None:
        """A stream's bytes landed (the media proxy's fetch thread tells it).
        Where they came in another shape than HQPlayer was told when it added
        the entry — another provider in the chain — the entry is handed to it
        again first (HQPlayer holds
        the length its probe read), then a start parked on the stream goes."""
        if not reshaped:
            self._land(token)
            return
        threading.Thread(target=self._rehand, args=(token,), daemon=True,
                         name="hqp-rehand").start()

    def stream_failed(self, token: str) -> None:
        """A stream's fetch ended with no audio: a start parked on it goes and
        meets the error — answered at once — which its attempt says; never a
        "loading" for good."""
        self._land(token)

    def _rehand(self, token: str) -> None:
        """Hand HQPlayer again the entries of the stream `token`, its bytes
        landed in another shape (stream_landed): under the queue lock, as
        background work (a build met is waited out). Playing or paused on an
        entry of ours before one of them, in step or a tail mirror, its
        playlist behind the entry it reads is made the queue's again from
        that entry on, as a tail repair does; stopped, it takes the queue
        afresh, resting where it rested — the spot, else the slot it stood
        on — unless a start is on its way into it (_start_on_its_way), which
        that hand-over would drop: one that waits for these very bytes hands
        the queue over itself, behind any other the mirror is lost till that
        one is over. The entry it reads, or one before it, cannot be replaced
        where it stands, nor can any on a playlist that is no mirror: the next
        hand-over that reads the playlist takes it again (_reshaped), and a
        start parked on the stream goes as a play press, which hands HQPlayer
        the queue afresh. Then that start goes."""
        from playback.manager import manager
        press = False

        def step() -> None:
            nonlocal press
            items = [it for it in (self._queue.item_at(s) for s in self._queue.slots_streaming(token))
                     if it is not None and self.gap(it) is None]
            if not items:
                return
            if self._mirror not in ("step", "tail"):
                self._reshaped.add(token)
                press = True
                return

            def read(h: HQPlayerClient) -> tuple:
                status = h.get_status()
                playlist = h.get_playlist()
                return status, (playlist if h.last_error is None else None)
            status, playlist = self._cmd(read)
            if status is None or playlist is None or not status.state.known:
                self._reshaped.add(token)
                press = True
                return
            playing = self._playing(status, mutating=True)
            if status.state == PlaybackState.STOPPED:
                if self._mirror == "step" and any(not self.gave(t.get("uri") or "") for t in playlist):
                    # Put there in HQPlayer's own window, or by another controller: its
                    # Clear is a person's Play's. A tail stopped is taken afresh as before
                    self._drifted("HQPlayer holds an entry Sautium did not put there", theirs=True)
                    self._reshaped.add(token)
                    press = True
                    return
                if self._start_on_its_way():
                    self._reshaped.add(token)
                    press = True
                    waits = self._parked_now()
                    if waits is None or waits.token != token:
                        self.lose_mirror("a stream landed anew while a start is on its way", by="behind")
                    return
                self._remirror(at=playing[1] if playing is not None and not playing[2] else None)
                return
            reads = _entry_in(status, playlist)
            if (playing is None or playing[2] or not playing[0] or reads is None
                    or reads.n > len(playlist)):
                self._reshaped.add(token)       # not one entry of ours
                press = True
                return
            layout = self._layout()
            behind = layout.behind(playing[0])
            stale = [reads + (1 + i) for i, it in enumerate(behind) if any(it is x for x in items)]
            if len(stale) < len(items):
                self._reshaped.add(token)       # the entry it reads, or one before it
                press = True
            if stale:
                self._repair_tail(reads, playing[0], playlist, layout, stale=stale[0])
        try:
            background("HQPlayer did not take the stream again",
                       lambda: manager.mirror_step(self, step),
                       needed=lambda: "HQPlayer was detached" if self._detached else None,
                       until=lambda: self._detached)
        finally:
            if press:
                with self._spot_lock:
                    if self._parked is not None and self._parked.token == token:
                        self._parked = replace(self._parked, press=True)
            self._land(token)

    def _at_horizon(self, prev: tuple, status) -> None:
        """On the poller, each tick. HQPlayer played the last entry it holds
        out and stopped: when its playlist ends right before the horizon,
        whose stream is still to come, the start waits on the horizon in the
        node (_park, Now Playing "loading") and goes when it lands; when the
        horizon's landing was appended only once it had stopped (a landing in
        its last seconds), the slot handed goes now. A horizon whose slot
        landed with its extension not taken (its word missed) is extended
        here — the safety net, never the way."""
        if (self._pressed is not None or self._queue.view()[2]
                or self._mirror not in ("step", "tail") or self._parked_now() is not None):
            return
        h = self._horizon
        if h is not None and h.opener().get("kind") != "pending":
            if not self._extending and self._horizon_at(self._queue.snapshot()) is not None:
                self._extending = True
                threading.Thread(target=self._extend_later, daemon=True,
                                 name="hqp-horizon").start()
            return
        before, playing = prev
        if (before.state != PlaybackState.PLAYING or status.state != PlaybackState.STOPPED
                or playing is None or not playing[0] or playing[2]
                or not 1 <= before.track_index == before.tracks_total
                or before.length <= 0 or before.position < before.length - diag.ADVANCE_END_S):
            return
        layout = self._layout()
        after = layout.held(playing[0] + 1)
        if after is not None:
            # Handed as it stopped at its playlist's end (a landing in its last
            # seconds — the add on the command lock before this start): it goes
            logger.info("HQPlayer stopped at its playlist's end as slot %d was handed: it goes now",
                        after)
            self._park(self._queue.item_at(after), 0, _PENDING)
            return
        if h is None or not layout.slots or layout.slots[-1] != playing[0]:
            return
        logger.info("HQPlayer played out the last slot it holds: the start waits on slot %s, "
                    "its stream still on its way", self._queue.index_of(h))
        self._park(h, 0, _PENDING)

    def _extend_later(self) -> None:
        from playback.manager import manager
        try:
            background("HQPlayer did not take the slot that streamed in",
                       lambda: manager.mirror_step(self, self._extend_horizon),
                       needed=lambda: "HQPlayer was detached" if self._detached else None,
                       until=lambda: self._detached)
        finally:
            self._extending = False
            self.poke()

    def _unpark(self) -> None:
        with self._spot_lock:
            self._parked = None

    def _first_reshaped(self, playlist: list, after: Entry) -> Optional[Entry]:
        """The first of HQPlayer's entries past `after` whose stream landed in
        another shape since it was handed (_reshaped), or None."""
        if not self._reshaped:
            return None
        return next((Entry(n) for n, t in enumerate(playlist, 1)
                     if n > after.n and _token_of(t.get("uri") or "") in self._reshaped), None)

    def _put_back(self, spot: tuple, gen: int, *, rests: bool = False) -> None:
        """Where a start that did not go would have started (`spot`): the
        play press resumes there — unless a start was taken or a spot set
        since it was owed (`gen`, the spot's generation then). `rests`: as
        far as HQPlayer stopped — playing on, a Stop whose answer was lost
        never reached it, and the spot goes (_spot_played)."""
        with self._spot_lock:
            if self._spot_gen == gen:
                self._spot = spot
                if rests:
                    self._rest_gen, self._rest_left = gen, time.monotonic()

    def _play_spending(self, h: HQPlayerClient, held: Optional[tuple]) -> bool:
        """A plain Play: a start taken spends the spot (a start owed before it
        and dropped by it puts none back under what plays)."""
        self._aims(None)                # the entry it rests on, no start _seek_on could move
        if not h.play():
            return False
        self._spent(held)
        return True

    def _spent(self, held: Optional[tuple]) -> None:
        """A start HQPlayer took spends the spot it would have resumed — the
        one it read (`held`), any when it read none — and a start dropped
        before it puts none back. Called under the command lock the start
        held: a dropped start's put-back comes after it."""
        with self._spot_lock:
            self._spot_gen += 1
            if held is None or self._spot is held:
                self._spot = None

    def _found_nothing(self, target: QueueItem, position: int) -> bool:
        """Did HQPlayer restart, and hold nothing of what it was handed, so
        that a start by the queue's place finds none of it there? The spot
        stays at that start's track and second."""
        with self._spot_lock:
            if (self._mirror, self._lost_by) != ("lost", "restart"):
                return False
            self._rest_at_spot(target, position)
            return True

    def _rest_at_spot(self, item: QueueItem, second: float) -> None:
        """The spot a start HQPlayer did not play leaves, or a restart where
        it was: HQPlayer playing another entry of ours by no command of the
        node's spends it (_spot_played). Under _spot_lock."""
        self._spot, self._spot_gen = (item, int(second)), self._spot_gen + 1
        self._rest_gen, self._rest_left = self._spot_gen, time.monotonic()

    def _given_up(self, target: Optional[QueueItem]) -> None:
        """HQPlayer answered nothing to a start past the build limit: whether
        it took it is judged at its next answer (_judge_start)."""
        if target is not None:
            with self._spot_lock:
                # ...and with it, the take that start waits for, if it was
                # one at a second (_Begun)
                self._unjudged = (target, self._spot_gen, self._begun)

    def _judge_start(self, status, playing: Optional[tuple]) -> None:
        """HQPlayer's first answer since a start it was given up on: playing
        or paused on that start's track, it took it — the spot it would have
        spent, or the one put back for it, is spent, unless a start was taken
        or a spot set since; anything else, it did not, and the spot stays."""
        with self._spot_lock:
            unjudged = self._unjudged
            if unjudged is None or playing is None:
                return              # no verdict this tick (an opening one): the next
            self._unjudged = None
            if (playing[1] is not unjudged[0]
                    or status.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)):
                stream = self._stream_token(unjudged[0])
                if stream is not None and unjudged[2] is not None:
                    # It did not take it: no opening meets its second — unless
                    # a start made since set the word anew
                    self._begins_not(stream, only=unjudged[2])
                return
            if self._spot_gen == unjudged[1]:
                self._spot = None
            self._spot_gen += 1

    def _held_spot(self) -> Optional[tuple]:
        """The spot as (its item, its slot now, its second), one read; None
        when there is none — or its item left the queue, which takes the
        spot with it."""
        held = self._spot
        if held is None:
            return None
        idx = self._queue.index_of(held[0])
        if idx is None:
            with self._spot_lock:
                if self._spot is held:          # one set since stays
                    self._spot = None
            return None
        return held[0], idx, held[1]

    def _spot_at(self) -> Optional[tuple]:
        """The spot as (its slot now, its second) (_held_spot)."""
        spot = self._held_spot()
        return spot[1:] if spot is not None else None

    def poke(self) -> None:
        """Wake the poller for an immediate re-poll after a command."""
        self._wake.set()

    def _move_mirror(self, state: str, *, by: Optional[str] = None, only_from: tuple = (),
                     expect: Optional[int] = None, repairs: bool = False) -> bool:
        """Every change of the mirror's state (_mirror), under one lock: to
        `state` — `by`, what a lost one was lost through; a reconverge is due
        after what it mends (_reconverge_due), and stays due when HQPlayer refuses
        something else meanwhile (a new queue, whole): what it did not get it
        still has not; a play press's that it did not get is a person's Play
        still, and a drift leaves that one due — from one of `only_from` when
        given, and with `expect`, the count of changes a verdict was read at,
        never over a change made since (compare-and-set). Returns whether it
        moved."""
        with self._mirror_lock:
            if expect is not None and expect != self._mirror_moves:
                return False
            if only_from and self._mirror not in only_from:
                return False
            asked = True
            if state in ("step", "tail") and self._link.owed is not None:
                # HQPlayer owes an add: its playlist lacks an entry it will
                # hold, and nothing is handed to it until it answers — no
                # mirror till then, the reconverge reads it at the answer
                state, by, asked = "lost", "owed", False
            due = self._reconverge_due
            if state == "lost" and by == "owed" and (self._mirror, self._lost_by) == ("lost", "owed"):
                self._reconverge_due = due or "loss"    # a hand-back's own add owed again
                return False
            if state == "lost" and by == "refusal" and due and self._lost_by in _GETS_IT_BACK:
                by = self._lost_by
            if by in _GETS_IT_BACK:
                due = "press" if "press" in (due, self._lost_by) else "loss"
            elif by != "refusal" and (state, due) != ("drift", "press"):
                due = None
            if state == "lost":
                was = self._lost_from if self._mirror == "lost" else self._mirror
                self._lost_from = "step" if was == "drift" and not repairs else was
            self._mirror, self._lost_by, self._reconverge_due = state, by, due
            if by == "press":
                self._found = _Found(self._listed, len(self._listed), [])
            self._mirror_moves += 1
            if state == "lost" and by != "press":
                self.mirror_losses += 1
            return asked

    def lose_mirror(self, why: str, *, by: str = "silence",
                    expect: Optional[int] = None, repairs: bool = False) -> bool:
        """HQPlayer's playlist is no mirror of the queue any more: queue edits
        are the queue's alone from now on. Lost through a silence (an
        unanswered add, a filler whose wait gave up, a restart) HQPlayer gets
        the queue back when it answers again (_reconverge, once per loss);
        lost through a refusal of everything — it answered, and took nothing
        — the next play press tries again; lost to an add HQPlayer owes
        (HqpLink.owe), it gets the queue back once it answers that add; left
        "behind" — the queue changed under a start on its way, which a
        hand-over would stop — once HQPlayer plays, or that start is known to
        be over (_start_on_its_way).
        `repairs`: amid the repair behind the entry HQPlayer reads, so a drift
        lost here is the person's list still. `expect`: see _move_mirror.
        Returns whether it was lost here."""
        if not self._move_mirror("lost", by=by, expect=expect, repairs=repairs):
            return False
        by = self._lost_by
        logger.warning("%s — %s", why, "HQPlayer gets the queue back once it answers again"
                       if by in ("silence", "restart") else "HQPlayer follows once that start is over"
                       if by == "behind" else "HQPlayer gets the queue back once it answers the add "
                       "it owes" if by == "owed" else "the next play press hands it over again")
        self.poke()
        return True

    def owes(self, owed) -> None:
        """HQPlayer owes the answer to an add (HqpLink.owe): its playlist
        lacks an entry it will hold once it answers, and nothing is handed to
        it till then — a mirror in step or a tail mirror is lost to it, and
        a playlist read without the add is no edit made elsewhere."""
        self._move_mirror("lost", by="owed", only_from=("step", "tail"))
        self.poke()

    def owed_ended(self, owed) -> None:
        """The add HQPlayer owed was answered, or its connection ended
        (HqpLink._owed_ended): the hand-over ledger keeps the answer, a file
        it refused is a gap of this output until the next full mirror — as
        one refused in its batch is (_took) — and the playlist is read again
        at the poller's next pass (the reconverge it was owed): whether it
        took an add whose connection ended unanswered, the rest of the queue
        behind it, and the edits made meanwhile."""
        from playback.manager import manager
        if owed.outcome in ("taken", "refused"):
            diag.note_add(owed.uri, owed.outcome == "taken",
                          None if owed.outcome == "taken" else "Error", owed.message)
        if owed.outcome == "refused":
            def gap() -> None:
                refused = [it for it in self._queue.snapshot()
                           if any(_reads_item(r, it) for r in self._readings(owed.uri))]
                self._link.refusals.extend((it, _slot_key(it)) for it in refused)
                if refused and diag.note_refused(refused, len(refused), stream=_stream_mode()):
                    _notify_notices()
            manager.mirror_locked(self, gap)
        self.poke()

    def _in_step(self, *, expect: Optional[int] = None) -> bool:
        return self._move_mirror("step", expect=expect)

    def _drifted(self, why: str, *, expect: Optional[int] = None,
                 only_from: tuple = ("step", "tail"), theirs: bool = False) -> None:
        """HQPlayer's playlist differs from the queue by an edit made outside
        this node, or a mirror step it did not take: never reconciled on its
        own (a lost mirror stays lost — but on a playlist read to hold an
        entry the node never gave: _holds_theirs, and _judge_mirror at a
        return). `theirs`: it was read to hold one — known from now on
        (_edited), not from the canary's next turn."""
        if self._move_mirror("drift", only_from=only_from, expect=expect) and theirs:
            self._edited = True
        if not self._drift_logged:
            logger.warning("%s — the Sautium queue is authoritative", why)
            self._drift_logged = True

    def _handed_back(self, owed: Optional[str]) -> None:
        """The hand-back that was due as `owed` is over; one asked for since
        as a person's Play stays due."""
        with self._mirror_lock:
            if self._reconverge_due == owed:
                self._reconverge_due = None

    def _reconverge(self) -> None:
        """HQPlayer answers again while its playlist is no mirror: it gets the
        queue back, under the queue lock, as background work (a build met is
        waited out). Playing or paused on an entry of ours, what lies behind
        it is replaced, the sound never stopped; stopped, it takes the queue
        afresh and the play press resumes its slot. Never on a playlist that
        holds an entry the node never gave: that one drifts (_holds_theirs),
        and the play press re-mirrors; on an entry the queue has no slot of —
        an older queue's — it stays due till HQPlayer leaves it (_stands_on).
        After a Play that resumed
        a pause a drifted playlist is repaired the same way. Its end asks the
        poller for a read at once — of what it sent or found — but not where
        it waits (`_local.waits`) and stays due: what it asked HQPlayer for
        was not given — an error answer, a silence, no verdict — or the
        hand-back is another's, whose end asks. Due at the poller's next pass
        that hears HQPlayer, which its interval brings — the back-off of a
        miss with it — and never sooner by the reconverge's own asking (B-186:
        its end asked for the next pass, and that pass started it again with
        nothing between — 1 378 PlaylistGet a second)."""
        from playback.manager import manager
        self._local.waits = False

        def step() -> None:
            try:
                manager.mirror_step(self, self._follow_queue)
            except ConnectionError as e:
                # The link's own refusals: a build, waited out and asked again
                # (through); a silence begun since the pass that heard
                # HQPlayer, an add it owes now, a connection or the link gone
                self._local.waits = not isinstance(e, Building)
                raise
            except Exception:
                # The node's own fault — a URI it could not make, an OSError
                # among them — and the next pass would meet it again: the next
                # play press hands the queue over
                with self._mirror_lock:
                    self._reconverge_due = None
                raise
        try:
            background("HQPlayer did not get the queue back", step,
                       needed=lambda: "HQPlayer was detached" if self._detached else None,
                       until=lambda: self._detached)
        finally:
            with self._reconverge_lock:
                self._reconverging = False
            if not self._local.waits:
                self.poke()

    def _start_reconverge(self, press: bool = False) -> None:
        """The one start of a reconverge: from the poller's pass it is due at,
        and from a Play that resumed a pause on a playlist that is no mirror
        (`press`). One at a time: one asked for while another runs stays due
        for a pass after it; and none while HQPlayer owes an add: its edits
        would meet the owed add, so it waits for the pass its answer brings
        (owed_ended pokes the poller)."""
        if press:
            with self._mirror_lock:
                self._reconverge_due = "press"
                self._found = _Found(self._listed, len(self._listed), [])
        with self._reconverge_lock:
            if self._reconverging or self._link.owed is not None:
                return
            self._reconverging = True
        threading.Thread(target=self._reconverge, daemon=True, name="hqp-reconverge").start()

    def _follow_queue(self) -> None:
        """_reconverge's step, under the queue lock. A play press under way
        takes the queue to HQPlayer itself — one a new queue overtook takes
        none — and so may the words a mutation held, a start it owes, or the
        resume of a DSP change that stops HQPlayer, once they are carried out
        (_carrying): a hand-back in between is a rebuild newer than they are,
        which drops them (B-528). It stays due, for their end to ask for; so
        it does where HQPlayer did not say what it holds, gives no verdict on
        the entry it opens (_playing), or takes no queue yet (_takes_it_now):
        the poller's reads see that end."""
        with self._press_lock:
            pressed = self._live(self._pressed) is not None
            carried = self._left_to_carry = not pressed and self._carrying > 0
        if pressed or carried:
            self._local.waits = True
            return
        owed, found = self._reconverge_due, self._found
        if self._mirror != "lost" and (self._mirror, owed) != ("drift", "press"):
            self._handed_back(owed)     # in step again meanwhile (a replace, the canary)
            return
        layout = self._layout()

        def read(h: HQPlayerClient) -> tuple:
            status = h.get_status()
            if (status is None or not status.state.known or not self._takes_it_now(status)
                    or self._playing(status, mutating=True) is None):
                return None, None       # nor asked into the silence: its gate would refuse it
            playlist = h.get_playlist()
            return status, (playlist if h.last_error is None else None)
        status, playlist = self._cmd(read)
        if playlist is None:
            self._local.waits = True
            return
        if (len(playlist) == len(layout.handed)
                and self._first_divergence(playlist, layout.handed) is None
                and self._first_reshaped(playlist, Entry(0)) is None):
            self._in_step()                             # it holds the queue as it is
            return
        if owed == "press" and not found.left(_uris(playlist)):
            # Made since that Play, which is no word on it: a drift stays —
            # lost amid the repair behind that Play, it is one again — and to
            # any other lost mirror the queue goes back as the node's own word
            with self._mirror_lock:
                if self._found is not found:
                    return                              # a Play since: due as its own
                lost = self._mirror == "lost" and self._lost_from != "drift"
                self._reconverge_due = owed = "loss" if lost else None
            if owed is None:
                self._drifted("HQPlayer's playlist was changed since the Play that was to mend it",
                              only_from=("lost",))
                return
        stopped = status.state == PlaybackState.STOPPED
        if not stopped and self._follow_behind(status, playlist, press=owed == "press") is not None:
            return
        if self._holds_theirs(playlist, status, layout):
            self._handed_back(owed)     # the play press re-mirrors
        elif not stopped:
            # An entry of an older queue, or one file at more than one slot:
            # nothing to go on from. It stays due till HQPlayer leaves it
            self._stands_on = self._stands(status)
            self._local.waits = True
        else:
            playing = self._playing(status, mutating=True)
            # The same file at more than one slot it holds: which one HQPlayer
            # reads is no spot to resume at
            twice = len(self._named(status, layout.handed)) > 1
            self._remirror(at=playing[1] if playing is not None and not playing[2]
                           and not twice else None)

    def _holds_theirs(self, playlist: list, status, layout: _Layout, *,
                      expect: Optional[int] = None) -> bool:
        """Is HQPlayer's playlist, read while the mirror is lost or a Play's
        repair of a drifted one is due, theirs: an entry in it the node never
        gave HQPlayer — another controller's, or put there in HQPlayer's own
        window? Then a lost mirror drifts, whatever it was lost through,
        whether HQPlayer plays, and whether a hand-over is due: the one place
        that says so, for the canary and for the reconverge that found no
        entry of the queue's to go on from (what lies before one is the past:
        the queue goes behind it, a tail mirror) — nothing is written over it
        without a person's word (ROON-COEX §6.1 P1), and their Play takes
        HQPlayer back (since 2026-12-26: read as it played, or with nothing
        due, it stayed lost, and the next queue not started was sent over
        it). HQPlayer's own entries stand beside ours in what
        was a tail mirror, and in a drifted playlist a Play resumed: there it
        is theirs where one lies at the entry HQPlayer reads or behind it —
        stopped, where a slot of the queue it held is gone from it, or the
        queue holds none: their Clear and their own entry, the owed adds of
        ours landed behind them."""
        theirs = [n for n, t in enumerate(playlist, 1) if not self.gave(t.get("uri") or "", layout)]
        if not theirs:
            return False
        if self._mirror != "lost" or self._lost_from == "tail":
            if status.state == PlaybackState.STOPPED:
                named = set().union(*(_names_read(r) for t in playlist
                                      for r in self._readings(t.get("uri") or "")))
                if layout.handed and not any(_names_of(it).isdisjoint(named) for it in layout.handed):
                    return False
            else:
                reads = _entry_in(status, playlist)
                if reads is not None and theirs[-1] < reads.n:
                    return False
        self._drifted("HQPlayer holds another controller's playlist", only_from=("lost",),
                      expect=expect, theirs=True)
        return True

    def _follow_behind(self, status, playlist: list, *, press: bool = False) -> Optional[bool]:
        """HQPlayer plays or pauses: what lies behind the entry it reads is
        made the queue's again (_repair_tail) — the reconverge's step, and a
        re-bind's (_converge_mirror). The entry itself is never touched —
        its end of the file, or of the stream, is HQPlayer's own until it
        leaves it, whatever way in its slot has by now — and what lies
        before it is the past: no divergence to mend. Its playlist ends
        before the first slot behind it whose stream is still to come
        (_horizon_behind). Returns whether HQPlayer holds the queue behind
        it now; None, and nothing sent, where it reads not one entry of
        ours — another controller's, one nothing names, or, on a playlist
        that is no mirror in step, a file queued at more than one slot it
        holds (which one it reads is no verdict to repair on). Under the
        queue lock."""
        reads = _entry_in(status, playlist)
        if reads is None or reads.n > len(playlist):
            return None
        passing = self._plays_out(status)
        if passing is not None:
            # The node's own removal plays out: behind it, the queue from its place
            q = self._out_at(passing, self._queue.snapshot())
        else:
            playing = self._playing(status, mutating=True)
            if (playing is None or playing[2] or (
                    self._mirror != "step" and len(self._named(status, self._layout().handed)) > 1)):
                return None
            q = playing[0]
        self._horizon_behind(q)
        return self._repair_tail(reads, q, playlist, self._layout(), plays_out=passing is not None,
                                 stale=None if passing is not None else self._first_reshaped(playlist, reads),
                                 press=press)

    def _horizon_behind(self, q: int) -> None:
        """What lies behind the queue's slot `q` is about to be made
        HQPlayer's again (_follow_behind): its playlist ends before the first
        slot behind `q` whose stream is still to come — the horizon, wherever
        it stood — and a slot behind `q` left out till now (late) is handed
        with the rest."""
        with self._queue.reading(), self._late_lock:
            after = self._queue.snapshot()[q:]
            self._horizon = next((it for it in after if it.opener().get("kind") == "pending"), None)
            self._late = [it for it in self._late if not any(it is x for x in after)]

    def _named(self, status, items: list) -> list:
        """Every one of `items` the entry HQPlayer's status names is — one
        file queued twice is two. Given what HQPlayer holds (the layout's
        `handed`): a gap is never an entry it reads, though its track may be
        queued at another slot too."""
        readings = self._readings(status.uri)
        return [s for s, it in enumerate(items, 1) if any(_reads_item(r, it) for r in readings)]

    def _repair_tail(self, reads: Entry, q: int, playlist: list, layout: _Layout, *,
                     plays_out: bool = False, stale: Optional[Entry] = None,
                     press: bool = False) -> bool:
        """HQPlayer reads our slot `q` at its entry `reads` — or, `plays_out`, the
        node's own removal playing out there, behind `q` of the queue's slots
        (never in step then): what lies behind
        that entry is made what HQPlayer holds of the queue behind the slot —
        removed from the first entry that differs and added again, as
        play-next does: the entry read is never touched, the sound never
        stops — read again in the repair's own sequence, so an HQPlayer that
        moved on meanwhile is repaired at its next answer instead. In step
        when the entry read and the part before it are the queue's too, else
        a tail mirror (§ _mirror) — the entry read is its slot's by what it
        names, though the slot opens another way by now (a copy it was
        re-bound to, a way in read under it). `stale`: an entry behind it to
        hand again though it names the queue's URI — its stream came back in
        another shape (_rehand). An entry the node never gave HQPlayer is
        never among what it removes, but by a person's Play (`press`): put
        there in HQPlayer's own window or by another controller, it leaves
        the playlist as it is, drifted, for the next Play to take back
        (since 2026-12-25, B-649). Under the queue lock. Returns whether
        HQPlayer holds the queue behind that entry now."""
        after, want = playlist[reads.n:], layout.behind(q)
        first = self._first_divergence(after, want)
        if stale is not None and stale > reads:
            first = stale.n - reads.n if first is None else min(first, stale.n - reads.n)
        keep = min(len(after), len(want)) if first is None else first - 1
        if not press and any(not self.gave(t.get("uri") or "", layout) for t in after[keep:]):
            self._drifted("HQPlayer holds an entry Sautium did not put there behind the one it reads",
                          only_from=("step", "tail", "lost"), theirs=True)
            return False
        items = want[keep:]
        uris = [self._uri_for(it) for it in items]

        def repair(hq: HQPlayerClient):
            # The URIs took their time: HQPlayer may have moved on, or its
            # playlist changed, meanwhile — listed again with its Status, the
            # entry it reads placed in it (_entry_in): anything changed is
            # judged again at its next answer, and the entry it moved on to is
            # never removed from under it
            now = hq.get_status()
            listed = hq.get_playlist() if now is not None else None
            if now is None or hq.last_error is not None:
                return "silent"             # nothing removed: due again at its next answer
            if ([t.get("uri") for t in listed] != [t.get("uri") for t in playlist]
                    or _entry_in(now, listed) != reads):
                return "moved"
            self._found = _Found(_uris(listed), reads.n + keep, [_as_handed_uri(u) for u in uris])
            for _ in range(len(after) - keep):
                took = _hqp_safe(self._link, lambda c: _remove(c, reads + (keep + 1)), "PlaylistRemove")
                if not took:
                    # Unanswered, HQPlayer removed it, or does once its silence is over
                    return "silent" if took is None else None
            return _add_uris_with_retry(self._link, uris)
        out = self._cmd(repair)
        if out is None or (isinstance(out, tuple) and out[1] == len(uris)):
            self._handed_back("press" if press else "loss")     # what came of it says what is next
        if out != "silent":
            self.poke()                     # what it sent, read at once — never into the silence
        if out == "silent" and self._lost_by != "silence":
            # A drifted playlist a Play's repair met a silence on — its Status,
            # or a removal HQPlayer carries out once it is free: lost through
            # that silence, it gets the queue back at its next answer
            self.lose_mirror("HQPlayer did not answer the repair behind the entry it reads", repairs=True)
        elif out == "silent":
            self._local.waits = True
        elif out == "moved":
            pass        # judged again at the pass its end asks for: HQPlayer moved on, an event of its own
        elif out is None:
            self._drifted("HQPlayer did not take a removal behind the entry it reads")
        elif self._took(items, *out, "behind the entry it reads", repairs=True):
            head = (not plays_out and reads == layout.entry(q) and self._first_divergence(
                playlist[:reads.n], layout.before(q) + [layout.items[q - 1]]) is None)
            if head:
                self._in_step()
            else:
                self._move_mirror("tail")
            logger.info("HQPlayer follows the queue behind the entry it reads (%s)",
                        "in step" if head else "a tail mirror")
            return True
        return False

    def _remirror(self, *, at: Optional[QueueItem] = None) -> bool:
        """A stopped HQPlayer takes the queue afresh (a rebuild): each slot's
        way in read again, every slot it holds handed over — a slot it
        refuses is a gap until the next full mirror (_took). The spot, when
        none was kept, is `at` — the slot it stood on — from its start. Under
        the queue lock. Returns whether HQPlayer holds the queue again. The
        play intents made from its first step on — the URIs it makes (a cut,
        a transcode) included — are held, counted from the spot at its second,
        else from `at`, and newer than it (_hold_words)."""
        self._ways_in()
        self._link.refusals = []
        spot = self._held_spot()
        base = (spot[0], spot[2]) if spot is not None else (at, 0) if at is not None else None
        saved = self._horizon_state()
        self._place_horizon(self._queue.snapshot(), base[0] if base is not None else None)
        try:
            return self._remirror_now(base)
        except BaseException:
            self._restore_horizon(saved)
            raise

    def _remirror_now(self, base: Optional[tuple]) -> bool:
        layout = self._layout()
        with self._handing(layout.items, stops=True,
                           base=base, owes=False, intent="rebuild", yields=True) as n:
            if n is None:
                return False        # a play press asked meanwhile takes the queue to it
            refused = None
            try:
                fresh = self._afresh([self._uri_for(it) for it in layout.handed], "rebuild",
                                     number=n)
            except OutputRefused as e:
                fresh, refused = None, e
        with self._mirror_lock:
            self._reconverge_due = None     # handed over: what came of it says what is next
        if refused is not None:
            # An answer, no silence: the next play press tries again
            self.lose_mirror(f"{refused} for an empty queue", by="refusal")
            return False
        if fresh is None:
            self.lose_mirror("HQPlayer did not clear its playlist for an empty queue")
            return False
        taken, unsent, _ = fresh
        if not self._took(layout.handed, taken, unsent, "of the queue"):
            return False
        self._in_step()
        if self._spot_at() is None and base is not None and self._queue.index_of(base[0]) is not None:
            self._set_spot(*base)
        logger.info("HQPlayer took the queue afresh (%d of %d tracks)", sum(taken),
                    len(layout.items))
        return True

    def _took(self, items: list, taken: list, unsent: int, what: str, *, repairs: bool = False) -> bool:
        """The outcome of a mirror batch — `items` the slots handed over, which
        the queue holds already — under the queue lock: what HQPlayer refused
        while it took others of the batch is a gap of this output, in the
        queue still, until the next full mirror hands it over again; cut short
        by a silence, the mirror is lost (the queue keeps them); refused
        whole, lost by the refusal and no gap — the next play press hands the
        queue over again (every slot a gap would leave nothing to hand, and an
        empty playlist would read as the queue). One notice for what it
        refused — a batch it took whole ends the last one. `repairs`: see
        lose_mirror. Returns whether HQPlayer holds them now."""
        sent, answered = items[:unsent], taken[:unsent]
        self._reshaped.difference_update(it.opener().get("token") for it, t in zip(sent, answered) if t)
        self._note_refused(sent, answered)
        if any(answered):
            self._link.refusals.extend((it, _slot_key(it))
                                       for it, t in zip(sent, answered) if not t)
        if unsent < len(items):
            if self._link.owed is not None:
                self.lose_mirror(f"HQPlayer took {sum(taken)} of the {len(items)} tracks {what}, "
                                 "an add of them not answered yet", by="owed", repairs=repairs)
            else:
                self.lose_mirror(f"HQPlayer took {sum(taken)} of the {len(items)} tracks {what}", repairs=repairs)
            return False
        if items and not any(taken):
            self.lose_mirror(f"HQPlayer refused all {len(items)} tracks {what}", by="refusal")
            return False
        return True

    def _note_refused(self, items: list, taken: list) -> None:
        """One notice for a batch HQPlayer refused files of: what (the album,
        or the first track, and how many) — the channel words its causes. A
        batch it took whole ends the last one."""
        if not items:
            return
        refused = [it for it, t in zip(items, taken) if not t]
        if (diag.note_refused(refused, len(items), stream=_stream_mode()) if refused
                else diag.note_taken()):
            _notify_notices()

    def _lost_sight(self) -> None:
        """A build's held answer broke — HQPlayer went away or restarted
        mid-build (BuildWatch): its playlist is read on its first answer,
        and the poller, woken, asks again."""
        self._verify_return()

    # -- restart resilience -------------------------------------------------------

    def _adopt_hqp_playlist(self) -> None:
        """One-time bootstrap on attach: when OUR queue is empty but HQPlayer
        still holds a playlist — a backend restarted mid-listening with no
        queue stored (one of streams alone; the stored queue is restored
        before the attach, PlaybackManager._restore_persisted_queue) —
        import it so Now Playing and play tracking resume. This is NOT
        bidirectional sync; after adoption the canonical queue is
        authoritative again."""
        if len(self._queue):
            return
        try:
            with self._link.asking() as hqp:
                hqp_tracks = hqp.get_playlist()
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.info("adopt: HQPlayer playlist unavailable (%s)", e)
            return False
        if not hqp_tracks:
            return
        items = _items_from_hqp_tracks(hqp_tracks, self.endpoint_id)
        if items:
            self._queue.replace(items)
            logger.info("adopted %d tracks from the running HQPlayer playlist",
                        len(items))
            return True
        return False

    # -- status poll loop ------------------------------------------------------------

    def _poll_loop(self) -> None:
        link = self._link
        tick = 0
        said_unfinished = said_silent = None
        # The silent build the long word is read for: (its `since`, the
        # moment it turns long here, what it says) — BENCH-GUARD-1
        long_build: Optional[tuple] = None
        while self._running:
            silent = link.silent_since
            if silent is not None and silent != said_silent:
                # HQPlayer answered nothing past a short silence's wait (a
                # Stop's teardown): said at once, then asked with the
                # back-off of any silence — its answer ends it
                said_silent = silent
                self._emit_silence({"not_answering": NOT_ANSWERING})
            building = link.build.state
            if building is None and long_build is not None:
                # The long build is over: gone in it, that is said until
                # HQPlayer answers again (C4d, Q9); answered, nothing is
                if link.build.last_end() == "lost" and self._long_said is not None:
                    self._build_lost = {**self._long_said[1], "since": self._long_said[0]}
                long_build = self._long_said = None
            if building is not None and building["silent"]:
                # HQPlayer answers nothing while it builds: said from the
                # watch, not asked — the watch wakes the poller at the end,
                # and once at the moment the build turns long here (the
                # longest start this host's Benchmark measured within a
                # rate family, LONG_BUILD_FLOOR_S at least), when its word
                # says what such a change took here and how to leave it
                # (BENCH-GUARD-1). One it did not finish is said once, then
                # asked: HQPlayer may be back, and its answer ends it
                # (_register_failure says it again on each silence, an
                # HQPlayer gone is counted).
                unfinished = building.get("unfinished")
                quiet = building.get("not_answering")
                if not quiet and (long_build is None or long_build[0] != building["since"]):
                    # a build begun before the poller saw the last one end:
                    # that one's long word is no longer said (review round 2
                    # M2) — gone in it, that is said (round 3)
                    if self._long_said is not None and link.build.last_end() == "lost":
                        self._build_lost = {**self._long_said[1], "since": self._long_said[0]}
                    long_build, self._long_said = self._long_build(building), None
                long = long_build is not None and time.monotonic() >= long_build[1]
                if long:
                    # kept with the build: every word of it says it from here,
                    # a miss's past the build limit included (_register_failure)
                    self._long_said = (long_build[0], long_build[2])
                if not unfinished or building is not said_unfinished:
                    try:
                        if quiet:
                            # The Status a switch away holds: no build of ours
                            self._emit_silence({"not_answering": NOT_ANSWERING})
                        else:
                            self._emit_building(building)
                    except Exception:
                        logger.exception("HQPlayer's build was not said on the status")
                    if unfinished:
                        said_unfinished = building
                if not unfinished:
                    left = (None if long or long_build is None
                            else max(0.0, long_build[1] - time.monotonic()))
                    self._wake.wait(left)
                    self._wake.clear()
                    continue
            status = read_at = None
            playing = None
            reads = None
            sample = None
            left_state = left_lists = None
            left_gen = 0
            check_due = False
            miss = None         # (what was said, whether HQPlayer kept the connection silent)
            came_back = learned = False
            att = self._attempt
            parked = self._rate_refused     # parked before this tick's status is asked for
            try:
                hqp_playlist = listed = None
                # The canary's verdict needs its Status and its playlist read
                # with nothing of the node's between them: the queue as it
                # stood and the edits sent so far, taken before the Status
                # (a removal behind the entry read and one of that entry,
                # both landed between a Status and a playlist read after it,
                # made the node's own edits read as drift)
                edits = link.edits
                _, version, pending = self._queue.view()
                with link.asking(until=lambda: not self._running) as hqp:
                    status = hqp.get_status(wait=QUESTION_WAIT_S)
                    if status is None and not hqp.timed_out:
                        # The connection broke under the read: once more, on
                        # a fresh one — HQPlayer restarted answers it
                        status = hqp.get_status(wait=QUESTION_WAIT_S)
                    # When the status was asked for, its bytes going onto the
                    # connection: one asked before the outcome of an
                    # attempt's first transport command is no tick of it
                    # (Attempt.tick) — what HQPlayer held before the command
                    read_at = hqp.sent_at
                    if status is None:
                        miss = (hqp.last_error.message if hqp.last_error else "no status answer",
                                hqp.timed_out)
                    else:
                        # HQPlayer went away and came back — it ended a
                        # connection since the last answer (closed, reset or
                        # refused it: a restart drops the connection), or
                        # this is the first answer after failed ticks — it
                        # was gone for longer than one poll (a power cycle, a
                        # trial restart taking its time; another controller's
                        # cycle may have run meanwhile). Never a reconnect of
                        # our own after a silence. Its playlist is read NOW,
                        # not at the next canary tick: a restart drops the
                        # mirror, and the play press must know before it
                        # lands on an empty list (live, 2026-09-27). A tick it
                        # did not answer is no return. A restart only where
                        # its evidence is, and none where HQPlayer 6 counts
                        # its take on — it never restarted then, whatever
                        # connection was lost (since 2026-12-25): a connection
                        # it ended, a burst of
                        # ticks it did not answer — the one the node says it
                        # is not answering after (a hang the person ended by
                        # a restart) — or, on HQPlayer 6, its take counted
                        # afresh (a restart between two ticks, the node's
                        # own connection dropped at its wait: nothing
                        # refused, nothing ended). Answers late on the
                        # connections it kept, fewer than that, are
                        # HQPlayer slow (B-338).
                        ended = hqp.losses != self._losses
                        came_back = ended or self._failures > 0
                        afresh = self._counted_afresh(status, self._serial_seen)
                        if came_back:
                            # kept to the first status said: a miss between
                            # the return and it is no word against it
                            self._restart_told = self._restart_told or afresh is True
                        restart = afresh is not False and (
                            ended or self._failures >= STATUS_FAILURE_THRESHOLD or afresh is True)
                        if ended and restart:
                            # A restart counts its track_serial afresh — and
                            # ended any listen of ours itself, and the take
                            self._before = self._listen = self._take_by_node = None
                            self._restarted = True
                        self._losses = hqp.losses
                        self._asked_now(status, read_at, att)
                        if restart and status.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED):
                            self._keep_the_place(hqp.connected_at)
                        if came_back:
                            self._verify_return(may_be_restart=restart)
                            self._serial_before_return = self._serial_seen
                            self._library_check(answered=True)
                            self._rate_event("state", "lists")
                            self._configuration_due = True
                            self._configuration_silences = 0
                        active = (status.active_mode, status.active_filter,
                                  status.active_shaper, status.active_rate)
                        if any(active) and active != self._active_seen:
                            # What HQPlayer runs moved — a profile loaded in its
                            # own window among the causes: asked after the block
                            self._active_seen = active
                            self._configuration_due |= self._configuration_answers
                        if came_back or self._info_due:
                            # Back — or picked while it built, its attach
                            # asking nothing: what it says of itself
                            self._info_due = False
                            info = hqp.get_info(wait=QUESTION_WAIT_S)
                            learned = bool(info)
                            self._info = info or self._info
                    if status is not None and self._unexplained_take(status):
                        self._take_unread = True
                    before = self._before[0] if self._before is not None else None
                    if (status is not None and before is not None and status.track_serial is not None
                            and before.track_serial is not None and status.track_serial != before.track_serial):
                        # Who made the take that plays now: a command of the
                        # node's since the tick before (_TAKES), or HQPlayer,
                        # another controller, the person in its own window
                        self._take_by_node = self._took_at > self._before_at
                    foreign = self._foreign_in_step(status) if status is not None else None
                    edited = False
                    judged = None           # HQPlayer's playlist as this tick read and judged it
                    if status is not None and (self._verify_mirror
                                               or tick % DRIFT_CHECK_EVERY == 0
                                               or foreign is not None or self._take_unread):
                        mirror = self._mirror_moves
                        hqp_playlist = hqp.get_playlist()
                        if hqp.last_error is None:
                            listed = [t.get("uri") or "" for t in hqp_playlist]
                        # Judged against the queue and the mirror's state it
                        # was read with — never a read made while a mutation
                        # was in flight or a play press takes the queue
                        # again, nor one made over a change of the queue or
                        # an edit sent to HQPlayer since the Status (the two
                        # reads would be of two playlists), nor one HQPlayer
                        # did not answer (an empty list), and its verdict
                        # never applied over a change of the mirror made
                        # since (a loss: a replace HQPlayer refused whole,
                        # its Stop gone) — and before the slot below, which
                        # falls back on it. An entry not ours is spent only
                        # once judged.
                        if (hqp.last_error is None and not pending and self._pressed is None
                                and self._queue.view()[1:] == (version, False)
                                and link.edits == edits):
                            self._foreign_judged = foreign or self._foreign_judged
                            if self._judge_mirror(hqp_playlist, status, expect=mirror):
                                with self._verify_lock:
                                    self._verify_mirror = self._take_unread = self._return_may_be_restart = False
                                edited, judged = self._edited, listed
                    # Stopped while a benchmark run's measured mode is
                    # unchecked: judged at this rest (hqp_benchmark.check_measured)
                    check_due = (status is not None and status.state == PlaybackState.STOPPED
                                 and self.endpoint_id is not None
                                 and hqp_benchmark.unchecked_run(self.endpoint_id) is not None)
                    # Both asked, never one for the other: each fills its own
                    # cache, and a point stands beside a left run's notice too
                    if status is not None and self.endpoint_id is not None and any([
                            hqp_benchmark.left_pending(self.endpoint_id),
                            hqp_benchmark.point_pending(self.endpoint_id)]):
                        # A benchmark run left to the owner: what HQPlayer
                        # still holds of its test settings, for its notice;
                        # a check that left HQPlayer in another mode: whether
                        # it is back where it was found (the owner's switch)
                        left_gen = hqp_benchmark.watch_gen()
                        left_state = hqp.get_state()
                        if left_state is not None and hqp_benchmark.wants_lists(
                                self.endpoint_id, left_state["mode"]):
                            left_lists = {"modes": hqp.get_modes(), "rates": hqp.get_rates(),
                                          "filters": hqp.get_filters(),
                                          "shapers": hqp.get_shapers()}
                            # Each list is a question of its own, answered
                            # for the mode HQPlayer is in then: a SetMode
                            # between the State above and one of them — the
                            # owner's DSP change, another controller's — had
                            # SDM's lists kept as PCM's, and the notice named
                            # a PCM run's rate and modulator from them for
                            # good. Kept only where HQPlayer is still in the
                            # mode read before them; else asked again at a
                            # later answer
                            after = hqp.get_state()
                            if after is None or after["mode"] != left_state["mode"]:
                                left_lists = None
                    if att is None and status is not None:
                        att = self._advance(status, read_at, listed)
                    if att is not None and status is not None:
                        att.tick(status, STATE_NAMES.get(status.state, "unknown"), read_at,
                                 hqp_meter.meter.seen())
                        if att.due(time.monotonic()) is not None or att.stopped_at_start():
                            # Judged on what HQPlayer holds NOW, read in the
                            # same tick — and a track it stopped on at its
                            # start at once, when the rate check says why.
                            reads = self._close_reads(hqp, att)
                    watched = self._attempt
                    if (status is not None and self._rate_due is not None and self._pressed is None
                            and not self._queue.view()[2] and (watched is None or watched.t0 is not None)):
                        # The held rate check's questions: begun only while no
                        # mutation or play press runs and a watched intent's
                        # first transport command has gone — the intent watched
                        # now, one since this tick began among them. Checked
                        # once, before they go one at a time: what begins
                        # meanwhile has the rest pass between its commands
                        self._rate_read(hqp)
                    now = time.monotonic()
                    passed = self._pass_by(status, read_at) if status is not None else None
                    playing = self._playing(status) if status is not None else None
                    if playing is not None and self._sampler.due(
                            status, ours=playing[1] is not None,
                            engine=self._info.get("engine"), now=now,
                            metering=hqp_meter.meter.metering()):
                        dsp = hqp.get_state()
                        if dsp is not None:
                            self._rate_sampled(dsp)
                        if dsp is None:
                            self._sampler.taken(now)    # lost with the read: the next waits its turn
                        elif self._sampler.steady(dsp, now):
                            self._sampler.taken(now)
                            sample = (status, dsp)

                if not self._running:
                    break               # detached meanwhile: what it heard acts on nothing
                if status is not None and status.state.known and self._configuration_due:
                    self._ask_configuration(link)
                if left_state is not None:
                    hqp_benchmark.note_left(self.endpoint_id, left_state, left_lists)
                    hqp_benchmark.note_point(self.endpoint_id, left_state, left_gen)
                if check_due:
                    hqp_benchmark.check_measured(self.endpoint_id, self._link, status,
                                                 gave=self.gave)
                if came_back or learned:
                    self._note_info()
                if came_back:
                    hqp_meter.meter.hqplayer_back()
                # Only when it answered: a trial-stopped Embedded takes the
                # connection and closes it at once, tick after tick.
                if status is not None and (came_back or self._recover_due):
                    self._recover_due = False
                    self._recover()

                if status is not None and not status.state.known:
                    # A state the SDK does not name (Embedded said 5 while it
                    # started a play): it answered, nothing to act on — the
                    # last good status stands, no listen closes, no miss.
                    self._failures = 0
                elif status is not None:
                    self._failures = self._silent_misses = 0
                    if status.track_serial is not None:
                        self._serial_seen = status.track_serial
                    link.saw_answer(self._losses, status.track_serial)
                    if self._other_refused is not None and (
                            (status.state == PlaybackState.PLAYING and status.position > 0)
                            or (listed is not None
                                and [t.get("uri") for t in hqp_playlist] != self._other_refused[3])):
                        # HQPlayer sounds an entry, or holds another playlist than the
                        # one its refusal was read on: that refusal is over (§6.1 P12)
                        self._other_refused = None
                    if (self._refusal_read is not None and status.state == PlaybackState.STOPPED
                            and listed is not None):
                        self._read_refusal_again(status, [t.get("uri") for t in hqp_playlist])
                    self._judge_start(status, playing)
                    if self._judge_rest(status, playing):
                        # The spot set on this reading: what HQPlayer reads, said with it
                        playing = self._playing(status) or playing
                    link.build.answering(_building(status) and self._embedded())
                    hqp_meter.meter.set_gain(None if status.track_gain is None
                                             else status.volume + status.track_gain)
                    if playing is not None and playing[1] is not None and not playing[2]:
                        self._last_read = playing[1]
                    prev, prev_at = self._before, self._before_at
                    if status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
                        self._unheard = None
                    elif prev is not None and self._goes_on(prev[0], status):
                        self._unheard = (self._moves_on_to(prev[1]), 0.0)
                    self._before, self._before_at = (status, playing), read_at
                    if prev is not None:
                        self._at_horizon(prev, status)
                    if (parked and self._rate_refused and not self._rate_woken
                            and status.state == PlaybackState.PLAYING and playing is not None
                            and playing[1] is not None and not playing[2]):
                        # Parked on a refused list: HQPlayer playing a slot of
                        # ours shows its output answers — asked again, once a
                        # park, never on the park's own tick, whose status was
                        # asked for before the refusal; State with the lists,
                        # the mode free to have moved meanwhile
                        self._rate_woken = True
                        self._rate_event("state", "again")
                    if self._rate_pending is not None:
                        pending, self._rate_pending = self._rate_pending, None
                        self._rate_judge(pending, playing)
                    elif (playing is not None and playing[0] and self._rate_reads is not None
                          and playing[0] != self._rate_slot):
                        self._rate_event()      # the slot of ours HQPlayer reads moved
                    served = self._rate_notice_now(status, playing, read_at)
                    if served != self._rate_served:
                        self._rate_served = served
                        _notify_notices()
                    if status.state == PlaybackState.PLAYING and diag.late_start(
                            diag.tick_of(status, "playing", read_at), self._queue.generation,
                            hqp_meter.meter.seen()):
                        _notify_notices()
                    position = self._clocked(status, read_at, att)
                    length = None
                    runs_on = self._runs_on(status, read_at)
                    if runs_on:
                        # The entry moved to, at its start, its length the
                        # queue's until HQPlayer gives its own
                        position = 0.0
                        item = playing[1] if playing is not None else None
                        length = (item.duration_seconds if item is not None else None) or 0.0
                    if playing is not None:
                        # The slot playing on, its position moving since the
                        # tick before on the same take — a Seek's second, a
                        # resume's, is no move: none sent since that tick —
                        # and the DSP keeping up: a failure judged on it
                        # explains nothing now.
                        moving = (status.state == PlaybackState.PLAYING and playing[1] is not None
                                  and prev is not None and prev[0].state == PlaybackState.PLAYING
                                  and prev[1] is not None and prev[1][1] is playing[1]
                                  and prev[0].track_serial == status.track_serial
                                  and status.position > prev[0].position
                                  and (self._seek_mark is None or self._seek_mark[1] <= prev_at))
                        if (moving and (status.process_speed is None or status.process_speed >= 1.0)
                                and diag.note_playing(playing[0], self._queue.generation)):
                            _notify_notices()
                        self._held_by_another, self._held_read_at = playing[2], read_at
                        self._held_paused = playing[2] and status.state == PlaybackState.PAUSED
                        self._held_stopped = status.state == PlaybackState.STOPPED
                        self._verdict_playlist = [t.get("uri") for t in hqp_playlist or ()]
                        took = self._note_listen(status, playing, position, read_at, prev_at, edited=edited,
                                                 moving=moving and not runs_on, playlist=judged)
                        if not took and att is not None and self._advance_taken(att, status, playing, judged):
                            took = True
                        if took:
                            # The spot set on this tick: what HQPlayer reads, seen as the next tick sees it
                            playing = self._playing(status) or playing
                            if att is not None and att.t0 is not None:
                                # The start watched, taken over in its window
                                # — a start of the node's, or HQPlayer's own
                                # advance onto an entry of ours: judged on
                                # what HQPlayer did with it before, never on
                                # the other controller's playlist, whose read
                                # this is — its window run out by it or not
                                att.supersede()
                                reads = None
                        self._taken_over(playing)
                        if moving and not runs_on:
                            # A transit answer's position is the entry before's,
                            # running on: nothing of this one played yet
                            self._spot_played(playing, read_at)
                        self._read_ours = playing[1]
                        self._last_tick = self._status_of(
                            status, playing, position, length,
                            taken=self._listen_held(status, playing))
                        self._let_go(passed)
                        afresh, self._restart_told = self._restart_told, False
                        self._say(replace(self._last_tick, extra={**self._last_tick.extra, "afresh": True})
                                  if afresh else self._last_tick)
                        if att is not None:
                            self._plays_on(att)
                        if self._restarted and (status.state != PlaybackState.STOPPED
                                                or self._mirror != "lost"):
                            # Said marked: HQPlayer sounds or holds a track
                            # again, or holds the queue — the restart is over
                            self._restarted = False
                        if self._reconverge_due and link.owed is None and self._takes_it_now(status):
                            # Once per loss: HQPlayer answers again — the add it
                            # owed among it — and gets the queue back. Only after
                            # this read is said: the hand-over holds a person's
                            # word for its end, and the word is decided on the
                            # status said last (a Previous's "restart the track")
                            # — said before it, that status is the restarted
                            # HQPlayer's, never the track it played before (B-282).
                            # A pass that says nothing leaves it due for the next,
                            # as does one that finds HQPlayer where it takes none
                            # (_takes_it_now): asked of this very reading.
                            self._start_reconverge()
                    if diag.note_answered():
                        _notify_notices()
                    if sample is not None:
                        self._write_sample(*sample)
            except Building:
                # A command's answer turned into a build while this tick
                # waited for the connection: said at the top
                continue
            except Dropped:
                # The link was let go or lent: this poller is being stopped
                pass
            except (BrokenPipeError, ConnectionError, OSError) as e:
                miss = (str(e), False)
            except Exception as e:
                logger.exception("HQPlayer status tick failed")
                miss = (str(e), False)
            if not self._running:
                break
            if miss is not None:
                self._register_failure(silent=miss[1])
                if att is not None:
                    att.miss(miss[0], silent=miss[1])
            if (att is not None and reads is not None and att.due(time.monotonic()) is None
                    and diag.names_cause(self._facts(att, reads)["rate"])):
                att.request_end("refused")
            self._settle(att if att is not None and att.due(time.monotonic()) is not None
                         else None, reads)
            if self._said is not None and self._start_under_way() != self._said_starting:
                # A start ended, or began, after this pass said the status — an
                # attempt closed on a read HQPlayer did not answer (gone: five
                # misses and their back-off before it says so), one closed or
                # watched while the pass ran: said again now
                try:
                    self._say(self._said)
                except Exception:
                    logger.exception("HQPlayer's start under way was not said again on the status")

            # Back off when HQPlayer stops answering. It accepts the TCP
            # connect but doesn't reply to <Status/> (control thread busy
            # under DSP load), so each retry is a connect->read-timeout->
            # disconnect churn cycle that only piles load onto an already-
            # struggling control port. Exponential backoff (2,4,8..15s) lets
            # it recover; a successful poll resets to 1s. Capped at 15 s —
            # the WSL2→Windows hop flaps for seconds at a time, and a 30 s
            # cap kept the UI on "disconnected" long after HQP was back.
            self._wake.wait(timeout=_poll_interval(max(self._failures, self._silent_misses)))
            self._wake.clear()
            tick += 1

    # -- the held rate check (hqp_rate_check), the notice's source --------------------

    def _rate_event(self, *asks: str) -> None:
        """An event the held rate check is judged again after, at the
        poller's next tick: a queue change, a DSP change of this node's,
        HQPlayer coming back, the slot read moving, a sampled State that
        differs. `asks`: what that tick reads first — "state" (a new queue
        generation, a DSP change, a return, the attach, a park's first play
        of a slot of ours), "lists" (none held,
        a return, the mode moved), "again" (a DSP change of this node's, the
        first play of a slot of ours after a park: either may change a list
        HQPlayer refused); nothing: judged again on what is held."""
        with self._rate_lock:
            self._rate_due = (self._rate_due or set()) | set(asks)
            self._rate_events += 1

    def _rate_read(self, hqp: HQPlayerClient) -> None:
        """The questions the due event asks, on the poller's tick: State
        when asked or none is held, the four lists when asked, none held or
        the mode changed. The event stays due until HQPlayer has answered
        them all — a question it leaves unanswered or a build asks again
        next tick, as does an event raised meanwhile — and what they read,
        with the queue generation, waits for a tick's judgement
        (_rate_pending): a tick that ends before it does not lose it. A list
        HQPlayer refuses (no output device) parks the check instead: it is
        asked again only after an event that can change the answer —
        HQPlayer back or the mode moving ("lists"), a DSP change of this
        node's or the first time HQPlayer plays a slot of ours after the park
        ("again", once a park) — and any other event is spent unasked. The
        park and its end are said once each. The lists are asked again, too,
        at any event after this machine's HQPlayer saved its settings anew,
        a park's included: an output setting changed in its own window ("48k
        DSD", the device) changes the rates it lists with no mode moved and no
        return (B-32). The file itself raises no event — no watch on a
        mount that may send none — so a finding it moves waits for the next
        event of the check, however long HQPlayer stands still."""
        import hqp_library
        with self._rate_lock:
            asks, raised = set(self._rate_due or ()), self._rate_events
        again = self._rate_refused
        saved = None if _stream_mode() else hqp_library.local_engine()
        if again and not asks & {"lists", "again"} and saved is self._rate_settings:
            self._rate_spent(raised)
            return
        held = self._rate_reads
        generation = self._queue.generation
        state = hqp.get_state() if "state" in asks or held is None else held[0]
        lists = held[1] if held is not None else None
        if state is not None and (lists is None or again or "lists" in asks
                                  or state.get("mode") != held[0].get("mode") or saved is not self._rate_settings):
            lists, refused = {}, []
            for name, ask in (("modes", hqp.get_modes), ("rates", hqp.get_rates),
                              ("filters", hqp.get_filters), ("shapers", hqp.get_shapers)):
                lists[name] = ask()
                if lists[name] is None and hqp.last_error is not None and hqp.last_error.result == "Error":
                    refused.append(name)
            if refused:
                self._rate_park(refused)
                self._rate_reads = (state, None)
                self._rate_settings = saved
                self._rate_spent(raised)
                return
        if state is None or any(v is None for v in lists.values()):
            return
        if self._rate_refused:
            self._rate_refused = False
            logger.info("HQPlayer answers its lists again: the rate check judges anew")
        self._rate_spent(raised)
        self._rate_reads = (state, lists)
        self._rate_settings = saved
        self._rate_pending = (state, lists, generation)

    def _rate_park(self, refused: list) -> None:
        """A list HQPlayer refused parks the held check, said once a park: a
        re-ask refused again keeps it, its first play's re-ask spent."""
        if not self._rate_refused:
            logger.info("HQPlayer refused its %s: the rate check waits for an event that can change "
                        "the answer", " and ".join(f"{name} list" for name in refused))
            self._rate_refused, self._rate_woken = True, False

    def _rate_spent(self, raised: int) -> None:
        """The due event done with — read for its judgement, or parked on a
        refusal — unless another was raised since it was taken."""
        with self._rate_lock:
            if self._rate_events == raised:
                self._rate_due = None

    def _rate_sampled(self, dsp: dict) -> None:
        """A State the DSP sampler read while HQPlayer played: a setting the
        held check did not judge — changed in HQPlayer's own window — is
        held instead and judged again, its lists read anew when the mode
        moved — while a refused list parks the check, only a moved mode asks
        again."""
        held = self._rate_reads
        knobs = ("mode", "rate", "filter1x", "filterNx", "shaper")
        if held is not None and any(dsp.get(k) != held[0].get(k) for k in knobs):
            # Another mode's lists number its selection otherwise: none is
            # held for it until they are read again (a put-back named from
            # them would name other filters — B-305)
            self._rate_reads = (dsp, held[1] if dsp.get("mode") == held[0].get("mode") else None)
            self._rate_event(*(("lists",) if dsp.get("mode") != held[0].get("mode") else ()))

    def _rate_judge(self, reads: tuple, playing: Optional[tuple]) -> None:
        """The held rate check judged again, outside the poller's questions:
        the queue's source rates from the slot HQPlayer reads to the end, in
        one query, at the setting held — the node's own atlas copy among
        what speaks, as on the HQPlayer screen."""
        import hqp_library
        state, lists, generation = reads
        slot = playing[0] if playing is not None and playing[0] else 1
        try:
            src = hqp_load.sources([it.opener() for it in self._queue.snapshot()[slot - 1:]])
        except psycopg2.Error as e:
            # A database that cannot answer costs the notice its judgement,
            # never the poll: it is not HQPlayer failing
            logger.warning("The queue's source rates not read for the rate check: %s", e)
            return
        overlay = settings.hqp_atlas_overlay
        inputs = hqp_rate_check.inputs(
            state, lists["modes"], lists["rates"], lists["filters"], lists["shapers"],
            adaptive=None if _stream_mode() else hqp_library.local_engine().adaptive_rate,
            atlas=hqp_atlas.read(hqp_atlas.SHIPPED, Path(overlay) if overlay else None),
            engine=self._info.get("engine"))
        self._rate_check, self._rate_gen, self._rate_slot = hqp_rate_check.check(inputs, src), generation, slot

    def _rate_notice_now(self, status, playing: Optional[tuple], read_at: float) -> Optional[dict]:
        """What the notices channel serves of the held check: while HQPlayer
        plays or pauses a slot of ours that can play and tracks it will or
        may refuse lie ahead — a started slot a finding says will stop
        speaks through its verdict instead, another controller's playlist
        through nothing. On a tick whose slot is not the one the check was
        judged for (judged again at a later tick, unless the check is parked
        or its judgement fails), or that gives no verdict (HQPlayer opening
        an entry, a queue edit in flight on an HQPlayer whose Status names no
        URI: withdrawn there, the notice came back at the next tick — two
        wakes for nothing), what the tick before served for this queue,
        setting and rate list stands, and none is served otherwise. The slot a "may"
        names: while its take starts — under a second past the position the
        take's first status read (a start at a spot, as a resume after a
        rebuild is, reads the spot at once; a Seek sent after that status was
        asked moves the position with nothing heard, and the take starts anew
        at the status after it; a filter HQPlayer builds before it refuses
        shows one playing status) — what the tick before served
        stands in the same way; past it the take plays, and
        the notice says the other tracks' findings, never that rate's "may":
        a stop is the verdict's. A "may" HQPlayer disproved is said no more
        anywhere at that setting and engine while HQPlayer stays attached
        (rate_heard): heard once its own Status names that source rate, the
        check's output rate and the filter the "may" names, playing past
        that second with the DSP keeping up. Its onset is new whenever this
        backend serves the notice for a queue generation, setting (Check.key)
        or rate list (Check.rates, where the adaptive rule reads it: a list
        read anew moves its findings with no knob moved) other than the last
        it served it for,
        its first serving included (an attach is a new backend), or a
        "cannot play" while the onset is a "may not play" one — once for
        them — and the same while it serves it for that one, a gap included
        (a source rate joining
        the refused ones in the same generation changes the words only, but
        for that turn), and the module's words."""
        check = self._rate_check
        if (check is None or not check.groups or check.started_refused
                or self._rate_gen != self._queue.generation
                or status.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                or (playing is not None and (playing[1] is None or playing[2])) or self.drift):
            return None
        judged = (self._rate_gen, check.key, check.rates)
        kept = (self._rate_served if self._rate_onset is not None
                and self._rate_onset[0] == judged else None)
        if playing is None or playing[0] != self._rate_slot:
            return kept
        unsaid = self.rate_heard(check.key)
        if check.started_may and check.first not in unsaid:
            take, seek = (self._rate_gen, playing[0], check.key, status.track_serial), self._seek_mark
            if (self._rate_take is None or self._rate_take[0] != take or status.position < self._rate_take[1]
                    or seek is not None and seek[1] > self._rate_take[2]):
                # a position read earlier starts it anew, and so does a Seek
                # sent after the first status was asked: a resume's own, or
                # one while HQPlayer builds, moves it with no sound out
                self._rate_take = (take, status.position, read_at)
            if status.position - self._rate_take[1] < 1.0:
                return kept
            if (status.state == PlaybackState.PLAYING
                    and (status.process_speed is None or status.process_speed >= 1.0)
                    and status.src_rate == check.first and not status.src_sdm
                    and status.active_rate == check.rate and status.active_filter == check.started_may):
                unsaid = unsaid | {check.first}
                self._rate_heard[(check.key, self._info.get("engine"))] = unsaid
            unsaid = unsaid | {check.first}     # the take plays: the notice leaves its rate to the verdict
        data = hqp_rate_check.notice(check, unsaid)
        if data is None:
            return None
        may = all(g.why == "may" for g in check.groups)
        if self._rate_onset is None or self._rate_onset[0] != judged or (self._rate_onset[2] and not may):
            self._rate_onset = (judged, datetime.now(timezone.utc).isoformat(), may)
        return {"since": self._rate_onset[1], "data": data}

    def rate_heard(self, key: tuple) -> frozenset:
        """The source rates a "may" of the rate check named that HQPlayer was
        heard playing at the setting `key` (Check.key) on the engine it runs
        now, since this backend attached: disproved there, said no more on
        the screen, in the notice or by the assistant."""
        return self._rate_heard.get((key, self._info.get("engine")), frozenset())

    def rate_notice(self) -> Optional[dict]:
        """The rate check's notice as the poller last judged it, for the
        notices channel (routers.settings._notice_items): {since, data}, or
        None."""
        return self._rate_served

    def _ends_ours(self, status) -> bool:
        """Is this tick HQPlayer's own advance from an entry of ours: stopped,
        its track_serial one more than the tick before, which played an entry
        of ours to its last seconds with one after it?"""
        before, playing = self._before or (None, None)
        return not (before is None or playing is None or playing[1] is None or playing[2]
                    or not self._goes_on(before, status)
                    or status.track_serial is None or before.track_serial is None
                    or status.track_serial != before.track_serial + 1)

    @staticmethod
    def _goes_on(before, status) -> bool:
        """Did HQPlayer, playing at the tick `before`, stop where it goes on by
        itself: in an entry's last seconds, with one after it?"""
        return (before.state == PlaybackState.PLAYING and status.state == PlaybackState.STOPPED
                and 1 <= before.track_index < before.tracks_total
                and before.length > 0 and before.position >= before.length - diag.ADVANCE_END_S)

    def _moves_on_to(self, playing: Optional[tuple]) -> Optional[QueueItem]:
        """The slot after the one HQPlayer played (`playing`, as _playing says
        it), found by its item in the queue as it stands (a removal before it
        moves the entries) — or, a radio's clear having taken that one, the
        slot it kept (_went_on): only a mirror — the whole playlist, its tail
        from the entry read, or one left "behind" the queue meanwhile — names
        the entry it moves on to."""
        if playing is None or playing[1] is None or (
                self._mirror not in ("step", "tail") and (self._mirror, self._lost_by) != ("lost", "behind")):
            return None
        layout = self._layout()
        index = self._queue.index_of(playing[1])
        passing = self._passing
        if index is None and passing is not None and passing.item is playing[1]:
            index = self._out_at(passing, layout.items)     # the node's own removal played out
        went = self._went_on
        if index is None and went is not None and went[0] is playing[1]:
            return went[1]
        return self._queue.item_at(layout.held(index + 1)) if index is not None else None

    def _unexplained_take(self, status) -> bool:
        """Did HQPlayer's take move (its track_serial past the tick before's)
        with no command of the node's that makes it take an entry sent since
        that tick was asked for (_TAKES)? Then its playlist is read at this
        tick: another controller's start (Roon's) hands it an entry its
        Status may not name, which the layout would read as the queue's slot
        until the canary — a listen and a scrobble of a track that did not
        sound. It reads, never assumes: a natural advance through our own
        playlist reads as ours, at the cost of one PlaylistGet — the stopped
        tick of HQPlayer's own advance from an entry of ours (_ends_ours)
        among them: the entry it moved onto may be one another controller
        put behind ours (Roon's Play Now on a link it kept, ROON-COEX F9),
        and only the playlist tells (_advance). Called on the poller."""
        before = self._before[0] if self._before is not None else None
        return (before is not None and status.track_serial is not None
                and before.track_serial is not None and status.track_serial > before.track_serial
                and self._took_at <= self._before_at)

    def _advance(self, status, read_at: float, playlist: Optional[list]) -> Optional[diag.Attempt]:
        """HQPlayer's own advance as an attempt of its own (diag.advance):
        this tick stopped, its track_serial one more than the tick before,
        which played an entry of ours to its last seconds with one after it
        (_ends_ours) — while no intent of ours is watched and no mutation or
        play press runs, watched from `read_at`, when this tick's status was
        asked for. Only onto an entry the node gave: `playlist`, HQPlayer's
        as this tick read it (None: not answered), holds the entry after the
        one it played (_after_in), and one another controller put there — or
        none, its playlist cleared or cut since — is no advance of ours: the
        take moved onto an entry the node never gave, a takeover
        (_note_listen), and an attempt opened for it was judged on that
        controller's playlist ("HQPlayer refused the file", ROON-COEX
        §12.5). On this machine its log is followed while the attempt waits
        (diag.LogFollower). Called on the poller."""
        if not self._ends_ours(status) or self._pressed is not None or self._queue.view()[2]:
            return None
        before, playing = self._before
        if playlist is not None:
            onto = self._after_in(playlist, playing[1], before.track_index)
            if onto is None:
                # An entry nothing names (a stream's token of an earlier
                # process, the layout's word for it): the one at the place
                # after the one the status named
                onto = playlist[before.track_index] if before.track_index < len(playlist) else ""
            if not onto or not self.gave(onto, self._layout()):
                return None
        att = diag.advance(before.track_index, status.track_serial, before.output_delay, read_at,
                           status.at)
        goes_to = self._moves_on_to(playing)
        if goes_to is not None:
            att.aim(goes_to)
        hqp_meter.meter.watch(att.id, self._meter_attachment)       # before anyone can close it (_watch)
        with self._att_lock:
            began = self._attempt is not None
            if not began:
                self._attempt = att
        if began:
            hqp_meter.meter.unwatch(att.id)
            return None             # an intent of ours began meanwhile: its attempt sees it
        if diag.log_source(self._link, self._info)["kind"] == "local":
            att.follow(self._info, self.poke)
        return att

    def _playing(self, status, *, mutating: bool = False) -> Optional[tuple]:
        """Which queue slot HQPlayer reads: (index, item, foreign), or None —
        no verdict this tick. Its entry names our slot through the layout
        only while its playlist is our mirror, and the canary compares the
        two every DRIFT_CHECK_EVERY ticks — an entry started in HQPlayer's
        own window was tracked and scrobbled as the queued track at that
        place until then. So every tick checks the entry its status names
        against one view of the queue: ours at the slot the layout names,
        ours at another (the nearest), or not ours; a slot is the entry when
        the hand-over or the URI itself names it — playing, paused or
        stopped.

        No verdict while HQPlayer opens an entry (PLAYING at track 0 and
        length 0 — the slot comes with the next tick), nor for an entry the
        queue does not hold at that slot while a mutation is in flight: a
        replace plays its first track before the queue commits, a removal
        shifts HQPlayer's entries first — a slot read off the queue before
        the commit names another item after it. A mirror step of this backend
        asks `mutating`: the mutation in flight is its own, under the queue
        lock, and the queue it judges is the one it acts on. With nothing
        that names the entry (no URI from this build; a stream token of an
        earlier session) the layout's slot stands while the playlist is our
        mirror — no verdict while a mutation is in flight or a take that
        moved by no command of ours is still unread against the playlist —
        and elsewhere a busy entry is not ours, a stopped one no slot.

        Stopped where the play press resumes (a spot), HQPlayer names the
        slot of the spot: it is the one Now Playing shows and a queue edit
        anchors on, whatever entry HQPlayer's own pointer rests on. A slot
        the queue let go while HQPlayer reads it is ours at no slot while it
        plays out (_Passing). An entry this attachment handed it that it
        plays or pauses is its slot's though the layout holds that slot no
        more — its way in read again under it, a stream to come now (since
        2026-11-24: read as another controller's, it cut the listen that
        went on sounding)."""
        items, version, pending = self._queue.view()
        busy = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        if not busy:
            spot = self._spot_at() if status.state == PlaybackState.STOPPED else None
            if spot is not None:
                return spot[0], items[spot[0] - 1], False
        passing = self._plays_out(status)
        if passing is not None:
            return 0, passing.item, False       # the node's own removal plays out
        entry = Entry.read(status)
        if entry is None:
            return None if busy else (0, None, False)
        layout = self._layout(items)
        slot = layout.slot(entry)
        readings = self._readings(status.uri)
        if not readings:
            if self._mirror == "step" and slot is not None:
                if not mutating and (pending or self._take_unread):
                    # Nothing names the entry, and the playlist it stands in
                    # may be another controller's now: a take that moved with
                    # no command of ours is unread yet (_unexplained_take),
                    # or a mutation in flight holds the read — no verdict
                    return None
                return slot, items[slot - 1], False
            return 0, None, busy
        key = (status.uri, entry, slot, version, busy)
        cached = self._verdict
        if cached is not None and cached[0] == key:
            return cached[1]
        # A gap is never the entry HQPlayer reads, though it may be the same
        # track as a slot HQPlayer holds
        found = next((j for j in _outward(slot or layout.near(entry), len(items))
                      if layout.entry(j) is not None
                      and any(_reads_item(r, items[j - 1]) for r in readings)), None)
        if found is None and busy and self._handed_here(status.uri):
            # No slot it holds — yet an entry this attachment handed it, for a
            # slot whose way in was read again under it (what opens here
            # changed, its file left the library: a stream to come now): the
            # entry keeps its own end of the file, and is that slot's until
            # HQPlayer leaves it — never another controller's
            found = next((j for j in _outward(layout.near(entry), len(items))
                          if any(_reads_item(r, items[j - 1]) for r in readings)), None)
        if pending and not mutating and found != slot:
            return None
        verdict = (found, items[found - 1], False) if found else (0, None, busy)
        if not pending:
            self._verdict = (key, verdict)
        return verdict

    def _readings(self, uri: str) -> list:
        """What names the entry at `uri`: the hand-over (_handed) and the URI
        itself (_reading) — a CUE image whose cut failed was handed for every
        slice, so neither alone settles the slot."""
        if not uri:
            return []
        from streaming import service as streaming_service
        proxy = streaming_service.get_proxy()
        ours = f"{self._url_host}:{proxy.port}" if proxy is not None else ""
        return [r for r in (_handed(uri), _reading(uri, proxy, ours)) if r is not None]

    def _plays_out(self, status) -> Optional[_Passing]:
        """The node's own removal HQPlayer still plays or pauses as `status`
        finds it (_Passing): in the take it was removed in — at the entry it
        reads where HQPlayer names no take (HQPlayer 5) — naming that track
        (where the entry names anything); None otherwise."""
        passing = self._passing
        if (passing is None or status.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                or (status.track_serial != passing.take if passing.take is not None
                    else Entry.read(status) != passing.entry)):
            return None
        readings = self._readings(status.uri)
        if readings and not any(_reads_item(r, passing.item) for r in readings):
            return None
        return passing

    def _out_at(self, passing: _Passing, items: list) -> int:
        """How many of the queue's slots (`items`) the node's own removal
        playing out stands behind."""
        return place_behind(passing.head, items)

    def _pass_by(self, status, read_at: float) -> Optional[_Passing]:
        """The poller's word on the node's own removal playing out: a tick
        asked after the removal's own read that finds HQPlayer there keeps
        the entry it reads; one that finds it elsewhere, or at rest, finds
        it passed — unless a newer removal took its place meanwhile — and
        returns it, for the poller to let go with the tick that names what
        HQPlayer reads instead (_let_go): till then Previous counts from its
        place, never from the last tick's slot, the one removed. Stopped on
        it (a Stop, HQPlayer's own), the play press goes on with what
        followed it: the spot, unless one stands."""
        passing = self._passing
        if passing is None or read_at <= passing.read_at or not status.state.known:
            return None
        if self._plays_out(status) is not None:
            passing.entry = Entry.read(status) or passing.entry
            return None
        if self._passing is not passing:
            return None
        if (status.state == PlaybackState.STOPPED and Entry.read(status) == passing.entry
                and any(_reads_item(r, passing.item) for r in self._readings(status.uri))):
            after = self._queue.item_at(self._out_at(passing, self._queue.snapshot()) + 1)
            if after is not None:
                with self._spot_lock:
                    if self._spot is None:
                        self._spot, self._spot_gen = (after, 0), self._spot_gen + 1
        return passing

    def _let_go(self, passed: Optional[_Passing]) -> None:
        """The removal HQPlayer passed (_pass_by) is the node's no more — as
        the tick that names what HQPlayer reads instead becomes the last,
        unless a newer removal took its place meanwhile."""
        if passed is None:
            return
        with self._passing_lock:
            if self._passing is passed:
                self._passing = None

    def _note_listen(self, status, playing: tuple, position: float, read_at: float,
                     prev_at: float, *, edited: bool = False, moving: bool = False,
                     playlist: Optional[list] = None) -> bool:
        """The node's own listen, and another controller cutting it. A tick
        that finds HQPlayer playing or pausing a slot of ours — named by what
        its entry is, never by its place alone: the layout's slot for an
        entry nothing names may be another controller's stream — is the
        listen's latest reading: its item, the second handed on, the take,
        whether it is in its last seconds, whether its position moved on its
        take (`moving`, the spend's evidence: _spot_played) — the hold before
        a verdict keeps only a listen that moved (_listen_held: the one
        PLAYING answer of a start HQPlayer refuses held nothing), while a
        takeover in a start's first seconds cuts it all the same (D3.2) — and
        the spot's generation then: a spot set or moved since that reading
        (D6's at a refused start, the person's move of it) is the node's
        newer word, and no verdict puts the spot back over it. The first tick after it that finds
        HQPlayer playing or pausing an entry not ours judges it, once:
        another controller's start cut the listen — the take moved once since
        that reading (where HQPlayer names no take, the tick before was the
        listen's own) and the listen had not ended by then (_ended) — and
        the spot stays at that slot and second: Now Playing names its track,
        saying another app took HQPlayer (_status_of), Play takes HQPlayer
        back there, and it is erased as any spot is, with its item or once a
        start from it is taken. A listen the node's own word ended before
        cut nothing — a Stop, a start, a Seek or a clear of ours — and nor
        did one HQPlayer moved on from by itself first (the other
        controller's start then two takes past the listen's); a verdict that
        turned on the same take is no start of anyone's. Another controller
        then took an idle HQPlayer: no spot, and Play starts as from a stop.
        A listen read in its last seconds cut nothing either, but its track
        counted as played: where the take then moves onto an entry the node
        never gave — the first tick after it that reads such an entry playing
        or paused (not one the node handed that the queue names no more:
        HQPlayer's own advance onto it), or the stopped tick whose playlist,
        read there, tells where the take went (_onto_another: the entry after
        ours one another controller put behind it, Roon's Play Now on a link
        it kept; or our entry gone from that controller's playlist) — where
        HQPlayer names the take that moved — the takeover leaves the spot at
        the slot after it, at 0:
        Play goes on where the queue would have gone, never from its head
        (the owner's listening check, ROON-COEX §12.5), and no listen is
        held; at the queue's last slot none follows — no spot, and Play does
        what it does at the queue's end. A playlist that tells the take went
        on to an entry of the node's, or to none (the playlist's end), is
        HQPlayer's own advance or end: that listen is over and judges nothing
        later — another controller starting on the HQPlayer it left idle
        takes nothing; one that takes it while that advance is still under
        way leaves the spot at the advance's entry (_advance_taken). Where
        HQPlayer names no take (HQPlayer 5), a listen in its last seconds —
        or long enough ago to have played out — cuts nothing and leaves no
        spot, as before: nothing there tells a takeover from a start on an
        HQPlayer left idle, and time is no evidence of what played. Ticks
        between that find neither — the other controller's Stop on our entry,
        its cleared playlist — leave the listen as it was.

        The takeover is the node's too where nothing of the other
        controller's ever plays (ROON-COEX F7: a rate HQPlayer's output
        family refuses, Roon's Play sent again and again): a tick after the
        listen's reading whose playlist the canary read holding an entry the
        node never gave HQPlayer (`edited`) — HQPlayer playing or pausing
        nothing of ours, the take moved since that reading, the listen not
        ended by then — judges it the same way, whatever HQPlayer plays or
        refuses. An edit before the take moved leaves the listen for the
        tick that sees it move. Where HQPlayer names no take (HQPlayer 5),
        only a listen read while the playlist was the queue's mirror is
        judged so: an entry already there then is no newer word than the
        listen. Either verdict on a listen it cut marks that listen's item
        (`_cut`): the play tracker holds that listen, as a pause holds it,
        until HQPlayer plays or pauses an entry of ours again (_listen_held);
        and every verdict that leaves a spot stands until then (`_takeover`:
        _takeover_spot). `playlist`: HQPlayer's as this tick read and judged it
        (None: not read, or its verdict did not stand). Whether this tick
        judged a takeover that left a spot. Called on the poller."""
        busy = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        if busy and playing[1] is not None and not playing[2]:
            # HQPlayer reads an entry of ours again
            self._cut, self._takeover, self._took_event = None, False, None
            listen = self._listen
            if playing[0] and self._readings(status.uri):
                same = listen is not None and listen.item is playing[1] and listen.take == status.track_serial
                length = status.length if status.length > 0 else (playing[1].duration_seconds or 0.0)
                # In its last seconds by the position handed on: an answer in
                # transit gives the entry before's (_runs_on), and hands on 0
                self._listen = _Listen(playing[1], position, status.track_serial, read_at,
                                       length > 0 and position >= length - diag.ADVANCE_END_S,
                                       length, self._mirror == "step", moving or (same and listen.moved),
                                       self._spot_gen, status.track_index, status.at)
            return False
        listen = self._listen
        if listen is None:
            return False
        out = listen.near_end
        moved = (listen.take is not None and status.track_serial is not None
                 and status.track_serial != listen.take)
        if playing[2]:
            self._listen = None
            if self._ended_by_node(listen) or self._spot_gen != listen.spot_gen:
                return False
            if out:
                # Only where HQPlayer names the take that moved: one that names
                # none (HQPlayer 5) cannot tell this start from one made on an
                # HQPlayer the track's end left idle an hour before — no spot,
                # as before
                if not moved or self._from_here(status.uri):
                    return False
            elif self._ended(listen, status):
                return False
            elif listen.take is not None and status.track_serial is not None:
                if status.track_serial != listen.take + 1:
                    return False
            elif listen.at != prev_at:
                return False
        elif out:
            if playlist is None or not moved:
                return False                # nothing here tells where the take went: a later tick does
            onto = self._onto_another(listen, playlist)
            if onto is None:
                return False
            self._listen = None
            if not onto or self._ended_by_node(listen) or self._spot_gen != listen.spot_gen:
                return False
        elif edited:
            if self._ended(listen, status) or self._spot_gen != listen.spot_gen:
                self._listen = None
                return False
            if listen.take is not None and status.track_serial is not None:
                if status.track_serial == listen.take:
                    return False
            elif not listen.in_step:
                self._listen = None
                return False
            self._listen = None
        else:
            return False
        slot = self._queue.index_of(listen.item)
        if slot is None:
            return False
        if not out:
            self._cut = listen.item
            self._takeover_spot(listen.item, int(listen.second), status, edited)
            logger.info("another controller took HQPlayer at slot %d, %d s — Play takes it back there",
                        slot, int(listen.second))
            return True
        after = self._queue.item_at(slot + 1)
        if after is None:
            logger.info("another controller took HQPlayer once slot %d, the queue's last, had played out", slot)
            return False
        self._takeover_spot(after, 0, status, edited)
        logger.info("another controller took HQPlayer once slot %d had played out — Play goes on at slot %d",
                    slot, slot + 1)
        return True

    def _takeover_spot(self, item: QueueItem, second: int, status, edited: bool, *,
                    unless_set: bool = False) -> bool:
        """A takeover's verdict leaves the spot at `item` and `second`
        (_note_listen: the listen it cut; the slot after a track that had
        played out, at 0), and stands from here until HQPlayer plays or
        pauses an entry of ours again (`_takeover`): a playlist HQPlayer
        rests on meanwhile is the other controller's whatever the spot names
        (_rests_on_another). Its event is minted here (`_took_event`), said
        by the status while a spot stands. The other app's refused
        tracks under this spot (F7's answer: a refusal during another
        controller's playback is said): stopped on its entry (F7), why, from
        HQPlayer's log — off the poller, as a failed attempt's log is read;
        after a track it plays (D3), at its first refused one; again for
        each after it (_read_refusal_again). `unless_set`: only where no
        spot stands — one set since is the node's or the person's newer
        word. Whether it left the spot. Called on the poller."""
        token = object() if edited and status.state == PlaybackState.STOPPED else None
        with self._spot_lock:
            if unless_set and self._spot is not None:
                return False
            self._spot, self._spot_gen = (item, second), self._spot_gen + 1
            gen = self._spot_gen
            self._refusal_read = _RefusalReads(None, status.track_serial, gen, token, None)
        self._takeover, self._took_event = True, new_id()
        if token is not None:
            threading.Thread(target=self._other_refused_log, args=(status.uri, token, gen, self._verdict_playlist),
                             daemon=True, name="hqp-log").start()
        return True

    def _onto_another(self, listen: _Listen, playlist: list) -> Optional[bool]:
        """Where did the take go from a listen that played out, as HQPlayer's
        playlist read at the tick that saw it moved tells? True: onto an entry
        the node never gave — the entry after the listen's is one another
        controller put behind it (Roon's Play Now on a link it kept, ROON-COEX
        F9), or the playlist holds the listen's own entry no more, and one
        the node never gave (that controller's clear and add). False: its
        entry there, one the node gave after it or none (the playlist's end)
        — HQPlayer's own advance, or end. None:
        the playlist does not tell yet (emptied: that controller's clear read
        before its add). An entry the node never gave elsewhere in the
        playlist — a file added in HQPlayer's own window — is no evidence of
        where the take went."""
        layout = self._layout()
        after = self._after_in(playlist, listen.item, listen.entry)
        if after is None:
            return True if any(u and not self.gave(u, layout) for u in playlist) else None
        return bool(after) and not self.gave(after, layout)

    def _after_in(self, playlist: list, item: QueueItem, entry: int) -> Optional[str]:
        """The URI HQPlayer's `playlist` holds after its entry of `item` —
        "" where that entry is its last — or None where it holds none of
        `item`. The entry is found by what it is, nearest the place it was
        read at (`entry`, 1-based): a removal of the node's before it since
        that reading moved it, and a track queued twice has two."""
        at = next((j for j in _outward(entry or 1, len(playlist))
                   if any(_reads_item(r, item) for r in self._readings(playlist[j - 1]))), None)
        if at is None:
            return None
        return playlist[at] if at < len(playlist) else ""

    def _advance_taken(self, att: diag.Attempt, status, playing: tuple, playlist: Optional[list]) -> bool:
        """Another controller took HQPlayer while its own advance onto an
        entry of ours is watched (`att`): this tick reads it playing or
        pausing an entry the node never gave, or — at rest, the take moved
        past the advance's — its playlist, as this tick read and judged it
        (`playlist`), names an entry the node never gave and none it gave:
        that controller's clear and its own stream, refused (F7's shape). A
        playlist that still holds an entry of ours tells nothing of the kind,
        whatever else is in it: HQPlayer moved on again by itself, the person
        pressed Next in its own window, a file was added there. While the
        advance's start is still under way (diag.Attempt.under_way), the
        entry HQPlayer was moving on to is a start cut in its first seconds
        (D3.2): the spot at its slot, at 0, where the advance names it (a
        mirror in step or a tail: _advance) and no spot stands. Once that
        entry started, the attempt is only watched out to its deadline: its
        track's own listen is what a takeover is judged by (_note_listen) —
        a short track that played out leaves none of the advance's spots.
        Called on the poller."""
        adv = att.advance
        if adv is None or att.t0 is None:
            return False
        busy = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        if busy:
            if not playing[2] or self._from_here(status.uri):
                return False
        else:
            layout = self._layout()
            named = [u for u in playlist or () if u]
            if (not named or status.track_serial is None or status.track_serial == adv["serial"]
                    or any(self.gave(u, layout) for u in named)):
                return False
        item = att.target[0] if att.target is not None else None
        if (item is not None and att.under_way(past_window=True) and self._queue.index_of(item) is not None
                and self._takeover_spot(item, 0, status, not busy, unless_set=True)):
            logger.info("another controller took HQPlayer while it moved on to slot %d — Play starts it there",
                        self._queue.index_of(item))
        return True

    def _read_refusal_again(self, status, uris: list) -> None:
        """The other controller's next refused track in F7's state (ROON-COEX
        §6.1 P13 (a)): the spot its takeover left still standing, HQPlayer
        stopped, its playlist one the reads are not over for and holding an
        entry the node never gave, the take moved since the last read and by
        no command of the node's — HQPlayer's log is read again, off the
        poller: one row per refusal (_other_refused_log), the first one's
        alone hiding the next. One read at a time, each from where the one
        before it left: a read that names nothing (a tick between the other
        app's add and its Play) moves on only the take, so the refusal
        HQPlayer logs at that Play is read at the take it moves; one that
        names it is the last for that playlist, whatever the other app's Play
        sent again logs after it — and so is a second that names nothing
        (a cause the node has no words for, a log that says none): the other
        app's Plays sent again cost two reads, never one a second. Called on
        the poller with HQPlayer stopped."""
        layout = self._layout()
        foreign = any(u and not self.gave(u, layout) for u in uris)
        with self._spot_lock:
            read = self._refusal_read
            if self._spot is None or self._spot_gen != read.gen:
                self._refusal_read = None           # that spot went: its reads are over
                return
            if (read.reading is not None or uris == read.final or not foreign or status.track_serial is None
                    or status.track_serial == read.take or self._take_by_node):
                return
            token, gen = object(), read.gen
            self._refusal_read = read._replace(take=status.track_serial, reading=token)
        threading.Thread(target=self._other_refused_log, args=(status.uri, token, gen, list(uris)),
                         daemon=True, name="hqp-log").start()

    def _other_refused_log(self, uri: Optional[str], token: object, gen: int, playlist: list) -> None:
        """HQPlayer's log read at F7's verdict — the takeover judged on a
        playlist not the node's, HQPlayer stopped on the other app's entry
        (ROON-COEX §6.1 P7) — and again for each refused track of that app's
        after it (_read_refusal_again, §6.1 P13): the refusal it names is
        kept as an attempt of its own (diag.record_other_refused) and said
        beside the takeover's spot while the spot it was read under stands —
        its words the node's, HQPlayer's own line in the Why sheet. The read
        (`token`) is over at its end, a row or none; the reads are over for
        its playlist with a row, or with none a second time; a spot gone or
        set anew since it began takes neither, and its row is said beside the
        spot it was read under (`gen`) alone — one the person's Seek moved
        since has the person's word as the newer (P12)."""
        found = None
        try:
            found = self._other_refusal(uri, playlist)
        finally:
            with self._spot_lock:
                read = self._refusal_read
                kept = read is not None and read.reading is token and read.gen == self._spot_gen
                if kept:
                    over = found is not None or read.unnamed == playlist
                    self._refusal_read = read._replace(final=list(playlist) if over else read.final,
                                                       reading=None, unnamed=None if over else list(playlist))
                if kept and found:
                    att = diag.record_other_refused(*found)
                    self._other_refused = (att.id, found[2], gen, playlist, diag.other_cause(found[1]))
        if kept and found:
            logger.info("HQPlayer refused the other app's track: %s", found[2])
            self.poke()

    def _other_refusal(self, uri: Optional[str], playlist: list) -> Optional[tuple]:
        """The refusal HQPlayer's log names for the other app's track:
        (its URI, the log, the node's sentence), or None."""
        # Desktop 6 rests on no entry at the refused stop (A8): the entry is
        # the one the verdict's playlist holds that the node never gave
        layout = self._layout()
        uri = uri or next((u for u in playlist if u and not self.gave(u, layout)), None)
        source = diag.log_source(self._link, self._info)
        log = diag.read_log(source, self._info, uri)
        # Only what HQPlayer logged after the last line naming an entry the node
        # handed it: an older cause is some earlier play's, never the other app's
        ours = [n for u in list(self._given) for n in diag._needles(u)]
        lines = log.get("lines") or []
        # ...nor at or before a line an attempt already took for its cause — the
        # node's own refused start (Desktop 6 names an entry at its add, never
        # at a Play), the other app's track refused before this one — nor
        # before HQPlayer's newest add, whoever made it: a track is refused at
        # its Play, after its add, and what was logged before is an earlier
        # track's (the one before it, its Play sent again)
        judged = {((a.hqp_log or {}).get("cause") or {}).get("line") for a in diag.attempts()}
        last = max((i for i, line in enumerate(lines)
                    if line in judged or diag.ADD_LINE in line or any(n in line for n in ours)), default=-1)
        log["cause"] = diag.classify(lines[last + 1:], uri)
        reason = diag.other_reason(log)
        return (uri, log, reason) if reason is not None else None

    def _ended(self, listen: _Listen, status) -> bool:
        """Had the node's own listen ended, by the tick that read `status`,
        with no one cutting it: read in its last seconds, ended by the node's
        own word (_ended_by_node) — or, where HQPlayer names no take to tell
        HQPlayer's own end by (HQPlayer 5), the time since that reading
        enough for the entry to have played to its last seconds (one of no
        known length never does)? Time elapsed is no player's: HQPlayer
        silent through a build plays nothing meanwhile. That time is a span
        of minutes held against HQPlayer's own: the two answers' wall clock
        (TrackStatus.at, B-285 O1), as DLNA's position clock — a VM's
        monotonic clock runs slow by its rate error (WSL2 after the host
        slept: 4.9 %, ~10 s late on 200 s)."""
        if listen.near_end or self._ended_by_node(listen):
            return True
        return ((listen.take is None or status.track_serial is None) and listen.length > 0
                and listen.second + (status.at - listen.wall) >= listen.length - diag.ADVANCE_END_S)

    def _ended_by_node(self, listen: _Listen) -> bool:
        """Did the node's own word end the listen: a Stop, a start, a Seek
        or a clear of the node's sent after its last reading?"""
        return max(self._stopped_at, self._moved_at, self._cleared_at) > listen.at

    def _listen_held(self, status, playing: tuple) -> bool:
        """Whether the tick that read `status` holds the node's own listen for
        the play tracker (ROON-COEX F6: a takeover is a pause for the
        listen). HQPlayer plays or pauses no entry of ours, and either
        another controller cut the listen and its item is still the queue's
        (_cut), or the listen's last reading is followed only by ticks
        between — the other controller's Stop on our entry, its playlist
        cleared or not yet played — its item still the queue's and the
        listen not ended by then (_ended): the verdict on it is still to
        come (_note_listen). Where HQPlayer names a take, it tells
        HQPlayer's own end or advance: the take moved since that reading with
        no command of the node's, and read since as the node's own playlist,
        ends the hold; one the node's own DSP change moved (its build's resume
        comes) or one still unread against the playlist (the verdict to come)
        holds it. A stop nothing explains holds it so too — the person's Stop
        in HQPlayer's own window, HQPlayer's own on an error — until the
        node's next word, as a pause does; where HQPlayer names no take
        (HQPlayer 5), until the track could have played out (ROON-COEX §6.1
        P4)."""
        if (status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                and playing[1] is not None and not playing[2]):
            return False
        cut = self._cut
        if cut is not None and self._queue.index_of(cut) is not None:
            return True
        listen = self._listen
        if (listen is None or not listen.moved or self._queue.index_of(listen.item) is None
                or self._ended(listen, status)):
            return False
        moved = listen.take is not None and status.track_serial is not None and status.track_serial != listen.take
        return not moved or self._took_at > listen.at or self._take_unread

    def _taken_over(self, playing: tuple) -> None:
        """A start that waits for its stream (_park) when another controller
        takes HQPlayer — a tick that reads its entry, playing or paused: that
        controller's word is the newer one. The wait ends, and its track and
        second are the spot, as a Stop leaves them (stop): Play takes
        HQPlayer back there — a takeover's spot as a cut listen's is
        (`_takeover`: what the queue takes meanwhile stays out of the playlist
        HQPlayer rests on, the other controller's: _rests_on_another). One
        asked while another controller already held HQPlayer is the newer
        word itself, and goes once its bytes land. Called on the poller."""
        if not playing[2]:
            return
        with self._spot_lock:
            park = self._parked
            if park is None or park.under_another:
                return
            self._parked = None
            slot = self._queue.index_of(park.item)
            if slot is not None:
                self._spot, self._spot_gen = (park.item, park.second), self._spot_gen + 1
                self._takeover, self._took_event = True, new_id()
        logger.info("another controller took HQPlayer while slot %s waited for its stream — "
                    "Play starts it there", slot)

    def _spot_played(self, playing: tuple, read_at: float) -> None:
        """HQPlayer plays the spot's very item — its position moving on the
        same take since the tick before, the evidence a start was taken after
        all: an advance or a start of ours judged before HQPlayer played it
        (a build that outlasted its window: _rests_on_its_start), a person's
        word in its own window. One PLAYING answer alone is not: a refused
        start may say it once before HQPlayer's own stop. The spot is spent,
        as a start of the node's spends it: a Pause then a Play resumes what
        plays, never restarts the track at the spot, and a stop later names
        what HQPlayer stopped on. So is a spot the rest rule left when
        HQPlayer plays another entry of ours on a take no command of the
        node's made since (the person's start in its own window: ROON-COEX
        §6.1 P8) — Pause then Play restarted the refused track — never a
        takeover's: another controller's entry is not ours. An answer asked
        for (`read_at`) before that rule left the spot tells of what played
        before it, and spends none. Called on the poller."""
        with self._spot_lock:
            held = self._spot
            if held is None or playing[1] is None or playing[2]:
                return
            if read_at <= self._rest_left:
                return
            # HQPlayer 5 names no take: a take command of the node's since the
            # rest made the one that plays
            by_node = self._take_by_node is not False and self._took_at > self._rest_left
            if held[0] is playing[1] or (self._spot_gen == self._rest_gen and not by_node):
                self._spot, self._spot_gen = None, self._spot_gen + 1

    def _taken(self) -> bool:
        """Does another controller hold HQPlayer, as the last tick that gave a
        verdict found it — playing or paused on an entry not ours? The
        poller's own reading, never the status it presents (a start that
        waits for its stream says "loading" over it) — and over once the
        node cleared HQPlayer's playlist itself after that tick was asked
        for: a new queue that takes HQPlayer back owns it from its hand-over,
        and what follows it (a filler's appends) goes to HQPlayer. A play
        intent while held takes the queue afresh (_press): never HQPlayer's
        own Play, nor a resume of the other controller's entry."""
        return self._held_by_another and self._cleared_at <= self._held_read_at

    def _rests_on_another(self) -> bool:
        """Does HQPlayer rest on another controller's playlist, or a person's
        own from its window — drifted to an entry the node never gave
        (_edited) — so that what goes behind it would play inside that
        session, as while it holds HQPlayer (_taken)? Yes, with nothing of
        ours read: Roon's stream before its Play (ROON-COEX §6.1 P1); with
        HQPlayer stopped, whatever entry it rests on and whatever spot
        stands: a Play hands it the queue whole, and till then the playlist
        is theirs; over a playlist the attach found, whatever it plays or
        rests on; and since its takeover's verdict left a spot (_takeover:
        the listen it cut, the slot after a track that had played out): the
        spot names the status's track, never what HQPlayer reads (F7's
        refused stream, Roon's Play sent again). The poller's own
        reading, as _taken's is: the status a start that waits for its
        stream presents names the slot it waits on, and HQPlayer rests on
        that controller's playlist all the same (since 2026-11-24)."""
        return self._mirror == "drift" and self._edited and (
            self._read_ours is None or self._takeover or self._held_stopped or self._found_theirs)

    def _theirs(self, last: Optional[PlaybackStatus]) -> Optional[str]:
        """Why a word that needs a place in the queue has none, no spot
        standing, in words — or None: it has one. Another controller plays
        through HQPlayer (_taken), or HQPlayer rests on a playlist not ours
        (_rests_on_another), or on an older queue the node left there
        (_judge_mirror), with no entry of the queue read (`last`) — there one
        the queue holds no more is none, but a mirror left behind while a
        start is on its way has that start's (_start_behind), and the node's
        own removal playing out its place (_Passing)."""
        if self._taken():
            return f"another app is playing through {self.label} — Play takes it back"
        read = last.item if last is not None else None
        if (self._rests_on_another() and read is None) or (
                self._left_behind() and self._start_behind() is None and self._passing is None
                and self._queue.index_of(read) is None):
            return f"{self.label} holds a playlist from elsewhere — Play replaces it with this queue"
        return None

    def _foreign_in_step(self, status) -> Optional[tuple]:
        """Does HQPlayer read an entry of no queue slot while its playlist is
        said to be the queue's — or count another number of entries than the
        node handed it (_miscounted)? Then the canary judges it at this
        answer, not
        DRIFT_CHECK_EVERY ticks later: a tap meanwhile selected into a
        playlist that was not the queue's (another controller's entry
        played). Its key — (entry, count, queue version) — or None: once judged
        (the poller spends it when the canary ran), one the canary found the
        queue's after all waits for its turn; a tick whose canary did not
        run asks again."""
        if self._mirror != "step" or not (self.reads_foreign(status) or self._miscounted(status)):
            return None
        key = (status.uri, status.tracks_total, self._queue.version)
        return None if key == self._foreign_judged else key

    def _miscounted(self, status) -> bool:
        """In step, does HQPlayer's Status count another number of entries
        than the node handed it: one put into its playlist, or taken out, in
        its own window or by another controller, whatever entry it reads? No
        verdict while it counts none (stopped, or opening an entry), nor
        while the node's own change of the playlist is under way: a mutation
        in flight, a play press."""
        if not status.tracks_total or self._pressed is not None or self._queue.view()[2]:
            return False
        return status.tracks_total != len(self._layout().handed)

    def reads_foreign(self, status) -> bool:
        """Does HQPlayer, as this status finds it, read an entry that is not
        in the queue — another controller playing, a file from its own window?"""
        playing = self._playing(status)
        return playing is not None and playing[2]

    def _clocked(self, status, read_at: float, att: Optional[diag.Attempt]) -> float:
        """The position this tick hands on, which Now Playing and the play
        tracker read alike: Status's — or, while it stands still inside the
        stretch after this take's start the meter heard, the clock's
        (_Clock), never less than Status's nor past the entry's length. The
        clock begins with the start of this take `att` heard, at 0 or at the
        second of the Seek its start sent (a resume), and ends with the take.
        A Seek counts for the take it was sent in, from the tick asked after
        it: a start's own for the take that start makes, at the entry it
        selected — never one HQPlayer moved on to by itself — and the
        person's for the take that sounds, once a tick read it and its start
        was heard (one sent before may be the entry's before, left gapless
        before a tick read it). An answer that still gives the entry before's
        reading under the next one's URI hands on 0 instead (_runs_on).
        Called on the poller, which alone keeps it."""
        busy = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        take = (status.track_serial, status.uri)
        clock = self._clock
        # HQPlayer 5 names no take: the same entry played again is its
        # position back at the start
        again = (status.track_serial is None and clock is not None and clock.take == take
                 and status.position < 1.0 <= clock.status)
        if take != self._take[0] or again:
            self._take = (take, self._take_read, read_at)
        self._take_read = read_at
        if clock is not None and (not busy or clock.take != take or again):
            clock = self._clock = None
        seek = self._seek_mark
        if seek is not None and not self._take[1] <= seek[1] <= read_at:
            seek = None                 # sent before this take, or after this tick was asked
        if clock is None:
            heard = att.heard_at(status.track_serial) if busy and att is not None else None
            if heard is None:
                return status.position
            # Never before the take began: HQPlayer moves on inside a window,
            # and the sound of the entry before may run on into this one's
            heard = max(heard, self._take[1])
            clock = self._clock = _Clock(take, heard, status.position, status.output_delay)
            if seek is not None:
                clock.marked = seek[1]
                # A start's own Seek, for the entry that start selected; the
                # person's, once a tick read this take and its start was
                # heard — one sent before may be the entry's before, which
                # HQPlayer may leave gapless before a tick reads it
                own = (seek[2] is att and att.slot is not None
                       and Entry.read(status) == Entry(att.slot))
                if own or (seek[2] is None and seek[1] >= max(heard, self._take[2])):
                    clock.set(seek[0], max(heard, seek[1]))
            if status.position > clock.read(read_at):
                clock.set(status.position, read_at)     # Status moved ahead of it already
        elif seek is not None and seek[2] is None and seek[1] > clock.marked:
            clock.set(seek[0], seek[1])
            clock.marked = seek[1]
        if status.output_delay is not None and status.output_delay > (clock.delay or 0.0):
            clock.delay = status.output_delay
        moved = status.position != clock.status
        clock.status = status.position
        if status.state == PlaybackState.PAUSED:
            if moved:
                clock.set(status.position, read_at)
            elif not clock.held:
                clock.hold(clock.playing_at)
            clock.held = True
            position = max(status.position, clock.position)
        else:
            if clock.held:
                clock.run(read_at)
            clock.playing_at = read_at
            if moved:
                clock.set(status.position, read_at)
                return status.position
            position = max(status.position, clock.read(read_at))
        return min(position, status.length) if status.length > 0 else position

    def _runs_on(self, status, read_at: float) -> bool:
        """Do this answer's position and length belong to the entry before
        the one it names? HQPlayer's first answers after its own Next or
        Previous name the new entry's URI and take, while their track index,
        position and length are still the entry before's, running on (Desktop
        6 on Windows, probed 2026-10-16): read as the new entry's, the track
        moved to was credited with the second the one left was at — its listen
        written as heard and scrobbled a second after the Next (live,
        2026-10-31). Such an answer names another take and URI than the last
        answer whose reading was its own entry's, with that answer's track
        index and length, and a position running on from its — or from the
        second of the person's Seek sent through the node since, and when it
        was sent (a Next right after a Seek, before the poller read again). A
        scrub in HQPlayer's own window is no Seek of the node's: one followed
        by a Next inside one poll is read as it stands. A start's own Seek
        sent since (a resume: SelectTrack, Seek, Play) makes a take of the
        entry it selected, never one in transit. No answer runs on past
        RUN_ON_MAX_S from the first that did: a take misjudged once is read
        as it stands after it, and said. The rest is that last own answer.
        HQPlayer 5 names no take: its answers are read as they stand. Called
        on the poller, which alone keeps it."""
        own, seek = self._own, self._seek_mark
        if own is None:
            base = lowest = base_at = 0.0
        elif seek is not None and seek[1] > own[5]:
            base, base_at = seek[0], seek[1]
            lowest = base - RUN_ON_SLACK_S      # a Seek lands on a frame, not on its second
        else:
            base, base_at = own[2], own[5]
            lowest = base
        since = self._run_on_since
        transit = (own is not None and status.track_serial is not None
                   and status.track_serial != own[4] and bool(status.uri) and status.uri != own[1]
                   and status.track_index == own[0]
                   and status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
                   and status.length == own[3] > 0
                   and not (seek is not None and seek[1] > own[5] and seek[2] is not None)
                   and lowest <= status.position <= base + (read_at - base_at) + RUN_ON_SLACK_S)
        runs_on = transit and (since is None or read_at - since <= RUN_ON_MAX_S)
        if transit and not runs_on:
            logger.info("HQPlayer: answers naming %s with the entry before's position for %.1f s "
                        "— read as they stand from now", redact_uri(status.uri), read_at - since)
        if runs_on:
            self._run_on_since = read_at if since is None else since
        else:
            self._run_on_since = None
            self._own = (status.track_index, status.uri, status.position, status.length,
                         status.track_serial, read_at)
        return runs_on

    def _status_of(self, status, playing: tuple, position: Optional[float] = None,
                   length: Optional[float] = None, *, taken: bool = False) -> PlaybackStatus:
        """One status tick as the manager reads it, at the slot `_playing`
        found and at `position` (_clocked; Status's when not given), its
        length `length` (Status's when not given); `taken`: it holds the
        node's own listen for the play tracker (_listen_held).
        HQPlayer's own tags are authoritative only for a slot it opened as a
        file; an http-served slot (a preview, a transcode, every owned file
        for an HQPlayer elsewhere) is described by the queue item, so those
        keys are left out and the manager falls back to it. An entry that is
        not ours is reported as external playback (slot 0), so nothing is
        tracked against a queued track — and, while a spot stands (another
        controller cut the node's own listen there: _note_listen), as that
        spot: its track, stopped at its second, external still. Stopped at a
        spot, the status is at the spot's second of its track's length, as a
        renderer's is (HQPlayer stopped gives 0 for both: Now Playing's bar
        read 00:00 / 00:00 beside "Play resumes at 0:05"). What another
        controller did to the output is said as `output_event` while the
        state it led to stands (_output_event)."""
        idx, item, foreign = playing
        extra = {"genre": status.genre, "process_speed": status.process_speed,
                 "limited": status.limited, "active_mode": status.active_mode,
                 "src_rate": status.src_rate, "active_rate": status.active_rate,
                 **{k: getattr(status, k) for k in STATUS_READINGS}}
        if foreign:
            extra["source"] = "external"
        if taken:
            extra["taken"] = True
        if self._restarted:
            extra["restarted"] = True
        if status.state == PlaybackState.PLAYING:
            # HQPlayer itself sounds, whatever the status presents — another
            # controller's track while the node's spot stands is "stopped"
            # here and HQPlayer's DSP at full load (load_meter.listening)
            extra["hqplayer_plays"] = True
        if self._configuration is not None:
            extra["configuration"] = self._configuration
        if (item is not None and status.state == PlaybackState.STOPPED
                and self._rests_on_another()):
            # The queue's slot over a playlist not ours: HQPlayer's tags are
            # of the entry it rests on there, the slot's words the queue's
            extra["genre"] = ""
        elif item is None or not _http_served(item):
            extra.update(artist=status.artist, album=status.album,
                         song=status.song)
        elif not idx:
            # The node's own removal playing out: the queue names it no more
            extra.update(artist=item.artist, album=item.album or "", song=item.title)
        passing = self._passing if not idx and item is not None and not foreign else None
        out_after = (self._out_at(passing, self._queue.snapshot())
                     if passing is not None and passing.item is item else None)
        # The peak meter's SDM arc: what the published near-full-scale table
        # says of the modulator and the rate playing (None: nothing, the arc
        # the manual's), the modulator as HQPlayer names it and the rate as
        # the screen does. An SDM tick that does not name both says nothing
        # and the sheet keeps its last word; leaving SDM ends it
        if (hqp_rate_check.mode_kind(status.active_mode) == "sdm" and status.active_shaper
                and status.active_rate):
            extra["sdm_room"] = {
                "room": hqp_atlas.near_full_scale(hqp_atlas.read(hqp_atlas.SHIPPED, None),
                                                  self._info.get("engine"), status.active_shaper,
                                                  status.active_rate),
                "modulator": status.active_shaper, "rate": hqp_atlas.rate_name(status.active_rate)}
        diagnosis = self._diagnosis(status)
        other = self._other_refused
        refused = None
        if (other is not None and other[2] == self._spot_gen and status.state == PlaybackState.STOPPED
                and self._spot_at() is not None):
            # The other app's refused track (§6.1 P7), beside the spot its
            # takeover left: its attempt for the sheet, and the node's
            # sentence for the cause with the setting it names — the event's
            # `reason` and `cause`
            refused = (other[1], other[4])
            extra["diagnosis"] = {"id": other[0], "code": "other_refused",
                                  "title": "HQPlayer refused the other app's track", "next": "",
                                  "track_id": None, "failing": False}
        elif diagnosis is not None:
            extra["diagnosis"] = diagnosis
        event = self._output_event(extra.get("diagnosis"), refused)
        if event is not None:
            extra["output_event"] = event
        watch = self._link.build
        if watch.state is not None and watch.state.get("not_answering"):
            extra["not_answering"] = NOT_ANSWERING
        elif watch.state is not None:
            extra["building"] = watch.state
        change = watch.last_change
        if change is not None and change["attachment"] == self._attachment:
            extra["dsp_change"] = change
        rest = self._held_spot() if status.state == PlaybackState.STOPPED or foreign else None
        spot = rest[1:] if rest is not None else None
        if spot is not None:
            # Where the play press resumes: a paused HQPlayer whose playlist
            # was taken afresh is left stopped, not played to be paused again;
            # one another controller holds, where it cut the node's listen.
            # Its item, as `item` names what plays: the manager reads its
            # slot off the queue it reads the status's version from (B-470)
            extra["resume"] = {"index": spot[0], "position": spot[1], "item": rest[0]}
        if self._pressed is not None:
            extra["rebuilding"] = True      # a play press: HQPlayer takes the queue again
        parked = self._parked_now()
        slot = self._queue.index_of(parked.item) if parked is not None else None
        if slot is not None:
            # A start waiting for its stream (_park): the slot it waits on,
            # loading, at its second — what HQPlayer plays meanwhile is none of
            # this status's words
            for key in ("artist", "album", "song", "source", "resume", "diagnosis", "output_event",
                        "starting"):
                extra.pop(key, None)
            return PlaybackStatus(state="loading", position=float(parked.second),
                                  length=parked.item.duration_seconds or 0.0, queue_index=slot,
                                  volume=status.volume, extra=extra, item=parked.item)
        restart = self._restart
        if restart is not None and status.state == PlaybackState.STOPPED:
            slot = self._queue.index_of(restart[0])
            if slot is not None and self._start_under_way():
                # Stopped inside the node's own start of a slot it rested
                # paused before (_start_on): the slot loads at its second —
                # for the play tracker an interruption of the listen that
                # goes on, never its end
                for key in ("artist", "album", "song", "source", "resume", "diagnosis", "output_event",
                            "starting"):
                    extra.pop(key, None)
                return PlaybackStatus(state="loading", position=float(restart[1]),
                                      length=restart[0].duration_seconds or 0.0, queue_index=slot,
                                      volume=status.volume, extra=extra, item=restart[0])
            self._restart = None            # the start is over: HQPlayer rests stopped by itself
        held = rest[0] if foreign and rest is not None else None
        if held is not None:
            # Another controller holds HQPlayer and the spot stands: Now
            # Playing names its track, stopped at its second, saying another
            # app took HQPlayer (source) — Play takes it back there; what
            # HQPlayer plays is none of this status's words
            for key in ("artist", "album", "song"):
                extra.pop(key, None)
            return PlaybackStatus(state="stopped", position=float(spot[1]),
                                  length=held.duration_seconds or 0.0, queue_index=spot[0],
                                  volume=status.volume, extra=extra, item=held)
        if spot is not None and idx == spot[0] and item is not None and status.state == PlaybackState.STOPPED:
            position, length = float(spot[1]), item.duration_seconds or 0.0
        return PlaybackStatus(
            state=STATE_NAMES.get(status.state, "unknown"),
            position=status.position if position is None else position,
            length=status.length if length is None else length,
            queue_index=idx, volume=status.volume, extra=extra, item=item, out_after=out_after)

    def _output_event(self, diagnosis: Optional[dict], refused: Optional[tuple]) -> Optional[dict]:
        """What another controller did to the output, as the status says it
        while the state it led to stands — one event, the newest in kind:
        every page tells an event once, by its id, and none minted before
        its connection (the stream's `event_floor`; ROON-COEX §12.6), so one
        that leaves the status — under a newer one, a start that waits for
        its stream, an outage — and comes back is no news to anyone.
        HQPlayer refused the other app's track (`refused`: the node's
        sentence and the setting it names — the picker the toast's "HQPlayer
        settings" opens — while its refusal is said: the attempt
        record_other_refused kept, made at that verdict); the other app
        stopped a take-back (the `other_stopped` diagnosis, while the status
        says it: its event's id minted at the verdict, _finalize — the
        attempt's own is as old as the press); it took HQPlayer and left a
        spot (_took_event, while a spot stands). Another controller playing
        through an HQPlayer it took idle left no spot and is no event:
        nothing of the person's was taken."""
        code = (diagnosis or {}).get("code")
        if refused and code == "other_refused":
            return {"id": diagnosis["id"], "kind": "refused", "attempt": diagnosis["id"],
                    "reason": refused[0], "cause": refused[1]}
        stopped = self._stopped_event
        if code == "other_stopped" and stopped is not None and stopped[0] == diagnosis["id"]:
            return {"id": stopped[1], "kind": "stopped", "attempt": diagnosis["id"]}
        took = self._took_event
        if took is not None and self._spot_at() is not None:
            return {"id": took, "kind": "took"}
        return None

    def _diagnosis(self, status) -> Optional[dict]:
        """The failed attempt the status offers to explain (its toast's Why?
        opens it): this backend's
        latest, while no newer one runs, the queue is the one it was made
        for, HQPlayer is not playing something meanwhile, and it has not
        played that slot since (diag.note_playing). An attempt that never
        reached HQPlayer is left to the play route's own answer."""
        last = self._last_closed
        if (last is None or last.cleared or self._attempt is not None
                or status.state == PlaybackState.PLAYING):
            return None
        v, f = last.verdict or {}, last.facts or {}
        if (v.get("code") in (None, "played", "interrupted", "unreachable")
                or f.get("generation") != self._queue.generation):
            return None
        # `cause`: the setting a refused rate combination names (the filter,
        # the modulator, HQPlayer's line alone) — the picker its toast opens
        return {"id": last.id, "code": v["code"], "title": v["title"], "next": v["next"],
                "track_id": (f.get("item") or {}).get("track_id"),
                "failing": diag.failing_run() is not None, "cause": v.get("cause")}

    # -- the playback trace (playback.hqp_diagnostics) ------------------------------

    def _intent(self, intent: str, *, slot: Optional[int] = None,
                uris: Optional[list] = None, items: Optional[list] = None):
        """One play intent watched as an attempt (_watch), its commands its
        steps (_steps)."""
        return self._steps(self._watch(intent, slot=slot, uris=uris, items=items))

    def _asked_now(self, status, read_at: float, att: Optional[diag.Attempt]) -> None:
        """The status a poller's tick asked for at `read_at`, kept the moment
        it is in — not at the tick's end, which a return's questions about
        HQPlayer itself put off: an attempt watched from now on takes its
        serial from it (_watch), and one watched since the tick began, after
        the tick took `att`, is handed it, kept where it was asked before
        that attempt's first command (Attempt.asked_before). Before, a start
        tapped inside the poller's first tick, or the tick of HQPlayer's
        return, knew no serial from before: a start HQPlayer builds stopped
        was read as its stop (B-187)."""
        state = STATE_NAMES.get(status.state, "unknown")
        with self._att_lock:
            self._asked = (status, state)
            watched = self._attempt
        if watched is not None and watched is not att:
            watched.asked_before(status, state, read_at)

    def _watch(self, intent: str, *, slot: Optional[int] = None,
               uris: Optional[list] = None, items: Optional[list] = None) -> diag.Attempt:
        """A new play intent's attempt: the one watched now, superseding the
        one before — knowing HQPlayer's track_serial as the poller last heard
        it (a start HQPlayer has yet to take leaves it so), and whether it
        stood on an entry then (its tail and the next one's build follow): the
        latest status answered the poller, whichever tick asked it — in
        before the watch, so asked before any command of the attempt's — or
        the one the tick in flight hands it (_asked_now)."""
        att = diag.Attempt(intent=intent, slot=slot, uris=uris, items=items)
        # Its start window: the meter stream, from before its first command
        # to the attempt's close (diag.started) — its sound tells an end the
        # Status may not show; watched before anyone can see the attempt, so
        # whoever closes it finds the window to end
        hqp_meter.meter.watch(att.id, self._meter_attachment)
        with self._att_lock:
            if self._asked is not None:
                # (nobody sees the attempt yet: its fields need no lock of its own)
                status, state = self._asked
                att.serial_before, att.from_entry = status.track_serial, state in diag.ON_AN_ENTRY
            old, self._attempt = self._attempt, att
            if old is not None:
                old.request_end("superseded")
                self._closing.append(old)
        return att

    @contextmanager
    def _steps(self, att: Optional[diag.Attempt]):
        """The commands this thread sends in the block are `att`'s steps (the
        link's client reports them on the thread that sent them). The exit
        judges whether a final refusal or a command that never left already
        settles it — unless the block left the intent a start still to send
        (_owe_start, or one waiting out a build): its sender ends it then. A
        step the link did not send (Dropped), or a wait for a build given up
        because the step was no longer wanted (GaveUp, not failed), ends it
        as superseded."""
        if att is None:
            yield None
            return
        self._local.attempt = att
        exc = None
        try:
            yield att
        except (BrokenPipeError, ConnectionError, OSError) as e:
            exc = e
            raise
        finally:
            self._local.attempt = None
            owed = getattr(self._local, "start", None)
            if exc is not None and owed is not None and owed[0] is att:
                self._local.start = None
            if isinstance(exc, Dropped) or (isinstance(exc, GaveUp) and not exc.failed):
                # The link did not send it — a newer intent came first, the
                # output was switched away or lent, the link let go: nothing
                # of HQPlayer's to judge, never "HQPlayer did not answer"
                att.request_end("superseded")
                att.intent_done(None)
                self.poke()
            elif exc is not None or owed is None or owed[0] is not att:
                att.intent_done(exc)
                self.poke()

    def _owe_start(self, att: Optional[diag.Attempt], item: Item,
                   start: Callable[[Item], Any], *, spot: Optional[tuple] = None,
                   patient: bool = False) -> None:
        """A mirror step under the queue lock leaves its start — the Play of a
        replace, the resume of a rebuild — to queue_start, once the lock is
        let go: HQPlayer may build the start for minutes, and no queue edit
        may wait behind it. `start(item)` sends it, `item` its intent
        (HqpLink.item): a newer intent that supersedes it drops it — a Play
        made while the mutation ran asks for it again, numbered as itself
        (_carry_out). `spot`: (queue item, second), where the play press
        resumes if the start does not go — unless a start was taken or a
        spot set since it was owed (_put_back); `patient`: the start is
        background work (a re-bind), so one that fails is logged, never
        raised. The attempt starts the spot's track at its second
        (diag.Attempt.aim) from the moment the start is owed."""
        if att is not None and spot is not None:
            att.aim(*spot)
        self._local.start = (att, item, start, spot, patient, self._spot_gen)

    def queue_start(self) -> Optional[str]:
        """The start a mirror step left (_owe_start), sent now. One that
        meets someone else's build is not refused: the start of an accepted
        intent waits for the build's end on the link, in the background
        (_start_after_build), and the caller is answered at once — the
        status says HQPlayer builds. A newer intent that superseded it
        meanwhile drops it, its spot left for the play press. The words a
        person made while the mutation handed HQPlayer its playlist are
        carried out first, the queue committed or not (_carry_out). Returns
        what of them could not be carried out, in words, or None."""
        carries, self._local.carries = getattr(self._local, "carries", False), False
        try:
            return self._queue_start()
        finally:
            if carries:
                self._carried()

    def _carry(self) -> None:
        """A start or words still to be carried out (_carrying), till _carried."""
        with self._press_lock:
            self._carrying += 1

    def _carried(self) -> None:
        """The words and the start one mutation left, or a DSP change's
        resume, are carried out, or dropped (_carrying): the hand-back a
        reconverge left to them is asked for, where none of them took it
        on."""
        with self._press_lock:
            self._carrying -= 1
            asks = self._left_to_carry and self._carrying == 0
            if asks:
                self._left_to_carry = False
        if asks:
            self.poke()

    def _carry_later(self, carry: Callable[[], Any]) -> None:
        """A start or words a build holds off, sent once it is done, on a
        thread of their own: still to be carried out till then (_carrying)."""
        self._carry()

        def run() -> None:
            try:
                carry()
            finally:
                self._carried()
        threading.Thread(target=run, daemon=True, name="hqp-start").start()

    def _queue_start(self) -> Optional[str]:
        words = getattr(self._local, "words", None)
        self._local.words = None
        said = (self._carry_out(words, committed=self._local.committed)
                if words is not None else None)
        owed = getattr(self._local, "start", None)
        if owed is None:
            return said
        self._local.start = None
        att, item, start, spot, patient, gen = owed
        item.queue, item.generation = self._queue, self._queue.generation
        later = False
        try:
            with self._steps(att):
                try:
                    start(item)
                except Building:
                    later = True
                    self._local.start = owed        # the attempt stays open for it
        except Dropped as e:
            # Where it does not go, the play press resumes — as after a build
            if spot is not None:
                self._put_back(spot, gen)
            logger.info("HQPlayer's start not sent: %s", e)
        except (BrokenPipeError, ConnectionError, OSError) as e:
            if spot is not None:
                self._put_back(spot, gen)
            if not patient:
                raise
            logger.warning("HQPlayer did not start again after its playlist followed the "
                           "queue: %s", e)
        finally:
            self._local.start = None
            self.poke()
        if later:
            self._carry_later(lambda: self._start_after_build(owed))
        return said

    @contextmanager
    def mutation(self):
        """A queue mutation on this thread — a replace, a reorder, a re-bind,
        the radio's clear, the reconverge — until the queue commits it or
        gives it up: the person's play intents made while it hands HQPlayer
        its playlist are held (_hold_words), and queue_start carries them
        out once the queue lock is let go — on the queue it left, when it
        gave up. From before that lock is let go until they are, no
        reconverge hands HQPlayer the queue between (_carrying)."""
        self._local.mutating = True
        committed = False
        try:
            yield
            committed = True
        finally:
            self._local.mutating = False
            owes = getattr(self._local, "start", None) is not None
            with self._press_lock:
                words, self._inflight = self._inflight, None
                carries = owes or words is not None
                self._carrying += carries
            self._local.words, self._local.committed, self._local.carries = words, committed, carries

    def _hold_words(self, items: list, *, stops: bool, base: Optional[tuple],
                    owes: bool, intent: Optional[str] = None,
                    yields: bool = False) -> Optional[int]:
        """A hand-over of a queue mutation (mutation) begins: from now until
        the mutation ends, a person's play intents are held, not sent
        (_InFlight). Outside a mutation — an attach taking the queue — they
        act as they come. `intent` — a new queue, a rebuild — is numbered in
        the same step (HqpLink.ask_early): every word held is newer than the
        mutation. Returns its number, for the sequence that hands over —
        _handing owns it, withdrawn on any exit before that sequence holds.
        `yields`: the reconverge's rebuild, which a play press asked before
        it overtakes — it hands HQPlayer the queue itself — so none begins:
        None, nothing numbered or held. In the same step as a press that
        registers, so neither misses the other."""
        mutating = getattr(self._local, "mutating", False)
        with self._press_lock:
            if yields and self._live(self._pressed) is not None:
                return None
            n = self._link.ask_early(intent) if intent is not None else None
            if mutating:
                self._inflight = _InFlight(items, stops=stops, base=base, owes=owes)
        return n

    @contextmanager
    def _handing(self, items: list, *, stops: bool, base: Optional[tuple], owes: bool,
                 intent: str, yields: bool = False):
        """A hand-over numbered as it begins holding words (_hold_words): its
        early number — None when it yields to a play press — is published
        once its sequence holds the command lock (HqpLink.command) and
        withdrawn on any exit before that, a failure making its URIs
        included: no early number outlives the hand-over that asked it."""
        n = self._hold_words(items, stops=stops, base=base, owes=owes, intent=intent,
                             yields=yields)
        try:
            yield n
        finally:
            if n is not None:
                self._link.withdraw(n)

    def _hold_around(self, items: list) -> None:
        """A seamless edit's hand-over — a "play next", a removal — HQPlayer
        playing on through it: the person's play intents are held, counted
        from the track it plays (_hold_words), translated against `items`,
        the queue as the edit leaves it — HQPlayer's entries move under a
        slot meanwhile."""
        last, starts = self._last_tick, self.start_slot()
        at = starts if starts is not None else last.queue_index if last is not None else None
        playing = self._queue.item_at(at) if at is not None else None
        self._hold_words(items, stops=False,
                         base=(playing, int(last.position) if starts is None else 0)
                         if playing is not None else None,
                         owes=False)

    def _held_from(self, items: list, playing: QueueItem) -> None:
        """A seamless edit's own read named the track HQPlayer plays (a "play
        next", in step or on a tail mirror): the words held meanwhile count
        from it — HQPlayer may have moved on since the status the hold began
        with, past the anchor (the tracks placed behind what it reads) or into
        a "play next" run the tracks extend — translated against `items`, the
        queue as the edit leaves it. A base a held word moved itself (a step
        at a spot, which no read of HQPlayer shows) stays."""
        with self._press_lock:
            words = self._inflight
            if words is not None:
                words.items = items
                if not words.base_moved:
                    words.base = (playing, 0)

    def _carry_out(self, words: _InFlight, *, committed: bool) -> Optional[str]:
        """The words held while this thread's mutation handed HQPlayer its
        playlist, now that the queue stands — the mutation's, or, given up,
        the one it left: the newest one no newer intent superseded, once,
        as the same word would go now. A start goes at its track, found by
        identity in the queue as it stands: at its slot's entry while the
        mirror is in step, else as a play press of its track at its second
        (an entry of HQPlayer's is never a slot elsewhere); a Play that
        asked again for the start a committed mutation owes goes as owed,
        numbered as itself. A Pause or a Stop drops the starts before it and
        always goes: sent, unless the mutation's own Stop stopped HQPlayer —
        then nothing starts and the spot is left at the newest start's track
        (at the second a Seek after the halt gave it). With no start made,
        the words that name no track made since the last halt act in order —
        after a Seek that moved the halt's second, else after the last Seek
        of what plays made before the halt; on a mutation that owes no start
        the spot it leaves takes a Seek's second. A start Next or Previous
        made counts again from the base on the queue as it stands — a "play
        next" or a removal HQPlayer refused left it as it was — and so does a
        Play or a Seek made after it. Starts older than a word that names no
        track — a tap that waited its turn while that word was made on what
        played (_held_tap) — yield to it: the words go as if they never
        came. Returns what could not go, in words: a start whose track the
        queue does not hold (a new queue that did not commit)."""
        owed = getattr(self._local, "start", None)
        newest = words.leading()
        last = max(words.halts, default=0)
        # A Seek of what plays, made before the halt with no start to move,
        # still holds
        sought = [] if newest is not None else [
            w for w in words.plain if w[1] == "Seek" and w[0] < last][-1:]
        if words.halted():
            if not words.stopped:
                self._send_words(sought + [(last, words.halt_command, None)] + (
                    [(last, "Seek", words.halt_second)] if words.halt_second is not None else []))
                return None
            self._halt_went(last)                   # the mutation's own Stop stopped HQPlayer
            at = (newest.target, newest.position) if newest is not None else words.base
            spot = self._queued(at[0]) if at is not None else None
            if spot is not None:
                self._set_spot(spot, at[1] if words.halt_second is None else words.halt_second)
            return None
        if newest is None:
            spot = self._queued(words.base[0]) if words.base_moved else None
            if spot is not None:
                self._set_spot(spot, words.base[1])
            after = [w for w in words.plain if w[0] > last]
            if after and words.halt_second is not None:
                after = [(last, "Seek", words.halt_second)] + after
            elif after:
                after = sought + after
            self._send_words(after)
            return None
        start = words.live(self._link)
        if start is None:
            return None             # superseded by an intent of another kind
        if committed and start.owed and owed is not None:
            att, _, send, spot, patient, gen = owed
            self._local.start = (att, start.item, send, spot, patient, gen)
            return None
        target = self._queued(start.target)
        if start.steps is not None and words.base is not None:
            # A held step counts on the queue as it stands from what HQPlayer
            # played: the layout it was handed once the mutation changed the
            # queue, the queue it left when it did not
            stepped = self._stepped(words.base[0], start.steps)
            if stepped is not None and stepped is not target:
                target = stepped
                start = replace(start, target=target,
                                following=self._queue.snapshot()[self._queue.index_of(target) - 1:])
        if target is None:
            said = (f"{start.target.title or 'the track'}, played meanwhile, is not in the queue "
                    "— not played")
            logger.info("a start held through a queue change: its track, played meanwhile, is "
                        "not in the queue — not played")
            return said
        if (owed is None or owed[0] is not self._attempt) and self._starts_already(
                target, start.position, play=start.item.n):
            # A start sent before the mutation, under way: the word is that
            # start (a start the mutation owes and has not sent is replaced)
            return None
        if self.gap(target) is None and self._layout().entry(self._queue.index_of(target)) is None:
            # A slot HQPlayer is not handed yet, as a tap on its row goes
            # (select): its stream still to come waits in the node, and one
            # landed with its append still to come hands HQPlayer the queue
            # from it (B-469)
            if owed is not None and owed[0] is not None:
                owed[0].request_end("superseded")       # the start the mutation owed, never sent
            self._local.start = None
            to_come = self._bytes_away(target)
            if to_come is not None:
                self._local.start = (None, start.item,
                                     lambda it: self._park(target, start.position, to_come, start=it),
                                     None, True, self._spot_gen)
                return None
            self._move_mirror("lost", by="press")
            self._press(target, start.position, item=start.item)
            return None
        if self._mirror != "step":
            self._press(target, start.position, item=start.item)
            return None
        att = owed[0] if owed is not None else self._watch("play")
        att.aim(target, start.position)
        self._local.start = (att, start.item, lambda it: self._start_item(target, start.position, it),
                             (target, start.position), True, self._spot_gen)
        return None

    def _queued(self, item: QueueItem) -> Optional[QueueItem]:
        """`item` while the queue holds it, else the first slot that holds
        its track — a word names a track, never an entry of a queue gone —
        or None."""
        if self._queue.index_of(item) is not None:
            return item
        return next((it for it in self._queue.snapshot()
                     if item.track_id is not None and it.track_id == item.track_id), None)

    def _stepped(self, base: QueueItem, steps: int) -> Optional[QueueItem]:
        """The slot `steps` slots this HQPlayer holds or will hold after
        `base` — before it, when negative — on the queue as it stands, as a
        step counts them (beside): None when the queue does not hold `base`'s
        track, or past either end."""
        origin = self._queued(base)
        index = self._queue.index_of(origin) if origin is not None else None
        items, by = self._queue.snapshot(), 1 if steps > 0 else -1
        for _ in range(abs(steps)):
            if index is None:
                return None
            index = self.beside(items, index, by)
        return items[index - 1] if index is not None else None

    def _halt_went(self, n: int) -> None:
        """The Pause or the Stop a mutation held — numbered up to `n` — went,
        or the mutation's own Stop stopped HQPlayer: none is owed any more."""
        with self._press_lock:
            if self._halt_n is not None and self._halt_n <= n:
                self._halt_n = None

    def halt_owed(self) -> bool:
        """Is a Pause or a Stop a queue mutation held still to go, and the
        newest of the person's play words? HQPlayer then plays only because it
        was held: a DSP change made meanwhile resumes nothing (_DspChange)."""
        with self._press_lock:
            n = self._halt_n
        return n is not None and self._link.newest("transport", "queue", "rebuild", "start") == n

    def _send_words(self, words: list) -> None:
        """Held words that name no track — (number, command, second): a
        Play, a Pause, a Stop, a Seek — sent now, in order, as the same words
        would be on the queue as it stands (a playlist that is no mirror
        gets a play press), under the number they were held with: no intent
        of their own — numbered again now, they would be newer than a word
        the person made after them that waits its turn. Their outcome is
        their own, never the mutation's that held them: overtaken by an
        intent newer than the newest of them (a person's word made once the
        mutation ended) they do not go; the word that meets a build goes,
        with those after it, once it is done — in the background, as a start
        does; one HQPlayer does not take is logged in its words."""
        if not words:
            return
        # Superseded as a start is: by a newer word, a new queue, a rebuild,
        # a switch away
        item = Item("start", max(n for n, _, _ in words))
        link, rest = self._link, list(words)
        what = "the words made while HQPlayer took the queue"
        say = {"Seek": lambda s: (self._seek_pressed(s, word=item)
                                  or self._seek_sent(s, word=item)),
               "Play": lambda _: self._play(item),
               "Pause": lambda _: self._command("Pause", lambda h: h.pause(), word=item),
               "Stop": lambda _: self._command("Stop", lambda h: h.stop(), word=item)}

        def send() -> None:
            while rest:
                # A newer intent drops what is left — a Play a press would
                # carry out included, which no request gate sees first
                why = link.superseded(item)
                if why is not None:
                    raise Dropped(why)
                _, command, second = rest[0]
                say[command](second)
                if command in ("Pause", "Stop"):
                    self._halt_went(item.n)
                rest.pop(0)
        try:
            send()
        except Building:
            self._carry_later(lambda: background(
                f"{what} not sent after the build", send, needed=lambda: link.superseded(item),
                until=lambda: link.superseded(item) is not None))
        except Dropped as e:
            logger.info("%s not sent: %s", what, e)
        except (BrokenPipeError, ConnectionError, OSError) as e:
            logger.warning("HQPlayer did not take %s: %s", what, e)

    def _start_after_build(self, owed: tuple) -> None:
        """A start that met a build, sent once the build is done (through) —
        unless a newer intent superseded it meanwhile, the queue it was made
        for was replaced, or the link was let go; a build HQPlayer did not
        finish gives it up. Where it does not go, the play press resumes."""
        att, item, start, spot, _, gen = owed
        link = self._link
        try:
            with self._steps(att):
                through(lambda: start(item), needed=lambda: link.superseded(item),
                        until=lambda: link.superseded(item) is not None)
        except (GaveUp, Dropped) as e:
            if spot is not None:
                self._put_back(spot, gen)
            (logger.warning if getattr(e, "failed", False) else logger.info)(
                "HQPlayer's start not sent after the build: %s", e)
        except (BrokenPipeError, ConnectionError, OSError) as e:
            if spot is not None:
                self._put_back(spot, gen)
            logger.warning("HQPlayer's start after the build failed: %s", e)
        finally:
            self.poke()

    def _on_outcome(self, outcome) -> None:
        """An answer on the link's client. Sent by an intent, it is a step of
        that intent's attempt (superseded or not); from anywhere else a stop,
        a pause, a DSP change or a replaced playlist HQPlayer took means the
        owner moved on — one it refused changed nothing, and a DSP change
        before the attempt's start went is waited out: the start goes behind
        it, watched still (since 2026-12-25). A Seek HQPlayer took
        sets the position's clock (_clocked), and where the attempt watched
        reads its position from (diag.Attempt.sought)."""
        mine = getattr(self._local, "attempt", None)
        if outcome.command in _TAKES and not outcome.failed:
            self._took_at = max(self._took_at, outcome.sent or outcome.ts)
        if outcome.command == "Stop" and not outcome.failed:
            # A Stop of ours ends the node's own listen: none is cut after it
            # (_note_listen)
            self._stopped_at = max(self._stopped_at, outcome.sent or outcome.ts)
        if outcome.command in ("Stop", "Next", "Previous") and not outcome.failed:
            self._aims(None)            # no start of ours is the one HQPlayer opens now (_seek_on)
        if (outcome.command in diag.TRANSPORT or outcome.command == "Seek") and not outcome.failed:
            # So does a start or a Seek of ours HQPlayer took, whether its
            # entry then plays or stops at once on a refused rate (_ended) —
            # never a DSP change, which HQPlayer may stop the transport for
            self._moved_at = max(self._moved_at, outcome.sent or outcome.ts)
        if not outcome.failed and (outcome.command == "PlaylistClear" or (
                outcome.command == "PlaylistAdd" and outcome.attributes.get("clear") == "1")):
            # HQPlayer's playlist cleared by the node itself: another
            # controller's hold read before it is over (_taken)
            self._cleared_at = max(self._cleared_at, outcome.sent or outcome.ts)
        if outcome.command == "Seek" and not outcome.failed:
            self._seek_mark = (float(outcome.attributes.get("position") or 0), outcome.sent or outcome.ts,
                               mine)
        if mine is not None:
            mine.record(outcome)
            return
        att = self._attempt
        if att is None or outcome.failed:
            return
        if outcome.command == "Seek":
            att.sought(outcome)
            return
        a = outcome.attributes
        if att.t0 is None and outcome.command in _TAKES:
            return              # a DSP change its start, still to go, waits out (_start_after_build)
        if (outcome.command in diag.OWNER_COMMANDS
                or (outcome.command == "PlaylistAdd" and a.get("clear") == "1")
                or (outcome.command == "PlaylistRemove"
                    and str(a.get("index")) == str(att.slot))):
            att.request_end("owner")
            self.poke()

    def _refused(self, command: str, message: str) -> None:
        mine = getattr(self._local, "attempt", None)
        if mine is not None:
            mine.refused(command, message)

    def _check_attached(self) -> None:
        """Every command sequence of this instance calls it under the
        command lock: a detached backend sends nothing more — dropped, as an
        item a newer intent superseded is."""
        if self._detached:
            raise Dropped("HQPlayer was detached from playback")

    def _cmd(self, func, intent: Optional[str] = None, *, item: Any = None,
             number: Optional[int] = None, word: Optional[int] = None):
        """One command sequence of this backend: `func(client)` under the
        link's command lock, each request taking the connection for itself
        (HqpLink.command) —
        `intent` the person's or this node's (`number`: the early one a
        mutation took as it began holding words), `item` what it serves,
        `word` the number a tap or a Play took as it was asked, which holds
        once it decides to go."""
        with self._link.command(intent, item=item, number=number, word=word) as n:
            self._check_attached()
            words = self._inflight
            if intent == "transport" and words is not None:
                # A word asked before a queue mutation began, its turn come
                # while the mutation holds words: it goes on what plays
                words.went.append(n)
            return func(self._link.client)

    def _command(self, name: str, fn, why=None, intent: Optional[str] = "transport", *,
                 word: Optional[Item] = None) -> bool:
        """One command; one HQPlayer did not take is logged in its words.
        `word`: a held word carried out (_send_words) — it serves that item,
        no intent of its own."""
        return self._refusal_of(name, fn, why, intent, word=word) is None

    def _refusal_of(self, name: str, fn, why=None,
                    intent: Optional[str] = "transport", *,
                    word: Optional[Item] = None) -> Optional[str]:
        """`_command`, answering why not — `why(client)`, its refusal by
        default: None when HQPlayer took it. Kept for refusal()."""
        def run(h):
            return None if fn(h) else (why or HQPlayerClient.refusal)(h)
        refusal = self._local.refusal = _worded(self._cmd(run, intent) if word is None
                                                else self._cmd(run, item=word),
                                                getattr(self._local, "attempt", None))
        if refusal is not None:
            logger.warning("HQPlayer did not take %s: %s", name, diag.redact_text(refusal))
        return refusal

    def refusal(self) -> str:
        """Why the last command this thread sent was not taken, in
        HQPlayer's words — what the assistant quotes."""
        return getattr(self._local, "refusal", None) or "HQPlayer did not confirm it"

    def refused_attempt(self) -> Optional[int]:
        attempt = getattr(getattr(self._local, "refusal", None), "attempt", None)
        return attempt.id if attempt is not None else None

    def _close_reads(self, hqp: HQPlayerClient, att: diag.Attempt) -> dict:
        """What HQPlayer holds as the attempt closes — its playlist (whose
        entries are ours, which one it plays) and, for a slot that never
        moved, its State (the matrix profile; the setting the rate check
        reads) and the lists of the mode it is in (_rate_facts). Questions of
        the poller's tick, on a failure only."""
        entries = hqp.get_playlist()
        reads = {"playlist": None if hqp.last_error is not None
                 else [t.get("uri", "") for t in entries]}
        if not att.moved():
            reads["state"] = hqp.get_state()
            reads["lists"] = {"modes": hqp.get_modes(), "rates": hqp.get_rates(),
                              "filters": hqp.get_filters(), "shapers": hqp.get_shapers()}
        return reads

    def _settle(self, due_att: Optional[diag.Attempt], reads: Optional[dict]) -> None:
        """Judge what is ready: the attempts superseded or ended by the owner,
        and the watched one once it is due. Runs on the poller (and at
        shutdown) only."""
        with self._att_lock:
            ready, self._closing = self._closing, []
            if due_att is not None and due_att is self._attempt:
                if not due_att.moved():
                    # Its window ran out with no word of the start, neither
                    # played nor stopped once taken: HQPlayer may be making it still
                    unheard = due_att.end == "window" and due_att.under_way(past_window=True)
                    self._unheard = (due_att.target or (None, 0.0)) if unheard else None
                self._attempt = None
                ready.append(due_att)
        for att in ready:
            self._finalize(att, reads if att is due_att else None)

    def _finalize(self, att: diag.Attempt, reads: Optional[dict]) -> None:
        hqp_meter.meter.unwatch(att.id)
        facts = self._facts(att, reads)
        changed = diag.close(att, facts)
        self._last_closed = att
        v = att.verdict
        if v["code"] == "rate_refused":
            # Its words may name a refusal an atlas measured: the log line
            # says the cause's kind only (backend.log travels in a warrant)
            logger.warning("HQPlayer %s attempt %d: rate_refused (%s)", att.intent, att.id, v["cause"])
        elif v["code"] not in ("played", "interrupted"):
            logger.log(logging.WARNING if v["code"] in _NOT_SOUNDED else logging.INFO,
                       "HQPlayer %s attempt %d: %s — %s", att.intent, att.id, v["code"],
                       diag.redact_text(v["sentence"]))
        if changed:
            _notify_notices()
        if v["code"] == "other_stopped":
            self._stopped_event = (att.id, new_id())
        if (v["code"] in ("not_played", "rate_refused", "other_stopped")
                or (v["code"] == "unreachable" and att.end == "window")):
            self._rests_on_its_start(att)
        if v["code"] not in ("played", "interrupted", "unreachable"):
            # A verdict the status says (_diagnosis, the other app's stop as
            # its event): said now, by a tick of its own — the pass that
            # judged it had said its status before, and the next waits out
            # the poll's interval (a toast a second late, ROON-COEX §12.7)
            self.poke()
        if v["code"] in ("not_played", "unknown", "rate_refused", "other_stopped") or (
                v["code"] == "rejected" and not v.get("quote")):
            # HQPlayer's log names what the protocol did not — read once, now;
            # a cause it names for a take-back's stop makes it HQPlayer's own
            # (diag._other_stopped).
            threading.Thread(target=self._attach_log, args=(att, facts.get("uri")),
                             daemon=True, name="hqp-log").start()

    def _rests_on_its_start(self, att: diag.Attempt) -> None:
        """A start of the node's own HQPlayer stopped on by itself — a rate
        it refused, an entry it opened and dropped (the attempt's verdict),
        one it never answered (unreachable, its window closed:
        Attempt._unanswered) — or HQPlayer's own advance onto an entry of
        ours stopped on the same way: an album boundary into a rate the
        output family refuses is the commonest road there; or a take-back the
        controller it took HQPlayer from stopped (other_stopped: Roon's own
        Stop after its Pause, ROON-COEX §6.2 P6), which Play resumes at its
        second. Desktop's own stop rests on no entry: Now Playing fell back
        to the queue's head and Play started HQPlayer's first entry, not the
        track that failed (live, 2026-10-31). The spot stays at the start's
        slot, at the second it went to — an advance's target, the entry the
        mirror holds next, at 0: Now Playing names that
        track with its diagnosis, Play starts it, Next and Previous move from
        it — erased as any spot is, with its item or once a start from it is
        taken. Only an entry of ours in an intact mirror (an advance aims at
        none elsewhere: _advance), only while HQPlayer still rests at the
        reading the attempt closed on (_rest_at) — the poller's own, never
        the tick the status last showed, which a reading with no verdict
        leaves older: there HQPlayer opening another entry had the spot set
        under what plays, and Pause then Play restarted the refused track.
        A close on a reading that says nothing yet (no verdict and no URI
        that names an entry, a state the SDK does not name, a stop under way)
        leaves the rest to the next reading that says it (_judge_rest). A
        spot set since stays. Called on the poller."""
        item, second = att.target if att.target is not None else (None, 0.0)
        if item is None or self._queue.index_of(item) is None:
            return
        status, playing = self._before or (None, None)
        closed_on = att.ticks[-1]["ts"] if att.ticks else None
        rests = (self._rest_at(status, playing, item)
                 if status is not None and closed_on == self._before_at else None)
        if rests is None:
            self._rest_due = (att, item, second)
        elif rests:
            self._stays_at(att, item, second)

    def _rest_at(self, status, playing: Optional[tuple], item: QueueItem) -> Optional[bool]:
        """Does HQPlayer rest on `item`'s start at this reading: stopped, or
        saying it plays that very entry — the one PLAYING answer of a filter
        it builds before it refuses, which an advance closed on the refusal
        its log named can meet last, no play, as _spot_played reads one (a
        position moving on spends the spot); its entry named by the reading's
        verdict, or with none (HQPlayer's opening answer, a queue edit in
        flight) by what its URI names. Another entry playing — the person's
        word in HQPlayer's own window, another controller, whose takeover
        leaves its own spot (_note_listen) — or a pause is no rest. None —
        nothing said yet — when nothing names the entry it plays, and while a
        stop is under way (STOPREQ: the stop after it is a rest, as any stop
        is)."""
        if status.state == PlaybackState.STOPPED:
            return True
        if status.state == PlaybackState.STOPREQ:
            return None
        if status.state != PlaybackState.PLAYING:
            return False
        if playing is not None:
            return playing[1] is item and not playing[2]
        readings = self._readings(status.uri)
        if not readings:
            return None
        return any(_reads_item(r, item) for r in readings)

    def _judge_rest(self, status, playing: Optional[tuple]) -> bool:
        """The rest a start's close left to a later reading (_rests_on_its_start),
        judged at the first that says one (_rest_at): a stop a rest, its own
        entry playing one too, another entry or a pause none — dropped once
        any start is watched or closed since (the node's Play, a tap, Next or
        Previous onto an entry, a new queue: the person's word is newer;
        HQPlayer's own advance: it played something), or its item left the
        queue. Whether it set the spot. Called on the poller."""
        due = self._rest_due
        if due is None:
            return False
        att, item, second = due
        if self._attempt is not None or self._last_closed is not att or self._queue.index_of(item) is None:
            self._rest_due = None
            return False
        rests = self._rest_at(status, playing, item)
        if rests is None:
            return False
        self._rest_due = None
        if rests:
            return self._stays_at(att, item, second)
        return False

    def _keep_the_place(self, since: Optional[float] = None) -> None:
        """HQPlayer is back, stopped, from what may be a restart: what it
        played went with that run, and so did a start under way — on its way
        no more, or a Play would be taken for it. The spot stays at the last
        place the node knew: that start's track and second, else the track
        and second said last (a stopped one's from its start, as a Play after
        a Stop goes) — unless one stands, the person's or a press's that
        failed. A start still to go — a press's, a mutation's, one that waits
        for its stream or for a build — leaves a spot of its own, and so does
        one HQPlayer answered on the connection it answers on now (made at
        `since`): it is this run's, on its way while the playlist there is
        the queue (_judge_mirror). Called on the poller."""
        att, last = self._attempt, self._last_tick
        going = att is not None and att.under_way()
        if (self.pressing() is not None or self._parked_now() is not None
                or (going and (att.t0 is None or (since is not None and att.t0 > since)))):
            return
        place = att.target if going else None
        self._unheard = None
        if att is not None:
            att.request_end("superseded")
        if place is None and last is not None:
            place = last.item, 0 if last.state == "stopped" else last.position
        if place is not None and place[0] is not None and self._leave_spot(*place):
            logger.info("HQPlayer restarted — Play goes on at slot %s, %d s",
                        self._queue.index_of(place[0]), place[1])

    def _stays_at(self, att: diag.Attempt, item: QueueItem, second: float) -> bool:
        """The spot stays at a start HQPlayer did not play (_leave_spot)."""
        stays = self._leave_spot(item, second)
        if stays:
            logger.info("HQPlayer did not play the start of slot %d (%s) — the spot stays there, Play starts it again",
                        self._queue.index_of(item), att.verdict["code"])
        return stays

    def _leave_spot(self, item: QueueItem, second: float) -> bool:
        """The spot a start HQPlayer did not play leaves at its track and
        second, or a restart where it was, unless one was set since: whether
        it did. Called on the poller."""
        with self._spot_lock:
            if self._spot is not None:
                return False
            self._rest_at_spot(item, second)
        self.poke()
        return True

    def _attach_log(self, att: diag.Attempt, uri: Optional[str]) -> None:
        source = diag.log_source(self._link, self._info)
        if diag.attach_log(att, diag.read_log(source, self._info, uri)):
            _notify_notices()

    @property
    def link(self) -> HqpLink:
        """The link of the HQPlayer this backend drives."""
        return self._link

    @property
    def info(self) -> dict:
        """What HQPlayer said of itself (GetInfo) at attach or its return."""
        return dict(self._info)

    @property
    def drift(self) -> bool:
        """HQPlayer's playlist is not the canonical queue by an edit made
        outside this node — its own window, another controller (Roon) — or a
        mirror step it did not take."""
        return self._mirror == "drift"

    def _context(self) -> dict:
        owed = self._link.owed
        return {"hqplayer": f"{self._link.host}:{self._link.port}",
                "media_url": f"{self._url_host}:{settings.media_proxy_port}",
                "remote": _stream_mode(), "mirror": self._mirror,
                "owed": owed.view() if owed is not None else None,
                "endpoint_id": self.endpoint_id, "info": dict(self._info)}

    def _facts(self, att: diag.Attempt, reads: Optional[dict]) -> dict:
        """Everything the verdict weighs, gathered as the attempt closes —
        the shape tests/fixtures/hqp_traces records."""
        from streaming import service as streaming_service
        proxy = streaming_service.get_proxy()
        f = att.snapshot()
        uris = f.pop("uris")
        ticks = f["ticks"]
        # The attempt speaks HQPlayer's entries (its SelectTrack, its ticks);
        # the facts name the queue's slot too, as Now Playing does — by the
        # track the start was for, where the node knows it: a radio or a
        # removal since gave the slot at that entry to another. A Next that
        # HQPlayer played is said of the entry it plays
        explicit = f["slot"] is not None
        aimed = (att.target[0] if att.target is not None and (explicit or not att.moved())
                 else None)
        entry = f["slot"]
        if entry is None:
            entry = (next((t["track"] for t in ticks if t["state"] == "playing" and t["track"] >= 1), None)
                     or next((t["track"] for t in reversed(ticks) if t["track"] >= 1), None))
        item = expected = None
        if entry is not None:
            if uris and entry <= len(uris):
                expected = uris[entry - 1]
                item = att.items[entry - 1] if att.items and entry <= len(att.items) else None
            else:
                item = aimed or self._queue.item_at(self._layout().slot(Entry(entry)))
                if item is not None and explicit:
                    expected = diag.handed_uri(_slot_key(item))
        item = item or aimed
        playlist, at = None, None
        listed = (reads or {}).get("playlist")
        if listed is not None:
            layout = self._layout()
            at = listed[entry - 1] if entry and 1 <= entry <= len(listed) else None
            playlist = {
                "read": True, "count": len(listed), "at_slot": at,
                "at_slot_ours": at is not None and self.gave(at, layout),
                "at_slot_expected": bool(expected and at and _same_entry(at, expected)),
                "expected_present": (any(_same_entry(u, expected) for u in listed)
                                     if expected else None),
                "foreign": sum(1 for u in listed if not self.gave(u, layout))}
        uri = expected or at or (diag.handed_uri(_slot_key(item)) if item is not None else None)
        handover = diag.handover(uri) or (
            diag.handover_like(lambda handed: _same_entry(handed, uri)) if uri else None)
        if handover:
            uri = handover["uri"]          # as Sautium handed it
        mode = handover["mode"] if handover else (diag.mode_of(uri) if uri else None)
        token = _token_of(uri) if uri else None
        hits = (proxy.hits(token) if proxy is not None and token else []) \
            if mode in diag.HTTP_MODES else None
        if item is not None:
            who = {"track_id": item.track_id, "media_file_id": item.media_file_id,
                   "title": item.title, "artist": item.artist, "album": item.album,
                   "kind": item.opener()["kind"], "format": item.opener().get("format"),
                   "length": item.duration_seconds}
        elif handover:
            who = {k: handover.get(k)
                   for k in ("track_id", "media_file_id", "title", "artist", "format", "length")}
        else:
            who = None
        if who is not None and mode == "preview" and proxy is not None and token:
            who["chain"] = proxy.chain_summary(token)
        state = (reads or {}).get("state") or {}
        slot = (self._queue.index_of(item) if item is not None
                else self._layout().slot(Entry(entry)) if entry else None)
        return {**f, "closed": time.monotonic(), "slot": slot, "entry": entry, "expected_uri": expected,
                "uri": uri, "mode": mode, "token": token, "handover": handover,
                "proxy": hits, "playlist": playlist, "item": who,
                "context": {**self._context(),
                            "dsp": {"matrix_profile": state.get("matrix_profile") or None}},
                "rate": self._rate_facts(ticks, item, reads, proxy),
                "generation": self._queue.generation}

    def _rate_facts(self, ticks: list, item: Optional[QueueItem], reads: Optional[dict],
                    proxy) -> Optional[dict]:
        """What the rate check weighs for a slot that never moved
        (diag.rate_facts): HQPlayer's setting and the lists read at the
        close, with the filter and the modulator it ran — its own choice; the
        adaptive output rate where this machine's HQPlayer saved it; a
        modulator's refusals only as the site published them, the shipped
        file's entries whose release has a date — a verdict leaves the node
        (backend.log, a warrant's playback scope), and neither the node's own
        copy of the atlas nor a file put at the shipped path before its
        release may. The source: the rate HQPlayer reported, a DSD one or
        not as it said, else the slot's file row, else — a provider's
        stream, which has no row, on a slot HQPlayer never played — the rate
        its bytes declare (`proxy`'s source_rate; B-465: a remote HQPlayer's
        stop on a 48 kHz stream was "a decoding problem"); and the PCM rates
        of the queue from that slot to its end, in the same one query — the
        verdict names a rate to pick only when every one of them is refused.
        None without the reads."""
        import hqp_library
        state, lists = (reads or {}).get("state"), (reads or {}).get("lists") or {}
        if state is None or any(lists.get(k) is None for k in ("modes", "rates", "filters", "shapers")):
            return None
        ran = next((t for t in reversed(ticks) if t.get("filter")), None) or {}
        for key, rows, slots in (("filter", lists["filters"], ("filterNx", "filter1x")),
                                 ("shaper", lists["shapers"], ("shaper",))):
            index = next((r["index"] for r in rows if r["name"] == ran.get(key)), None)
            if index is not None:
                state = {**state, **{s: index for s in slots}}
        inputs = hqp_rate_check.inputs(
            state, lists["modes"], lists["rates"], lists["filters"], lists["shapers"],
            adaptive=None if _stream_mode() else hqp_library.local_engine().adaptive_rate,
            atlas=hqp_atlas.read(hqp_atlas.SHIPPED, None), engine=self._info.get("engine"), published=True)
        said = next((t for t in ticks if t.get("src_rate")), None)
        source, dsd = (said["src_rate"], bool(said.get("sdm"))) if said else (None, False)
        queue = None
        if item is not None:
            slot = self._queue.index_of(item)
            try:
                ahead = hqp_load.sources([it.opener() for it in self._queue.snapshot()[slot - 1:]]
                                         if slot is not None else [item.opener()])
            except psycopg2.Error as e:
                # A database that cannot answer costs the verdict its source
                # and its rate to pick, never the poll: it is not HQPlayer failing
                logger.warning("A stopped track's source rates not read: %s", e)
            else:
                if source is None:
                    source, dsd = (ahead.first, False) if ahead.first else (ahead.first_dsd, bool(ahead.first_dsd))
                queue = ahead.pcm if slot is not None else None
            if source is None and item.stream_token and proxy is not None:
                source = proxy.source_rate(item.stream_token)
        return diag.rate_facts(inputs, source, queue, dsd)

    def _register_failure(self, *, silent: bool) -> None:
        """Tolerate a short burst of misses, then say what they are — the
        manager dedupes repeats. A miss in a build is the build's. Past a
        build HQPlayer did not finish, a silence — it took the connection
        and said nothing — is that build still. With no build of ours behind
        it, a silence is HQPlayer not answering: busy, not gone. An
        HQPlayer that refuses or drops the connection is away:
        'disconnected'."""
        state = self._link.build.state
        if state is not None and state["silent"]:
            if not state.get("unfinished"):
                return
            if silent:
                # Asked again with the same back-off as an HQPlayer away: no
                # new connection every few seconds into a silence
                self._silent_misses += 1
                try:
                    self._emit_building(state)
                except Exception:
                    logger.exception("HQPlayer's build was not said on the status")
                return
        self._failures += 1
        if self._failures < STATUS_FAILURE_THRESHOLD:
            return
        if silent:
            self._emit_silence({"not_answering": NOT_ANSWERING})
        else:
            self._say(PlaybackStatus(state="disconnected"))

    def _emit_building(self, state: dict) -> None:
        """The last status again, with the build HQPlayer is in — long here
        once the poller said so (`long`, BENCH-GUARD-1)."""
        long = self._long_said
        if long is not None and long[0] == state["since"]:
            state = {**state, "long": long[1]}
        self._emit_silence({"building": state})

    def _long_build(self, building: dict) -> tuple:
        """When a silent build turns long on this host, and what its word
        says (BENCH-GUARD-1, read once a build, in one query): the usual
        build here, what the Benchmark measured across rate families, and —
        for a start, whose setting and source the held rate check names —
        whether the build is across families and this setting's own answer
        here. A change's build is said without them: the held check reads
        the setting the change replaces until it is through."""
        # A start's setting and source, from the held rate check — only while
        # it was judged for this queue and for the slot the start goes to: a
        # new album's Play, or another slot of a mixed queue, builds before a
        # tick judges the check again (_rate_notice_now's guard)
        check = self._rate_check
        target = self._start_target()
        command, slot = building.get("command"), target[0] if target is not None else None
        if (command not in _START_COMMANDS or check is None
                or self._rate_gen != self._queue.generation
                or not (slot == self._rate_slot or (slot is None and command == "Play"))):
            check = None
        setting: Dict[str, Any] = {}
        cross = None
        if check is not None and check.rate and check.first:
            cross = not hqp_rate_check.same_family(check.rate, check.first)
            mode, rate, x1, nx, modulator, _ = check.key
            setting = {"rate_out": rate, "src_rate": check.first,
                       "filter": x1 if check.first < 50000 else nx,
                       "shaper": modulator if mode == "sdm" else None}
        try:
            facts = hqp_load.build_facts(self.endpoint_id, **setting)
        except psycopg2.Error as e:
            # A database that cannot answer costs the word its facts, never the poll
            logger.warning("This HQPlayer's build times were not read: %s", e)
            facts = {"usual_s": hqp_load.LONG_BUILD_FLOOR_S, "measured": False, "across": None,
                     "own": None}
        facts.update(cross=cross, source=setting.get("src_rate"), rate=setting.get("rate_out"),
                     source_name=hqp_atlas.rate_name(check.first) if setting else None,
                     rate_name=hqp_atlas.rate_name(check.rate) if setting else None)
        waited = max(0.0, time.monotonic() - building["since"])
        return building["since"], time.monotonic() + max(0.0, facts["usual_s"] - waited), facts

    def _emit_silence(self, why: dict) -> None:
        """The last status again — HQPlayer said nothing new — with why;
        `again`: no answer of HQPlayer's, so no word an open stop is judged
        by (tracker, B-356)."""
        last = self._last_tick
        self._say(replace(last, extra={**last.extra, **why, "again": True}) if last is not None
                  else PlaybackStatus(state="unknown", extra=why))

    def _say(self, status: PlaybackStatus) -> None:
        """Hand the manager `status`, with `starting` while a start is under
        way (_start_under_way) as it stands now — never kept with the tick:
        a silence says the last tick again, and a Stop may have ended the
        start since. The poller says it again when that changes after its
        pass (_poll_loop). Called on the poller."""
        self._said = status
        self._said_starting = self._start_under_way()
        lost, self._build_lost = self._build_lost, None
        if lost is not None:
            status = replace(status, extra={**status.extra, "build_lost": lost})
        if self._said_starting:
            target = self._start_target()
            status = self._toward(status, target)
            status = replace(status, extra={**status.extra, "starting": True,
                                            "start_slot": target[0] if target is not None else None})
        self._emit(status)

    def _toward(self, status: PlaybackStatus, target: Optional[tuple]) -> PlaybackStatus:
        """A start under way while HQPlayer stands on no entry — between two
        entries as it moves on (its own advance, a Next: the tail, then the
        next entry's build, seconds where the rate or the format changes), or
        handed the queue afresh — goes to its `target` (slot, item, second):
        the slot loads at its second, as a start that waits for its stream
        does (_park). Said "stopped" at no slot, the page drew the queue's
        first slot, paused, until HQPlayer played (B-478), and the fetch
        lane's window stayed on the slot it had left. Any other status as
        it is."""
        if (target is None or status.state != "stopped" or status.queue_index
                or status.item is not None or status.extra.get("source")):
            return status
        slot, item, second = target
        extra = {k: v for k, v in status.extra.items()
                 if k not in ("artist", "album", "song", "resume", "diagnosis", "output_event")}
        return PlaybackStatus(state="loading", position=second, length=item.duration_seconds or 0.0,
                              queue_index=slot, volume=status.volume, extra=extra, item=item)

    def _start_target(self) -> Optional[tuple]:
        """Where a start under way goes — a play press's, the attempt's — as
        (its slot, its item, its second), or None: the media proxy keeps its
        bytes until HQPlayer reads them (PlaybackManager.
        _maintain_preview_window), and the status names it while HQPlayer
        stands on no entry (_toward)."""
        handed, pressed = self._pressed_at()
        if handed:
            return None             # its slot is among what HQPlayer is handed, not the queue
        if pressed:
            # its item, as it stands in the queue the status is read with
            slot = self._queue.index_of(pressed[0])
            return (slot, pressed[0], float(pressed[1] or 0)) if slot is not None else None
        att = self._attempt
        target = att.target if att is not None and att.under_way() else None
        slot = self._queue.index_of(target[0]) if target is not None and target[0] is not None else None
        return (slot, target[0], target[1]) if slot is not None else None

    def start_slot(self) -> Optional[int]:
        return self._heads_for()

    def _heads_for(self, now: Optional[TrackStatus] = None) -> Optional[int]:
        """The slot a start on its way goes to (PlayerBackend.start_slot):
        one that waits for its stream, a play press's — or the spot a Pause
        or a Stop it holds leaves — the attempt's, one nothing watches any
        more that HQPlayer may still be making (_unheard), or HQPlayer's own
        advance no tick has read, as `now`, the Status of the caller's own
        sequence, finds it. A queue mutation asks it of the queue as it
        stands, whatever words it holds itself."""
        park = self._parked_now()
        if park is not None:
            return self._queue.index_of(park.item)
        with self._press_lock:
            press = self._leading()
            newest = press.newest() if press is not None else None
        if press is not None:
            at = self._resolved(newest)
        else:
            att = self._attempt
            at = att.target if att is not None and att.under_way() else self._unheard
            before, played = self._before or (None, None)
            if at is None and now is not None and before is not None and self._goes_on(before, now):
                at = (self._moves_on_to(played),)
                self._went_on = (played[1], at[0]) if at[0] is not None else None
        return self._queue.index_of(at[0]) if at is not None and at[0] is not None else None

    def _start_under_way(self, play: Optional[int] = None) -> bool:
        """Is a start under way? One a play press or a queue mutation holds,
        and sends once it stands (pressing) — a Pause or a Stop they hold, or
        a newer word that superseded their start, leaves none; else the
        attempt watched, a play intent of this node's or HQPlayer's own
        advance, until HQPlayer starts it or anything ends it
        (diag.Attempt.under_way) — never while another controller holds
        HQPlayer (_taken): its start superseded the node's, whose attempt
        still waits out its window, and a Play then was swallowed as that
        start while the other app played on. `play`: the number of a Play
        that is that start then, kept with the attempt (_plays_on)."""
        pressed = self.pressing()
        if pressed is not None:
            return bool(pressed)
        return not self._taken() and self._watched_starts(play)

    def _watched_starts(self, play: Optional[int]) -> bool:
        """Is the attempt watched a start under way (diag.Attempt.under_way,
        with `play`)? Not one whose track the queue holds no more, on a list
        it has left: that start brings nothing of the queue, and a Play taken
        for it left HQPlayer on the old list to its end."""
        att = self._attempt
        if att is None or (self._left_behind() and att.target is not None
                           and self._queue.index_of(att.target[0]) is None):
            return False
        return att.under_way(play=play)

    def _start_on_its_way(self) -> bool:
        """Is a start on its way into an HQPlayer read stopped just now? One
        that waits for its stream (_parked_now), one under way — the node's
        own, HQPlayer building it stopped on no entry, or HQPlayer's own
        advance between two tracks (_start_under_way) — or that advance not
        told from the end of the music yet: the poller has not read the stop;
        one whose attempt has yet to close, refused or not: its verdict says
        why it did not play; or one nothing watches any more that HQPlayer
        may still be making (_unheard). The queue taken afresh now would stop
        it, or drop it as the older word (B-528) — and a stopped HQPlayer
        needs none before a Play, which brings it."""
        before = self._before
        return (self._parked_now() is not None or self._start_under_way() or self._attempt is not None
                or self._unheard is not None or before is None or before[0].state != PlaybackState.STOPPED)

    def _takes_it_now(self, status) -> bool:
        """Does HQPlayer, as `status` finds it, take the queue a reconverge
        hands it? Asked by the poller of each reading, so that one that waits
        costs no request and no thread, and by the reconverge of the one it
        acts on. Not while a stop is under way, nor stopped with a start on
        its way into it (_start_on_its_way), nor playing what it leaves for
        one (start_slot); nor while it reads the entry the
        reconverge found no place for in the queue (_stands_on): that one is
        asked for again once HQPlayer leaves it, stops, or the queue changes."""
        if status.state == PlaybackState.STOPPED:
            return not self._start_on_its_way()
        if status.state == PlaybackState.STOPREQ or self._stands(status) == self._stands_on:
            return False
        starts = self.start_slot() if self._parked_now() is None else None
        playing = self._playing(status, mutating=True) if starts is not None else None
        return starts is None or (playing is not None and playing[0] == starts)

    def _stands(self, status) -> tuple:
        """The entry HQPlayer reads, on this take of it, and the queue it was
        looked for in (_stands_on)."""
        return status.track_serial, status.track_index, status.uri, self._queue.version

    def _left_behind(self) -> bool:
        """Is HQPlayer's playlist one the queue has left (lose_mirror,
        "behind")?"""
        return (self._mirror, self._lost_by) == ("lost", "behind")

    def _start_behind(self) -> Optional[QueueItem]:
        """The queue item of the start a mirror lost "behind" waits for: what
        a word has to count from while HQPlayer stands on no entry, or still
        names the one it leaves — or None: none that is known, or that the
        queue holds, as on an older queue HQPlayer goes on with."""
        if not self._left_behind():
            return None
        att, went, before = self._attempt, self._went_on, self._before
        target = att.target if att is not None else self._unheard
        if (target is None and went is not None and before is not None
                and before[1] is not None and before[1][1] is went[0]):
            target = (went[1], 0.0)     # HQPlayer's own advance no tick has read yet
        return target[0] if target is not None and self._queue.index_of(target[0]) is not None else None

    def _start_is_this_play(self, n: Optional[int], word: Optional[Item] = None) -> bool:
        """A Play numbered `n` (None: a held one carried out, `word`), its turn come:
        is it the start under way? A start a play press or a queue mutation
        holds is, where a word newer than this Play made it; one an older word
        made yields to the Play, the newest word, as it would to any (a press
        none of whose starts is live rebuilds nothing: _press_once). Otherwise
        the attempt watched, until HQPlayer starts it or anything ends it —
        which keeps the Play where HQPlayer may yet stay paused (_plays_on)."""
        with self._press_lock:
            words = self._inflight
            if words is not None:
                start = words.live(self._link)
                if start is not None:
                    return n is None or start.item.n > n
                if words.owes and words.base is not None and not (words.halted() or words.starts):
                    return True
            else:
                press = self._live(self._pressed)
                if press is not None:
                    start = press.live(self._link)
                    return start is not None and (n is None or start.item.n > n)
        # No start of a mutation's, which holds words that start nothing — a
        # play next, a removal, a reorder: the attempt watched decides
        return self._watched_starts(n if word is None else word.n)

    def _plays_on(self, att: diag.Attempt) -> None:
        """The Play, or the tap, taken for a start that left HQPlayer paused
        — a Next it moves at and stays paused, or does not move at
        (Attempt.play_due) — goes now, under the number it had: a start of
        that start's track. None on another controller's playlist, whose
        pause this is, nor for a Play a newer word superseded, whose spot
        would outlive it. Called on the poller, its tick said."""
        n = att.play_due()
        if n is None or self._taken() or self._link.superseded(Item("start", n)) is not None:
            return
        target, last = att.target, self._last_tick
        if target is not None and self._queue.index_of(target[0]) is not None:
            self._leave_spot(*target)
            if self._mirror != "step" and (last is None or last.item is not target[0]):
                # On a playlist that is no mirror a Play resumes the entry
                # HQPlayer is paused on (_press_play), and that is another
                self._carry_later(lambda: self._press(*target, item=Item("start", n)))
                return
        self._carry_later(lambda: self._send_words([(n, "Play", None)]))

    def _here(self, layout: _Layout, read: Optional[Callable[[], Optional[TrackStatus]]] = None
              ) -> Optional[int]:
        """The queue's slot HQPlayer stands on as a word's turn comes, where a
        mirror names it: the start under way's, where it is aimed — no tick may
        name it yet — else, while the node's own removal plays out, its place
        (_out_at: HQPlayer moves on from there to the slot after), else, on the
        whole mirror, the one HQPlayer's status names as `read` reads it in the
        word's command sequence — its own advance may have moved it since the
        last tick (B-464) — or, with none read, the one the last tick named."""
        if self._mirror not in ("step", "tail"):
            return None
        att = self._attempt
        if att is not None and att.under_way():
            item = att.target[0] if att.target is not None else None
            return self._queue.index_of(item) if item is not None else None
        passing = self._passing
        if passing is not None:
            return self._out_at(passing, layout.items)
        if self._mirror != "step":
            return None
        status = read() if read is not None else None
        entry = Entry.read(status) if status is not None else None
        if entry is not None:
            return layout.slot(entry)
        return self._queue.index_of(self._last_read) if self._last_read is not None else None

    def _starts_already(self, item: QueueItem, second: float = 0.0, *, play: Optional[int] = None) -> bool:
        """Is a start of `item` at `second` under way — the track and second
        a person's word names are the ones the attempt watched starts
        (diag.Attempt.target: the start this node chose, or the entry a Play,
        Next, Previous or HQPlayer's own advance moves to, from 0) — and no
        play press or queue mutation holds words, whose own start is theirs
        to decide? Then the word asks nothing more: a second start would make
        HQPlayer take the entry again and build it anew. A tap is from 0: on
        a resume at a second it is another start. `play`: the word's number,
        kept with that start (_plays_on)."""
        att = self._attempt
        return self.pressing() is None and att is not None and att.under_way(of=(item, second), play=play)

    def _embedded(self) -> bool:
        import hqp_library
        return hqp_library.is_embedded(self._info.get("product"))

    def _first_divergence(self, hqp_tracks: list, snapshot: list) -> Optional[int]:
        """The first 1-based place, over the length the two share, at which
        HQPlayer's entry names another file than the queue's slot it is
        compared with (what HQPlayer holds of the queue: _Layout.handed);
        None when none does. At a preview or transcode slot the entry is
        only the node's own (_from_here) — its token is re-minted, so its
        value says nothing, but another controller's stream there (Roon's one
        entry against a one-slot streamed queue) is no mirror of ours; every
        other file slot must resolve to the same (path, cue_start) —
        `_slot_identity` undoes HQPlayer's percent-escapes and the
        library-root remap and looks /file/ tokens up in the proxy, so raw
        URI equality is never relied on."""
        from streaming import service as streaming_service
        from streaming.local import TRANSCODE_FORMATS
        proxy = streaming_service.get_proxy()
        for i, (t, it) in enumerate(zip(hqp_tracks, snapshot), start=1):
            src = _way_in(it)
            if (src["kind"] in ("file", "proxy") and (t.get("uri") or "").startswith("http")
                    and self._from_here(t["uri"]) and not _under_contract(t["uri"])):
                # A URL of this node's handed before the stream contract (a
                # playlist kept from an earlier release): HQPlayer would be
                # told its length, and break its end
                return i
            if src["kind"] == "uri":
                # A URI the node adopted or re-bound: its identity, never re-minted
                if not _same_entry(t.get("uri") or "", src["uri"]):
                    return i
                continue
            if src["kind"] == "hqp":
                # A file in HQPlayer's own library: the URI's path is the
                # identity, no remap.
                if _uri_file_path(t.get("uri") or "") != src["path"]:
                    return i
                continue
            if (src["kind"] != "file"
                    or (src.get("format") or "").upper() in TRANSCODE_FORMATS):
                if not self._from_here(t.get("uri") or ""):
                    return i
                continue
            held = _slot_identity(t.get("uri") or "", proxy)
            if held != (src["path"], src.get("cue_start")) and not (
                    src.get("cue_start") is not None and held == (src["path"], None)):
                # (a cut's slot handed the whole file is its own: the cut
                # could not be made — _owned_play_uri, _reads_item)
                return i
        return None

    def _judge_mirror(self, playlist: list, status, *, expect: int,
                      layout: Optional[_Layout] = None) -> bool:
        """The canary: HQPlayer's playlist against the queue without its gaps,
        read together while the mirror's state had changed `expect` times. The
        same, it is in step. Otherwise, back stopped from a silence
        (_verify_mirror) that may have been a restart (_verify_return: never one
        that plays or pauses, whose playlist is there, nor answers late on
        the connections it kept alone, B-338, nor a take of HQPlayer 6 that
        counts on — those are judged as at any
        tick, an empty playlist then another controller's Clear read before
        its add) the mirror is lost and HQPlayer gets the queue back — a
        restart: HQPlayer empty, or holding the node's own entries — unless its
        playlist holds an entry the node never gave: another controller's,
        drift, and nothing sent (ROON-COEX §6.1 P1: the node never writes
        over another controller's playback without a person's word); a tail mirror
        whose tail holds stays one; entry by entry what the node's own edits
        left there (HqpLink.left_so), the queue having moved on while another
        output played, is lost, the node's to hand over; any other difference
        is drift — an edit made outside this node, one of the node's own
        entries only, too — never reconciled on its own. A lost mirror
        stays lost, but on an entry the node never gave (_holds_theirs). A
        verdict a change of the mirror overtook is not applied. Returns
        whether the verdict stands. A playlist that holds
        an entry the node never gave HQPlayer is another controller's edit
        (`_edited`, ROON-COEX F7) — never the node's own tail, its playlist
        from before a queue edit HQPlayer has yet to be handed, nor one only
        emptied or cut short — and stays one though the queue takes that
        file later. `layout`: what HQPlayer was handed, where an
        edit judges the playlist it listed before the queue it acts on
        changes (_entry_read); the queue's own by default."""
        if layout is None:
            layout = self._layout()
        self._listed = _uris(playlist)
        same = (len(playlist) == len(layout.handed)
                and self._first_divergence(playlist, layout.handed) is None)
        left = self._link.left_so(self._listed)
        if left:
            self._given.update(self._listed)    # an attachment's before this among them
        self._edited = not same and bool(playlist) and (
            (self._mirror == "drift" and self._edited)
            or any(not self.gave(t.get("uri") or "", layout) for t in playlist))
        if same or not playlist:
            self._found_theirs = False
        counts_on = self._counted_afresh(status, self._serial_before_return) is False
        restarted = (self._verify_mirror and self._return_may_be_restart and not counts_on
                     and status.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED))
        if same and self._mirror == "lost" and self._first_reshaped(playlist, Entry(0)) is not None:
            return True         # an entry to hand again still: the reconverge's (_follow_queue)
        if same:
            was = self._mirror
            if not self._in_step(expect=expect):
                return False
            if len(self._given) < len(playlist):
                # What an attachment before this handed over is this one's too
                self._given.update(_as_handed_uri(t.get("uri") or "") for t in playlist)
            if was != "step":
                logger.info("HQPlayer's playlist is the queue again")
            self._drift_logged = False
        elif (self._verify_mirror and self._edited
              and not (self._mirror == "tail" and self._tail_holds(playlist, layout, status))):
            # Back from a silence holding an entry the node never gave HQPlayer:
            # another controller's playlist (Roon's cycle went on meanwhile),
            # never a restart — drift, nothing sent, a mirror lost already (an
            # add owed, an edit's hand-over in the silence) too, its due
            # reconverge given up; a person's Play takes HQPlayer back
            # (ROON-COEX §6.1 P1). A tail that holds — HQPlayer's own entries
            # before the one it reads — is the node's still: lost and
            # reconverged at a return that may be a restart, kept at one that
            # is not
            self._drifted("HQPlayer came back holding another controller's playlist", expect=expect,
                          only_from=("step", "tail", "lost"))
        elif self._verify_mirror and not playlist and counts_on:
            # Back to an empty playlist whose take counts on from the one read
            # before the silence (HQPlayer 6): no restart — a restart counts it
            # afresh — but a silence inside another controller's cycle, its
            # Clear read before its add (ROON-COEX §6.1, the evening's note 1):
            # drift, nothing sent. HQPlayer 5, which names no take, and one that
            # had taken nothing yet to count on, read it as a restart still
            # where the return carries a restart's evidence (_verify_return),
            # as drift where it does not
            self._drifted("HQPlayer came back with its playlist emptied, its take counting on", expect=expect,
                          only_from=("step", "tail", "lost"))
        elif restarted:
            if not self.lose_mirror("HQPlayer came back with a different playlist (restarted?)",
                                    by="restart", expect=expect):
                return False
        elif self._mirror == "tail" and self._tail_holds(playlist, layout, status):
            return True
        elif self._mirror == "lost":
            if self._edited and not (self._reconverge_due and self._takes_it_now(status)):
                # (a hand-over due that HQPlayer takes now reads the playlist itself)
                self._holds_theirs(playlist, status, layout, expect=expect)
        elif left and self._mirror in ("step", "tail"):
            return self.lose_mirror("HQPlayer holds what Sautium left there, not the queue as it is now",
                                    by="behind", expect=expect)
        elif self._mirror in ("step", "tail"):
            self._drifted("HQPlayer's playlist drifted from the canonical queue (an external edit?)",
                          expect=expect)
        if restarted and not same:
            # A start it was sent since found none of the queue there
            self._keep_the_place()
        return True

    def _tail_holds(self, playlist: list, layout: _Layout, status) -> bool:
        """A tail mirror's invariant: the entry HQPlayer reads is a slot of
        the queue's by what it names (_playing) — whatever way in that slot
        has by now: the entry keeps its own end of the file until HQPlayer
        leaves it (a slot re-bound under it, a way in read under it) — and
        behind it, to its end, its playlist is what it holds of the queue
        behind that slot. One that reads nothing holds it as it was — the
        play press rebuilds — while its playlist still holds an entry of the
        node's: one that holds none is another controller's (Roon's Clear
        and its stream, F7's refused one among them), drift, never a tail of
        ours."""
        if status.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            return any(self.gave(t.get("uri") or "", layout) for t in playlist)
        playing = self._playing(status)
        reads = _entry_in(status, playlist)
        if playing is None or playing[2] or reads is None:
            return False
        passing = self._plays_out(status) if not playing[0] else None
        # The node's own removal plays out: behind it, the queue from its place
        behind = layout.behind(self._out_at(passing, layout.items) if passing is not None else playing[0])
        return (len(playlist) - reads.n == len(behind)
                and self._first_divergence(playlist[reads.n:], behind) is None)

    # -- transport -----------------------------------------------------------------

    def play(self) -> bool:
        return self._play(None)

    def _play(self, word: Optional[Item]) -> bool:
        """Play — or, `word`, a held Play carried out under the number it was
        held with (_send_words): no intent of its own. Decided as its turn on
        the command lock comes: a start under way then (_start_under_way) —
        one a word asked before it made, or one already going as it was
        asked — is this Play, and nothing is sent: a second Play would make
        HQPlayer take the entry again and build it anew. Its number, taken
        as it is asked, holds only once it goes, so a Play that is that
        start supersedes nothing — a start owed and not yet sent goes on —
        and its attempt is watched from its turn, as a tap's is. While
        another controller holds HQPlayer it is a play press (_taken)."""
        if self._parked_now() is not None:
            return True                     # the start that waits for its stream is this Play
        if word is None and self._held_play():
            return True
        if self._mirror != "step" or self._live(self._pressed) is not None or self._taken():
            return self._press_play(word)
        held, spot = self._spot, self._spot_at()
        rests = self._last_tick
        target = ((self._queue.item_at(spot[0]), spot[1]) if spot is not None
                  else (rests.item, 0) if rests is not None and rests.state == "stopped"
                  else (None, 0))
        token = self._bytes_away(target[0])
        if token is not None:
            return self._park(target[0], target[1], token, start=word)
        start = self._prepared(self._start_point(*spot)) if spot is not None else None
        n = self._link.reserve() if word is None else None

        def play(h: HQPlayerClient) -> bool:
            if self._start_is_this_play(n, word):
                logger.info("play: a start is under way — no second Play")
                return True
            self._goes(n, "start" if start is not None else None)
            with self._intent("play", slot=start[0].n if start is not None else None) as att:
                if spot is not None:
                    logger.info("play: honoring resume slot %d at %d s", *spot)
                    if start is None:
                        return self._started(None, f"nothing from slot {spot[0]} on is on this HQPlayer")
                    return self._started(start[0], self._start_held(h, *start, fallback=True, spends=held))
                last = self._last_tick
                owed = self._owed_on(h)
                if owed is not None:
                    # Paused on a stream sought meanwhile: the entry, opened
                    # anew from that second (_seek_on)
                    return self._started(owed[0], self._start_held(h, *owed, fallback=True, spends=held))
                if last is not None and last.state == "stopped" and last.item is not None:
                    # From a stop HQPlayer starts the entry it rests on, from 0
                    att.aim(last.item)
                refusal = None if self._play_spending(h, held) else HQPlayerClient.refusal(h)
                self._local.refusal = _worded(refusal, att)
                if refusal is not None:
                    logger.warning("HQPlayer did not take Play: %s", diag.redact_text(refusal))
                return refusal is None
        ok = self._cmd(play, item=word)
        self.poke()
        return ok

    def pause(self) -> bool:
        self._unpark()                      # a start that waits for its stream ends
        if self._halt("Pause"):
            return True
        if self._taken():
            # Another controller plays through HQPlayer: its playback is not
            # the node's to pause (ROON-COEX L11) — nothing is sent, the spot
            # its takeover left stays, Play takes HQPlayer back there
            self.poke()
            return True
        ok = self._command("Pause", lambda h: h.pause())
        self.poke()
        return ok

    def stop(self) -> bool:
        park = self._parked_now()
        self._unpark()
        if self._halt("Stop"):
            return True
        if self._taken():
            # Another controller plays through HQPlayer: its playback is not
            # the node's to stop (ROON-COEX L11) — nothing is sent; the spot
            # its takeover left stays, and a start that waited for its stream
            # meanwhile leaves its own, as a Stop does
            if park is not None and self._queue.index_of(park.item) is not None:
                self._set_spot(park.item, park.second)
            self.poke()
            return True
        ok = self._command("Stop", lambda h: h.stop())
        if ok and park is not None and self._queue.index_of(park.item) is not None:
            # The start that waited for its stream did not go: Play starts its
            # track there, as after a tap that went
            self._set_spot(park.item, park.second)
        self.poke()
        return ok

    def _halt(self, command: str) -> bool:
        """A Pause or a Stop while a play press runs, or a queue mutation
        hands HQPlayer its playlist: numbered as it comes, it drops the start
        the work leads to — and every start made before it — while the work
        goes on: the work starts nothing, and the next Play starts where it
        was asked to start. Nothing is sent now: a press that rebuilds
        nothing stops HQPlayer at its end, and a mutation that leaves
        HQPlayer playing sends it once the queue stands (_carry_out) — until
        then HQPlayer plays only because it is held (halt_owed). False when
        neither runs, or the press takes no word (_leading): the Pause or the
        Stop goes now, on what plays."""
        with self._press_lock:
            words = self._inflight
            if words is not None:
                n = self._link.accept("transport")
                words.halts.append(n)
                words.halt_command = command
                self._halt_n = n
            else:
                press = self._leading()
                if press is None:
                    return False
                press.halts.append(self._link.accept("transport"))
        self.poke()
        return True

    def _held_play(self) -> bool:
        """Play while a queue mutation hands HQPlayer its playlist: the newest
        start's track and second again, numbered as it comes — before any,
        the start the mutation owes, or on a mutation that stops HQPlayer
        its base; after a Pause or a Stop, at the second a Seek after it
        gave; with no track to count from (HQPlayer plays on, or the
        mutation knows none it stood on) a Play once the queue stands.
        False when no mutation runs."""
        with self._press_lock:
            words = self._inflight
            if words is None:
                return False
            moved = words.halt_second if words.halted() else None
            n = self._link.accept("transport")
            newest = words.leading()
            if newest is not None:
                words.starts.append(_Start(
                    self._link.item("start", n), newest.target,
                    newest.position if moved is None else moved, newest.following, None,
                    owed=newest.owed and moved is None, steps=newest.steps))
            elif words.stops and words.base is not None:
                target, second = words.base
                words.starts.append(_Start(
                    self._link.item("start", n), target, second if moved is None else moved,
                    words.items[words.index(target) - 1:], None,
                    owed=words.owes and moved is None))
            else:
                words.plain.append((n, "Play", None))
        self.poke()
        return True

    def next(self) -> Optional[bool]:
        return self._step(1, "Next", lambda h: h.next())

    def previous(self) -> Optional[bool]:
        return self._step(-1, "Previous", lambda h: h.previous())

    def _step(self, by: int, name: str, send) -> Optional[bool]:
        """Next and Previous: True once said, False refused (in words), None
        at that end of the queue — no slot that way this HQPlayer holds or
        will hold (beside: a pending stream's slot counts, a gap does not),
        where nothing is sent and what stands stays (B-464). While a play
        press runs that takes words (_leading) they move its target, counted
        from the newest one — the slot beside it, at its start: a start of
        their own (_press); at either end of the queue it stays. At a
        spot while another controller holds HQPlayer, or while its playlist
        rests there since its takeover left that spot (_takeover, the
        mirror drifted or lost), they start the slot beside it, from its
        start, as a tap there — a press that starts playback takes HQPlayer
        back (ROON-COEX L11; at either end of the queue it stays). Stopped at
        any other spot — the node's own playlist again too, a take-back
        HQPlayer refused — they only move it, as far: no command, no sound
        (at either end of the queue it stays). While another controller holds
        HQPlayer — or its playlist rests there, an entry the node never gave
        (drift: _edited), with no entry of ours read — and no spot stands,
        nothing is sent, said in words: the queue has no place to count
        from. On a mirror left behind the queue while a start is on its way
        they count from that start's slot (_start_behind), and HQPlayer's own
        never goes: it would move it in a list the queue has left. Otherwise
        HQPlayer's own Next or Previous — onto the entry beside, the slot it holds beside — a start
        taken that spends a spot, judged from the entry HQPlayer's status
        names as the word's turn comes (_here); at either end of the queue
        nothing is sent — HQPlayer refuses its own Next at its last entry —
        and at the last slot it holds, before the horizon, Next is a tap on
        the horizon's row (select). On a playlist that is no mirror the slot
        beside is started by a play press, and at either end of the queue
        nothing is sent: HQPlayer's own Next would move it in a playlist
        that is not the queue's. While the node's own removal plays out,
        Previous starts the slot before its place as a press — HQPlayer's
        own would leave the removed entry behind the one it lands on — and
        Next goes as HQPlayer's own, onto the slot after it."""
        with self._press_lock:
            if self._inflight is not None:
                return self._held_step(self._inflight, by)
        layout = self._layout()
        with self._press_lock:
            press = self._leading()
            newest = press.newest() if press is not None else None
        if newest is not None:
            now = self._resolved(newest)
            index = self._queue.index_of(now[0]) if now is not None else None
            target = self._queue.item_at(self.beside(layout.items, index, by)) if index else None
            if target is None:
                self.poke()
                return None if index else True  # the queue's end: the target stays
            return self._press(target, 0)
        parked = self._parked_now()
        index = self._queue.index_of(parked.item) if parked is not None else None
        if index is not None:
            # A start that waits for its stream: moved, counted from its slot
            target = self._queue.item_at(self.beside(layout.items, index, by))
            if target is None:
                self.poke()
                return None                     # the queue's end: it stays
            return self.select(self._queue.index_of(target), target.track_id)
        held, spot = self._spot, self._spot_at()
        last = self._last_tick
        if spot is not None and (self._taken() or (self._takeover and self._mirror in ("drift", "lost"))):
            # Another controller holds HQPlayer, or its playlist rests there
            # since its takeover left the spot: a press that starts
            # playback takes HQPlayer back (ROON-COEX L11) — the slot beside
            # the spot, from its start, as a tap there (at either end it
            # stays). The node's own playlist again (a take-back HQPlayer
            # refused), it is any stopped spot
            target = self._queue.item_at(self.beside(layout.items, spot[0], by))
            if target is None:
                self.poke()
                return None
            return self.select(self._queue.index_of(target), target.track_id)
        if spot is not None and last is not None and last.state == "stopped":
            target = self._queue.item_at(self.beside(layout.items, spot[0], by))
            if target is not None:
                with self._spot_lock:
                    if self._spot is held:
                        rest = self._spot_gen == self._rest_gen
                        self._spot = (target, 0)
                        self._spot_gen += 1
                        if rest:
                            self._rest_gen = self._spot_gen       # moved, still the rest rule's
            self.poke()
            return True if target is not None else None
        theirs = self._theirs(last)
        if theirs is not None:
            # HQPlayer's own Next or Previous would move that controller's
            # playlist, and the queue has no place to count from — said,
            # nothing sent
            self._local.refusal = theirs
            return False
        passing, start = self._passing, self._start_behind()
        if passing is not None and start is None and (by < 0 or self._left_behind()):
            # The node's own removal plays out: HQPlayer's own Previous would
            # land on the entry before it with the removed one still behind
            # that — the slot before its place starts, as a press; and the one
            # after it does, on a list the queue has left
            at = self._out_at(passing, layout.items)
            t = self.beside(layout.items, at + 1 if by < 0 else at, by)
            if t is None:
                self.poke()
                return None                     # that end of the queue: nowhere to go
            target = layout.items[t - 1]
            if layout.entry(t) is None:
                # a slot before it HQPlayer was never handed, as `near` below
                if target.opener().get("kind") == "pending":
                    return self._park(target, 0, _PENDING)
                self._move_mirror("lost", by="press")
            return self._press(target, 0)
        reading = ((start or (last.item if last is not None else None))
                   if self._mirror != "step" else None)
        index = self._queue.index_of(reading) if reading is not None else None
        if index is not None:
            target = self._queue.item_at(self.beside(layout.items, index, by))
            if target is None:
                self.poke()
                return None                     # the queue's end: nowhere to go
            return self._press(target, 0)
        here = self._queue.index_of(last.item) if last is not None and last.item is not None else None
        near = self._queue.item_at(here + by) if here else None
        if (near is not None and self.gap(near) is None and layout.entry(here + by) is None
                and (by < 0 or layout.cut is None or here + by < layout.cut)):
            # The slot beside is one HQPlayer was never handed — its stream
            # still to come behind the playhead, or come since: the start
            # waits on it, or HQPlayer is handed the queue from it
            if near.opener().get("kind") == "pending":
                return self._park(near, 0, _PENDING)
            self._move_mirror("lost", by="press")
            return self._press(near, 0)
        beside = self._queue.item_at(layout.held(here + by, by)) if here else None
        if by > 0 and beside is None and here and layout.cut is not None and here < layout.cut:
            # The last slot HQPlayer holds: the next is the horizon's, which
            # HQPlayer was never handed — its stream still on its way, or
            # landed with its append still to come (HQPlayer's own Next there
            # met no entry, B-464): a tap on its row, which waits for a stream
            # to come and hands HQPlayer the queue from one in hand; a horizon
            # whose stream failed, its gap not yet mirrored, passed over
            after = self.beside(layout.items, here, by)
            if after is None:
                self.poke()
                return None
            return self.select(after, layout.items[after - 1].track_id)
        token = self._bytes_away(beside)
        if token is not None:
            # HQPlayer's own Next would open a stream whose bytes the proxy
            # dropped and wait for them: the start waits here, as a tap's
            return self._park(beside, 0, token)

        ended, tap, left = False, None, False

        def step(h: HQPlayerClient) -> Optional[str]:
            # Watched, as its turn comes, only where HQPlayer has an entry
            # beside the one it stands on (_here) to land on; at the queue's
            # end (beside) nothing is sent — HQPlayer refuses its own Next at
            # its last entry (B-464) — and a slot beside that HQPlayer holds
            # no entry for, or whose bytes are away, is tapped once the
            # sequence is over
            nonlocal ended, tap, left
            left = self._left_behind()
            if left:
                return None             # as this waited its turn: decided anew
            now = self._layout()

            def plain(at: int) -> bool:
                t = self.beside(now.items, at, by)
                return (t is not None and now.held(at + by, by) == t
                        and self._bytes_away(now.items[t - 1]) is None)

            here = self._here(now)
            moved = now.held(here + 1, 1) if here is not None else None
            if here is None or (moved is not None and not (plain(here) and plain(moved))):
                # No tick named HQPlayer's entry yet, or its own advance since
                # the last one (onto `moved`) would change what the step does:
                # where it stands is read in the sequence — only there, never
                # at each press. Elsewhere the attempt is aimed from the last
                # tick's slot, a slot short after such an advance, as ever
                here = self._here(now, read=h.get_status)
            if here is not None and not plain(here):
                after = self.beside(now.items, here, by)
                ended = after is None
                tap = now.items[after - 1] if after is not None else None
                return None
            beside = now.held(here + by, by) if here is not None else None
            with self._intent(name.lower()) if beside is not None else nullcontext() as att:
                if att is not None:
                    # HQPlayer's own Next or Previous starts the entry beside, from 0
                    att.aim(self._queue.item_at(beside))
                refusal = None if send(h) else HQPlayerClient.refusal(h)
                if refusal is None:
                    self._spent(held)
                self._local.refusal = _worded(refusal, att)
                return refusal
        refusal = self._cmd(step, "transport")
        if refusal is not None:
            logger.warning("HQPlayer did not take %s: %s", name, diag.redact_text(refusal))
        if left:
            return self._step(by, name, send)
        at = self._queue.index_of(tap) if tap is not None else None
        if at is not None:
            return self.select(at, tap.track_id)
        self.poke()
        return None if ended else refusal is None

    def _held_step(self, words: _InFlight, by: int) -> Optional[bool]:
        """Next or Previous while a queue mutation hands HQPlayer its playlist:
        a start at the slot after or before the newest start's track — the
        base's before any — that this HQPlayer holds or will hold (beside: a
        slot it refused passed over, one not handed yet counted), numbered as
        it comes; at either end the newest word stays. With no
        start made, on a mutation that leaves HQPlayer at a spot (a rebuild
        that does not resume) or while it stands at one, it only moves that
        spot, as _step does there: nothing is sent. With nothing to count
        from — no start, no base, no spot (HQPlayer back from a restart, its
        queue handed afresh) — it moves nothing. Under the press lock, with
        the words read: none goes to a mutation that ended meanwhile. A start
        a word that names no track superseded counts for nothing (leading)."""
        newest = words.leading()
        last = self._last_tick
        spot = self._spot
        at_spot = newest is None and not words.owes and (
            words.stops or (spot is not None and last is not None and last.state == "stopped"))
        if at_spot:
            ref = (words.base[0] if words.base is not None and (words.stops or words.base_moved)
                   else spot[0] if spot is not None else None)
        else:
            ref = newest.target if newest is not None else (
                words.base[0] if words.base else None)
        i = words.index(ref) if ref is not None else None
        # The slot beside that HQPlayer holds or will hold, as _step counts:
        # one it is not handed yet (a stream to come, or landed and not yet
        # appended) is the start's too, which the mutation's end parks on
        # (_carry_out) — counted past, the press answered "skipped" and
        # nothing started (B-469). None at the queue's end, said.
        slot = self.beside(words.items, i, by) if i is not None else None
        end = i is not None and slot is None
        if slot is not None and at_spot:
            words.base, words.base_moved = (words.items[slot - 1], 0), True
            words.moved.append(self._link.reserve())    # its place among the words, no intent
        elif slot is not None:
            steps = (None if newest is not None and newest.steps is None
                     else by + (newest.steps if newest is not None else 0))
            words.starts.append(_Start(
                self._link.item("start", self._link.accept("transport")),
                words.items[slot - 1], 0, words.items[slot - 1:], None, steps=steps))
        self.poke()
        return None if end else True

    def select(self, index: int, track_id: Optional[str] = None) -> bool:
        """Load AND play the slot (PlayerBackend contract). SelectTrack
        alone already starts a STOPPED HQPlayer on the slot it names (its
        log: "GoTo 1", then "Play (1/0)"; Desktop 6.2.4, 2026-10-11) — so no
        path sends it just to ready a slot on a stopped HQPlayer (_rebuild
        leaves that to the play press). The Play after it, which jump()
        used to send from the manager, finds it playing then; a slot
        HQPlayer refuses gets no Play. On a playlist that is no mirror, while
        a play press runs, or while another controller holds HQPlayer
        (_taken), the tap is a play press (_press) of its own track, from its
        start. A slot this HQPlayer does not hold (a gap) is
        refused in the gap's words, nothing sent. The tap names the track
        the person saw in the slot (`track_id`): while a queue mutation hands
        HQPlayer its playlist it is held as a start of its own (_held_tap);
        otherwise it plays where the queue holds that track now — one it no
        longer holds is refused in words. What the checks before the command
        lock let through is decided again as the start goes, in its command
        sequence: a mutation that began meanwhile holds the tap, one that
        committed meanwhile moved its track's slot (found by its track, as
        the first check finds it), and a playlist that is no mirror by then
        makes it a play press. Whatever it becomes is numbered as the tap
        was asked — its number, taken as it asks for the command lock, holds
        only once it goes, so a tap refused there supersedes nothing and a
        word made after it stays newer. The attempt is watched from the
        start the tap itself sends (a held one is the mutation's to
        judge). A tap of the track whose start is under way as its turn
        comes (_starts_already) — a second phone, a double tap, one that
        waited its turn behind it — sends nothing and holds no number: it is
        that start. One that is a play press waits for no turn and is decided
        as it is asked, unless a person's word asked before it still waits
        its turn on the lock (HqpLink.word_waiting): a word that would change
        what plays goes first, and the press after it."""
        with self._press_lock:
            if self._inflight is not None:
                return self._held_tap(self._inflight, index, track_id)
        index = self._queue.slot_of(index, track_id)
        item = self._queue.item_at(index) if index is not None else None
        if item is None:
            self._local.refusal = "it is no longer in the queue"
            return False
        why = self.gap(item)
        if why is not None:
            self._local.refusal = f"it is not on this HQPlayer — {why}"
            return False
        self._unpark()                      # a newer start replaces one that waits
        token = self._bytes_away(item)
        if token is not None:
            return self._park(item, 0, token)
        if self._layout().entry(index) is None:
            # Behind the horizon, or left out behind the playhead: whatever
            # the mirror, HQPlayer is handed the queue from this slot afresh
            self._move_mirror("lost", by="press")
            return self._press(item, 0)
        if self._mirror != "step" or self._live(self._pressed) is not None or self._taken():
            if not self._link.word_waiting() and self._starts_already(item, play=self._link.reserve()):
                return True                 # decided as it is asked: a press waits for no turn
            return self._press(item, 0)     # never behind the command lock
        held, tid = self._spot, item.track_id
        n = self._link.reserve()

        def tap(h: HQPlayerClient) -> Optional[bool]:
            with self._press_lock:
                words = self._inflight
                if words is not None:
                    return self._held_tap(words, index, tid, number=n)
            if self._mirror != "step" or self._live(self._pressed) is not None or self._taken():
                return None         # the press, off this command sequence
            slot = self._queue.slot_of(index, tid)
            if slot is None:
                self._local.refusal = "it is no longer in the queue"
                return False
            start = self._start_point(slot, 0)
            if start is None:
                return self._started(None, f"nothing from slot {slot} on is on this HQPlayer")
            if self._starts_already(start[2], play=n):
                return True         # a tap before this one waited its turn ahead of it
            self._link.hold_as("transport", n, "start")
            with self._intent("select", slot=start[0].n):
                return self._started(start[0], self._start_held(h, *start, fallback=False,
                                                                spends=held))
        ok = self._cmd(tap, word=n)
        if ok is None:
            slot = self._queue.slot_of(index, tid)
            target = self._queue.item_at(slot) if slot is not None else None
            if target is None:
                self._local.refusal = "it is no longer in the queue"
                return False
            if self._starts_already(target, play=n):
                return True
            self._link.publish("transport", n)
            return self._press(target, 0, item=self._link.item(
                "start", n, queue=self._queue, generation=self._queue.generation))
        self.poke()
        return ok

    def _held_tap(self, words: _InFlight, index: int, track_id: Optional[str], *,
                  number: Optional[int] = None) -> bool:
        """A tap while a queue mutation hands HQPlayer its playlist: the track
        the person saw in the slot — `track_id`, else the slot's track as the
        queue stands, the sheet's — wherever the mutation puts it among what
        HQPlayer is handed, from its start, numbered as it comes — or, held
        in its own command sequence, as it was asked (`number`): one that
        waited its turn while a newer word was held or went on what plays
        yields to it (_InFlight.yielded), held as nothing. A track it is not
        handed is refused in words, numbered nothing; the words before
        stand. Under the press lock, with the words read: none goes to a
        mutation that ended meanwhile."""
        shown = self._queue.item_at(index)
        tid = track_id if track_id is not None else getattr(shown, "track_id", None)
        target = (shown if shown is not None and shown.track_id == tid
                  and words.index(shown) is not None
                  else next((it for it in words.items if tid is not None and it.track_id == tid),
                            None))
        if target is None:
            self._local.refusal = "it is not in the queue being loaded"
            return False
        why = self.gap(target)
        if why is not None:
            self._local.refusal = f"it is not on this HQPlayer — {why}"
            return False
        if number is None:
            number = self._link.accept("transport")
        elif words.yielded(number):
            self.poke()
            return True
        else:
            self._link.publish("transport", number)
        words.starts.append(_Start(self._link.item("start", number), target, 0,
                                   words.items[words.index(target) - 1:], None))
        self.poke()
        return True

    def _goes(self, n: Optional[int], item: Optional[str] = None) -> None:
        """A Play numbered `n` as it was asked decided, its turn come, to go:
        the number holds from now — each request serving `item`, where it
        names one (hold_as) — and, asked before a queue mutation began whose
        words hold now, it went on what plays (_InFlight.went), as a transport
        intent's sequence does (_cmd). None: a held Play carried out, under
        its own number."""
        if n is None:
            return
        if item is not None:
            self._link.hold_as("transport", n, item)
        else:
            self._link.publish("transport", n)
        words = self._inflight
        if words is not None:
            words.went.append(n)

    def _press_play(self, word: Optional[Item] = None) -> bool:
        """Play while a play press runs: its newest target again, at the
        second it was asked for — after a Pause or a Stop, at the one a Seek
        after it gave — a start of its own (_press); a press a new queue
        overtook is none (_live), nor one that takes no word (_leading).
        Otherwise Play
        on a playlist that is no mirror (lost, drifted, a tail) of an entry
        of ours: on a pause it only resumes — the sound never stops for a
        rebuild — and what lies behind the entry HQPlayer reads is repaired
        as the reconverge does. From a stop — one the poller has not read yet
        too: HQPlayer is asked in the Play's own sequence, for its own Play
        would start its list from the top — and while another controller
        holds HQPlayer (_taken: never its Play, nor a resume of that
        controller's entry), HQPlayer takes the queue afresh and starts at
        the spot — where another controller cut the node's own listen among
        them (_note_listen) — else at the slot it stopped on — named by what
        its entry is, as a Play after a Stop replays the entry it stopped
        on — else at the first (_press); an empty queue starts nothing, said
        in words. `word`: a held Play carried out (_play)."""
        with self._press_lock:
            press = self._leading()
            newest = press.newest() if press is not None else None
            moved = press.halt_second if press is not None and press.halted() else None
        if newest is not None:
            target, position = self._resolved(newest) or (newest.target, newest.position)
            if moved is not None and target is newest.target:
                position = moved                # the spot a Seek after the halt gave
            return self._press(target, position, item=word)
        last, stopped = self._last_tick, False
        if last is not None and last.state in ("paused", "playing") and not self._taken():
            n = self._link.reserve() if word is None else None

            def play(h: HQPlayerClient) -> Optional[str]:
                nonlocal stopped
                if self._start_is_this_play(n, word):
                    return None                 # the start under way, as its turn came: this Play
                # Waited for, and said to be a build once it is late, as the
                # Play itself is: a silence that Play waits out ends none here
                now = h.get_status(wait=h.waits.get("Play"), watched=True)
                if now is not None and now.state == PlaybackState.STOPPED:
                    stopped = True
                    return None
                self._goes(n)
                owed = self._owed_on(h, now)
                if owed is not None:
                    # A start, watched as one (the slot loads inside it:
                    # _status_of reads it so while it is under way)
                    with self._intent("play", slot=owed[0].n):
                        return self._start_held(h, *owed, fallback=True, spends=None)
                if not h.play():
                    return HQPlayerClient.refusal(h)
                self._spent(None)
                if last.state == "paused" and self._mirror in ("lost", "drift"):
                    self._list_found(h)
                return None
            refusal = self._local.refusal = _worded(self._cmd(play, item=word), None)
            if refusal is not None:
                logger.warning("HQPlayer did not take Play: %s", diag.redact_text(refusal))
            ok = refusal is None
            if not stopped:
                if ok and last.state == "paused" and self._mirror in ("lost", "drift"):
                    self._start_reconverge(press=True)
                self.poke()
                return ok
        spot = self._spot_at()
        stood = last.item if last is not None and (stopped or last.state == "stopped") else None
        target = (self._queue.item_at(spot[0]) if spot is not None
                  else stood if stood is not None and self._queue.index_of(stood) is not None
                  else self._queue.item_at(1))
        if target is None:
            # An empty queue: what HQPlayer's playlist still holds is none of
            # it (a removal that played out), never played as it stands
            self._local.refusal = "the queue is empty"
            return False
        if not self._link.word_waiting() and self._start_under_way(
                play=self._link.reserve() if word is None else word.n):
            # A press is never behind the command lock: decided as it is
            # asked, unless a word asked before it still waits its turn there
            return True
        return self._press(target, spot[1] if spot is not None else 0, item=word)

    def _list_found(self, h: HQPlayerClient) -> None:
        """The playlist a Play that took a pause off found, read behind it in
        its own sequence — after it, so the sound never waits: the repair it
        begins is a word on that list (_found). Not given, it is the one last
        judged."""
        try:
            playlist = h.get_playlist()
        except ConnectionError as e:
            logger.debug("HQPlayer's playlist behind a Play: %s", e)
            return
        if h.last_error is None:
            self._listed = _uris(playlist)

    def _press(self, target: QueueItem, position: int, *, item: Optional[Item] = None,
               afresh: bool = False) -> bool:
        """A play press on a playlist that is no mirror (lost, drifted, a
        tail mirror): HQPlayer takes the queue afresh — once — and starts at
        `target` — at `position` while it took that very track, else at the
        next it took, from 0 s — as background work through the link: the
        caller is answered at once, the status saying the queue is being
        taken again (pressing names the track). Every play intent made while
        it runs — a Play, a tap, Next, Previous, a DSP change's resume
        (`item`) — is one more start of the same press, numbered as it comes
        on the intent clock: at its end the newest one no newer intent
        superseded goes. One asked while a queue mutation holds words is a
        start among them, its track found among what HQPlayer is handed (one
        not there is refused in words). No retry; no route waits for it.
        While another controller holds HQPlayer its playlist is no mirror,
        whatever the canary last said: the press takes the queue afresh,
        which stops that controller's playback — so a press that begins on
        an HQPlayer another controller holds, or that rests on its playlist
        (_rests_on_another), sends nothing until the slot it would start is
        known to open (since 2026-11-24: a Play on a queue none of whose
        files was there stopped the other node's music and played nothing).
        The first slot from `target` on whose way in is not unplayable: a
        stream still to come, or one whose bytes are out of RAM, is waited
        for in the node (_park, as a press: its landing takes HQPlayer, and
        a stream that fails walks on to the next); with none, nothing is
        sent, refused in words. A file is known to open as far as this
        output can tell: one this node holds is looked at by the playback
        manager before a new queue's start and before a Play of the queue
        held (PlaybackManager.before_start), never here — and HQPlayer
        refusing a file the node can read still answers after the Stop.
        `afresh`: HQPlayer is handed the queue again whatever the mirror
        says (a slot it was never handed, an entry in another shape) — the
        mirror is lost to the press as it begins, never by one that waits or
        is refused here."""
        items = self._queue.snapshot()
        at = next((i for i, it in enumerate(items) if it is target), None)
        following = items[at:] if at is not None else [target]
        opens = next((it for it in following if it.opener().get("kind") != "unplayable"), None)
        to_come = self._bytes_away(opens)
        with self._press_lock:
            waits = (self._inflight is None and self._live(self._pressed) is None
                     and (opens is None or to_come is not None)
                     and (self._taken() or self._rests_on_another()))
        if waits and opens is None:
            logger.info("a play press on an HQPlayer another controller holds: nothing from slot %s on "
                        "opens here — nothing sent", "-" if at is None else at + 1)
            self._local.refusal = ("it is no longer in the queue" if at is None
                                   else f"nothing from slot {at + 1} on is on this HQPlayer")
            return False
        if waits:
            return self._park(opens, position if opens is target else 0, to_come, start=item, press=True)
        if afresh:
            self._move_mirror("lost", by="press")
        with self._press_lock:
            words = self._inflight
            if words is not None:
                held = (target if words.index(target) is not None else
                        next((it for it in words.items if target.track_id is not None
                              and it.track_id == target.track_id), None))
                if held is None:
                    self._local.refusal = "it is not in the queue being loaded"
                    return False
                if item is not None and words.yielded(item.n):
                    self.poke()
                    return True     # a tap that waited its turn: it yielded
                words.starts.append(_Start(
                    item or self._link.item("start", self._link.accept("transport")), held,
                    position, words.items[words.index(held) - 1:], None))
                self.poke()
                return True
            taken = self._taken()
            if taken:
                self._drifted("another controller holds HQPlayer")
            if item is None:
                item = self._link.item("start", self._link.accept("transport"),
                                       queue=self._queue, generation=self._queue.generation)
            press = self._live(self._pressed)
            begun = press is None
            if begun:
                press = self._pressed = _Press(
                    self._link.item("press", item.n, queue=self._queue,
                                    generation=self._queue.generation),
                    self._queue.generation, self._spot_gen, taken_back=taken,
                    held_paused=taken and self._held_paused)
            press.starts.append(_Start(item, target, position, following, self._spot))
        if begun:
            threading.Thread(target=self._press_run, args=(press,), daemon=True,
                             name="hqp-press").start()
        self.poke()
        return True

    def pressing(self) -> Optional[dict]:
        _, at = self._pressed_at()
        if not at:
            return at if at is None else {}
        return {"index": at[2], "track_id": at[0].track_id, "position": at[1]}

    def _pressed_at(self) -> tuple:
        """(whether a queue mutation's words were in flight, the start they or
        a play press hold) in one read: that start as (its item, its second,
        its slot), () where they hold none any more (a Pause or a Stop, a
        newer word), None with nothing pressed."""
        with self._press_lock:
            words = self._inflight
            if words is not None:
                # What HQPlayer is handed: the slot is the one the track
                # takes once the mutation commits
                start = words.live(self._link)
                if start is not None:
                    at = (start.target, start.position)
                elif words.halted() or words.starts:
                    return True, ()
                elif words.owes and words.base is not None:
                    at = words.base
                else:
                    return True, None
                return True, (at[0], at[1], words.index(at[0]))
            press = self._live(self._pressed)
            start = press.live(self._link) if press is not None else None
        if press is None:
            return False, None
        at = self._resolved(start) if start is not None else None
        return False, (() if at is None else (at[0], at[1], self._queue.index_of(at[0])))

    def _press_run(self, press: _Press) -> None:
        try:
            background("HQPlayer did not take the queue for the play press",
                       lambda: self._press_once(press),
                       needed=lambda: "HQPlayer was detached" if self._detached else None,
                       until=lambda: self._detached)
        finally:
            self._press_ended(press)
            self.poke()

    def _press_once(self, press: _Press) -> None:
        """The press's work — from its first step again after a build it
        waited out (through). The queue is read under the queue lock, its
        URIs made and handed over off it: a queue edit meanwhile is the
        queue's alone and never waits for the rebuild. Then the end, under
        the lock again, and the start it owes once the lock is let go. A
        press none of whose starts is live as its rebuild would go, holding
        no Pause or Stop — a word made before it began, without it, came
        first (a tap that waited its turn) — rebuilds nothing, and is let go
        as it decides; from the moment none of its starts is live, holding no
        Pause or Stop, it takes no word but a start of its own — a tap, Next,
        Previous, a Play from a stop (_press), which it hands over as a press
        does (_leading): the rest go as on a playlist that is no mirror, the
        playlist stays no mirror, and HQPlayer gets the queue back at its
        next answer without a stop."""
        from playback.manager import manager
        # An add HQPlayer owes lands behind whatever it holds once it is
        # carried out: the queue is handed afresh after its answer
        self._link.wait_owed(lambda: self._detached)
        taking = manager.mirror_locked(self, lambda: self._press_begin(press))
        if taking is None:
            return
        if taking is _IN_STEP:
            manager.mirror_locked(self, lambda: self._press_end(press, None, taking, None))
        else:
            layout, _ = taking
            uris = [self._uri_for(it) for it in layout.handed]
            att = self._watch("rebuild", uris=uris, items=list(layout.handed))
            att.taken_back, att.held_paused = press.taken_back, press.held_paused
            with self._steps(att):
                with self._link.command(item=press.item):
                    self._check_attached()
                    with self._press_lock:
                        dead = press.live(self._link) is None and not press.halted()
                        if dead and self._pressed is press:
                            # Never joined again: a press over in all but its
                            # end would take a word and act on nothing, and the
                            # reconverge the loss below arms would leave the
                            # playlist to it
                            self._pressed = None
                    if not dead:
                        self._clears_for(uris)
                        if _hqp_safe(self._link, lambda h: h.stop(), "Stop") is not False:
                            press.stopped = True    # its answer lost, it may have
                        run = self._link.client.losses
                        taken, unsent = _add_uris_with_retry(self._link, uris,
                                                             clear_first=True)
                        press.took = run, [u for u, t in zip(uris, taken) if t]
                        if any(taken):
                            self._cleared(uris)
                        # Nothing of the queue for this HQPlayer — emptied
                        # while the press waited its turn, every slot a gap
                        # here — has no add to carry the clear: a PlaylistClear
                        # of its own, as a new queue's (_afresh). Not taken,
                        # the mirror is lost by how: refused or unanswered
                        uncleared = None
                        if not uris:
                            took = _hqp_safe(self._link, lambda c: c.playlist_clear(), "PlaylistClear")
                            if took:
                                self._cleared(uris)
                            else:
                                uncleared = "refusal" if took is False else "silence"
                if dead:
                    att.request_end("superseded")
                    self.lose_mirror("a word made before the play press began came first")
                    return
                self.poke()
                manager.mirror_locked(self, lambda: self._press_end(press, att, taking,
                                                                    (taken, unsent, uncleared)))
        self.queue_start()

    def _press_begin(self, press: _Press):
        """The press's first step, under the queue lock. A new queue since
        (a replace) took HQPlayer itself: nothing (None). In step
        again meanwhile — a reconverge, the canary — nothing is rebuilt
        (_IN_STEP). Otherwise each slot's way in is read again and HQPlayer
        is handed the queue as it stands; the queue's edits are its own until
        the press ends (the mirror lost to it). Returns the layout handed
        over and each slot's way in as it was (_slot_key)."""
        if self._queue.replaced_since(press.generation):
            return None
        if self._mirror == "step":
            return _IN_STEP
        self._ways_in()
        self._link.refusals = []
        # The horizon from where the press starts: the newest start's track
        with self._press_lock:
            newest = press.newest()
        self._place_horizon(self._queue.snapshot(), newest.target if newest is not None else None)
        layout = self._layout()
        self._move_mirror("lost", by="press")
        return layout, [_slot_key(it) for it in layout.handed]

    def _press_end(self, press: _Press, att: Optional[diag.Attempt], taking, out) -> None:
        """The press's last step, under the queue lock. A new queue since
        took HQPlayer itself. Otherwise what HQPlayer took is judged (_took)
        and the queue's edits made meanwhile followed (_follow_edits), and
        the press ends: the newest start no newer intent superseded is owed
        (_owe_start) — at its target, the target gone at the next track still
        queued; on a playlist the edits left no mirror, at HQPlayer's own
        entry for it — HQPlayer, stopped by the hand-over, resting at the
        start's spot until it goes. None goes — a Pause, a Stop or a newer
        intent came last: HQPlayer stays stopped where the press was asked to
        start, and a Pause or a Stop stops it there when the press rebuilt
        nothing."""
        void = (self._queue.replaced_since(press.generation)
                or self._link.superseded(press.item) is not None)
        took, holds = not void, None
        if not void and taking is not _IN_STEP:
            layout, keys = taking
            taken, unsent, uncleared = out
            took = self._took(layout.handed, taken, unsent, "of the queue for the play press")
            if took and uncleared is not None:
                # Its playlist is what it was: unanswered, HQPlayer gets the
                # queue at its next answer; refused, at the next play press
                self.lose_mirror("HQPlayer did not clear its playlist for the play press",
                                 by=uncleared)
                took = False
            if took:
                holds = self._follow_edits(press, layout.handed, keys, taken)
        with self._press_lock:
            if self._pressed is press:
                self._pressed = None
            start = press.live(self._link) if took else None
            halted = press.halted()
        if start is not None:
            go = self._press_start(start, holds)
            if go is not None:
                spot, send = go
                held = start.held
                if taking is not _IN_STEP:
                    # Taken afresh while stopped, HQPlayer rests at the start's
                    # spot until the start goes (as _rebuild leaves one): a
                    # Play landing first starts there, and spends it
                    with self._spot_lock:
                        self._spot = held = spot
                        self._spot_gen += 1
                self._owe_start(att or self._watch("play"), start.item, lambda _: send(held),
                                spot=spot)
                return
        if att is not None and (took or void):
            att.request_end("superseded")
        if void:
            return
        if taking is _IN_STEP and halted:
            self._cmd(lambda h: _hqp_safe(self._link, lambda c: c.stop(), "Stop"),
                      item=press.item)
        if press.stopped or (taking is _IN_STEP and halted):
            at = self._left_at(press)
            if at is not None:
                self._put_back(at, press.spot_gen, rests=True)

    def _press_start(self, start: _Start, holds: Optional[list]) -> Optional[tuple]:
        """Where the press's start goes and how: (its spot, the send — given
        the spot it spends). On the mirror, at its track's slot as it stands
        when it is sent; on a playlist the queue's edits left no mirror, at
        the entry HQPlayer holds it at — the first track from the target on
        that is still queued and HQPlayer took. None when nothing is left to
        start."""
        if self._mirror == "step":
            at = self._resolved(start)
            if at is None:
                return None
            return at, lambda held: self._start_item(at[0], at[1], start.item, held)
        for it in start.following:
            n = next((i for i, h in enumerate(holds or [], 1) if h is it), None)
            if n is None or self._queue.index_of(it) is None:
                continue
            second = start.position if it is start.target else 0
            return (it, second), lambda held: self._start_entry(
                *self._prepared((Entry(n), second, it)), fallback=True, item=start.item, spends=held)
        return None

    def _follow_edits(self, press: _Press, handed: list, keys: list, taken: list) -> list:
        """The queue's edits made while HQPlayer took it for the press: none,
        or tracks appended behind what it took — those follow it, and it is
        in step. Any other — a removal, a new order, a play-next, a slot
        re-bound — loses the mirror: the press starts at HQPlayer's own entry,
        and once that start is over what lies behind it is made the queue's
        (_reconverge). Returns what HQPlayer holds, in order."""
        holds = [it for it, t in zip(handed, taken) if t]
        ways = [k for k, t in zip(keys, taken) if t]
        now = self._layout().handed
        if len(now) < len(holds) or any(a is not it or _slot_key(a) != k
                                         for a, it, k in zip(now, holds, ways)):
            self.lose_mirror("the queue changed while HQPlayer took it for the play press", by="behind")
            return holds
        rest = now[len(holds):]
        if rest:
            uris = [self._uri_for(it) for it in rest]
            added, unsent = self._cmd(lambda h: _add_uris_with_retry(self._link, uris, behind=press.took),
                                      item=press.item)
            self.poke()
            if not self._took(rest, added, unsent, "queued while HQPlayer took the queue"):
                # Restarted since it took the queue: no place in it to start from
                return holds if self._link.client.losses == press.took[0] else []
            holds += [it for it, t in zip(rest, added) if t]
        self._in_step()
        return holds

    def _press_ended(self, press: _Press) -> None:
        """A press whose end never came — HQPlayer silent or gone, a build it
        did not finish, a new queue, the output changed — is over all the
        same. A playlist it left half taken is no mirror: HQPlayer gets the
        queue back at its next answer (_reconverge); once its Stop went,
        HQPlayer stays stopped where the press was asked to start."""
        with self._press_lock:
            if self._pressed is not press:
                return
            self._pressed = None
        if self._mirror == "lost" and self._lost_by == "press":
            self.lose_mirror("HQPlayer did not take the queue for the play press")
        if press.stopped:
            at = self._left_at(press)
            if at is not None:
                self._put_back(at, press.spot_gen, rests=True)

    def _live(self, press: Optional[_Press]) -> Optional[_Press]:
        """`press` while it still leads somewhere — no new queue since, and
        nothing superseded its hand-over (a new queue's intent, a switch
        away); None for one overtaken: no play intent joins it, and it hands
        HQPlayer no queue the reconverge should wait for."""
        if (press is None or self._queue.replaced_since(press.generation)
                or self._link.superseded(press.item) is not None):
            return None
        return press

    def _leading(self) -> Optional[_Press]:
        """The play press a Pause, a Stop, a Play, a Seek, Next or Previous
        joins: the live one (_live), unless none of its starts is live and it
        holds no Pause or Stop — a word made on what played came first (a tap
        that waited its turn) — which takes no more words: a start a newer
        word superseded takes none, and each goes as on a playlist that is no
        mirror. A tap still joins it (_press): it names a track of its own.
        Under _press_lock."""
        press = self._live(self._pressed)
        if press is not None and press.live(self._link) is None and not press.halted():
            return None
        return press

    def _left_at(self, press: _Press) -> Optional[tuple]:
        """Where a press that started nothing leaves the spot: its newest
        start's track, at the second a Seek after a Pause or a Stop gave it
        (a target gone gives way to the next track, from its start)."""
        newest = press.newest()
        at = self._resolved(newest)
        if at is not None and press.halt_second is not None and at[0] is newest.target:
            return at[0], press.halt_second
        return at

    def _resolved(self, start: _Start) -> Optional[tuple]:
        """(the track, its second) a press's start goes at now: its target
        while the queue holds it, else the next track of `following` still
        queued, from its start; None when none is left."""
        if self._queue.index_of(start.target) is not None:
            return start.target, start.position
        nxt = next((it for it in start.following[1:] if self._queue.index_of(it) is not None),
                   None)
        return (nxt, 0) if nxt is not None else None

    def _start_point(self, slot: int, position: int) -> Optional[tuple]:
        """Where a start at the queue's `slot` lands on this HQPlayer: the
        entry the layout names, at `position`, and the slot's item there —
        for a slot it does not hold (a gap), the next one it holds, from its
        start. None when none follows."""
        layout = self._layout()
        held = layout.held(slot)
        if held is None:
            return None
        return layout.entry(held), (position if held == slot else 0), layout.items[held - 1]

    def _start_at(self, slot: int, position: int, *, fallback: bool, item: Any = None,
                  spends: Optional[tuple] = None) -> bool:
        """The queue's slot, from `position` on — where it lands on this
        HQPlayer (_start_point) — as one command sequence serving `item`, a
        start made earlier (a rebuild's, a play press's). `spends`: the spot
        it resumes (_start_held). Returns whether HQPlayer took the start."""
        start = self._prepared(self._start_point(slot, position))
        if start is None:
            return self._started(None, f"nothing from slot {slot} on is on this HQPlayer")
        return self._start_entry(*start, fallback=fallback, item=item, spends=spends)

    def _start_entry(self, entry: Entry, position: int, target: QueueItem, *, fallback: bool,
                     item: Any = None, spends: Optional[tuple] = None) -> bool:
        """The start at HQPlayer's `entry` — the queue's `target` — as one
        command sequence (_start_held) serving `item`."""
        return self._started(entry, self._cmd(
            lambda h: self._start_held(h, entry, position, target, fallback=fallback,
                                       spends=spends),
            item=item))

    def _start_held(self, h: HQPlayerClient, entry: Entry, position: int,
                    target: QueueItem, *, fallback: bool,
                    spends: Optional[tuple]) -> Optional[str]:
        """_start_on, judged in its own command sequence: taken, the
        spot it resumes is spent (_spent) — the one it read (`spends`), any
        when it read none — before a start dropped meanwhile could put one
        back; given up on — HQPlayer answered nothing past the build limit —
        whether it took it is judged at HQPlayer's next answer
        (_judge_start). The attempt it is a step of starts `target` at
        `position` (diag.Attempt.aim). On a mirror lost to a restart it
        starts nothing, and its place stays (_found_nothing). Returns
        HQPlayer's refusal, or None."""
        att = getattr(self._local, "attempt", None)
        token = self._bytes_away(target)
        if token is not None:
            # HQPlayer would open the entry and wait out the fetch on its
            # control thread: whoever made the start — a play press's, a
            # word held through a queue edit, one owed — it waits for the
            # bytes in the node, as the intent this sequence serves; one a
            # newer word superseded meanwhile is dropped, as its request
            # would be
            serving = self._link.serving()
            why = self._link.superseded(serving) if serving is not None else None
            if why is not None:
                raise Dropped(why)
            if att is not None:
                att.request_end("superseded")
            self._park(target, position, token, start=serving)
            return None
        if self._found_nothing(target, position):
            raise Dropped("HQPlayer restarted, and holds nothing of what it was handed")
        if att is not None:
            att.aim(target, position)
        stream = self._stream_token(target)
        try:
            refusal = self._start_on(h, entry, position, fallback=fallback, stream=stream,
                                     target=target)
        except Building:
            if h.timed_out:
                self._given_up(target)
            raise
        if refusal is None:
            if not self._found_nothing(target, position):
                self._spent(spends)
        elif h.timed_out:
            self._given_up(target)
        return refusal

    def _start_on(self, h: HQPlayerClient, entry: Entry, position: int, *,
                  fallback: bool, stream: Optional[str] = None,
                  twinned: Optional[bool] = None, target: Optional[QueueItem] = None,
                  opening: bool = False) -> Optional[str]:
        """The start as one command sequence, under its command lock:
        SelectTrack starts a stopped HQPlayer, the Seek lands in the start's
        opening run of silent frames before anything is heard, and the Play
        makes it play — once HQPlayer has built it, the Play returns at once
        (the client waits for each answer: no flag, no sleep). A jump to a
        slot HQPlayer refuses: with `fallback` the Play goes all the same —
        it plays where it stands, as a plain Play would (the play press) —
        without it, nothing more (a jump to a slot it does not hold).
        Returns HQPlayer's refusal, or None when it took the start.

        `stream`: the entry is a stream of the media proxy (_stream_token).
        HQPlayer cannot seek in one — it was told no length (the stream
        contract) — and opens an entry's URL anew at every start (read
        2026-11-29, a playing entry included): the second goes to the proxy
        as its word for that opening (_begins), and no Seek is sent. The word
        stands only with a start that went: one HQPlayer was never sent, or
        refused, takes it back (_begins_not) — a SelectTrack it answered, or
        left unanswered past the build limit, may have opened the entry, and
        the word then waits with its take (_Begun).

        Where HQPlayer rested paused, the slot it starts (`target`) is
        loading while HQPlayer rests stopped inside this start (_restart,
        _status_of) — never the end of a listen that goes on. It is stopped
        first only where it plays, the same file is queued at two slots it
        holds (one URL; `twinned`, read off the layout when not given) and
        the start is at a second: its own advance onto the other, between the
        word and this start, would open that one from the second — paused or
        stopped, it advances onto nothing. (A Stop before every
        start from a rest, 2c's, came out with 2026-12-01's reading: what it
        was for was a stream too short for HQPlayer's buffer, not a pause —
        HQP-STREAM-END-1 §22.) `opening`: HQPlayer still opens a start of
        this node's — no Stop."""
        seen = self._take_seen
        if stream is None:
            if _select(h, entry):
                refusal = None
                if position > 0 and not h.seek(int(position)):
                    logger.warning("HQPlayer did not seek the resumed slot: %s",
                                   diag.redact_text(h.refusal()))
            else:
                refusal = h.refusal()
                if not fallback:
                    return refusal
            if not h.play():
                return h.refusal()
            self._aims(entry, None, seen)
            return refusal
        if target is None:
            # A Seek's start: the slot is the one its stream is handed for
            target = next((it for it in self._layout().handed if self._stream_token(it) == stream), None)
        if not opening:
            now = h.get_status()
            # The slot loading inside this start (_status_of): only where a
            # listen may go on through it — HQPlayer rested paused
            self._restart = ((target, position) if now is not None and now.state == PlaybackState.PAUSED
                             and target is not None else None)
            if (now is not None and now.state == PlaybackState.PLAYING and position > 0
                    and (self._twinned(stream) if twinned is None else twinned)):
                h.stop()
        made = self._begins(stream, entry, position,
                            target.duration_seconds if target is not None else None)
        # Whether HQPlayer kept silent is this SelectTrack's to say: a request
        # that never goes (superseded, refused into a build) leaves the word
        # of the one before it
        h.timed_out = False
        try:
            selected = _select(h, entry)
        except BaseException:
            self._begins_over(stream, made, h.timed_out)
            raise
        if not selected:
            refusal = h.refusal()
            self._begins_over(stream, made, h.timed_out)
            self._restart = None
            if not fallback:
                return refusal
            return refusal if h.play() else h.refusal()
        self._begins_over(stream, made, True)
        self._aims(entry, stream, seen)
        return None if h.play() else h.refusal()

    def _aims(self, entry: Optional[Entry], stream: Optional[str] = None,
              after: Optional[int] = None) -> None:
        """This node's start HQPlayer took, kept until a status names its
        entry playing (read) — `after`: the take read last before its
        SelectTrack. `entry` None: no start a Seek could move stands (a Stop,
        HQPlayer's own Next or Previous, a plain Play)."""
        with self._begun_lock:
            self._aim = (entry, stream, after) if entry is not None else None

    def _seek_on(self, h: HQPlayerClient, seconds: int) -> bool:
        """A Seek on what HQPlayer plays, inside its command sequence: its
        own Seek for an entry it opens by path — and for one of this node's
        handed before the stream contract, whose length it was told. For a
        stream under the contract, the entry started again from that second
        (_start_on): which entry is read off HQPlayer's own playlist — the
        place its status names, the one after it while its answers still
        give the entry before's index (_runs_on), or, while it opens the
        entry and names no place, the one entry that holds the stream — and
        so is whether the same stream stands at another entry. A Seek of
        HQPlayer's own is never sent to a stream under the contract: it
        would end it. Paused, nothing is sent: the take
        owes the second (_owed), and the Play that resumes it opens the entry
        there. While HQPlayer still opens a start of this node's (_aim), the
        Seek moves the second that start begins at."""
        self._local.unsought = None
        now = h.get_status()
        busy = now is not None and now.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        entry = Entry.read(now) if busy else None
        aim = self._aim
        if (aim is not None and self._start_under_way()
                and (entry is None or (now.track_serial is not None and aim[2] is not None
                                       and now.track_serial <= aim[2]))):
            if aim[1] is None:
                return h.seek(seconds)
            if self._begins_nowhere(aim[1], seconds):
                return False
            return self._start_on(h, aim[0], seconds, fallback=False, stream=aim[1], opening=True) is None
        uri = (now.uri or "") if busy else ""
        if busy and entry is None and not uri:
            # It opens an entry and names neither its place nor what it is:
            # where HQPlayer is handed streams its own Seek would end one
            if _stream_mode():
                self._local.unsought = "HQPlayer is opening a track"
                return False
            return h.seek(seconds)
        token = _token_of(uri) if _under_contract(uri) and self._from_here(uri) else None
        if token is None:
            return h.seek(seconds)
        if self._begins_nowhere(token, seconds):
            return False
        entries = h.get_playlist()
        uris = [t.get("uri") or "" for t in entries] if h.last_error is None else []
        holds = [n for n, u in enumerate(uris, 1) if _under_contract(u) and _token_of(u) == token]
        if entry is not None:
            at = next((n for n in (entry.n, entry.n + 1) if n in holds), None)
        else:
            # Opening it, HQPlayer names the stream and no place yet: the
            # one entry that holds it
            at = holds[0] if len(holds) == 1 else None
        if at is None:
            if h.last_error is None:
                self._local.unsought = ("HQPlayer is opening a track" if entry is None
                                        else "HQPlayer is between two tracks")
            return False
        if now.state == PlaybackState.PAUSED:
            with self._begun_lock:
                self._owed = (now.track_serial, token, float(seconds))
            return True
        return self._start_on(h, Entry(at), seconds, fallback=False, stream=token,
                              twinned=len(holds) > 1) is None

    def _begins_nowhere(self, token: str, seconds: int) -> bool:
        """Is the stream `token` names one that does not begin at a second (a
        file handed as it is where its cut could not be made, a DFF, a buffer
        that is no FLAC)? Then no word is set for it — its opening there
        would be answered an error — and the Seek is refused in words. Asked
        in the Seek's own command sequence, of what HQPlayer holds."""
        from streaming import service as streaming_service
        if seconds <= 0 or streaming_service.get_proxy().begins(token) is not False:
            return False
        self._local.unsought = "this stream cannot be played from a second"
        return True

    def _owed_on(self, h: HQPlayerClient, now: Optional[TrackStatus] = None) -> Optional[tuple]:
        """The seek a paused stream owes, in the command sequence of the Play
        that resumes it — by `now`, the Status that sequence read, else one
        asked here: the start it is — (the entry, the second, the
        queue's item) — while HQPlayer still rests paused on that take
        (read() drops one whose take it left) and names a slot of the queue
        that is that stream; else None, and the Play is a plain one."""
        if self._owed is None:
            return None
        now = now or h.get_status()
        owed, entry = self._owed, Entry.read(now) if now is not None else None
        playing = self._playing(now) if entry is not None else None
        if (owed is None or playing is None or playing[1] is None or playing[2]
                or self._stream_token(playing[1]) != owed[1]):
            return None
        return entry, int(owed[2]), playing[1]

    def _started(self, entry: Optional[Entry], refusal: Optional[str]) -> bool:
        self._local.refusal = _worded(refusal, getattr(self._local, "attempt", None))
        if refusal is not None:
            logger.warning("HQPlayer did not take the start at entry %s: %s",
                           entry.n if entry is not None else "-", diag.redact_text(refusal))
        return refusal is None

    def resume_after_rebuild(self, item: Item, entry: QueueItem, position: int) -> bool:
        """Back to the queue's `entry` at the second a build left HQPlayer
        stopped at, as ONE attempt (change_dsp) serving `item`, the change's
        resume — its state read first, in the same command sequence: an
        HQPlayer that plays on is left alone (False, and no attempt). On a
        playlist that is no mirror the queue's slot names no entry of
        HQPlayer's: the resume is a start of a play press there (_press),
        carrying `item` — a newer DSP change supersedes it as it would here —
        and the press starts it (False: nothing resumed yet). Returns
        whether it resumed."""
        index = self._queue.index_of(entry)
        if index is None:
            return False            # its track left the queue meanwhile
        start = self._prepared(self._start_point(index, position))
        if start is None:
            return False            # nothing from it on is on this HQPlayer
        _, second, _ = start

        def resume(h: HQPlayerClient) -> Optional[bool]:
            asked = time.monotonic()
            now = h.get_status()
            if now is None or now.state != PlaybackState.STOPPED:
                return False
            # Where its entry stands now: a queue edit that waited its turn
            # behind the change went first
            index = self._queue.index_of(entry)
            here = self._start_point(index, position) if index is not None else None
            if here is None:
                return False
            if self._mirror != "step" or self._live(self._pressed) is not None:
                return None         # the press, off this command sequence
            at, _, target = here
            with self._intent("resume", slot=at.n) as att:
                # What HQPlayer held as the resume went, read in its own
                # sequence: stopped, the serial its build left — the poller
                # asked nothing while HQPlayer built in silence
                att.tick(now, "stopped", asked)
                return self._started(at, self._start_held(h, at, second, target, fallback=True,
                                                          spends=None))
        ok = self._cmd(resume, item=item)
        if ok is None:
            self._press(entry, position, item=item)
            return False
        self.poke()
        return ok

    def seek(self, seconds: int) -> bool:
        park = self._parked_now()
        if park is not None:
            # A start that waits for its stream: it starts at the new second,
            # and what HQPlayer plays meanwhile is not sought
            with self._spot_lock:
                moved = self._parked is park
                if moved:
                    self._parked = replace(park, second=int(seconds))
            if moved:
                self.poke()
                return True
        if self._held_seek(int(seconds)) or self._seek_pressed(int(seconds)):
            self.poke()
            return True
        held, spot = self._spot, self._spot_at()
        last = self._last_tick
        if (spot is not None and last is not None and last.state == "stopped"
                and not self._start_under_way()):
            # Stopped at the spot — the one another controller's takeover left
            # among them, no start from it under way: a Seek moves it, nothing
            # sent (HQPlayer's own would find no take of ours, or move another
            # controller's stream), and Play starts there
            with self._spot_lock:
                if self._spot is held:
                    rest = self._spot_gen == self._rest_gen
                    refusals = self._refusal_read
                    self._spot, self._spot_gen = (held[0], int(seconds)), self._spot_gen + 1
                    if rest:
                        self._rest_gen = self._spot_gen           # moved, still the rest rule's
                    if refusals is not None and refusals.gen == self._spot_gen - 1:
                        # Moved, still the takeover's spot: the row said
                        # beside it goes (the person's word is the newer), the
                        # reads for the other app's next refused track go on
                        self._refusal_read = refusals._replace(gen=self._spot_gen)
            self.poke()
            return True
        theirs = self._theirs(self._last_tick)
        if theirs is not None:
            # Nothing of ours to seek in, and its stream is not ours to move
            self._local.refusal = theirs
            return False
        ok = self._seek_sent(int(seconds))
        self.poke()
        return ok

    def _seek_sent(self, seconds: int, *, word: Optional[Item] = None) -> bool:
        """The Seek as a command of its own, on what HQPlayer plays (_seek_on).
        A stream is started again from that second — at once, or by the Play
        that resumes a paused one: what that takes time to make is made
        here, before the command sequence; a stream whose bytes are away
        waits for them as any start does (_park); and a source that does not
        begin at a second is not sought — refused in words. `word`: a held
        Seek carried out (_send_words)."""
        last = self._last_tick
        if last is not None and last.item is not None and last.state in ("playing", "paused") and seconds >= 1:
            away = self._bytes_away(last.item) if last.state == "playing" else None
            if away is not None:
                return self._park(last.item, seconds, away, start=word)
            # ...and the start HQPlayer may still be opening, which the Seek
            # would move instead (_aim)
            aim = self._aim
            streams = {self._stream_token(last.item), aim[1] if aim is not None else None} - {None}
            if not all(self._ready(token, seconds) for token in streams):
                self._local.refusal = "this stream cannot be played from a second"
                return False
        return self._command("Seek", lambda h: self._seek_on(h, seconds), word=word,
                             why=lambda h: getattr(self._local, "unsought", None) or HQPlayerClient.refusal(h))

    def _held_seek(self, seconds: int) -> bool:
        """A Seek while a queue mutation hands HQPlayer its playlist, as one
        during a play press (_seek_pressed): the newest word's second — a
        start's (a start of its own, the same track), after a Pause or a Stop
        the spot's; before any start, on a mutation that stops HQPlayer and
        owes one a start of its own at the base's track, on one that owes
        none the spot it leaves; with no track to count from a Seek once the
        queue stands. False when no mutation runs."""
        with self._press_lock:
            words = self._inflight
            if words is None:
                return False
            if words.halted():
                # The halt's second, as a press's Seek after a Pause or a
                # Stop: no word of its own — it goes with the halt
                words.halt_second = seconds
                return True
            n = self._link.accept("transport")
            newest = words.leading()
            if newest is not None:
                words.starts.append(_Start(self._link.item("start", n), newest.target, seconds,
                                           newest.following, None, steps=newest.steps))
            elif words.stops and words.base is not None and words.owes:
                target = words.base[0]
                words.starts.append(_Start(self._link.item("start", n), target, seconds,
                                           words.items[words.index(target) - 1:], None))
            elif words.stops and words.base is not None:
                words.base, words.base_moved = (words.base[0], seconds), True
                words.moved.append(n)
            else:
                words.plain.append((n, "Seek", seconds))
        return True

    def _seek_pressed(self, seconds: int, *, word: Optional[Item] = None) -> bool:
        """A Seek while a play press runs decides nothing about playing: it
        changes the second of the newest word. A start (Play, a tap, Next or
        Previous): a start of its own, numbered as it comes, the same target
        at the new second. A Pause or a Stop: only the spot the press leaves
        takes the second — nothing starts, the next Play starts there. A
        target HQPlayer refused gives way to the next track it took, at 0 s,
        as before. `word`: a held Seek carried out (_send_words) after the
        held Play its batch made a press of — no intent of its own: that
        start takes the second, unless a start made after the Seek leads the
        press by then (the Seek is dropped, as a request a newer intent
        superseded is). False when no press runs, or one that takes no word
        (_leading): the Seek goes, on what plays."""
        with self._press_lock:
            press = self._leading()
            if press is None:
                return False
            if press.halted():
                press.halt_second = seconds
                return True
            newest = press.newest()
            if word is not None:
                if newest.item.n <= word.n:
                    press.starts[press.starts.index(newest)] = replace(newest, position=seconds)
                return True
            item = self._link.item("start", self._link.accept("transport"),
                                   queue=self._queue, generation=self._queue.generation)
            press.starts.append(_Start(item, newest.target, seconds, newest.following,
                                       self._spot))
        return True

    def set_volume(self, level: float) -> bool:
        """A level somebody named — "volume 30" among them: held against the
        range HQPlayer gives first, in the same command sequence, and one
        outside it is refused in words, never sent (volume_refused)."""
        outside = None

        def put(h: HQPlayerClient) -> bool:
            nonlocal outside
            outside = volume_refused(level, h.volume_range())
            return outside is None and h.set_volume(level)
        ok = self._command("Volume", put, lambda h: outside or HQPlayerClient.volume_refusal(h),
                           intent=None)
        self.poke()
        return ok

    def volume_up(self) -> bool:
        ok = self._command("VolumeUp", lambda h: h.volume_up(), HQPlayerClient.volume_refusal,
                           intent=None)
        self.poke()
        return ok

    def volume_down(self) -> bool:
        ok = self._command("VolumeDown", lambda h: h.volume_down(), HQPlayerClient.volume_refusal,
                           intent=None)
        self.poke()
        return ok

    # -- canonical-queue mirror -------------------------------------------------------

    def _endpoint(self) -> dict:
        """The hqp_endpoints row of the HQPlayer this backend drives — empty
        until the picker or the attach registered it (hqp_library.register).
        Looked up on first use and kept once found: a row that lands while
        the output is attached is found on the next ask."""
        if not self._endpoint_row:
            import hqp_library
            self._endpoint_row = hqp_library.endpoint_by_address(
                self._link.host, self._link.port) or {}
        return self._endpoint_row

    def endpoint_forgotten(self) -> None:
        """Its row was forgotten (and registered afresh), or moved or folded
        into another (hqp_library._settle_here): looked up again."""
        self._endpoint_row = {}

    @property
    def held_endpoint_id(self) -> Optional[int]:
        """The row it holds now, without a lookup: the one a fold keeps
        (hqp_library._fold)."""
        return self._endpoint_row.get("id")

    @property
    def endpoint_id(self) -> Optional[int]:
        return self._endpoint().get("id")

    @property
    def label(self) -> str:
        """Which HQPlayer, once there can be several — the one name for it
        everywhere (hqp_library.label)."""
        import hqp_library
        ep = self._endpoint()
        return hqp_library.label(ep.get("name"), ep.get("product")) if ep else "HQPlayer"

    def _uri_for(self, item: QueueItem) -> str:
        """Playable HQPlayer URI for a queue item (_uri_of), noted in the
        hand-over ledger as handed. May transcode (m4a) — call OUTSIDE a
        command sequence; a slow transcode must never hold the connection
        hostage. Only for a slot HQPlayer holds: a gap is never handed over
        (_Layout.handed)."""
        uri, mode = self._uri_of(item)
        diag.note_handover(uri, _slot_key(item), item, mode)
        self._given.add(uri)
        return uri

    def _uri_of(self, item: QueueItem) -> tuple:
        """(the URI, how it is handed) for a queue item — an owned file by
        file-access mode (`_owned_play_uri`), a preview by its proxy URL,
        both naming the address HQPlayer reaches us at."""
        # What THIS output opens (QueueItem.play, playback.substitute): its
        # own held copy or a rip here for a slot queued elsewhere.
        from streaming.proxy import stream_url
        src = _way_in(item)
        if src["kind"] == "file":
            uri = _owned_play_uri(item, self._url_host)
            return uri, ("path" if uri.startswith("file://")
                         else "transcode" if "/preview/" in uri
                         else "cut" if src.get("cue_start") is not None else "stream")
        if src["kind"] == "hqp":
            # Held in HQPlayer's own library: it opens the path itself.
            return file_path_to_uri(src["path"]), "held"
        if src["kind"] == "proxy":
            from streaming import service as streaming_service
            return (stream_url(streaming_service.get_proxy().url_for(src["token"], host=self._url_host)),
                    "transcode" if src.get("transcode") else "preview")
        return src["uri"], "foreign"

    def _stream_token(self, item: Optional[QueueItem]) -> Optional[str]:
        """The media proxy's token of a slot this HQPlayer is handed as a
        stream (_uri_of), None for one it opens by path, a URI not the
        node's, or a slot not handed yet — where a start at a second is the
        proxy's word for the entry's next opening (_start_on), not a Seek."""
        if item is None:
            return None
        from streaming import service as streaming_service
        proxy = streaming_service.get_proxy()
        if proxy is None:
            return None
        src = _way_in(item)
        if src["kind"] == "proxy":
            return src["token"]
        if src["kind"] != "file" or (src.get("cue_start") is None and not _as_stream(src["path"])):
            return None
        path = settings.translate_to_local_path(src["path"])
        token = proxy.file_token(path, src.get("cue_start"), src.get("cue_end"))
        if proxy.file_entry(token) is None and src.get("cue_start") is not None and _as_stream(src["path"]):
            # Its cut could not be made: handed the whole file (_owned_play_uri)
            token = proxy.file_token(path)
        return token if proxy.file_entry(token) is not None else None

    def _twinned(self, token: str) -> bool:
        """Is the stream `token` names handed at more than one slot HQPlayer
        holds — the same file queued twice has one URL?"""
        return sum(self._stream_token(it) == token for it in self._layout().handed) > 1

    def _prepared(self, start: Optional[tuple]) -> Optional[tuple]:
        """A start (_start_point) at a second, its stream ready to begin
        there (_ready); a source that does not begin at a second starts from
        its top, and that is said. Bytes still away wait as any start's do
        (_start_held)."""
        if start is None or start[1] <= 0:
            return start
        entry, position, item = start
        token = self._stream_token(item)
        if token is None or self._ready(token, position):
            return start
        logger.warning("HQPlayer: slot %s starts from its top", self._queue.index_of(item))
        return entry, 0, item

    def _ready(self, token: str, second: int) -> bool:
        """The stream `token` names, made ready to begin at `second`: what
        takes time — a decoded cut, for a source not begun by its own bytes —
        is made here, off the command sequence HQPlayer would wait it out in,
        and the second the stream will truly begin at (its frame's, its
        block's) is kept for the take's reading (_begins). False for a source
        that does not begin at a second, said."""
        from streaming import service as streaming_service
        from streaming.proxy import NoBegin
        try:
            self._true_second = (token, second,
                                 streaming_service.get_proxy().prepare_begin(token, second))
        except KeyError:
            pass                    # its bytes are away: the start waits for them (_start_held)
        except (NoBegin, RuntimeError, OSError) as why:
            logger.warning("HQPlayer: the stream %s… does not begin at %d s: %s",
                           token[:6], second, diag.redact_text(str(why)))
            return False
        return True

    def read(self, status) -> None:
        """A status as the link's client read it, before anyone sees it: on a
        take a start at a second made of a streamed entry (_Begun), HQPlayer
        counts position and length from the stream's first sample — both are
        read from the track's top here, once, so every reader of a status
        reads the track's own second; a take that owes a seek made while it
        rests paused (_owed) reads at that second. A start at a second whose
        take never came — HQPlayer plays another stream by a take newer than
        it — is over, and its second waits for no opening."""
        busy = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        token = _token_of(status.uri or "")
        serial = status.track_serial
        shift, length, stale = 0.0, None, None
        from streaming import service as streaming_service
        proxy = streaming_service.get_proxy()
        with self._begun_lock:
            begun = self._begun
            served = begun.served(proxy.opened(begun.token)) if begun is not None and proxy is not None else None
            if begun is not None and served is False and not begun.bound:
                # HQPlayer opened the entry again from its top before the take
                # came: that take is the track's from its top, and no second
                # waits for it. A bound take is ended by its own serial alone —
                # a twin's opening of the same URL (its add's probe) is not its
                self._begun = begun = None
            if begun is not None:
                reads = begun.reads(status) if served is not None or begun.bound else None
                if reads:
                    shift, length = begun.second, begun.track_length
                elif reads is False:
                    self._begun = None
                elif begun.before is not None and begun.before.reads(status):
                    shift, length = begun.before.second, begun.before.track_length
                elif (begun.sent and busy and status.track_index >= 1 and status.uri
                      and token != begun.token and serial is not None
                      and begun.after is not None and serial > begun.after):
                    stale, self._begun = begun.token, None
            owed = self._owed
            if owed is not None and not (status.state == PlaybackState.PAUSED and serial == owed[0]
                                         and token == owed[1]):
                owed = self._owed = None
            aim = self._aim
            if (aim is not None and busy and status.track_index >= 1
                    and (serial is None or aim[2] is None or serial > aim[2])):
                self._aim = None        # the start's entry is named playing: the Seek is HQPlayer's or a new start
                self._restart = None
            if serial is not None:
                self._take_seen = serial
        if stale is not None:
            from streaming import service as streaming_service
            streaming_service.get_proxy().begin_at(stale, 0)
        if shift:
            status.position += shift
            if length:
                status.length = length
            elif status.length > 0:
                status.length += shift
        if owed is not None:
            status.position = owed[2]

    def _read_found(self, status) -> None:
        """The take an attach found playing (the node restarted under it),
        read for the second it began at from what HQPlayer says alone — the
        length the stream's own header gives from its top
        (MediaProxy.own_seconds) less the length HQPlayer reports — and
        `status` read so. Read from its top: one that began there, one that
        is no stream of this node's at the entry it stands at, and one whose
        source says no length here."""
        token = _token_of(status.uri or "")
        entry = Entry.read(status)
        if token is None or entry is None or not _under_contract(status.uri) or not self._from_here(status.uri):
            return
        layout = self._layout()
        slot = layout.slot(entry)
        if slot is None or self._stream_token(layout.items[slot - 1]) != token:
            return                  # its answers are another entry's still, or the playlist is no mirror
        from streaming import service as streaming_service
        own = streaming_service.get_proxy().own_seconds(token)
        if own is None or status.length <= 0:
            logger.debug("HQPlayer: the stream found playing (%s) is read from its top",
                         redact_uri(status.uri))
            return
        if own - status.length < _FOUND_FROM:
            return
        found = _Begun(token, entry.n, own - status.length, None,
                       length=layout.items[slot - 1].duration_seconds)
        found.sent = found.bound = True
        found.take, found.length, found.position = status.track_serial, status.length, status.position
        with self._begun_lock:
            self._begun = found
        self.read(status)

    def _begins(self, token: str, entry: Entry, second: int,
                length: Optional[float] = None) -> Optional[_Begun]:
        """A start of the streamed entry `token` names is about to go, from
        `second`: the proxy's word for its next opening (0 clears one set
        before), and the take it will make (_Begun — returned; None for a
        start from the top), read from the second its stream truly begins at
        where the start was prepared (_prepared). A start at a second still
        waiting for its take gives way: its word with it. Inside the start's
        command sequence."""
        from streaming import service as streaming_service
        proxy = streaming_service.get_proxy()
        with self._begun_lock:
            before = self._begun
            if before is not None and not before.bound:
                if before.token != token:
                    proxy.begin_at(before.token, 0)
                before = before.before
            proxy.begin_at(token, second)
            made = None
            if second > 0:
                true = self._true_second
                at = true[2] if true is not None and true[:2] == (token, second) else float(second)
                made = _Begun(token, entry.n, at, self._take_seen, before,
                              opened=proxy.opened(token)[0], length=length)
            elif before is not None and before.token == token and before.take is None:
                # HQPlayer 5 names no take: nothing would tell this start of
                # the same stream, from its top, from the take read so far
                before = None
            self._begun = made or before
            self._owed = None
        return made

    def _begins_over(self, token: str, made: Optional[_Begun], went: bool) -> None:
        """What became of the start _begins was called for: it `went` —
        HQPlayer answered its SelectTrack, or left it unanswered past the
        build limit and may take it yet — and its take is read once it comes;
        or it did not, and no opening meets its second."""
        if not went:
            self._begins_not(token)
        elif made is not None:
            with self._begun_lock:
                made.sent = True

    def _begins_not(self, token: str, only: Optional[_Begun] = None) -> None:
        """A start at a second of the stream `token` names did not go: no
        opening meets the second set for it, and the take read before it is
        read on. `only`: that start's own waiting take — while another
        stands (a start made since), nothing is taken back."""
        from streaming import service as streaming_service
        with self._begun_lock:
            waiting = self._begun
            if only is not None and waiting is not only:
                return
            streaming_service.get_proxy().begin_at(token, 0)
            if waiting is not None and not waiting.bound and waiting.token == token:
                self._begun = waiting.before

    def queue_changed(self, kind: str, *, play: bool = False,
                      start: Optional[tuple] = None) -> None:
        """Every mutation is mirrored in the queue_* hooks, before its commit.
        A re-bind happens under the queue — files left the library
        (PlaybackManager.rebind_files), or what opens here changed
        (reach_changed) — with nothing to mirror first, so
        HQPlayer converges on it here; while it builds and answers nothing,
        once the build is done (_converge_after_build). Every change is the
        held rate check's event, a new queue generation asking State —
        spent unasked while a refused list parks the check."""
        self._rate_event(*(("state",) if self._queue.generation != self._rate_gen else ()))
        removed, self._horizon_removed = self._horizon_removed, None
        if kind == "remove" and removed is not None:
            items = self._queue.snapshot()
            if self._horizon_at(items) is None:
                park = self._parked
                self._move_horizon(items, removed, beyond=False)
                took = self._queue.item_at(removed)
                if (park is not None and park.token == _PENDING and took is not None
                        and self._queue.index_of(park.item) is None):
                    # The start waited on the slot removed: it waits on — or
                    # goes with — the one that took its place
                    with self._spot_lock:
                        self._parked = None
                    self._park(took, 0, _PENDING, start=park.start)
        if kind == "clear":
            # The radio's clear keeps the playing slot alone: nothing behind it
            self._horizon = None
            with self._late_lock:
                self._late = []
        if kind == "rebind":
            try:
                self._converge_mirror()
            except Building:
                threading.Thread(target=self._converge_after_build, daemon=True,
                                 name="hqp-rebind").start()

    def _converge_after_build(self) -> None:
        """A re-bind HQPlayer could not follow while it built: waited out off
        the queue lock, then converged under it (PlaybackManager.mirror_step)
        against the queue and the playlist as they stand by then — unless
        this backend was detached meanwhile or its link let go. A build
        HQPlayer did not finish, or went away during, loses the mirror: it
        gets the queue back once it answers again."""
        from playback.manager import manager
        try:
            through(lambda: manager.mirror_step(self, self._converge_mirror),
                    needed=lambda: "HQPlayer was detached" if self._detached else None,
                    until=lambda: self._detached)
        except GaveUp as e:
            if e.failed:
                self.lose_mirror(f"re-bound slots: HQPlayer's playlist could not follow ({e})")
        except Dropped as e:
            logger.info("re-bound slots: HQPlayer's playlist not converged: %s", e)

    def _converge_mirror(self) -> None:
        """Bring HQPlayer's playlist back to the queue after slots changed
        under it — re-bound to another copy of their track (their file left
        the library), or their way in read again because what opens here
        changed (the music folder went, or came back): its entries name
        files that are gone, streams where the files are back, and a slot
        with nothing this HQPlayer opens is a gap now. A mirror in step or a
        tail mirror is converged — any other is the reconverge's or the play
        press's, and on an HQPlayer another controller holds the queue is
        the queue's alone: nothing sent. While HQPlayer plays or pauses an
        entry of ours, only what lies behind that entry follows
        (_follow_behind): the entry it reads is never stopped, restarted or
        handed again — since 2026-11-24; until then a changed entry at or
        before it had a playing HQPlayer rebuilt around its position and a
        paused one taken afresh, which cut the track that sounded whenever
        the folder went or came back — and what lies before it is the past.
        An entry behind it that names no slot of the queue is an edit made
        elsewhere: the canary's to judge, never converged over. Stopped,
        HQPlayer takes the queue afresh (_remirror) and the play press
        resumes at the slot it was on — the spot it held, if one — unless a
        start is on its way (one that waits for its stream, the node's own,
        HQPlayer between two entries as it moves on by itself, read or not:
        _start_on_its_way): a hand-over would drop it, so the mirror is lost
        and the reconverge hands over once that start is over. Raises Building
        while HQPlayer builds: the caller follows up once it is done."""
        if self._mirror not in ("step", "tail"):
            return
        if self._taken():
            self._drifted("another controller holds HQPlayer")
            return
        layout = self._layout()

        def read(h: HQPlayerClient) -> tuple:
            status = h.get_status()
            playlist = h.get_playlist()
            return status, (playlist if h.last_error is None else None)
        try:
            status, playlist = self._cmd(read)
        except Building:
            raise
        except (BrokenPipeError, ConnectionError, OSError) as e:
            self.lose_mirror(f"re-bound slots: HQPlayer unreachable ({e})")
            return
        # No reading is no empty playlist: HQPlayer gets the queue back at its
        # next answer
        if status is None or playlist is None:
            self.lose_mirror("re-bound slots: HQPlayer did not say what it holds")
            return
        # A state the SDK does not name is HQPlayer starting a play: a replace
        # now would stop it — the next rebind, or the play press, converges
        if not status.state.known:
            return
        busy = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        reads = _entry_in(status, playlist)
        # An entry that names no slot of the queue is an edit made elsewhere:
        # the canary's to judge, never converged over — behind the entry a
        # busy HQPlayer reads, which is all a converge touches then
        ours = playlist[reads.n:] if busy and reads is not None else playlist
        if not all(any(_reads_item(r, it) for r in self._readings(t.get("uri") or "")
                       for it in layout.items) for t in ours):
            return
        try:
            if busy:
                converged = self._follow_behind(status, playlist)
                if converged is None:
                    return          # it reads an entry we cannot place: the canary's
            else:
                # A horizon whose slot is a stream to come no more (a file
                # again) is of the queue as it was: what it holds now is read
                # by the mirror afresh
                h = self._horizon
                if ((h is None or h.opener().get("kind") == "pending")
                        and len(playlist) == len(layout.handed)
                        and self._first_divergence(playlist, layout.handed) is None
                        and self._first_reshaped(playlist, Entry(0)) is None):
                    return
                if self._start_on_its_way():
                    self.lose_mirror("the queue changed while a start is on its way", by="behind")
                    return
                playing = self._playing(status, mutating=True)
                converged = self._remirror(
                    at=playing[1] if playing is not None and not playing[2] else None)
                self.poke()
        except Building:
            raise
        except (BrokenPipeError, ConnectionError, OSError, OutputRefused) as e:
            logger.warning("re-bound slots: HQPlayer's playlist could not follow (%s)", e)
            converged = None
        if converged:
            logger.info("HQPlayer's playlist follows the re-bound slots")
        elif converged is None or self._mirror in ("step", "tail"):
            self.lose_mirror("HQPlayer's playlist did not follow the re-bound slots")

    def _rebuild(self, items: list, target: QueueItem, position: int, *, resume: bool,
                 what: str, patient: bool = False,
                 reading: Optional[tuple] = None) -> Optional[bool]:
        """Clear and reload HQPlayer's playlist with `items` — the queue, or
        a new order of it — for `target` at `position`: the ~300 ms gap of
        every change that needs an insert the protocol lacks, as a rebuild
        intent: what was left to start before it is superseded. A full
        mirror: each slot's way in read again, every slot it holds handed
        over, what it refuses a gap until the next one (_took). hqp.stop()
        is mandatory — HQPlayer ignores PlaylistAdd(clear=True) while
        playing, silently appending instead, which would double every track
        and land select_track on the wrong slot. The URIs are made before
        the sequence (_uri_for may transcode). With `resume` it starts at
        `target` once the queue lock is let go (_owe_start, _start_at),
        wherever the target is by then — `patient` for background work,
        whose failure is only logged; a start that does not go leaves its
        spot to the play press. The second holds only for the track it was
        taken on: a target HQPlayer does not hold, or refused, gives way to
        the next track it took, at 0 s. Not resuming it lands nowhere —
        SelectTrack would start a stopped HQPlayer (select) — and the spot
        stays with `target` at `position` (a gap too: the start resolves it
        when it goes), where the play press resumes. Numbered as it is asked: the play
        intents made while it hands HQPlayer the queue are held, the start it
        owes their base (_hold_words). `reading`: the entry HQPlayer read
        as the rebuild was planned (None: the plan's slot is a gap), with the
        layout it stood in then, its
        ways in held (_Layout.kept) — read again in its sequence before the
        Stop (_unread; an edit made in HQPlayer's own window meanwhile
        drifts it, and its Clear takes no entry put there):
        moved on since, nothing is sent and what plays never stops — the
        mirror is lost, HQPlayer gets what lies behind the entry it reads
        once it answers again — and None is returned. Under the queue lock.
        Returns whether HQPlayer holds the queue now — then it is in step."""
        self._ways_in(plays_on=target if resume else None)
        self._link.refusals = []
        saved = self._horizon_state()
        self._place_horizon(items, target)
        try:
            return self._rebuild_now(items, target, position, resume=resume, what=what,
                                     patient=patient, reading=reading)
        except BaseException:
            self._restore_horizon(saved)
            raise

    def _rebuild_now(self, items: list, target: QueueItem, position: int, *, resume: bool,
                     what: str, patient: bool, reading: Optional[tuple]) -> Optional[bool]:
        layout = self._layout(items)
        uris = [self._uri_for(it) for it in layout.handed]
        from_target = items[next((i for i, it in enumerate(items) if it is target), 0):]
        onward = {id(it) for it in from_target}
        first = next((i for i, it in enumerate(layout.handed, 1) if id(it) in onward), 1)
        att = self._watch("rebuild", slot=first, uris=uris) if resume else None
        with self._handing(items, stops=True, base=(target, position), owes=resume,
                           intent="rebuild") as n, self._steps(att):
            moves = self._mirror_moves
            fresh = self._afresh(uris, "rebuild", number=n, reading=reading)
            if fresh is None:
                if att is not None:
                    # Nothing went: HQPlayer's own move came first — nothing
                    # of HQPlayer's to judge, never a failure to explain
                    att.request_end("superseded")
                # Unless the check settled it already (an edit made elsewhere
                # drifts it, _unread)
                self.lose_mirror("HQPlayer does not read the slot a new order was planned on",
                                 expect=moves)
                return None
            taken, unsent, n = fresh
            took = {id(it) for it, t in zip(layout.handed, taken) if t}
            begin = next((it for it in from_target if id(it) in took), None)
            at = position if begin is target else 0
            if resume and begin is not None and unsent == len(uris):
                self._owe_start(att, self._link.item("start", n),
                                lambda it: self._start_item(begin, at, it),
                                spot=(begin, at), patient=patient)
            else:
                # Not resumed; or no start by a place goes: HQPlayer took
                # nothing from the target on, stopped answering, or restarted
                # amid it. Its Stop went, and the place is kept here alone
                self._set_spot(target, position)
        self.poke()
        if not self._took(layout.handed, taken, unsent, what):
            return False
        self._in_step()
        return True

    def _start_item(self, item: QueueItem, position: int, start: Item,
                    held: Optional[tuple] = None) -> bool:
        """A start owed for later — a rebuild's, a play press's — at `item`'s
        slot as it stands now, spending the spot it read (`held`; any when
        none)."""
        index = self._queue.index_of(item)
        if index is None:
            raise Dropped("its track left the queue")
        return self._start_at(index, position, fallback=True, item=start, spends=held)

    def queue_replace(self, items: list, *, play: bool, start: Optional[tuple] = None) -> list:
        """HQPlayer's playlist becomes what it holds of `items` — a new queue
        (intent queue), each slot's way in read for it — and the queue all of
        them (mirror-first): a slot it cannot open, or refuses while it takes
        others, is a gap (_took); refused whole, or silent before it took
        any, nothing commits, and since its Stop went (a file it refuses
        clears nothing) the mirror is lost — the next Play gives it the queue
        as it was. Nothing of `items`
        it could open: refused before anything is sent, in the gap's words.
        Cut short by a silence, the queue takes them all and HQPlayer gets
        the rest once it answers again. With `play` it starts once the
        manager has committed the replace and let the queue lock go
        (queue_start) — as one attempt with the mirror, watched with what it
        was handed: the canonical queue holds the old ones until the commit.
        The spot goes with its item when the queue is replaced, and stays
        when nothing commits. An empty queue is no replace — the manager
        commits none — and HQPlayer is handed nothing. Put together without
        `play` while another controller holds HQPlayer (_taken), the new
        queue is the queue's alone: nothing sent, that controller's playback
        left as it is — the press that takes HQPlayer back hands it over.
        So it is with `play` there, or on an HQPlayer that rests on that
        controller's playlist, while the first slot it would be handed is a
        stream still to come (since 2026-11-24; PI-NODE-2D §3.6): no Stop,
        no clear, no add until that slot is known to open — the start waits
        on it in the node, and its landing hands HQPlayer the queue afresh.
        With no other controller a streamed first slot empties the playlist
        at the tap, as before. `start` — (an item of `items`, a second) —
        plays from there instead of the first slot (an album from the track
        chosen, a history session from its stop): the whole queue is
        handed, the horizon placed from it, and the start goes to it — or to
        the first slot after it HQPlayer took, from 0 — as a rebuild's
        resume does (_start_item)."""
        if not items:
            return []
        # Refused before it is numbered or watched: it supersedes nothing
        self._link.refuse_edits()
        self._ways_in(items)
        saved = self._horizon_state()
        head, second = (start[0], int(start[1])) if start is not None else (items[0], 0)
        head_slot = next(i for i, it in enumerate(items) if it is head) + 1
        ahead = items[head_slot - 1:]
        self._place_horizon(items, head if start is not None else None)
        try:
            layout = self._layout(items)
            # Nothing it holds yet, every slot up to the first one it can open
            # still on its way (a streamed album): HQPlayer's playlist is emptied,
            # and the play waits on slot 1 until its stream lands (_park)
            waits = not layout.handed and any(it.opener().get("kind") == "pending" for it in items)
            if not layout.handed and not waits:
                self._restore_horizon(saved)
                raise OutputRefused(f"none of these tracks is on {self.label} — {self.gap(items[0])}")
            if self._taken() or self._rests_on_another():
                handed = {id(it) for it in layout.handed}
                first = next((it for it in ahead if id(it) in handed
                              or it.opener().get("kind") == "pending"), None)
                if first is None:
                    first = (layout.handed[0] if layout.handed
                             else next(it for it in items if it.opener().get("kind") == "pending"))
                at = second if first is head else 0
                to_come = self._bytes_away(first)
                if not play or to_come is not None:
                    # Played with its first slot's stream still to come, it
                    # takes HQPlayer only once that stream landed — the start
                    # waits on it as a press (_park), numbered as the new
                    # queue it is: one that fails is walked past, and where
                    # none opens that controller's playback was never touched
                    self._drifted("another controller holds HQPlayer")
                    if play:
                        self._owe_start(None, self._link.item("start", self._link.accept("queue")),
                                        lambda it: self._park(first, at, to_come, start=it, press=True))
                    return list(items)
            # From here HQPlayer is stopped before it says whether it opens
            # what it is handed: a file the node can read and HQPlayer refuses
            # (a format it does not open) still answers after the Stop — on
            # an HQPlayer another controller holds too
            uris = [self._uri_for(it) for it in layout.handed]
            given = {id(it) for it in layout.handed}
            # the attempt's slot is HQPlayer's entry: the first one handed from
            # the start on (a gap before it — a slot HQPlayer does not hold —
            # numbers its entries apart from the queue's slots)
            from_start = {id(a) for a in ahead}
            entry = next((i + 1 for i, it in enumerate(layout.handed) if id(it) in from_start), 1)
            att = (self._watch("replace", slot=entry, uris=uris, items=list(layout.handed))
                   if play and uris else None)
            if att is not None:
                # Played while another controller holds HQPlayer, as a play press
                # made then (_press): read before its hand-over clears the playlist
                att.taken_back = self._taken()
                att.held_paused = att.taken_back and self._held_paused
            base = next(((it, second if it is head else 0) for it in ahead if id(it) in given),
                        (layout.handed[0], 0) if layout.handed else None)
            with self._handing(layout.items, stops=True, base=base, owes=play,
                               intent="queue") as n, self._steps(att):
                fresh = self._afresh(uris, "queue", number=n)
                if fresh is None:
                    # Its playlist not emptied: not the queue's — the next play
                    # press hands it over
                    self._restore_horizon(saved)
                    self.lose_mirror("HQPlayer did not clear its playlist for a new queue")
                    self._local.refusal = "HQPlayer did not take the new queue"
                    return []
                taken, unsent, n = fresh
                if uris and not any(taken):
                    if unsent < len(uris) and self._link.owed is not None:
                        why = ("HQPlayer is still opening the first track of the new queue — try "
                               "again once it has")
                        self.lose_mirror(why, by="owed")
                    elif unsent < len(uris):
                        why = "HQPlayer took nothing of a new queue before it fell silent"
                        self.lose_mirror(why)
                    else:
                        why = f"HQPlayer refused all {len(uris)} tracks of a new queue"
                        self.lose_mirror(why, by="refusal")
                        self._note_refused(layout.handed, taken)
                    self._local.refusal = why
                    self._restore_horizon(saved)
                    accepted = []
                else:
                    self._in_step()
                    self._link.refusals = []
                    self._took(layout.handed, taken, unsent, "of a new queue")
                    accepted = list(items)
                    took = {id(it) for it, t in zip(layout.handed, taken) if t}
                    # From a start: the first slot from it HQPlayer took, or
                    # one still on its way — at the start's second if it is
                    # the start's own slot
                    begin = (next((it for it in ahead if id(it) in took
                                   or it.opener().get("kind") == "pending"), None)
                             if start is not None else None)
                    at = second if begin is head else 0
                    if play and begin is not None and id(begin) in took:
                        self._owe_start(att, self._link.item("start", n),
                                        lambda it: self._start_item(begin, at, it),
                                        spot=(begin, at))
                    elif play and begin is not None:
                        # its stream still to come: the start waits on it in
                        # the node, and the attempt watched for the hand-over
                        # sent no start — superseded, never a failure to explain
                        if att is not None:
                            att.request_end("superseded")
                        self._owe_start(None, self._link.item("start", n),
                                        lambda it: self._park(begin, at, _PENDING, start=it))
                    elif play and not uris:
                        # Its first slot is still on its way: the play waits on it
                        # once the queue commits
                        first = items[0]
                        self._owe_start(None, self._link.item("start", n),
                                        lambda it: self._park(first, 0, _PENDING, start=it))
                    elif play:
                        # Its Play starts the first track HQPlayer took
                        att.aim(next(it for it, t in zip(layout.handed, taken) if t))
                        self._owe_start(att, self._link.item("start", n), self._play_replaced)
        except BaseException:
            # Not committed (busy, refused, gone): the queue that stays keeps
            # the horizon HQPlayer holds it by
            self._restore_horizon(saved)
            raise
        self.poke()
        return accepted

    def _clears_for(self, uris: list) -> None:
        """HQPlayer's playlist is about to be cleared for the queue's `uris`."""
        self._given.update(uris)
        self._passing = None
        self._link.left, self._found_theirs = frozenset(), False

    def _cleared(self, uris: list) -> None:
        """HQPlayer took the clear for the queue's `uris` — on the first add
        it took of them, or as a PlaylistClear of its own: what it held is
        gone, whoever put it there. Until then what of it the node gave stays
        given (gave)."""
        self._given = set(uris)

    def _afresh(self, uris: list, intent: str, *, number: Optional[int] = None,
                reading: Optional[tuple] = None) -> Optional[tuple]:
        """HQPlayer's playlist taken afresh, as `intent` (a new queue, a
        rebuild): stopped, cleared, `uris` added — `number`: the one the
        mutation took as it began holding words (_hold_words), superseding
        from then. `reading`: the entry HQPlayer must still play and the
        layout it stands in, read first — another, or none said: nothing is
        sent, the mirror settled as _unread says, and None.
        The clear rides on the first add: an empty queue is a PlaylistClear
        of its own — one HQPlayer refuses in its words raises (OutputRefused),
        one it leaves unanswered is None too: its playlist is not the queue.
        Returns (taken, unsent) as _add_uris_with_retry does, and the
        intent's number."""
        with self._link.command(intent, number=number) as n:
            self._check_attached()
            self._link.refuse_edits()           # nothing of it sent: its Stop neither
            if reading is not None:
                now = self._link.client.get_status()
                if now is None:
                    return None
                settle = self._unread(self._link.client, now, *reading)
                if settle is not None:
                    settle()
                    return None
            self._clears_for(uris)
            if _hqp_safe(self._link, lambda h: h.stop(), "Stop"):
                with self._press_lock:
                    if self._inflight is not None:
                        self._inflight.stopped = True
            if not uris:
                took = _hqp_safe(self._link, lambda c: c.playlist_clear(), "PlaylistClear")
                if took is False:
                    raise OutputRefused("HQPlayer did not clear its playlist: "
                                        f"{self._link.client.refusal()}")
                if took is None:
                    return None
                self._cleared(uris)
                return [], 0, n
            taken, unsent = _add_uris_with_retry(self._link, uris, clear_first=True)
            if any(taken):
                self._cleared(uris)
        return taken, unsent, n

    def _play_replaced(self, item: Item) -> None:
        self._cmd(lambda h: _hqp_safe(self._link, lambda c: c.play(), "Play"), item=item)

    def _queue_takes(self, items: list, handed: list, taken: list, unsent: int,
                     what: str) -> list:
        """What the queue takes of a batch a person or a filler added —
        `handed` what of it went to HQPlayer: all of it, a slot HQPlayer
        cannot open or refused while it took others a gap of this output
        (_took); cut short by a silence, all of it too, the mirror lost
        (HQPlayer gets it once it answers again). Refused whole: nothing —
        the queue stays as it was, and so does the mirror. One notice for
        what it refused."""
        if handed and unsent == len(handed) and not any(taken):
            self._note_refused(handed, taken)
            return []
        self._took(handed, taken, unsent, what)
        return list(items)

    def queue_append(self, items: list) -> list:
        """Appended behind the last entry — the spot stays with its item —
        each slot's way in read for this HQPlayer, a slot it cannot open never
        handed over (_queue_takes). With the mirror lost the append is the
        queue's alone: lost through a silence, HQPlayer gets the queue back
        when it answers again (_reconverge); lost through a refusal, or to a
        play press under way, the press hands it over. So it is while another
        controller holds HQPlayer (_taken): its playlist is not ours to add
        to — HQPlayer would play our track inside its session — and the
        press that takes HQPlayer back hands the whole queue over."""
        self._ways_in(items)
        if self._taken():
            # Its playlist is not ours to add to: the queue's alone, the mirror
            # no mirror — the press that takes HQPlayer back hands it over
            self._drifted("another controller holds HQPlayer")
            return list(items)
        if self._mirror == "lost" or self._rests_on_another():
            # Lost; or HQPlayer rests on another controller's playlist (an
            # entry the node never gave, nothing of ours read: Roon's stream
            # before its Play, ROON-COEX §6.1 P1) — what goes behind it would
            # play inside its session: the queue's alone
            return list(items)
        if self._horizon_at(self._queue.snapshot()) is not None:
            # Behind a horizon: HQPlayer's playlist ends before a slot still
            # on its way, and what follows it is the queue's alone until it
            # lands (_extend_horizon)
            return list(items)
        # The first appended slot still on its way is the horizon now
        self._horizon = next((it for it in items if it.opener().get("kind") == "pending"), None)
        handed = self._layout(items).handed
        uris = [self._uri_for(it) for it in handed]
        try:
            taken, unsent = (self._cmd(lambda h: _add_uris_with_retry(self._link, uris))
                             if uris else ([], 0))
        except NotAnswering:
            taken, unsent = [False] * len(uris), 0
        self.poke()
        return self._queue_takes(items, handed, taken, unsent, "appended tracks")

    def queue_insert_next(self, items: list, anchor_index: Optional[int]) -> tuple:
        """Insert right after the playing slot via the seamless remove-after /
        re-append trick — the reading slot is never touched, so audio plays
        through. URI-based so it works for preview streams too. The new
        tracks go after the last entry HQPlayer holds at or before the anchor
        slot — or the slot HQPlayer reads, read in the insert's own sequence,
        when it moved on past the anchor; a spot on a gap, or a run's earlier
        track HQPlayer does not hold, has none of its own; in a tail mirror
        counted from the entry that reads the playing slot. An anchor
        HQPlayer's playlist cannot place (_place_after) is no place to edit
        by: the insert is the queue's alone and the playlist is marked no
        mirror, never added at its end. A removal HQPlayer does not take ends
        the removals there, and only what left is appended again: never an
        entry twice, and the playlist is marked no mirror (drift) until the
        next one. A slot this
        HQPlayer cannot open is never handed over (_queue_takes). With the
        mirror lost or drifted — a playlist that is no mirror is not edited by
        the queue's places — or HQPlayer not answering, the insert is the
        queue's alone, as an append on a lost mirror is. A person's play
        intents made while HQPlayer takes it are held (_hold_around).
        Returns what the queue takes and the slot it goes behind: the one
        HQPlayer read as it took the tracks, when it moved on past the
        anchor."""
        self._ways_in(items)
        if self._mirror in ("lost", "drift"):
            return list(items), anchor_index
        queue = self._queue.snapshot()
        cut = self._horizon_at(queue)
        if cut is not None and anchor_index is not None and anchor_index >= cut:
            return list(items), anchor_index    # behind the horizon: the queue's alone
        # A slot of the block still on its way is the horizon now: HQPlayer
        # takes the block up to it, and what lay behind the anchor goes back
        # only while no such slot stands before it
        ahead = next((it for it in items if it.opener().get("kind") == "pending"), None)
        handed = _Layout(items, self.gap, next((s for s, it in enumerate(items, 1) if it is ahead),
                                               None)).handed
        uris = [self._uri_for(it) for it in handed]
        at = len(queue) if anchor_index is None else anchor_index
        self._hold_around(queue[:at] + list(items) + queue[at:])
        unplaced = None
        behind = anchor_index

        def insert(h: HQPlayerClient) -> tuple:
            nonlocal unplaced, behind
            raw = h.get_playlist()
            if h.last_error is not None:
                # No reading — a silence, a refusal — is no shorter playlist:
                # the insert is the queue's, HQPlayer given the queue back
                # once it answers (never drift, which nothing mends)
                why = f"HQPlayer's playlist was not read for a play next ({h.refusal()})"
                unplaced = lambda: self.lose_mirror(why)
                return [], 0, True
            placed, unplaced = self._place_after(h, raw, anchor_index)
            if placed is None:
                return [], 0, True
            place, behind, reads = placed
            if reads is not None:
                self._held_from(queue[:behind] + list(items) + queue[behind:], reads)
            # Remove the after-segment (always the entry after `place`, which
            # the rest shift down into), then re-append it behind the new
            # tracks.
            after = [t.get("uri") for t in raw[place:] if t.get("uri")]
            removed, took = 0, True
            while removed < len(after) and (took := _hqp_safe(
                    self._link, lambda c: _remove(c, Entry(place + 1)), "PlaylistRemove")):
                removed += 1
            if took is None:
                # Gone or not, HQPlayer gets the queue back at its next answer
                self.lose_mirror("HQPlayer did not answer as the tracks after the playing one went")
            taken, unsent = _add_uris_with_retry(self._link, uris)
            if ahead is not None:
                self._horizon = ahead
            if unsent < len(uris):
                # The silence ends it: what was removed comes back with the
                # queue once HQPlayer answers again (_queue_takes loses the mirror)
                return taken, unsent, True
            if ahead is not None:
                # Behind the new horizon now: the queue's alone until it lands
                if removed < len(after):
                    self._drifted("HQPlayer did not take the tracks after the playing one away")
                return taken, unsent, True
            back, back_unsent = (_add_uris_with_retry(self._link, after[:removed])
                                 if removed else ([], 0))
            if back_unsent < removed:
                self.lose_mirror("HQPlayer fell silent while the tracks after the playing "
                                 "one went back")
            elif removed < len(after) or not all(back):
                self._drifted("HQPlayer did not take the tracks after the playing one back")
            return taken, unsent, True
        try:
            taken, unsent, _ = self._cmd(insert) if (uris or ahead is not None) else ([], 0, True)
        except NotAnswering:
            taken, unsent = [False] * len(uris), 0
        self.poke()
        if unplaced is not None:
            unplaced()
            return list(items), anchor_index
        return self._queue_takes(items, handed, taken, unsent, "tracks to play next"), behind

    def _place_after(self, h: HQPlayerClient, raw: list, slot: Optional[int]) -> tuple:
        """How many of HQPlayer's entries the tracks played after the queue's
        `slot` go behind — every entry holding a slot up to it, a gap or not,
        or up to the slot HQPlayer reads, read again here, when it moved on
        past it; in a tail mirror counted from the entry that reads the
        playing slot — or the node's own removal playing out, which a slot 0
        names at the queue's head. No anchor: behind them all. Returns ((that
        number, the queue slot they go behind, the queue's track HQPlayer
        reads as read here — None with no anchor, or in step with HQPlayer
        stopped on no slot of the queue's), None),
        or (None, what marks the playlist) when HQPlayer's playlist cannot
        place it: reading no slot of the queue's — another controller's
        entry; in step also an entry it is opening, a stop under way or a
        state the SDK does not name, which gives no verdict, or a playlist
        not the queue's it holds (an edit made in its own window no tick has
        read yet: the canary's verdict on `raw`, as _entry_read gives it) —
        or reading a file queued at more than one slot it holds (no verdict
        which)."""
        if slot is None:
            return (len(raw), None, None), None
        expect, layout = self._mirror_moves, self._layout()
        if self._mirror != "tail":
            # The slot it plays, read now: moved on past the anchor since the
            # status the anchor came from, the tracks go behind what it reads
            now = h.get_status()
            if now is None:
                return None, lambda: self.lose_mirror(
                    "HQPlayer did not say what it reads for a play next")
            named = now.state in (PlaybackState.STOPPED, PlaybackState.PAUSED,
                                  PlaybackState.PLAYING)
            playing = self._playing(now, mutating=True) if named else None
            if playing is None:
                return None, lambda: self.lose_mirror(
                    "HQPlayer gave no verdict on what it reads for a play next")
            if playing[2]:
                return None, lambda: self.lose_mirror(
                    "HQPlayer reads an entry that is not the queue's for a play next")
            if (len(raw) != len(layout.handed)
                    or self._first_divergence(raw, layout.handed) is not None):
                # Counted from the queue's places, the tracks would land
                # elsewhere — before the entry playing, or in its place
                return None, lambda: self._judge_mirror(raw, now, expect=expect, layout=layout)
            starts = self.start_slot()
            if starts is not None:
                # The start on its way is where the words count from, wherever
                # HQPlayer still reads
                return (layout.upto(slot), slot, self._queue.item_at(starts)), None
            if playing[0] > slot:
                slot = playing[0]
            return (layout.upto(slot), slot, playing[1]), None
        read, settle = self._tail_read(h, layout, raw)
        if read is None:
            return None, settle
        if slot < read.slot:
            # HQPlayer moved on past the anchor since the status it came
            # from (a removal that played out, its own Next): the tracks go
            # behind what it reads, as in step
            slot = read.slot
        # A removal playing out is no slot of the queue's to count words from
        return (read.entry.n + layout.upto(slot) - layout.upto(read.slot), slot,
                None if read.out else self._queue.item_at(read.slot)), None

    def _entry_read(self, h: HQPlayerClient, now, layout: _Layout) -> tuple:
        """The entry of `layout` — HQPlayer's playlist as the node handed it,
        in step — that HQPlayer plays or pauses as `now` finds it, read
        inside an edit's own sequence: (entry, None), or (None, what settles
        the mirror, for the caller to run — it sends nothing) where no edit
        may go by it.
        Where its Status names no URI (HQPlayer 5, a raw stream named bare)
        its place says; where the slot that place gives is the one the URI
        names (_reads_item), and the Status counts as many entries as the
        node handed over, `now` alone says — no request more. Another count
        is an edit made in HQPlayer's own window or by another controller:
        behind the entry read, the place and the URI agree over it, and an
        edit by place would take out an entry the node never handed over
        (B-649). An edit made there that keeps the count — two entries
        swapped, one removed and one put in — is not seen here: the canary's,
        within DRIFT_CHECK_EVERY ticks. One it
        names as no slot of `layout` is another controller's: no entry, the
        mirror lost, as a play next has it. Where the two disagree — a place
        that lags the entry it names (Desktop 6's answers in transit,
        B-502), or an edit made in HQPlayer's own window no tick has read
        yet — HQPlayer's playlist, listed in the same sequence (_as_handed),
        decides: still `layout`, the entry its URI names there (_entry_in);
        another, none. Not listed, or naming no entry of it, the mirror is
        lost."""
        reads = Entry.read(now)
        if reads is None:
            return None, lambda: self.lose_mirror("HQPlayer did not say what it reads for an edit")
        slot, readings = layout.slot(reads), self._readings(now.uri)
        if (now.tracks_total == len(layout.handed)
                and (not now.uri or (slot is not None
                                     and any(_reads_item(r, layout.items[slot - 1]) for r in readings)))):
            return reads, None
        if (readings and not self._handed_here(now.uri)
                and not any(_reads_item(r, it) for r in readings for it in layout.handed)):
            return None, lambda: self.lose_mirror(
                "HQPlayer reads an entry that is not the queue's for an edit")
        playlist, settle = self._as_handed(h, now, layout)
        if settle is not None:
            return None, settle
        found = _entry_in(now, playlist)
        if found is None:
            return None, lambda: self.lose_mirror(
                "HQPlayer reads an entry that is not the queue's for an edit")
        return found, None

    def _as_handed(self, h: HQPlayerClient, now, layout: _Layout) -> tuple:
        """HQPlayer's playlist, listed inside an edit's own sequence: (it,
        None) while it is `layout`, what the node handed over — else (None,
        what settles the mirror): the canary's verdict on it — an edit made
        elsewhere drifts, never mended by a reconverge; an edit by place
        would land on another entry, one of theirs or the one playing among
        them — or the mirror lost where HQPlayer did not list it."""
        expect = self._mirror_moves
        playlist = h.get_playlist()
        if h.last_error is not None:
            why = f"HQPlayer's playlist was not read for an edit ({h.refusal()})"
            return None, lambda: self.lose_mirror(why)
        if (len(playlist) != len(layout.handed)
                or self._first_divergence(playlist, layout.handed) is not None):
            return None, lambda: self._judge_mirror(playlist, now, expect=expect, layout=layout)
        return playlist, None

    def _unread(self, h: HQPlayerClient, now, entry: Optional[Entry], layout: _Layout) -> Optional[Callable]:
        """None while HQPlayer, as `now` finds it, still reads `entry` of
        `layout` — playing or paused on it, by what its entry names
        (_entry_read); never where the plan stood on a slot it does not hold
        (None) — or rests stopped on `layout` as it was handed,
        listed: a stopped HQPlayer's Status counts no entries (Desktop says 0,
        whatever its playlist holds); else what settles the mirror once
        the sequence is over: lost where HQPlayer moved on, opens an entry,
        stops or says a state the SDK does not name (it gets what lies
        behind the entry it reads once it answers again), as _entry_read
        says where its playlist decides."""
        if now.state == PlaybackState.STOPPED:
            return self._as_handed(h, now, layout)[1]
        if now.state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            reads, settle = self._entry_read(h, now, layout)
            if settle is not None or reads == entry:
                return settle
        return lambda: self.lose_mirror("HQPlayer does not read the slot a new order was planned on")

    def _tail_read(self, h: HQPlayerClient, layout: _Layout,
                   playlist: Optional[list] = None) -> tuple:
        """In a tail mirror, the queue slot HQPlayer reads and its entry, read
        inside the edit's own sequence — or the node's own removal playing
        out there, behind the queue's slots up to its place (_out_at): an
        edit counts from that place: (_Read, None) — or (None, what settles
        the mirror) when what lies behind that entry is not the queue behind
        it (an edit made in HQPlayer's own window or by another controller:
        drift, whatever the count says), or when the
        entry names no slot of the queue's (stopped on an entry not the
        queue's included: slot 0), or a file queued at more than one slot
        HQPlayer holds (no verdict which one it reads: an edit behind a guess
        would land on the wrong copy). The entry is placed in HQPlayer's
        playlist by the URI the Status names (_entry_in): `playlist`, as the
        sequence listed it already, else listed here after the Status — one
        PlaylistGet more for the edit; one HQPlayer does not list places no
        entry."""
        def lost(why: str) -> tuple:
            return None, lambda: self.lose_mirror(why)
        expect = self._mirror_moves
        now = h.get_status()
        asked = h.sent_at
        if now is not None and playlist is None:
            playlist = h.get_playlist()
            if h.last_error is not None:
                return lost(f"HQPlayer's playlist was not read for an edit ({h.refusal()})")
        passing = self._plays_out(now) if now is not None else None
        reads = _entry_in(now, playlist) if now is not None else None
        if passing is not None and reads is not None:
            read = _Read(self._out_at(passing, layout.items), reads, True, now.track_serial, asked)
        else:
            playing = self._playing(now, mutating=True) if now is not None else None
            if playing is None or playing[2] or not playing[0] or reads is None:
                return lost("HQPlayer reads no slot of the queue's")
            if len(self._named(now, layout.handed)) > 1:
                return lost("HQPlayer reads a file queued at more than one slot")
            read = _Read(playing[0], reads, False, now.track_serial, asked)
        behind = layout.behind(read.slot)
        if (len(playlist) - reads.n == len(behind)
                and self._first_divergence(playlist[reads.n:], behind) is None):
            return read, None

        def settle() -> None:
            self._judge_mirror(playlist, now, expect=expect, layout=layout)
            # A tail stopped holds as it was for the canary; not for an edit
            self._drifted("HQPlayer's playlist behind the entry it reads is not the queue's",
                          only_from=("tail",))
        return None, settle

    def queue_remove(self, index: int) -> bool:
        """Mirror-first while HQPlayer's playlist mirrors the queue: the slot
        leaves the queue once it left HQPlayer — or once HQPlayer left the
        removal unanswered within its wait: the mirror lost, it removes the
        entry once its silence is over — and a removal HQPlayer refuses
        raises in its words (the slot is still there — the queue did not
        change). A slot HQPlayer does not hold (a gap) leaves the queue alone.
        In a tail mirror a slot behind the playing one is removed at the
        entry it has behind the entry read, one before it from the queue
        alone. A playlist that is no mirror — drift (an external edit, a
        mirror step HQPlayer did not take) or lost — is not edited by index:
        the removal is the queue's alone, and the next mirror carries it. A
        person's play intents made while HQPlayer takes it are held
        (_hold_around). The entry HQPlayer plays or pauses is never removed,
        read in the removal's own sequence by what it names — never by the
        place its Status gives alone, which can lag it (B-502): its slot
        leaves the queue alone, the track plays out, and the node knows it
        for its own until HQPlayer passes it (_Passing) — a mirror in step
        is a tail mirror from then on. A Status that names no entry an edit
        may go by, or one not the queue's, removes nothing: the queue's
        alone, the mirror lost; nor does a playlist that is not what the node
        handed over (_entry_read, _as_handed, _tail_read) — the entry at the
        slot's place there may be the person's own, put there in HQPlayer's
        window: the queue's alone, and drift."""
        if self._mirror in ("lost", "drift"):
            return True
        layout = self._layout()
        if layout.entry(index) is None:
            if self._queue.item_at(index) is self._horizon:
                # The horizon's own slot: once it is gone, what follows it up
                # to the next slot still to come is HQPlayer's (queue_changed)
                self._horizon_removed = index
            return True                                 # a gap, or behind the horizon
        queue = self._queue.snapshot()
        self._hold_around(queue[:index - 1] + queue[index:])
        head = tuple(queue[:index - 1])
        passing = settle = None
        tail = self._mirror == "tail"

        def placed(h: HQPlayerClient) -> Optional[Entry]:
            """The entry that holds the slot, as the removal's own sequence
            finds HQPlayer; None: nothing of HQPlayer's to remove."""
            nonlocal passing, settle
            if tail:
                read, settle = self._tail_read(h, layout)
                if read is None or index < read.slot or (read.out and index == read.slot):
                    return None                         # the part before: the queue's
                if index == read.slot:
                    passing = _Passing(queue[index - 1], head, read.take, read.entry, read.asked)
                    return None                         # what HQPlayer reads plays out
                # Behind the entry read, HQPlayer holds the queue's slots in order
                return read.entry + (layout.upto(index) - layout.upto(read.slot))
            now = h.get_status()
            if (now is None or not now.state.known or now.state == PlaybackState.STOPREQ
                    or (now.state != PlaybackState.STOPPED and Entry.read(now) is None)):
                settle = lambda: self.lose_mirror("HQPlayer did not say what it reads as a removal went")
                return None
            target = layout.entry(index)
            if now.state == PlaybackState.STOPPED:
                _, settle = self._as_handed(h, now, layout)
                return target if settle is None else None
            # The entry it reads by what it names, never by the place its
            # Status gives alone
            asked = h.sent_at
            reads, settle = self._entry_read(h, now, layout)
            if reads is None:
                return None
            if reads == target:
                passing = _Passing(queue[index - 1], head, now.track_serial, target, asked)
                return None                             # what HQPlayer reads plays out
            return target

        def remove(h: HQPlayerClient) -> bool:
            target = placed(h)
            return target is None or _remove(h, target)
        unanswered = False

        def why(h: HQPlayerClient) -> str:
            nonlocal unanswered
            unanswered = not h.answered
            return h.refusal()
        refusal = self._refusal_of("PlaylistRemove", remove, why, intent=None)
        if passing is not None:
            with self._passing_lock:
                self._passing = passing
            self._move_mirror("tail", only_from=("step",))
        if settle is not None:
            settle()
        self.poke()
        if refusal is not None and unanswered:
            # HQPlayer carries out after its silence what was sent into it, and
            # may have before its connection ended: the slot leaves the queue,
            # and HQPlayer gets the queue back once it answers again
            self.lose_mirror(f"HQPlayer did not answer a removal ({refusal})")
            return True
        if refusal is not None:
            raise OutputRefused(f"HQPlayer did not remove it: {refusal}")
        return True

    def queue_clear_after_current(self, archive: Callable[[], None], at: Optional[int]) -> tuple:
        """Radio start. PlaylistClear keeps the reading slot intact — it
        erases everything queued around the current track while the seed
        plays on. The seed is the track of a start on its way (start_slot),
        else the one HQPlayer reads in the clear's own sequence, else `at`: a
        queue edit as any other, it supersedes no start. The session rotation
        (`archive`, handed to the writer) runs in the same command sequence,
        before the clear: busy or lent, the sequence is refused before
        either; a clear HQPlayer refuses leaves the queue as it is
        (mirror-first), and the radio follows it, history rotated; one it
        leaves unanswered within its wait is the queue's — the radio goes on,
        the mirror lost, and HQPlayer clears once its silence is over.
        Reading the seed, HQPlayer holds the queue after it — in step, a tail
        mirror too. With a start on its way to an entry HQPlayer does not
        read yet, the clear would take that entry away: it is the queue's
        alone, and HQPlayer gets the queue behind that start ("behind",
        _reconverge) — or from the play press that makes it. What HQPlayer
        still plays then is the node's own removal playing out (_Passing).
        Stopped with no start, HQPlayer reads no entry its clear would keep:
        what it left is no mirror of the queue's seed, and it gets the queue
        back at its next answer. While another controller holds HQPlayer
        (_taken) the clear is the queue's alone — nothing sent — and the
        press that takes HQPlayer back hands the radio's queue over."""
        starts, passing = self.start_slot(), None
        at = starts if starts is not None else at

        def keep(reads: Optional[int] = None, now: Optional[TrackStatus] = None) -> Optional[int]:
            """The seed, and the person's words held from here on, counted
            from it: a tap that waited its turn ahead of the clear went first,
            a start of its own, and none comes between the hold and the look
            for one. Returns the slot of a start on its way."""
            nonlocal at
            seed, last = self._queue.item_at(at) if at is not None else None, self._last_tick
            second = int(last.position) if last is not None and last.queue_index == at else 0
            self._hold_words([seed] if seed is not None else [], stops=False,
                             base=(seed, second) if seed is not None else None, owes=False)
            starts = self._heads_for(now)
            slot = starts if starts is not None else reads
            if slot is not None and slot != at:
                at, seed = slot, self._queue.item_at(slot)
                self._held_from([seed], seed)
            return starts

        def clear(h: HQPlayerClient) -> tuple:
            nonlocal passing
            self._link.refuse_edits()           # before the rotation: neither goes
            archive()
            now, asked = h.get_status(), h.sent_at
            playing = self._playing(now, mutating=True) if now is not None else None
            passing = self._plays_out(now) if now is not None else None
            if passing is not None:
                playing = None                  # the node's own removal: no slot it keeps
            busy = now is not None and now.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            reads = playing[0] if busy and playing is not None and not playing[2] else None
            starts = keep(reads, now)
            if reads and reads != at:
                passing = _Passing(self._queue.item_at(reads), (), now.track_serial, Entry.read(now), asked)
            if starts is not None and reads != at:
                # Lost before a word that waits its turn is decided: none goes
                # into the list the queue has left
                self.lose_mirror("a radio began with a start on its way", by="behind")
                return True, now, None, True
            return (_hqp_safe(self._link, lambda c: c.playlist_clear(), "PlaylistClear"), now,
                    reads if passing is None else None, False)
        self._link.refuse_edits()
        if self._taken() or self._rests_on_another():
            # Another controller holds HQPlayer, or HQPlayer rests on its
            # playlist (Roon's stream before its Play): that playlist is not
            # ours to clear — the radio's clear is the queue's alone, and the
            # press that takes HQPlayer back hands the radio's queue over
            archive()
            self._drifted("another controller holds HQPlayer")
            self.poke()
            return True, at
        with self._press_lock:
            pressed = self._leading() is not None
        if pressed:
            # The play press hands HQPlayer the queue as it then stands, or
            # finds it changed at its end (_follow_edits)
            archive()
            keep()
            if self._mirror != "lost":
                self.lose_mirror("a radio began while a play press ran", by="behind")
            return True, at
        cleared, now, reads, behind = self._cmd(clear)
        if cleared is not False and passing is not None:
            with self._passing_lock:
                self._passing = passing
        if behind:
            return True, at
        if cleared is None:
            # HQPlayer clears once its silence is over: the radio goes on, and
            # HQPlayer gets the queue back once it answers again
            self.lose_mirror("HQPlayer did not answer the radio's clear")
        elif cleared and passing is not None:
            # What the queue let go plays out: the clear kept its entry —
            # HQPlayer's first now — and what the radio adds goes behind it
            # (the queue keeps nothing before it): a tail mirror, never in step
            passing.entry = Entry(1)
            self._move_mirror("tail")
        elif cleared and reads is not None:
            # It kept the entry it reads, the slot the queue keeps: whatever
            # the mirror was (a tail), HQPlayer holds the queue now
            self._in_step()
        elif cleared and (now is None or now.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)):
            self.lose_mirror("a radio began while HQPlayer read no entry to keep")
        self.poke()
        return cleared is not False, at

    def queue_reorder(self, plan: ReorderPlan) -> dict:
        """Execute a validated reorder plan against HQPlayer's append/remove
        primitives (no insert/move in the protocol — see the /reorder
        endpoint docstring for the seamless-feasibility rules). A step
        HQPlayer does not take ends the sequence there and raises in its
        words: the queue keeps its order (PlaybackManager.apply_reorder), and
        the playlist, part-way, is marked no mirror (drift). Stopped where
        the play press resumes (a spot — a reorder made while paused), the
        spot stays with its item at the second it held; a rebuild that stops
        a paused HQPlayer leaves one. A playlist that is no mirror (lost,
        drifted) is not edited by index: the new order is the queue's alone.
        A tail mirror takes a new order behind the playing slot at HQPlayer's
        offset, read in the sequence; any other new order — or one behind an
        entry that gives no verdict (no slot of the queue's, a file queued
        twice, another slot than the plan's) — is the queue's alone, and the
        mirror is lost: HQPlayer gets what lies behind its entry at its next
        answer. In step the entry is read in the sequence too: moved on since
        the plan's status, the new order is the queue's and the mirror lost
        the same way — the entry it plays is never removed, nor restarted by
        a rebuild — and so is a step HQPlayer leaves unanswered (it carries it
        out once its silence is over), and a new order made while a start
        waits for its stream: that start goes in the new order.
        The rebuild is a full mirror: what HQPlayer refuses of it is a gap
        (_took)."""
        spot = self._spot
        unchanged = {"removed": 0, "added": 0, "interrupted": False}
        if self._mirror in ("lost", "drift"):
            return unchanged
        if self._parked_now() is not None:
            # The plan's slot is the one that waits for its stream, no entry
            # HQPlayer reads, and a rebuild would be newer than that start
            self.lose_mirror("a new order made while a start waits for its stream")
            return unchanged
        tail = self._mirror == "tail"
        if tail and not (plan.seamless and plan.old_before == plan.new_before):
            self.lose_mirror("a new order the tail mirror cannot carry")
            return unchanged
        # Stopped at a spot on a gap, HQPlayer holds no entry for the slot the
        # seamless sequence pivots on — and has no sound to keep: a rebuild
        if plan.seamless and (tail or self._layout().entry(plan.status_idx) is not None):
            # Sequence (current at slot K = status_idx throughout, then
            # shifts left as we shrink the before-segment in step 3):
            #
            # 1. Empty the after-segment by repeatedly removing slot K+1.
            #    K never changes: every remove targets a slot above K.
            # 2. Append new_after in target order. All appends land at the
            #    very end, after the current slot, so K stays put.
            # 3. Walk old_before slot by slot. Tracks present in new_before
            #    (matched in subsequence order) stay; the rest are removed
            #    by remove(slot). When the last "drop" track is removed, K
            #    has shifted down by exactly (len(old_before) -
            #    len(new_before)), landing on new_status_idx as required.
            # In a tail mirror K is HQPlayer's entry that reads the slot,
            # and only steps 1 and 2 have anything to do. A slot HQPlayer
            # does not hold (a gap) has no entry: every step leaves it out.
            # URIs come from _uri_for (outside the sequence — it may
            # transcode): a raw file_path_to_uri would hand HQPlayer the
            # whole disc image for a CUE slice and an unplayable path for an
            # m4a.
            # HQPlayer holds the old order up to its horizon; the new one it
            # takes up to the first slot behind the playing one still on its
            # way — the horizon from then on
            layout = self._layout()
            holds = {id(it) for it in layout.handed}
            ahead = next((it for it in plan.new_after if it.opener().get("kind") == "pending"), None)
            upto = (plan.new_after[:next(i for i, it in enumerate(plan.new_after) if it is ahead)]
                    if ahead is not None else plan.new_after)

            def held(items: list) -> list:
                return [it for it in items if self.gap(it) is None
                        and it.opener().get("kind") != "pending"]
            old_after = [it for it in plan.old_after if id(it) in holds]
            # what follows the playing slot is handed afresh: a late slot among
            # it too, which HQPlayer then holds (no longer late)
            new_after = held(upto)
            old_before = [it for it in plan.old_before if id(it) in holds]
            # before it, only what HQPlayer holds stays — nothing is handed there
            new_before = [it for it in plan.new_before if id(it) in holds]
            uris = [self._uri_for(it) for it in new_after]
            current = layout.entry(plan.status_idx)

            unplaced = settle = None

            def reorder(hqp: HQPlayerClient) -> Optional[str]:
                nonlocal unplaced, settle
                k = current
                if tail:
                    read, settle = self._tail_read(hqp, self._layout())
                    if read is None:
                        return None
                    if read.out or read.slot != plan.status_idx:
                        unplaced = "HQPlayer reads another entry than the playing slot"
                        return None
                    k = read.entry
                else:
                    # In step too, the entry HQPlayer reads now: it may have
                    # moved on since the status the plan was made on
                    now = hqp.get_status()
                    if now is None:
                        unplaced = "HQPlayer did not say what it reads for a new order"
                        return None
                    settle = self._unread(hqp, now, current, layout)
                    if settle is not None:
                        return None
                if k is None:
                    return "HQPlayer holds no entry for the playing slot"
                taken = (all(_remove(hqp, k + 1) for _ in old_after)
                         and all(_add_one(hqp, uri) for uri in uris))
                cursor = Entry(1)
                new_before_remaining = list(new_before)
                for old_track in old_before:
                    if not taken:
                        break
                    if (new_before_remaining
                            and new_before_remaining[0] is old_track):
                        new_before_remaining.pop(0)
                        cursor = cursor + 1
                    else:
                        taken = _remove(hqp, cursor)
                if taken:
                    return None
                if not hqp.answered:
                    # HQPlayer carries the step out once its silence is over, or
                    # did before its connection ended
                    unplaced = "HQPlayer did not answer a step of the new order"
                    return None
                return hqp.refusal()
            # HQPlayer plays on through it: the play intents made meanwhile
            # are held, counted from the playing track
            last = self._last_tick
            self._hold_words(plan.order, stops=False,
                             base=(self._queue.item_at(plan.status_idx),
                                   int(last.position) if last is not None else 0),
                             owes=False)
            refusal = self._cmd(reorder)
            self.poke()
            if settle is not None:
                settle()
                return unchanged
            if unplaced is not None:
                # No entry of HQPlayer's to edit by — never one guessed: the
                # new order is the queue's, and HQPlayer gets what lies behind
                # the entry it reads once it answers again
                self.lose_mirror(unplaced)
                return unchanged
            if refusal is not None:
                self._drifted("HQPlayer did not take the new order")
                logger.warning("HQPlayer did not take the new order: %s",
                               diag.redact_text(refusal))
                raise OutputRefused(f"HQPlayer did not take the new order: {refusal}")
            self._horizon = ahead
            with self._late_lock:
                self._late = [it for it in self._late if not any(it is x for x in new_after)]
            return {
                "removed": len(plan.old_after) + (len(plan.old_before) - len(plan.new_before)),
                "added": len(plan.new_after),
                "interrupted": False,
            }

        # Fallback: clear+rebuild. Required for cases that need an insert
        # (swap inside before, after→before crossing, current right-shift).
        items, before = plan.order, self._layout().kept()
        if self._rebuild(items, items[plan.new_status_idx - 1],
                         spot[1] if spot is not None and not plan.resume else plan.position,
                         resume=plan.resume, what="in the new order",
                         reading=(before.entry(plan.status_idx), before)) is None:
            return unchanged
        return {
            "removed": len(plan.order),
            "added": len(plan.order),
            "interrupted": True,
        }


def _items_from_hqp_tracks(hqp_tracks: list, endpoint_id: Optional[int]) -> list[QueueItem]:
    """Reverse-map HQPlayer's raw playlist into QueueItems (adopt-on-attach):
    file:// URIs and owned /file/ URLs resolve through media_files by
    (path, cue_start) — `_slot_identity` undoes HQPlayer's escapes, the
    library-root remap and the proxy's token registry; proxy previews
    resolve through the streaming session's metadata; anything else
    becomes a foreign pass-through item with HQPlayer's own labels."""
    from streaming import service as streaming_service
    proxy = streaming_service.get_proxy()

    identities: dict[str, tuple] = {}
    for t in hqp_tracks:
        uri = t.get("uri", "")
        ident = _slot_identity(uri, proxy)
        if ident is not None:
            identities[uri] = ident
    by_span = queue_mod.items_for_file_spans(list(identities.values()))
    # A file:// slot that is no local file may be one HQPlayer holds in its
    # own library (hqp_library.sync) — keyed by the path it opens.
    held_paths = [_uri_file_path(t.get("uri", "")) for t in hqp_tracks
                  if t.get("uri", "").startswith("file://")
                  and by_span.get(identities.get(t.get("uri", ""))) is None]
    by_held = queue_mod.items_for_hqp_paths(
        [h for h in held_paths if h], endpoint_id
    ) if any(held_paths) else {}

    items: list[QueueItem] = []
    for t in hqp_tracks:
        uri = t.get("uri", "")
        item = None
        if uri in identities:
            item = by_span.get(identities[uri])
            if item is None and identities[uri][1] == 0.0:
                # The cut of all of a file (as_handed): the file's own row
                item = by_span.get((identities[uri][0], None))
        if item is None and uri.startswith("file://"):
            item = by_held.get(_uri_file_path(uri))
        if item is None and uri.startswith("http://") and "/preview/" in uri:
            token = uri.rsplit("/preview/", 1)[-1].split("?", 1)[0]
            try:
                item = queue_mod.item_for_proxy_token(token)
            except Exception:
                item = None
        if item is None:
            item = QueueItem(
                track_id=None, media_file_id=None,
                source={"kind": "uri", "uri": uri},
                title=t.get("song") or "", artist=t.get("artist") or "")
        items.append(item)
    return items
