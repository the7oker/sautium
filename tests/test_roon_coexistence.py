"""Roon and the node on one HQPlayer, and on one renderer: the scenarios of
the matrix that fakes can show, asserted as the design has them.

Roon is HQPlayer's other controller on a control connection of its own
(FakeRoon), as phase 1 recorded it (ROON-COEX §10.2, §10.4): a person's start
in Roon is Stop, PlaylistClear, a PlaylistAdd of a new raw stream from its
Core and Play, with no metadata; Next, a seek and a resume are a whole new
cycle with a new stream; across a format change a natural transition is the
same without the Stop; a pause is Pause, then Stop 5 s later, its zone still
"paused"; a stop is Stop. How Desktop's Status names that entry is kept
both ways (FakeHqp.raw_streams): the URI, as 6.1.1 and 6.2.0 name it, and a
bare answer. On a renderer Roon goes past UPnP (RAAT): the KANN said our URI
paused at its second (B1, FakeRenderer.taken_by_another "paused"); a
renderer another UPnP controller loads names its URI ("playing"), and one
that stops on ours ("stopped") is kept as a guess.

Each scenario prints one OBSERVED line — what the node did — for the record.
A take that moved by no command of the node's is read against the playlist
at that tick: Roon's entry is another controller's from its first tick
whether or not Status names it. A renderer naming a URI the node never
handed it is another controller's: external, the node's load let go,
nothing of it a listen or an end of ours. Another controller that cuts the
node's own listen leaves the spot there: Now Playing names that track,
saying another app took the output, and a Play in the node takes the output
back at it — the queue taken afresh, never the other controller's stream
resumed."""

import asyncio
import collections
import json
import re
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import playback_clocks  # noqa: E402
from test_hqp_backend import (_QUESTIONS, _GatedStream, _album, _attach, _item, _link, _polls,  # noqa: E402,F401
                              _queue_stays_in_memory, _refusing, _routes_on, _stopped_at_spot, _streams_on_hqplayer,
                              _mid_start, _read_on, _wait, fake, listens, output)
from test_dlna_backend import (PHONE_SINK, FakeRenderer, _gena_port, _on_renderer, _playing_at,  # noqa: E402,F401
                               _seconds, heard, manager, nodes, plays_until, proxy, quality, renderers, stored,
                               streamed, track, wait_for)
from test_hqp_horizon import _manager as _lane_manager, _streamed, lane  # noqa: E402,F401

from hqplayer_client import PlaybackState, TrackStatus  # noqa: E402
from playback import hqp_backend as hb  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from playback import hqp_diagnostics as diag  # noqa: E402
from playback import tracker  # noqa: E402
from playback.queue import CanonicalQueue, QueueItem  # noqa: E402
from streaming import service as streaming_service  # noqa: E402
from streaming import transcode  # noqa: E402


PLAYING = int(PlaybackState.PLAYING)



def _mint_all(proxy, pairs):
    """Tokens for (query, chain) pairs, as the fetch lane's queue side mints
    them: nothing fetched until a slot wants it or a consumer waits on it."""
    return [proxy.mint(q, chain) for q, chain in pairs]

def _observed(scenario: str, **what) -> None:
    print("OBSERVED", scenario, json.dumps(what, default=str, sort_keys=True))


# Roon's Stop after its Pause, recorded live (ROON-COEX §10.2 A3: 16:40:40 → 16:40:45)
PAUSE_STOP_S = 5.0


class FakeRoon:
    """Roon driving HQPlayer on a control connection of its own: per track a
    new raw stream from its Core, handed as phase 1 recorded it. Its zone's
    volume is Fixed (the trial sheet): no SetVolume."""

    def __init__(self, port: int, clock=None):
        # What it does by itself after a time goes by the test's clock
        # (playback_clocks.JumpClock.later)
        self.clock = clock or playback_clocks.JumpClock()
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        # Its end of the connection: what HQPlayer received on it is Roon's
        # (FakeHqp.received)
        self.port = self.sock.getsockname()[1]
        self.n = 0
        self.sent: list[str] = []
        self._lock = threading.Lock()
        self._stop_due = None       # its pause's Stop to come: the cancel of it

    def _send(self, *commands: str) -> None:
        with self._lock:
            for c in commands:
                self.sock.sendall(c.encode())
                answer = b""
                while not answer.endswith(b"\n"):
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        raise ConnectionError("HQPlayer closed Roon's control connection")
                    answer += chunk
                self.sent.append(re.match(r"<(\w+)", c).group(1))

    def _cancel_stop(self) -> None:
        if self._stop_due is not None:
            self._stop_due()
            self._stop_due = None

    def play_track(self) -> str:
        self.n += 1
        uri = f"http://127.0.0.1:30000/{self.n:032x}/stream.raw"
        self._send("<Stop/>", "<PlaylistClear/>", f'<PlaylistAdd uri="{uri}" queued="0" clear="0"/>', "<Play/>")
        return uri

    def next_track(self) -> str:
        """Roon's natural transition, once HQPlayer ended the stream it
        played: the same as a start, without the Stop."""
        self.n += 1
        uri = f"http://127.0.0.1:30000/{self.n:032x}/stream.raw"
        self._send("<PlaylistClear/>", f'<PlaylistAdd uri="{uri}" queued="0" clear="0"/>', "<Play/>")
        return uri

    def pause(self, stop_after: float = PAUSE_STOP_S) -> None:
        """Roon's pause: Pause, then Stop `stop_after` seconds later, its zone
        still "paused" (recorded: 5 s)."""
        self._send("<Pause/>")
        self._stop_due = self.clock.later(stop_after, lambda: self._send("<Stop/>"))

    def start_before_its_play(self) -> str:
        """Roon's start up to its Play: Stop, PlaylistClear and the add of
        its stream (its Play follows once its Core has the stream ready)."""
        self.n += 1
        uri = f"http://127.0.0.1:30000/{self.n:032x}/stream.raw"
        self._send("<Stop/>", "<PlaylistClear/>", f'<PlaylistAdd uri="{uri}" queued="0" clear="0"/>')
        return uri

    def play_again(self) -> None:
        """Roon's Play sent again on an entry HQPlayer refused: 4–5 a second
        until its zone is stopped (ROON-COEX §10.1, A8: 200 Plays in 53 s)."""
        self._send("<Play/>")

    def resume(self) -> str:
        """Roon's resume: a whole new cycle with a new stream, from the second
        it paused at (recorded); its pause's Stop goes no more."""
        self._cancel_stop()
        return self.play_track()

    def stop(self) -> None:
        """Roon's stop: Stop (recorded)."""
        self._cancel_stop()
        self._send("<Stop/>")

    def close(self) -> None:
        self._cancel_stop()
        self.sock.close()


@pytest.fixture(params=["uri", "bare"])
def roon(request, fake):
    fake.raw_streams = request.param
    r = FakeRoon(fake.port, fake.world.clock)
    yield r
    r.close()


def _mark(fake, roon: FakeRoon) -> tuple:
    return len(fake.commands), len(roon.sent)


def _statuses(fake, since: int) -> int:
    return sum(1 for c, _ in fake.commands[since:] if c == "Status")


def _says_playing(mgr, slot: int) -> bool:
    """The node's own word that HQPlayer plays `slot`: the status its poller
    publishes once it has read that — after the fake's word, which a wait
    on the fake alone ends at, the spot's status (stopped, external) still
    the last said (B-366)."""
    st = mgr._latest_status
    return st.get("state") == "playing" and st.get("track_index") == slot


def _refused_said(status) -> str | None:
    """The other app's refused track as the status says it: its event's
    reason, the node's sentence for the cause (§6.1 P7, §12.6)."""
    event = (status or {}).get("output_event") or {}
    return event.get("reason") if event.get("kind") == "refused" else None


def _node_commands(fake, since: tuple, roon: FakeRoon) -> list:
    """What the node sent HQPlayer since `since` (_mark), its questions
    aside: every command that is not one of Roon's since then."""
    sent = collections.Counter(c for c, _ in fake.commands[since[0]:] if c not in _QUESTIONS)
    sent.subtract(collections.Counter(roon.sent[since[1]:]))
    return sorted((+sent).elements())


def _from_node(fake, since: int, roon: FakeRoon) -> list:
    """What HQPlayer received from the node since `since` (a length of
    fake.received), its questions aside, in the order it carried them out:
    every (command, attributes) that came on another connection than
    Roon's."""
    return [(c, a) for port, c, a in fake.received[since:] if port != roon.port and c not in _QUESTIONS]


def _node_plays_slot_2(fake, monkeypatch):
    """The node plays slot 2 of a three-track album, its listen running."""
    from playback import manager as manager_mod
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    assert b.select(2)
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                    and mgr._latest_status.get("track_index") == 2
                    and tracker._play_session is not None and tracker._play_session.max_position >= 3)
    return mgr, b


def _roon_takes_over(fake, mgr, roon):
    """Roon starts a track on HQPlayer; returns (the node's position as Roon
    began, the index of Roon's Play in fake.commands, Status reads until the
    node said external — None if it never did within 40)."""
    at = mgr._latest_status.get("position")
    roon.play_track()
    k = max(i for i, (c, _) in enumerate(fake.commands) if c == "Play")
    _read_on(fake, lambda: mgr._latest_status.get("source") == "external" or _statuses(fake, k) >= 40, limit=60)
    external = mgr._latest_status.get("source") == "external"
    return at, k, (_statuses(fake, k) if external else None)


def _rows(writes):
    """The listens written — once the tracker's writer has written every
    listen the ticks so far handed it."""
    assert tracker.written(10)
    return [p for sql, p in writes if "INSERT INTO listening_history" in sql]


def test_a1_roon_starts_while_the_node_plays(fake, roon, listens, monkeypatch):
    """A1. Designed: external from the first Status that reads Roon's entry
    (C1 Z31: an entry not ours read in step is judged at that answer); no
    command of the node's (transport only on a person's intent); the node's
    own listen is held at its own seconds — a takeover is a pause for it
    (F6) — and Roon's playback is never a listen (the own-window rule); the
    queue as it was. Roon cut the node's listen:
    Now Playing keeps naming that track, stopped at the second of the node's
    last own reading — the spot a Play takes HQPlayer back at — saying
    another app took HQPlayer (external)."""
    writes, lastfm = listens
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    items = mgr.queue.snapshot()
    n = _mark(fake, roon)
    try:
        at, k, ticks = _roon_takes_over(fake, mgr, roon)
        mark = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, mark) >= 5)
        rows = _rows(writes)
        st = mgr._latest_status
        _observed("A1", mode=fake.raw_streams, ticks_to_external=ticks, node_commands=_node_commands(fake, n, roon),
                  rows=[(r["tid"], r["dur"], r["comp"]) for r in rows], lastfm=lastfm, at=at,
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "song", "position",
                                                    "resume")},
                  queue_kept=mgr.queue.snapshot() == items)
        assert ticks is not None and ticks <= 1, f"external after {ticks} Status reads"
        assert _node_commands(fake, n, roon) == []
        held = tracker._play_session
        assert rows == [] and held is not None and held.track_id == "track-2" and held.max_position <= at + 1
        assert lastfm == ["update_now_playing"]
        assert mgr.queue.snapshot() == items
        assert (st["state"], st["track_index"], st["track_id"], st["source"]) == (
            "stopped", 2, "track-2", "external")
        assert st["resume"]["index"] == 2 and int(at) <= st["resume"]["position"] <= int(at) + 1
        assert st["position"] == st["resume"]["position"] and st["song"] != "Roon"
    finally:
        b.shutdown()


def test_roon_starting_during_a_queue_edit_under_a_status_that_names_no_uri_is_no_listen_of_ours(
        fake, listens, monkeypatch):
    """Roon starts while a queue mutation is in flight, its Status naming no
    URI: the playlist read waits for the mutation, and meanwhile the layout's
    slot is no verdict — Roon's stream is never a listen of slot 1 nor its
    now-playing. Read once the mutation ends, it is another controller's,
    and the spot stands where it cut the node's own listen."""
    import threading
    writes, lastfm = listens
    fake.raw_streams = "bare"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    editing, hold, let_go = threading.Event(), threading.Event(), []

    def edit():
        with mgr.queue.mutation():
            editing.set()
            let_go.append(hold.wait(30))
    t = threading.Thread(target=edit, daemon=True, name="queue-edit")
    fake.world.parked.add("queue-edit")                 # it holds the mutation through the reads below
    try:
        t.start()
        assert editing.wait(5)
        n_lastfm = len(lastfm)
        at = mgr._latest_status.get("position")
        roon.play_track()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, 10)
        during = dict(mgr._latest_status)
        hold.set()
        t.join()
        assert let_go == [True], "the reads came after the mutation, not during it"
        _wait(lambda: mgr._latest_status.get("source") == "external", 10)
        st = mgr._latest_status
        rows = _rows(writes)
        _observed("A1-mutation", at=at, during=(during.get("state"), during.get("track_index")),
                  rows=[(r["tid"], r["dur"]) for r in rows], lastfm=lastfm[n_lastfm:],
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume")})
        assert during.get("track_index") != 1 and lastfm[n_lastfm:] == []
        held = tracker._play_session
        assert rows == [] and held is not None and held.track_id == "track-2" and held.max_position <= at + 1
        assert st["source"] == "external" and st["resume"]["index"] == 2
        assert int(at) <= st["resume"]["position"] <= int(at) + 1
    finally:
        hold.set()
        b.shutdown()
        roon.close()


def test_a_natural_advance_is_read_against_the_playlist_and_stays_ours(fake, listens, monkeypatch):
    """HQPlayer's own advance through our playlist — gapless, no stopped
    tick between the two entries — moves its take with no command of the
    node's: the playlist is read at that tick and found the queue's — the
    slot after plays as ours, in step, nothing drifted. The canary's own turn
    is out of the way, and the start's attempt closed before the advance."""
    from playback import manager as manager_mod
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)
    monkeypatch.setattr(diag, "OBSERVE_S", 1.5)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(1)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 1 and b._attempt is None
                     and mgr._latest_status.get("state") == "playing", timeout=15)
        n = len(fake.commands)
        fake.end_now()
        assert _wait(lambda: mgr._latest_status.get("track_index") == 2
                     and mgr._latest_status.get("state") == "playing", timeout=20)
        _observed("advance", reads=sum(1 for c, _ in fake.commands[n:] if c == "PlaylistGet"),
                  mirror=b._mirror)
        assert any(c == "PlaylistGet" for c, _ in fake.commands[n:]), "the moved take was not read"
        assert b._mirror == "step" and mgr._latest_status.get("source") != "external"
    finally:
        b.shutdown()


MIRROR = [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]


def _takes_back(fake, mgr, b, roon, scenario, **context):
    """A person presses Play in the node while Roon holds HQPlayer. Designed
    (A2): the node takes HQPlayer back — the queue taken afresh, as from a
    stop, none of Roon's entries left, never HQPlayer's own Play of Roon's
    stream — at the spot where Roon's takeover cut the node's own listen:
    slot 2, its start sought to that second."""
    n = _mark(fake, roon)
    spot = mgr._latest_status.get("resume")
    assert b.play()
    # ...its Seek gone too: SelectTrack starts a stopped HQPlayer, the Seek follows
    _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING and _says_playing(mgr, 2)
          and any(c == "Seek" for c, _ in fake.commands[n[0]:]), timeout=15)
    st = mgr._latest_status
    seeks = [int(float(a["position"])) for c, a in fake.commands[n[0]:] if c == "Seek"]
    _observed(scenario, mode=fake.raw_streams, node_commands=_node_commands(fake, n, roon),
              playlist=["roon" if u.endswith("/stream.raw") else u.rsplit("/", 1)[-1] for u in fake.playlist],
              hqplayer_state=fake.state, hqplayer_entry=fake.track, spot=spot, seeks=seeks,
              status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "position")}, **context)
    assert fake.playlist == MIRROR, "Roon's entry is still HQPlayer's playlist"
    assert fake.state == PLAYING and st.get("source") != "external"
    assert (fake.track, st["track_index"]) == (2, 2)
    assert spot is not None and spot["index"] == 2 and seeks == [spot["position"]]


def test_a2_a_play_in_the_node_while_roon_plays_takes_hqplayer_back(fake, roon, listens, monkeypatch):
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        at, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        _takes_back(fake, mgr, b, roon, "A2", roon_state="playing", interrupted_at=(2, at))
    finally:
        b.shutdown()


def test_a3_roon_paused_then_a_play_in_the_node(fake, roon, listens, monkeypatch):
    """A3. Roon pauses its track — Pause, then Stop 5 s later, as recorded:
    the node stays silent, Now Playing at the spot Roon's takeover left,
    external while HQPlayer pauses Roon's entry, and once Roon's Stop came no
    `source` (a stopped HQPlayer names no entry); a Play in the node takes
    HQPlayer back there as in A2 — never resumes Roon's stream."""
    writes, lastfm = listens
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        at, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        roon.pause()
        mark = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.PAUSED) and _statuses(fake, mark) >= 3, limit=10)
        paused = dict(mgr._latest_status)
        _wait(lambda: fake.state == int(PlaybackState.STOPPED), timeout=10)
        mark = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, mark) >= 3, limit=10)
        st = mgr._latest_status
        _observed("A3-paused", mode=fake.raw_streams, rows=len(_rows(writes)), lastfm=lastfm,
                  paused={k_: paused.get(k_) for k_ in ("state", "track_index", "source", "resume")},
                  stopped={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume")})
        assert (paused["state"], paused["track_index"], paused["source"], paused["resume"]["index"]) == (
            "stopped", 2, "external", 2)
        assert (st["state"], st["track_index"], st.get("source"), st["resume"]["index"]) == ("stopped", 2, None, 2)
        assert _rows(writes) == [] and tracker._play_session is not None
        _takes_back(fake, mgr, b, roon, "A3", roon_state="paused, then stopped", interrupted_at=(2, at))
    finally:
        b.shutdown()


def test_a4_roon_stopped_then_a_play_in_the_node(fake, roon, listens, monkeypatch):
    """A4. Roon stops: HQPlayer stopped on Roon's entry, no listen of anyone's
    opens, Now Playing at the spot Roon's takeover left — HQPlayer is no
    other controller's playing now; a Play in the node takes HQPlayer back
    there."""
    writes, lastfm = listens
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        at, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        roon.stop()
        mark = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.STOPPED) and _statuses(fake, mark) >= 3, limit=10)
        st = mgr._latest_status
        _observed("A4-stopped", mode=fake.raw_streams, rows=len(_rows(writes)), lastfm=lastfm,
                  session=tracker._play_session is not None,
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume")})
        # A takeover is a pause for the listen (F6): held through Roon's stop, nothing written
        assert st["state"] == "stopped" and tracker._play_session is not None and _rows(writes) == []
        assert (st["track_index"], st.get("source"), st["resume"]["index"]) == (2, None, 2)
        _takes_back(fake, mgr, b, roon, "A4", roon_state="stopped", interrupted_at=(2, at))
    finally:
        b.shutdown()


def test_the_spot_roons_takeover_left_holds_until_a_play_in_the_node(fake, roon, listens, monkeypatch):
    """Roon's takeover cut the node's listen of slot 2: the spot holds while
    Roon plays on — its stream ended, its next track started (no Stop),
    paused, resumed (a new cycle with a new stream, before its pause's Stop)
    — Now Playing naming slot 2 at that second the whole time, the node
    sending nothing; then a Play in the node takes HQPlayer back there."""
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        at, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        spot = mgr._latest_status.get("resume")
        n = _mark(fake, roon)
        seen = []

        def held(steps: int = 3) -> None:
            mark = len(fake.commands)
            _read_on(fake, lambda: _statuses(fake, mark) >= steps, limit=10)
            st = mgr._latest_status
            seen.append((st.get("state"), st.get("track_index"), st.get("source"), st.get("resume")))
        fake.end_now()                  # Roon's stream ends: HQPlayer stops on no entry
        held()
        roon.next_track()
        held()
        roon.pause()
        held()
        roon.resume()
        held()
        _observed("A-spot", mode=fake.raw_streams, spot=spot, seen=seen, node_commands=_node_commands(fake, n, roon))
        assert spot is not None and spot["index"] == 2
        assert [s[1:] for s in seen] == [(2, None, spot), (2, "external", spot), (2, "external", spot),
                                         (2, "external", spot)]
        assert all(s[0] == "stopped" for s in seen) and _node_commands(fake, n, roon) == []
        _takes_back(fake, mgr, b, roon, "A-spot", interrupted_at=(2, at))
    finally:
        b.shutdown()


def test_roon_taking_an_idle_hqplayer_cuts_no_listen_and_leaves_no_spot(fake, roon, listens, monkeypatch):
    """The node stopped first — its own Stop ended its listen — and Roon took
    an idle HQPlayer: no listen was cut, no spot is set, Now Playing says
    external; a Play in the node takes HQPlayer back as from a stop with no
    spot: the queue afresh from its head, from 0."""
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        assert b.stop()
        assert _wait(lambda: fake.state == int(PlaybackState.STOPPED)
                     and mgr._latest_status.get("state") == "stopped")
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        st = mgr._latest_status
        _observed("A-idle", mode=fake.raw_streams, ticks_to_external=ticks,
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume")})
        assert ticks is not None and (st["track_index"], st["source"], st.get("resume")) == (0, "external", None)
        n = _mark(fake, roon)
        assert b.play()
        _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING
              and (mgr._latest_status.get("track_index") or 0) >= 1, timeout=15)
        assert fake.playlist == MIRROR and fake.track == 1
        assert not any(c == "Seek" for c, _ in fake.commands[n[0]:])
    finally:
        b.shutdown()



def test_a_play_before_the_canary_judged_roons_entry_still_takes_the_queue_afresh(fake, listens, monkeypatch):
    """Roon's entry is read as another controller's (its Status names its
    URI) while the canary's verdict on the playlist could not stand yet — a
    read HQPlayer did not answer, a mutation in flight — so the mirror is
    still said to be in step. A Play then is a play press all the same: the
    queue taken afresh, never a start selected into Roon's playlist."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        monkeypatch.setattr(b, "_judge_mirror", lambda *a, **k: False)
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None and b._mirror == "step"
        _takes_back(fake, mgr, b, roon, "A-unjudged", roon_state="playing")
    finally:
        b.shutdown()
        roon.close()


def _roon_holds_the_spot(fake, monkeypatch, *, mode="uri"):
    """The node plays slot 2; Roon takes HQPlayer over it: the spot there.
    Returns (manager, backend, roon, the spot)."""
    fake.raw_streams = mode
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    _, _, ticks = _roon_takes_over(fake, mgr, roon)
    assert ticks is not None, "the node never said external"
    spot = mgr._latest_status.get("resume")
    assert spot is not None and spot["index"] == 2
    return mgr, b, roon, spot


def _roon_holds_an_idle_hqplayer(fake, monkeypatch):
    """The node's own Stop, then Roon takes the idle HQPlayer: external, no
    spot. Returns (manager, backend, roon)."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    assert b.stop()
    assert _wait(lambda: fake.state == int(PlaybackState.STOPPED) and mgr._latest_status.get("state") == "stopped")
    _, _, ticks = _roon_takes_over(fake, mgr, roon)
    assert ticks is not None and mgr._latest_status.get("resume") is None
    return mgr, b, roon


def test_while_roon_holds_hqplayer_the_radio_refills_nothing_and_an_append_is_the_queues_alone(
        fake, listens, monkeypatch):
    """Radio on, Roon's takeover leaving the spot near the queue's end: the
    radio does not refill from it (nothing of the queue plays), and an
    append — a filler's, a person's — is the queue's alone: nothing goes
    into Roon's playlist, so when Roon's stream ends HQPlayer plays nothing
    of ours by itself, and no listen of ours opens."""
    from routers import player as player_router
    writes, lastfm = listens
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    fired = []
    try:
        monkeypatch.setattr(player_router, "manager", mgr)
        monkeypatch.setattr(player_router, "_radio_filling", None)
        monkeypatch.setattr(player_router, "_radio_gen", mgr.queue.generation)
        monkeypatch.setattr(player_router, "_radio_fill", lambda seed, gen: fired.append(seed))
        mgr.subscribe_status(player_router._radio_refill_observer)
        mgr.radio_mode = True
        mark = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, mark) >= 3)
        refilled = list(fired)
        n = _mark(fake, roon)
        n_lastfm = len(lastfm)
        assert mgr.append([_item("E:/Music/B/09.flac", 9)], generation=mgr.queue.generation) == 1
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        sent, held = _node_commands(fake, n, roon), list(fake.playlist)
        fake.end_now()                      # Roon's stream ends: HQPlayer moves on by itself, if it can
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        _observed("A-radio", refilled=refilled, node_commands=sent, playlist=[u[-20:] for u in held],
                  hqplayer=(fake.state, fake.track), lastfm=lastfm[n_lastfm:])
        assert refilled == [] and sent == []
        assert len(held) == 1 and held[0].endswith("/stream.raw")
        assert fake.state == int(PlaybackState.STOPPED) and lastfm[n_lastfm:] == []
        assert mgr.queue.item_at(4).track_id == "track-9"
    finally:
        b.shutdown()
        roon.close()


def test_a_seek_while_roon_holds_hqplayer_moves_the_spot_and_sends_nothing(fake, listens, monkeypatch):
    """Now Playing names the node's track at the spot Roon's takeover left —
    a bar the person can scrub: a Seek moves the spot, nothing goes to
    HQPlayer (Roon's stream is not ours to move), and Play takes HQPlayer
    back at the new second. With no spot — Roon took an idle HQPlayer —
    there is nothing of ours to seek in: refused in words, nothing sent."""
    fake.takes_seek = True
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        assert b.seek(120)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert _node_commands(fake, n, roon) == []
        assert mgr._latest_status.get("resume") == {"index": 2, "position": 120}
        m = len(fake.commands)
        assert b.play()
        _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING
              and any(c == "Seek" for c, _ in fake.commands[m:]), timeout=15)     # SelectTrack plays; its Seek follows
        assert [int(float(a["position"])) for c, a in fake.commands[m:] if c == "Seek"] == [120]
    finally:
        b.shutdown()
        roon.close()


def test_a_seek_while_roon_holds_an_idle_hqplayer_is_refused(fake, listens, monkeypatch):
    mgr, b, roon = _roon_holds_an_idle_hqplayer(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        assert not b.seek(120)
        assert "another app is playing through" in b.refusal() and _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("press, slot", [("next", 3), ("previous", 1)])
def test_l11_next_and_previous_at_the_spot_roons_takeover_left_take_hqplayer_back_at_their_slot(
        fake, listens, monkeypatch, press, slot):
    """L11 (ROON-COEX-DESIGN, the addendum of 2026-11-01 evening: one rule) —
    a press that starts playback takes the output back at its slot: Next and
    Previous at the spot Roon's takeover left start the slot beside it, from
    its start, the queue taken afresh — never HQPlayer's own Next in Roon's
    playlist."""
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        assert getattr(b, press)()
        _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING and not _mid_start(fake)
              and fake.track == slot and _says_playing(mgr, slot), timeout=15)
        st = mgr._latest_status
        _observed("L11-" + press, node_commands=_node_commands(fake, n, roon), hqplayer=(fake.state, fake.track),
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source")})
        assert fake.playlist == MIRROR and fake.track == slot
        assert not any(c in ("Next", "Previous") for c, _ in fake.commands[n[0]:])
        assert not any(c == "Seek" for c, _ in fake.commands[n[0]:])
        assert st.get("source") != "external"
    finally:
        b.shutdown()
        roon.close()


def test_next_or_previous_while_roon_holds_an_idle_hqplayer_is_refused(fake, listens, monkeypatch):
    mgr, b, roon = _roon_holds_an_idle_hqplayer(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        assert not b.next() and not b.previous()
        assert "another app is playing through" in b.refusal() and _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("press", ["stop", "pause"])
def test_a_tap_or_a_stop_while_roon_holds_hqplayer(fake, listens, monkeypatch, press):
    """L11: a Stop or a Pause while Roon holds HQPlayer sends the other app
    nothing — Roon's stream plays on — and the spot its takeover left stays;
    a tap then takes HQPlayer back at the tapped track, from its start: the
    queue afresh."""
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        assert getattr(b, press)()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        assert fake.state == PLAYING and fake.playlist[0].endswith("/stream.raw"), "Roon's stream plays on"
        assert _node_commands(fake, n, roon) == [] and mgr._latest_status.get("resume") == spot
        m = len(fake.commands)
        assert b.select(3, "track-3")
        _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING and fake.track == 3
              and _says_playing(mgr, 3), timeout=15)
        assert fake.track == 3 and not any(c == "Seek" for c, _ in fake.commands[m:])
        assert mgr._latest_status.get("source") != "external"
    finally:
        b.shutdown()
        roon.close()


def test_roon_taking_over_the_nodes_own_pause_leaves_the_spot_at_its_second(fake, listens, monkeypatch):
    """The node paused at its slot, then Roon took HQPlayer: a listen paused
    is a listen cut — the spot at that slot and the paused second."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        assert b.pause()
        assert _wait(lambda: mgr._latest_status.get("state") == "paused")
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        at = mgr._latest_status.get("position")
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        st = mgr._latest_status
        assert ticks is not None and (st["state"], st["source"]) == ("stopped", "external")
        assert st["resume"] == {"index": 2, "position": int(at)}
    finally:
        b.shutdown()
        roon.close()


def test_roon_taking_over_the_last_slot_is_no_end_of_the_queue(fake, listens, monkeypatch):
    """The node plays the queue's last slot and Roon takes HQPlayer: the
    status at the spot says stopped there, external — no end of the queue,
    the session is not archived (a play that takes HQPlayer back goes on in
    it)."""
    from playback import manager as manager_mod
    from playback import sessions
    closed = []
    monkeypatch.setattr(sessions, "close_active_session", lambda queue: closed.append(len(queue)))
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(3)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 3
                     and (mgr._latest_status.get("position") or 0) >= 3)
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        st = mgr._latest_status
        assert ticks is not None and (st["state"], st["track_index"], st["source"]) == ("stopped", 3, "external")
        assert closed == []
    finally:
        b.shutdown()
        roon.close()


def test_a_tap_waiting_for_its_stream_ends_when_roon_takes_hqplayer(fake, monkeypatch):
    """A tap on a streamed slot whose bytes are away waits (loading); Roon
    then starts a track: its word is the newer one — the wait ends, the spot
    at the tapped track and its second, external — and the bytes' landing
    sends HQPlayer nothing: Roon plays on."""
    fake.raw_streams = "uri"
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    roon = FakeRoon(fake.port, fake.world.clock)
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        roon.play_track()
        assert _wait(lambda: mgr._latest_status.get("source") == "external", 10)
        st = dict(mgr._latest_status)
        n = _mark(fake, roon)
        prov.go.set()
        assert _wait(lambda: proxy_audio(toks[3]))
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        _observed("A-park", status=(st.get("state"), st.get("track_index"), st.get("source"), st.get("resume")),
                  node_commands=_node_commands(fake, n, roon))
        assert (st["state"], st["track_index"], st["resume"]) == ("stopped", 3, {"index": 3, "position": 0})
        assert _node_commands(fake, n, roon) == [] and fake.playlist[-1].endswith("/stream.raw")
        assert st["output_event"]["kind"] == "took"         # the start that waited was taken: an event (§12.6)
    finally:
        prov.go.set()
        b.shutdown()
        roon.close()


def test_b82_an_append_after_a_waiting_start_was_taken_over_stays_out_of_roons_playlist(fake, monkeypatch):
    """BACKLOG B-82 (ROON-COEX-4 §12.6, open item 5): a tap that waited for
    its stream on an HQPlayer at rest (the node's own Stop before it: no
    listen for a verdict to cut), taken over by Roon, leaves the takeover's
    marker as a cut listen's verdict does — so once Roon stops and HQPlayer
    rests on Roon's playlist, the spot standing, an append is the queue's
    alone: nothing goes into the other controller's playlist (what the
    toast's sheet promises: "Sautium sends ‹output› nothing while that app
    plays")."""
    fake.raw_streams = "uri"
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    roon = FakeRoon(fake.port, fake.world.clock)
    try:
        assert b.stop()
        assert _wait(lambda: fake.state == int(PlaybackState.STOPPED) and mgr._latest_status.get("state") == "stopped")
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        uri = roon.play_track()
        assert _wait(lambda: mgr._latest_status.get("source") == "external", 10)
        roon.stop()
        k = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.STOPPED) and _statuses(fake, k) >= 3)
        st = mgr._latest_status
        assert (st.get("source"), st.get("resume")) == (None, {"index": 3, "position": 0}), st
        n = _mark(fake, roon)
        assert mgr.append([_item("E:/Music/B/09.flac", 9)]) == 1
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        sent = _node_commands(fake, n, roon)
        _observed("B-82", node_commands=sent, playlist=[u[-22:] for u in fake.playlist], mirror=b._mirror)
        assert sent == [] and fake.playlist == [uri], (sent, fake.playlist)
        assert mgr.queue.item_at(5).track_id == "track-9"
    finally:
        prov.go.set()
        b.shutdown()
        roon.close()


def proxy_audio(token) -> bool:
    from streaming import service as streaming_service
    e = streaming_service.get_proxy()._peek(token)
    return e is not None and e.audio is not None


def test_a_queue_put_together_without_playing_while_roon_holds_hqplayer_sends_it_nothing(
        fake, listens, monkeypatch):
    """A new queue put together without playing it — a curation act, the
    assistant's playlist — while Roon holds HQPlayer: nothing is sent, Roon
    plays on; a Play then takes HQPlayer back with the new queue."""
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        mgr.replace_queue([_item("E:/Music/C/01.flac", 21), _item("E:/Music/C/02.flac", 22)], play=False)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert _node_commands(fake, n, roon) == [] and fake.state == PLAYING
        assert fake.playlist[0].endswith("/stream.raw") and mgr._latest_status.get("resume") is None
        assert b.play()
        _wait(lambda: fake.playlist == ["file:///E:/Music/C/01.flac", "file:///E:/Music/C/02.flac"]
              and fake.state == PLAYING, timeout=15)
        assert fake.playlist == ["file:///E:/Music/C/01.flac", "file:///E:/Music/C/02.flac"] and fake.track == 1
    finally:
        b.shutdown()
        roon.close()



def _drop_bytes(toks, slot):
    """The RAM budget drops slot `slot`'s stream bytes as well (slot 2's
    kept)."""
    from streaming import service as streaming_service
    p = streaming_service.get_proxy()
    p.enforce_budget({toks[2]}, [toks[slot]], 0)
    assert p._peek(toks[slot]).audio is None


def _roon_holds_streams(fake, monkeypatch):
    """HQPlayer plays slot 1 of [a file, three streams], the bytes of slots 3
    and 4 away; Roon takes HQPlayer. Returns (manager, backend, provider,
    tokens by slot, roon)."""
    fake.raw_streams = "uri"
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=3)
    _drop_bytes(toks, 4)
    roon = FakeRoon(fake.port, fake.world.clock)
    _, _, ticks = _roon_takes_over(fake, mgr, roon)
    assert ticks is not None, "the node never said external"
    return mgr, b, prov, toks, roon


@pytest.mark.parametrize("how", ["one", "next", "tap"])
def test_a_take_back_that_waits_for_its_stream_under_roon_goes_and_so_does_the_word_after_it(fake, listens,
                                                                                              monkeypatch, how):
    """Roon holds HQPlayer; the person taps a streamed slot whose bytes are
    away: the take-back waits ("loading"), asked while another controller
    held HQPlayer — the newer word, which Roon's ticks never end — and so
    is the person's next word while it waits (Next, or a tap on another such
    slot), however the status reads meanwhile: when its bytes land it takes
    HQPlayer back at its slot."""
    mgr, b, prov, toks, roon = _roon_holds_streams(fake, monkeypatch)
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        target = 3
        if how != "one":
            assert (b.next() if how == "next" else b.select(4, "stream-4"))
            target = 4
            k = len(fake.commands)
            _read_on(fake, lambda: _statuses(fake, k) >= 3)
        waiting = b._parked
        st = dict(mgr._latest_status)
        prov.go.set()
        _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and fake.track == target
              and not any(u.endswith("/stream.raw") for u in fake.playlist), timeout=15)
        _observed("A-take-back-waits", how=how, waiting=getattr(waiting, "under_another", None),
                  status=(st.get("state"), st.get("track_index")), hqplayer=(fake.state, fake.track))
        assert waiting is not None and waiting.under_another and (st["state"], st["track_index"]) == ("loading",
                                                                                                        target)
        assert fake.track == target and not any(u.endswith("/stream.raw") for u in fake.playlist)
    finally:
        prov.go.set()
        b.shutdown()
        roon.close()


def test_while_a_take_back_waits_under_roon_nothing_goes_into_roons_playlist_but_the_take_back(fake, listens,
                                                                                                monkeypatch):
    """While the person's take-back waits for its stream under Roon — the
    status "loading" — an append and a new queue put together without play
    are still the queue's alone: nothing goes into Roon's playlist, and Roon
    plays on until the take-back itself."""
    mgr, b, prov, toks, roon = _roon_holds_streams(fake, monkeypatch)
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        n = _mark(fake, roon)
        assert mgr.append([_item("E:/Music/B/09.flac", 9)], generation=mgr.queue.generation) == 1
        mgr.replace_queue([_item("E:/Music/C/01.flac", 21), _item("E:/Music/C/02.flac", 22)], play=False)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert _node_commands(fake, n, roon) == [] and fake.state == PLAYING
        assert fake.playlist[-1].endswith("/stream.raw") and len(fake.playlist) == 1
    finally:
        prov.go.set()
        b.shutdown()
        roon.close()


