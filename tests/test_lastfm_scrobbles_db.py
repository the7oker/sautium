"""Sautium's listens on their way to the person's Last.fm profile
(backend/lastfm_scrobbles.py, LASTFM-WORKER-1).

The tracker reports a listen at the scrobble rule's point: it is queued in
the outbox by the one statement that reads the Scrobbling switch and the
connected account, and nothing waits on Last.fm. A full batch leaves on the
50th waiting; a partial one once the listening paused or stopped, the
backend started, an account connected or the switch turned on — at the
lane's turn, the node's share spread over the Worker's 32 days — in the
shape the Worker takes and the size its body holds, and only while the
switch is on. It waits otherwise only by the road's word: the Worker's
seconds, a share spent until the time it named, a backoff for a stop or a
refusal of the request, the first window for an outage. A refusal of the
road's never drops a listen: only Last.fm's word on a play as it was sent
does, that play alone and once another part of its batch went, and Last.fm's
two weeks, and another account's connection. The now-playing is the
person's own choice.

On a real PostgreSQL: the module's scratch database (conftest.scratch_dsn).
The Worker is faked at the node's door to it (tests/lastfm_fakes.py); the
outbox's consumer thread is not started — each test drains as its event
would.
"""

import json
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

import api_cooldown  # noqa: E402
import lastfm  # noqa: E402
import lastfm_auth  # noqa: E402
import lastfm_scrobbles  # noqa: E402
from conftest import PG  # noqa: E402
from playback import tracker  # noqa: E402
from playback.queue import QueueItem  # noqa: E402
from tests.lastfm_fakes import FakeWorker  # noqa: E402

ACCOUNT = {"username": "Vale", "sk": "a-session-key", "ticket": "v1.a-ticket"}


def _pool(minconn=1, **connect):
    import psycopg2.pool
    return psycopg2.pool.ThreadedConnectionPool(minconn, 4, **connect)


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node with the account connected and the Scrobbling switch as a
    fresh install has it (on), the now-playing as it has it (off); the
    outbox's own state fresh."""
    import db_pool
    pool = _pool(dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_carried", False)
    monkeypatch.setattr(lastfm_auth, "_account", {"username": None, "sk": None, "ticket": None})
    monkeypatch.setattr(lastfm_auth, "_last_error", None)
    monkeypatch.setattr(lastfm_auth, "_notify", lambda: None)
    monkeypatch.setattr(lastfm_scrobbles, "_held_until", 0.0)
    monkeypatch.setattr(lastfm_scrobbles, "_backoff", 0.0)
    monkeypatch.setattr(lastfm_scrobbles, "_flushes", 0)
    monkeypatch.setattr(lastfm_scrobbles, "_flushes_seen", 0)
    monkeypatch.setattr(lastfm_scrobbles, "_wake", threading.Event())
    monkeypatch.setattr(api_cooldown, "_cache", {})
    # the retry's two seconds, never waited
    monkeypatch.setattr(lastfm, "time", SimpleNamespace(monotonic=time.monotonic, time=time.time,
                                                        sleep=lambda seconds: None))
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE lastfm_outbox, user_settings, lastfm_shares, lastfm_calls, "
                    "external_api_cooldown, listening_history CASCADE")
    lastfm_auth.persist(ACCOUNT["username"], ACCOUNT["sk"], ACCOUNT["ticket"])
    yield conn
    # the writer is process state: what a test ended is written before the next
    assert tracker.written(10)
    conn.close()
    pool.closeall()


@pytest.fixture
def worker(monkeypatch):
    return FakeWorker(share=100).install(monkeypatch)


def _item(track_id: str) -> QueueItem:
    return QueueItem(track_id=track_id, media_file_id=None,
                     source={"kind": "proxy", "token": "tok" + track_id},
                     title="A Title", artist="An Artist", duration_seconds=200.0,
                     preview=True, provider="youtube", excerpt=False)


def _listen(track_id: str, positions) -> None:
    for pos in positions:
        tracker.track_play_event("playing", pos, 200.0, _item(track_id))


def _setting(conn, key: str, on: bool) -> None:
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, json.dumps(on)))


