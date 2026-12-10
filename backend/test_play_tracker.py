"""
Play tracking (playback/tracker.py) — pure logic: the history INSERT and the
Last.fm calls are recorded. Run inside the backend container:

    python -m pytest test_play_tracker.py -q
"""

from datetime import datetime, timezone

import pytest

from playback import tracker
from playback.queue import QueueItem


def _item(track_id, *, excerpt=False):
    return QueueItem(track_id=track_id, media_file_id=None,
                     source={"kind": "proxy", "token": "tok" + track_id},
                     title=track_id, artist="A", duration_seconds=200.0,
                     preview=True, provider="deezer_preview" if excerpt else "youtube",
                     excerpt=excerpt)


@pytest.fixture
def recorder(monkeypatch):
    writes, lastfm = [], []
    monkeypatch.setattr(tracker, "_write_listen", lambda p: writes.append("INSERT INTO listening_history"))
    # The report goes: queued, the Scrobbling switch on (lastfm_scrobbles.queue reads it;
    # tests/test_lastfm_scrobbles_db.py holds the switch and the outbox).
    monkeypatch.setattr(tracker, "_lastfm_report",
                        lambda method, **kw: lastfm.append(method) or True)
    monkeypatch.setattr(tracker, "_play_session", None)
    yield writes, lastfm
    # the writer is process state: what this test ended is written here, through
    # its recorder, never by the next test's writes
    assert tracker.written(10)


def _history_rows(writes):
    """The listens written — once the writer has written every listen the
    ticks so far handed it."""
    assert tracker.written(10)
    return [w for w in writes if "INSERT INTO listening_history" in w]


def test_an_excerpt_is_not_a_listen_but_ends_the_one_before_it(recorder):
    writes, lastfm = recorder
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 150.0, 200.0, _item("t1"))
    assert tracker._play_session is not None and lastfm == ["update_now_playing", "scrobble"]
    # The excerpt starts: the listen of t1 is written, and nothing opens.
    tracker.track_play_event("playing", 1.0, 30.0, _item("t2", excerpt=True))
    assert len(_history_rows(writes)) == 1 and tracker._play_session is None
    for pos in (10.0, 29.0):
        tracker.track_play_event("playing", pos, 30.0, _item("t2", excerpt=True))
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert len(_history_rows(writes)) == 1                 # no row for the excerpt
    assert lastfm == ["update_now_playing", "scrobble"]    # no now-playing, no scrobble for it


def test_a_listen_opened_before_the_player_knew_the_length_takes_it_from_the_next_tick(recorder):
    writes, lastfm = recorder
    # HQPlayer's first PLAYING tick after a Play: the track is not open yet
    tracker.track_play_event("playing", 0.0, 0.0, _item("t1"))
    for pos in (1.0, 120.0, 226.0):
        tracker.track_play_event("playing", pos, 231.3, _item("t1"))
    assert tracker._play_session.track_length == 231.3
    assert tracker._play_session.percent_listened > 97
    # a boundary tick bringing the next track's length leaves this one's
    tracker.track_play_event("playing", 227.0, 600.0, _item("t1"))
    assert tracker._play_session.track_length == 231.3
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert len(_history_rows(writes)) == 1
    assert lastfm == ["update_now_playing", "scrobble"]      # half heard: a listen, scrobbled


def test_external_playback_ends_the_open_listen_and_is_never_one(recorder):
    writes, lastfm = recorder
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 40.0, 200.0, _item("t1"))
    # A tick without identity (the backend's index stale mid-mutation)
    # carries the listen on.
    tracker.track_play_event("playing", 41.0, 200.0, None)
    assert tracker._play_session is not None and tracker._play_session.max_position == 41.0
    # HQPlayer starts an entry of its own: t1's listen is written as it stood,
    # and the foreign seconds are nobody's.
    tracker.track_play_event("playing", 0.0, 16.0, None, external=True)
    assert len(_history_rows(writes)) == 1 and tracker._play_session is None
    for pos in (5.0, 15.0):
        tracker.track_play_event("playing", pos, 16.0, None, external=True)
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert len(_history_rows(writes)) == 1
    assert lastfm == ["update_now_playing"]


