"""The Scrobbling switch (Profile) holds back every play report to Last.fm —
the live now-playing as well as the scrobble — and a switch that cannot be
read sends nothing (playback/tracker._scrobble_async, the one gate). Of the
'lastfm' cooldown only Last.fm's own refusal holds a report back, never the
window an outage armed (LASTFM-LEDGER-1, api_cooldown.refusing).

On a real PostgreSQL: the module's scratch database (conftest.scratch_dsn)
holds the switch and takes the listens. Last.fm itself is a recorder in place
of the network object the tracker would build for the owner's session.
"""

import json
import sys
import threading
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

from conftest import PG  # noqa: E402
from playback import tracker  # noqa: E402
from playback.queue import QueueItem  # noqa: E402


class _LastFm:
    """Records each call the tracker makes of the Last.fm network."""

    def __init__(self):
        self.calls: list[str] = []
        self.called = threading.Event()
        self.each = threading.Semaphore(0)

    def __getattr__(self, method):
        def call(**kwargs):
            self.calls.append(method)
            self.called.set()
            self.each.release()
        return call


def _pool(minconn=1, **connect):
    import psycopg2.pool
    return psycopg2.pool.ThreadedConnectionPool(minconn, 2, **connect)


def _heard_nothing(lastfm) -> bool:
    """The reports go out on a thread of their own: give one half a second
    to say anything at all."""
    return not lastfm.called.wait(0.5) and lastfm.calls == []


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    import db_pool
    pool = _pool(dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    lastfm = _LastFm()
    monkeypatch.setattr(tracker, "_get_scrobbler", lambda: lastfm)
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_carried", False)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    yield conn, lastfm
    conn.close()
    pool.closeall()


def _switch(conn, on: bool) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO user_settings (key, value) VALUES ('lastfm.scrobbling_enabled', %s::jsonb)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """, (json.dumps(on),))


def _item(track_id: str) -> QueueItem:
    return QueueItem(track_id=track_id, media_file_id=None,
                     source={"kind": "proxy", "token": "tok" + track_id},
                     title="A Title", artist="An Artist", duration_seconds=200.0,
                     preview=True, provider="youtube", excerpt=False)


def _listen(track_id: str, positions) -> None:
    for pos in positions:
        tracker.track_play_event("playing", pos, 200.0, _item(track_id))


def test_with_scrobbling_off_last_fm_hears_nothing_not_even_now_playing(node):
    conn, lastfm = node
    _switch(conn, False)
    _listen(str(uuid.uuid4()), (0.0, 1.0, 150.0, 199.0))
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert tracker.written(10) and _heard_nothing(lastfm)


def test_a_switch_that_cannot_be_read_sends_nothing_and_says_so(node, monkeypatch, caplog):
    _, lastfm = node
    import db_pool
    # A database that is not there: every read of the switch fails.
    pool = _pool(minconn=0, dbname="sautium_test_no_such_database", **PG)
    monkeypatch.setattr(db_pool, "_pool", pool)
    try:
        with caplog.at_level("ERROR", logger=tracker.logger.name):
            _listen(str(uuid.uuid4()), (0.0, 150.0))
    finally:
        pool.closeall()
    assert _heard_nothing(lastfm)
    assert any("Scrobbling" in r.getMessage() for r in caplog.records
               if r.name == tracker.logger.name and r.levelname == "ERROR")


def test_a_node_with_no_last_fm_session_reads_no_switch(node, monkeypatch, caplog):
    """Nothing to send, nothing to ask: with no session the switch is not
    read — one that cannot be read says nothing."""
    import db_pool
    monkeypatch.setattr(tracker, "_get_scrobbler", lambda: None)
    pool = _pool(minconn=0, dbname="sautium_test_no_such_database", **PG)
    monkeypatch.setattr(db_pool, "_pool", pool)
    try:
        with caplog.at_level("ERROR", logger=tracker.logger.name):
            assert tracker._scrobble_async("update_now_playing", track_id=None,
                                           artist="An Artist", title="A Title")
    finally:
        pool.closeall()
    assert not [r for r in caplog.records
                if r.name == tracker.logger.name and r.levelname == "ERROR"]


def test_a_listen_the_switch_held_back_scrobbles_once_it_is_on_before_the_threshold(node):
    conn, lastfm = node
    _switch(conn, False)
    track = str(uuid.uuid4())
    _listen(track, (0.0, 20.0))           # its start: now-playing held back
    _switch(conn, True)
    _listen(track, (120.0,))              # past half of it: the scrobble goes
    assert lastfm.called.wait(5)
    assert lastfm.calls == ["scrobble"]


@pytest.fixture
def cooldowns(node, monkeypatch):
    import api_cooldown
    conn, _ = node
    monkeypatch.setattr(api_cooldown, "_cache", {})
    monkeypatch.setattr(api_cooldown, "_refused", {})
    _switch(conn, True)
    yield api_cooldown
    with conn.cursor() as cur:
        cur.execute("TRUNCATE external_api_cooldown")


def test_an_outages_window_holds_no_report(node, cooldowns):
    """The window an outage armed outlasts it: the route back, the person's
    listen goes to Last.fm as it would with no window at all."""
    _, lastfm = node
    cooldowns.arm("lastfm", "Last.fm unreachable: ConnectError", escalate=False)
    assert cooldowns.cooling_down("lastfm") is not None
    _listen(str(uuid.uuid4()), (0.0, 150.0))
    assert lastfm.each.acquire(timeout=5) and lastfm.each.acquire(timeout=5)
    assert sorted(lastfm.calls) == ["scrobble", "update_now_playing"]   # each on a thread of its own


def test_a_refusal_holds_every_report_back_and_says_so(node, cooldowns, caplog):
    """Last.fm asked us to stop: nothing goes, and what does not go is lost
    to Last.fm — said at warning, the track by its id, never its title."""
    _, lastfm = node
    until = cooldowns.arm("lastfm", "Last.fm rate limit (29)")
    track = str(uuid.uuid4())
    with caplog.at_level("WARNING", logger=tracker.logger.name):
        _listen(track, (0.0, 150.0, 199.0))
        tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert tracker.written(10) and _heard_nothing(lastfm)
    said = [r.getMessage() for r in caplog.records
            if r.name == tracker.logger.name and r.levelname == "WARNING"]
    stop = f"Last.fm asked us to stop until {until:%H:%M} UTC"
    assert said == [f"Last.fm update_now_playing of track {track} not sent: {stop}",
                    f"Last.fm scrobble of track {track} not sent: {stop}"]
    assert not [r for r in caplog.records if "A Title" in r.getMessage() or "An Artist" in r.getMessage()]