def _outbox(conn) -> list:
    with conn.cursor() as cur:
        cur.execute("SELECT username, artist, title, album, duration_s FROM lastfm_outbox ORDER BY listened_at")
        return cur.fetchall()


def _queue(n: int, *, start=None, artist="An Artist", title=None, album=None) -> list:
    """`n` listens a minute apart from `start` (two hours ago), queued as the
    tracker queues them: "Song 0", "Song 1"… unless `title` names them all."""
    start = start or datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    times = [start + timedelta(minutes=i) for i in range(n)]
    for i, at in enumerate(times):
        assert lastfm_scrobbles.queue(started_at=at, artist=artist, title=title or f"Song {i}",
                                      album=album, duration=200.0)
    return times


def _sent(worker) -> list:
    """The titles of each batch Last.fm took."""
    return [[play["track"] for play in batch] for batch in worker.scrobbled]


def _send_now() -> None:
    """The listening paused or stopped: what waits goes."""
    lastfm_scrobbles.flush()
    lastfm_scrobbles.drain()


def _held_for() -> float:
    return lastfm_scrobbles._held_until - time.time()


def _last_call_ago(conn, hours: float) -> None:
    """The scrobble lane's last call, made `hours` ago."""
    with conn.cursor() as cur:
        cur.execute("UPDATE lastfm_shares SET called_at = now() - make_interval(secs => %s) "
                    "WHERE lane = 'scrobble'", (hours * 3600,))


def _aside(conn) -> list:
    """(title, seconds until it comes back) of each play set aside, oldest
    first."""
    with conn.cursor() as cur:
        cur.execute("SELECT title, extract(epoch FROM next_try - now())::float8 FROM lastfm_outbox "
                    "WHERE next_try IS NOT NULL ORDER BY listened_at")
        return cur.fetchall()


def _come_back(conn) -> None:
    """The plays set aside come back, at the lane's turn."""
    with conn.cursor() as cur:
        cur.execute("UPDATE lastfm_outbox SET next_try = now() - interval '1 second' WHERE next_try IS NOT NULL")
    _last_call_ago(conn, lastfm_scrobbles.pace() / 3600 + 0.01)


# -- the gate: the switch and the account, at the scrobble rule's point --------------

def test_a_listen_waits_in_the_outbox_until_the_listening_stops(node, worker):
    _listen(str(uuid.uuid4()), (0.0, 1.0, 150.0))
    started = tracker._play_session.started_at
    assert _outbox(node) == [("Vale", "An Artist", "A Title", None, 200)]
    lastfm_scrobbles.drain()
    assert worker.requests == []                      # one listen waits for its batch's event

    _send_now()

    assert worker.scrobbled == [[{"artist": "An Artist", "track": "A Title",
                                  "timestamp": int(started.timestamp()), "duration": 200}]]
    assert worker.requests[0][1]["session"] == ACCOUNT and _outbox(node) == []


def test_with_scrobbling_off_nothing_is_queued_and_nothing_asked(node, worker):
    _setting(node, "lastfm.scrobbling_enabled", False)
    _setting(node, "lastfm.now_playing", True)
    _listen(str(uuid.uuid4()), (0.0, 1.0, 150.0, 199.0))
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    assert tracker.written(10)
    _send_now()
    assert _outbox(node) == [] and worker.requests == []


def test_a_listen_the_switch_held_back_is_queued_once_it_is_on_before_the_threshold(node, worker):
    _setting(node, "lastfm.scrobbling_enabled", False)
    track = str(uuid.uuid4())
    _listen(track, (0.0, 20.0))
    assert _outbox(node) == []
    _setting(node, "lastfm.scrobbling_enabled", True)
    _listen(track, (120.0,))                          # past half of it: queued
    assert _outbox(node) == [("Vale", "An Artist", "A Title", None, 200)]


