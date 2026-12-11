"""The Last.fm history walk (backend/lastfm_history.py).

The page reader and the per-name key are pure. The walk itself — pages into
the waiting room, this node's own scrobbles left out, the cursor surviving a
restart, a second sync reading nothing twice, the Worker's bound and the
listens it leaves on Last.fm — runs against a real PostgreSQL (a throwaway
database built from the migrations, the connection pool pointed at it), with
the network's Worker faked at the node's door to it (tests/lastfm_fakes.py)
over a list of listens. Skipped where there is no cluster.
"""

import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
lastfm = pytest.importorskip("lastfm")
lastfm_history = pytest.importorskip("lastfm_history")
from tests import lastfm_fakes  # noqa: E402
from tests.lastfm_fakes import NODE_KEY, FakeWorker, listen  # noqa: E402

# Yesterday at 18:00 UTC, not a date: the walk's top is the real clock
# (_open_walk), and a later sync re-reads only LATE_SCROBBLE_WINDOW behind it.
# The fixed 2026-09-20 fell out of that window on 2026-10-04 and the second
# sync's new scrobble with it.
T0 = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
    hour=18, minute=0, second=0, microsecond=0)
ACCOUNT = {"username": "Vale", "sk": "a-session-key", "ticket": "v1.a-ticket"}


def test_a_page_reads_dated_listens_and_keeps_mbids_as_hints():
    """A page as the Worker shapes it (the one playing now is none of it):
    a nameless listen counts for the page's end and its next bound, never as
    an item; an MBID that is no UUID is no hint."""
    page = lastfm._recent_tracks({"total": 3, "listens": [
        {"played_at": 1758391200, "artist": "Sade", "artist_mbid": "2f9ecbed-27be-40e6-abca-6de49d50299e",
         "title": "Kiss of Life", "mbid": "not-a-uuid", "album": "Love Deluxe",
         "album_mbid": "0d2cb66c-3a32-4f81-b977-9231c461c34a"},
        {"played_at": 1758391000, "artist": "Radio Host", "artist_mbid": "", "title": "Station ID",
         "mbid": "", "album": "", "album_mbid": ""},
        {"played_at": 1758390800, "artist": "Sade", "artist_mbid": "", "title": "",
         "mbid": "", "album": "", "album_mbid": ""}]})
    assert page["total"] == 3 and page["dated"] == 3
    assert page["oldest"] == datetime.fromtimestamp(1758390800, tz=timezone.utc)
    assert page["items"] == [
        {"played_at": datetime.fromtimestamp(1758391200, tz=timezone.utc), "artist": "Sade",
         "title": "Kiss of Life", "album": "Love Deluxe",
         "artist_mbid": "2f9ecbed-27be-40e6-abca-6de49d50299e",
         "album_mbid": "0d2cb66c-3a32-4f81-b977-9231c461c34a", "track_mbid": None},
        {"played_at": datetime.fromtimestamp(1758391000, tz=timezone.utc), "artist": "Radio Host",
         "title": "Station ID", "album": None,
         "artist_mbid": None, "album_mbid": None, "track_mbid": None},
    ]


def test_a_page_of_fewer_than_the_workers_page_is_the_ranges_last():
    """The walk ends on a page with fewer dated listens than a full one: the
    node's size and the Worker's are one."""
    worker = (BACKEND.parent / "worker" / "lastfm.js").read_text(encoding="utf-8")
    page = int(re.search(r"const HISTORY_PAGE = (\d+);", worker).group(1))
    assert lastfm_history.PAGE_SIZE == lastfm_fakes.HISTORY_PAGE == page


def test_a_name_waits_under_the_head_of_its_credit():
    assert lastfm_history.name_key("Sade feat. Someone Else") == "sade"
    assert lastfm_history.name_key("  Beth Hart & Joe Bonamassa ") == "beth hart & joe bonamassa"


# ---------------------------------------------------------------------------
# The walk, on a real cluster
# ---------------------------------------------------------------------------

@pytest.fixture
def worker(monkeypatch):
    """The Worker, with pages of three listens."""
    fake = FakeWorker().install(monkeypatch)
    fake.page = 3
    monkeypatch.setattr(lastfm_history, "PAGE_SIZE", 3)
    return fake