def test_a_full_stream_after_an_excerpt_opens_its_own_listen(recorder):
    writes, lastfm = recorder
    tracker.track_play_event("playing", 20.0, 30.0, _item("t2", excerpt=True))
    tracker.track_play_event("playing", 2.0, 200.0, _item("t3"))
    assert tracker._play_session is not None and tracker._play_session.track_id == "t3"
    assert lastfm == ["update_now_playing"] and _history_rows(writes) == []


def test_a_switch_carries_the_listen_through_the_new_outputs_attach_and_its_hold(recorder, monkeypatch):
    """An output switch keeps the track and its second: the new output's
    attach (no track yet), its hold of the spot (stopped there, its play press
    resuming it) and its load end nothing; its first word playing at that
    second goes on with the listen — one row, one now-playing, one scrobble."""
    monkeypatch.setattr(tracker, "_carried", False)
    writes, lastfm = recorder
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 120.0, 200.0, _item("t1"))       # past the half: scrobbled
    tracker.carry_listen(True)
    tracker.track_play_event("stopped", 0.0, 0.0, None)                   # the new output attaches
    tracker.track_play_event("stopped", 120.0, 200.0, _item("t1"), holds=True)
    tracker.track_play_event("loading", 120.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 121.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 199.0, 200.0, _item("t1"))
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert len(_history_rows(writes)) == 1
    assert lastfm == ["update_now_playing", "scrobble"]


@pytest.mark.parametrize("after", ["its track where it was", "its track from the top", "another track",
                                   "a stop at another track"])
def test_an_outputs_restart_holds_the_listen_and_is_no_skip(recorder, monkeypatch, after):
    """B-286: HQPlayer restarted under the listen — its statuses marked
    `restart` until it holds the queue again. No judgment of the track: the
    listen is held as a switch's carried one through the restart and the
    queue's hand-over (stopped, nothing it reads). Its track played again —
    where it was, or from the top as a hand-over with no spot starts it — is
    the same listen: one row, one now-playing. Anything else ends it at its
    seconds, and that row is no skip."""
    monkeypatch.setattr(tracker, "_carried", False)
    writes, lastfm = recorder
    rows = []
    monkeypatch.setattr(tracker, "_write_listen", rows.append)
    t1, t2 = _item("t1"), _item("t2")
    tracker.track_play_event("playing", 2.0, 200.0, t1)
    tracker.track_play_event("playing", 40.0, 200.0, t1)
    tracker.track_play_event("stopped", 0.0, 0.0, None, restart=True)      # HQPlayer back, stopped
    tracker.track_play_event("stopped", 0.0, 0.0, None)                    # the queue handed back
    assert tracker.written(10) and rows == [] and tracker._play_session.track_id == "t1"
    if after.startswith("its track"):
        tracker.track_play_event("playing", 41.0 if after.endswith("was") else 1.0, 200.0, t1)
        tracker.track_play_event("playing", 150.0, 200.0, t1)
        tracker.track_play_event("stopped", 0.0, 0.0, None)
        assert tracker.written(10)
        assert [(r["tid"], r["dur"], r["comp"], r["skip"]) for r in rows] == [("t1", 150.0, True, False)]
        assert lastfm == ["update_now_playing", "scrobble"]
        return
    if after == "another track":
        tracker.track_play_event("playing", 2.0, 200.0, t2)
    else:
        tracker.track_play_event("stopped", 0.0, 200.0, t2)
    assert tracker.written(10)
    assert [(r["tid"], r["dur"], r["comp"], r["skip"]) for r in rows] == [("t1", 40.0, False, False)]