def test_with_the_switch_off_nothing_is_sent_and_what_waits_goes_once_it_is_on_again(node, worker):
    """Off, nothing is posted from that moment, a full batch neither; on
    again, what waited goes — but a listen that waited past Last.fm's two
    weeks is dropped, said."""
    from routers import profile
    _queue(1, start=datetime.now(timezone.utc) - timedelta(days=15))
    _queue(50)
    profile.set_scrobbling(profile.ScrobblingUpdate(enabled=False))
    _send_now()
    assert worker.requests == []
    assert len(_outbox(node)) == 50                   # the fifteen-day-old one gone: Last.fm takes none

    profile.set_scrobbling(profile.ScrobblingUpdate(enabled=True))     # its event
    assert lastfm_scrobbles._flushes > lastfm_scrobbles._flushes_seen
    lastfm_scrobbles.drain()
    assert [len(batch) for batch in worker.scrobbled] == [50] and _outbox(node) == []


def test_a_pause_with_no_write_waiting_flushes_on_its_thread_and_starts_no_writer(node, worker):
    ran = []
    tracker.behind_writes(lambda: ran.append(threading.current_thread()))
    assert ran == [threading.current_thread()] and tracker._writer is None


def test_a_stop_flushes_behind_the_write_of_the_listen_it_ended(node, worker, monkeypatch):
    """The listen a Stop ended goes with the batch it lets go: the flush
    runs on the one writer, after that listen's write."""
    order, release = [], threading.Event()

    def save(session):
        release.wait(10)
        order.append("written")
    monkeypatch.setattr(tracker, "_save_play_session", save)
    _listen(str(uuid.uuid4()), (0.0, 1.0, 150.0))
    tracker.track_play_event("stopped", 0.0, 0.0, None)
    tracker.behind_writes(lambda: order.append(threading.current_thread().name))
    release.set()
    assert tracker.written(10) and order == ["written", "listen-writer"]


def test_a_listen_queued_again_is_one_row(node, worker):
    at = _queue(1)[0]
    assert lastfm_scrobbles.queue(started_at=at, artist="An Artist", title="Song 0", album=None, duration=200.0)
    assert len(_outbox(node)) == 1


def test_a_name_is_bound_as_the_worker_reads_one(node, worker):
    """What the Worker would refuse as malformed never reaches it: a name
    is what is left without the whitespace round it — JavaScript's trim
    counts the byte-order mark — at most 500 characters."""
    at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    assert lastfm_scrobbles.queue(started_at=at, artist="﻿ ", title="A Title", album=None, duration=200.0)
    assert lastfm_scrobbles.queue(started_at=at, artist=" An Artist\n", title="﻿A Title " + "x" * 600,
                                  album="﻿", duration=0.4)
    (row,) = _outbox(node)
    assert row[1] == "An Artist" and row[2] == ("A Title " + "x" * 600)[:500] and row[3:] == (None, None)


def test_a_node_no_account_was_connected_on_queues_nothing_and_reads_no_switch(node, monkeypatch, caplog):
    """Nothing to send, nothing to ask: with no account the switch is not
    read — one that cannot be read says nothing."""
    import db_pool
    monkeypatch.setattr(lastfm_auth, "_account", {"username": None, "sk": None, "ticket": None})
    pool = _pool(minconn=0, dbname="sautium_test_no_such_database", **PG)
    monkeypatch.setattr(db_pool, "_pool", pool)
    try:
        with caplog.at_level("ERROR"):
            assert tracker._lastfm_report("scrobble", track_id=None, artist="An Artist", title="A Title",
                                          started_at=datetime.now(timezone.utc), album=None, duration=200.0)
            assert tracker._lastfm_report("update_now_playing", track_id=None, artist="An Artist",
                                          title="A Title")
    finally:
        pool.closeall()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_switch_that_cannot_be_read_queues_nothing_and_says_so(node, worker, monkeypatch, caplog):
    import db_pool
    # A database that is not there: every read of the switch fails.
    pool = _pool(minconn=0, dbname="sautium_test_no_such_database", **PG)
    monkeypatch.setattr(db_pool, "_pool", pool)
    try:
        with caplog.at_level("ERROR", logger=tracker.logger.name):
            _listen(str(uuid.uuid4()), (0.0, 150.0))
    finally:
        pool.closeall()
    assert worker.requests == []
    said = [r.getMessage() for r in caplog.records if r.name == tracker.logger.name and r.levelname == "ERROR"]
    assert any(m.startswith("Last.fm: the listen was not queued") for m in said)