def test_the_radios_clear_while_roon_holds_hqplayer_is_the_queues_alone(fake, listens, monkeypatch):
    """Radio started from the spot Roon's takeover left: the clear around the
    seed is the queue's alone — Roon's playlist is not ours to clear."""
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        mgr.clear_for_radio(lambda: None, station=lambda: None)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert _node_commands(fake, n, roon) == [] and fake.state == PLAYING
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-2"]
    finally:
        b.shutdown()
        roon.close()


def test_a_radio_right_behind_the_tap_that_takes_hqplayer_back_keeps_its_track(fake, listens, monkeypatch):
    """The person taps track 3 while Roon holds HQPlayer, then starts the
    radio before that press began: the tapped track is the seed, and the
    press hands HQPlayer the radio's queue."""
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    begin, once = threading.Event(), b._press_once

    def held(press):
        begin.wait(20)
        once(press)
    monkeypatch.setattr(b, "_press_once", held)
    try:
        assert b.select(3, "track-3")
        mgr.clear_for_radio(lambda: None, station=lambda: None)
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-3"]
        begin.set()
        assert _wait(lambda: fake.state == PLAYING and fake.playlist == [MIRROR[2]], timeout=15), fake.playlist
    finally:
        begin.set()
        b.shutdown()
        roon.close()


def test_a_seek_at_the_spot_moves_it_once_roon_stopped_as_at_any_stopped_spot(fake, listens, monkeypatch):
    """Roon's takeover left the spot, then Roon stopped: HQPlayer rests on
    Roon's entry, the spot stands — and a Seek moves it as at any stopped
    spot, nothing sent; Play takes HQPlayer back at the new second."""
    fake.takes_seek = True
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        roon.stop()
        k = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.STOPPED) and _statuses(fake, k) >= 3)
        assert mgr._latest_status.get("source") is None and mgr._latest_status.get("resume") == spot
        n = _mark(fake, roon)
        assert b.seek(150)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert _node_commands(fake, n, roon) == [] and mgr._latest_status.get("resume") == {"index": 2,
                                                                                               "position": 150}
        m = len(fake.commands)
        assert b.play()
        _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING
              and any(c == "Seek" for c, _ in fake.commands[m:]), timeout=15)     # SelectTrack plays; its Seek follows
        assert [int(float(a["position"])) for c, a in fake.commands[m:] if c == "Seek"] == [150]
    finally:
        b.shutdown()
        roon.close()


def test_roon_starting_while_hqplayer_answers_no_playlist_read_is_no_listen_of_ours(fake, listens, monkeypatch):
    """Roon starts under a Status that names no URI while HQPlayer answers
    no PlaylistGet for a while: the moved take stays unread, and the entry
    nothing names gets no verdict meanwhile — never the layout's slot 1, a
    listen or a now-playing of it. Read at last, it is Roon's."""
    writes, lastfm = listens
    fake.raw_streams = "bare"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        fake.replies["PlaylistGet"] = '<PlaylistGet result="Error">busy</PlaylistGet>'
        n_lastfm = len(lastfm)
        roon.play_track()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4)
        during = dict(mgr._latest_status)
        del fake.replies["PlaylistGet"]
        _wait(lambda: mgr._latest_status.get("source") == "external", 10)
        rows = _rows(writes)
        assert during.get("track_index") != 1 and lastfm[n_lastfm:] == []
        assert rows == [] and tracker._play_session is not None and tracker._play_session.track_id == "track-2"
        assert mgr._latest_status.get("source") == "external"
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("opening", [0, 2])
def test_an_album_that_takes_hqplayer_back_from_roon_reaches_it_whole(fake, listens, monkeypatch, opening):
    """Roon holds HQPlayer and the person plays an album that rolls in — its
    first track a new queue that plays, the rest appended right after (a
    filler's way): the new queue's hand-over takes HQPlayer back, and the
    appends after it go to HQPlayer though no tick has read it since — the
    hold read before the node's own clear is over. The album plays on past
    its first track. `opening`: Status reads after the start that name no
    slot yet."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        real = fake._dispatch

        def dispatch(cmd, attrs):
            out = real(cmd, attrs)
            if cmd in ("SelectTrack", "Play") and opening:
                with fake._lock:
                    fake.opening = opening
            return out
        monkeypatch.setattr(fake, "_dispatch", dispatch)
        with fake._lock:
            fake.length = 8
        added, gen = mgr.replace_queue([_item("E:/Music/C/01.flac", 31)], play=True)
        assert added == 1
        assert mgr.append([_item("E:/Music/C/02.flac", 32), _item("E:/Music/C/03.flac", 33)],
                          generation=gen) == 2
        album = [f"file:///E:/Music/C/0{i}.flac" for i in (1, 2, 3)]
        assert fake.playlist == album, fake.playlist
        assert _wait(lambda: fake.state == PLAYING and fake.track == 2, 30), (fake.state, fake.track)
    finally:
        b.shutdown()
        roon.close()


def test_a_seek_while_a_start_from_the_spot_builds_is_not_swallowed(fake, listens, monkeypatch):
    """Stopped at a spot, Play starts it — HQPlayer silent while it builds,
    the last tick still "stopped". A Seek made during that build is no Seek
    at a stopped spot: the start reads the spot already. It goes to HQPlayer
    as a Seek of the start (said if HQPlayer refuses it), never moves a spot
    no start reads any more."""
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    mgr = _album(3)
    b = _attach(mgr)
    try:
        _stopped_at_spot(fake, mgr, monkeypatch)
        assert b._spot is not None and (b._spot[0].track_id, b._spot[1]) == ("track-2", 150)
        fake.takes_seek = True
        fake.build("SelectTrack", 3.0)
        n = len(fake.commands)
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("play", b.play()), daemon=True)
        t.start()
        assert _wait(lambda: _link().build.state is not None, 5)
        try:
            res["seek"] = b.seek(30)
        except Exception as e:
            res["seek"] = type(e).__name__
        moved = (b._spot[0].track_id, b._spot[1]) if b._spot is not None else None
        t.join(15)
        assert _wait(lambda: fake.state == PLAYING and fake.track == 2, 10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        seeks = [int(float(a.get("position", 0))) for c, a in fake.commands[n:] if c == "Seek"]
        _observed("A-seek-while-starting", res=res, moved=moved, seeks=seeks)
        assert moved != ("track-2", 30)
        assert res["seek"] is not True or 30 in seeks
    finally:
        b.shutdown()

def _st(state, track, position, *, uri, serial, length=300.0, at=None):
    """A Status as the client parses one; `at`: when its answer came by the
    wall clock (TrackStatus.at) — what HQPlayer 5's end with no take is
    measured on."""
    return TrackStatus(state=state, track_index=track, track_id="", position=position, length=length,
                       volume=-3.0, uri=uri, track_serial=serial, at=at)


@pytest.mark.parametrize("case, spot", [
    ("cut", (2, 30)),                  # the take moved once, no Stop of ours: Roon's start cut the listen
    ("moved_on_first", None),          # two takes past: HQPlayer moved on by itself before
    ("same_take", None),               # a verdict that turned on the same take: no one's start
    ("last_seconds", (3, 0)),          # read in its last seconds: it played out — the slot after it, at 0
    ("last_seconds_two_takes_on", (3, 0)),     # HQPlayer's own Next first, then the other controller's start
    ("last_seconds_same_take", None),  # a verdict that turned on the same take: no start of anyone's
    ("last_seconds_stopped_by_us", None),      # a Stop of ours in those seconds ended the listen: an idle HQPlayer
    ("last_seconds_onto_our_own_stale_entry", None),   # an entry the node handed, queued no more: HQPlayer's own advance
    ("hqp5_last_seconds", None),       # HQPlayer 5 names no take to tell a takeover from a start on an idle HQPlayer
    ("stopped_by_us", None),           # a Stop of ours after the reading ended the listen
    ("named_by_nothing", None),        # the slot from the layout alone: never a listen to cut
    ("hqp5_next_tick", (2, 30)),       # HQPlayer 5, no take: the tick before was the listen's
    ("hqp5_a_tick_between", None),     # HQPlayer 5, a tick between: no telling whose start
])
def test_the_takeover_rule_case_by_case(fake, case, spot):
    """_note_listen, tick by tick: the listen of slot 2 at 30 s read at t=1,
    then a tick that reads an entry not ours playing — the spot set or not
    as the rule has it."""
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)])
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    own_uri = "" if case == "named_by_nothing" else "file:///E:/Music/A/02.flac"
    serial = None if case.startswith("hqp5") else 5
    position = 297.0 if "last_seconds" in case else 30.0
    b._note_listen(_st(PlaybackState.PLAYING, 2, position, uri=own_uri, serial=serial, at=1.0),
                   (2, q.item_at(2), False), position, 1.0, 0.0, moving=True)
    if case.endswith("stopped_by_us"):
        b._stopped_at = 1.5
    later = {"moved_on_first": 7, "same_take": 5, "last_seconds_two_takes_on": 7,
             "last_seconds_same_take": 5}.get(case, 6) if serial is not None else None
    prev_at = 1.7 if case == "hqp5_a_tick_between" else 1.0
    other = "http://127.0.0.1:30000/1/stream.raw"
    if case == "last_seconds_onto_our_own_stale_entry":
        other = "file:///E:/Music/X/removed.flac"
        b._given = {other}
    b._note_listen(_st(PlaybackState.PLAYING, 1, 2.0, uri=other, serial=later, at=2.0),
                   (0, None, True), 2.0, 2.0, prev_at)
    held = b._spot_at()
    assert held == spot
    # only a listen the takeover cut is held for the tracker: one that played out closes whole
    assert (b._cut is not None) is (spot is not None and spot[1] > 0)

@pytest.mark.parametrize("case, spot", [
    ("edited_after_the_take_moved", (2, 30)),    # Roon's Play refused again and again: the take moved, nothing plays
    ("edited_before_the_take_moved", None),      # its Clear and Add read before its Play: no start yet — held, waiting
    ("edited_after_our_stop", None),             # a Stop of ours after the reading ended the listen
    ("edited_in_the_last_seconds", (3, 0)),      # read in its last seconds, ours gone from that playlist: the slot after
    ("edited_hqp5_no_take", (2, 30)),            # HQPlayer 5 names no take: the edit is the verdict
])
def test_f7_an_edit_under_the_listen_judges_it_whatever_hqplayer_plays_of_it(fake, case, spot):
    """F7 (ROON-COEX §10.2, A8): another controller took HQPlayer from the
    node's listen and HQPlayer refused its start — stopped on its entry, the
    take moving at every Play it sent again. The tick whose playlist the
    canary read as not the node's (`edited`) judges the listen as the first
    tick of the other controller's entry does: the spot at the listen's slot
    and second; and while nothing of ours plays the tracker holds that
    listen (_listen_held)."""
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)])
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    serial = None if case == "edited_hqp5_no_take" else 5
    position = 297.0 if case == "edited_in_the_last_seconds" else 30.0
    b._note_listen(_st(PlaybackState.PLAYING, 2, position, uri="file:///E:/Music/A/02.flac", serial=serial,
                       at=1.0), (2, q.item_at(2), False), position, 1.0, 0.0, moving=True)
    if case == "edited_after_our_stop":
        b._stopped_at = 1.5
    later = None if serial is None else (5 if case == "edited_before_the_take_moved" else 47)
    stopped = _st(PlaybackState.STOPPED, 1, 0.0, uri="http://127.0.0.1:30000/1/stream.raw", serial=later, at=2.0)
    b._note_listen(stopped, (0, None, False), 0.0, 2.0, 1.0, edited=True,
                   playlist=["http://127.0.0.1:30000/1/stream.raw"])
    assert b._spot_at() == spot
    held = b._listen_held(stopped, b._playing(stopped) or (0, None, False))
    assert held is (case in ("edited_after_the_take_moved", "edited_hqp5_no_take", "edited_before_the_take_moved"))
    # HQPlayer playing an entry of ours again ends the hold
    b._note_listen(_st(PlaybackState.PLAYING, 3, 1.0, uri="file:///E:/Music/A/03.flac", serial=48),
                   (3, q.item_at(3), False), 1.0, 3.0, 2.0)
    playing = _st(PlaybackState.PLAYING, 3, 2.0, uri="file:///E:/Music/A/03.flac", serial=48)
    assert not b._listen_held(playing, (3, q.item_at(3), False))


def test_f7_an_edit_is_an_entry_the_node_never_gave_and_on_hqplayer5_newer_than_the_listen(fake):
    """F7's edit (`_edited`) is another controller's entry in HQPlayer's
    playlist — never the node's own tail (an entry it handed, then removed
    from the queue, playing out before the queue's slots). Where HQPlayer
    names no take (HQPlayer 5), an edit judges only a listen read while the
    playlist was the queue's mirror: an entry already there then is no
    newer word than the listen."""
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)])
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    stopped = _st(PlaybackState.STOPPED, 2, 0.0, uri="file:///E:/Music/A/02.flac", serial=None, at=2.0)
    b._given = {"file:///E:/Music/X/removed.flac"}
    b._mirror = "tail"
    tail = [{"uri": "file:///E:/Music/X/removed.flac"}, {"uri": "file:///E:/Music/A/02.flac"},
            {"uri": "file:///E:/Music/A/03.flac"}]
    assert b._judge_mirror(tail, stopped, expect=b._mirror_moves) and not b._edited
    roons = [{"uri": "http://127.0.0.1:30000/1/stream.raw"}]
    assert b._judge_mirror(roons, stopped, expect=b._mirror_moves) and b._edited
    b._note_listen(_st(PlaybackState.PLAYING, 2, 30.0, uri="file:///E:/Music/A/02.flac", serial=None, at=1.0),
                   (2, q.item_at(2), False), 30.0, 1.0, 0.0, moving=True)
    assert not b._note_listen(stopped, (0, None, False), 0.0, 2.0, 1.0, edited=True)
    assert b._spot_at() is None and b._cut is None


OURS = [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
ROONS = "http://127.0.0.1:30000/1/stream.raw"


@pytest.mark.parametrize("case, playlist, entry, spot, kept", [
    ("roon's entry behind ours", [OURS[1], ROONS], 1, (3, 0), False),      # F9: the take went onto it
    ("ours gone from roon's playlist", [ROONS], 2, (3, 0), False),         # its clear and add after our end
    ("onto our own next entry", OURS, 2, None, False),                     # HQPlayer's own advance: the listen is over
    ("a file added elsewhere", OURS + ["file:///E:/Other/ref.wav"], 2, None, False),   # no word on where it went
    ("the playlist's end", OURS[:2], 2, None, False),                      # HQPlayer's own end
    ("emptied", [], 2, None, True),                                        # a clear read before its add: not yet
    ("a removal of ours moved its entry", OURS[1:] + ["file:///E:/Other/ref.wav"], 2, None, False),   # found by what it is
    ("roon's behind ours, a removal of ours before it", [OURS[1], ROONS], 2, (3, 0), False),
    ("roon's behind ours, after a Stop of ours", [OURS[1], ROONS], 1, None, False),     # the node's word ended it
    ("roon's behind ours, a spot set since", [OURS[1], ROONS], 1, None, False),         # the newer word stands
    ("roon's playlist on the same take", [ROONS], 2, None, True),                      # its clear and add before its Play
    ("not read", None, 2, None, True),                                     # the next tick tells
])
def test_a_played_out_listens_take_is_judged_by_where_the_playlist_says_it_went(fake, case, playlist, entry,
                                                                              spot, kept):
    """Review round 1's finding 1 and 3. The listen of slot 2 read in its
    last seconds; the next tick finds HQPlayer stopped, the take moved. The
    playlist read at that tick tells where it went: onto an entry the node
    never gave (the one after ours another controller's; ours gone from its
    place in that controller's playlist) — a takeover, the spot at slot 3
    at 0, no listen held; onto an entry of ours, or to none — HQPlayer's own
    advance or end: no verdict, and that listen judges nothing later (a file
    added in HQPlayer's own window elsewhere in the playlist made every
    stopped advance "another app took HQPlayer"; a queue that ended, then
    grew, made Roon's start on the idle HQPlayer one). A playlist that does
    not tell yet leaves the listen for the tick that does."""
    q, b = _three(fake)
    b._note_listen(_st(PlaybackState.PLAYING, entry, 297.0, uri=OURS[1], serial=5),
                   (2, q.item_at(2), False), 297.0, 1.0, 0.0, moving=True)
    stopped = _st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=5 if case.endswith("same take") else 6, length=0.0)
    foreign = playlist is not None and any(not u.startswith("file:///E:/Music/A/") for u in playlist)
    if case.endswith("Stop of ours"):
        b._stopped_at = 1.5
    if case.endswith("spot set since"):
        b._set_spot(q.item_at(1), 0)
        spot = (1, 0)
    took = b._note_listen(stopped, (0, None, False), 0.0, 2.0, 1.0, edited=foreign, playlist=playlist)
    assert (took, b._spot_at()) == (spot is not None and not case.endswith("spot set since"), spot)
    assert b._cut is None and (b._listen is not None) is kept
    if case.endswith("spot set since"):
        return
    if not kept and spot is None:
        # ...and another controller's start on the HQPlayer that advance or end left takes nothing
        later = _st(PlaybackState.PLAYING, 1, 2.0, uri=ROONS, serial=7)
        assert not b._note_listen(later, (0, None, True), 2.0, 3600.0, 3599.0) and b._spot_at() is None
        assert b._output_event(None, None) is None


def test_an_answer_in_transit_is_no_reading_of_a_track_in_its_last_seconds(fake):
    """Review round 1's finding 6. The person's Next in slot 2's last
    seconds: HQPlayer's first answer names slot 3's take with the entry
    before's position and length (_runs_on), and the poller hands on 0 for
    it. That reading is slot 3 at its start, never a track that played out:
    a takeover read at the next tick cuts it there (D3.2), the spot at slot
    3 — not the slot after it, skipping the track just moved to."""
    q, b = _three(fake)
    transit = _st(PlaybackState.PLAYING, 3, 297.5, uri=OURS[2], serial=6)
    b._note_listen(transit, (3, q.item_at(3), False), 0.0, 1.0, 0.0)
    assert not b._listen.near_end
    assert b._note_listen(_st(PlaybackState.PLAYING, 1, 1.0, uri=ROONS, serial=7), (0, None, True), 1.0, 2.0, 1.0)
    assert b._spot_at() == (3, 0) and b._cut is q.item_at(3)


@pytest.mark.parametrize("tick, taken, spot", [
    ("roon's entry playing", True, (3, 0)),
    ("roon's refused start, the take moved on", True, (3, 0)),
    ("roon's entry playing, a spot standing", True, (1, 0)),
    ("roon's entry playing, the advance's track queued no more", True, None),
    ("our own entry of an earlier queue playing", False, None),
    ("a foreign file elsewhere in the playlist, the advance's take", False, None),
    ("a foreign file elsewhere in the playlist, the take moved on", False, None),
    ("our own slot 4 playing on a later take", False, None),
    ("roon's playlist on the advance's take", False, None),
    ("an emptied playlist, the take moved on", False, None),
    ("entries that name nothing, the take moved on", False, None),
    ("roon's entry playing, the advance's entry played already", True, None),
    ("roon's refused start, the advance's entry played out already", True, None),
])
def test_a_takeover_while_hqplayers_own_advance_is_watched_leaves_the_spot_at_its_entry(fake, tick, taken, spot):
    """_advance_taken: HQPlayer's own advance onto slot 3 is watched (the
    listen of slot 2 over: its playlist told the take went on to an entry of
    ours). A tick that reads an entry the node never gave playing, or — at
    rest, the take moved past the advance's — a playlist that holds none the
    node gave (Roon's clear and its refused stream), is the takeover: the
    attempt ends there and the spot is slot 3 at 0, the advance's entry,
    where no spot stands and the queue still names it. A playlist that still
    holds an entry of ours tells nothing, whatever else is in it and
    whichever take it is on (review round 2: HQPlayer moving on again by
    itself beside a foreign entry was "another app took HQPlayer", its spot
    at a track that had played); nor does an entry the node handed, an
    emptied playlist, or one whose entries name nothing. Once the advance's
    entry started, the attempt is only watched out: a takeover then ends it
    and leaves none of its spots (review round 3: a short last track played
    out, and Roon's start on the idle HQPlayer was a takeover at it) — the
    track's own listen judges that. The refusal of the other app's stream is
    read where the verdict found HQPlayer at rest."""
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3, 4)])
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    att = diag.advance(2, 6, None, 1.0, 1.0)
    att.aim(q.item_at(3))
    stale, ref = "file:///E:/Music/X/removed.flac", "file:///E:/Other/ref.wav"
    ours = [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3, 4)]
    b._given = {stale}
    roon_plays = (_st(PlaybackState.PLAYING, 1, 0.0, uri=ROONS, serial=7), (0, None, True), None)
    status, playing, playlist = {
        "roon's entry playing": roon_plays,
        "roon's entry playing, a spot standing": roon_plays,
        "roon's entry playing, the advance's track queued no more": roon_plays,
        "roon's refused start, the take moved on": (_st(PlaybackState.STOPPED, 1, 0.0, uri=ROONS, serial=7),
                                                    (0, None, False), [ROONS]),
        "our own entry of an earlier queue playing": (_st(PlaybackState.PLAYING, 4, 0.0, uri=stale, serial=6),
                                                      (0, None, True), None),
        "a foreign file elsewhere in the playlist, the advance's take": (
            _st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=6), (0, None, False), ours + [ref]),
        "a foreign file elsewhere in the playlist, the take moved on": (
            _st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=7), (0, None, False), ours + [ref]),
        "our own slot 4 playing on a later take": (_st(PlaybackState.PLAYING, 4, 1.0, uri=ours[3], serial=7),
                                                   (4, q.item_at(4), False), ours + [ref]),
        "roon's playlist on the advance's take": (_st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=6),
                                                  (0, None, False), [ROONS]),
        "an emptied playlist, the take moved on": (_st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=7),
                                                   (0, None, False), []),
        "entries that name nothing, the take moved on": (_st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=7),
                                                         (0, None, False), ["", ""]),
        "roon's entry playing, the advance's entry played already": roon_plays,
        "roon's refused start, the advance's entry played out already": (
            _st(PlaybackState.STOPPED, 1, 0.0, uri=ROONS, serial=8), (0, None, False), [ROONS]),
    }[tick]
    if tick.endswith("a spot standing"):
        b._set_spot(q.item_at(1), 0)
    if tick.endswith("queued no more"):
        q.remove(3)
    if tick.endswith("already"):
        for second, at in ((0.0, 2.0), (2.0, 3.0), (4.0, 4.0)):         # slot 3 played on the advance's take
            att.tick(_st(PlaybackState.PLAYING, 3, second, uri=ours[2], serial=6, length=5.0), "playing", at)
        if "played out" in tick:
            att.tick(_st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=7, length=0.0), "stopped", 5.0)
    att.tick(status, hb.STATE_NAMES.get(status.state, "unknown"), 6.0)  # the poller hands the attempt the tick first
    reads = []
    b._other_refused_log = lambda *a: reads.append(a)
    assert b._advance_taken(att, status, playing, playlist) is taken
    assert _wait(lambda: len(reads) == (1 if spot == (3, 0) and playlist else 0), timeout=2) or reads == []
    assert len(reads) == (1 if spot == (3, 0) and playlist else 0)      # the other app's refusal, read at rest
    assert b._spot_at() == spot
    left = spot == (3, 0)
    assert b._takeover is left and (b._output_event(None, None) or {}).get("kind") == ("took" if left else None)
    tap = diag.Attempt(intent="select", t0=1.0)
    assert not b._advance_taken(tap, status, playing, playlist)    # a start of the node's is judged by its listen


def test_the_entry_after_ours_is_found_nearest_the_place_it_was_read_at(fake):
    """_after_in: a track queued twice has two entries — the one nearest the
    place the listen was read at is its own, and the entry after that one is
    asked about; none of it in the playlist is None, its last entry ""."""
    q, b = _three(fake)
    twice = [OURS[1], OURS[0], OURS[1], OURS[2]]
    assert b._after_in(twice, q.item_at(2), 3) == OURS[2]
    assert b._after_in(twice, q.item_at(2), 1) == OURS[0]
    assert b._after_in([ROONS], q.item_at(2), 2) is None and b._after_in(OURS[:2], q.item_at(2), 2) == ""


def test_the_other_apps_stop_is_an_event_of_its_own_verdict_alone(fake):
    """_output_event: `stopped` is said for the attempt whose verdict minted
    its id (_finalize) — another attempt's `other_stopped` diagnosis, one
    from before this backend's event, is no event."""
    q, b = _three(fake)
    b._stopped_event = (40, 99)
    assert b._output_event({"id": 40, "code": "other_stopped"}, None) == {"id": 99, "kind": "stopped", "attempt": 40}
    # ...and HQPlayer's refusal of the other app's track names the setting its toast opens (B-89)
    assert b._output_event({"id": 41, "code": "other_refused"}, ("its filter is not possible at 96 kHz", "filter")) == {
        "id": 41, "kind": "refused", "attempt": 41, "reason": "its filter is not possible at 96 kHz",
        "cause": "filter"}
    assert b._output_event({"id": 41, "code": "other_stopped"}, None) is None
    assert b._output_event({"id": 40, "code": "not_played"}, None) is None


def _listening(b, q, second, *, serial=5, at=1.0, length=300.0):
    """The node's listen of slot 2 read at `second`, at `at`, its position moving."""
    b._note_listen(_st(PlaybackState.PLAYING, 2, second, uri="file:///E:/Music/A/02.flac", serial=serial,
                       length=length, at=at), (2, q.item_at(2), False), second, at, at - 1.0, moving=True)


def _three(fake):
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)])
    return q, hb.HqpBackend(emit=lambda *_: None, queue=q)


def test_a_reading_whose_position_never_moved_holds_nothing_and_a_spot_set_since_stands(fake):
    """A start of the node's own that HQPlayer refuses after one PLAYING
    answer at 0 s (a filter it builds): that reading's position never moved,
    so nothing is held while HQPlayer rests on the refused track; and once
    D6 left the spot there and the person moved it, a takeover puts nothing
    back over that spot — the newer word stands. A takeover in a start's
    first seconds, its position not yet moved and no spot set since, cuts it
    there all the same (D3.2). Read on its own take again, paused or
    playing, a listen stays one."""
    q, b = _three(fake)
    _listening(b, q, 40.0)
    b._moved_at = 4.9                                       # the node's start of slot 3
    b._note_listen(_st(PlaybackState.PLAYING, 3, 0.0, uri="file:///E:/Music/A/03.flac", serial=6),
                   (3, q.item_at(3), False), 0.0, 5.0, 4.0)
    assert b._listen.item is q.item_at(3) and not b._listen.moved
    stopped = _st(PlaybackState.STOPPED, 3, 0.0, uri="file:///E:/Music/A/03.flac", serial=6)
    assert not b._listen_held(stopped, (3, q.item_at(3), False))
    b._set_spot(q.item_at(3), 0)                            # D6's spot at the refused start
    b._set_spot(q.item_at(1), 0)                            # the person's Previous moved it
    roons = _st(PlaybackState.PLAYING, 1, 2.0, uri="http://127.0.0.1:30000/1/stream.raw", serial=7)
    assert not b._note_listen(roons, (0, None, True), 2.0, 9.0, 8.0) and b._spot_at() == (1, 0)
    q1, b1 = _three(fake)
    b1._note_listen(_st(PlaybackState.PLAYING, 2, 0.0, uri="file:///E:/Music/A/02.flac", serial=6),
                    (2, q1.item_at(2), False), 0.0, 5.0, 4.0)       # a start's first tick, nothing moved yet
    assert b1._note_listen(roons, (0, None, True), 2.0, 6.0, 5.0) and b1._spot_at() == (2, 0)
    q2, b2 = _three(fake)
    _listening(b2, q2, 40.0, at=1.0)
    b2._note_listen(_st(PlaybackState.PAUSED, 2, 41.0, uri="file:///E:/Music/A/02.flac", serial=5),
                    (2, q2.item_at(2), False), 41.0, 30.0, 29.0)
    assert (b2._listen.at, b2._listen.second, b2._listen.moved) == (30.0, 41.0, True)   # its own take, paused


@pytest.mark.parametrize("hqplayer", ["6", "5"])
def test_a_takeover_read_after_hqplayer_was_silent_late_in_the_track_still_cuts_the_listen(fake, hqplayer):
    """The listen of slot 2 read at 280 s of 300; HQPlayer silent 15 s while
    another controller's start builds, then the tick that reads its entry,
    the take moved once. Where HQPlayer names a take, the take tells what
    moved — Roon's start, not HQPlayer's own end: the spot at 280 s and the
    listen held (wall time plays nothing). HQPlayer 5 names none: the time
    since stands for it there, and HQPlayer 5's tick-before rule judges only
    the tick right after the reading — no spot, as before the rest rule's
    change: time is no evidence of what played (ROON-COEX §12.6)."""
    q, b = _three(fake)
    serial = 5 if hqplayer == "6" else None
    _listening(b, q, 280.0, serial=serial)
    roons = _st(PlaybackState.PLAYING, 1, 2.0, uri="http://127.0.0.1:30000/1/stream.raw",
                serial=6 if serial is not None else None, at=16.0)
    cut = b._note_listen(roons, (0, None, True), 2.0, 16.0, 1.0)
    if hqplayer == "6":
        assert cut and b._spot_at() == (2, 280) and b._listen_held(roons, (0, None, True))
    else:
        assert not cut and b._spot_at() is None


def test_the_hold_before_a_verdict_follows_the_take_where_hqplayer_names_one(fake):
    """Stopped on the node's own playlist after the listen's reading, with no
    command of the node's since: the take unmoved — a Stop someone sent (Roon
    before its Play, the person in HQPlayer's window) — holds; moved and read
    since as the node's own playlist — HQPlayer's own end — ends it; moved by
    the node's own DSP change (its build's resume comes) or still unread
    against the playlist (the verdict to come) holds. Where HQPlayer names no
    take, the time since the reading decides (HQPlayer 5)."""
    q, b = _three(fake)
    _listening(b, q, 40.0)
    def st(serial, at=None):
        return _st(PlaybackState.STOPPED, 2, 0.0, uri="file:///E:/Music/A/02.flac", serial=serial, at=at)
    playing = (2, q.item_at(2), False)
    assert b._listen_held(st(5, 900.0), playing)              # unmoved: no time bound
    assert not b._listen_held(st(6), playing)                 # HQPlayer's own end, read as ours
    b._take_unread = True
    assert b._listen_held(st(6), playing)                     # unread yet: the verdict to come
    b._take_unread, b._took_at = False, 1.5
    assert b._listen_held(st(6), playing)                     # the node's own DSP change moved it
    q5, b5 = _three(fake)
    _listening(b5, q5, 40.0, serial=None)
    assert b5._listen_held(st(None, 200.0), playing)
    assert not b5._listen_held(st(None, 260.0), playing)      # 40 + 259 s: it could have played out


def test_the_hold_before_a_verdict_ends_at_the_nodes_own_word_and_with_its_track(fake):
    """Ticks between a listen's reading and a verdict hold it — but not past
    the node's own Seek, start or clear after that reading, nor once its
    track left the queue: each ended the listen, no one cut it."""
    def held(setup) -> bool:
        q, b = _three(fake)
        _listening(b, q, 40.0)
        setup(q, b)
        stopped = _st(PlaybackState.STOPPED, 1, 0.0, uri="file:///E:/Music/A/01.flac", serial=5)
        return b._listen_held(stopped, (1, q.item_at(1), False))
    assert held(lambda q, b: None)
    for command in ("Seek", "Play", "SelectTrack", "Next", "Previous"):
        def sent(q, b, command=command):
            b._on_outcome(types.SimpleNamespace(command=command, failed=False, sent=2.0, ts=2.0, attributes={}))
        assert not held(sent), command
    def filtered(q, b):
        b._on_outcome(types.SimpleNamespace(command="SetFilter", failed=False, sent=2.0, ts=2.0, attributes={}))
    assert held(filtered)                                            # a DSP change ends nothing
    def cleared(q, b):
        b._cleared_at = 2.0
    assert not held(cleared)
    def removed(q, b):
        q.remove(2)
    assert not held(removed)


def test_l11_a_takeovers_cut_on_the_nodes_own_playlist_again_leaves_any_stopped_spot(fake, monkeypatch):
    """A takeover's verdict left its spot (`_takeover` — whether it cut the
    node's listen or, as here, took HQPlayer once a track had played out and
    no listen is held), and the node's own playlist is HQPlayer's again (a
    take-back it refused: the queue mirrored, in step), a spot of the node's
    own standing (D6's): no other controller holds HQPlayer — Next only
    moves the spot (C1 §4.1), never starts. Its playlist resting in HQPlayer
    (drift), Next starts the slot beside the spot: it takes HQPlayer back."""
    q = CanonicalQueue()
    items = [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3, 4)]
    q.replace(items)
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    b._takeover = True
    b._spot, b._spot_gen = (items[2], 0), 1
    b._last_tick = hb.PlaybackStatus(state="stopped", position=0.0, length=300.0, queue_index=3, volume=-3.0,
                                     extra={}, item=items[2])
    picked = []
    monkeypatch.setattr(b, "select", lambda index, track_id=None: picked.append(index) or True)
    assert b._mirror == "step" and b.next()
    assert picked == [] and b._spot == (items[3], 0)
    b._spot, b._mirror = (items[2], 0), "drift"                     # its playlist resting in HQPlayer
    assert b.next() and picked == [4]


def test_the_canary_reads_a_playlist_against_one_layout(fake, monkeypatch):
    """F7's edit asks, for each entry of HQPlayer's playlist, whether the node
    gave it: against one layout of the queue, read once — a fresh one per
    entry made the canary quadratic on the poller (0.5 s at 1000 entries)."""
    q = CanonicalQueue()
    q.replace([_item(f"E:/Music/A/{i:04d}.flac", i) for i in range(1, 301)])
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    layouts = []
    whole = b._layout
    monkeypatch.setattr(b, "_layout", lambda: layouts.append(1) or whole())
    playlist = [{"uri": f"file:///E:/Music/A/{i:04d}.flac"} for i in range(2, 301)]
    b._judge_mirror(playlist, _st(PlaybackState.STOPPED, 1, 0.0, uri=playlist[0]["uri"], serial=3),
                    expect=b._mirror_moves)
    assert len(layouts) == 1 and not b._edited


# -- the renderer: Roon past UPnP -------------------------------------------------

@pytest.fixture(params=["paused", "playing", "stopped"])
def taken(request):
    """How the renderer's AVTransport says another controller took it: the
    KANN under Roon's RAAT recorded ("paused": our URI paused at its second,
    ROON-COEX §10.3 B1), another UPnP controller's URI ("playing"), our URI
    stopped (a guess)."""
    return request.param


def _renderer_plays_slot_1(tmp_path, renderers, nodes):
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    return r, n


_TRANSPORT = ("SetAVTransportURI", "SetNextAVTransportURI", "Play", "Pause", "Stop", "Seek", "Next", "Previous",
              "SetVolume", "SetMute")


def _said_spot(st):
    """The spot a status says (`resume`): its slot and second — the item it
    carries for the manager (B-470) left out."""
    r = st.extra.get("resume")
    return {k: v for k, v in r.items() if k != "item"} if r is not None else None


def _sent(r, since: int) -> list:
    return [a for a, _ in r.calls[since:] if a in _TRANSPORT]


def test_b1_another_controller_takes_the_renderer_while_the_node_plays(tmp_path, proxy, renderers, nodes, quality,
                                                                         taken):
    """B1. Designed: the node sends the renderer nothing; from its first
    reading of the takeover no status says our slot plays (a listen would run
    on the other controller's music); it never advances the queue for it."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    mark, seen = len(r.calls), len(n.statuses)
    at = n.last.position
    r.taken_by_another(taken)
    r.stage.reads(4)
    after = n.statuses[seen:]
    ours_playing = [(s.state, s.queue_index, round(s.position, 1)) for s in after
                    if s.state == "playing" and s.queue_index]
    _observed("B1", taken=taken, at=round(at, 1), node_sent=_sent(r, mark),
              statuses=[(s.state, s.queue_index, round(s.position, 1), s.extra.get("source")) for s in after][-6:],
              ours_playing_after=len(ours_playing))
    assert _sent(r, mark) == []
    # The event and a poll already under way may still name the slot once
    assert len(ours_playing) <= 1, f"our slot said playing {len(ours_playing)} times after the takeover"
    assert all(s.queue_index in (0, 1) for s in after)


def test_b2_a_play_in_the_node_after_another_controller_took_the_renderer(tmp_path, proxy, renderers, nodes,
                                                                           quality, taken):
    """B2. Designed: a person's Play in the node plays its slot on the
    renderer again — our URI loaded or played, and the renderer playing it."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another(taken)
    r.stage.reads(3)
    mark = len(r.calls)
    ok = n.backend.play()
    # "playing" comes with the renderer's event, or with the poll's next read
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing",
                seconds=10, what="our slot playing again")
    _observed("B2", taken=taken, play_returned=ok, node_sent=_sent(r, mark), renderer=(r.state, r.uri[-24:]),
              status=(n.last.state, n.last.queue_index, round(n.last.position, 1)))
    assert ok and r.state == "PLAYING" and "raat://" not in r.uri
    assert n.last.state == "playing" and n.last.queue_index == 1


def test_b1_the_other_controllers_track_running_past_ours_moves_nothing(tmp_path, proxy, renderers, nodes, quality,
                                                                         taken):
    """B1, carried to the end of our slot's length: the other controller plays
    on past it and then stops. Designed: the node never sends the renderer
    anything for it — no load, no Play (a person's intent alone does) — and
    never says our slot reached its end."""
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, 1, seconds=8.0), track(tmp_path, 2, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 2,
                what="slot 1 playing")
    mark, seen = len(r.calls), len(n.statuses)
    r.taken_by_another(taken)
    r.stage.reads(8)                    # past slot 1's 8 s on the clock
    if taken == "playing":
        r.taken_by_another("stopped")  # the other controller stops: STOPPED on its URI
    r.stage.reads(4)
    after = n.statuses[seen:]
    _observed("B1-end", taken=taken, node_sent=_sent(r, mark), last_uri=r.uri[-24:],
              statuses=[(s.state, s.queue_index, round(s.position, 1)) for s in after][-5:],
              ended_ours=any(s.queue_index == 2 for s in after))
    assert not any(s.queue_index == 2 for s in after)
    assert _sent(r, mark) == []