def test_a_listen_its_track_resumed_after_a_restart_is_judged_again_by_the_person(recorder, monkeypatch):
    """The restart's pardon lasts until its track plays again: a Stop the
    person then makes short of the line is a skip, as on any listen."""
    monkeypatch.setattr(tracker, "_carried", False)
    writes, lastfm = recorder
    rows = []
    monkeypatch.setattr(tracker, "_write_listen", rows.append)
    t1 = _item("t1")
    tracker.track_play_event("playing", 40.0, 200.0, t1)
    tracker.track_play_event("stopped", 0.0, 0.0, None, restart=True)
    tracker.track_play_event("playing", 41.0, 200.0, t1)
    tracker.track_play_event("stopped", 0.0, 200.0, t1)
    assert tracker.written(10)
    assert [(r["tid"], r["skip"]) for r in rows] == [("t1", True)]


def test_a_switch_with_nowhere_to_resume_carries_nothing(recorder, monkeypatch):
    """A carry an earlier switch left standing — the output it went to said
    nothing yet that plays or ends it (attached, no track named) — is no carry
    of a later switch with no spot: that one's new output ends the listen at
    its first word."""
    monkeypatch.setattr(tracker, "_carried", False)
    writes, lastfm = recorder
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.carry_listen(True)
    tracker.track_play_event("stopped", 0.0, 0.0, None)                   # the attach: no track
    tracker.carry_listen(False)                                           # switched on, no spot
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert len(_history_rows(writes)) == 1 and tracker._play_session is None


def test_a_stop_on_the_output_a_switch_went_to_ends_the_listen_it_carried(recorder, monkeypatch):
    """Switched while paused and stopped there before it played: the listen
    ends at the Stop, as a Stop after a pause ends it on any output — not at
    whatever plays next, hours later."""
    monkeypatch.setattr(tracker, "_carried", False)
    writes, lastfm = recorder
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.track_play_event("paused", 60.0, 200.0, _item("t1"))
    tracker.carry_listen(True)
    tracker.track_play_event("stopped", 0.0, 0.0, None)                   # the attach
    tracker.track_play_event("paused", 60.0, 200.0, _item("t1"))          # the spot, held paused
    tracker.track_play_event("stopped", 0.0, 200.0, _item("t1"))          # the person's Stop there
    assert len(_history_rows(writes)) == 1 and tracker._play_session is None
    assert not tracker._carried


def test_a_correction_never_splits_the_listen_a_switch_carried(recorder, monkeypatch):
    """N-19: a switch's start that the renderer played from the top while
    the clock ran on from the switch's second. The output's correction to
    where it plays — under 5 s here, while paused — is no play from the top:
    the next play goes on with the listen, one row and one now-playing. A
    play from the top after it, past 30 s of the corrected timeline, is a new
    listen as before."""
    monkeypatch.setattr(tracker, "_carried", False)
    writes, lastfm = recorder
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 84.0, 200.0, _item("t1"))
    tracker.carry_listen(True)
    tracker.track_play_event("stopped", 0.0, 0.0, None)                   # the new output attaches
    tracker.track_play_event("loading", 84.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 86.0, 200.0, _item("t1"))         # the clock, from the switch's second
    tracker.track_play_event("paused", 90.0, 200.0, _item("t1"))
    tracker.track_play_event("paused", 3.0, 200.0, _item("t1"), corrected=True)   # where it plays
    tracker.track_play_event("playing", 3.5, 200.0, _item("t1"))
    tracker.track_play_event("playing", 40.0, 200.0, _item("t1"))
    assert _history_rows(writes) == [] and lastfm == ["update_now_playing"]
    tracker.track_play_event("playing", 1.0, 200.0, _item("t1"))          # the person's replay
    assert len(_history_rows(writes)) == 1 and lastfm == ["update_now_playing"] * 2


def test_a_correction_on_a_tick_with_no_identity_is_still_the_listens(recorder):
    """A corrected tick whose slot resolved to no item (a queue edit under
    way) belongs to the listen in progress: the next play under 5 s goes on
    with it."""
    writes, lastfm = recorder
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 84.0, 200.0, _item("t1"))
    tracker.track_play_event("paused", 3.0, 200.0, None, corrected=True)
    tracker.track_play_event("playing", 3.5, 200.0, _item("t1"))
    assert _history_rows(writes) == [] and lastfm == ["update_now_playing"]