# -- batches: on events, in the Worker's shape and size ----------------------------------

def test_the_fiftieth_waiting_sends_a_full_batch_and_the_rest_waits(node, worker):
    _queue(51)
    lastfm_scrobbles.drain()
    assert [len(batch) for batch in worker.scrobbled] == [50]
    assert _sent(worker)[0][0] == "Song 0" and [r[2] for r in _outbox(node)] == ["Song 50"]


def test_a_batch_is_what_the_workers_body_holds(node, worker):
    """Fifty plays of the longest names, in a script of three bytes a
    letter, come to more than the Worker's 64 KB: a batch takes the oldest
    that fit, measured as the node encodes the body. A batch the body holds
    no more of is full — no call could carry more — so each goes at once;
    the few left over go at the lane's next turn."""
    name = "音" * lastfm_scrobbles._TEXT_MAX
    _queue(50, artist=name, title=name, album=name)
    _send_now()
    sent = [len(batch) for batch in worker.scrobbled]
    left = 50 - sum(sent)
    assert len(set(sent)) == 1 and 0 < left < sent[0] and len(_outbox(node)) == left

    _last_call_ago(node, lastfm_scrobbles.pace() / 3600 + 0.01)
    lastfm_scrobbles.drain()
    assert [len(batch) for batch in worker.scrobbled] == sent + [left]
    assert max(worker.sizes) <= 64 * 1024 - 4096          # room for a birth certificate
    assert _outbox(node) == []


def test_the_backend_start_lets_what_a_last_run_left_go(node, worker, monkeypatch):
    monkeypatch.setattr(lastfm_scrobbles, "_started", False)
    monkeypatch.setattr(lastfm_scrobbles, "_consume", lambda: None)
    _queue(3)
    lastfm_scrobbles.start()
    assert lastfm_scrobbles._flushes > lastfm_scrobbles._flushes_seen
    lastfm_scrobbles.drain()
    assert _sent(worker) == [["Song 0", "Song 1", "Song 2"]]


def test_a_partial_batch_goes_at_the_lanes_turn_and_a_full_one_at_once(node, worker):
    """A share of 100 calls in 32 days: a partial batch every 7.68 hours at
    most, counted from the lane's last call — a full batch's too."""
    pace = 32 * 86_400 / 100
    _queue(2)
    _send_now()                                       # no word yet: the first call learns the share
    assert _sent(worker) == [["Song 0", "Song 1"]]
    assert lastfm_scrobbles.pace() == pytest.approx(pace)

    later = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=50)
    _queue(2, start=later)
    lastfm_scrobbles.flush()
    turn = lastfm_scrobbles.drain()
    assert turn == pytest.approx(time.time() + pace, abs=5) and len(worker.scrobbled) == 1

    _queue(48, start=later + timedelta(minutes=2))       # the 50th waiting
    assert lastfm_scrobbles.drain() is None
    assert [len(batch) for batch in worker.scrobbled] == [2, 50]

    _queue(1, start=later - timedelta(minutes=10))
    lastfm_scrobbles.flush()
    assert lastfm_scrobbles.drain() == pytest.approx(time.time() + pace, abs=5)   # from the full batch's call
    _last_call_ago(node, pace / 3600)
    assert lastfm_scrobbles.drain() is None
    assert [len(batch) for batch in worker.scrobbled] == [2, 50, 1]


def test_a_partial_batch_waits_for_a_pause_however_long_ago_its_turn_came(node, worker):
    _queue(2)
    _send_now()
    _last_call_ago(node, 48)
    _queue(1, start=datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5))
    assert lastfm_scrobbles.drain() is None and len(worker.scrobbled) == 1
    lastfm_scrobbles.flush()
    lastfm_scrobbles.drain()
    assert len(worker.scrobbled) == 2