def test_b_a_stale_uri_of_ours_after_our_own_load_is_no_other_controller(tmp_path, proxy, renderers, nodes,
                                                                          quality):
    """After the node's own load the renderer names the URI before it again,
    playing — as a renderer does for a tick after our own Stop,
    SetAVTransportURI and Play, and as one that sits PAUSED on the old URI
    does. Every URI this attachment handed it is ours however stale: never
    another controller's — the slot plays on, nothing is let go or sent."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    before = r.uri, r.meta
    assert n.backend.next()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 2 and n.last.position >= 2,
                what="slot 2 playing")
    ours = r.uri, r.meta
    mark, seen = len(r.calls), len(n.statuses)
    r.uri, r.meta = before
    r._run(r._changed())
    r.stage.reads(3)                 # its event, and the polls that read it
    r.uri, r.meta = ours
    r._run(r._changed())
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 2, seconds=5, what="slot 2 on")
    after = n.statuses[seen:]
    _observed("B-stale", node_sent=_sent(r, mark),
              statuses=[(s.state, s.queue_index, s.extra.get("source")) for s in after][-6:])
    assert not any(s.extra.get("source") == "external" for s in after)
    assert _sent(r, mark) == [] and n.backend._current_url == ours[0]


def test_b1_the_listen_counts_its_own_seconds_and_the_other_controllers_track_is_none_of_ours(
        tmp_path, proxy, renderers, manager, heard, quality, taken):
    """B1 through the manager and the play tracker: the node's listen counts
    its own seconds alone; what the other controller plays on is no listen
    of ours — its seconds never run our slot's clock past the scrobble's
    floor (F4: the node scrobbled a track that did not sound). A URI of the
    other controller's is a takeover, a pause for the listen (F6): held,
    nothing written; the transport stopped on our URI by no word of ours ends
    it, written once under half its track."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    _playing_at(manager, r, 1)
    assert manager.backend().seek(25)
    _playing_at(manager, r, 26)
    mark = len(r.calls)
    r.taken_by_another(taken)
    r.stage.reads(7)                 # past 30 s on our slot's clock: half the track, the scrobble's floor
    _observed("B1-listen", taken=taken, listened=listened, lastfm=lastfm, node_sent=_sent(r, mark),
              status={k_: manager.latest_status.get(k_) for k_ in ("state", "track_index", "source")})
    assert lastfm == [("update_now_playing", "Track 1")]
    if taken == "stopped":
        assert [t for t, _ in listened] == ["00000000-0000-0000-0000-000000000001"] and listened[0][1] < 50
    else:
        assert listened == []           # held: a takeover's (F6), or a pause of our own track's (the KANN's word)
    assert _sent(r, mark) == []


def test_b_the_spot_another_controller_left_on_the_renderer_holds_until_play(tmp_path, proxy, renderers, nodes,
                                                                              quality):
    """B2 at its second: the other controller's takeover cut the node's
    listen of slot 1 — the status names slot 1 stopped at the node's last own
    second, external, and holds it while the other controller plays on, the
    node sending nothing; then Play loads our URI and starts it there."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    at = n.last.position
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    spot = _said_spot(n.last)
    mark, seen = len(r.calls), len(n.statuses)
    r.stage.reads(3)
    held = {(s.state, s.queue_index, json.dumps(_said_spot(s))) for s in n.statuses[seen:]}
    _observed("B-spot", at=round(at, 1), spot=spot, held=sorted(held), node_sent=_sent(r, mark))
    assert spot is not None and spot["index"] == 1 and at - 1.5 <= spot["position"] <= at + 1.5
    assert held <= {("stopped", 1, json.dumps(spot))} and _sent(r, mark) == []
    answers = len(r.answered)
    assert n.backend.play()
    # ...and its Seek answered: the node says "playing" at the spot first and
    # sends the Seek after
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing"
                and n.last.queue_index == 1 and n.last.position >= spot["position"]
                and "Seek" in r.answered[answers:], seconds=10, what="slot 1 at the spot")
    seeks = [_seconds(a["Target"]) for a in r.called("Seek")]
    assert seeks and abs(seeks[-1] - spot["position"]) <= 1.0


def test_b_another_controller_taking_a_stopped_renderer_leaves_no_spot(tmp_path, proxy, renderers, nodes, quality):
    """The node's own Stop ended its listen, then another controller took the
    renderer: no listen was cut — external at slot 0, no spot; Play loads our
    slot from its start."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    assert n.backend.stop()
    wait_for(lambda: n.last.state == "stopped" and r.state == "STOPPED", timeout=5, what="stopped")
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    _observed("B-idle", status=(n.last.state, n.last.queue_index, _said_spot(n.last)))
    assert (n.last.queue_index, _said_spot(n.last)) == (0, None)
    mark = len(r.calls)
    assert n.backend.play()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing"
                and n.last.queue_index == 1, seconds=10, what="slot 1 playing again")
    assert "Seek" not in _sent(r, mark)


def test_b_a_play_waiting_for_its_stream_ends_when_another_controller_takes_the_renderer(tmp_path, proxy,
                                                                                         renderers, nodes,
                                                                                         quality):
    """A tap waits for its slot's stream (loading, the renderer still on the
    track before); another controller takes the renderer meanwhile: its word
    is newer — the wait ends, its track and second the spot, external — and
    the stream's landing sends the renderer nothing."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, what="waiting on slot 2")
    r.stage.rest()                  # the wait's own disarm of what it had armed next is answered
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    mark = len(r.calls)
    st = n.last
    waiting.play = streamed(proxy, 2, cover_url="").source
    n.backend.slot_ready(2)
    r.stage.reads(1)
    _observed("B-park", status=(st.state, st.queue_index, _said_spot(st)), node_sent=_sent(r, mark))
    assert (st.state, st.queue_index, _said_spot(st)) == ("stopped", 2, {"index": 2, "position": 0.0})
    assert _sent(r, mark) == [] and "raat://" in r.uri


def test_b_a_queue_edit_while_another_controller_holds_the_renderer_moves_its_spot_and_arms_nothing(
        tmp_path, proxy, renderers, nodes, quality):
    """The spot another controller's takeover left follows its track through
    a queue edit — a slot inserted before it moves it one on — and goes with
    it; the renderer is sent nothing, no next armed into what it plays."""
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)])
    n = nodes(q, r)
    assert n.backend.select(2)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 2 and n.last.position >= 3,
                what="slot 2 playing")
    r.taken_by_another("playing")
    wait_for(lambda: (_said_spot(n.last) or {}).get("index") == 2, timeout=5, what="the spot")
    mark = len(r.calls)
    q.insert_after(0, [track(tmp_path, 4, seconds=60.0)])
    n.backend.queue_changed("insert")
    wait_for(lambda: (_said_spot(n.last) or {}).get("index") == 3, timeout=5, what="the spot moved")
    q.remove(3)
    n.backend.queue_changed("remove")
    wait_for(lambda: _said_spot(n.last) is None and n.last.queue_index == 0, timeout=5,
             what="the spot gone with its track")
    _observed("B-edit", node_sent=_sent(r, mark), status=(n.last.state, n.last.queue_index))
    assert _sent(r, mark) == [] and n.last.extra.get("source") == "external"


def test_b_a_replace_without_play_while_another_controller_holds_the_renderer_sends_it_nothing(
        tmp_path, proxy, renderers, nodes, quality):
    """A new queue put together without playing it — a curation act — while
    another controller holds the renderer: nothing is sent to it, the spot
    goes with the queue it was in, and Play then loads the new queue's
    head."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: _said_spot(n.last) is not None, timeout=5, what="the spot")
    mark = len(r.calls)
    n.queue.replace([track(tmp_path, 5, seconds=60.0), track(tmp_path, 6, seconds=60.0)])
    n.backend.queue_changed("replace", play=False)
    wait_for(lambda: _said_spot(n.last) is None and n.last.queue_index == 0, timeout=5,
             what="the spot gone")
    assert _sent(r, mark) == [] and "raat://" in r.uri
    assert n.backend.play()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing"
                and n.last.queue_index == 1, seconds=10, what="the new queue's head")
    assert n.last.extra.get("source") is None


def test_b_a_seek_or_a_stop_while_another_controller_holds_the_renderer(tmp_path, proxy, renderers, nodes,
                                                                        quality):
    """While another controller holds the renderer, a Seek moves the spot
    its takeover left, and a Stop or a Pause sends it nothing (L11): its
    playback goes on, the spot stays, as on HQPlayer. With no spot (the node
    had stopped) a Seek is refused in words: nothing of ours to seek in."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: _said_spot(n.last) is not None, timeout=5, what="the spot")
    mark = len(r.calls)
    assert n.backend.seek(20)
    assert _said_spot(n.last) == {"index": 1, "position": 20.0} and _sent(r, mark) == []
    assert n.backend.stop() and n.backend.pause()
    r.stage.reads(1)
    assert r.state == "PLAYING" and "raat://" in r.uri, "the other controller's playback goes on"
    assert _sent(r, mark) == [] and _said_spot(n.last) == {"index": 1, "position": 20.0}
    # Taken from the node's own Stop: no spot, and a Seek is refused
    r2, n2 = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    assert n2.backend.stop()
    wait_for(lambda: n2.last.state == "stopped" and r2.state == "STOPPED", timeout=5, what="stopped")
    r2.taken_by_another("playing")
    wait_for(lambda: n2.last.extra.get("source") == "external", timeout=5, what="external")
    mark2 = len(r2.calls)
    assert not n2.backend.seek(20)
    assert "another app is playing through" in n2.backend.refusal() and _sent(r2, mark2) == []
    assert _said_spot(n2.last) is None


@pytest.mark.parametrize("held", ["another_app", "stale", "ours_before"])
def test_b_a_play_that_waits_for_its_stream_goes_whatever_the_renderer_held_before_it(tmp_path, proxy, renderers,
                                                                                       nodes, quality, held):
    """On a fresh attachment the person presses Play and the first slot waits
    for its stream. What the renderer held before that word — another app
    playing on, an idle device's stale URI, one of the node's own from an
    earlier attachment — is no takeover, whatever event comes meanwhile (the
    node's own disarm of the NextURI it held among them): the wait stands,
    and the stream's landing loads and plays the slot."""
    r = renderers()
    if held == "ours_before":
        q0 = CanonicalQueue()
        q0.replace([track(tmp_path, 9, seconds=60.0)])
        n0 = nodes(q0, r)
        assert n0.backend.select(1)
        wait_for(lambda: r.state == "PLAYING", timeout=15, what="an earlier attachment playing")
        n0.backend.shutdown()
    elif held == "another_app":
        r.taken_by_another("playing")
    else:
        r.uri, r.meta, r.state = "http://192.0.2.7:8080/old.flac", "", "STOPPED"
    r.next_uri = "http://192.0.2.7:8080/next.flac"
    q = CanonicalQueue()
    waiting = track(tmp_path, 1, seconds=60.0)
    waiting.play = {"kind": "pending"}
    q.replace([waiting, track(tmp_path, 2, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.play()
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 1, what="waiting on slot 1")
    r.stage.reads(2)                     # the disarm's event, and what else comes
    st = n.last
    assert n.backend._parked is not None and (st.state, st.queue_index, st.extra.get("source")) == ("loading", 1, None)
    waiting.play = streamed(proxy, 1, cover_url="").source
    n.backend.slot_ready(1)
    plays_until(r, lambda: r.state == "PLAYING" and r.uri.endswith("/preview/stream1") and n.last.state == "playing",
                seconds=10, what="slot 1 loaded and playing")


def test_b_a_renderer_taken_during_a_wait_without_an_event_is_read_when_the_stream_lands(tmp_path, proxy,
                                                                                        renderers, nodes,
                                                                                        quality):
    """A renderer whose events do not reach the node is taken by another
    controller while a play waits for its stream: the landing reads it once
    before loading — another URI than the wait began on, none of ours — and
    sends nothing; the wait's track and second are the spot."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, what="waiting on slot 2")
    r.stage.rest()                  # the wait's own disarm of what it had armed next is answered
    r.notifying = False
    r.taken_by_another("playing")
    mark = len(r.calls)
    waiting.play = streamed(proxy, 2, cover_url="").source
    n.backend.slot_ready(2)
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=10, what="external at the landing")
    r.stage.reads(1)
    assert _sent(r, mark) == [] and "raat://" in r.uri
    assert (n.last.state, n.last.queue_index, _said_spot(n.last)) == ("stopped", 2,
                                                                            {"index": 2, "position": 0.0})


def test_b_a_queue_put_together_while_a_take_back_waits_for_its_stream_ends_the_wait(tmp_path, proxy, renderers,
                                                                                     nodes, quality):
    """Another controller holds the renderer; the person taps a slot whose
    stream is on its way — the take-back waits — and a queue is then put
    together without playing it: the wait goes with the queue it was in, the
    status external again, never "loading" for good."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, what="the take-back waiting")
    n.queue.replace([track(tmp_path, 5, seconds=60.0)])
    n.backend.queue_changed("replace", play=False)
    wait_for(lambda: n.last.state != "loading" and n.last.extra.get("source") == "external", timeout=5,
             what="external again")
    assert n.backend._parked is None and n.last.queue_index == 0


def test_b_a_queue_put_together_inside_the_waits_disarm_ends_the_wait(tmp_path, proxy, renderers, nodes, quality):
    """The same, with the queue put together while the wait's own round
    trip to the renderer — the disarm of what it had armed next — is still
    out (the answer held here): the wait was a load to the status until
    that answer, and the replace's own word said "loading" with nothing
    waiting; no later word took it back (seen as the test above failing
    about one full run in ten)."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    answer = r.hold("SetNextAVTransportURI")
    mark, answers = len(r.calls), len(r.answered)
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2
             and any(a == "SetNextAVTransportURI" for a, _ in r.calls[mark:]),
             what="the take-back waiting, its disarm out")
    n.queue.replace([track(tmp_path, 5, seconds=60.0)])
    n.backend.queue_changed("replace", play=False)
    try:
        wait_for(lambda: n.last.state != "loading" and n.last.extra.get("source") == "external", timeout=5,
                 what="external again, the disarm still out")
    finally:
        answer()
    wait_for(lambda: "SetNextAVTransportURI" in r.answered[answers:], what="the disarm's answer")
    assert n.backend._parked is None and n.last.queue_index == 0
    assert n.last.state != "loading" and n.last.extra.get("source") == "external"


def test_b_a_renderer_lost_or_refusing_our_load_while_another_controller_holds_it(tmp_path, proxy, renderers,
                                                                                  nodes, quality):
    """While another controller holds the renderer: lost — it stops
    answering — it keeps the spot the takeover left, and makes none from the
    other controller's state; a load of ours it refuses leaves it the other
    controller's, the status external with the refusal said. A Stop or a
    Pause meanwhile sends it nothing (L11), so nothing finds it lost then:
    the next Play does, and the spot is still the takeover's."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: (_said_spot(n.last) or {}).get("index") == 1, timeout=5, what="the spot")
    spot = _said_spot(n.last)
    r.faults["SetAVTransportURI"] = [701]
    assert n.backend.select(2)
    wait_for(lambda: n.backend._error is not None and n.last.state != "loading", timeout=10, what="the refusal")
    assert n.last.extra.get("source") == "external" and _said_spot(n.last) == spot
    r.stop_answering()
    mark = len(r.calls)
    assert n.backend.stop()
    assert "Stop" not in _sent(r, mark) and _said_spot(n.last) == spot
    n.backend.play()
    wait_for(lambda: n.backend._gone, timeout=20, what="lost at the next Play")
    assert n.last.state == "stopped" and _said_spot(n.last) == spot
    r.answer_again()
    r2, n2 = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    assert n2.backend.stop()
    wait_for(lambda: n2.last.state == "stopped" and r2.state == "STOPPED", timeout=5, what="stopped")
    r2.taken_by_another("playing")
    wait_for(lambda: n2.last.extra.get("source") == "external", timeout=5, what="external")
    r2.stop_answering()
    mark2 = len(r2.calls)
    assert n2.backend.pause()
    assert "Pause" not in _sent(r2, mark2)
    n2.backend.play()
    wait_for(lambda: n2.backend._gone, timeout=20, what="lost at the next Play")
    # no spot made from the other controller's state: none, or the node's own start's, at the top
    assert n2.last.state == "stopped" and (_said_spot(n2.last) or {}).get("position", 0) == 0
    r2.answer_again()


def test_b_a_seek_during_the_landings_read_moves_the_start_and_the_slot_still_goes(tmp_path, proxy, renderers,
                                                                                   nodes, quality, monkeypatch):
    """The stream of a waiting slot lands, and the landing asks the renderer
    its URI first — a renderer slow to answer. A Seek made meanwhile moves the
    wait's second: the landing goes on with the wait as it stands then, the
    slot loaded and started there — never "loading" for good."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, what="waiting on slot 2")
    r.stage.reads(1)
    answer, asked = r.hold("GetPositionInfo"), len(r.called("GetPositionInfo"))
    waiting.play = streamed(proxy, 2, cover_url="").source
    n.backend.slot_ready(2)
    wait_for(lambda: len(r.called("GetPositionInfo")) > asked, what="a read of the renderer out")
    # At rest with that answer held, the landing is at its read: it cannot
    # have ended without it, and nothing else of it is under way
    r.stage.rest()
    assert n.backend.seek(20)
    answer()
    plays_until(r, lambda: r.state == "PLAYING" and r.uri.endswith("/preview/stream2") and r.called("Seek"),
                seconds=15, what="slot 2 loaded and sought")
    assert r.called("Seek")[-1]["Target"] == "0:00:20"


def test_b_a_take_back_that_waits_survives_the_other_apps_own_next_track(tmp_path, proxy, renderers, nodes,
                                                                         quality):
    """Another app plays on the renderer when the person picks it and presses
    Play — a fresh attachment — and the first slot waits for its stream:
    the person's take-back, the newer word. The other app moving on to its
    own next track meanwhile does not end it; the landing loads and plays
    the slot."""
    r = renderers()
    r.taken_by_another("playing")
    q = CanonicalQueue()
    waiting = track(tmp_path, 1, seconds=60.0)
    waiting.play = {"kind": "pending"}
    q.replace([waiting, track(tmp_path, 2, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.play()
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 1, what="waiting on slot 1")
    r.stage.reads(1)
    r.uri = "raat://another-controller/stream-2"
    r.plays_from(0.0)
    r._run(r._changed())
    r.stage.reads(2)
    assert n.backend._parked is not None and n.last.state == "loading"
    waiting.play = streamed(proxy, 1, cover_url="").source
    n.backend.slot_ready(1)
    plays_until(r, lambda: r.state == "PLAYING" and r.uri.endswith("/preview/stream1") and n.last.state == "playing",
                seconds=10, what="slot 1 loaded and playing")


# -- F6 and F7: a takeover is a pause for the listen, and the spot is the node's ----------------------------

def _slot_track(b, slot: int) -> str:
    return b._queue.item_at(slot).track_id


def test_f6_a_takeover_taken_back_at_its_spot_is_one_listen(fake, roon, listens, monkeypatch):
    """F6 (ROON-COEX §10.2, §10.4; the design session's answer of 2026-11-02
    night: a takeover is a pause for the tracker). Roon's takeover and its
    stop hold the node's listen of slot 2 — nothing written, none of Roon's
    seconds counted; the node's Play takes HQPlayer back at the spot and the
    same listen goes on: one history row, its seconds the node's own, one
    now-playing."""
    writes, lastfm = listens
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        at, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        spot = mgr._latest_status.get("resume")
        roon.stop()
        mark = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.STOPPED) and _statuses(fake, mark) >= 3, limit=10)
        assert _rows(writes) == [] and tracker._play_session is not None, "the takeover is a pause: held"
        _takes_back(fake, mgr, b, roon, "F6", interrupted_at=(2, at))
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4 and (mgr._latest_status.get("position") or 0) >= spot["position"] + 3,
              limit=10)
        assert b.stop()
        _wait(lambda: _rows(writes), timeout=10)
        rows = _rows(writes)
        _observed("F6", mode=fake.raw_streams, spot=spot, lastfm=lastfm,
                  rows=[(p["tid"], p["dur"], p["comp"], p["skip"]) for p in rows])
        assert [p["tid"] for p in rows] == [_slot_track(b, 2)]
        assert rows[0]["dur"] >= spot["position"] + 2
        assert lastfm.count("update_now_playing") == 1
    finally:
        b.shutdown()


def test_f6_a_takeover_then_another_track_closes_the_held_listen_at_its_own_seconds(fake, listens, monkeypatch):
    """F6: the person starts another track instead of taking the cut listen
    back — the held listen closes at its own seconds (the spot's), and the
    new track opens its own."""
    writes, lastfm = listens
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        assert _rows(writes) == [] and tracker._play_session is not None
        assert b.select(3, "track-3")
        _wait(lambda: fake.state == PLAYING and fake.track == 3 and _rows(writes), timeout=15)
        rows = _rows(writes)
        _observed("F6-another", spot=spot, lastfm=lastfm, rows=[(p["tid"], p["dur"]) for p in rows])
        assert [p["tid"] for p in rows] == [_slot_track(b, 2)]
        assert abs(rows[0]["dur"] - spot["position"]) <= 1.5
        assert lastfm.count("update_now_playing") == 2
    finally:
        b.shutdown()
        roon.close()


def test_f7_a_takeover_whose_start_hqplayer_refuses_leaves_the_spot_and_holds_the_listen(fake, listens,
                                                                                          monkeypatch):
    """F7 (ROON-COEX §10.2, A8): Roon takes HQPlayer from the node's listen
    with a track its output family refuses — HQPlayer stops at once, Roon
    sends Play again and again, nothing of its plays. The spot is the
    node's all the same: Now Playing names slot 2 stopped at its second, the
    node sends nothing and writes no listen; then its Play takes HQPlayer
    back there and the listen goes on as one."""
    writes, lastfm = listens
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        at = mgr._latest_status.get("position")
        n = _mark(fake, roon)
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        _wait(lambda: mgr._latest_status.get("resume") is not None, timeout=10)
        st = mgr._latest_status
        spot = st["resume"]
        _observed("F7", at=at, node_commands=_node_commands(fake, n, roon), rows=len(_rows(writes)),
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume")})
        assert (st["state"], st["track_index"], st["resume"]["index"]) == ("stopped", 2, 2)
        assert abs(st["resume"]["position"] - at) <= 2
        assert _node_commands(fake, n, roon) == []
        assert _rows(writes) == [] and tracker._play_session is not None
        # The rest of A8's cycle under the verdict — more Plays, Roon's stop,
        # its clear: the spot and the held listen stand through it
        for _ in range(4):
            roon.play_again()
            playback_clocks.passes(0.15)
        roon.stop()
        roon._send("<PlaylistClear/>")
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=10)
        st = mgr._latest_status
        assert (st["state"], st["track_index"], st.get("resume")) == ("stopped", 2, spot)
        assert _node_commands(fake, n, roon) == []
        assert _rows(writes) == [] and tracker._play_session is not None
        fake.refuse_play.clear()
        _takes_back(fake, mgr, b, roon, "F7", interrupted_at=(2, at))
        assert b.stop()
        _wait(lambda: _rows(writes), timeout=10)
        assert [p["tid"] for p in _rows(writes)] == [_slot_track(b, 2)]
        assert lastfm.count("update_now_playing") == 1
    finally:
        b.shutdown()
        roon.close()


def test_f6_roons_stop_before_its_play_holds_the_listen_until_its_play_cuts_it_there(fake, roon, listens,
                                                                                    monkeypatch):
    """F6 before the verdict (ROON-COEX §6.1 P4): Roon's Stop, its clear and
    its add, read before its Play — a stop of our entry the node did not
    send — hold the node's listen of slot 2, nothing written; Roon's Play
    then cuts it at its second, and the node's Play takes HQPlayer back
    there: one history row, one now-playing."""
    writes, lastfm = listens
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        at = mgr._latest_status.get("position")
        roon.start_before_its_play()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=10)
        held = (_rows(writes), tracker._play_session is not None, mgr._latest_status.get("state"))
        roon.play_again()
        _wait(lambda: mgr._latest_status.get("resume") is not None, timeout=10)
        spot = mgr._latest_status["resume"]
        _observed("F6-before-its-play", mode=fake.raw_streams, at=at, held=held, spot=spot)
        assert held == ([], True, "stopped")
        assert spot["index"] == 2 and abs(spot["position"] - at) <= 2
        assert _rows(writes) == [] and tracker._play_session is not None
        _takes_back(fake, mgr, b, roon, "F6-before-its-play", interrupted_at=(2, at))
        assert b.stop()
        _wait(lambda: _rows(writes), timeout=10)
        assert [p["tid"] for p in _rows(writes)] == [_slot_track(b, 2)]
        assert lastfm.count("update_now_playing") == 1
    finally:
        b.shutdown()


def test_on_hqplayer_5_a_stop_no_one_explains_holds_the_listen_until_the_wall_clock_says_it_played_out(
        fake, listens, monkeypatch):
    """B-285 O1. HQPlayer 5 names no take: a stop the node did not send —
    the person's Stop in HQPlayer's own window — holds the node's listen of
    slot 2 until the entry could have played out from its last reading
    (ROON-COEX §6.1 P4). That span of minutes is held against HQPlayer's own
    time, so it is the wall clock's: past it, the next tick ends the hold and
    the listen is written. Here the monotonic clock ran 4.9 % slow over the
    span (WSL2 after the host slept): by it the entry had ~14 s still to
    play, and the hold would have gone on."""
    writes, lastfm = listens
    fake.as_5()
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        with fake._lock:
            fake.state = int(PlaybackState.STOPPED)
            second, length = fake.position, fake.length
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        assert (_rows(writes), tracker._play_session is not None) == ([], True)      # held: the verdict to come
        span = length - second
        fake.world.clock.jump(span, monotonic=span * (1 - 0.049))
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert [p["tid"] for p in _rows(writes)] == [_slot_track(b, 2)] and tracker._play_session is None
    finally:
        b.shutdown()


def test_f6_a_start_of_the_nodes_own_hqplayer_refuses_ends_the_listen_before_it(fake, listens, monkeypatch):
    """A tap of the node's own on a slot whose rate HQPlayer refuses — it
    stops there at once: that tap ended the listen of the slot before, no
    one cut it — written at once, never held for a verdict."""
    writes, lastfm = listens
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        fake.refuse_play.add("A/03.flac")
        assert b.select(3, "track-3")
        _wait(lambda: fake.state == int(PlaybackState.STOPPED) and fake.track == 3, timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _rows(writes) or _statuses(fake, k) >= 6, limit=20)
        assert [p["tid"] for p in _rows(writes)] == ["track-2"] and tracker._play_session is None
    finally:
        b.shutdown()


def test_f6_the_queues_last_slot_played_to_its_end_writes_its_listen_at_once(fake, listens, monkeypatch):
    """HQPlayer plays the queue's last slot to its end and stops by itself:
    the listen is over — written at once, never held as a stop the node did
    not send."""
    from playback import manager as manager_mod
    writes, lastfm = listens
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(3)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3
                     and tracker._play_session is not None and tracker._play_session.max_position >= 3)
        with fake._lock:
            fake.length = int(fake.position) + 3            # it ends three reads from now
        _wait(lambda: fake.state == int(PlaybackState.STOPPED), timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _rows(writes) or _statuses(fake, k) >= 3, limit=10)
        assert [p["tid"] for p in _rows(writes)] == ["track-3"] and tracker._play_session is None
    finally:
        b.shutdown()


def test_f6_the_cut_listens_track_leaving_the_queue_ends_the_hold_at_its_own_seconds(fake, listens, monkeypatch):
    """Roon holds HQPlayer where it cut the node's listen of slot 2; the
    person removes that track from the queue: the spot goes with it, and so
    does the hold — the listen is written at its own seconds."""
    writes, lastfm = listens
    mgr, b, roon, spot = _roon_holds_the_spot(fake, monkeypatch)
    try:
        assert _rows(writes) == [] and tracker._play_session is not None
        assert mgr.remove(2, "track-2") is True
        _wait(lambda: _rows(writes), timeout=10)
        rows = _rows(writes)
        assert [p["tid"] for p in rows] == ["track-2"] and abs(rows[0]["dur"] - spot["position"]) <= 1.5
        assert tracker._play_session is None and mgr._latest_status.get("resume") is None
    finally:
        b.shutdown()
        roon.close()


def test_roons_stop_on_the_last_slot_before_its_play_is_no_end_of_the_queue(fake, listens, monkeypatch):
    """The node plays the queue's last slot; Roon's Stop, its clear and its
    add are read before its Play: the listen is held for the verdict to come
    — no end of the queue, the session not archived."""
    from playback import manager as manager_mod
    from playback import sessions
    closed = []
    monkeypatch.setattr(sessions, "close_active_session", lambda queue: closed.append(len(queue)))
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(3)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 3
                     and (mgr._latest_status.get("position") or 0) >= 3)
        roon.start_before_its_play()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=10)
        assert mgr._latest_status.get("state") == "stopped" and closed == []
    finally:
        b.shutdown()
        roon.close()


def test_l11_a_stop_while_a_take_back_waits_under_roon_keeps_its_spot_and_next_takes_hqplayer_back(
        fake, listens, monkeypatch):
    """Roon holds HQPlayer; the person taps slot 3, whose bytes are away (the
    take-back waits), and presses Stop: nothing is sent, the waiting start's
    track and second are the spot, as a Stop leaves them. Next there is a
    press that starts playback under another controller (ROON-COEX L11): it
    takes HQPlayer back at the slot after — never a spot moved in silence."""
    mgr, b, prov, toks, roon = _roon_holds_streams(fake, monkeypatch)
    try:
        prov.go.clear()
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading")
        n = _mark(fake, roon)
        assert b.stop()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        stopped = dict(mgr._latest_status)
        assert _node_commands(fake, n, roon) == [] and fake.state == PLAYING
        assert (stopped["state"], stopped.get("resume")) == ("stopped", {"index": 3, "position": 0})
        assert b.next()
        prov.go.set()
        _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and fake.track == 4
              and not any(u.endswith("/stream.raw") for u in fake.playlist) and _says_playing(mgr, 4),
              timeout=15)
        st = mgr._latest_status
        _observed("L11-stop-then-next", stopped=stopped.get("resume"), hqplayer=(fake.state, fake.track),
                  status=(st.get("state"), st.get("track_index"), st.get("source")))
        assert fake.track == 4 and st.get("source") != "external"
    finally:
        prov.go.set()
        b.shutdown()
        roon.close()


def test_next_previous_or_a_seek_once_roon_stopped_an_hqplayer_it_took_idle_is_refused(fake, listens,
                                                                                      monkeypatch):
    """Roon took an idle HQPlayer — no spot — and stopped: its playlist
    rests in HQPlayer with nothing of ours to count from. Next, Previous and
    a Seek are refused in words and nothing is sent, as while it plays
    (ROON-COEX L11) — never HQPlayer's own, which moves Roon's playlist."""
    mgr, b, roon = _roon_holds_an_idle_hqplayer(fake, monkeypatch)
    try:
        roon.stop()
        k = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.STOPPED) and _statuses(fake, k) >= 3, limit=10)
        n = _mark(fake, roon)
        refused = (b.next(), b.previous(), b.seek(30))
        words = b.refusal()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        _observed("L11-roon-stopped-idle", refused=refused, mirror=b._mirror,
                  node_commands=_node_commands(fake, n, roon))
        # nothing plays there now: the words say what it holds, not that it plays
        assert refused == (False, False, False) and "holds a playlist from elsewhere" in words
        assert _node_commands(fake, n, roon) == [] and fake.playlist[0].endswith("/stream.raw")
    finally:
        b.shutdown()
        roon.close()


def _one_stream_on_hqplayer(fake, monkeypatch):
    """HQPlayer plays a queue of ONE streamed slot (a phantom track played
    alone), its listen running."""
    from playback import manager as manager_mod
    from playback.manager import PlaybackManager
    from streaming import service as streaming_service
    from streaming.base import TrackQuery
    proxy = streaming_service.get_proxy()
    prov = _GatedStream()
    toks = _mint_all(proxy, [(TrackQuery(artist="Artist", title="Stream 1", album="Album", duration=300.0,
                                            track_id="stream-1"), [(prov, None)])])
    assert proxy.wait_ready(toks[0], timeout=5).audio is not None
    mgr = PlaybackManager()
    mgr.queue.replace([QueueItem(track_id="stream-1", media_file_id=None, source={"kind": "proxy", "token": toks[0]},
                                 title="Stream 1", artist="Artist", album="Album", duration_seconds=300.0,
                                 preview=True, provider="stub")])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    assert b.select(1)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing" and mgr._latest_status.get("track_index") == 1
                 and tracker._play_session is not None and tracker._play_session.max_position >= 3, timeout=15)
    return mgr, b


@pytest.mark.parametrize("roon_does", ["its refused start", "its stream, then its stop"])
def test_roons_one_entry_against_a_one_slot_streamed_queue_is_no_mirror_of_ours(fake, listens, monkeypatch,
                                                                                roon_does):
    """A queue of one streamed slot, and Roon's one entry in HQPlayer's
    playlist: a stream slot's token is re-minted, so its value is never
    compared — but an entry the node never handed there is no mirror of ours
    (it was read as the queue's, in step). Roon's start HQPlayer refuses
    leaves the spot (F7); its stream played and stopped, the node's Play
    takes the queue afresh — never HQPlayer's own Play, nor a SelectTrack and
    a Seek into Roon's playlist (D3)."""
    fake.raw_streams = "uri"
    if roon_does == "its refused start":
        fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _one_stream_on_hqplayer(fake, monkeypatch)
    try:
        roon.play_track()
        if roon_does == "its refused start":
            for _ in range(6):
                roon.play_again()
                playback_clocks.passes(0.15)
        assert _wait(lambda: mgr._latest_status.get("resume") is not None, timeout=10)
        if roon_does != "its refused start":
            roon.stop()
        k = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.STOPPED) and _statuses(fake, k) >= 3, limit=10)
        assert b._mirror in ("drift", "lost") and mgr._latest_status.get("resume", {}).get("index") == 1
        fake.refuse_play.clear()
        n = _mark(fake, roon)
        assert b.play()
        _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and not any(u.endswith("/stream.raw") for u in fake.playlist),
              timeout=15)
        sent = _node_commands(fake, n, roon)
        _observed("one-stream", roon_does=roon_does, sent=sent, playlist=fake.playlist)
        assert "PlaylistClear" in sent or any(a.get("clear") == "1" for c, a in fake.commands[n[0]:]
                                               if c == "PlaylistAdd")
        assert not any(u.endswith("/stream.raw") for u in fake.playlist) and fake.state == PLAYING
    finally:
        b.shutdown()
        roon.close()


def test_a_drifted_playlist_of_the_nodes_own_is_no_other_apps(fake, listens, monkeypatch):
    """The node's own playlist drifted — an entry removed in HQPlayer's own
    window, nothing of another's in it — and HQPlayer played its last entry
    out, resting on no entry: Previous, Next and a Seek are never refused as
    another app's (no app is); L11's refusal is for another controller's
    playlist alone."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    from playback import manager as manager_mod
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    other = FakeRoon(fake.port, fake.world.clock)
    try:
        assert b.select(2)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 2 and fake.state == PLAYING and not _mid_start(fake))
        other._send('<PlaylistRemove index="3"/>')            # an edit in HQPlayer's own window
        assert _wait(lambda: b._mirror == "drift", timeout=10)
        fake.end_now()
        k = len(fake.commands)
        _read_on(fake, lambda: fake.state == int(PlaybackState.STOPPED) and _statuses(fake, k) >= 3, limit=10)
        words = []
        for press in (b.previous, b.next, lambda: b.seek(20)):
            press()
            words.append(b.refusal())
        assert not b._edited and not any("another app" in w for w in words), words
    finally:
        b.shutdown()
        other.close()


def test_hqplayers_own_end_of_the_queue_read_short_of_its_last_seconds_writes_the_listen(fake, listens,
                                                                                       monkeypatch):
    """The node plays the queue's last slot; HQPlayer ends it by itself with
    the last reading not in its last seconds (a short entry whose Status kept
    the position, a poll backed off): its take moved with no command of the
    node's, read as the node's own playlist — HQPlayer's own end, no one's
    Stop: the listen is written, never held."""
    from playback import manager as manager_mod
    writes, lastfm = listens
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(3)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3
                     and tracker._play_session is not None and tracker._play_session.max_position >= 5)
        fake.end_now()
        _wait(lambda: fake.state == int(PlaybackState.STOPPED), timeout=5)
        k = len(fake.commands)
        _read_on(fake, lambda: _rows(writes) or _statuses(fake, k) >= 8, limit=20)
        assert [p["tid"] for p in _rows(writes)] == ["track-3"] and tracker._play_session is None
    finally:
        b.shutdown()


def _idle_node(fake, monkeypatch, n=3):
    from playback import manager as manager_mod
    mgr = _album(n)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    return mgr, _attach(mgr)


@pytest.mark.parametrize("start", ["a tap's first tick", "a tap, its filter starting", "HQPlayer's own advance"])
def test_a_takeover_in_a_starts_first_seconds_leaves_the_spot_there(fake, listens, monkeypatch, start):
    """D3.2 from a start's first seconds, its position not yet moved — the
    first tick of a tap, a filter starting (the position standing for
    seconds), HQPlayer's own advance onto slot 2: Roon's takeover cuts that
    listen there all the same — the spot at slot 2, and the node's Play takes
    HQPlayer back at slot 2, never the queue's head again."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _idle_node(fake, monkeypatch)
    try:
        if start == "HQPlayer's own advance":
            assert b.select(1)
            assert _wait(lambda: mgr._latest_status.get("track_index") == 1
                         and (mgr._latest_status.get("position") or 0) >= 3, timeout=10)
            fake.advance_lag_polls = 4
            fake.end_now()
        else:
            fake.start_polls = 0 if start == "a tap's first tick" else 4
            assert b.select(2)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 2, timeout=15)
        # Where HQPlayer was as Roon's Stop took it: the fake's position moves
        # a second at each Status read, and a stall of the host lets one more
        # read of slot 2 in before Roon's Stop lands (B-526)
        taken = []
        dispatch = fake._dispatch

        def at_roons_stop(command, attrs):
            if command == "Stop" and not taken:
                taken.append(fake.position)
            return dispatch(command, attrs)
        monkeypatch.setattr(fake, "_dispatch", at_roons_stop)
        roon.play_track()
        assert _wait(lambda: mgr._latest_status.get("source") == "external", timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=10)
        spot = mgr._latest_status.get("resume")
        assert spot is not None and spot["index"] == 2 and spot["position"] <= taken[0], (spot, taken)
        assert b.play()
        _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING, timeout=15)
        assert fake.track == 2
    finally:
        b.shutdown()
        roon.close()