@pytest.fixture
def walk(scratch_dsn, worker, monkeypatch):
    import api_cooldown
    import db_pool
    import lastfm_auth
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(api_cooldown, "_cache", {})
    monkeypatch.setattr(lastfm_history, "_notify", lambda: None)
    monkeypatch.setattr(lastfm_auth, "_notify", lambda: None)
    monkeypatch.setattr(lastfm_auth, "_last_error", None)
    monkeypatch.setattr(lastfm_auth, "_account", dict(ACCOUNT))
    lastfm_history._cancel.clear()   # start() clears it; these tests call _run directly
    conn = psycopg2.connect(scratch_dsn, options="-c timezone=UTC")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE lastfm_import, pending_scrobble_artists, pending_scrobbles, lastfm_calls, "
                    "lastfm_shares, external_api_cooldown, user_settings, tracks CASCADE")
    yield conn
    conn.close()
    pool.closeall()


def _history(worker, *minutes, titled=None):
    """The account's listens at T0 + `minutes`, newest first, as Last.fm
    holds them; `titled` overrides a minute's title."""
    titled = titled or {}
    worker.listens = sorted((listen(T0 + timedelta(minutes=m), "Sade", titled.get(m, f"Song {m}"), "Love Deluxe")
                             for m in minutes), key=lambda x: x["played_at"], reverse=True)


def _pages(worker) -> list:
    """(to, from) of every history page the node asked for, as datetimes."""
    def at(ts):
        return None if ts is None else datetime.fromtimestamp(ts, tz=timezone.utc)
    return [(at(req.get("to")), at(req.get("from"))) for path, req in worker.requests if path == "/v1/history"]


def _at(minutes, seconds=0):
    return T0 + timedelta(minutes=minutes, seconds=seconds)


def _paused(at, own=True) -> str:
    """What the walk says, paused by the history lane until `at`: this
    node's share of it spent, or the network's lane full."""
    return lastfm_history._share_spent(lastfm.BudgetSpent("", at, own=own))


def _watching(worker, monkeypatch, before_each):
    """`before_each(request)` runs as each request reaches the Worker."""
    answer = worker._answer

    def watched(path, req):
        before_each(req)
        return answer(path, req)
    monkeypatch.setattr(worker, "_answer", watched)