def test_a_flush_while_the_outbox_is_found_empty_is_kept(node, worker, monkeypatch):
    """A listen queued and its pause said between drain's look at an empty
    outbox and its account of it: the flush is the next look's."""
    query = lastfm_scrobbles.db_query

    def empty_then_paused(sql, params=None):
        rows = query(sql, params)
        if "FROM lastfm_outbox" in sql and not rows:
            _queue(1)
            lastfm_scrobbles.flush()
        return rows
    monkeypatch.setattr(lastfm_scrobbles, "db_query", empty_then_paused)
    assert lastfm_scrobbles.drain() is None and worker.requests == []
    monkeypatch.setattr(lastfm_scrobbles, "db_query", query)
    lastfm_scrobbles.drain()
    assert _sent(worker) == [["Song 0"]]


def test_the_words_pace_is_the_share_spread_over_the_workers_32_days(node, worker):
    from routers import profile
    assert profile.get_scrobbling() == {"enabled": True, "now_playing": False, "pace_s": 46_080}  # 60's
    _queue(1)
    _send_now()
    assert profile.get_scrobbling()["pace_s"] == 27_648                                             # 100's
    # the floor the words promise before any word is the Worker's own
    worker_js = (Path(__file__).resolve().parent.parent / "worker" / "lastfm.js").read_text()
    assert f"scrobble: {{ cap: 5_500, min: {lastfm_scrobbles.SHARE_FLOOR}," in worker_js


# -- waits, by the road's word ----------------------------------------------------------

def test_the_workers_word_to_come_back_holds_the_outbox_for_its_seconds(node, worker):
    _queue(2)
    worker.next = [(429, {"error": "busy", "retry_after": 30})]
    _send_now()
    assert 25 < _held_for() <= 30 and len(_outbox(node)) == 2
    lastfm_scrobbles.drain()
    assert len(worker.requests) == 1                  # nothing asked before its time


def test_a_spent_share_holds_the_outbox_until_the_time_the_worker_named(node, worker):
    _queue(2)
    worker.shares["scrobble"] = {"spent": 100, "share": 100}
    _send_now()
    assert abs(lastfm_scrobbles._held_until - worker.frees_at.timestamp()) < 2
    assert len(_outbox(node)) == 2 and worker.scrobbled == []


def test_a_spent_share_waits_for_the_instant_the_level_would_carry_it_and_goes_then(node, worker):
    """The Worker refuses the batch for the node's spent share and names the
    first instant the others' 32 days ending would carry it — two days, not
    the node's own month: the outbox waits until then, and goes then."""
    worker.frees_at = datetime.now(timezone.utc) + timedelta(days=25)
    worker.moves_at = datetime.now(timezone.utc) + timedelta(days=2)
    worker.shares["scrobble"] = {"spent": 60, "share": 60}
    _queue(3)
    _send_now()
    assert abs(lastfm_scrobbles._held_until - worker.moves_at.timestamp()) < 2 and worker.scrobbled == []

    # the instant comes: the word renews with it, and the outbox goes
    with node.cursor() as cur:
        cur.execute("UPDATE lastfm_shares SET frees_at = now() - interval '1 second', "
                    "moves_at = now() - interval '1 second' WHERE lane = 'scrobble'")
    lastfm_scrobbles._held_until = 0.0
    worker.moves_at = None
    worker.shares["scrobble"] = {"spent": 60, "share": 120}
    assert lastfm_scrobbles.drain() is None
    assert _sent(worker) == [["Song 0", "Song 1", "Song 2"]] and _outbox(node) == []