def test_p7_the_refusal_of_roons_track_is_said_beside_the_spot_in_the_nodes_words(fake, listens, monkeypatch,
                                                                                  tmp_path):
    """P7 (ROON-COEX §6.1, answer (a)): at F7's verdict — HQPlayer stopped on
    Roon's track it refused — the node reads HQPlayer's log once: the
    refusal it names is said beside the takeover's spot in the node's words,
    and kept as an attempt of its own whose sheet carries HQPlayer's own
    line; never one of the node's plays. The node sends nothing."""
    from config import settings
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><log enabled="1"/></hqplayer>')
    (tmp_path / "HQPlayer6Desktop.log").write_text("& 2026/11/02 18:00:00 No suitable output rate for 96000, stop\n")
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        _wait(lambda: _refused_said(mgr._latest_status), timeout=10)
        st = mgr._latest_status
        _observed("P7", status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume",
                                                          "output_event", "diagnosis")},
                  node_commands=_node_commands(fake, n, roon))
        assert _refused_said(st) == "no output rate for 96 kHz in its output family"
        assert (st["state"], st["resume"]["index"], st.get("source")) == ("stopped", 2, None)
        assert st["diagnosis"]["track_id"] is None         # Now Playing offers it over any track
        att = diag.find(st["diagnosis"]["id"])
        assert (att.intent, att.verdict["code"]) == ("other", "other_refused")
        assert any("No suitable output rate for 96000" in line for line in att.hqp_log["lines"])
        assert diag.failing_run() is None and _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


def test_f7_under_a_tail_mirror_is_another_controllers_playlist(fake, listens, monkeypatch):
    """HQPlayer holds an entry of its own before the one it plays (a tail
    mirror); Roon takes over with a stream HQPlayer refuses (F7): an entry
    of another controller's makes the playlist drift, never a tail that
    holds — so Next there takes HQPlayer back (L11), never only moves the
    spot."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _idle_node(fake, monkeypatch, n=4)
    try:
        assert b.select(2)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 2
                     and (mgr._latest_status.get("position") or 0) >= 3, timeout=10)
        with fake._lock:
            fake.playlist.insert(1, "file:///E:/Music/X/09.flac")
            fake.track += 1
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        assert _wait(lambda: b._mirror == "tail", timeout=5), b._mirror
        fake.end_now()
        assert _wait(lambda: mgr._latest_status.get("track_id") == "track-3"
                     and mgr._latest_status.get("state") == "playing"
                     and (mgr._latest_status.get("position") or 0) >= 3, timeout=15)
        fake.refuse_play.add("stream.raw")
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: mgr._latest_status.get("resume") is not None, timeout=10)
        assert b._mirror == "drift"
        fake.refuse_play.clear()
        assert b.next()
        _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and not any(u.endswith("/stream.raw") for u in fake.playlist),
              timeout=15)
        assert not any(u.endswith("/stream.raw") for u in fake.playlist) and fake.state == PLAYING
    finally:
        b.shutdown()
        roon.close()


def test_a_uri_slot_of_the_nodes_own_is_its_mirror_in_a_new_attachment(fake):
    """A queue holding a "uri" slot (adopted from HQPlayer's playlist, a file
    re-bound after it left the library), HQPlayer's playlist exactly the
    queue, judged by an attachment that handed nothing yet (a backend
    restart): the slot's URI is its identity, never re-minted — in step."""
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1),
               QueueItem(track_id=None, media_file_id=None, source={"kind": "uri", "uri": "file:///D:/Other/x.flac"},
                         title="x"),
               _item("E:/Music/A/03.flac", 3)])
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    b._mirror = "lost"
    playlist = [{"uri": "file:///E:/Music/A/01.flac"}, {"uri": "file:///D:/Other/x.flac"},
                {"uri": "file:///E:/Music/A/03.flac"}]
    assert b._judge_mirror(playlist, _st(PlaybackState.PLAYING, 1, 30.0, uri=playlist[0]["uri"], serial=3),
                           expect=b._mirror_moves)
    assert b._mirror == "step" and not b._edited


def test_a_stream_of_the_nodes_own_is_its_mirror_before_the_media_proxy_started(fake, monkeypatch):
    """A boot: HQPlayer attached before the media proxy starts, playing the
    node's own phantom stream (a token of the session before). Its address
    is the node's own — the port the proxy is configured to serve on — so
    the playlist is the queue's mirror, no edit of another's; never read
    as another app playing (L11 then sent the node's Pause nothing)."""
    from config import settings
    from streaming import service as streaming_service
    proxy = streaming_service.get_proxy()
    monkeypatch.setattr(settings, "media_proxy_port", proxy.port)
    q = CanonicalQueue()
    q.replace([_item("E:/Music/A/01.flac", 1),
               QueueItem(track_id="stream-2", media_file_id=None, source={"kind": "proxy", "token": "earlier"},
                         title="s", preview=True)])
    b = hb.HqpBackend(emit=lambda *_: None, queue=q)
    b._mirror = "lost"
    from streaming.proxy import stream_url
    url = stream_url(proxy.url_for("earlier", host=b._url_host))
    monkeypatch.setattr(streaming_service, "_proxy", None)
    playlist = [{"uri": "file:///E:/Music/A/01.flac"}, {"uri": url}]
    assert b._judge_mirror(playlist, _st(PlaybackState.PLAYING, 1, 30.0, uri=playlist[0]["uri"], serial=3),
                           expect=b._mirror_moves)
    assert b._mirror == "step" and not b._edited
    # ...and one handed before the stream contract (a playlist HQPlayer kept from
    # an earlier release) is the node's own all the same — no other app's
    # edit — and no mirror: HQPlayer would be told its length, so the queue
    # is handed again at the next press
    b._mirror = "lost"
    older = [playlist[0], {"uri": proxy.url_for("earlier", host=b._url_host)}]
    b._judge_mirror(older, _st(PlaybackState.PLAYING, 1, 30.0, uri=older[0]["uri"], serial=3),
                    expect=b._mirror_moves)
    assert b._mirror != "step" and not b._edited


def test_f6_on_a_renderer_a_takeover_taken_back_is_one_listen(tmp_path, proxy, renderers, manager, heard,
                                                              quality):
    """F6 on a renderer: another controller's URI takes it from the node's
    listen of slot 1 (D5) — held, nothing written while it plays on; the
    node's Play loads our URI at the spot and the same listen goes on: one
    row, one now-playing."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    _playing_at(manager, r, 1)
    assert manager.backend().seek(25)
    _playing_at(manager, r, 26)
    r.taken_by_another("playing")
    wait_for(lambda: manager.latest_status.get("source") == "external", timeout=5, what="external")
    r.stage.reads(3)
    assert listened == [], "held: a takeover is a pause"
    assert manager.backend().play()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri
                and manager.latest_status.get("state") == "playing", seconds=10, what="taken back")
    _playing_at(manager, r, 30)
    assert manager.backend().stop()
    wait_for(lambda: listened, timeout=10, what="the listen written")
    _observed("F6-renderer", listened=listened, lastfm=lastfm)
    assert [t for t, _ in listened] == ["00000000-0000-0000-0000-000000000001"]
    assert lastfm.count(("update_now_playing", "Track 1")) == 1


def test_p1_a_reconnect_inside_roons_cycle_sends_its_playlist_nothing(fake, listens, monkeypatch):
    """P1 (the heavy A1's question, ROON-COEX §6.1; the design session's
    answer (a) of 2026-11-09): Roon's start stands between its add and its
    Play while HQPlayer answers nothing past the node's client timeout (a
    heavy engine's Stop). The node reconnects and reads a stopped HQPlayer
    holding Roon's stream: that is another controller's playlist, not a
    restart — drift, the node sends it nothing, and Roon's Play plays
    Roon's stream."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        uri = roon.start_before_its_play()
        fake.silence(6.0)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=30)
        roon.play_again()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        _observed("P1", node_commands=_node_commands(fake, n, roon), playlist=fake.playlist[:3],
                  hqplayer=(fake.state, fake.track), mirror=b._mirror)
        assert _node_commands(fake, n, roon) == [] and b._mirror == "drift"
        assert fake.playlist == [uri] and fake.state == PLAYING
    finally:
        b.shutdown()
        roon.close()


def test_p1_an_add_owed_through_the_silence_sends_roons_playlist_nothing(fake, listens, monkeypatch):
    """P1 with the person's append in the silence: its add outlasts the
    client's wait — owed, the mirror lost to it, a reconverge due — and
    HQPlayer carries it out after the silence into Roon's playlist. The
    return reads Roon's entry there: drift all the same, the reconverge
    given up, nothing sent past that add — and Roon's Play plays Roon's
    stream."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        n = _mark(fake, roon)
        uri = roon.start_before_its_play()
        fake.silence(8.0)
        monkeypatch.setattr(b._link.client, "timeout", 1.0)        # the add's wait (5 s live)
        added = []
        t = threading.Thread(target=lambda: added.append(mgr.append([_item("E:/Music/S/later.flac", 9)])),
                             daemon=True)
        t.start()
        t.join(20)
        assert (b._mirror, b._reconverge_due) == ("lost", "loss")
        monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 5, limit=40)
        roon.play_again()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        _observed("P1-owed", added=added, node_commands=_node_commands(fake, n, roon), playlist=fake.playlist[:6],
                  hqplayer=(fake.state, fake.track), mirror=b._mirror)
        assert _node_commands(fake, n, roon) == ["PlaylistAdd"], "the node wrote over Roon's playlist"
        assert b._mirror == "drift" and not b._reconverge_due
        assert fake.playlist[0] == uri and fake.state == PLAYING and fake.track == 1
    finally:
        b.shutdown()
        roon.close()


def _an_owed_add(fake, mgr, b, monkeypatch) -> threading.Event:
    """The person's append goes to a file HQPlayer opens first (a drive
    spinning up): the add owed, the mirror lost to it, a reconverge due —
    HQPlayer answering the rest meanwhile, no silence, no return. Returns
    the gate that lets HQPlayer carry the add out."""
    go = threading.Event()
    fake.probe_holds["S/later.flac"] = go
    monkeypatch.setattr(b._link.client, "timeout", 0.4)        # the add's wait (5 s live)
    assert mgr.append([_item("E:/Music/S/later.flac", 9)]) == 1
    assert _wait(lambda: b._link.owed is not None and b._mirror == "lost", 10), b._mirror
    assert b._reconverge_due
    monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
    return go


def _stopped_by_him(mgr, b):
    """The track that plays stays in the queue: stopped, every slot may go."""
    assert b.stop()
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped", 10)


@pytest.mark.parametrize("emptied", [False, True])
def test_p1_an_owed_add_answered_into_roons_playlist_sends_it_nothing(fake, listens, monkeypatch, emptied):
    """P1's binding with no reconnect at all (review round 2 of the answers):
    the add HQPlayer owed lands behind Roon's stream, and the reconverge that
    answer brings reads Roon's playlist — stopped on an entry the node never
    gave, the queue's slots gone from it: nothing is written over it, and
    Roon's Play plays Roon's stream. So too with the queue emptied while the
    add was owed (every slot removed: the queue's alone), no slot of ours to
    look for — never a clear of HQPlayer's playlist under Roon's Play."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        go = _an_owed_add(fake, mgr, b, monkeypatch)
        if emptied:
            _stopped_by_him(mgr, b)
            while mgr.queue.snapshot():
                assert mgr.remove(1)
        n = _mark(fake, roon)
        uri = roon.start_before_its_play()                         # Stop, Clear, its stream's add
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        go.set()                                                   # the drive is up: the add lands
        assert _wait(lambda: b._link.owed is None, 10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=20)
        roon.play_again()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        _observed("P1-owed-add", emptied=emptied, node_commands=_node_commands(fake, n, roon),
                  playlist=fake.playlist[:6], hqplayer=(fake.state, fake.track), mirror=b._mirror)
        assert _node_commands(fake, n, roon) == ["PlaylistAdd"], "the node wrote over Roon's playlist"
        assert b._mirror == "drift"
        assert fake.playlist[0] == uri and fake.state == PLAYING and fake.track == 1
    finally:
        b.shutdown()
        roon.close()


def test_p1_an_owed_add_that_is_all_the_queue_holds_sends_roons_playlist_nothing(fake, listens, monkeypatch):
    """The owed add is all the queue holds (the album removed while it was
    owed: the queue's alone); HQPlayer carries it out behind Roon's stream,
    and the reconverge reads Roon's playlist, stopped — the one slot of the
    queue present in it. By content alone that is a tail mirror's playlist;
    the mirror was lost from in step, so it is another controller's:
    nothing is written over it, and Roon's Play plays Roon's stream."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        go = _an_owed_add(fake, mgr, b, monkeypatch)
        _stopped_by_him(mgr, b)
        for _ in range(3):
            assert mgr.remove(1)
        assert [it.track_id for it in mgr.queue.snapshot()] == ["track-9"]
        n = _mark(fake, roon)
        uri = roon.start_before_its_play()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        go.set()
        assert _wait(lambda: b._link.owed is None, 10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=20)
        roon.play_again()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        _observed("P1-owed-whole-queue", node_commands=_node_commands(fake, n, roon),
                  playlist=fake.playlist[:6], hqplayer=(fake.state, fake.track), mirror=b._mirror)
        assert _node_commands(fake, n, roon) == ["PlaylistAdd"], "the node wrote over Roon's playlist"
        assert fake.playlist[0] == uri and fake.state == PLAYING and fake.track == 1
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("word", ["append", "replace", "radio"])
def test_p1_the_persons_words_for_the_queue_while_hqplayer_rests_on_roons_stream_send_it_nothing(
        fake, listens, monkeypatch, word):
    """P1's drift: a reconnect read a stopped HQPlayer holding Roon's stream,
    its Play still to come. The person's words for the queue then — an
    append, a new queue put together without play, the radio's clear — are
    the queue's alone, as while Roon plays: nothing goes into Roon's
    playlist, and Roon's Play plays its stream — never our track inside
    Roon's session."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        uri = roon.start_before_its_play()
        fake.silence(6.0)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=30)
        assert b._mirror == "drift" and fake.playlist == [uri] and fake.state == int(PlaybackState.STOPPED)
        n = _mark(fake, roon)
        if word == "append":
            assert mgr.append([_item("E:/Music/B/09.flac", 9)]) == 1
        elif word == "replace":
            mgr.replace_queue([_item("E:/Music/C/01.flac", 21), _item("E:/Music/C/02.flac", 22)], play=False)
        else:
            mgr.clear_for_radio(lambda: None, station=lambda: None)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        sent, held = _node_commands(fake, n, roon), list(fake.playlist)
        roon.play_again()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        _observed("P1-rests", word=word, node_commands=sent, playlist=[u[-24:] for u in held],
                  hqplayer=(fake.state, fake.track))
        assert sent == [] and held == [uri], "the node wrote into Roon's playlist"
        assert fake.playlist == [uri] and fake.state == PLAYING and fake.track == 1
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("hq5", [False, True])
def test_p1_an_empty_playlist_read_at_a_return_inside_roons_cycle(fake, listens, monkeypatch, hq5):
    """The evening's note 1 (ROON-COEX §6.1): Roon's start stands between its
    Clear and its add — HQPlayer opening Roon's stream first, answering
    others meanwhile — when a silence ends, and the return reads an EMPTY
    playlist. On HQPlayer 6 its take counts on from the one read before the
    silence: no restart, drift, nothing sent — Roon's Play plays Roon's
    stream. HQPlayer 5, which names no take, drifts the same since
    2026-12-10 (SUITE-FLAKES-2, B-338): the silence was answers late on the
    connections it kept, and a kept connection is evidence of no restart.
    Its old reading — a restart, the queue in before Roon's add — is
    replaced."""
    fake.raw_streams = "uri"
    if hq5:
        fake.track_serial = None
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        go = threading.Event()
        fake.probe_holds["stream.raw"] = go                      # HQPlayer opens Roon's stream first
        roon.sock.settimeout(60)                                 # Roon waits for its add's answer meanwhile
        n = _mark(fake, roon)
        started = []
        t = threading.Thread(target=lambda: started.append(roon.start_before_its_play()), daemon=True,
                             name="roon-start")
        fake.world.parked.add("roon-start")
        t.start()                                                # Stop, Clear, its add (held)
        assert _wait(lambda: fake.playlist == [] and any(c == "PlaylistAdd" for _, c in fake.arrivals[-3:]), 10)
        fake.silence(6.0)                                        # the node's client times out meanwhile
        k = len(fake.commands)
        # Waited for, not given: the silence and the client's timeouts are real seconds
        _wait(lambda: _statuses(fake, k) >= 4, timeout=30)              # the return and its canary
        fake.world.rest()                                        # ...and what the node does about them, done
        go.set()
        t.join(10)
        uri = started[0]
        roon.play_again()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        sent = _node_commands(fake, n, roon)
        _observed("P1-empty-return", hq5=hq5, node_commands=sent, playlist=[u[-24:] for u in fake.playlist],
                  hqplayer=(fake.state, fake.track), mirror=b._mirror)
        assert sent == [] and b._mirror == "drift", "the node wrote into Roon's cycle"
        assert fake.playlist == [uri] and fake.state == PLAYING and fake.track == 1
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("owed", [False, True])
def test_p1_a_persons_play_after_the_drift_takes_hqplayer_back(fake, listens, monkeypatch, owed):
    """D3 after P1's drift — and after a lost mirror's drift: Roon's Play
    plays its stream; then the person's Play in the node takes HQPlayer
    back, the queue handed over, an entry of ours playing."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.start_before_its_play()
        fake.silence(8.0 if owed else 6.0)
        if owed:
            monkeypatch.setattr(b._link.client, "timeout", 1.0)
            t = threading.Thread(target=lambda: mgr.append([_item("E:/Music/S/later.flac", 9)]), daemon=True)
            t.start()
            t.join(20)
            monkeypatch.setattr(b._link.client, "timeout", hl.COMMAND_WAIT_S)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 5, limit=40)
        roon.play_again()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        assert b._mirror == "drift" and fake.state == PLAYING and fake.playlist[0].endswith("stream.raw")
        assert b.play()
        assert _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and 1 <= fake.track <= len(fake.playlist)
                     and fake.playlist[fake.track - 1].startswith("file:///E:/Music/"), 15), \
            (fake.state, fake.track, fake.playlist)
    finally:
        b.shutdown()
        roon.close()


def test_p1_a_tail_mirror_through_a_silence_stays_a_tail(fake, output, monkeypatch):
    """A tail mirror over an entry of HQPlayer's own before ours, HQPlayer
    playing our slot 1: a silence past the client's timeout (a heavy build)
    is no other controller's playlist — HQPlayer's own entries before the
    one it reads are a tail's — so the tail stays the node's, and a play
    next reaches HQPlayer behind the entry it reads."""
    mgr, b = output
    with fake._lock:
        fake.playlist.insert(0, "file:///E:/Other/x.flac")       # the person's, in HQPlayer's own window
        fake.track += 1
    b._move_mirror("tail")
    _polls(fake, 2)
    assert b._mirror == "tail"
    fake.silence(6.0)
    k = len(fake.commands)
    _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=30)
    _polls(fake, 2)
    after = b._mirror
    assert mgr.append([_item("E:/Music/B/09.flac", 19)], "next") == 1
    _polls(fake, 2)
    _observed("P1-tail", after=after, playlist=list(fake.playlist), track=fake.track)
    assert after == "tail"
    assert any("B/09.flac" in u for u in fake.playlist), "the play next never reached HQPlayer"


@pytest.mark.parametrize("press, slot", [("next", 2), ("previous", 1)])
def test_l11_on_a_renderer_next_and_previous_at_the_takeovers_spot_load_their_slot(tmp_path, proxy, renderers, nodes,
                                                                                   quality, press, slot):
    """L11 on a renderer: Next and Previous at the spot another controller's
    takeover left load their slot and play it — the renderer taken back."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: _said_spot(n.last) is not None, timeout=5, what="the spot")
    assert getattr(n.backend, press)()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing"
                and n.last.queue_index == slot, seconds=10, what=f"slot {slot} playing")
    assert n.last.extra.get("source") != "external"


def test_l11_on_a_renderer_next_or_previous_with_no_spot_is_refused_in_words(tmp_path, proxy, renderers, nodes,
                                                                            quality):
    """L11, as on HQPlayer: another controller took a renderer the node had
    stopped — no listen cut, no slot of ours to count from — so Next and
    Previous are refused in words and nothing is sent; Play takes it back."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    assert n.backend.stop()
    wait_for(lambda: n.last.state == "stopped" and r.state == "STOPPED", timeout=5, what="stopped")
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    mark = len(r.calls)
    assert not n.backend.next() and not n.backend.previous()
    assert "another app is playing through" in n.backend.refusal() and _sent(r, mark) == []


def test_b_a_pause_while_a_take_back_waits_for_its_stream_ends_the_wait_and_sends_nothing(tmp_path, proxy,
                                                                                         renderers, nodes, quality):
    """Another controller holds the renderer, the spot standing; the person
    taps slot 2, whose stream is on its way (the take-back waits), then
    presses Pause: the wait ends — nothing is sent, the waiting slot and its
    second the spot — and the stream's landing loads nothing."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: _said_spot(n.last) is not None, timeout=5, what="the spot")
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, what="the take-back waiting")
    r.stage.rest()                  # the wait's own disarm of what it had armed next is answered
    mark = len(r.calls)
    assert n.backend.pause()
    st = n.last
    waiting.play = streamed(proxy, 2, cover_url="").source
    n.backend.slot_ready(2)
    r.stage.reads(2)
    _observed("B-pause-waiting-take-back", status=(st.state, st.queue_index, _said_spot(st)),
              node_sent=_sent(r, mark), renderer=r.uri[-24:])
    assert _sent(r, mark) == [] and "raat://" in r.uri
    assert (st.state, st.queue_index, st.extra.get("source"), _said_spot(st)) == (
        "stopped", 2, "external", {"index": 2, "position": 0.0})


def test_b_next_at_the_last_slot_under_another_controller_keeps_the_held_listen(tmp_path, proxy, renderers,
                                                                                manager, heard, quality):
    """A renderer: the node plays the last slot past its scrobble line;
    another controller takes it, the listen held. Next has no slot after
    it: the spot stays and nothing is sent — the held listen goes on, and
    the take-back at the spot is the same listen: one row, one now-playing,
    one scrobble."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    _playing_at(manager, r, 1)
    assert manager.backend().select(2)
    plays_until(r, lambda: manager.latest_status.get("state") == "playing"
                and manager.latest_status.get("track_index") == 2, seconds=10, what="slot 2")
    assert manager.backend().seek(33)
    _playing_at(manager, r, 34)
    r.taken_by_another("playing")
    wait_for(lambda: manager.latest_status.get("source") == "external", timeout=5, what="external")
    spot = manager.latest_status.get("resume")
    t2 = "00000000-0000-0000-0000-000000000002"
    mark = len(r.calls)
    assert manager.backend().next() is None             # the queue's end: nothing sent
    r.stage.reads(2)
    assert _sent(r, mark) == [] and manager.latest_status.get("resume") == spot
    assert [t for t, _ in listened if t == t2] == []
    assert manager.backend().play()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri
                and manager.latest_status.get("state") == "playing", seconds=10, what="taken back")
    _playing_at(manager, r, 38)
    assert manager.backend().stop()
    wait_for(lambda: any(t == t2 for t, _ in listened), timeout=10, what="the listen written")
    _observed("B-next-at-the-end", spot=spot, listened=listened, lastfm=lastfm)
    assert [t for t, _ in listened if t == t2] == [t2]
    assert lastfm.count(("update_now_playing", "Track 2")) == 1
    assert lastfm.count(("scrobble", "Track 2")) == 1


@pytest.mark.parametrize("word", ["stop", "pause"])
def test_b_a_stop_or_a_pause_during_the_take_back_load_ends_it_and_sends_the_renderer_nothing(
        tmp_path, proxy, renderers, nodes, quality, monkeypatch, word):
    """Another controller holds the renderer, the spot standing; the person
    presses Play — the take-back loads, its stream still being readied —
    then Stop or Pause before our URI is handed over: the load ends there,
    nothing sent, the renderer the other controller's still, the spot and
    the held listen as they were."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("taken") and _said_spot(n.last) is not None, timeout=5,
             what="the spot")
    spot = _said_spot(n.last)
    gate = _gated_serve(n, monkeypatch)
    mark = len(r.calls)
    assert n.backend.play()
    wait_for(lambda: n.last.state == "loading", timeout=5, what="the take-back loading")
    loading = n.last
    assert getattr(n.backend, word)()
    said = n.last
    gate.set()
    r.stage.reads(2)
    _observed("B-word-during-take-back", word=word, node_sent=_sent(r, mark), renderer=r.uri[-24:],
              statuses=[(s_.state, s_.extra.get("source"), _said_spot(s_), s_.extra.get("taken"))
                        for s_ in (loading, said, n.last)])
    assert loading.extra.get("taken") and _sent(r, mark) == [] and "raat://" in r.uri
    for st in (said, n.last):
        assert (st.state, st.extra.get("source"), _said_spot(st), st.extra.get("taken")) == (
            "stopped", "external", spot, True)


def test_b_a_takeover_of_the_stopped_renderer_after_a_take_back_holds_nothing(tmp_path, proxy, renderers,
                                                                              nodes, quality):
    """The take-back hands the renderer our URI: the cut listen is ours
    again, the hold over. The node stops; another controller takes the
    stopped renderer: no listen was cut — no spot, nothing held."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("taken"), timeout=5, what="the hold")
    assert n.backend.play()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing",
                seconds=10, what="taken back")
    assert not n.last.extra.get("taken")
    assert n.backend.stop()
    wait_for(lambda: n.last.state == "stopped" and r.state == "STOPPED", timeout=5, what="stopped")
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    r.stage.reads(1)
    assert _said_spot(n.last) is None and not n.last.extra.get("taken")


def test_b_the_kanns_pause_under_raat_is_said_as_the_renderers(tmp_path, proxy, renderers, manager, heard, quality):
    """The KANN under Roon's RAAT says our URI paused at its second (B1): the
    node cannot see RAAT and keeps "paused", the renderer's word — said as
    the renderer's (`paused_on_device`: "Paused on ‹renderer›"), so the
    person knows it was not Sautium, and sending it nothing; the node's own
    Pause is said plainly. Play resumes our track: the same listen."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    _playing_at(manager, r, 1)
    assert manager.backend().pause()
    wait_for(lambda: manager.latest_status.get("state") == "paused" and r.state == "PAUSED_PLAYBACK",
             timeout=5, what="our pause")
    ours = dict(manager.latest_status)
    assert manager.backend().play()
    _playing_at(manager, r, 3)
    mark = len(r.calls)
    r.taken_by_another("paused")
    wait_for(lambda: manager.latest_status.get("state") == "paused", timeout=5, what="the renderer's pause")
    theirs = dict(manager.latest_status)
    assert manager.backend().play()
    plays_until(r, lambda: r.state == "PLAYING" and manager.latest_status.get("state") == "playing", seconds=10,
                what="resumed")
    _observed("B-paused-on-device", ours=ours.get("paused_on_device"), theirs=theirs.get("paused_on_device"),
              node_sent=_sent(r, mark), listened=listened)
    assert not ours.get("paused_on_device") and theirs.get("paused_on_device") is True
    assert theirs.get("source") is None and _sent(r, mark) == ["Play"]
    assert not manager.latest_status.get("paused_on_device") and listened == []
    assert lastfm.count(("update_now_playing", "Track 1")) == 1


def _gated_serve(n, monkeypatch):
    """The node's stream for a load waits on the returned gate (a slow
    fetch): held by the test, so the stage is at rest with the load there."""
    gate = threading.Event()
    ready = n.backend._serve_ready
    stage = playback_clocks.stage(monkeypatch)

    async def slow(item, url, *, front):
        with stage.held(gate):
            await asyncio.get_running_loop().run_in_executor(None, gate.wait, 10)
        return await ready(item, url, front=front)
    monkeypatch.setattr(n.backend, "_serve_ready", slow)
    return gate


def _cut_at_slot_2(tmp_path, renderers, nodes, count=3):
    r = renderers()
    q = CanonicalQueue()
    tracks = [track(tmp_path, i, seconds=60.0) for i in range(1, count + 1)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(2)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 2 and n.last.position >= 3,
                what="slot 2 playing")
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("taken") and (_said_spot(n.last) or {}).get("index") == 2,
             timeout=5, what="the spot")
    return r, n, q, tracks, dict(_said_spot(n.last))


def test_b_a_stop_during_a_take_back_load_says_the_spot_where_its_track_stands_now(tmp_path, proxy, renderers,
                                                                                   nodes, quality, monkeypatch):
    """The spot is slot 2's track at its second; the person taps slot 3 (its
    stream readied slowly), removes slot 1 meanwhile, then presses Stop: the
    spot is the cut track's, at its slot as the queue stands — slot 1 now,
    never the number it had (Track 3's now) — and Play loads it there."""
    r, n, q, (t1, t2, t3), spot = _cut_at_slot_2(tmp_path, renderers, nodes)
    gate = _gated_serve(n, monkeypatch)
    assert n.backend.select(3)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 3, timeout=5, what="loading slot 3")
    assert q.remove(1) is t1
    n.backend.queue_changed("remove")
    wait_for(lambda: n.last.queue_index == 2, timeout=5, what="the load's slot following its track")
    assert n.backend.stop()
    said = n.last
    gate.set()
    r.stage.reads(2)
    assert (said.state, said.extra.get("source"), _said_spot(said)) == (
        "stopped", "external", {"index": 1, "position": spot["position"]})
    assert _said_spot(n.last) == _said_spot(said) and "raat://" in r.uri
    assert n.backend.play()
    wait_for(lambda: r.state == "PLAYING" and "raat://" not in r.uri, timeout=10, what="taken back")
    assert "Track 2" in r.meta


def test_b_a_queue_edit_during_the_take_back_load_names_the_loaded_tracks_slot(tmp_path, proxy, renderers, nodes,
                                                                               quality, monkeypatch):
    """A queue edit while the take-back's load is on its way moves the slot it
    names with the loaded track — never back to the cut track's: once it
    plays, the status names the track the renderer plays."""
    r, n, q, tracks, spot = _cut_at_slot_2(tmp_path, renderers, nodes, count=4)
    gate = _gated_serve(n, monkeypatch)
    assert n.backend.select(4)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 4, timeout=5, what="loading slot 4")
    assert q.remove(1) is tracks[0]
    n.backend.queue_changed("remove")
    gate.set()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing",
                seconds=10, what="playing")
    r.stage.reads(1)
    assert "Track 4" in r.meta and q.item_at(n.last.queue_index) is tracks[3]


def test_b_a_new_queue_played_under_another_controller_leaves_the_old_spot_behind(tmp_path, proxy, renderers,
                                                                                  nodes, quality, monkeypatch):
    """Another controller cut slot 1 of the old queue at its second; the person
    starts a new queue (replace, play) and presses Stop while its first
    stream is readied: no spot is left — the old one went with its queue —
    and Play starts the new queue from its head, at 0."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: (_said_spot(n.last) or {}).get("index") == 1, timeout=5, what="the spot")
    gate = _gated_serve(n, monkeypatch)
    n.queue.replace([track(tmp_path, 11, seconds=60.0), track(tmp_path, 12, seconds=60.0)])
    n.backend.queue_changed("replace", play=True)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 1, timeout=5, what="the new queue loading")
    assert n.backend.stop()
    said = n.last
    gate.set()
    r.stage.reads(2)
    assert said.extra.get("source") == "external" and _said_spot(said) is None
    mark = len(r.calls)
    assert n.backend.play()
    wait_for(lambda: r.state == "PLAYING" and "raat://" not in r.uri, timeout=10, what="the new queue")
    r.stage.reads(1)
    assert "Track 11" in r.meta and not any(a == "Seek" for a, _ in r.calls[mark:])


def test_b_a_take_back_whose_walk_runs_off_the_queue_says_the_takeovers_spot(tmp_path, proxy, renderers, nodes,
                                                                             quality, monkeypatch):
    """The spot at slot 1; the person taps slot 2, the last, whose stream
    fails: nothing of ours was handed over, so the status says the
    takeover's spot still — slot 1 at its second, with the failure said —
    never the failed slot; Play loads slot 1 there."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: (_said_spot(n.last) or {}).get("index") == 1, timeout=5, what="the spot")
    spot = dict(_said_spot(n.last))
    ready = n.backend._serve_ready

    async def fails(item, url, *, front):
        if item is n.queue.item_at(2):
            return None
        return await ready(item, url, front=front)
    monkeypatch.setattr(n.backend, "_serve_ready", fails)
    k = len(n.statuses)
    assert n.backend.select(2)
    wait_for(lambda: any(s_.state == "loading" for s_ in n.statuses[k:]) and not n.backend._loading
             and n.last.state != "loading", timeout=10, what="the failure")
    st = n.last
    assert (st.state, st.queue_index, _said_spot(st), st.extra.get("source")) == (
        "stopped", 1, spot, "external") and st.extra.get("error")
    assert n.backend.play()
    wait_for(lambda: r.state == "PLAYING" and "raat://" not in r.uri, timeout=10, what="taken back")
    assert "Track 1" in r.meta


def test_b_a_stop_while_the_take_backs_hand_over_is_on_its_way_holds_it_paused_at_its_second(
        tmp_path, proxy, renderers, manager, heard, quality):
    """Play takes the renderer back at the spot; the person's Stop lands while
    our URI's hand-over is on its way: the renderer is ours then, never
    started — held paused at the spot's second, as a switch's spot is, and
    the listen goes on: Play loads it there, one row."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    _playing_at(manager, r, 1)
    assert manager.backend().seek(20)
    _playing_at(manager, r, 21)
    r.taken_by_another("playing")
    wait_for(lambda: (manager.latest_status.get("resume") or {}).get("index") == 1, timeout=5, what="the spot")
    second = manager.latest_status["resume"]["position"]
    r.slow["SetAVTransportURI"] = 1.5
    calls = len(r.calls)
    assert manager.backend().play()
    wait_for(lambda: any(a == "SetAVTransportURI" for a, _ in r.calls[calls:]), timeout=5, what="the hand-over")
    assert manager.backend().stop()
    r.stage.reads(3)
    r.slow.pop("SetAVTransportURI", None)
    st = dict(manager.latest_status)
    assert (st.get("state"), st.get("position"), st.get("source")) == ("paused", second, None)
    assert listened == []
    assert manager.backend().play()
    plays_until(r, lambda: r.state == "PLAYING" and manager.latest_status.get("state") == "playing"
                and manager.latest_status.get("position", 0) >= second, what="played at its second")
    _playing_at(manager, r, second + 2)
    assert manager.backend().stop()
    wait_for(lambda: listened, timeout=10, what="the listen written")
    assert [t for t, _ in listened] == ["00000000-0000-0000-0000-000000000001"]
    assert lastfm.count(("update_now_playing", "Track 1")) == 1


def test_b_a_take_back_waiting_for_its_stream_ended_by_a_pause_leaves_its_spot_with_its_track(
        tmp_path, proxy, renderers, nodes, quality):
    """A take-back waiting for its stream (slot 2) ended by a Pause leaves its
    own spot, slot 2 at 0; a queue edit then moves that spot with its track —
    an insert before it: slot 3."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: _said_spot(n.last) is not None, timeout=5, what="the spot")
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, what="the take-back waiting")
    assert n.backend.pause()
    assert _said_spot(n.last) == {"index": 2, "position": 0.0}
    n.queue.insert_after(1, [track(tmp_path, 9, seconds=60.0)])
    n.backend.queue_changed("insert")
    wait_for(lambda: (_said_spot(n.last) or {}).get("index") == 3, timeout=5, what="the spot moved")
    assert n.queue.item_at(3) is waiting