def test_the_walk_fills_the_waiting_room_without_this_nodes_own_listens(walk, worker):
    own = uuid.uuid4()
    with walk.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Song 30')", (str(own),))
        # This node played minute 30 and scrobbled it; Last.fm has it 1 s off.
        cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at,
                                                      duration_listened, completed, skipped)
                       VALUES (%s, %s, %s, 200, TRUE, FALSE)""",
                    (str(own), _at(30, -1), _at(34)))
    _history(worker, 0, 10, 20, 30, 40, 50, 60)

    lastfm_history._run("vale", "connected")

    with walk.cursor() as cur:
        cur.execute("SELECT played_at FROM pending_scrobbles ORDER BY played_at")
        waiting = [r[0] for r in cur.fetchall()]
        assert waiting == [_at(m) for m in (0, 10, 20, 40, 50, 60)]
        cur.execute("SELECT name_key FROM pending_scrobble_artists")
        assert cur.fetchall() == [("sade",)]
        cur.execute("SELECT watermark_at IS NOT NULL, walk_top_at, walk_cursor_at, walk_fetched, older_left "
                    "FROM lastfm_import WHERE username = 'vale'")
        assert cur.fetchone() == (True, None, None, 7, None)
    # Pages of three walk down by their `to` bound, each re-reading the
    # second its predecessor ended on: 60-50-40, 40-30-20, 20-10-0, 0.
    pages = _pages(worker)
    assert [to for to, _ in pages[1:]] == [_at(40, 1), _at(20, 1), _at(0, 1)]
    assert all(since is None for _, since in pages)
    # the connected account's own session, the one the Worker reads for
    assert all(req["session"] == ACCOUNT for path, req in worker.requests)
    assert lastfm_history.status()["waiting"] == 6


def test_the_walk_asks_in_the_historys_own_lane(walk, worker):
    _history(worker, 0, 10, 20, 30)
    lastfm_history._run("vale", "connected")
    with walk.cursor() as cur:
        cur.execute("SELECT lane::text, calls FROM lastfm_calls")
        assert cur.fetchall() == [("history", 2)]
        cur.execute("SELECT lane::text, spent FROM lastfm_shares")
        assert cur.fetchall() == [("history", 2)]


# -- the Worker's bound ---------------------------------------------------------------

def test_a_first_walk_reads_the_newest_listens_the_bound_holds_and_counts_the_rest(walk, worker):
    """LASTFM-WORKER-1 (the owner's word of 2026-12-10): a walk reads at most
    the newest `bound` listens — the Worker's answer — and the listens it
    left on Last.fm are counted for the screen's pointer to ListenBrainz."""
    worker.bound = 5
    _history(worker, 0, 10, 20, 30, 40, 50, 60, 70, 80)

    lastfm_history._run("vale", "connected")

    with walk.cursor() as cur:
        cur.execute("SELECT played_at FROM pending_scrobbles ORDER BY played_at")
        assert [r[0] for r in cur.fetchall()] == [_at(m) for m in (40, 50, 60, 70, 80)]
        cur.execute("SELECT watermark_at IS NOT NULL, walk_top_at, older_left FROM lastfm_import")
        assert cur.fetchone() == (True, None, 4)
    assert len(_pages(worker)) == 2
    status = lastfm_history.status()
    assert status["older_left"] == 4 and status["phase"] == "done"
    assert lastfm_history._state["progress"] == "5 of 5 scrobbles read"


def _synced(walk, at, older_left=None):
    """The account as a sync at `at` left it: the walk closed there, with
    `older_left` listens left on Last.fm."""
    with walk.cursor() as cur:
        cur.execute("""INSERT INTO lastfm_import (username, watermark_at, older_left, last_sync_at)
                       VALUES ('vale', %s, %s, %s)""", (at, older_left, at))


def test_a_later_walk_the_bound_stops_counts_the_listens_it_leaves_for_good(walk, worker):
    """Each later walk starts two weeks behind the top it takes: one the
    bound stops above the last sync's top leaves the listens between them
    for good — Last.fm's own count of them is asked, one request, and joins
    the older years'. What it leaves behind the watermark is the last sync's
    own, read or counted then."""
    _synced(walk, _at(85), older_left=4)
    worker.bound = 5
    _history(worker, 0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120, 130, 140, 150)

    lastfm_history._run("vale", "sync")

    pages = _pages(worker)
    assert len(pages) == 3
    # the count: from the second after the watermark, to the walk's last listen
    assert pages[-1] == (_at(110), _at(85, 1))
    with walk.cursor() as cur:
        cur.execute("SELECT played_at FROM pending_scrobbles ORDER BY played_at")
        assert [r[0] for r in cur.fetchall()] == [_at(m) for m in (110, 120, 130, 140, 150)]
        cur.execute("SELECT older_left, watermark_at > %s FROM lastfm_import", (_at(85),))
        assert cur.fetchone() == (4 + 2, True)          # 90 and 100 join the older years' four


def test_a_later_walk_the_bound_stops_behind_the_watermark_leaves_nothing_new(walk, worker):
    _synced(walk, _at(145), older_left=4)
    worker.bound = 5
    _history(worker, *range(0, 160, 10))

    lastfm_history._run("vale", "sync")

    assert len(_pages(worker)) == 2                   # no count asked
    with walk.cursor() as cur:
        cur.execute("SELECT older_left FROM lastfm_import")
        assert cur.fetchone() == (4,)


def test_the_last_page_and_its_count_land_together_or_neither(walk, worker):
    """The count is asked before the page is kept: a share spent on it
    pauses the walk with the page unkept, and the next sync reads it again
    and counts."""
    _synced(walk, _at(85), older_left=4)
    worker.bound = 5
    worker.shares["history"] = {"spent": 0, "share": 2}
    _history(worker, *range(0, 160, 10))

    lastfm_history._run("vale", "sync")

    assert lastfm_history.status()["paused"] == _paused(worker.frees_at)
    with walk.cursor() as cur:
        cur.execute("SELECT played_at FROM pending_scrobbles ORDER BY played_at")
        assert [r[0] for r in cur.fetchall()] == [_at(m) for m in (130, 140, 150)]
        cur.execute("SELECT older_left, walk_cursor_at FROM lastfm_import")
        assert cur.fetchone() == (4, _at(130, 1))

    worker.shares["history"] = {"spent": 0, "share": 100}
    with walk.cursor() as cur:                         # its time passed
        cur.execute("UPDATE lastfm_shares SET frees_at = now() - interval '1 second', "
                    "renews_at = now() - interval '1 second'")
    lastfm_history._run("vale", "sync")

    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (5,)
        cur.execute("SELECT older_left, walk_top_at FROM lastfm_import")
        assert cur.fetchone() == (6, None)


# -- the history's share -----------------------------------------------------------------

def test_the_walk_asks_nothing_while_its_share_is_spent_and_says_until_when(walk, worker):
    frees = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0)
    with walk.cursor() as cur:
        cur.execute("""INSERT INTO lastfm_shares (lane, node_pubkey, spent, share, renews_at, frees_at, refused_own)
                       VALUES ('history', %(k)s, 40, 40, %(f)s, %(f)s, true)""", {"k": NODE_KEY, "f": frees})
    _history(worker, 0, 10, 20)

    lastfm_history._run("vale", "connected")

    assert worker.requests == []
    paused = lastfm_history.status()["paused"]
    assert paused == _paused(frees) and f"after {frees.day} {frees:%B}" in paused
    assert paused.startswith("The import's share of Last.fm requests is used up")