@pytest.mark.parametrize("answer", [
    (503, {"error": "stopped", "since": "2026-12-10T10:00:00Z"}),
    (200, {"ok": False, "lastfm": {"error": 13, "message": "Invalid method signature supplied"},
           "charged": True}),
    (400, {"error": "invalid"}),
], ids=["stopped", "lastfm-error-13", "malformed"])
def test_a_refusal_of_the_road_holds_every_play_for_a_backoff_that_doubles_to_a_day(node, worker, answer):
    """Last.fm's word on the key, its verdict on the request as the Worker
    built it, or the Worker's on a request it holds malformed (a node and a
    Worker that disagree): never on a play — the plays wait, within
    Last.fm's two weeks, and none is dropped."""
    _queue(3)
    backoffs = []
    for _ in range(8):
        worker.next = [answer]
        _send_now()
        backoffs.append(round(_held_for() / 60))
        lastfm_scrobbles._held_until = 0.0            # its time passed
    assert backoffs == [30, 60, 120, 240, 480, 960, 1440, 1440]
    assert len(_outbox(node)) == 3 and worker.scrobbled == []

    _send_now()                                       # the road open again
    assert _sent(worker) == [["Song 0", "Song 1", "Song 2"]] and lastfm_scrobbles._backoff == 0.0


def test_an_outage_holds_the_outbox_for_its_first_window_never_escalated(node, worker):
    _queue(2)
    worker.down = True
    for _ in range(3):
        _send_now()
        assert 29 * 60 < _held_for() <= 30 * 60
        lastfm_scrobbles._held_until = 0.0
    assert len(_outbox(node)) == 2


def test_a_failed_call_is_never_asked_again_at_once(node, worker):
    """Last.fm did not answer, or its answer was lost: the batch waits for
    the backoff — a call asked again at once could reach Last.fm twice."""
    _queue(2)
    worker.next = [(502, {"error": "upstream"})]
    _send_now()
    assert len(worker.requests) == 1 and 29 * 60 < _held_for() <= 30 * 60
    assert len(_outbox(node)) == 2


def test_a_pass_that_fails_arms_the_backoff_and_looks_again_at_its_end(node, monkeypatch, caplog):
    """A pass that failed — the database gone, a fault — read no time to
    come back: the backoff names one, so plays set aside come back on their
    own, not with the next play."""
    class Woken(Exception):
        pass

    waits = []

    class Wake:
        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) == 2:
                raise Woken

        def clear(self):
            pass

    def failing():
        raise RuntimeError("the database is gone")
    monkeypatch.setattr(lastfm_scrobbles, "_wake", Wake())
    monkeypatch.setattr(lastfm_scrobbles, "drain", failing)
    with caplog.at_level("ERROR", logger=lastfm_scrobbles.logger.name), pytest.raises(Woken):
        lastfm_scrobbles._consume()
    assert waits[0] is None and 29 * 60 < waits[1] <= 30 * 60 and 29 * 60 < _held_for() <= 30 * 60
    said = [r.getMessage() for r in caplog.records if r.name == lastfm_scrobbles.logger.name]
    assert said == ["Last.fm scrobbles: sending failed: the database is gone"]


def _refusing(worker, monkeypatch, *titles: str) -> None:
    """Last.fm's error 6 on every batch that carries one of `titles` — on
    every batch, with none named."""
    answer = worker._answer

    def refusing(path, req):
        if not titles or any(play["track"] in titles for play in req["scrobbles"]):
            return 200, {"ok": False, "lastfm": {"error": 6, "message": "Invalid parameters"}, "charged": True}
        return answer(path, req)
    monkeypatch.setattr(worker, "_answer", refusing)


def test_lastfms_word_on_one_play_of_fifty_costs_a_halving_not_fifty_calls(node, worker, monkeypatch):
    _refusing(worker, monkeypatch, "Song 37")
    _queue(50)
    lastfm_scrobbles.drain()
    assert sum(len(batch) for batch in worker.scrobbled) == 49 and _outbox(node) == []
    assert len(worker.requests) <= 2 * 6 + 1          # a halving at each of log2(50)'s levels


def test_lastfms_word_on_a_play_drops_that_play_alone(node, worker, monkeypatch, caplog):
    _refusing(worker, monkeypatch, "Song 1")
    _queue(3)
    with caplog.at_level("ERROR", logger=lastfm_scrobbles.logger.name):
        _send_now()
    assert _sent(worker) == [["Song 0"], ["Song 2"]] and _outbox(node) == []
    said = [r.getMessage() for r in caplog.records if r.name == lastfm_scrobbles.logger.name]
    assert said == ["Last.fm refused a scrobble for good (Invalid parameters) — it is dropped"]