def test_b_the_nodes_own_pause_on_a_slow_renderer_is_said_plainly(tmp_path, proxy, renderers, manager, heard,
                                                                    quality):
    """The node pauses a renderer that takes 1.5 s to carry the Pause out (the
    KANN's SOAP): a reading during that round trip still says it plays —
    the node's Pause is its own all the same, never said as the renderer's;
    and the node's Play after the renderer's own pause is said plainly
    while the renderer has yet to carry it out."""
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    _playing_at(manager, r, 3)
    carried_out, asked = r.hold("Pause"), len(r.called("Pause"))
    paused = []
    pausing = threading.Thread(target=lambda: paused.append(manager.backend().pause()), name="test-pause")
    pausing.start()
    wait_for(lambda: len(r.called("Pause")) > asked, timeout=5, what="the Pause on its way")
    reads = len(r.called("GetPositionInfo"))
    r.stage.reads(2)                    # readings during the round trip: it still plays
    assert len(r.called("GetPositionInfo")) > reads and r.state == "PLAYING"
    carried_out()
    pausing.join(10)
    assert paused == [True]
    wait_for(lambda: manager.latest_status.get("state") == "paused" and r.state == "PAUSED_PLAYBACK",
             timeout=5, what="our pause")
    r.stage.reads(2)
    assert not manager.latest_status.get("paused_on_device")
    assert manager.backend().play()
    _playing_at(manager, r, 5)
    r.taken_by_another("paused")
    wait_for(lambda: manager.latest_status.get("paused_on_device"), timeout=5, what="the renderer's pause")
    said = []
    manager.subscribe_status(lambda data, item: said.append(dict(data)))
    r.slow["Play"] = 1.5
    assert manager.backend().play()
    plays_until(r, lambda: r.state == "PLAYING" and manager.latest_status.get("state") == "playing", seconds=10,
                what="ours again")
    assert not any(d.get("paused_on_device") for d in said)


def test_b_a_spot_held_after_the_take_backs_hand_over_follows_its_track_and_is_no_renderers_pause(
        tmp_path, proxy, renderers, manager, heard, quality):
    """A Stop while the take-back's hand-over is on its way holds our track
    paused at its second — the node's own spot, never said as the renderer's
    pause; a removal before it then moves its slot with its track, and Play
    loads that track there."""
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)])
    assert manager.backend().select(2)
    plays_until(r, lambda: manager.latest_status.get("state") == "playing"
                and manager.latest_status.get("track_index") == 2
                and manager.latest_status.get("position", 0) >= 3, what="slot 2 playing")
    r.taken_by_another("playing")
    wait_for(lambda: (manager.latest_status.get("resume") or {}).get("index") == 2, timeout=5, what="the spot")
    r.slow["SetAVTransportURI"] = 1.5
    calls = len(r.calls)
    assert manager.backend().play()
    wait_for(lambda: any(a == "SetAVTransportURI" for a, _ in r.calls[calls:]), timeout=5, what="the hand-over")
    assert manager.backend().stop()
    r.stage.reads(3)
    r.slow.pop("SetAVTransportURI", None)
    held = dict(manager.latest_status)
    assert held.get("state") == "paused" and not held.get("paused_on_device")
    assert manager.remove(1, "00000000-0000-0000-0000-000000000001") is True
    wait_for(lambda: manager.latest_status.get("track_index") == 1, timeout=5, what="its slot moved")
    assert manager.backend().play()
    wait_for(lambda: r.state == "PLAYING" and "raat://" not in r.uri, timeout=10, what="loaded")
    assert "Track 2" in r.meta


def test_b_our_own_uri_played_again_by_the_renderer_is_ours_again(tmp_path, proxy, renderers, nodes, quality):
    """Another controller loaded its URI on the renderer; later the renderer
    plays our last URI again by itself (its own controls resuming its UPnP
    media): ours again (ROON-COEX §6.1 P9) — the slot of ours playing, never
    "another app", and the node's Pause reaches it."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 1, seconds=5, what="ours again")
    mark = len(r.calls)
    assert n.backend.pause()
    wait_for(lambda: r.state == "PAUSED_PLAYBACK" and n.last.state == "paused", timeout=5, what="paused")
    assert "Pause" in _sent(r, mark)


def test_b_ours_again_after_a_takeover_the_poll_found_is_the_listen_it_held(tmp_path, proxy, renderers, manager,
                                                                            heard, quality):
    """Slot 1 plays at 36 s; another controller's URI is found by the
    position poll (its event lost), its stream 2 s in as the poll reads it;
    later the renderer's own controls resume our URI where it was, evented.
    Ours again from the takeover's spot — the poll's last reading was the
    other app's stream — so the listen held at the takeover goes on: one
    row, one now-playing; and the poll runs on it again: a jump the
    renderer makes by itself, no event said, is read. One slot: arming its
    next (none) changes nothing the renderer would event."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0)])
    _playing_at(manager, r, 1)
    assert manager.backend().seek(35)
    _playing_at(manager, r, 36)
    ours, meta = r.uri, r.meta
    r.notifying = False
    r.taken_by_another("playing")
    r._base = 2.0
    plays_until(r, lambda: manager.latest_status.get("source") == "external", seconds=6, what="external")
    r.stage.reads(1)
    assert listened == []
    r.notifying = True
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(37.0)
    r._run(r._changed())
    plays_until(r, lambda: manager.latest_status.get("source") != "external"
                and manager.latest_status.get("state") == "playing", seconds=5, what="ours again")
    first = manager.latest_status.get("position")
    r.notifying = False                                 # only the poll reads it
    r.plays_from(50.0)
    plays_until(r, lambda: manager.latest_status.get("position", 0) >= 50, what="the poll's reading")
    r.notifying = True
    assert manager.backend().stop()
    wait_for(lambda: listened, timeout=10, what="the listen written")
    r.stage.reads(1)
    _observed("B-P9-poll", first_position=first, listened=listened, lastfm=lastfm)
    assert first >= 30
    assert [t for t, _ in listened] == ["00000000-0000-0000-0000-000000000001"], "the held listen split"
    assert lastfm.count(("update_now_playing", "Track 1")) == 1


def test_b_ours_again_runs_the_position_poll_itself(tmp_path, proxy, renderers, nodes, quality):
    """Ours again starts the position poll itself — never left to a second
    callback of the same event (the UPnP stack delivers one here; a
    renderer that events once would leave the node deaf on its own track:
    no RelTime, no track-end backstop)."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours = r.uri
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    b = n.backend

    async def again() -> bool:
        b._stop_poll()
        await asyncio.sleep(0)
        b._ours_again(ours, 1)
        return b._poll_task is not None and not b._poll_task.done()
    assert asyncio.run_coroutine_threadsafe(again(), b._loop).result(5)


def test_b_our_uri_played_again_while_a_take_back_waits_for_its_stream_waits_for_it(tmp_path, proxy, renderers,
                                                                                    nodes, quality):
    """The person taps slot 2 while another controller holds the renderer,
    slot 2's stream on its way (the take-back waits for it: loading); the
    renderer's own controls then play slot 1's URI of ours again. The tap is
    the newer word, as a take-back whose load is under way: nothing is ours
    again meanwhile, and once the stream lands the renderer plays slot 2."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    waiting = n.queue.item_at(2)
    waiting.play = {"kind": "pending"}
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, what="the take-back waiting")
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    r.stage.reads(1)
    during = (n.last.state, n.last.queue_index)
    waiting.play = streamed(proxy, 2, cover_url="").source
    n.backend.slot_ready(2)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 2 and "stream2" in r.uri, seconds=10,
                what="slot 2 playing")
    assert during == ("loading", 2), "the person's take-back tap was swallowed"


def test_b_ours_again_at_another_slot_starts_from_that_streams_start(tmp_path, proxy, renderers, nodes, quality):
    """Slot 1 plays at 8 s, slot 2 armed; another controller takes the
    renderer (the spot: slot 1 at 8 s); the renderer then plays slot 2's URI
    by itself from its start: ours again at slot 2, from that stream's
    start — never slot 1's takeover second."""
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 8,
                what="slot 1 at 8 s")
    wait_for(lambda: r.next_uri, timeout=5, what="slot 2 armed")
    nxt, nxt_meta = r.next_uri, r.next_meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external"
             and (_said_spot(n.last) or {}).get("position", 0) >= 8, timeout=5, what="the spot at slot 1")
    k = len(n.statuses)
    r.uri, r.meta, r.state = nxt, nxt_meta, "PLAYING"
    r.plays_from(0.0)
    r._run(r._changed())
    wait_for(lambda: any(s.queue_index == 2 and s.extra.get("source") != "external" for s in n.statuses[k:]),
             timeout=5, what="ours again at slot 2")
    first = next(s for s in n.statuses[k:] if s.queue_index == 2 and s.extra.get("source") != "external")
    assert first.position < 3, f"slot 2 said at {first.position} s — slot 1's takeover second"


def test_b_our_uri_handed_before_a_quality_change_played_again_is_ours_again(tmp_path, proxy, renderers, nodes,
                                                                             quality):
    """Slot 1 handed lossless; the person switches the stream quality while
    another controller holds the renderer; the renderer then plays slot 1's
    URI again by itself. Its token names the queued track at that slot —
    only its tier differs from what the setting would hand now: ours again,
    and the node's Pause reaches it."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    quality["q"] = "opus_96"
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    wait_for(lambda: n.last.extra.get("source") != "external" and n.last.queue_index == 1, timeout=5,
             what="ours again")
    mark = len(r.calls)
    assert n.backend.pause()
    wait_for(lambda: "Pause" in _sent(r, mark), timeout=5, what="the node's Pause sent")


def test_b_ours_again_arms_the_next(tmp_path, proxy, renderers, nodes, quality):
    """Ours again arms the slot after it, as any start of ours does — the
    renderer's own NextURI went with the takeover."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    wait_for(lambda: r.next_uri, timeout=5, what="slot 2 armed")
    nxt = r.next_uri
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert r.next_uri == ""
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    wait_for(lambda: r.next_uri == nxt, timeout=5, what="slot 2 armed again")


def test_b_an_opus_seeks_uri_played_again_is_ours_again_in_the_tracks_time(tmp_path, proxy, renderers, nodes,
                                                                           quality, stored):
    """A URI of ours from an Opus seek's reload (?ss=) played again: ours
    again at its slot, its clock in the track's time — the stream's offset
    plus its RelTime."""
    quality["q"] = "opus_96"
    r = renderers()
    r.opus_position = False                      # no RelTime in Opus: the Seek reloads from ?ss=
    q = CanonicalQueue()
    q.replace([track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1, seconds=15, what="slot 1 playing")
    assert n.backend.seek(20)
    plays_until(r, lambda: "ss=20" in r.uri and r.state == "PLAYING" and n.last.state == "playing", seconds=15,
                what="reloaded from ?ss=20")
    ours, meta = r.uri, r.meta
    r.opus_position = True                       # from here its RelTime runs, 0-based on the ?ss= stream
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    k = len(n.statuses)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(5.0)      # 5 s into the stream from 20 s: the track's 25 s
    r._run(r._changed())
    wait_for(lambda: any(s.extra.get("source") != "external" and s.queue_index == 1 for s in n.statuses[k:]),
             timeout=5, what="ours again")
    plays_until(r, lambda: n.last.position >= 24, what="the track's time")


def test_b_a_track_queued_twice_is_ours_again_at_the_slot_the_takeover_cut(tmp_path, proxy, renderers, nodes,
                                                                            quality):
    """Track 1 at slots 1 and 3; slot 3 plays at 8 s; another controller
    takes the renderer (the spot: slot 3 at 8 s); the renderer's own
    controls then play that URI of ours again where it was. Ours again is
    the takeover's slot, from its second — never slot 1 from 0 (the held
    listen split, the queue walking on from slot 1)."""
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0), track(tmp_path, 1, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.select(3)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 3 and n.last.position >= 8,
                what="slot 3 at 8 s")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external"
             and (_said_spot(n.last) or {}).get("index") == 3, timeout=5, what="the spot at slot 3")
    at = _said_spot(n.last)["position"]
    k = len(n.statuses)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(at + 1.0)
    r._run(r._changed())
    plays_until(r, lambda: any(s.extra.get("source") != "external" and s.state == "playing" for s in n.statuses[k:]),
                seconds=5, what="ours again")
    first = next(s for s in n.statuses[k:] if s.extra.get("source") != "external" and s.state == "playing")
    assert first.queue_index == 3, f"ours again at slot {first.queue_index}"
    assert first.position >= at - 1, f"from {first.position} s, the takeover at {at} s"


def test_b_the_next_it_had_armed_queued_twice_is_ours_again_at_that_slot(tmp_path, proxy, renderers, nodes,
                                                                         quality):
    """Track 1 at slots 1 and 3; slot 2 plays, slot 3 armed; another
    controller takes the renderer, which then plays the URI it had armed
    (Track 1's token) by itself from its start: ours again at slot 3, the
    next it had armed — never slot 1."""
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=60.0), track(tmp_path, 1, seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.select(2)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 2 and n.last.position >= 3,
                what="slot 2 playing")
    wait_for(lambda: r.next_uri, timeout=5, what="slot 3 armed")
    nxt, nxt_meta = r.next_uri, r.next_meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    k = len(n.statuses)
    r.uri, r.meta, r.state = nxt, nxt_meta, "PLAYING"
    r.plays_from(0.0)
    r._run(r._changed())
    plays_until(r, lambda: any(s.extra.get("source") != "external" and s.state == "playing" for s in n.statuses[k:]),
                seconds=5, what="ours again")
    first = next(s for s in n.statuses[k:] if s.extra.get("source") != "external" and s.state == "playing")
    assert first.queue_index == 3, f"ours again at slot {first.queue_index}"


def test_b_ours_again_on_a_uri_of_another_tier_follows_its_track_through_a_queue_edit(tmp_path, proxy, renderers,
                                                                                      nodes, quality):
    """Ours again on a URI handed before a quality change; a track is then
    inserted before it: the slot follows its track (Track 1 at slot 2),
    every lookup by its token — never the inserted track's slot, from which
    the next armed would be Track 1 itself."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    quality["q"] = "opus_96"
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    wait_for(lambda: n.last.extra.get("source") != "external" and n.last.queue_index == 1, timeout=5,
             what="ours again")
    n.queue.insert_after(0, [track(tmp_path, 3, seconds=60.0)])
    n.backend.queue_changed("insert")
    wait_for(lambda: n.last.queue_index == 2, timeout=5, what="the slot following its track")


def _removed_tracks_uri_played_again(tmp_path, renderers, nodes, count=3, slot=1):
    """Slot `slot` of `count` (Track 1 of three) plays; another controller
    takes the renderer; the person removes that track from the queue
    meanwhile; then the renderer plays its URI again by itself. Returns
    (renderer, node, queue)."""
    r = renderers()
    q = CanonicalQueue()
    tracks = [track(tmp_path, i, seconds=60.0) for i in range(1, count + 1)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(slot)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == slot and n.last.position >= 3,
                what=f"slot {slot} playing")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert q.remove(slot) is tracks[slot - 1]
    n.backend.queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    return r, n, q


def test_b_a_removed_tracks_uri_played_again_is_ours_at_no_slot(tmp_path, proxy, renderers, nodes, quality):
    """P11's answer (b) (ROON-COEX §6.1, 2026-11-09 evening): the URI of a
    track since removed, played again by the renderer itself, is ours at no
    slot — the external state ends, Now Playing names it by what the
    renderer reports with no slot (never the queued track now at that
    slot), the node's Pause reaches it, and the next Play loads the queue's
    slot."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0 and n.last.extra.get("song") == "Track 1", seconds=6,
                what="ours at no slot, named")
    mark = len(r.calls)
    assert n.backend.pause()
    wait_for(lambda: "Pause" in _sent(r, mark) and n.last.state == "paused" and n.last.queue_index == 0,
             timeout=5, what="paused at no slot")
    assert n.backend.play()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and "Track 2" in r.meta, seconds=10,
                what="the queue's slot loaded")


def test_p13_next_at_no_slot_loads_the_slot_play_loads(tmp_path, proxy, renderers, nodes, quality):
    """P13 (a) (ROON-COEX-DESIGN, 2026-11-10 morning): at no slot (P11) Next
    and Previous count from the slot Play loads, as from a removal playing
    out — Next loads that very slot (Track 2), never the one after it
    (Track 3, the track Play would have loaded skipped)."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0 and n.last.extra.get("song") == "Track 1", seconds=6,
                what="ours at no slot, named")
    assert n.backend.next()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and "Track 2" in r.meta
                and n.last.position >= 1, what="Next loaded the slot Play loads")
    assert "Track 3" not in r.meta


def test_p13_previous_at_no_slot_loads_the_slot_before_the_one_play_loads(tmp_path, proxy, renderers, nodes,
                                                                          quality):
    """P13 (a): at no slot Previous counts from the slot Play loads, as from
    a removal playing out — Track 3 of four removed while the renderer
    plays it again by itself: Play loads slot 3 (Track 4 now), Previous the
    one before it (Track 2), never two back."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes, count=4, slot=3)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0 and n.last.extra.get("song") == "Track 3", seconds=6,
                what="ours at no slot, named")
    assert n.backend.previous()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 2 and "Track 2" in r.meta
                and n.last.position >= 1, what="Previous loaded the slot before the one Play loads")


def test_b_ours_at_no_slot_keeps_no_listen_and_its_end_advances_nothing(tmp_path, proxy, renderers, manager,
                                                                         heard, quality):
    """Ours at no slot keeps no listen of it (only the listen the takeover
    cut, ended with its track leaving the queue), and its end advances
    nothing: the renderer stops there, the queue's slot waits for Play."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=30.0), track(tmp_path, 2, seconds=30.0),
                              track(tmp_path, 3, seconds=30.0)])
    _playing_at(manager, r, 3)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: manager.latest_status.get("source") == "external", timeout=6, what="external")
    assert manager.queue.remove(1) is not None
    manager.backend().queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(24.0)
    r._run(r._changed())
    wait_for(lambda: manager.latest_status.get("source") != "external"
             and manager.latest_status.get("track_index") == 0, timeout=6, what="ours at no slot")
    mark = len(r.calls)
    plays_until(r, lambda: r.state == "STOPPED", seconds=15, what="its end")
    r.stage.reads(2)
    assert not [a for a in _sent(r, mark) if a == "SetAVTransportURI"], "its end loaded the queue's next"
    assert not [a for a, kw in r.calls[mark:] if a == "SetNextAVTransportURI" and kw.get("NextURI")], \
        "a next was armed after the track at no slot"
    _observed("B-P11-no-listen", listened=listened, lastfm=lastfm, status=(manager.latest_status.get("state"),
              manager.latest_status.get("track_index")), renderer=r.uri[-12:])
    assert [t for t, _ in listened] == ["00000000-0000-0000-0000-000000000001"], "a listen of the track at no slot"
    assert manager.latest_status.get("state") == "stopped" and "Track 2" not in r.meta, "its end advanced the queue"


@pytest.mark.parametrize("queued", [True, False])
def test_b_an_earlier_attachments_uri_played_again_is_ours(tmp_path, proxy, renderers, nodes, quality, queued):
    """Round 3's H6, P11's answer: a URI an earlier attachment handed (none
    this one did — its record cleared here) played again by the renderer
    itself is ours too: at the slot its token names where its track is
    still queued, else at no slot."""
    r = renderers()
    q = CanonicalQueue()
    tracks = [track(tmp_path, i, seconds=60.0) for i in (1, 2)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    n.backend._handed.clear()                      # handed by an earlier attachment, not this one
    if not queued:
        assert q.remove(1) is tracks[0]
        n.backend.queue_changed("remove")
        r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    want = 1 if queued else 0
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == want, seconds=6, what=f"ours at slot {want}")


def test_b_our_own_uri_read_paused_while_another_app_holds_the_renderer_stays_its(tmp_path, proxy, renderers,
                                                                                  nodes, quality):
    """A URI of ours the renderer names PAUSED while another controller holds
    it is no word of its own controls — a renderer names the URI before ours
    for a tick after a load and can sit paused on it: only playing it again
    makes it ours (P9)."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    r.uri, r.meta, r.state = ours, meta, "PAUSED_PLAYBACK"
    r._base, r._t0 = 10.0, None
    r._run(r._changed())
    r.stage.reads(2)
    assert n.last.extra.get("source") == "external"


def test_b_our_own_uri_played_again_while_a_take_back_loads_waits_for_that_load(tmp_path, proxy, renderers, nodes,
                                                                               quality):
    """The person tapped slot 2 while another controller held the renderer:
    that take-back waits for slot 2's stream (loading). The renderer's own
    controls then play slot 1's URI again: the load under way is the newer
    word — nothing is ours again meanwhile — and once the stream lands the
    renderer plays slot 2, said as slot 2, never slot 1's track over it."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    n.queue.item_at(2).play = streamed(proxy, 2, cover_url="").source
    proxy._entries["stream2"].ready.clear()
    assert n.backend.select(2)
    wait_for(lambda: n.last.state == "loading" and n.last.queue_index == 2, timeout=5, what="the take-back loading")
    r.stage.parked.add("_load_and_play")            # the load, waiting for its stream
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    r.stage.reads(1)
    during = (n.last.state, n.last.queue_index)
    r.stage.parked.discard("_load_and_play")
    proxy._entries["stream2"].ready.set()
    plays_until(r, lambda: n.last.state == "playing" and "stream2" in r.uri, seconds=10, what="slot 2 playing")
    r.stage.reads(1)
    _observed("B-P9-load", during=during, after=(n.last.state, n.last.queue_index))
    assert during == ("loading", 2) and n.last.queue_index == 2


# -- the evening body's review round 1 (ROON-COEX §6.1 P7, P11, P12, H6) ------------------------------

# -- H6: an earlier attachment's URI is ours too ---------------------------------------

@pytest.mark.parametrize("queued", [True, False])
def test_h6_an_earlier_attachments_uri_stays_ours_past_the_polls_tick(tmp_path, proxy, renderers, nodes,
                                                                          quality, queued):
    """H6 (the evening's answer): an earlier attachment's URI played again is
    ours — the external state ends and the node's Pause reaches it. It must
    stay so past the position poll's first ticks."""
    r = renderers()
    q = CanonicalQueue()
    tracks = [track(tmp_path, i, seconds=60.0) for i in (1, 2)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    n.backend._handed.clear()                      # handed by an earlier attachment, not this one
    if not queued:
        assert q.remove(1) is tracks[0]
        n.backend.queue_changed("remove")
        r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    want = 1 if queued else 0
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == want, seconds=6, what=f"ours at slot {want}")
    k = len(n.statuses)
    r.stage.reads(4)                                # the position poll's ticks on it
    after = [(s.state, s.queue_index, s.extra.get("source"), (_said_spot(s) or {}).get("index"))
             for s in n.statuses[k:]]
    mark = len(r.calls)
    paused = n.backend.pause()
    r.stage.reads(1)
    _observed("H6-poll", queued=queued, after=after[-6:], external=n.backend._external,
              pause_sent=_sent(r, mark), renderer=r.state)
    assert not any(s[2] == "external" for s in after), "external again at the poll's tick"
    assert paused and "Pause" in _sent(r, mark), "the node's Pause no longer reaches it"


# -- P11: ours at no slot keeps no listen ------------------------------------------------

def test_p11_ours_at_no_slot_credits_no_seconds_to_the_held_listen(tmp_path, proxy, renderers, manager, heard,
                                                                       quality):
    """Slot 1 (Track 1) plays at 3 s, slot 2 (Track 2) armed; another
    controller takes the renderer (the listen of Track 1 held, F6); the
    person removes Track 2; the renderer then plays Track 2's URI by itself
    at 40 s — ours at no slot (P11 (b)): no listen of it is kept. Track 1's
    held listen keeps its own seconds — none of Track 2's — and is no
    scrobble."""
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)])
    _playing_at(manager, r, 3)
    wait_for(lambda: r.next_uri, timeout=5, what="slot 2 armed")
    nxt, nxt_meta = r.next_uri, r.next_meta
    r.taken_by_another("playing")
    wait_for(lambda: manager.latest_status.get("source") == "external", timeout=6, what="external")
    assert manager.queue.remove(2) is not None                    # Track 2, the next it had armed
    manager.backend().queue_changed("remove")
    r.stage.reads(1)
    held = list(listened)
    r.uri, r.meta, r.state = nxt, nxt_meta, "PLAYING"
    r.plays_from(40.0)
    r._run(r._changed())
    plays_until(r, lambda: manager.latest_status.get("source") != "external"
                and manager.latest_status.get("track_index") == 0
                and manager.latest_status.get("state") == "playing", seconds=6, what="ours at no slot")
    r.stage.reads(3)
    assert manager.backend().stop()
    wait_for(lambda: listened, timeout=10, what="the held listen written")
    r.stage.reads(1)
    _observed("P11-held-listen", held_before=held, listened=listened, lastfm=lastfm)
    one = [pct for t, pct in listened if t.endswith("000000000001")]
    assert one and max(one) < 20, f"Track 1's listen written at {one} % — Track 2's seconds credited to it"
    assert ("scrobble", "Track 1") not in lastfm, "Track 1 scrobbled on Track 2's seconds"


def test_p11_a_takeover_of_ours_at_no_slot_cuts_no_listen_and_leaves_no_spot(tmp_path, proxy, renderers,
                                                                                 nodes, quality):
    """Ours at no slot (P11 (b): no listen of it) is taken by another
    controller again: no listen of ours was cut, so no spot — never one at
    the queue's slot (a track that never played) at the unslotted track's
    second; the next Play loads the queue's slot from its start."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    plays_until(r, lambda: n.last.position >= 13, what="13 s into the unslotted track")
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external again")
    st = n.last
    mark = len(r.calls)
    assert n.backend.play()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and "Track 2" in r.meta, seconds=10,
                what="the queue's slot loaded")
    r.stage.reads(1)
    _observed("P11-retaken", status=(st.state, st.queue_index, st.position), resume=_said_spot(st),
              taken=st.extra.get("taken"), sent=_sent(r, mark), seeks=[a.get("Target") for a in r.called("Seek")])
    assert _said_spot(st) is None, f"a spot at {st.extra.get('resume')} — no listen of ours was cut"
    assert "Seek" not in _sent(r, mark), "the queue's slot started at the unslotted track's second"


def test_p11_a_play_at_no_slot_waiting_for_its_stream_names_that_slot(tmp_path, proxy, renderers, nodes,
                                                                          quality):
    """Ours at no slot; the queue's slot is a stream on its way: the person's
    Play waits for it (loading) — said as that slot, never at no slot under
    the removed track's name."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    waiting = q.item_at(1)
    waiting.play = {"kind": "pending"}
    k = len(n.statuses)
    assert n.backend.play()
    wait_for(lambda: any(s.state == "loading" for s in n.statuses[k:]), timeout=5, what="the wait")
    r.stage.reads(1)
    loading = [(s.state, s.queue_index, s.extra.get("song")) for s in n.statuses[k:] if s.state == "loading"]
    _observed("P11-park", loading=loading)
    assert all(idx == 1 for _st, idx, _song in loading), f"the wait said at {loading}"


def test_p11_lost_at_no_slot_says_no_second_of_another_track(tmp_path, proxy, renderers, nodes, quality):
    """Ours at no slot 15 s in; the renderer stops answering: lost. Nothing
    of the queue's slot played — Now Playing may name it, never at the
    unslotted track's second."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    plays_until(r, lambda: n.last.position >= 15, what="15 s into the unslotted track")
    r.stop_answering()
    plays_until(r, lambda: n.backend._gone, seconds=6, what="the renderer lost")
    r.stage.reads(1)
    st = n.last
    _observed("P11-lost", status=(st.state, st.queue_index, round(st.position, 1), st.length),
              resume=_said_spot(st))
    assert not (st.queue_index >= 1 and st.position >= 10), (
        f"lost said at slot {st.queue_index} {st.position:.0f} s — the unslotted track's second")


# -- P7/P12: the refusal said only in F7's state -----------------------------------------

def _logged(monkeypatch, tmp_path):
    from config import settings
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><log enabled="1"/></hqplayer>')
    (tmp_path / "HQPlayer6Desktop.log").write_text("& 2026/11/02 18:00:00 No suitable output rate for 96000, stop\n")


def test_p7_no_refusal_said_once_roons_next_track_played_and_stopped(fake, listens, monkeypatch, tmp_path):
    """F7 (Roon's first track refused, the reason said: P7); then Roon plays
    its next pick, which HQPlayer takes and plays, and Roon stops it.
    HQPlayer refused nothing of that track: no refusal is said (P12: the
    row only in F7's state)."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add(f"{1:032x}")              # Roon's first stream alone
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
        roon.play_track()                          # its next pick, at a rate HQPlayer takes
        assert _wait(lambda: fake.state == PLAYING and fake.position >= 2, timeout=10)
        roon.stop()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        st = mgr._latest_status
        _observed("P7-stale", status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume",
                                                                    "output_event")},
                  hqplayer=(fake.state, fake.track, fake.playlist[-1][-30:] if fake.playlist else None))
        assert st.get("state") == "stopped"
        assert _refused_said(st) is None, "a refusal said of a track HQPlayer played"
    finally:
        b.shutdown()
        roon.close()


def test_p7_roons_next_refused_track_is_not_said_with_the_first_ones_reason(fake, listens, monkeypatch,
                                                                                tmp_path):
    """A8 as recorded (ROON-COEX §10.2): Glass Harbours (96 kHz) refused, then
    Static Bloom (192 kHz) refused, Roon's Play sent again on each. The row
    says the refusal of the track HQPlayer rests on — never the 96 kHz of
    the track before it for the 192 kHz one."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
        first = _refused_said(mgr._latest_status)
        with open(tmp_path / "HQPlayer6Desktop.log", "a") as log:
            log.write("& 2026/11/02 18:00:30 No suitable output rate for 192000, stop\n")
        roon.play_track()                          # Static Bloom: refused too
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        st = mgr._latest_status
        _observed("P7-second", first=first, now=_refused_said(st), state=st.get("state"),
                  hqplayer=(fake.state, fake.playlist[-1][-30:] if fake.playlist else None))
        assert "96 kHz" not in (_refused_said(st) or ""), "the 192 kHz track said refused for 96 kHz"
    finally:
        b.shutdown()
        roon.close()


def test_p13_each_refused_track_of_roons_gets_a_row_of_its_own(fake, listens, monkeypatch, tmp_path):
    """P13 (a) (ROON-COEX-DESIGN, 2026-11-10 morning): A8's cycle as recorded
    — Glass Harbours (96 kHz) refused, then Static Bloom (192 kHz) refused.
    With the spot standing and HQPlayer stopped, its playlist other than at
    the last read and holding an entry the node never gave, the take moved
    with no command of the node's, HQPlayer's log is read again: one row per
    refusal — the second one's said beside the spot, the first's kept in the
    Diagnostics list — and the node sends nothing."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
        first = _refused_said(mgr._latest_status)
        with open(tmp_path / "HQPlayer6Desktop.log", "a") as log:
            log.write("& 2026/11/02 18:00:30 No suitable output rate for 192000, stop\n")
        n = _mark(fake, roon)
        roon.play_track()                          # Static Bloom: refused too
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        said = _wait(lambda: "192 kHz" in (_refused_said(mgr._latest_status) or ""), timeout=15)
        rows = [a for a in diag.attempts() if a.intent == "other"]       # the newest first
        st = mgr._latest_status
        _observed("P13-second", first=first, now=_refused_said(st), rows=[a.verdict["sentence"] for a in rows],
                  node_commands=_node_commands(fake, n, roon))
        assert said, "the 192 kHz refusal got no row"
        assert "96 kHz" in first and len(rows) == 2 and rows[0].id != rows[1].id
        assert (st.get("diagnosis") or {}).get("id") == rows[0].id and st["resume"]["index"] == 2
        assert _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


def _roons_stop_lands_on(b, fake, roon, since: int) -> None:
    """Roon's own Stop, sent once HQPlayer has the whole of the start that
    took it back (the commands after `since`): Roon counts seconds from its
    Pause, and how soon the node's press gets there is the host's affair."""
    assert _wait(lambda: b.pressing() is None and "Play" in [c for c, _ in fake.commands[since:]], timeout=30), \
        "the take-back never started"
    roon.stop()


def test_p6_roons_stop_after_its_pause_on_the_nodes_take_back_is_said_as_the_other_apps(fake, listens,
                                                                                         monkeypatch):
    """P6 met live (ROON-COEX §12.1, `p6-1`; the answer in §6.2): Roon pauses;
    a Play in the node right after it takes HQPlayer back from Roon; Roon's
    own Stop — the one it sends a set time after its Pause — lands before
    HQPlayer plays the take-back's entry. The node changes no behaviour: it
    sends nothing more by itself, the spot stands, and its verdict is the
    other app's stop — never "HQPlayer could not play it"."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        spot = mgr._latest_status.get("resume")
        fake.start_polls = 60                      # the take-back's entry builds longer than Roon's Stop takes
        roon.pause(stop_after=600)
        assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=5)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=3), "the node never read Roon's pause"
        assert b.play()
        _roons_stop_lands_on(b, fake, roon, k)
        n = _mark(fake, roon)
        judged = _wait(lambda: (mgr._latest_status.get("diagnosis") or {}).get("code") is not None, timeout=30)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=10)
        st = mgr._latest_status
        _observed("P6-take-back", spot=spot, diagnosis=st.get("diagnosis"), resume=st.get("resume"),
                  state=st.get("state"), node_commands=_node_commands(fake, n, roon))
        assert judged, "the take-back was never judged"
        assert (st["diagnosis"]["code"], st["diagnosis"]["title"]) == ("other_stopped", "Another app stopped HQPlayer")
        assert st["state"] == "stopped" and st["resume"] == spot
        assert _node_commands(fake, n, roon) == []
        # ...and it is an event every open page tells once (§12.6): its id minted at the verdict — the
        # attempt's own is as old as the press, older than a page that connected while it was watched
        event, attempt = st["output_event"], st["diagnosis"]["id"]
        assert (event["kind"], event["attempt"]) == ("stopped", attempt) and event["id"] > attempt
    finally:
        b.shutdown()
        roon.close()


def test_p6_a_new_queue_played_under_roons_pause_is_said_as_the_other_apps_stop(fake, listens, monkeypatch):
    """P6 by the other road a take-back takes (review round 1's M1): Roon
    pauses; within its 5 s the person plays an album in the node — a new
    queue played under Roon's hold takes HQPlayer back as a Play pressed
    does; Roon's own Stop lands before HQPlayer plays its first entry. The
    other app's stop, at the new queue's head, never "HQPlayer could not
    play it" — and the node sends nothing more."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        fake.start_polls = 60                      # the new queue's entry builds longer than Roon's Stop takes
        roon.pause(stop_after=600)
        assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=5)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=3), "the node never read Roon's pause"
        added, _ = mgr.replace_queue([_item("E:/Music/C/01.flac", 31), _item("E:/Music/C/02.flac", 32)],
                                     play=True)
        assert added == 2
        _roons_stop_lands_on(b, fake, roon, k)
        n = _mark(fake, roon)
        judged = _wait(lambda: (mgr._latest_status.get("diagnosis") or {}).get("code") is not None, timeout=30)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=10)
        st = mgr._latest_status
        _observed("P6-new-queue", diagnosis=st.get("diagnosis"), resume=st.get("resume"), state=st.get("state"),
                  node_commands=_node_commands(fake, n, roon))
        assert judged, "the new queue's start was never judged"
        assert st["diagnosis"]["code"] == "other_stopped", st["diagnosis"]
        assert st["state"] == "stopped" and (st["resume"]["index"], st["resume"]["position"]) == (1, 0)
        assert _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