def test_the_networks_full_history_lane_is_said_as_the_networks_until_it_frees(walk, worker):
    """The history lane full across the network (the Worker's 503), not
    this node's share: the walk pauses saying so, and a sync before the time
    it named asks nothing and says it again — the refusal kept with whose it
    was, whatever this node's own word said before."""
    frees = (datetime.now(timezone.utc) + timedelta(hours=5)).replace(microsecond=0)
    with walk.cursor() as cur:
        cur.execute("""INSERT INTO lastfm_shares (lane, node_pubkey, spent, share, renews_at)
                       VALUES ('history', %(k)s, 40, 40, %(r)s)""",
                    {"k": NODE_KEY, "r": datetime.now(timezone.utc) - timedelta(seconds=1)})
    worker.next = [(503, {"error": "spent", "lane": "history", "frees_at": frees.isoformat().replace("+00:00", "Z")})]
    _history(worker, 0, 10, 20)

    lastfm_history._run("vale", "connected")
    paused = lastfm_history.status()["paused"]
    assert paused == _paused(frees, own=False) and "across the network" in paused

    lastfm_history._run("vale", "sync")
    assert len(worker.requests) == 1 and lastfm_history.status()["paused"] == paused


def test_a_word_that_left_the_share_spent_names_when_it_renews(walk, worker):
    """No refusal yet, the last answer's word at the share: the walk asks
    nothing, and says when the word renews rather than "later"."""
    renews = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0)
    with walk.cursor() as cur:
        cur.execute("""INSERT INTO lastfm_shares (lane, node_pubkey, spent, share, renews_at, frees_at)
                       VALUES ('history', %(k)s, 40, 40, %(r)s, NULL)""", {"k": NODE_KEY, "r": renews})
    _history(worker, 0, 10, 20)

    lastfm_history._run("vale", "sync")

    assert worker.requests == []
    assert lastfm_history.status()["paused"] == _paused(renews)