def test_lastfms_word_on_every_part_is_the_requests_fault_and_every_play_waits(node, worker, monkeypatch, caplog):
    """Error 6 on the batch and on every part of it: nothing carried shows
    the request good, so no play is held at fault and none is dropped. The
    calls spent, the batch is set aside, and the outbox waits out the
    road's backoff."""
    _refusing(worker, monkeypatch)
    _queue(50)
    with caplog.at_level("ERROR", logger=lastfm_scrobbles.logger.name):
        lastfm_scrobbles.drain()
    assert len(worker.requests) == 2 * 6 + 1 and worker.scrobbled == []
    assert len(_outbox(node)) == 50 and len(_aside(node)) == 50 and 29 * 60 < _held_for() <= 30 * 60
    said = [r.getMessage() for r in caplog.records if r.name == lastfm_scrobbles.logger.name]
    assert said == ["Last.fm refused every part of a batch it was sent (Invalid parameters) — "
                    "its plays are set aside and the outbox waits"]


def test_plays_refused_in_both_halves_are_found_pass_by_pass_and_only_they_are_dropped(node, worker, monkeypatch):
    """Two plays Last.fm refuses, one in each half: a part carried beside
    them shows the request good, and the halving goes on, a level at a time
    and the oldest part first, while the calls last — 2·⌈log₂ n⌉ + 1 a
    batch. What they leave unresolved is set aside for two of the lane's
    turns and comes back as a batch of its own, at the lane's turn with no
    flush; only the two plays are dropped."""
    _refusing(worker, monkeypatch, "Song 3", "Song 40")
    _queue(50)
    back = lastfm_scrobbles.drain()
    assert len(worker.requests) == 2 * 6 + 1 and sum(map(len, worker.scrobbled)) == 41
    aside = _aside(node)
    assert [title for title, _ in aside] == [f"Song {i}" for i in (3, 4, 5, *range(37, 43))]
    assert all(wait == pytest.approx(2 * lastfm_scrobbles.pace(), abs=5) for _, wait in aside)
    assert back == pytest.approx(time.time() + 2 * lastfm_scrobbles.pace(), abs=5)

    for calls, waiting in ((2 * 4 + 1, 3), (3, 0)):
        _come_back(node)
        asked = len(worker.requests)
        lastfm_scrobbles.drain()
        assert len(worker.requests) - asked == calls and len(_outbox(node)) == waiting
    carried = sorted(int(title.split()[1]) for batch in _sent(worker) for title in batch)
    assert carried == [i for i in range(50) if i not in (3, 40)]


@pytest.mark.parametrize("refused, carried", [((3, 9, 15, 21, 27, 40), range(31, 37)),
                                              ((3, 9, 15, 21, 27, 33, 40), range(0))],
                         ids=["one-part-clean", "none-clean"])
def test_plays_the_calls_cannot_resolve_are_set_aside_and_the_plays_behind_them_go(
        node, worker, monkeypatch, refused, carried):
    """Plays Last.fm refuses spread over a batch, one in every part its
    calls reach but one — or in every one: what the calls leave unresolved
    is set aside, and the plays queued behind the batch go next — at once,
    or once the backoff a batch with nothing carried waits out has passed —
    never behind it again."""
    _refusing(worker, monkeypatch, *(f"Song {i}" for i in refused))
    _queue(100)
    lastfm_scrobbles.drain()
    if not carried:
        assert len(worker.requests) == 2 * 6 + 1 and worker.scrobbled == []
        assert 29 * 60 < _held_for() <= 30 * 60
        monkeypatch.setattr(lastfm_scrobbles, "_held_until", 0.0)       # the backoff's half hour passed
        lastfm_scrobbles.drain()
    first = [[f"Song {i}" for i in carried]] if carried else []
    assert len(worker.requests) == 2 * 6 + 2
    assert _sent(worker) == first + [[f"Song {i}" for i in range(50, 100)]]
    assert [title for title, _ in _aside(node)] == [f"Song {i}" for i in range(50) if i not in carried]