def test_p6_hqplayers_rate_refusal_of_a_take_back_stays_hqplayers(fake, listens, monkeypatch, tmp_path):
    """Review round 1's L1: Roon holds HQPlayer, paused, its own Stop not
    due; the person's Play takes HQPlayer back at the spot and HQPlayer
    refuses the slot's rate at once (a 48 kHz file, demo-sinc-a 2^x up at a
    fixed 705.6 kHz), its log naming no cause. Nobody but the take-back sent
    a Stop: the rate check says why, as it does for the same start pressed
    again with no other controller — never "Another app stopped HQPlayer"."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _refusing(b, fake, monkeypatch, tmp_path, refused=None)
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        roon.pause(stop_after=600)
        assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=5)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=5)
        fake.refuse_play.add("A/02.flac")
        seen = {a.id for a in diag.attempts()}

        def judged(intent):
            fresh = [a for a in diag.attempts()
                     if a.id not in seen and a.intent == intent and a.verdict and a.hqp_log is not None]
            return fresh[0] if fresh else None
        assert b.play()
        assert _wait(lambda: judged("rebuild"), timeout=30), "the take-back was never judged"
        taken = judged("rebuild")
        seen |= {a.id for a in diag.attempts()}
        assert b.play()                                   # the same start, pressed again: no other controller now
        assert _wait(lambda: judged("play"), timeout=30), "the second start was never judged"
        again = judged("play")
        _observed("P6-rate", taken=(taken.intent, taken.facts.get("taken_back"), taken.verdict["code"]),
                  again=(again.intent, again.verdict["code"]), roon_sent=roon.sent)
        assert "Stop" not in roon.sent[roon.sent.index("Pause"):]
        assert taken.facts.get("taken_back") and taken.verdict["code"] == again.verdict["code"] == "rate_refused"
    finally:
        b.shutdown()
        roon.close()


def _a8s_first_refusal(fake, mgr, roon):
    """A8's first refused track (Glass Harbours, 96 kHz), Roon's Play sent
    again on it, its row said at F7's verdict; returns that row's words."""
    roon.play_track()
    for _ in range(6):
        roon.play_again()
        playback_clocks.passes(0.15)
    assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
    return _refused_said(mgr._latest_status)


def _write(log, *lines):
    with open(log, "a") as f:
        f.writelines(line + "\n" for line in lines)


@pytest.mark.parametrize("hqp_log", ["refusals-only", "as-hqplayer-logs"])
def test_p13_a_read_between_roons_add_and_its_play_leaves_the_next_refusal_its_row(fake, listens, monkeypatch,
                                                                                   tmp_path, hqp_log):
    """Review round 1's M3: after Glass Harbours' row Roon moves on to
    Static Bloom — Stop, Clear, its add, and its Play once its Core has the
    stream ready. A tick between the add and the Play reads the new playlist
    (stopped, an entry the node never gave, the take moved since the last
    read by Roon's Plays of Glass Harbours); HQPlayer refuses Static Bloom
    only at that Play. P13 (a): Static Bloom gets a row of its own, never
    none nor the 96 kHz of the track before it. `hqp_log`: the log holds the
    refusals alone, or what HQPlayer writes besides (recorded on day 1: a
    refusal for each Play sent again, each add "Playlist add URI: …")."""
    _logged(monkeypatch, tmp_path)
    log = tmp_path / "HQPlayer6Desktop.log"
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        first = _a8s_first_refusal(fake, mgr, roon)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 1, limit=5)
        roon.play_again()
        if hqp_log == "as-hqplayer-logs":
            _write(log, "& 2026/11/02 18:00:05 No suitable output rate for 96000, stop",
                   "& 2026/11/02 18:00:06 Playlist clear", "& 2026/11/02 18:00:06 Playlist add URI: http://127.0.0.1:30000")
        roon.start_before_its_play()               # Static Bloom added, its Play to follow
        k = len(fake.commands)
        assert _wait(lambda: any(c == "PlaylistGet" for c, _ in fake.commands[k:]), timeout=10), \
            "no tick read the playlist between Roon's add and its Play"
        early = _refused_said(mgr._latest_status)
        _write(log, "& 2026/11/02 18:00:30 No suitable output rate for 192000, stop")     # at Roon's Play
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        said = _wait(lambda: "192 kHz" in (_refused_said(mgr._latest_status) or ""), timeout=15)
        rows = [a.verdict["sentence"] for a in diag.attempts() if a.intent == "other"]
        _observed("P13-add-play", first=first, early=early, now=_refused_said(mgr._latest_status), rows=rows)
        assert said, "Static Bloom's refusal got no row of its own"
        assert len(rows) == 2 and "96 kHz" in rows[1], "a row for Static Bloom said with another track's reason"
    finally:
        b.shutdown()
        roon.close()


def test_p13_a_dsp_change_in_f7s_state_leaves_the_next_refused_track_its_row(fake, listens, monkeypatch, tmp_path):
    """Review round 1's M2: F7 with its row; the person, told why, tries
    another filter on the node's HQPlayer screen (one DSP change of the
    node's, nothing else sent); Roon then plays its next track, refused too.
    Its take moved by Roon's Play, no command of the node's: the log is read
    again, a row of its own — a DSP change never ends the reads."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        first = _a8s_first_refusal(fake, mgr, roon)
        out = hb.change_dsp({"filter": "f5", "filter1x": "f5"})
        assert _wait(lambda: any(c == "SetFilter" for c, _ in fake.commands), timeout=5), out
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=5)
        _write(tmp_path / "HQPlayer6Desktop.log", "& 2026/11/02 18:00:30 No suitable output rate for 192000, stop")
        n = _mark(fake, roon)
        roon.play_track()                          # Static Bloom: refused too
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        said = _wait(lambda: "192 kHz" in (_refused_said(mgr._latest_status) or ""), timeout=15)
        _observed("P13-dsp", first=first, change=out, now=_refused_said(mgr._latest_status),
                  node_commands=_node_commands(fake, n, roon))
        assert said, "Static Bloom's refusal got no row after the person's DSP change"
        assert _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("track", ["the first", "the next"])
def test_p13_one_read_of_hqplayers_log_at_a_time_makes_one_row_per_refused_track(fake, listens, monkeypatch,
                                                                                  tmp_path, track):
    """Roon's Play sent again and again on a refused track, HQPlayer writing
    its refusal for each (day 1's A8: 4–5 a second), while its log is slow
    to answer (an Embedded box's log page: each read as of its start,
    answered late): one read under way at a time — F7's own first read among
    them — each from where the one before left, so one row per refused
    track, never one per read; and Roon's Play sent again on a playlist a row
    named reads nothing more."""
    import threading
    _logged(monkeypatch, tmp_path)
    log = tmp_path / "HQPlayer6Desktop.log"
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    gate, lock = threading.Event(), threading.Lock()
    flight = {"now": 0, "peak": 0}
    real = diag.read_log

    def slow(*a, **k):
        read = real(*a, **k)
        if sys._getframe(1).f_code.co_name != "_other_refusal":
            return read
        with lock:
            flight["now"] += 1
            flight["peak"] = max(flight["peak"], flight["now"])
        try:
            gate.wait(20)
            return read
        finally:
            with lock:
                flight["now"] -= 1
    try:
        rate = "96000"
        if track == "the next":
            _a8s_first_refusal(fake, mgr, roon)
            rate = "192000"
            _write(log, "& 2026/11/02 18:00:20 Playlist clear",
                   "& 2026/11/02 18:00:20 Playlist add URI: http://127.0.0.1:30000",
                   "& 2026/11/02 18:00:20 No suitable output rate for 192000, stop")
        monkeypatch.setattr(diag, "read_log", slow)
        roon.play_track()                          # refused, its read held
        for i in range(10):
            _write(log, f"& 2026/11/02 18:00:{30 + i:02d} No suitable output rate for {rate}, stop")
            roon.play_again()
            playback_clocks.passes(0.4)
        gate.set()
        said = f"{rate[:-3]} kHz"
        assert _wait(lambda: said in (_refused_said(mgr._latest_status) or ""), timeout=15)
        for i in range(4):                         # Roon's Play sent again on the playlist a row named
            _write(log, f"& 2026/11/02 18:00:{50 + i:02d} No suitable output rate for {rate}, stop")
            roon.play_again()
            playback_clocks.passes(0.4)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=10)
        rows = [a.verdict["sentence"] for a in diag.attempts() if a.intent == "other"]
        _observed("P13-one-read", track=track, peak=flight["peak"], rows=rows)
        assert flight["peak"] == 1, flight
        assert len(rows) == (1 if track == "the first" else 2), rows
    finally:
        gate.set()
        b.shutdown()
        roon.close()


def test_p6_a_cause_in_hqplayers_log_after_a_take_back_keeps_hqplayers_verdict(fake, listens, monkeypatch, tmp_path):
    """P6's take-back, stopped as Roon's Stop lands — and HQPlayer's log,
    read after the close, names why it stopped: HQPlayer's own verdict,
    never the other app's Stop (a cause in the log keeps it)."""
    from config import settings
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><log enabled="1"/></hqplayer>')
    (tmp_path / "HQPlayer6Desktop.log").write_text("& 2026/11/10 12:53:40 Play (1/0)\n")
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        fake.start_polls = 60
        roon.pause(stop_after=600)
        assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=5)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=3), "the node never read Roon's pause"
        seen = {a.id for a in diag.attempts()}
        assert b.play()
        _write(tmp_path / "HQPlayer6Desktop.log", "& 2026/11/10 12:53:46 No suitable output rate for 44100, stop")
        _roons_stop_lands_on(b, fake, roon, k)

        def judged():
            return next((a for a in diag.attempts() if a.id not in seen and (a.facts or {}).get("taken_back")
                         and a.hqp_log), None)
        assert _wait(judged, timeout=30), "the take-back was never judged with its log"
        a = judged()
        _observed("P6-log", code=a.verdict["code"], cause=(a.hqp_log.get("cause") or {}).get("code"))
        assert a.verdict["code"] != "other_stopped" and a.hqp_log["cause"]["code"] == "no_output_rate", a.verdict
    finally:
        b.shutdown()
        roon.close()


def test_p12_the_row_stays_while_roon_sends_its_play_again(fake, listens, monkeypatch, tmp_path):
    """P12: the row is said in F7's state — HQPlayer stopped on the other
    app's refused entry, its playlist the one the refusal was read on — for
    as long as Roon sends its Play again on it (A8: 4–5 a second), each Play
    a take read against that playlist: never said for a tick and gone."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _a8s_first_refusal(fake, mgr, roon)
        said = []
        for _ in range(16):                        # 4 s more of Roon's Play sent again
            roon.play_again()
            playback_clocks.passes(0.25)
            said.append(bool(_refused_said(mgr._latest_status)))
        _observed("P12-row-stays", said=said)
        assert all(said), said
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("cause", ["no-words-for-it", "no-log-line"])
def test_p13_a_refusal_the_log_names_no_words_for_is_read_twice_at_most(fake, listens, monkeypatch, tmp_path,
                                                                        cause):
    """Review round 2's M1: F7 — Roon's track refused for a cause the node
    has no words for (the output takes none of the formats offered, a line
    for each Play sent again), or with nothing in the log; Roon sends its
    Play again and again on that one entry (A8: 4–5 a second, until its zone
    is stopped), its playlist unchanged. HQPlayer's log is read for it twice
    at most — at F7's verdict and once more (the read a tick between an add
    and its Play may take) — never once a second for as long as Roon keeps
    sending Play (an Embedded box's whole log page each time)."""
    _logged(monkeypatch, tmp_path)
    log = tmp_path / "HQPlayer6Desktop.log"
    log.write_text("& 2026/11/02 18:00:00 Playlist add URI: http://127.0.0.1:30000\n")
    reads = []
    real = diag.read_log

    def counted(*a, **k):
        if sys._getframe(1).f_code.co_name == "_other_refusal":
            reads.append(time.monotonic())
        return real(*a, **k)
    monkeypatch.setattr(diag, "read_log", counted)
    fake.raw_streams = "uri"
    fake.rests_nowhere = True
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 2
                     and mgr._latest_status.get("state") == "stopped", timeout=10), "no spot at F7's verdict"
        for i in range(36):                        # 9 s of Roon's Play sent again, 4 a second
            if cause == "no-words-for-it":
                _write(log, f"& 2026/11/02 18:00:{i:02d} StartAudioClient(): no formats available")
            roon.play_again()
            playback_clocks.passes(0.25)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=5)
        rows = [a for a in diag.attempts() if a.intent == "other"]
        _observed("P13-cost", cause=cause, reads=len(reads), roon_plays=roon.sent.count("Play"), rows=len(rows))
        assert 1 <= len(reads) <= 2 and not rows, (len(reads), len(rows))
    finally:
        b.shutdown()
        roon.close()


def test_p13_a_seek_in_f7s_state_leaves_the_next_refused_track_its_row(fake, listens, monkeypatch, tmp_path):
    """Review round 2's L1: F7 with its row (96 kHz); the person moves where
    Play resumes — a Seek at the spot, nothing sent, the spot still standing
    at its new second (the row read under it goes: P12). Roon then plays its
    next track, refused too, the take moved by Roon's Play: the spot stands
    and HQPlayer is stopped, so the log is read again (P13 (a)) — a row of
    its own — and the node sends nothing."""
    _logged(monkeypatch, tmp_path)
    log = tmp_path / "HQPlayer6Desktop.log"
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        first = _a8s_first_refusal(fake, mgr, roon)
        n = _mark(fake, roon)
        assert b.seek(30)
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("position") == 30, timeout=5)
        _write(log, "& 2026/11/02 18:00:30 Playlist add URI: http://127.0.0.1:30000",
               "& 2026/11/02 18:00:30 No suitable output rate for 192000, stop")
        roon.play_track()                          # Static Bloom: refused too
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        said = _wait(lambda: "192 kHz" in (_refused_said(mgr._latest_status) or ""), timeout=10)
        st = mgr._latest_status
        _observed("P13-seek", first=first, now=_refused_said(st), resume=st.get("resume"),
                  node_commands=_node_commands(fake, n, roon))
        assert said, "the next refused track got no row after the person's Seek"
        assert st["resume"]["position"] == 30 and _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


def test_p13_roons_refused_track_after_a_takeover_it_played_gets_its_row(fake, listens, monkeypatch, tmp_path):
    """Review round 2's P-b: D3's road into F7's state — Roon takes HQPlayer
    with a track it plays (the takeover's spot), then its next pick (or Roon
    Radio's: day 1's Static Bloom, 192 kHz) is a track HQPlayer refuses, Roon's
    Play sent again. HQPlayer stopped on the other app's entry, the spot
    standing, the take moved by Roon's Plays: F7's answer says a refusal
    during another controller's playback is said — a row of its own."""
    _logged(monkeypatch, tmp_path)
    log = tmp_path / "HQPlayer6Desktop.log"
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)       # Roon's first pick plays
        assert ticks is not None, "the node never said external"
        assert _wait(lambda: fake.state == PLAYING and fake.position >= 2, timeout=10)
        n = _mark(fake, roon)
        fake.refuse_play.add(f"{2:032x}")                       # its next pick: refused
        _write(log, "& 2026/11/02 18:00:30 Playlist add URI: http://127.0.0.1:30000",
               "& 2026/11/02 18:00:30 No suitable output rate for 192000, stop")
        roon.play_track()
        for _ in range(8):
            roon.play_again()
            playback_clocks.passes(0.2)
        said = _wait(lambda: "192 kHz" in (_refused_said(mgr._latest_status) or ""), timeout=10)
        st = mgr._latest_status
        _observed("P13-after-D3", state=st.get("state"), resume=st.get("resume"), now=_refused_said(st),
                  node_commands=_node_commands(fake, n, roon))
        assert said, "Roon's refused track got no row after a takeover it played"
        assert st["resume"]["index"] == 2 and _node_commands(fake, n, roon) == []
    finally:
        b.shutdown()
        roon.close()


def test_p6_hqplayers_refusal_of_a_take_back_from_a_playing_roon_is_hqplayers(fake, listens, monkeypatch):
    """Review round 2's L2: Roon plays (no Pause, so no Stop of its own is
    due — it sends that one only after its Pause, and its control ends at a
    take-back from a playing zone: A2). The person's Play takes HQPlayer
    back at the spot and HQPlayer stops the start at once (an entry it
    refuses at Play), its log not readable here and the rate check naming
    nothing. No Stop of anyone's: never "Another app stopped HQPlayer" —
    HQPlayer's own verdict, as before the body."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        assert _wait(lambda: fake.state == PLAYING, timeout=5)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=5)
        sent = len(roon.sent)
        fake.refuse_play.add("A/02.flac")
        seen = {a.id for a in diag.attempts()}

        def judged():
            return next((a for a in diag.attempts() if a.id not in seen and a.intent == "rebuild" and a.verdict),
                        None)
        assert b.play()
        assert _wait(judged, timeout=30), "the take-back was never judged"
        a = judged()
        _observed("P6-from-playing", code=a.verdict["code"], taken_back=(a.facts or {}).get("taken_back"),
                  held_paused=(a.facts or {}).get("held_paused"), roon_after=roon.sent[sent:])
        assert "Stop" not in roon.sent[sent:] and (a.facts or {}).get("taken_back")
        assert a.verdict["code"] == "not_played", a.verdict
    finally:
        b.shutdown()
        roon.close()


def test_a_start_another_controller_takes_over_in_its_window_is_no_refusal(fake, listens, monkeypatch):
    """Review round 2's P-a: the node's tap on slot 2 plays (its position
    moving, a listen kept); Roon starts its own track 3 s into it — inside
    the tap's watch window (10 s): the takeover's spot left. The tap's
    attempt is judged on what HQPlayer did with it before Roon came — it
    played — never on Roon's playlist ("HQPlayer refused the file: accepted
    the file but did not keep it"), and Now Playing offers no such sheet
    beside the takeover's spot once Roon pauses."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        tap = b._attempt
        assert tap is not None and tap.intent == "select"
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        assert _wait(lambda: tap.verdict is not None, timeout=20), "the tap was never judged"
        roon.pause(stop_after=600)
        assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=5)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=5)
        st = mgr._latest_status
        _observed("tap-in-window", verdict=(tap.end, tap.verdict["code"]), diagnosis=st.get("diagnosis"),
                  source=st.get("source"), resume=st.get("resume"))
        assert (tap.end, tap.verdict["code"]) == ("superseded", "played"), tap.verdict
        assert (st.get("diagnosis") or {}).get("code") != "rejected", st.get("diagnosis")
    finally:
        b.shutdown()
        roon.close()


def test_p6_hqplayers_own_stop_after_one_playing_answer_from_a_playing_roon_is_hqplayers(fake, listens,
                                                                                         monkeypatch):
    """Review round 3's M1: Roon plays (no Pause: no Stop of its own is
    due). The person's Play takes HQPlayer back at the spot; HQPlayer
    answers PLAYING at 0 s once while it builds the start — the shape a
    start HQPlayer refuses may take (_spot_played) — and then stops by
    itself, nobody sending a Stop; its log is not readable here and the rate
    check names nothing. HQPlayer's own refusal, as before the body — never
    "Another app stopped HQPlayer"."""
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        assert _wait(lambda: fake.state == PLAYING, timeout=5)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=5)
        sent = len(roon.sent)
        seen = {a.id for a in diag.attempts()}
        fake.start_polls = 100                     # the take-back's start: PLAYING at 0 s while it builds
        m = len(fake.commands)
        assert b.play()
        # ...its Play gone too: SelectTrack starts a stopped HQPlayer, and a stop
        # set here before the start's Play would be started over by it
        assert _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING and fake.track == 2
                     and any(c == "Play" for c, _ in fake.commands[m:]), timeout=15)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 1, limit=5), "the poller never read the start PLAYING"
        with fake._lock:                           # HQPlayer's own stop: no one sent one
            fake.state, fake.position = int(PlaybackState.STOPPED), 0.0

        def judged():
            return next((a for a in diag.attempts() if a.id not in seen and a.intent == "rebuild" and a.verdict
                         and a.hqp_log is not None), None)
        assert _wait(judged, timeout=30), "the take-back was never judged"
        a = judged()
        _observed("P6-one-playing", code=a.verdict["code"], held_paused=a.facts.get("held_paused"),
                  ticks=[(t["state"], t["track"], t["position"]) for t in a.facts["ticks"]][:6],
                  roon_after=roon.sent[sent:])
        assert "Stop" not in roon.sent[sent:] and a.facts.get("taken_back")
        assert a.verdict["code"] == "not_played", a.verdict
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("road", ["play", "new queue"])
def test_p6_roons_stop_during_the_take_backs_build_is_its_stop(fake, listens, monkeypatch, road):
    """P6 as met live (§12.1 `p6-1`: the person's Play 2 s after Roon's
    Pause, so the node read that pause): Roon's own Stop lands while
    HQPlayer still builds the take-back's start — stopped on no entry, its
    take not moved (Desktop 6.2.4 on CUDA) — so no status ever says the
    start played. Roon's pause, read before the take-back, explains the
    Stop: the other app's stop, by a Play pressed and by a new queue played."""
    monkeypatch.setattr(diag, "START_LIMIT_S", 14.0)
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        roon.pause(stop_after=600)
        assert _wait(lambda: fake.state == int(PlaybackState.PAUSED), timeout=5)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=3), "the node never read Roon's pause"
        fake.cuda_polls = 1000                     # the take-back builds past Roon's Stop
        seen = {a.id for a in diag.attempts()}
        if road == "play":
            assert b.play()
        else:
            added, _ = mgr.replace_queue([_item("E:/Music/C/01.flac", 31), _item("E:/Music/C/02.flac", 32)],
                                         play=True)
            assert added == 2
        _roons_stop_lands_on(b, fake, roon, k)

        def judged():
            return next((a for a in diag.attempts() if a.id not in seen and a.verdict
                         and a.intent in ("rebuild", "replace") and a.hqp_log is not None), None)
        assert _wait(judged, timeout=40), "the take-back was never judged"
        a = judged()
        _observed("P6-build", road=road, code=a.verdict["code"], held_paused=a.facts.get("held_paused"),
                  ticks=[(t["state"], t["track"], t["serial"]) for t in a.facts["ticks"]][:6])
        assert a.facts.get("held_paused") and a.verdict["code"] == "other_stopped", a.verdict
    finally:
        b.shutdown()
        roon.close()


def test_p7_a_read_under_way_across_the_persons_seek_says_no_row_beside_the_moved_spot(fake, listens, monkeypatch,
                                                                                       tmp_path):
    """Review round 3's L1: F7 — Roon's track refused, HQPlayer's log read
    for it (P7), slowly, as an Embedded box's log page answers. Before the
    read answers, the person moves where Play resumes (a Seek at the spot,
    nothing sent). The row is said beside the spot it was read under alone
    (P12: the next word is the person's) — the read's refusal stays in the
    Diagnostics list, and the reads for the next refused track go on."""
    import threading
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    gate, held = threading.Event(), threading.Event()
    real = diag.read_log

    def slow(*a, **k):
        read = real(*a, **k)
        if sys._getframe(1).f_code.co_name == "_other_refusal":
            held.set()
            gate.wait(20)
        return read
    monkeypatch.setattr(diag, "read_log", slow)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(held.is_set, timeout=10), "F7's read never began"
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 2
                     and mgr._latest_status.get("state") == "stopped", timeout=10), "no F7 spot"
        n = _mark(fake, roon)
        assert b.seek(30)
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("position") == 30, timeout=5)
        gate.set()
        assert _wait(lambda: any(a.intent == "other" for a in diag.attempts()), timeout=10), "no row recorded"
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=10)
        st = mgr._latest_status
        _observed("P7-seek-in-flight", now=_refused_said(st), resume=st.get("resume"),
                  node_commands=_node_commands(fake, n, roon))
        assert _node_commands(fake, n, roon) == []
        assert not _refused_said(st), _refused_said(st)
        assert b._refusal_read is not None and b._refusal_read.final is not None, b._refusal_read
    finally:
        gate.set()
        b.shutdown()
        roon.close()


def test_p13_the_reads_armed_at_a_played_takeover_wait_for_a_stopped_take_that_moved(fake, listens, monkeypatch,
                                                                                     tmp_path):
    """The reads armed at D3's verdict (review round 2's P-b): Roon took
    HQPlayer with a track it plays. HQPlayer's log is read again only with
    HQPlayer stopped and the take moved since — never at Roon's own pause
    and Stop of the very track it took HQPlayer with (the take unmoved since
    the takeover), nor while Roon's next track plays (HQPlayer not stopped)."""
    _logged(monkeypatch, tmp_path)
    reads = []
    real = diag.read_log

    def counted(*a, **k):
        if sys._getframe(1).f_code.co_name == "_other_refusal":
            reads.append(round(time.monotonic(), 2))
        return real(*a, **k)
    monkeypatch.setattr(diag, "read_log", counted)
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)       # D3: Roon's first pick plays
        assert ticks is not None, "the node never said external"
        assert _wait(lambda: b._refusal_read is not None, timeout=5), "no reads armed at D3's verdict"
        monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 2)       # the canary reads the playlist every other tick
        roon.pause(stop_after=1.0)                            # Roon's pause, its own Stop a second later
        assert _wait(lambda: fake.state == int(PlaybackState.STOPPED), timeout=5)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3 and any(c == "PlaylistGet" for c, _ in fake.commands[k:]),
              limit=10)
        at_stop = len(reads)
        roon.resume()                                         # a new stream that plays: the take moves, playing
        assert _wait(lambda: fake.state == PLAYING and fake.position >= 2, timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=10)
        _observed("P13-D3-reads", at_stop=at_stop, playing=len(reads) - at_stop)
        assert at_stop == 0, "the log read at Roon's pause and Stop of the track it took HQPlayer with"
        assert not reads, "the log read while Roon's next track plays"
    finally:
        b.shutdown()
        roon.close()


def test_a_start_cut_at_its_first_answer_by_roons_refused_takeover_is_no_refusal(fake, listens, monkeypatch):
    """Review round 2's fix on F7's road: the node's tap on slot 3 says
    PLAYING at 0 s while HQPlayer builds it (a listen of its own, nothing
    moved yet: D3.2); Roon's start comes then — its stream refused at its
    Play (A8) — so the tick that judges the takeover is also the one the tap
    stopped at its start on, the close reads (Roon's playlist) taken there.
    The tap is judged on what HQPlayer did with it before — the takeover cut
    it — never on Roon's playlist ("HQPlayer refused the file: … did not
    keep it")."""
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        assert b.stop()
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped" and b._attempt is None, timeout=15)
        fake.start_polls = 100                     # the tap's start: PLAYING at 0 s while it builds
        assert b.select(3)
        tap = b._attempt
        assert tap is not None and tap.intent == "select"
        assert _wait(lambda: b._listen is not None and b._listen.item is mgr.queue.item_at(3), timeout=5), \
            "the tap's start was never read playing"
        roon.play_track()                          # Roon's start: refused at its Play
        assert _wait(lambda: tap.verdict is not None, timeout=20), "the tap was never judged"
        st = mgr._latest_status
        _observed("tap-F7", verdict=(tap.end, tap.verdict["code"]), resume=st.get("resume"))
        assert tap.verdict["code"] != "rejected", tap.verdict
        assert (st.get("resume") or {}).get("index") == 3 and tap.ticks and not tap.moved()
    finally:
        b.shutdown()
        roon.close()


def test_p7_a_queue_edit_in_f7s_state_keeps_the_row(fake, listens, monkeypatch, tmp_path):
    """F7's state with the refusal said; the person appends a track in the
    node: every status pushed meanwhile that offers the other app's sheet
    says the refusal too — the row never stands down for the Why button."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    pushed = []
    real = mgr._push_status

    def push(data):
        pushed.append(dict(data))
        return real(data)
    monkeypatch.setattr(mgr, "_push_status", push)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
        k = len(pushed)
        from test_hqp_backend import _item
        mgr.append([_item("E:/Music/A/09.flac", 9)])
        playback_clocks.passes(2.5)
        seen = [(p.get("state"), p.get("track_index"), (p.get("diagnosis") or {}).get("code"),
                 _refused_said(p)) for p in pushed[k:]]
        _observed("P7-idle", seen=seen)
        assert all(code != "other_refused" or other for _s, _i, code, other in seen), (
            "a status offering the other app's sheet without its row")
    finally:
        b.shutdown()
        roon.close()


def test_p7_a_cause_the_log_named_before_the_takeover_is_not_the_other_apps(fake, listens, monkeypatch,
                                                                                 tmp_path):
    """F7's state as Desktop 6 leaves it (A8: stopped on track 0, no URI):
    HQPlayer's log names no known refusal for Roon's track — its line is one
    the node does not know — while an older line, from before the node's
    own track played, names a filter's rate refusal. The row says the
    refusal the log named for the other app's track (P7): none here, never
    the older line's."""
    from config import settings
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><log enabled="1"/></hqplayer>')
    (tmp_path / "HQPlayer6Desktop.log").write_text(
        "& 2026/11/02 17:00:00 Requested filter not possible with this rate combination 44100/49152000, stop\n"
        "& 2026/11/02 17:59:00 AddURI(): E:/Music/A/02.flac\n"
        "& 2026/11/02 18:00:00 Unknown source format, stop\n")
    fake.raw_streams = "uri"
    fake.rests_nowhere = True
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 2, timeout=10), "no F7 spot"
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        st = mgr._latest_status
        _observed("P7-old-line", other_refused=_refused_said(st), state=st.get("state"),
                  resume=st.get("resume"))
        assert _refused_said(st) is None, "an older line's refusal said as the other app's"
    finally:
        b.shutdown()
        roon.close()


def test_p11_the_slot_play_loads_at_no_slot_follows_its_track_through_a_queue_edit(tmp_path, proxy, renderers,
                                                                                       nodes, quality):
    """Ours at no slot; the queue's slot the next Play loads is Track 2's
    (slot 1). The person then puts a track at the queue's head: the slot
    follows its track, as every slot the node holds does through a queue
    edit — Play loads Track 2 (now slot 2), never the inserted track."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    q.insert_after(0, [track(tmp_path, 9, seconds=60.0)])
    n.backend.queue_changed("insert")
    r.stage.reads(1)
    assert n.backend.play()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index >= 1, seconds=10, what="a slot loaded")
    _observed("P11-edit", slot=n.last.queue_index, meta=("Track 2" in r.meta, "Track 9" in r.meta))
    assert "Track 2" in r.meta and n.last.queue_index == 2, "Play loaded the inserted track's slot"


def test_p11_the_slot_play_loads_at_no_slot_removed_leaves_play_what_the_queue_has_there(tmp_path, proxy, renderers,
                                                                                       nodes, quality):
    """...and with its track gone from the queue too, the last one, Play loads
    the last there is — its number lay past the queue's end, and Play did
    nothing — while what sounds at no slot keeps its second and its length."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes, slot=2)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0 and n.last.position >= 12, seconds=8, what="ours at no slot")
    was = n.last
    q.remove(2)
    n.backend.queue_changed("remove")
    assert n.last.state == "playing" and n.last.queue_index == 0
    assert n.last.position >= was.position and n.last.length == was.length
    assert n.backend.play()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1, seconds=10, what="a slot loaded")
    assert "Track 1" in r.meta


def test_b_another_nodes_stream_on_this_host_is_no_uri_of_ours(tmp_path, proxy, renderers, nodes, quality):
    """Round 3's H6 reads a URI of ours by this node's own media address —
    host and port: another node's stream on the same host (the launcher's
    proxy beside the Docker node's) played by the renderer is another app's
    still."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    host, _, rest = ours.partition("//")[2].partition("/")
    r.uri, r.meta, r.state = f"http://{host.split(':')[0]}:1/{rest}", meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    r.stage.reads(2)
    assert n.last.extra.get("source") == "external"


def test_b_a_queue_edit_at_no_slot_arms_nothing(tmp_path, proxy, renderers, nodes, quality):
    """Ours at no slot: a queue edit meanwhile arms no next after it — its end
    advances nothing, and the renderer would roll into what was armed."""
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    wait_for(lambda: n.last.extra.get("source") != "external" and n.last.queue_index == 0, timeout=6,
             what="ours at no slot")
    mark = len(r.calls)
    q.insert_after(0, [track(tmp_path, 4, seconds=60.0)])
    n.backend.queue_changed("insert")
    r.stage.reads(2)
    assert not [a for a, kw in r.calls[mark:] if a == "SetNextAVTransportURI" and kw.get("NextURI")]


def test_p7_the_row_goes_with_the_spot_it_was_read_under(fake, listens, monkeypatch, tmp_path):
    """The refusal is said under the spot it was read with: a Seek that moves
    the spot (L12: nothing sent) leaves the row unsaid — the next word is
    the person's, not HQPlayer's refusal."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        _wait(lambda: _refused_said(mgr._latest_status), timeout=10)
        assert b.seek(30)
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("position") == 30
                     and not _refused_said(mgr._latest_status), 6), mgr._latest_status
    finally:
        b.shutdown()
        roon.close()


# -- the last body's review round 2 ------------------------------------------------------------

def _opus_no_slot(tmp_path, renderers, nodes, quality, monkeypatch, stored):
    """A phone that does not seek Opus itself (remembered, N-7) plays slot 1 (Track 1) in opus_96; another controller
    takes it; the person removes Track 1; the renderer plays Track 1's URI again by itself: ours at no slot (P11)."""
    monkeypatch.setattr(transcode, "opus_path_for_file", lambda path, q, ss=0.0: path)
    quality["q"] = "opus_96"
    r = renderers(sink=PHONE_SINK, reports=lambda uri, didl: (didl or 60.0) - FakeRenderer.offset(uri))
    stored["output.dlna_opus_seek"] = {r.udn.lower(): False}
    q = CanonicalQueue()
    tracks = [track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert q.remove(1) is tracks[0]
    n.backend.queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    return r, n, q, ours.split("/file/")[1].split("?")[0]


def test_a_an_opus_seek_at_no_slot_names_no_queued_track(tmp_path, proxy, renderers, nodes, quality,
                                                             monkeypatch, stored):
    """P11 (b): ours at no slot — Now Playing names it with no slot, no listen kept. A Seek there in an Opus stream
    the renderer does not seek itself reloads the stream from the second (?ss=): whatever it does, no status may name
    a queued slot while the renderer plays the removed track's stream."""
    r, n, q, removed = _opus_no_slot(tmp_path, renderers, nodes, quality, monkeypatch, stored)
    k = len(n.statuses)
    n.backend.seek(30)
    r.stage.reads(4)
    named = [(s.state, s.queue_index, round(s.position, 1)) for s in n.statuses[k:] if s.queue_index]
    _observed("A", renderer=(r.state, r.uri[-40:], removed in r.uri, "Track 2" in r.meta),
              named=named[-4:], unslotted=n.backend._unslotted is not None, index=n.backend._index)
    assert not (removed in r.uri and named), (
        f"the removed track's stream plays ({r.uri[-40:]}) while the status names slot(s) {named[-3:]}")


def test_a2_an_opus_seek_at_no_slot_announces_no_queued_track(tmp_path, proxy, renderers, manager, heard,
                                                                  quality, monkeypatch):
    """The same through the manager and the play tracker: no now-playing and no listen of the queued track that
    took the removed one's slot (P11 (b): no listen of it is kept)."""
    listened, lastfm = heard
    monkeypatch.setattr(transcode, "opus_path_for_file", lambda path, q, ss=0.0: path)
    quality["q"] = "opus_96"
    r = renderers(sink=PHONE_SINK, reports=lambda uri, didl: (didl or 60.0) - FakeRenderer.offset(uri))
    manager.store["output.dlna_opus_seek"] = {r.udn.lower(): False}
    _on_renderer(manager, r, [track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)])
    _playing_at(manager, r, 3)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: manager.latest_status.get("source") == "external", timeout=6, what="external")
    assert manager.queue.remove(1) is not None
    manager.backend().queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    plays_until(r, lambda: manager.latest_status.get("source") != "external"
                and manager.latest_status.get("track_index") == 0
                and manager.latest_status.get("state") == "playing", seconds=6, what="ours at no slot")
    before = list(lastfm)
    manager.backend().seek(30)
    r.stage.reads(4)
    st = manager.latest_status
    _observed("A2", lastfm=lastfm[len(before):], status=(st.get("state"), st.get("track_index"), st.get("song")),
              renderer=r.uri[-40:])
    assert ("update_now_playing", "Track 2") not in lastfm[len(before):], (
        "Track 2 announced as playing while the removed Track 1's stream plays")


def _log(tmp_path, monkeypatch, text):
    from config import settings
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><log enabled="1"/></hqplayer>')
    (tmp_path / "HQPlayer6Desktop.log").write_text(text)


def test_e_a_play_at_no_slot_that_hands_nothing_over_leaves_it_at_no_slot(tmp_path, proxy, renderers, nodes,
                                                                             quality):
    """Ours at no slot (Track 1, removed, played again by the renderer itself); the queue's slots after it are
    streams whose tokens the proxy no longer holds (evicted): the person's Play walks them and hands the renderer
    nothing — it plays the removed track on. P11 (b): Now Playing names it with no slot and no listen of it is kept —
    never a queued slot said playing over the removed track's stream."""
    from test_dlna_backend import streamed
    r = renderers()
    q = CanonicalQueue()
    t1 = track(tmp_path, 1, seconds=60.0)
    q.replace([t1, streamed(proxy, 2, cover_url="", seconds=60.0), streamed(proxy, 3, cover_url="", seconds=60.0)])
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    ours, meta = r.uri, r.meta
    removed = ours.split("/file/")[1].split("?")[0]
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert q.remove(1) is t1
    n.backend.queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    for tok in ("stream2", "stream3"):
        proxy._entries.pop(tok, None)              # evicted: nothing the proxy can serve
    k = len(n.statuses)
    assert n.backend.play()
    r.stage.reads(4)
    named = [(s.state, s.queue_index, round(s.position, 1)) for s in n.statuses[k:]
             if s.state == "playing" and s.queue_index]
    _observed("E", renderer=(r.state, removed in r.uri), named=named[-4:],
              last=(n.last.state, n.last.queue_index, n.last.extra.get("song"), n.last.extra.get("error")),
              sent=_sent(r, 0)[-4:])
    assert not (removed in r.uri and r.state == "PLAYING" and named), (
        f"the removed track plays on while the status names slot(s) {named[-3:]}")


def test_b2_the_nodes_own_judged_refusal_is_not_the_other_apps(fake, listens, monkeypatch, tmp_path):
    """B with the node's own refusal a real attempt: the node's tap on slot 1 refused at its rate (its log read,
    "No suitable output rate for 48000" its cause), its tap on slot 2 playing; then Roon's track refused with a line
    the node does not know, Desktop 6 resting on no entry. The row never says the node's own refusal (P7)."""
    from playback import manager as manager_mod
    path = tmp_path / "HQPlayer6Desktop.log"
    _log(tmp_path, monkeypatch,
         "& 2026/11/02 17:58:00 Playlist add file: E:/Music/A/01.flac\n"
         "& 2026/11/02 17:58:00 Playlist add file: E:/Music/A/02.flac\n"
         "& 2026/11/02 17:58:00 Playlist add file: E:/Music/A/03.flac\n"
         "& 2026/11/02 17:58:01 Play (0/0)\n"
         "& 2026/11/02 17:58:01 No suitable output rate for 48000, stop\n")
    fake.raw_streams = "uri"
    fake.rests_nowhere = True
    fake.refuse_play.add("A/01.flac")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(1)
        assert _wait(lambda: any(a.intent != "other" and a.hqp_log and (a.hqp_log.get("cause") or {}).get("code")
                                 == "no_output_rate" for a in diag.attempts()), timeout=15), \
            [(a.intent, a.verdict, bool(a.hqp_log)) for a in diag.attempts()]
        fake.refuse_play.discard("A/01.flac")
        fake.refuse_play.add("stream.raw")
        with open(path, "a") as log:
            log.write("& 2026/11/02 17:58:05 Play (1/0)\n")
        assert b.select(2)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 2
                     and tracker._play_session is not None and tracker._play_session.max_position >= 3)
        with open(path, "a") as log:
            log.write(f"& 2026/11/02 18:00:00 Playlist add URI: http://127.0.0.1:30000/{1:032x}/stream.raw\n"
                      "& 2026/11/02 18:00:00 Play (-1/0)\n"
                      "& 2026/11/02 18:00:00 Unknown source format, stop\n")
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 2, timeout=10), \
            mgr._latest_status
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=15)
        st = mgr._latest_status
        _observed("B2", other_refused=_refused_said(st), state=st.get("state"), resume=st.get("resume"))
        assert "48 kHz" not in (_refused_said(st) or ""), (
            f"the node's own judged refusal said as the other app's: {_refused_said(st)!r}")
    finally:
        b.shutdown()
        roon.close()