def test_a_word_at_the_share_names_the_instant_the_others_ending_carries_it(walk, worker):
    """The word at the share, its own renewal three weeks off, and the
    first instant the others' 32 days ending would carry it two days off:
    the walk says that instant."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    moves = now + timedelta(days=2)
    with walk.cursor() as cur:
        cur.execute("""INSERT INTO lastfm_shares (lane, node_pubkey, spent, share, renews_at, moves_at, frees_at)
                       VALUES ('history', %(k)s, 40, 40, %(r)s, %(m)s, NULL)""",
                    {"k": NODE_KEY, "r": now + timedelta(days=21), "m": moves})
    _history(worker, 0, 10, 20)

    lastfm_history._run("vale", "sync")

    assert worker.requests == []
    assert lastfm_history.status()["paused"] == _paused(moves)


def test_a_walk_its_share_stops_mid_way_pauses_and_goes_on_where_it_stopped(walk, worker):
    worker.shares["history"] = {"spent": 0, "share": 1}
    _history(worker, 0, 10, 20, 30, 40, 50, 60)

    lastfm_history._run("vale", "connected")

    assert len(_pages(worker)) == 2                   # the second refused, never charged
    assert lastfm_history.status()["paused"] == _paused(worker.frees_at)
    with walk.cursor() as cur:
        cur.execute("SELECT walk_cursor_at FROM lastfm_import WHERE username = 'vale'")
        assert cur.fetchone() == (_at(40, 1),)
    assert lastfm.budget_left(lastfm.HISTORY) == 0

    worker.shares["history"] = {"spent": 0, "share": 100}
    with walk.cursor() as cur:
        cur.execute("UPDATE lastfm_shares SET frees_at = now() - interval '1 second', "
                    "renews_at = now() - interval '1 second'")
    lastfm_history._run("vale", "sync")

    assert _pages(worker)[2][0] == _at(40, 1)
    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (7,)


# -- the session, the canon and the slice stream ------------------------------------------

def _listener(dsn, *channels):
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        for ch in channels:
            cur.execute(f"LISTEN {ch}")
    return conn


def _heard(conn) -> set:
    import select
    got = set()
    while select.select([conn], [], [], 0.3) != ([], [], []):
        conn.poll()
        got |= {n.channel for n in conn.notifies}
        conn.notifies.clear()
    return got


def test_the_names_wait_outside_the_slice_stream_while_the_walk_reads(walk, worker, scratch_dsn, monkeypatch):
    """While a session reads pages its row says so — the MB slice stream
    leaves the waiting room's names out meanwhile, so no request is drawn
    from the newest scrobbles alone — and the walk wakes no slice cycle of
    its own: the names join the stream when the session stops, at its pace."""
    seen = []

    def reading(req):
        with walk.cursor() as cur:
            cur.execute("SELECT reading_since IS NOT NULL FROM lastfm_import WHERE username = 'vale'")
            seen.append(cur.fetchone()[0])
    _watching(worker, monkeypatch, reading)
    _history(worker, 0, 10, 20, 30, 40)
    listener = _listener(scratch_dsn, "sautium_mb_pending")
    try:
        lastfm_history._run("vale", "connected")
        assert seen and all(seen)
        with walk.cursor() as cur:
            cur.execute("SELECT reading_since FROM lastfm_import WHERE username = 'vale'")
            assert cur.fetchone() == (None,)
        assert _heard(listener) == set()
    finally:
        listener.close()


def test_the_scrobble_canon_places_nothing_while_a_session_reads_and_its_end_wakes_it(walk, worker, monkeypatch):
    """A pass mid-walk would place the newest listens first, and the engaged
    set — the similar artists, both slice streams — would grow in the order
    the owner listened: the canon takes no scope while a session reads, and
    the session's end wakes it with every name the pages touched."""
    import threading

    from canon import scrobbles
    taken = []
    _watching(worker, monkeypatch, lambda req: taken.append(scrobbles._take_scope()))
    monkeypatch.setattr(scrobbles, "_scope", {"full": False, "names": set(), "artists": set()})
    monkeypatch.setattr(scrobbles, "_wake_event", threading.Event())
    woken, wake = [], scrobbles.wake

    def watched_wake(names=None, artist_ids=None):
        woken.append((sorted(names or ()), lastfm_history.reading()))
        wake(names, artist_ids)

    monkeypatch.setattr(scrobbles, "wake", watched_wake)
    _history(worker, 0, 10, 20, 30, 40)
    monkeypatch.setitem(lastfm_history._state, "running", True)        # as start() leaves it
    lastfm_history._run("vale", "connected")
    assert taken and all(t is None for t in taken)
    # Each page's names are kept while the session reads; the wake that runs
    # the pass comes once it stopped.
    assert woken[-1] == ([], False) and all(reading for _, reading in woken[:-1])
    assert scrobbles._take_scope() == {"full": False, "names": ["sade"], "artists": []}