class _Watched:
    """The tracker's lock, saying when a caller had to wait for it."""

    def __init__(self, lock, on_wait):
        self._lock, self._on_wait = lock, on_wait

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self._on_wait()
            self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


@pytest.mark.parametrize("read", ["carry", "start"])
def test_a_carry_and_the_open_listens_start_never_wait_on_the_write_of_a_listen(recorder, monkeypatch, read):
    """B-146: what a switch carries (carry_listen) and where an import of the
    Last.fm history stops (open_listen_started_at) are read under the lock a
    tick holds, and never wait on the write of the listen the tick ended —
    taken off the open listen under that lock and written by the writer of
    finished listens (a write may wait out a rewrite of its track). Read
    while its row is being written: the carry finds no listen to carry, and
    the start is that listen's until its row is written."""
    import threading
    monkeypatch.setattr(tracker, "_carried", False)
    tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
    tracker.track_play_event("playing", 150.0, 200.0, _item("t1"))
    started = tracker._play_session.started_at
    waited, seen, readers, written = [], [], [], threading.Event()
    monkeypatch.setattr(tracker, "_lock", _Watched(tracker._lock,
                                                   lambda: waited.append(threading.current_thread())))
    save = tracker._save_play_session

    def read_as_it_is_written(s):
        reader = threading.Thread(target=lambda: seen.append(
            tracker.carry_listen(True) if read == "carry" else tracker.open_listen_started_at()))
        readers.append(reader)
        reader.start()
        reader.join(5)
        assert not reader.is_alive()
        save(s)
        written.set()

    monkeypatch.setattr(tracker, "_save_play_session", read_as_it_is_written)
    tracker.track_play_event("stopped", 150.0, 200.0, _item("t1"))
    # The test waits for the write without the lock (written() takes it): a
    # reader that waited then waited on the test, not on the write
    assert written.wait(10)
    assert tracker._play_session is None and len(_history_rows(recorder[0])) == 1
    assert tracker._saving == [] and [t for t in waited if t in readers] == []
    assert (tracker._carried, seen) == (False, [None if read == "carry" else started])
    assert tracker.open_listen_started_at() is None


def test_a_tick_hands_the_listen_it_ends_to_the_writer_and_returns(recorder, monkeypatch):
    """B-275: the tick that ends a listen never waits on its write — for
    DLNA it is the loop a person's Next or Stop waits on. The one writer of
    finished listens writes them in the order they ended, each stamped with
    the moment its tick ended it; until its row is written a listen is still
    the open one to an import of the history (open_listen_started_at)."""
    import threading
    lastfm = recorder[1]
    held, writing, ends = threading.Event(), threading.Event(), []

    def write(p):
        writing.set()
        assert held.wait(10)
        ends.append((p["tid"], p["end"]))
    monkeypatch.setattr(tracker, "_write_listen", write)
    try:
        tracker.track_play_event("playing", 10.0, 200.0, _item("t1"))
        tracker.track_play_event("playing", 150.0, 200.0, _item("t1"))
        first = tracker._play_session.started_at
        tracker.track_play_event("playing", 2.0, 200.0, _item("t2"))         # Next: t1 ends
        assert writing.wait(5)                                              # its write is held
        tracker.track_play_event("playing", 120.0, 200.0, _item("t2"))
        ended = datetime.now(timezone.utc)
        tracker.track_play_event("stopped", 0.0, 0.0, None)                 # Stop: t2 ends, returned
        assert tracker._play_session is None and [s.track_id for s in tracker._saving] == ["t1", "t2"]
        assert tracker.open_listen_started_at() == first
        assert not tracker.written(0.2)
    finally:
        released = datetime.now(timezone.utc)
        held.set()
    assert tracker.written(10) and tracker._saving == []
    assert [t for t, _end in ends] == ["t1", "t2"]
    assert ends[0][1] <= ended <= ends[1][1] < released     # each ends at its tick, not at its write
    assert lastfm == ["update_now_playing", "scrobble", "update_now_playing", "scrobble"]