def test_f_the_row_goes_with_the_spot_its_track_took_out_of_the_queue(fake, listens, monkeypatch, tmp_path):
    """P12 (a): the row only in F7's state — beside the takeover's spot while that spot stands (_other_refused).
    The person removes the spot's track from the queue (F7: a queue edit that removes the item erases the spot): the
    spot is gone, and so is F7's state — no row."""
    _log(tmp_path, monkeypatch, "& 2026/11/02 18:00:00 No suitable output rate for 96000, stop\n")
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
        n = _mark(fake, roon)
        assert mgr.remove(2)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=15)
        st = mgr._latest_status
        _observed("F", status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume",
                                                             "output_event")},
                  spot=b._spot_at(), node_commands=_node_commands(fake, n, roon))
        assert st.get("resume") is None, "the spot stands with its track out of the queue"
        assert _refused_said(st) is None, f"the row stands with no spot: {_refused_said(st)!r}"
    finally:
        b.shutdown()
        roon.close()


def test_e2_a_play_at_no_slot_that_hands_nothing_over_announces_no_queued_track(tmp_path, proxy, renderers,
                                                                                    manager, heard, quality):
    """E through the manager and the play tracker: no now-playing, no scrobble of the stream slot the walk ended
    on while the removed Track 1 plays on (P11 (b): no listen of it is kept)."""
    from test_dlna_backend import streamed
    listened, lastfm = heard
    r = renderers()
    _on_renderer(manager, r, [track(tmp_path, 1, seconds=60.0), streamed(proxy, 2, cover_url="", seconds=60.0),
                              streamed(proxy, 3, cover_url="", seconds=60.0)])
    _playing_at(manager, r, 3)
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: manager.latest_status.get("source") == "external", timeout=6, what="external")
    assert manager.queue.remove(1) is not None
    manager.backend().queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(40.0)
    r._run(r._changed())
    plays_until(r, lambda: manager.latest_status.get("source") != "external"
                and manager.latest_status.get("track_index") == 0
                and manager.latest_status.get("state") == "playing", seconds=6, what="ours at no slot")
    for tok in ("stream2", "stream3"):
        proxy._entries.pop(tok, None)
    before = list(lastfm)
    assert manager.backend().play()
    r.stage.reads(4)
    st = manager.latest_status
    _observed("E2", lastfm=lastfm[len(before):], status=(st.get("state"), st.get("track_index"), st.get("song")))
    assert not [c for c in lastfm[len(before):] if c[1] in ("Stream 2", "Stream 3")], (
        f"a stream slot announced while the removed Track 1 plays: {lastfm[len(before):]}")


def test_g_roons_refused_track_played_after_all_leaves_no_row(fake, listens, monkeypatch, tmp_path):
    """A pin (mutant L6): F7's state with the row; the rate set right in HQPlayer, Roon's Play sent again plays that
    very entry — the same playlist — and Roon stops it. HQPlayer refused nothing of what rests there now: no row."""
    _log(tmp_path, monkeypatch, "& 2026/11/02 18:00:00 No suitable output rate for 96000, stop\n")
    fake.raw_streams = "uri"
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        roon.play_track()
        for _ in range(6):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
        fake.refuse_play.clear()                   # the rate set right in HQPlayer
        roon.play_again()
        assert _wait(lambda: fake.state == PLAYING and fake.position >= 2, timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=10)
        roon.stop()
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        st = mgr._latest_status
        _observed("G", status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume",
                                                             "output_event")},
                  hqplayer=(fake.state, fake.playlist[-1][-30:] if fake.playlist else None))
        assert _refused_said(st) is None, "a refusal said of the track HQPlayer played after all"
    finally:
        b.shutdown()
        roon.close()


def test_h_an_opus_seeks_uri_at_no_slot_keeps_its_own_length(tmp_path, proxy, renderers, nodes, quality,
                                                                 monkeypatch, stored):
    """A pin (round 1's L6, the length at no slot): Track 1 (60 s) reloaded from 20 s (?ss=20, a renderer that does
    not seek Opus itself); another controller takes the renderer; Track 1 removed; the renderer plays that ?ss=20 URI
    again by itself — ours at no slot. Its length is the stream's offset plus what the renderer reports of it (60 s),
    never the length of the queued track now at that slot (Track 2, 90 s)."""
    monkeypatch.setattr(transcode, "opus_path_for_file", lambda path, q, ss=0.0: path)
    quality["q"] = "opus_96"
    r = renderers(sink=PHONE_SINK, reports=lambda uri, didl: (didl or 60.0) - FakeRenderer.offset(uri))
    stored["output.dlna_opus_seek"] = {r.udn.lower(): False}
    q = CanonicalQueue()
    tracks = [track(tmp_path, 1, seconds=60.0), track(tmp_path, 2, seconds=90.0), track(tmp_path, 3, seconds=60.0)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 2,
                what="slot 1 playing")
    assert n.backend.seek(20)
    plays_until(r, lambda: "ss=20" in r.uri and r.state == "PLAYING" and n.last.state == "playing"
                and n.last.position >= 21, what="reloaded from ?ss=20")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert q.remove(1) is tracks[0]
    n.backend.queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(5.0)
    r._run(r._changed())
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    r.stage.reads(3)                                # the poll's readings of it
    _observed("H", length=n.last.length, position=round(n.last.position, 1), uri=r.uri[-24:])
    assert n.last.length == 60, f"length {n.last.length} at no slot — not the ?ss=20 stream's track"


def test_b_the_end_at_no_slot_the_poll_finds_advances_nothing(tmp_path, proxy, renderers, nodes, quality):
    """Ours at no slot, its end found by the position poll — the renderer's
    events gone quiet before it: nothing advances, no load of the queue's
    next (the queue's slot and one after it stand)."""
    r = renderers()
    q = CanonicalQueue()
    tracks = [track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert q.remove(1) is tracks[0]
    n.backend.queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(50.0)
    r._run(r._changed())
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.queue_index == 0
                and n.last.position >= 50, what="ours at no slot, the poll's reading taken")
    r.notifying = False
    mark = len(r.calls)
    plays_until(r, lambda: r.state == "STOPPED", seconds=15, what="its end")
    r.stage.reads(3)
    assert not [a for a in _sent(r, mark) if a == "SetAVTransportURI"], "its end loaded the queue's next"


# -- the last body's review round 3 (the last) --------------------------------------------------

def _f7(fake, monkeypatch, tmp_path, *, rests_nowhere=False):
    """F7's state as P7 builds it: the node plays slot 2, Roon's track refused,
    its Play sent again; the row said."""
    _logged(monkeypatch, tmp_path)
    fake.raw_streams = "uri"
    fake.rests_nowhere = rests_nowhere
    fake.refuse_play.add("stream.raw")
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    uri = roon.play_track()
    for _ in range(6):
        roon.play_again()
        playback_clocks.passes(0.15)
    assert _wait(lambda: _refused_said(mgr._latest_status), timeout=10), "no refusal said at F7"
    return roon, mgr, b, uri


def _roon_plays_again(fake, roon, times=4):
    """A8: Roon's Play sent again on its refused track, 4–5 a second."""
    for _ in range(times):
        roon.play_again()
        playback_clocks.passes(0.25)


@pytest.mark.parametrize("nowhere", [False, True])
@pytest.mark.parametrize("word", ["append", "replace", "radio"])
def test_a_the_persons_queue_words_in_f7s_state_send_roons_playlist_nothing(fake, listens, monkeypatch,
                                                                                tmp_path, word, nowhere):
    """F7's state (Roon's track refused, its Play sent again, the takeover's
    spot standing, P12's row said). The person's words for the queue — an
    append, a new queue without play, the radio's clear — are the queue's
    alone, as while HQPlayer rests on Roon's stream (round 3 of the answers'
    L4, _rests_on_another): nothing goes into Roon's playlist, Roon's Play
    plays none of ours, and the row (only in F7's state) stays."""
    roon, mgr, b, uri = _f7(fake, monkeypatch, tmp_path, rests_nowhere=nowhere)
    try:
        n = _mark(fake, roon)
        if word == "append":
            assert mgr.append([_item("E:/Music/B/09.flac", 9)]) == 1
        elif word == "replace":
            mgr.replace_queue([_item("E:/Music/C/01.flac", 21), _item("E:/Music/C/02.flac", 22)], play=False)
        else:
            mgr.clear_for_radio(lambda: None, station=lambda: None)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        sent, held = _node_commands(fake, n, roon), list(fake.playlist)
        _roon_plays_again(fake, roon)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=15)
        st = mgr._latest_status
        ours_plays = (fake.state == PLAYING and 1 <= fake.track <= len(fake.playlist)
                      and fake.playlist[fake.track - 1].startswith("file:///"))
        _observed("A", word=word, nowhere=nowhere, node_commands=sent, playlist=[u[-22:] for u in held],
                  after=[u[-22:] for u in fake.playlist], hqplayer=(fake.state, fake.track),
                  ours_plays=ours_plays, row=_refused_said(st),
                  status=(st.get("state"), st.get("track_index"), (st.get("resume") or {}).get("index")),
                  mirror=b._mirror)
        # A new queue takes the spot with its item (F7: what erases it), and the row
        # with it (P12: only in F7's state); an append and the radio's clear keep both
        row = word == "replace" or _refused_said(st)
        assert sent == [] and held and held[0] == uri and not ours_plays and row, (
            f"{word} in F7's state: node sent {sent}, playlist {[u[-22:] for u in held]}, ours plays under "
            f"Roon's Play: {ours_plays}, row: {_refused_said(st)!r}")
    finally:
        b.shutdown()
        roon.close()


def test_b_the_sheet_names_roons_uri_where_desktop6_rests_on_no_entry(fake, listens, monkeypatch, tmp_path):
    """Round 1's L6 as built ("the sheet of another app's track names its
    URI"), on F7's state as Desktop 6.1.1 recorded it (A8: stopped on track 0,
    no URI between Roon's refused attempts): the attempt kept for the refusal
    names Roon's stream — the entry HQPlayer's playlist held at the verdict."""
    roon, mgr, b, uri = _f7(fake, monkeypatch, tmp_path, rests_nowhere=True)
    try:
        st = mgr._latest_status
        att = diag.find(st["diagnosis"]["id"])
        _observed("B", row=_refused_said(st), uri=(att.facts or {}).get("uri"),
                  expected=(att.facts or {}).get("expected_uri"))
        assert (att.facts or {}).get("uri") == uri, f"the sheet names URI {(att.facts or {}).get('uri')!r}"
    finally:
        b.shutdown()
        roon.close()


def test_c_an_earlier_attachments_uri_the_renderer_moves_to_while_the_node_plays_is_ours(
        tmp_path, proxy, renderers, nodes, quality):
    """Round 3's H6 (the evening's answer, P11's): a URI an earlier attachment
    handed is ours too — where its token names a track still queued, ours at
    that slot. The node plays slot 1; the renderer's own controls (its
    recently-played list) play slot 3's URI, one this attachment never handed:
    ours at slot 3 — never "another app" over a track of ours that the node's
    Pause cannot reach."""
    from playback.queue import CanonicalQueue
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)])
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    wait_for(lambda: r.next_uri, timeout=5, what="slot 2 armed")
    earlier = n.backend._url_for(q.item_at(3), "lossless")
    assert earlier not in n.backend._handed
    r.uri, r.meta, r.state = earlier, "", "PLAYING"
    r.plays_from(0.0)
    r._run(r._changed())
    r.stage.reads(3)
    st = n.last
    mark = len(r.calls)
    assert n.backend.pause()
    r.stage.reads(1)
    _observed("C", status=(st.state, st.queue_index, st.extra.get("source"), _said_spot(st)),
              external=n.backend._external, pause_sent=_sent(r, mark), renderer=(r.state, r.uri[-30:]))
    assert st.extra.get("source") != "external" and st.queue_index == 3 and "Pause" in _sent(r, mark), (
        f"slot 3's URI of ours said {st.extra.get('source')!r} at slot {st.queue_index}; "
        f"the node's Pause sent {_sent(r, mark)}")


def _opus_no_slot_seeking(tmp_path, renderers, nodes, quality, monkeypatch, stored, **renderer):
    """As _opus_no_slot, on a renderer remembered to seek an Opus stream itself (N-7): ours at no slot (P11) on
    Track 1's Opus stream, Track 1 removed. Returns (renderer, node, the removed track's token)."""
    from playback.queue import CanonicalQueue
    from streaming import transcode
    monkeypatch.setattr(transcode, "opus_path_for_file", lambda path, q, ss=0.0: path)
    quality["q"] = "opus_96"
    r = renderers(sink=PHONE_SINK, reports=lambda uri, didl: (didl or 60.0) - FakeRenderer.offset(uri))
    for k, v in renderer.items():
        setattr(r, k, v)
    stored["output.dlna_opus_seek"] = {r.udn.lower(): True}
    q = CanonicalQueue()
    tracks = [track(tmp_path, i, seconds=60.0) for i in (1, 2, 3)]
    q.replace(tracks)
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 3,
                what="slot 1 playing")
    ours, meta = r.uri, r.meta
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert q.remove(1) is tracks[0]
    n.backend.queue_changed("remove")
    r.stage.reads(1)
    r.uri, r.meta, r.state = ours, meta, "PLAYING"
    r.plays_from(10.0)
    r._run(r._changed())
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    return r, n, ours.split("/file/")[1].split("?")[0]


def test_d_an_opus_seek_refused_at_no_slot_loads_nothing(tmp_path, proxy, renderers, nodes, quality,
                                                            monkeypatch, stored):
    """Round 2's M1 where a renderer seeks Opus itself and answers the Seek with 710 (no such seek mode): at no
    slot nothing is loaded again (_opus_refused) — the removed track's stream is never handed over under the queue's
    slot, and no status names a queued slot while it plays."""
    r, n, removed = _opus_no_slot_seeking(tmp_path, renderers, nodes, quality, monkeypatch, stored)
    r.faults["Seek"] = [710]
    k = len(n.statuses)
    n.backend.seek(30)
    r.stage.reads(4)
    named = [(s.state, s.queue_index) for s in n.statuses[k:] if s.queue_index]
    _observed("D", renderer=(r.state, removed in r.uri, "ss=" in r.uri), named=named[-3:],
              seeks=len(r.called("Seek")))
    assert len(r.called("Seek")) == 1 and not (removed in r.uri and named), (
        f"the removed track's stream ({r.uri[-30:]}) said at slot(s) {named[-3:]}")


def test_e_an_opus_seek_unlanded_at_no_slot_loads_nothing(tmp_path, proxy, renderers, nodes, quality,
                                                             monkeypatch, stored):
    """Round 2's M1 where a renderer remembered to seek Opus plays on at a Seek (not seen landing by the deadline,
    _seek_unlanded): at no slot nothing is loaded again — no status names a queued slot while the removed track's
    stream plays."""
    r, n, removed = _opus_no_slot_seeking(tmp_path, renderers, nodes, quality, monkeypatch, stored,
                                          opus_seek="ignores")
    k = len(n.statuses)
    n.backend.seek(40)
    r.stage.reads(24)                   # past the Seek's deadline (20 s), and what the node makes of it
    named = [(s.state, s.queue_index) for s in n.statuses[k:] if s.queue_index]
    _observed("E", renderer=(r.state, removed in r.uri, "ss=" in r.uri), named=named[-3:],
              seeks=len(r.called("Seek")))
    assert len(r.called("Seek")) == 1 and not (removed in r.uri and named), (
        f"the removed track's stream ({r.uri[-30:]}) said at slot(s) {named[-3:]}")


def test_f_the_row_stands_through_roons_play_sent_again(fake, listens, monkeypatch, tmp_path):
    """P12 (a): the row shown in F7's state — and A8's cycle goes on in it: Roon's Play sent again 4–5 a second on
    the track HQPlayer refused, every tick reading HQPlayer's playlist (the take moving). The playlist is the one the
    refusal was read on: the row stays."""
    roon, mgr, b, uri = _f7(fake, monkeypatch, tmp_path)
    try:
        seen = []
        for _ in range(12):
            roon.play_again()
            playback_clocks.passes(0.25)
            seen.append(_refused_said(mgr._latest_status))
        _observed("F", seen=[bool(s) for s in seen], playlist=[u[-22:] for u in fake.playlist])
        assert all(seen), f"the row stood down in F7's state: {[bool(s) for s in seen]}"
    finally:
        b.shutdown()
        roon.close()


def test_g_a_play_at_no_slot_says_the_slot_its_load_takes(tmp_path, proxy, renderers, nodes, quality,
                                                              monkeypatch):
    """Round 2's M2 (_emit_now's no-slot branch yields to a load of ours): ours at no slot, the person's Play loads
    the queue's slot, its stream readied slowly — every "loading" said meanwhile names that slot, never no slot
    under the removed track's name."""
    from test_roon_coexistence import _gated_serve, _removed_tracks_uri_played_again
    r, n, q = _removed_tracks_uri_played_again(tmp_path, renderers, nodes)
    plays_until(r, lambda: n.last.extra.get("source") != "external" and n.last.state == "playing"
                and n.last.queue_index == 0, seconds=6, what="ours at no slot")
    gate = _gated_serve(n, monkeypatch)
    k = len(n.statuses)
    assert n.backend.play()
    wait_for(lambda: any(s.state == "loading" for s in n.statuses[k:]), timeout=5, what="the load")
    r.stage.reads(2)
    loading = [(s.state, s.queue_index, s.extra.get("song")) for s in n.statuses[k:] if s.state == "loading"]
    gate.set()
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1, seconds=10, what="slot 1 playing")
    _observed("G", loading=loading[-4:])
    assert loading and all(idx == 1 for _st, idx, _song in loading), f"the load said at {loading[-4:]}"



# -- ROON-COEX-4: the owner's listening check (§12.5, §12.6) --------------------------

def _near_its_end(fake, reads=3):
    """The entry HQPlayer plays ends `reads` Status reads from now: the reads
    before that find it in its last seconds."""
    with fake._lock:
        fake.length = int(fake.position) + reads


def _fast_verdicts(monkeypatch):
    """A tap's window of 1.5 s and an advance's deadline two seconds after its
    stopped tick, the canary's own turn out of the way."""
    monkeypatch.setattr(diag, "OBSERVE_S", 1.5)
    monkeypatch.setattr(diag, "ADVANCE_BUILD_S", 1.0)
    monkeypatch.setattr(diag, "ADVANCE_DELAY_S", 0.5)
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)


def _roon_started_since_the_last_read(fake):
    """Roon's whole start — Stop, clear, its stream, Play — as the next Status
    read finds it. Called under the fake's lock, beside what HQPlayer did by
    itself in the same status interval."""
    fake.playlist, fake.track, fake.position = ["http://127.0.0.1:30000/" + "f" * 32 + "/stream.raw"], 1, 0.0
    fake._took()
    fake.state = PLAYING


def _advances(seen: set) -> list:
    return [a for a in diag.attempts() if a.id not in seen and a.intent == "advance"]


def test_hqplayers_own_next_onto_roons_entry_behind_ours_is_a_takeover_never_an_advance_of_ours(
        fake, listens, monkeypatch):
    """The owner's 15:45:52 (the run folder DAY10/listen-1: HQPlayer's log and
    its Status, a second apart). Roon's Play on the link it kept (F9) put its
    stream behind our track without a Stop: HQPlayer's playlist was [ours,
    Roon's]. At our track's end HQPlayer made its own Next onto that entry,
    whose stream Roon's Core served no more (HQPlayer's log: a 404, then its
    own stop), and Roon dialled anew and played four seconds later. The node
    read the stopped tick — the take one more, our entry in its last seconds,
    one after it — as HQPlayer's own advance onto an entry of ours, and judged
    its attempt on Roon's playlist: "HQPlayer refused the file".

    The take moved onto an entry the node never gave: a takeover, never an
    advance of ours — the playlist read at that tick tells. No attempt opens;
    our track had played out, so the spot is the slot after it, at 0; its
    listen is written whole; while HQPlayer rests on that playlist nothing of
    the queue's goes into it; and Play goes on at slot 3, never from the
    queue's head (15:46:18: file #01 again)."""
    writes, lastfm = listens
    _fast_verdicts(monkeypatch)
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        assert _wait(lambda: b._attempt is None, timeout=15), "the tap's attempt never closed"
        seen = {a.id for a in diag.attempts()}
        n = _mark(fake, roon)
        dead = roon.next_track()            # clear (HQPlayer keeps the entry it plays), its stream, Play: no Stop
        assert fake.playlist == [MIRROR[1], dead] and fake.state == PLAYING and fake.track == 1
        fake.refuse_play.add(dead.split("/")[3])
        _near_its_end(fake)
        assert _wait(lambda: fake.state == int(PlaybackState.STOPPED) and fake.track == 0, timeout=10)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=10)      # past an advance's deadline
        st = dict(mgr._latest_status)
        _observed("15:45:52", attempt=b._attempt is not None,
                  judged=[(a.intent, a.verdict["code"]) for a in diag.attempts() if a.id not in seen],
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume", "diagnosis",
                                                    "output_event")},
                  rows=[p["tid"] for p in _rows(writes)], node_commands=_node_commands(fake, n, roon))
        assert b._attempt is None and [a for a in diag.attempts() if a.id not in seen] == []
        assert st.get("diagnosis") is None
        assert (st["state"], st["track_index"], st.get("source")) == ("stopped", 3, None)
        assert st["resume"] == {"index": 3, "position": 0} and st["output_event"]["kind"] == "took"
        assert [p["tid"] for p in _rows(writes)] == ["track-2"] and tracker._play_session is None
        assert mgr.append([_item("E:/Music/B/09.flac", 9)]) == 1        # the queue's alone: not Roon's playlist
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert _node_commands(fake, n, roon) == [] and fake.playlist == [MIRROR[1], dead]
        event = st["output_event"]["id"]
        roon.play_track()                   # Roon dials anew and plays
        assert _wait(lambda: mgr._latest_status.get("source") == "external", timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        st = mgr._latest_status
        assert (st["state"], st["track_index"], st["resume"]) == ("stopped", 3, {"index": 3, "position": 0})
        assert st["output_event"] == {"id": event, "kind": "took"} and _rows(writes)[1:] == []
        mark = len(fake.commands)
        assert b.play()
        assert _wait(lambda: fake.state == PLAYING and fake.playlist[:3] == MIRROR and fake.track == 3
                     and mgr._latest_status.get("track_index") == 3, timeout=15)
        assert all(float(a["position"]) == 0 for c, a in fake.commands[mark:] if c == "Seek")
        assert _wait(lambda: mgr._latest_status.get("output_event") is None, timeout=10)
    finally:
        b.shutdown()
        roon.close()


@pytest.mark.parametrize("playlist, watched", [
    ("the queue's", True),                  # onto slot 3: HQPlayer's own advance, watched
    ("roon's entry behind ours", False),    # F9: an entry the node never gave — a takeover, no attempt
    ("cleared since", False),               # another controller's clear after HQPlayer's Next: none either
    ("not answered", True),                 # no playlist read at that tick: watched, as before
])
def test_hqplayers_own_advance_is_watched_only_onto_an_entry_the_node_gave(fake, playlist, watched):
    """_advance, at the stopped tick of HQPlayer's own Next from slot 2 in
    its last seconds: an attempt opens only where HQPlayer's playlist, as
    that tick read it, holds after the entry it played one the node gave —
    whatever became of the listen meanwhile (a Seek of the node's in those
    seconds ended its reading: no takeover is judged from it, and the attempt
    would still have been judged on the other controller's playlist)."""
    from playback import hqp_meter
    q, b = _three(fake)
    ours = [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
    listed, entry, total = {"the queue's": (ours, 2, 3),
                            "roon's entry behind ours": ([ours[1], "http://127.0.0.1:30000/1/stream.raw"], 1, 2),
                            "cleared since": ([], 2, 3), "not answered": (None, 2, 3)}[playlist]
    before = _st(PlaybackState.PLAYING, entry, 297.0, uri=ours[1], serial=5)
    before.tracks_total = total
    b._before, b._before_at = (before, (2, q.item_at(2), False)), 1.0
    att = b._advance(_st(PlaybackState.STOPPED, 0, 0.0, uri="", serial=6, length=0.0), 2.0, listed)
    try:
        assert (att is not None) is watched
        assert b._attempt is att
    finally:
        if att is not None:
            if att.follower is not None:
                att.follower.stop()
            hqp_meter.meter.unwatch(att.id)


def test_hqplayers_own_advance_onto_our_next_entry_that_lands_late_is_its_advance_still(fake, listens,
                                                                                       monkeypatch):
    """The neighbour: HQPlayer's own advance from slot 2 onto slot 3, its
    playlist the queue's — stopped on no entry through its tail and its build,
    past the attempt's deadline, then playing. The stopped tick's take moved
    with no command of the node's, so the playlist is read there too, and
    found the queue's: the advance's attempt opens, is judged at its
    deadline, and HQPlayer starting the entry on that take clears it — no
    takeover, no spot of one, the mirror in step."""
    writes, lastfm = listens
    _fast_verdicts(monkeypatch)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        assert _wait(lambda: b._attempt is None, timeout=15), "the tap's attempt never closed"
        seen = {a.id for a in diag.attempts()}
        fake.advance_polls = 6
        k = len(fake.commands)
        _near_its_end(fake)
        assert _wait(lambda: b._attempt is not None and b._attempt.advance is not None, timeout=10), \
            "HQPlayer's own advance was not watched"
        assert any(c == "PlaylistGet" for c, _ in fake.commands[k:]), "the advance's stopped tick was not read"
        assert _wait(lambda: _advances(seen), timeout=10), "the advance was never judged"
        late = _advances(seen)[0]
        first = late.verdict["code"]
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 3 and late.verdict["code"] == "played", timeout=20)
        st = mgr._latest_status
        _observed("advance-late", first=first, then=late.verdict["code"], mirror=b._mirror,
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume", "output_event")})
        assert first not in ("played", "interrupted") and late.cleared
        assert (st.get("source"), st.get("resume"), st.get("output_event")) == (None, None, None)
        assert b._mirror == "step" and not b._takeover and [p["tid"] for p in _rows(writes)] == ["track-2"]
    finally:
        b.shutdown()


@pytest.mark.parametrize("read", ["roon's start alone", "the advance's stopped tick first",
                                  "the advance's stopped tick first, roon's start refused"])
def test_an_advance_and_a_takeover_inside_one_status_interval(fake, listens, monkeypatch, read):
    """The neighbour: our track ends, HQPlayer makes its own Next onto slot 3
    (the queue's, its playlist intact), and Roon's whole start comes before
    the node reads again — or just after the one read that found HQPlayer
    stopped between the two entries, where an advance's attempt opened on
    what stood then. The read that finds Roon's entry playing, two takes past
    our listen, is the takeover: the track had played out, so the spot is
    slot 3 at 0; the attempt, where one opened, ends there as superseded —
    never judged on Roon's playlist, never kept. So where HQPlayer refuses
    Roon's stream and rests on its playlist, nothing of ours in it (the
    playlist read at that tick tells: review round 3's pin through the
    poller)."""
    writes, lastfm = listens
    _fast_verdicts(monkeypatch)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        assert _wait(lambda: b._attempt is None, timeout=15), "the tap's attempt never closed"
        seen = {a.id for a in diag.attempts()}
        _near_its_end(fake, reads=30)
        with fake._lock:
            fake.position = fake.length - 3.0
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=10)      # read in its last seconds
        att = None
        if read == "roon's start alone":
            with fake._lock:
                fake._end_of_track()
                _roon_started_since_the_last_read(fake)
        else:
            fake.advance_polls = 100
            with fake._lock:
                fake._end_of_track()
            assert _wait(lambda: b._attempt is not None and b._attempt.advance is not None, timeout=10), \
                "HQPlayer's own advance was not watched"
            att = b._attempt
            with fake._lock:
                _roon_started_since_the_last_read(fake)
                if read.endswith("refused"):
                    fake.state = int(PlaybackState.STOPPED)             # HQPlayer took its Play and stopped at once
        if read.endswith("refused"):
            assert _wait(lambda: mgr._latest_status.get("resume") is not None, timeout=10)
        else:
            assert _wait(lambda: mgr._latest_status.get("source") == "external", timeout=10)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 4, limit=10)      # past an advance's deadline
        st = mgr._latest_status
        _observed("advance+takeover", read=read, end=att and att.end, verdict=att and att.verdict,
                  status={k_: st.get(k_) for k_ in ("state", "track_index", "source", "resume", "diagnosis")})
        assert (st["state"], st["track_index"], st["resume"]) == ("stopped", 3, {"index": 3, "position": 0})
        assert st.get("diagnosis") is None and st["output_event"]["kind"] == "took"
        assert b._attempt is None and _advances(seen) == []
        if att is not None:
            assert (att.end, att.verdict["code"]) == ("superseded", "interrupted")
        assert [p["tid"] for p in _rows(writes)] == ["track-2"] and tracker._play_session is None
    finally:
        b.shutdown()


def test_a_takeover_read_past_the_advances_deadline_is_still_the_takeover(fake, listens, monkeypatch):
    """The same end, with the read that finds Roon's start coming after the
    advance's deadline — one poll's back-off late, here the clock moved past
    the deadline with no read between. That read is the takeover's whatever
    the clock says: before, the window was asked first in the pass and ended
    the attempt, which was then judged "HQPlayer could not play it" on
    Roon's entry (the neighbour above, red about one full run in fifteen).
    HQPlayer refuses Roon's stream and rests on its playlist, as there."""
    writes, lastfm = listens
    _fast_verdicts(monkeypatch)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    world = fake.world
    try:
        assert _wait(lambda: b._attempt is None, timeout=15), "the tap's attempt never closed"
        seen = {a.id for a in diag.attempts()}
        with world.stepping():
            _near_its_end(fake, reads=30)
            with fake._lock:
                fake.position = fake.length - 3.0
            world.reads(2)                                  # read in its last seconds
            fake.advance_polls = 100
            with fake._lock:
                fake._end_of_track()
            world.reads(1)                                  # stopped between the two entries: the advance watched
            att = b._attempt
            assert att is not None and att.advance is not None, "HQPlayer's own advance was not watched"
            with fake._lock:
                _roon_started_since_the_last_read(fake)
                fake.state = int(PlaybackState.STOPPED)     # HQPlayer took its Play and stopped at once
            world.clock.jump(att.advance["deadline"] - world.clock.monotonic() + 0.5)
            world.reads(1, seconds=0)                       # the one read that finds both
            assert (att.end, att.verdict["code"]) == ("superseded", "interrupted")
            world.reads(4)
        st = mgr._latest_status
        assert (st["state"], st["track_index"], st["resume"]) == ("stopped", 3, {"index": 3, "position": 0})
        assert st.get("diagnosis") is None and st["output_event"]["kind"] == "took"
        assert b._attempt is None and _advances(seen) == []
        assert [p["tid"] for p in _rows(writes)] == ["track-2"] and tracker._play_session is None
    finally:
        b.shutdown()


def test_roons_takeover_once_the_queues_last_slot_played_out_leaves_no_spot(fake, listens, monkeypatch):
    """The rest rule at the queue's end: the last slot played out and Roon
    took HQPlayer — no slot follows, so no spot, no event of a takeover, and
    Play does what it does at the queue's end: the queue from its head."""
    from playback import manager as manager_mod
    writes, lastfm = listens
    _fast_verdicts(monkeypatch)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(3)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3 and b._attempt is None
                     and tracker._play_session is not None, timeout=15)
        _near_its_end(fake, reads=30)
        with fake._lock:
            fake.position = fake.length - 3.0
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=10)
        with fake._lock:
            fake._end_of_track()
            _roon_started_since_the_last_read(fake)
        assert _wait(lambda: mgr._latest_status.get("source") == "external", timeout=10)
        st = mgr._latest_status
        assert (st["track_index"], st.get("resume"), st.get("output_event")) == (0, None, None)
        assert [p["tid"] for p in _rows(writes)] == ["track-3"]
        assert b.play()
        assert _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING and fake.track == 1, timeout=15)
    finally:
        b.shutdown()


def test_stopped_at_a_spot_the_status_is_at_its_second_of_its_tracks_length(fake, listens, monkeypatch):
    """Roon took HQPlayer from slot 2 and then stopped: HQPlayer rests,
    stopped, and gives 0 for position and length. The status at the spot says
    the spot's second of the track's length, as it did while Roon played —
    Now Playing's bar read 00:00 / 00:00 beside "Play resumes at 0:05"."""
    from playback import manager as manager_mod
    from playback.manager import PlaybackManager
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr = PlaybackManager()
    items = [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)]
    for it in items:
        it.duration_seconds = 329.0
    mgr.queue.replace(items)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(2)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 2
                     and (mgr._latest_status.get("position") or 0) >= 3)
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        held = dict(mgr._latest_status)
        roon.stop()
        assert _wait(lambda: fake.state == int(PlaybackState.STOPPED)
                     and mgr._latest_status.get("source") is None, timeout=10)
        with fake._lock:
            fake.length = 0                 # a stopped Desktop names no length
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        st = mgr._latest_status
        spot = st["resume"]
        _observed("spot-length", held=(held["position"], held["length"]), stopped=(st["position"], st["length"]),
                  said=(st["position_formatted"], st["length_formatted"]), spot=spot)
        assert spot == held["resume"] and spot["position"] >= 3
        assert (st["state"], st["position"], st["length"]) == ("stopped", float(spot["position"]), 329.0)
        assert (st["length_formatted"], held["length"]) == ("05:29", 329.0)
    finally:
        b.shutdown()
        roon.close()


def test_an_ordinary_stopped_advance_beside_a_file_added_in_hqplayers_own_window_is_no_takeover(
        fake, listens, monkeypatch):
    """Review round 1's finding 1, end to end. A file is added at the end of
    HQPlayer's playlist in its own window (drift: an entry the node never
    gave, nowhere near ours); slot 2 plays out and HQPlayer stops between
    the two entries, then plays slot 3. The take went onto an entry of
    ours: HQPlayer's own advance, watched as one — no takeover's spot, no
    event, nothing said of another app's track."""
    writes, lastfm = listens
    _fast_verdicts(monkeypatch)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        assert _wait(lambda: b._attempt is None, timeout=15), "the tap's attempt never closed"
        seen = {a.id for a in diag.attempts()}
        with fake._lock:
            fake.playlist.append("file:///E:/Other/ref768.wav")
        b._verify_mirror = True             # the canary's turn: the drift is read
        assert _wait(lambda: b._mirror == "drift" and b._edited, timeout=10)
        fake.advance_polls = 3
        said = []
        mgr._observers.append(lambda st, item: said.append(st.get("output_event")))
        _near_its_end(fake)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 3, timeout=20)
        st = mgr._latest_status
        _observed("advance-beside-a-foreign-file", events=[e for e in said if e], spot=st.get("resume"),
                  judged=[(a.intent, a.verdict["code"]) for a in diag.attempts() if a.id not in seen])
        assert not any(said) and st.get("resume") is None and st.get("source") is None
        assert not b._takeover and [p["tid"] for p in _rows(writes)] == ["track-2"]
        assert all(a.verdict["code"] != "other_refused" for a in diag.attempts())
    finally:
        b.shutdown()


@pytest.mark.parametrize("hqplayer", ["6", "5"])
def test_roon_starting_on_an_hqplayer_the_queues_end_left_idle_takes_nothing_though_the_queue_grew(
        fake, listens, monkeypatch, hqplayer):
    """Review round 1's finding 3. The queue's last slot plays out and
    HQPlayer stops by itself; the person appends a track, nothing plays;
    later Roon starts on the idle HQPlayer. Nothing of the person's was
    taken: no spot at the appended track, no event (a toast on a Sautium
    that was not playing). On HQPlayer 5 too, which names no take (review
    round 2): nothing there tells that start from a takeover, so a listen in
    its last seconds leaves no spot, as before the body."""
    from playback import manager as manager_mod
    writes, lastfm = listens
    _fast_verdicts(monkeypatch)
    if hqplayer == "5":
        fake.track_serial = None
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        assert b.select(3)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3 and b._attempt is None
                     and tracker._play_session is not None, timeout=15)
        _near_its_end(fake)
        assert _wait(lambda: fake.state == int(PlaybackState.STOPPED) and _rows(writes), timeout=15)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert mgr.append([_item("E:/Music/B/09.flac", 9)]) == 1
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        roon.play_track()
        assert _wait(lambda: mgr._latest_status.get("source") == "external", timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        st = mgr._latest_status
        assert (st.get("resume"), st.get("output_event")) == (None, None) and not b._takeover
    finally:
        b.shutdown()
        roon.close()


def test_what_another_controller_did_to_hqplayer_is_one_event_each(fake, listens, monkeypatch, tmp_path):
    """ROON-COEX §12.6, the toasts' carrier: the status says what another
    controller did as `output_event`, one id per event, the same on every
    status while its state stands — Roon took HQPlayer (the takeover's
    verdict); HQPlayer refused its next track (the attempt kept for it, the
    node's sentence its reason), and that over, the takeover's event again
    under its own id; nothing once the node plays again. Roon on an HQPlayer
    the node did not play on is no event."""
    from config import settings
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><log enabled="1"/></hqplayer>')
    log = tmp_path / "HQPlayer6Desktop.log"
    log.write_text("")
    fake.raw_streams = "uri"
    roon = FakeRoon(fake.port, fake.world.clock)
    mgr, b = _node_plays_slot_2(fake, monkeypatch)
    try:
        _, _, ticks = _roon_takes_over(fake, mgr, roon)
        assert ticks is not None, "the node never said external"
        took = mgr._latest_status["output_event"]
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 3)
        assert took["kind"] == "took" and mgr._latest_status["output_event"] == took
        fake.refuse_play.add("stream.raw")
        fake.end_now()
        roon.next_track()
        with log.open("a") as f:
            f.write("& 2026/11/02 18:00:00 Playlist add URI: http://127.0.0.1:30000/x/stream.raw\n"
                    "& 2026/11/02 18:00:01 No suitable output rate for 96000, stop\n")
        for _ in range(4):
            roon.play_again()
            playback_clocks.passes(0.15)
        assert _wait(lambda: (mgr._latest_status.get("output_event") or {}).get("kind") == "refused", timeout=10)
        refused = mgr._latest_status["output_event"]
        assert refused == {"id": mgr._latest_status["diagnosis"]["id"], "kind": "refused",
                           "attempt": mgr._latest_status["diagnosis"]["id"],
                           "reason": "no output rate for 96 kHz in its output family", "cause": "rate"}
        assert refused["id"] != took["id"]
        fake.refuse_play.clear()
        roon.play_track()                   # its next track plays: that refusal is over
        assert _wait(lambda: mgr._latest_status.get("output_event") == took, timeout=10)
        assert b.play()
        assert _wait(lambda: fake.playlist == MIRROR and fake.state == PLAYING
                     and mgr._latest_status.get("track_index") == 2, timeout=15)
        assert _wait(lambda: mgr._latest_status.get("output_event") is None, timeout=10)
        assert b.stop()
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped")
        roon.play_track()                   # an HQPlayer the node stopped on: nothing of the person's is taken
        assert _wait(lambda: mgr._latest_status.get("source") == "external", timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2)
        assert mgr._latest_status.get("output_event") is None
    finally:
        b.shutdown()
        roon.close()