def test_a_session_reads_no_page_while_a_pass_runs_and_no_pass_starts_while_it_runs(walk, worker, monkeypatch):
    """A pass under way when Sync is pressed ends before the session reads a
    page, and none takes a scope from the moment it is pressed until the
    session stops: listens placed while pages come in, newest first, would be
    the newest pages'."""
    import threading
    import time

    from canon import scrobbles
    pages, taken = [], []

    def watching(req):
        pages.append(time.monotonic())
        taken.append(scrobbles._take_scope())
    _watching(worker, monkeypatch, watching)
    monkeypatch.setattr(scrobbles, "_wake_event", threading.Event())
    monkeypatch.setattr(scrobbles, "_scope", {"full": False, "names": set(), "artists": set()})
    _history(worker, 0, 10, 20, 30, 40)
    scrobbles._pass_lock.acquire()                        # a pass under way, as _consume holds it
    try:
        assert lastfm_history.start("sync")
        assert scrobbles._take_scope() is None            # none starts once Sync is pressed
        time.sleep(0.3)
        assert pages == []                                # the session waits for the pass
    finally:
        released = time.monotonic()
        scrobbles._pass_lock.release()
    next(t for t in threading.enumerate() if t.name == "lastfm-history").join(10)
    assert pages and min(pages) >= released
    assert all(t is None for t in taken)
    assert scrobbles._take_scope() == {"full": False, "names": ["sade"], "artists": []}


def test_a_failed_session_stops_reading_and_a_start_clears_what_a_dead_one_left(walk, worker, monkeypatch):
    def fails(req):
        raise RuntimeError("Last.fm went away")
    _watching(worker, monkeypatch, fails)
    lastfm_history._run("vale", "connected")
    with walk.cursor() as cur:
        cur.execute("SELECT reading_since FROM lastfm_import WHERE username = 'vale'")
        assert cur.fetchone() == (None,)
        cur.execute("UPDATE lastfm_import SET reading_since = now()")   # a process killed mid-walk
    lastfm_history.reset_reading()
    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM lastfm_import WHERE reading_since IS NOT NULL")
        assert cur.fetchone() == (0,)


def test_a_second_sync_reads_behind_the_watermark_and_adds_nothing_twice(walk, worker):
    _history(worker, 0, 10, 20)
    lastfm_history._run("vale", "connected")
    worker.requests.clear()
    _history(worker, 0, 10, 20, 90)                   # minute 90: played on the phone

    lastfm_history._run("vale", "sync")

    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (4,)
    after = _pages(worker)[0][1]
    assert after is not None and after < T0           # two weeks behind the watermark


@pytest.mark.parametrize("answer", [
    (200, {"ok": False, "lastfm": {"error": 9, "message": "Invalid session key - Please re-authenticate"},
           "charged": True}),
    (403, {"error": "ticket"}),
], ids=["lastfm-error-9", "ticket-refused"])
def test_a_session_no_longer_honoured_is_forgotten_and_its_account_kept(walk, worker, answer):
    """Error 9: the owner revoked the access, or the session was issued to a
    key the Worker no longer holds; the Worker's refusal of the ticket: the
    node's key is not the one the session was bound to. The connection is
    dropped, so the window offers to connect again instead of reading
    "connected"; the account's name stays with its history."""
    import lastfm_auth
    lastfm_auth.persist("Vale", "sk-of-the-old-key", "v1.old-ticket")
    _history(worker, 0)
    worker.next = [answer]

    lastfm_history._run("vale", "sync")

    assert lastfm_auth.held() is None and lastfm_auth.username() == "Vale"
    assert lastfm_auth.status()["authorized"] is False
    assert "connect it again" in lastfm_auth.status()["error"]
    assert "connect it again" in lastfm_history.status()["error"]
    with walk.cursor() as cur:
        cur.execute("SELECT key FROM user_settings WHERE key LIKE 'lastfm.%%' ORDER BY key")
        assert cur.fetchall() == [("lastfm.username",)]