def test_scrobbling_turned_off_while_a_batch_is_halved_sends_nothing_more(node, worker, monkeypatch):
    """The switch is read before every part the halving sends: turned off
    once Last.fm refused the batch, nothing more goes — no part sent, none
    set aside, none dropped — and on again, the plays go."""
    answer = worker._answer

    def refused_then_off(path, req):
        _setting(node, "lastfm.scrobbling_enabled", False)
        return 200, {"ok": False, "lastfm": {"error": 6, "message": "Invalid parameters"}, "charged": True}
    monkeypatch.setattr(worker, "_answer", refused_then_off)
    _queue(50)
    lastfm_scrobbles.drain()
    assert len(worker.requests) == 1 and worker.scrobbled == []
    assert len(_outbox(node)) == 50 and _aside(node) == [] and _held_for() < 0

    monkeypatch.setattr(worker, "_answer", answer)
    _setting(node, "lastfm.scrobbling_enabled", True)
    lastfm_scrobbles.drain()
    assert [len(batch) for batch in worker.scrobbled] == [50] and _outbox(node) == []


def test_a_refused_session_keeps_the_plays_for_the_account_connected_again(node, worker):
    _queue(2)
    worker.next = [(403, {"error": "ticket"})]
    _send_now()
    assert lastfm_auth.held() is None and lastfm_auth.username() == "Vale"
    assert len(_outbox(node)) == 2
    # the listens heard meanwhile wait with them
    _queue(1, start=datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=30))
    assert len(_outbox(node)) == 3

    lastfm_auth.persist("Vale", "a-new-session-key", "v1.a-new-ticket")
    lastfm_scrobbles.connected()
    lastfm_scrobbles.drain()

    assert [len(batch) for batch in worker.scrobbled] == [3]
    assert worker.requests[-1][1]["session"]["ticket"] == "v1.a-new-ticket"


# -- what is dropped --------------------------------------------------------------------

def test_a_listen_lastfm_would_no_longer_take_is_dropped_and_counted(node, worker, caplog):
    _queue(2, start=datetime.now(timezone.utc) - timedelta(days=15))
    _queue(1)
    with caplog.at_level("WARNING", logger=lastfm_scrobbles.logger.name):
        _send_now()
    assert [len(batch) for batch in worker.scrobbled] == [1]
    assert any("2 listen(s) waited past the two weeks" in r.getMessage() for r in caplog.records)


def test_listens_queued_for_another_account_go_to_no_one(node, worker, caplog):
    _queue(2)
    lastfm_auth.persist("Someone-Else", "their-session-key", "v1.their-ticket")
    with caplog.at_level("WARNING", logger=lastfm_scrobbles.logger.name):
        _send_now()
    assert worker.requests == [] and _outbox(node) == []
    assert any("2 listen(s) queued for another Last.fm account" in r.getMessage() for r in caplog.records)


# -- the now-playing, the person's own choice -------------------------------------------

def test_the_now_playing_goes_only_where_the_person_turned_it_on(node, worker):
    from routers import profile
    assert {k: v for k, v in profile.get_scrobbling().items() if k != "pace_s"} == {
        "enabled": True, "now_playing": False}
    _listen(str(uuid.uuid4()), (0.0,))
    assert worker.requests == []                      # off until turned on

    profile.set_now_playing(profile.ScrobblingUpdate(enabled=True))
    assert profile.get_scrobbling()["now_playing"] is True
    _listen(str(uuid.uuid4()), (0.0,))

    assert worker.sent.acquire(timeout=5)
    # its thread keeps the Worker's word before this test's database goes
    for sender in [t for t in threading.enumerate() if t.name == "lastfm-now"]:
        sender.join(5)
    assert worker.requests == [("/v1/nowplaying", {"session": ACCOUNT, "artist": "An Artist",
                                                   "track": "A Title", "duration": 200})]


def test_no_now_playing_while_the_scrobbles_wait_out_the_roads_word(node, worker):
    _setting(node, "lastfm.now_playing", True)
    lastfm_scrobbles._held_until = time.time() + 600
    lastfm_scrobbles.playing_now(artist="An Artist", title="A Title", album=None, duration=200.0)
    assert worker.requests == []