def _renderer_near_the_end_of_slot_1(tmp_path, renderers, nodes, *, count=3):
    """The renderer plays slot 1 of 12 s into its end's slack (the last 3 s:
    what a Stop there reads as finished), slot 2 armed behind it."""
    r = renderers()
    q = CanonicalQueue()
    q.replace([track(tmp_path, i, seconds=12.0 if i == 1 else 60.0) for i in range(1, count + 1)])
    n = nodes(q, r)
    assert n.backend.select(1)
    plays_until(r, lambda: n.last.state == "playing" and n.last.queue_index == 1 and n.last.position >= 9.3,
                what="slot 1 in its last seconds")
    return r, n


def test_b_a_takeover_once_our_track_played_out_on_the_renderer_leaves_the_spot_at_the_slot_after_it(
        tmp_path, proxy, renderers, nodes, quality):
    """The renderer's road (§12.6): another controller's URI read inside our
    track's last seconds — where the node would have read the armed next as
    its own advance — is a takeover, never an advance of ours: nothing is
    sent, slot 2 is never said playing. The track had played out (the end's
    slack, as a Stop there is read): no listen is held, the spot is slot 2 at
    0, an event of the takeover is said, and Play loads slot 2 from its
    start."""
    r, n = _renderer_near_the_end_of_slot_1(tmp_path, renderers, nodes)
    mark, seen = len(r.calls), len(n.statuses)
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    r.stage.reads(3)
    after = n.statuses[seen:]
    _observed("B-played-out", node_sent=_sent(r, mark), spot=_said_spot(n.last),
              statuses=[(s.state, s.queue_index, round(s.position, 1), s.extra.get("taken")) for s in after][-4:])
    assert _sent(r, mark) == []
    assert (n.last.state, n.last.queue_index, _said_spot(n.last)) == (
        "stopped", 2, {"index": 2, "position": 0.0})
    assert (n.last.position, n.last.length) == (0.0, 60.0) and not n.last.extra.get("taken")
    assert n.last.extra["output_event"]["kind"] == "took"
    assert not any(s.state == "playing" and s.queue_index == 2 for s in after)
    assert n.backend.play()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing"
                and n.last.queue_index == 2, seconds=10, what="slot 2 playing")
    assert "Seek" not in _sent(r, mark)
    wait_for(lambda: n.last.extra.get("output_event") is None, timeout=5, what="the event over")


def test_b_a_takeover_once_the_queues_last_track_played_out_on_the_renderer_leaves_no_spot(
        tmp_path, proxy, renderers, nodes, quality):
    """...and at the queue's last slot none follows: no spot, no listen held,
    no event — external at slot 0, and Play does what it does at the queue's
    end there (the slot from its start)."""
    r, n = _renderer_near_the_end_of_slot_1(tmp_path, renderers, nodes, count=1)
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    assert (n.last.queue_index, _said_spot(n.last), n.last.extra.get("output_event")) == (0, None, None)
    assert not n.last.extra.get("taken")
    mark = len(r.calls)
    assert n.backend.play()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing"
                and n.last.queue_index == 1, seconds=10, what="slot 1 playing again")
    assert "Seek" not in _sent(r, mark)


def test_what_another_controller_did_to_the_renderer_is_one_event_each(tmp_path, proxy, renderers, nodes, quality):
    """§12.6 on a renderer: its own pause of our track (the KANN under Roon's
    RAAT) is one event from the status that first says `paused_on_device`
    until one that does not — the same id on every status between, a new one
    for the next pause; another controller's URI is a takeover's event while
    it holds the renderer and the spot stands."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("paused")
    wait_for(lambda: n.last.extra.get("paused_on_device"), timeout=5, what="the renderer's pause")
    first = n.last.extra["output_event"]
    seen = len(n.statuses)
    r.stage.reads(3)
    assert first["kind"] == "paused"
    assert all(s.extra.get("output_event") == first for s in n.statuses[seen:] if s.extra.get("paused_on_device"))
    assert n.backend.play()
    plays_until(r, lambda: n.last.state == "playing" and not n.last.extra.get("paused_on_device")
                and n.last.extra.get("output_event") is None, seconds=10, what="playing again, the event over")
    plays_until(r, lambda: n.last.position >= 5, what="slot 1 playing on")
    r.taken_by_another("paused")
    wait_for(lambda: n.last.extra.get("paused_on_device"), timeout=5, what="the renderer's pause again")
    again = n.last.extra["output_event"]
    assert again["kind"] == "paused" and again["id"] > first["id"]
    assert n.backend.play()
    plays_until(r, lambda: n.last.state == "playing" and n.last.extra.get("output_event") is None, seconds=10,
                what="playing again")
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("source") == "external", timeout=5, what="external")
    took = n.last.extra["output_event"]
    assert took["kind"] == "took" and took["id"] > again["id"] and _said_spot(n.last)["index"] == 1


def test_hqplayer_moving_on_again_while_its_advance_is_watched_beside_a_foreign_entry_is_no_takeover(
        fake, listens, monkeypatch):
    """Review round 2's finding 1, end to end (its probe). A tail mirror that
    holds an entry of HQPlayer's own before ours: [01, X09, 02, 03, 04]
    against the queue [1, 2, 3, 4]. Slot 2 plays out; HQPlayer stops between
    the entries and plays slot 3, its advance watched; three reads on it
    moves on to slot 4 by itself (a short track, the person's Next in its own
    window) — the take moved with no command of the node's, the playlist read
    at that tick still the same. Nobody took HQPlayer: no event, no spot at
    the track that played — Stop rests on slot 4, and Play starts it."""
    from playback import hqp_link as hl
    from playback import manager as manager_mod
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    monkeypatch.setattr(diag, "OBSERVE_S", 1.5)
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 10 ** 6)
    mgr = _album(3)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    said = []
    try:
        with fake._lock:
            fake.state, fake.track, fake.position = PLAYING, 1, 41.0
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("position", 0) >= 42)
        mgr.queue.append([_item("E:/Music/A/04.flac", 4)])
        with fake._lock:
            fake.playlist = ["file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac",
                             "file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac"]
            fake.track, fake.state, fake.position = 3, PLAYING, 10.0
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        assert _wait(lambda: fake.playlist == [
            "file:///E:/Music/A/01.flac", "file:///E:/Music/X/09.flac", "file:///E:/Music/A/02.flac",
            "file:///E:/Music/A/03.flac", "file:///E:/Music/A/04.flac"] and b._mirror == "tail", timeout=8), (
            fake.playlist, b._mirror)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 2 and b._attempt is None
                     and tracker._play_session is not None, timeout=10)
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=10)
        fake.advance_polls = 2
        mgr._observers.append(lambda st, item: said.append((st.get("output_event") or {}).get("kind")))
        _near_its_end(fake)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 3, timeout=20)
        with fake._lock:
            fake.length = 300
        assert b._attempt is not None and b._attempt.advance is not None, "the advance onto slot 3 is not watched"
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=10)
        fake.advance_polls = 0
        fake.end_now()                      # HQPlayer's own Next onto slot 4
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 4, timeout=20)
        with fake._lock:
            fake.length = 300
        k = len(fake.commands)
        assert _read_on(fake, lambda: _statuses(fake, k) >= 3, limit=10)
        assert [e for e in said if e] == [] and b._spot_at() is None and not b._takeover
        assert b.stop()
        assert _wait(lambda: fake.state == int(PlaybackState.STOPPED)
                     and mgr._latest_status.get("state") == "stopped", timeout=10)
        k = len(fake.commands)
        _read_on(fake, lambda: _statuses(fake, k) >= 2, limit=10)
        assert mgr._latest_status.get("track_index") == 4
        assert b.play()
        assert _wait(lambda: fake.state == PLAYING and mgr._latest_status.get("state") == "playing", timeout=20)
        assert fake.playlist[fake.track - 1].endswith("/04.flac")
    finally:
        b.shutdown()


def test_b_the_renderers_end_is_judged_where_the_audio_was_at_a_takeover(tmp_path, proxy, renderers):
    """The renderer's played-out rule reads where the audio was as its own
    stopped verdict does: the clock's estimate while it played, when the
    last reading is seconds stale (a stalled tick before the takeover's
    event). Twelve seconds of track, the last reading at 5, the clock at 11:
    played out — the spot at slot 2 at 0, no listen held; paused at 5, the
    clock runs no further: cut there."""
    from playback.dlna_backend import DlnaBackend
    for said, spot, cut in (("playing", (2, 0.0), False), ("paused", (1, 5.0), True)):
        q = CanonicalQueue()
        q.replace([track(tmp_path, 1, seconds=12.0), track(tmp_path, 2, seconds=60.0)])
        b = DlnaBackend(emit=lambda *_: None, queue=q, renderer=renderers().record)
        b._index, b._length, b._position, b._said = 1, 12.0, 5.0, said
        b._wall_base, b._wall_t0 = 5.0, b._clock() - 6.0
        b._taken_by_another()
        assert (b._index, b._resume) == spot and (b._cut is not None) is cut


# -- a Play on a shared HQPlayer sends nothing until its first slot opens ---------------
#
# PI-NODE-2D §3.6 (F20): two nodes drove one HQPlayer; a Play on the one whose
# queue held nothing that opened sent Stop, PlaylistClear and eight adds that
# failed — the other node's music gone, nothing played. The other controller
# is FakeRoon, the assertion what HQPlayer received from the node
# (FakeHqp.received, _from_node).

def _another_controller(fake, lane, monkeypatch, state: str):
    """The node attached to HQPlayer, idle, one file in its queue; then
    another controller's playlist on it: its entry playing ("plays"), or
    handed and not played ("rests"). Returns (manager, backend, the lane's
    provider, that controller, how it left HQPlayer)."""
    monkeypatch.setattr(hb, "DRIFT_CHECK_EVERY", 1)
    fake.raw_streams = "uri"
    prov, _proxy = lane
    mgr = _lane_manager(lane, monkeypatch, [_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac"])
    other = FakeRoon(fake.port, fake.world.clock)
    if state == "plays":
        other.play_track()
        assert _wait(lambda: b._taken() and mgr._latest_status.get("source") == "external", 15)
    else:
        other.start_before_its_play()
        assert _wait(b._rests_on_another, 15)
    return mgr, b, prov, other, (fake.state, fake.track, list(fake.playlist))


def _loading(mgr, slot: int) -> bool:
    st = mgr._latest_status
    return (st.get("state"), st.get("track_index")) == ("loading", slot)


def _settled(fake, ticks: int = 3) -> None:
    k = len(fake.commands)
    _read_on(fake, lambda: _statuses(fake, k) >= ticks)


@pytest.mark.parametrize("state", ["plays", "rests"])
def test_a_played_queue_whose_streams_all_fail_sends_a_shared_hqplayer_nothing(fake, lane, listens, monkeypatch,
                                                                                state):
    """Another controller holds HQPlayer — its entry playing, or its playlist
    resting there — and the node plays a new queue whose first slot is a
    stream still to come: the queue is the queue's alone and the start waits
    on slot 1, Now Playing "loading" it. The stream fails: the next slot that
    may open is waited for; it fails too: HQPlayer received no Stop, no
    PlaylistClear, no PlaylistAdd from the node — its playlist and its state
    as the other controller left them — and each row says it failed."""
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, state)
    try:
        prov.fails.update({"stream-1", "stream-2"})
        n = len(fake.received)
        added, _gen = mgr.replace_queue([_streamed(1), _streamed(2)], play=True)
        assert added == 2 and [it.track_id for it in mgr.queue.snapshot()] == ["stream-1", "stream-2"]
        assert _wait(lambda: _loading(mgr, 1)), mgr._latest_status
        _settled(fake)
        waiting = _from_node(fake, n, other)
        prov.land("stream-1")
        assert _wait(lambda: _loading(mgr, 2)), mgr._latest_status
        prov.land("stream-2")
        assert _wait(lambda: b._parked is None and all(b.gap(it) is not None for it in mgr.queue.snapshot())
                     and mgr._latest_status.get("state") != "loading"), mgr._latest_status
        _settled(fake)
        sent = _from_node(fake, n, other)
        _observed("F20-fails", state=state, waiting=waiting, sent=sent, hqplayer=(fake.state, fake.track),
                  playlist=[u[-22:] for u in fake.playlist])
        assert waiting == [] and sent == []
        assert (fake.state, fake.track, fake.playlist) == left
        assert [t["stream"] for t in mgr.playlist()["tracks"]] == [{"state": "failed", "reason": "unknown"}] * 2
        if state == "rests":
            # Said at once, as a Play whose slots all fail is (PlaybackManager._slot_failed)
            event = mgr._latest_status.get("stream_event") or {}
            assert (event.get("kind"), event.get("all")) == ("not_streamable", True), mgr._latest_status
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()
        other.close()


def test_the_failure_of_a_played_queue_is_said_while_the_other_controller_plays_on(fake, lane, listens, monkeypatch):
    """The same, the other controller's entry playing on: the Play's failure
    is said (PlaybackManager._slot_failed: `stream_event`, every slot failed)
    and stays said — what that controller plays is no sound of the queue's."""
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, "plays")
    try:
        prov.fails.update({"stream-1", "stream-2"})
        added, _gen = mgr.replace_queue([_streamed(1), _streamed(2)], play=True)
        assert added == 2 and _wait(lambda: _loading(mgr, 1)), mgr._latest_status
        prov.land("stream-1", "stream-2")
        assert _wait(lambda: b._parked is None and all(b.gap(it) is not None for it in mgr.queue.snapshot()))
        _settled(fake)
        event = mgr._latest_status.get("stream_event") or {}
        assert (event.get("kind"), event.get("all")) == ("not_streamable", True), mgr._latest_status
        assert (fake.state, fake.track, fake.playlist) == left
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()
        other.close()


@pytest.mark.parametrize("state", ["plays", "rests"])
def test_a_played_queue_takes_a_shared_hqplayer_only_once_its_first_stream_landed(fake, lane, listens, monkeypatch,
                                                                                  state):
    """The same, the stream landing: while it is on its way HQPlayer receives
    nothing from the node and the other controller's entry stands; the Stop
    and the clear — on the first add — arrive only after the landing, and the
    node's own entry plays."""
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, state)
    try:
        n = len(fake.received)
        added, _gen = mgr.replace_queue([_streamed(1), _streamed(2)], play=True)
        assert added == 2 and _wait(lambda: _loading(mgr, 1)), mgr._latest_status
        _settled(fake)
        waiting, during = _from_node(fake, n, other), (fake.state, fake.track, list(fake.playlist))
        m = len(fake.received)
        prov.land("stream-1")
        assert _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and fake.track == 1 and len(fake.playlist) == 1
                     and "/preview/" in fake.playlist[0], timeout=15), (fake.state, fake.track, fake.playlist)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 1), mgr._latest_status
        sent = _from_node(fake, m, other)
        names = [c for c, _ in sent]
        _observed("F20-lands", state=state, waiting=waiting, sent=names, status=mgr._latest_status.get("source"))
        assert waiting == [] and during == left
        assert names[0] == "Stop" and names[1] == "PlaylistAdd" and sent[1][1].get("clear") == "1", sent
        assert names.index("SelectTrack") > 1 and mgr._latest_status.get("source") != "external"
        prov.land("stream-2")                   # what follows it is an append behind it
        assert _wait(lambda: len(fake.playlist) == 2 and fake.track == 1), fake.playlist
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()
        other.close()


@pytest.mark.parametrize("state", ["plays", "rests"])
def test_a_queue_played_from_a_streamed_slot_takes_a_shared_hqplayer_only_once_that_stream_landed(
        fake, lane, listens, monkeypatch, state):
    """PLAYBACK-UI-1's "from here" on a shared HQPlayer: the start is slot 2,
    a stream still to come. Nothing goes to HQPlayer until slot 2's stream
    landed — the start waits on that slot, not the first — then the node's
    own entry plays it."""
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, state)
    try:
        n = len(fake.received)
        items = [_streamed(1), _streamed(2)]
        added, _gen = mgr.replace_queue(items, play=True, start=(items[1], 0.0))
        assert added == 2 and _wait(lambda: _loading(mgr, 2)), mgr._latest_status
        _settled(fake)
        assert _from_node(fake, n, other) == [] and (fake.state, fake.track, list(fake.playlist)) == left
        prov.land("stream-2")
        assert _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and any("/preview/" in u for u in fake.playlist),
                     timeout=15), (fake.state, fake.playlist)
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 2), mgr._latest_status
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()
        other.close()


def test_a_queue_played_from_a_stream_to_come_after_files_waits_on_it_said_as_loading(fake, lane, listens,
                                                                                    monkeypatch):
    """"From here" onto a streamed slot behind a file HQPlayer was handed:
    the start waits on the stream in the node, Now Playing "loading" it —
    the hand-over's watched attempt sent no start and is no failure: no
    diagnosis is said meanwhile (review round 1, M1). Its landing starts it."""
    prov, _proxy = lane
    mgr = _lane_manager(lane, monkeypatch, [_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        items = [_item("E:/Music/A/01.flac", 1), _streamed(2), _streamed(3)]
        added, _gen = mgr.replace_queue(items, play=True, start=(items[2], 0.0))
        assert added == 3 and _wait(lambda: _loading(mgr, 3)), mgr._latest_status
        _settled(fake)
        assert "diagnosis" not in mgr._latest_status and not mgr._latest_status.get("error")
        assert fake.playlist == ["file:///E:/Music/A/01.flac"]          # handed up to the horizon
        prov.land("stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                     and mgr._latest_status.get("track_index") == 3, timeout=15), mgr._latest_status
    finally:
        prov.land("stream-2", "stream-3")
        b.shutdown()


def test_with_no_other_controller_a_played_streamed_queue_empties_the_playlist_at_the_tap(fake, lane, listens,
                                                                                         monkeypatch):
    """The node's own music is another question (PI-NODE-2D Q7: shared only):
    with no other controller, a streamed album played over what the node
    plays takes its place at the tap — HQPlayer stopped and its playlist
    emptied at once, the start waiting on slot 1 — as before."""
    prov, _proxy = lane
    mgr = _lane_manager(lane, monkeypatch, [_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track, fake.position = PLAYING, 1, 41.0
        assert _wait(lambda: mgr._latest_status.get("state") == "playing" and not b._taken())
        n = len(fake.received)
        added, _gen = mgr.replace_queue([_streamed(1), _streamed(2)], play=True)
        sent = [c for _port, c, _a in fake.received[n:] if c not in _QUESTIONS]
        assert added == 2 and sent == ["Stop", "PlaylistClear"], sent
        assert fake.playlist == [] and fake.state == int(PlaybackState.STOPPED)
        assert _wait(lambda: _loading(mgr, 1)), mgr._latest_status
        prov.land("stream-1")
        assert _wait(lambda: fake.state == PLAYING and fake.track == 1 and len(fake.playlist) == 1), fake.playlist
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()


def _the_folder_went_unseen(monkeypatch) -> list:
    """The music folder (E:/Music here) gone with no event: the node has
    recorded nothing yet, and the look the play path asks for when a file it
    would start is not there (scanner.check_folder) finds the folder gone
    and records it. The ways in then follow the record as the database's
    query does — a file under a folder that does not answer is a stream to
    come (playback.substitute.native_plays) — and so does the lane's word on
    a slot where nothing streams (not_here_whys): asked of no database, it
    broke, and the row's "could not be fetched" raced the Play's refusal. The
    queries themselves are tests/test_reach_db.py's. Returns the looks asked
    for (each: whether it was waited for)."""
    import scanner
    from playback import substitute
    monkeypatch.setattr(scanner, "_looks", {})
    looks: list = []

    def look(path=None, wait=False):
        looks.append(wait)
        folder = scanner._look_of(path or "E:/Music")
        scanner._record(folder, True, scanner._next_ticket(folder), wake=False)

    def under_it(it) -> bool:
        return it.source.get("kind") == "file" and any(
            it.source["path"].startswith(g) for g in scanner.gone_prefixes())
    monkeypatch.setattr(scanner, "check_folder", look)
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        substitute._stream_play(it) if it.source.get("kind") == "track" or under_it(it) else None
        for it in items])
    monkeypatch.setattr(substitute, "not_here_whys", lambda items: [
        "disk" if under_it(it) else None for it in items])
    return looks


_NOT_HERE = {"reason": "not_here", "why": "disk",
             "message": "Album cannot play until its disk is connected."}


@pytest.mark.parametrize("streams", [True, False])
def test_a_played_queue_whose_first_file_is_not_there_sends_a_shared_hqplayer_nothing(fake, lane, listens,
                                                                                    monkeypatch, streams):
    """PI-NODE-2D §3.6, the table's first row: another controller plays, and
    the node plays a new queue whose first slot is a file of its own that is
    not there. The playback manager's look misses before HQPlayer is handed
    anything, and the ways in are read after it. Where this node streams
    the slot is a stream to come: the queue is the queue's alone, the start
    waits on it, and only its landing takes HQPlayer. Where nothing streams
    the Play is refused with the words, the queue as it was. HQPlayer
    received nothing from the node either way."""
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, "plays")
    looks = _the_folder_went_unseen(monkeypatch)
    new = [_item("E:/Music/Gone/01.flac", 31), _item("E:/Music/Gone/02.flac", 32)]
    try:
        n = len(fake.received)
        if streams:
            added, _gen = mgr.replace_queue(new, play=True)
            assert added == 2 and _wait(lambda: _loading(mgr, 1)), mgr._latest_status
        else:
            from playback.manager import NotHere
            from routers import player as player_router
            monkeypatch.setattr(streaming_service, "is_enabled", lambda: False)
            with pytest.raises(NotHere) as refused:
                mgr.replace_queue(new, play=True)
            assert player_router._output_error(refused.value).detail == _NOT_HERE
            assert [it.track_id for it in mgr.queue.snapshot()] == ["track-1"]
        _settled(fake)
        sent = _from_node(fake, n, other)
        _observed("F20-file", streams=streams, looks=looks, sent=sent, hqplayer=(fake.state, fake.track))
        assert looks == [True]                  # one look, at the file about to be opened, waited for
        assert sent == [] and (fake.state, fake.track, fake.playlist) == left
        if streams:
            assert [it.source["kind"] for it in mgr.queue.snapshot()] == ["file", "file"]
            prov.land("track-31")
            assert _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and fake.track == 1 and len(fake.playlist) == 1
                         and "/preview/" in fake.playlist[0], timeout=15), (fake.state, fake.track, fake.playlist)
    finally:
        prov.land("track-1", "track-31", "track-32")
        b.shutdown()
        other.close()


@pytest.mark.parametrize("streams", [True, False])
def test_a_play_of_the_queue_held_whose_folder_went_unseen_sends_a_shared_hqplayer_nothing(fake, lane, listens,
                                                                                         monkeypatch, streams):
    """The evening's own trigger: two nodes on one HQPlayer, the other one
    playing; this node's queue holds an album whose disk left with no event,
    and Play is pressed here (POST /api/player/play). The play intent looks
    at the file that Play would start before the output is asked: the folder
    is recorded gone and the queue's ways in read at once. Where this node
    streams the press waits on the slot's stream — its row says so — and
    HQPlayer is taken only when it landed; where nothing streams the Play is
    refused with the words. HQPlayer received nothing from the node — before
    this, Stop came first and the other node's music was gone."""
    from fastapi import HTTPException
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, "plays")
    player_router = _routes_on(monkeypatch, mgr)
    mgr.replace_queue([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)], play=False)
    looks = _the_folder_went_unseen(monkeypatch)
    try:
        n = len(fake.received)
        if streams:
            assert player_router.play()["ok"]
            assert _wait(lambda: _loading(mgr, 1)), mgr._latest_status
            rows = mgr.playlist()["tracks"]
            assert [r["id"] for r in rows] == [1, 2] and all(r["stream"]["state"] in ("waiting", "buffering")
                                                             for r in rows), rows
        else:
            monkeypatch.setattr(streaming_service, "is_enabled", lambda: False)
            refuse = mgr._refuse_if_none_opens

            def once_the_lane_said_why(backend, items):
                # The ways in read again wake the lane, which settles the
                # slots beside this Play: the refusal is the same after it
                assert _wait(lambda: all((it.play or {}).get("kind") == "unplayable" for it in items)), [
                    it.play for it in items]
                refuse(backend, items)
            monkeypatch.setattr(mgr, "_refuse_if_none_opens", once_the_lane_said_why)
            with pytest.raises(HTTPException) as refused:
                player_router.play()
            assert (refused.value.status_code, refused.value.detail) == (409, _NOT_HERE)
        _settled(fake)
        sent = _from_node(fake, n, other)
        _observed("F20-held", streams=streams, looks=looks, sent=sent, hqplayer=(fake.state, fake.track))
        assert looks == [True] and sent == [] and (fake.state, fake.track, fake.playlist) == left
        assert [(it.source["kind"], it.media_file_id) for it in mgr.queue.snapshot()] == [("file", 1), ("file", 2)]
        if streams:
            prov.land("track-1")
            assert _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and fake.track == 1 and len(fake.playlist) == 1
                         and "/preview/" in fake.playlist[0], timeout=15), (fake.state, fake.track, fake.playlist)
    finally:
        prov.land("track-1", "track-2")
        b.shutdown()
        other.close()


def _a_music_folder_that_answers(monkeypatch, tmp_path, missing: tuple) -> list:
    """The music folder (E:/Music here) as a real one that answers — every
    file of these tests there but `missing`, deleted outside Sautium with
    its row kept — and the play path's look as it runs: the real stat of
    the file a start would open, the real look at the folder
    (scanner._look, taken where it is asked: this file's fixture closes the
    worker's door; "the catalog knows owned files" answered for it — there
    is no database here). The ways in follow the recorded answer AND the
    look's own observation of one file, as native_plays reads them beside
    the copies' query (tests/test_reach_db.py has the query itself).
    Returns the looks asked for (each: whether it was waited for)."""
    import scanner
    from config import settings
    from playback import substitute
    root = tmp_path / "music"
    for name in ("A/01.flac", "A/02.flac", "Gone/01.flac", "Gone/02.flac"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        if name not in missing:
            (root / name).write_bytes(b"fLaC")
    monkeypatch.setattr(settings, "music_library_path", str(root))
    monkeypatch.setattr(scanner, "_looks", {})
    monkeypatch.setattr(scanner, "db_query_one", lambda *a, **kw: {"x": 1})
    monkeypatch.setattr(substitute, "_unopened", frozenset())
    looks: list = []

    def look(path=None, wait=False):
        looks.append(wait)
        folder = scanner._look_of(path)
        unreachable, reason = scanner._answer(path)
        scanner._record(folder, unreachable, scanner._next_ticket(folder), wake=False, reason=reason)

    def not_here(it) -> bool:
        path = it.source.get("path") if it.source.get("kind") == "file" else None
        return path is not None and (path in substitute.unopened() or any(
            path.startswith(g) for g in scanner.gone_prefixes()))
    monkeypatch.setattr(scanner, "check_folder", look)
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        substitute._stream_play(it) if it.source.get("kind") == "track" or not_here(it) else None
        for it in items])
    return looks


@pytest.mark.parametrize("how", ["a new queue", "Play of the queue held", "a tap on its row"])
def test_a_file_gone_from_a_folder_that_answers_sends_a_shared_hqplayer_nothing(fake, lane, listens, monkeypatch,
                                                                              tmp_path, how):
    """PI-NODE-2D §3.6, the miss its folder does not explain: another
    controller plays, and the node is about to start a slot whose file was
    deleted outside Sautium — its row there, its folder answering. The look
    before the start finds the file missing and the folder there: that slot
    is no file from then on, it waits for its stream, and HQPlayer receives
    nothing from the node — no Stop, no clear, no add of a path that does
    not open — until the stream landed. Before, the look only asked about
    the folder, the folder answered, and the path went out."""
    import scanner
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, "plays")
    player_router = _routes_on(monkeypatch, mgr)
    try:
        if how == "a new queue":
            looks = _a_music_folder_that_answers(monkeypatch, tmp_path, missing=("Gone/01.flac",))
            n = len(fake.received)
            added, _gen = mgr.replace_queue(
                [_item("E:/Music/Gone/01.flac", 31), _item("E:/Music/Gone/02.flac", 32)], play=True)
            assert added == 2
            slot, track = 1, "track-31"
        elif how == "Play of the queue held":
            mgr.replace_queue([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)], play=False)
            looks = _a_music_folder_that_answers(monkeypatch, tmp_path, missing=("A/01.flac",))
            n = len(fake.received)
            assert player_router.play()["ok"]
            slot, track = 1, "track-1"
        else:
            mgr.replace_queue([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)], play=False)
            looks = _a_music_folder_that_answers(monkeypatch, tmp_path, missing=("A/02.flac",))
            n = len(fake.received)
            player_router.jump(player_router.JumpRequest(index=2, track_id="track-2"))
            slot, track = 2, "track-2"
        assert _wait(lambda: _loading(mgr, slot)), mgr._latest_status
        _settled(fake)
        sent = _from_node(fake, n, other)
        _observed("F20-one-file", how=how, looks=looks, sent=sent, hqplayer=(fake.state, fake.track))
        assert looks == [True] and scanner.gone_prefixes() == []    # one look: the folder answers
        assert sent == [] and (fake.state, fake.track, fake.playlist) == left
        item = mgr.queue.item_at(slot)
        assert item.source["kind"] == "file" and item.opener()["kind"] == "pending"
        assert [it.opener()["kind"] for it in mgr.queue.snapshot() if it is not item] == ["file"]
        prov.land(track)
        assert _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and any("/preview/" in u for u in fake.playlist),
                     timeout=15), (fake.state, fake.track, fake.playlist)
    finally:
        prov.land("track-1", "track-2", "track-31", "track-32")
        b.shutdown()
        other.close()


def test_the_canons_word_for_a_streamed_slots_uuid_leaves_hqplayers_entry_the_slots(fake, lane, listens,
                                                                                    monkeypatch):
    """HQPlayer plays a streamed slot and the canon rewrites that track's
    uuid (a rip of it landed and was merged, a slice renamed it): HQPlayer
    knows the entry by the uuid the slot was queued with — its hand-over
    ledger, the media proxy's token — so the slot keeps that uuid, the entry
    is still the slot's, Now Playing still names it and the listen goes on.
    Re-keyed, no slot read the entry: it showed as another app's playback
    and the listen was cut at its second."""
    prov, _proxy = lane
    mgr = _lane_manager(lane, monkeypatch, [_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        added, _gen = mgr.replace_queue([_streamed(1), _streamed(2)], play=True)
        assert added == 2
        prov.land("stream-1")
        assert _wait(lambda: fake.state == PLAYING and (mgr._latest_status.get("state"),
                     mgr._latest_status.get("track_id")) == ("playing", "stream-1"), 15), mgr._latest_status
        assert _wait(lambda: tracker._play_session is not None)
        item = mgr.queue.item_at(1)
        mgr.rebind_files((("stream-1", "0b9c2f6e-0000-4000-8000-00000000000a"),))   # the canon's word
        _settled(fake, ticks=4)
        status = mgr._latest_status
        assert item.track_id == "stream-1"
        assert (status.get("state"), status.get("track_id"), status.get("source")) == (
            "playing", "stream-1", None), status
        assert tracker._play_session is not None and tracker._play_session.track_id == "stream-1"
        assert listens[0] == []                         # nothing saved: the listen is open
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()


def _queued_under_another(fake, lane, monkeypatch):
    """Another controller plays; the node's queue, put together without
    playing it, is two streams still to come (the queue's alone)."""
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, "plays")
    mgr.replace_queue([_streamed(1), _streamed(2)], play=False)
    assert [it.track_id for it in mgr.queue.snapshot()] == ["stream-1", "stream-2"]
    return mgr, b, prov, other, left


def test_a_play_on_a_shared_hqplayer_waits_for_the_stream_it_would_start(fake, lane, listens, monkeypatch):
    """The rule is the play press's too — the Play of a queue the node
    already holds, the incident's own press: while another controller holds
    HQPlayer and the slot the press would start is a stream still to come,
    the press waits on it in the node ("loading") and HQPlayer receives
    nothing; its landing takes HQPlayer — Stop, the queue afresh, the start."""
    mgr, b, prov, other, left = _queued_under_another(fake, lane, monkeypatch)
    try:
        n = len(fake.received)
        assert b.play()
        assert _wait(lambda: _loading(mgr, 1)), mgr._latest_status
        _settled(fake)
        waiting, during = _from_node(fake, n, other), (fake.state, fake.track, list(fake.playlist))
        prov.land("stream-1")
        assert _wait(lambda: fake.state == PLAYING and not _mid_start(fake) and fake.track == 1 and len(fake.playlist) == 1
                     and "/preview/" in fake.playlist[0], timeout=15), (fake.state, fake.track, fake.playlist)
        names = [c for c, _ in _from_node(fake, n, other)]
        _observed("F20-press", waiting=waiting, sent=names)
        assert waiting == [] and during == left and names[:2] == ["Stop", "PlaylistAdd"], names
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()
        other.close()


def test_a_play_on_a_shared_hqplayer_that_nothing_of_the_queue_opens_on_is_refused_in_words(fake, lane, listens,
                                                                                           monkeypatch):
    """...and where nothing of the queue from the press's slot on opens (every
    stream failed), the Play is refused in words and HQPlayer receives
    nothing: a press with nothing to hand it sent its Stop all the same."""
    mgr, b, prov, other, left = _queued_under_another(fake, lane, monkeypatch)
    try:
        prov.fails.update({"stream-1", "stream-2"})
        prov.land("stream-1", "stream-2")
        assert _wait(lambda: all(b.gap(it) is not None for it in mgr.queue.snapshot()))
        n = len(fake.received)
        assert not b.play()
        words = b.refusal()
        _settled(fake)
        sent = _from_node(fake, n, other)
        _observed("F20-press-none", words=words, sent=sent)
        assert sent == [] and (fake.state, fake.track, fake.playlist) == left
        assert words == "nothing from slot 1 on is on this HQPlayer"
    finally:
        b.shutdown()
        other.close()


def test_while_a_start_waits_on_an_hqplayer_that_rests_on_another_controllers_playlist_it_is_that_controllers_still(
        fake, lane, listens, monkeypatch):
    """HQPlayer rests on another controller's playlist and a played queue's
    start waits for its stream: the status says "loading" the slot it waits
    on, and the playlist HQPlayer rests on is that controller's all the same
    (the poller's own reading, never the status's) — a queue put together
    without playing it meanwhile sends HQPlayer nothing."""
    mgr, b, prov, other, left = _another_controller(fake, lane, monkeypatch, "rests")
    try:
        added, _gen = mgr.replace_queue([_streamed(1), _streamed(2)], play=True)
        assert added == 2 and _wait(lambda: _loading(mgr, 1)), mgr._latest_status
        _settled(fake)
        assert b._rests_on_another()
        n = len(fake.received)
        mgr.replace_queue([_item("E:/Music/C/01.flac", 21), _item("E:/Music/C/02.flac", 22)], play=False)
        _settled(fake)
        assert _from_node(fake, n, other) == [] and (fake.state, fake.track, fake.playlist) == left
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()
        other.close()


@pytest.mark.parametrize("word", ["stop", "pause"])
def test_play_after_a_word_that_halted_a_take_back_takes_it_back(tmp_path, proxy, renderers, nodes, quality,
                                                                 monkeypatch, word):
    """Pressed while the halted load still waited for its stream, Play waited on
    that load, and ended with it."""
    r, n = _renderer_plays_slot_1(tmp_path, renderers, nodes)
    r.taken_by_another("playing")
    wait_for(lambda: n.last.extra.get("taken") and _said_spot(n.last) is not None, timeout=5, what="the spot")
    gate = _gated_serve(n, monkeypatch)
    assert n.backend.play()
    wait_for(lambda: n.last.state == "loading", timeout=5, what="the load under way")
    assert getattr(n.backend, word)() and n.backend.play()
    gate.set()
    plays_until(r, lambda: r.state == "PLAYING" and "raat://" not in r.uri and n.last.state == "playing",
                seconds=10, what="taken back")