def test_a_hidden_profile_points_to_listenbrainz(walk, worker):
    worker.next = [(200, {"ok": False, "lastfm": {"error": 17, "message": "Login: User required to be "
                                                  "logged in"}, "charged": True})]
    lastfm_history._run("vale", "connected")
    assert lastfm_history.status()["error"] == lastfm_history._HIDDEN_PROFILE
    assert "listenbrainz.org" in lastfm_history._HIDDEN_PROFILE


def test_a_walk_interrupted_by_a_restart_resumes_from_its_cursor(walk, worker, monkeypatch):
    _history(worker, *range(0, 70, 10))
    asked = []

    def dies(req):
        asked.append(req)
        if len(asked) == 2:
            raise RuntimeError("the process went away")
    _watching(worker, monkeypatch, dies)
    lastfm_history._run("vale", "connected")
    with walk.cursor() as cur:
        cur.execute("SELECT walk_top_at IS NOT NULL, walk_cursor_at FROM lastfm_import")
        in_progress, cursor = cur.fetchone()
        assert in_progress and cursor == _at(40, 1)
    worker.requests.clear()

    lastfm_history._run("vale", "resume")

    assert _pages(worker)[0][0] == _at(40, 1)
    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (7,)
        cur.execute("SELECT walk_top_at FROM lastfm_import")
        assert cur.fetchone() == (None,)


def test_remove_takes_every_imported_listen_and_the_waiting_room(walk, worker):
    track = uuid.uuid4()
    with walk.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 't')", (str(track),))
        cur.execute("""INSERT INTO listening_history (track_id, started_at, completed, source)
                       VALUES (%s, %s, TRUE, 'lastfm'), (%s, %s, TRUE, 'sautium')""",
                    (str(track), T0 - timedelta(days=1), str(track), T0 + timedelta(hours=1)))
    _history(worker, 0, 10)
    lastfm_history._run("vale", "connected")

    removed = lastfm_history.remove_imported()

    assert removed == {"listens": 1, "sessions": 0, "waiting": 2}
    with walk.cursor() as cur:
        cur.execute("SELECT source FROM listening_history")
        assert cur.fetchall() == [("sautium",)]
        cur.execute("SELECT (SELECT count(*) FROM lastfm_import), (SELECT count(*) FROM pending_scrobble_artists)")
        assert cur.fetchone() == (0, 0)


def test_a_nameless_scrobble_does_not_end_the_walk(walk, worker):
    # A full page whose one scrobble has no title reads as full: the walk
    # goes on to the older pages instead of taking it for the last one.
    _history(worker, 0, 10, 20, 30, 40, titled={30: ""})

    lastfm_history._run("vale", "connected")

    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (4,)
        cur.execute("SELECT walk_fetched FROM lastfm_import")
        assert cur.fetchone() == (4,)


def test_a_page_in_flight_while_remove_runs_is_never_written(walk, worker, monkeypatch):
    # Remove lands while a page is being fetched: the page comes back after
    # the removal and must not bring back what was just removed.
    _history(worker, 0, 10)
    _watching(worker, monkeypatch, lambda req: lastfm_history.remove_imported())
    lastfm_history._run("vale", "connected")

    with walk.cursor() as cur:
        cur.execute("SELECT (SELECT count(*) FROM pending_scrobbles), "
                    "(SELECT count(*) FROM pending_scrobble_artists), "
                    "(SELECT count(*) FROM lastfm_import)")
        assert cur.fetchone() == (0, 0, 0)


def test_remove_after_a_budget_pause_leaves_no_walk_to_resume(walk, monkeypatch):
    """A walk the waiting room's budget paused resumes after a canon pass
    (resume_below_budget): removed meanwhile, it would read back the whole
    history the owner just removed."""
    started = []
    monkeypatch.setitem(lastfm_history._state, "budget", True)
    monkeypatch.setattr(lastfm_history, "start", lambda reason: started.append(reason) or True)
    lastfm_history.remove_imported()
    lastfm_history.resume_below_budget()
    assert started == []
