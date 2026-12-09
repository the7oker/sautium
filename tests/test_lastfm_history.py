"""The Last.fm history walk (backend/lastfm_history.py).

The page parser and the per-name key are pure. The walk itself — pages into
the waiting room, this node's own scrobbles left out, the cursor surviving a
restart, a second sync reading nothing twice — runs against a real PostgreSQL
(a throwaway database built from the migrations, the connection pool pointed
at it), with Last.fm replaced by a list of scrobbles. Skipped where there is
no cluster.
"""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.dom.minidom import parseString

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
lastfm = pytest.importorskip("lastfm")
lastfm_history = pytest.importorskip("lastfm_history")

# Yesterday at 18:00 UTC, not a date: the walk's top is the real clock
# (_open_walk), and a later sync re-reads only LATE_SCROBBLE_WINDOW behind it.
# The fixed 2026-09-20 fell out of that window on 2026-10-04 and the second
# sync's new scrobble with it.
T0 = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
    hour=18, minute=0, second=0, microsecond=0)

PAGE = """<?xml version="1.0" encoding="utf-8"?>
<lfm status="ok"><recenttracks user="vale" page="1" perPage="200" totalPages="1" total="3">
  <track nowplaying="true"><artist mbid="">Now Playing</artist><name>Live</name>
    <mbid></mbid><album mbid=""></album></track>
  <track><artist mbid="2f9ecbed-27be-40e6-abca-6de49d50299e">Sade</artist><name>Kiss of Life</name>
    <mbid>not-a-uuid</mbid><album mbid="0d2cb66c-3a32-4f81-b977-9231c461c34a">Love Deluxe</album>
    <date uts="1758391200">20 Sep 2025, 18:00</date></track>
  <track><artist mbid="">Radio Host</artist><name>Station ID</name>
    <mbid></mbid><album mbid=""></album><date uts="1758391000">20 Sep 2025, 17:56</date></track>
</recenttracks></lfm>"""


def test_a_page_reads_dated_scrobbles_and_keeps_mbids_as_hints():
    page = lastfm._recent_tracks(parseString(PAGE))
    assert page["total"] == 3 and page["dated"] == 2
    assert page["oldest"] == datetime.fromtimestamp(1758391000, tz=timezone.utc)
    assert page["items"] == [
        {"played_at": datetime.fromtimestamp(1758391200, tz=timezone.utc), "artist": "Sade",
         "title": "Kiss of Life", "album": "Love Deluxe",
         "artist_mbid": "2f9ecbed-27be-40e6-abca-6de49d50299e",
         "album_mbid": "0d2cb66c-3a32-4f81-b977-9231c461c34a", "track_mbid": None},
        {"played_at": datetime.fromtimestamp(1758391000, tz=timezone.utc), "artist": "Radio Host",
         "title": "Station ID", "album": None,
         "artist_mbid": None, "album_mbid": None, "track_mbid": None},
    ]


def test_a_name_waits_under_the_head_of_its_credit():
    assert lastfm_history.name_key("Sade feat. Someone Else") == "sade"
    assert lastfm_history.name_key("  Beth Hart & Joe Bonamassa ") == "beth hart & joe bonamassa"


# ---------------------------------------------------------------------------
# The walk, on a real cluster
# ---------------------------------------------------------------------------

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
DBNAME = "sautium_lastfm_history_test"


@pytest.fixture(scope="module")
def dsn():
    try:
        admin = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the walk test: {e}")
    admin.autocommit = True
    from desktop import db_init, node_backup as nb
    nb._drop_database(admin, DBNAME)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {DBNAME}")
    conn = psycopg2.connect(dbname=DBNAME, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
    nb._drop_database(admin, DBNAME)
    admin.close()


def _scrobble(minutes, artist="Sade", title=None):
    return {"played_at": T0 + timedelta(minutes=minutes), "artist": artist,
            "title": title or f"Song {minutes}", "album": "Love Deluxe",
            "artist_mbid": None, "album_mbid": None, "track_mbid": None}


class _FakeLastFm:
    """user.getRecentTracks over a fixed history: newest first, strictly
    before `before`, not before `after`, pages of lastfm_history.PAGE_SIZE."""
    history = []
    calls = []

    def __init__(self, lane, session_key=""):
        self.lane = lane

    def recent_tracks_page(self, user, before, after):
        self.calls.append((before, after))
        rows = sorted((s for s in self.history
                       if s["played_at"] < before and (after is None or s["played_at"] >= after)),
                      key=lambda s: s["played_at"], reverse=True)
        page = rows[:lastfm_history.PAGE_SIZE]
        return {"total": len(rows), "dated": len(page),
                "oldest": min((s["played_at"] for s in page), default=None),
                "items": [s for s in page if s["artist"] and s["title"]]}


@pytest.fixture
def walk(dsn, monkeypatch):
    import db_pool
    from config import settings
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lastfm, "LastFmService", _FakeLastFm)
    monkeypatch.setattr(lastfm_history, "_notify", lambda: None)
    monkeypatch.setattr(lastfm_history, "PAGE_SIZE", 3)
    monkeypatch.setattr(settings, "lastfm_session_key", "sk")
    monkeypatch.setattr(settings, "lastfm_username", "Vale")
    _FakeLastFm.calls = []
    lastfm_history._cancel.clear()   # start() clears it; these tests call _run directly
    conn = psycopg2.connect(dsn, options="-c timezone=UTC")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE lastfm_import, pending_scrobble_artists, pending_scrobbles, "
                    "tracks CASCADE")
    yield conn
    conn.close()
    pool.closeall()


def test_the_walk_fills_the_waiting_room_without_this_nodes_own_listens(walk):
    own = uuid.uuid4()
    with walk.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Song 30')", (str(own),))
        # This node played minute 30 and scrobbled it; Last.fm has it 1 s off.
        cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at,
                                                      duration_listened, completed, skipped)
                       VALUES (%s, %s, %s, 200, TRUE, FALSE)""",
                    (str(own), T0 + timedelta(minutes=30, seconds=-1), T0 + timedelta(minutes=34)))
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20, 30, 40, 50, 60)]

    lastfm_history._run("vale", "connected")

    with walk.cursor() as cur:
        cur.execute("SELECT played_at FROM pending_scrobbles ORDER BY played_at")
        waiting = [r[0] for r in cur.fetchall()]
        assert waiting == [T0 + timedelta(minutes=m) for m in (0, 10, 20, 40, 50, 60)]
        cur.execute("SELECT name_key FROM pending_scrobble_artists")
        assert cur.fetchall() == [("sade",)]
        cur.execute("SELECT watermark_at IS NOT NULL, walk_top_at, walk_cursor_at, walk_fetched "
                    "FROM lastfm_import WHERE username = 'vale'")
        assert cur.fetchone() == (True, None, None, 7)
    # Pages of three walk down by their `to` bound, each re-reading the
    # second its predecessor ended on: 60-50-40, 40-30-20, 20-10-0, 0.
    assert len(_FakeLastFm.calls) == 4 and all(a is None for _, a in _FakeLastFm.calls)
    assert lastfm_history.status()["waiting"] == 6


def _spent_this_month(walk, lane: str, calls: int) -> None:
    with walk.cursor() as cur:
        cur.execute("TRUNCATE lastfm_calls")
        cur.execute("INSERT INTO lastfm_calls (month, lane, calls) VALUES "
                    "(date_trunc('month', now() AT TIME ZONE 'UTC')::date, %s, %s)", (lane, calls))


def test_the_walk_waits_for_the_1st_once_the_backgrounds_share_is_spent(walk):
    """LASTFM-LAZY-1 (the design session's Q2): the import's pages are
    counted within the background's share of the node's monthly budget, and
    a share spent pauses it with a line that says until when."""
    import lastfm
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20)]
    _spent_this_month(walk, "background", lastfm.BACKGROUND_CEILING)

    lastfm_history._run("vale", "connected")

    assert _FakeLastFm.calls == []
    assert lastfm_history.status()["paused"] == lastfm_history._MONTH_SPENT
    with walk.cursor() as cur:
        cur.execute("TRUNCATE lastfm_calls")


def test_a_walk_the_budget_stops_mid_way_pauses_with_the_same_line(walk, monkeypatch):
    import lastfm as lastfm_module

    class _Spent(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            if self.calls:
                raise lastfm_module.BudgetSpent("spent")
            return super().recent_tracks_page(user, before, after)

    monkeypatch.setattr(lastfm_module, "LastFmService", _Spent)
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20, 30, 40, 50, 60)]

    lastfm_history._run("vale", "connected")

    assert len(_FakeLastFm.calls) == 1
    assert lastfm_history.status()["paused"] == lastfm_history._MONTH_SPENT
    with walk.cursor() as cur:
        cur.execute("SELECT walk_cursor_at IS NOT NULL FROM lastfm_import WHERE username = 'vale'")
        assert cur.fetchone() == (True,)


def test_the_history_import_asks_in_its_own_lane(walk, monkeypatch):
    import lastfm as lastfm_module
    lanes = []

    class _Lane(_FakeLastFm):
        def __init__(self, lane, session_key=""):
            lanes.append(lane)
    monkeypatch.setattr(lastfm_module, "LastFmService", _Lane)
    _FakeLastFm.history = [_scrobble(0)]
    lastfm_history._run("vale", "connected")
    assert lanes == [lastfm_module.HISTORY]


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


def test_the_names_wait_outside_the_slice_stream_while_the_walk_reads(walk, dsn, monkeypatch):
    """While a session reads pages its row says so — the MB slice stream
    leaves the waiting room's names out meanwhile, so no request is drawn
    from the newest scrobbles alone — and the walk wakes no slice cycle of
    its own: the names join the stream when the session stops, at its pace."""
    seen = []

    class _Watching(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            with walk.cursor() as cur:
                cur.execute("SELECT reading_since IS NOT NULL FROM lastfm_import WHERE username = 'vale'")
                seen.append(cur.fetchone()[0])
            return super().recent_tracks_page(user, before, after)

    import lastfm as lastfm_module
    monkeypatch.setattr(lastfm_module, "LastFmService", _Watching)
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20, 30, 40)]
    listener = _listener(dsn, "sautium_mb_pending")
    try:
        lastfm_history._run("vale", "connected")
        assert seen and all(seen)
        with walk.cursor() as cur:
            cur.execute("SELECT reading_since FROM lastfm_import WHERE username = 'vale'")
            assert cur.fetchone() == (None,)
        assert _heard(listener) == set()
    finally:
        listener.close()


def test_the_scrobble_canon_places_nothing_while_a_session_reads_and_its_end_wakes_it(walk, monkeypatch):
    """A pass mid-walk would place the newest listens first, and the engaged
    set — the similar artists, both slice streams — would grow in the order
    the owner listened: the canon takes no scope while a session reads, and
    the session's end wakes it with every name the pages touched."""
    import threading

    from canon import scrobbles
    taken = []

    class _Watching(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            taken.append(scrobbles._take_scope())
            return super().recent_tracks_page(user, before, after)

    import lastfm as lastfm_module
    monkeypatch.setattr(lastfm_module, "LastFmService", _Watching)
    monkeypatch.setattr(scrobbles, "_scope", {"full": False, "names": set(), "artists": set()})
    monkeypatch.setattr(scrobbles, "_wake_event", threading.Event())
    woken, wake = [], scrobbles.wake

    def watched_wake(names=None, artist_ids=None):
        woken.append((sorted(names or ()), lastfm_history.reading()))
        wake(names, artist_ids)

    monkeypatch.setattr(scrobbles, "wake", watched_wake)
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20, 30, 40)]
    monkeypatch.setitem(lastfm_history._state, "running", True)        # as start() leaves it
    lastfm_history._run("vale", "connected")
    assert taken and all(t is None for t in taken)
    # Each page's names are kept while the session reads; the wake that runs
    # the pass comes once it stopped.
    assert woken[-1] == ([], False) and all(reading for _, reading in woken[:-1])
    assert scrobbles._take_scope() == {"full": False, "names": ["sade"], "artists": []}


def test_a_session_reads_no_page_while_a_pass_runs_and_no_pass_starts_while_it_runs(walk, monkeypatch):
    """A pass under way when Sync is pressed ends before the session reads a
    page, and none takes a scope from the moment it is pressed until the
    session stops: listens placed while pages come in, newest first, would be
    the newest pages'."""
    import threading
    import time

    from canon import scrobbles
    pages, taken = [], []

    class _Watching(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            pages.append(time.monotonic())
            taken.append(scrobbles._take_scope())
            return super().recent_tracks_page(user, before, after)

    import lastfm as lastfm_module
    monkeypatch.setattr(lastfm_module, "LastFmService", _Watching)
    monkeypatch.setattr(scrobbles, "_wake_event", threading.Event())
    monkeypatch.setattr(scrobbles, "_scope", {"full": False, "names": set(), "artists": set()})
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20, 30, 40)]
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


def test_a_failed_session_stops_reading_and_a_start_clears_what_a_dead_one_left(walk, monkeypatch):
    class _Fails(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            raise RuntimeError("Last.fm went away")

    import lastfm as lastfm_module
    monkeypatch.setattr(lastfm_module, "LastFmService", _Fails)
    lastfm_history._run("vale", "connected")
    with walk.cursor() as cur:
        cur.execute("SELECT reading_since FROM lastfm_import WHERE username = 'vale'")
        assert cur.fetchone() == (None,)
        cur.execute("UPDATE lastfm_import SET reading_since = now()")   # a process killed mid-walk
    lastfm_history.reset_reading()
    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM lastfm_import WHERE reading_since IS NOT NULL")
        assert cur.fetchone() == (0,)


def test_a_second_sync_reads_behind_the_watermark_and_adds_nothing_twice(walk):
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20)]
    lastfm_history._run("vale", "connected")
    _FakeLastFm.calls = []
    _FakeLastFm.history.append(_scrobble(90, title="Played on the phone"))

    lastfm_history._run("vale", "sync")

    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (4,)
    after = _FakeLastFm.calls[0][1]
    assert after is not None and after < T0   # two weeks behind the watermark


def test_a_session_last_fm_no_longer_honours_is_forgotten(walk, monkeypatch):
    """Error 9: the owner revoked the access, or the session was issued to the
    app this node used before its API key changed. The connection is dropped,
    so the window offers to connect again instead of reading "connected"."""
    import pylast
    import lastfm as lastfm_module
    import lastfm_auth
    from config import settings
    monkeypatch.setattr(lastfm_auth, "_notify", lambda: None)
    monkeypatch.setattr(lastfm_auth, "_last_error", None)
    lastfm_auth.persist("sk-of-the-old-app", "Vale")
    _FakeLastFm.history = [_scrobble(0)]

    class _Rejects(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            raise pylast.WSError(None, "9", "Invalid session key - Please re-authenticate")

    monkeypatch.setattr(lastfm_module, "LastFmService", _Rejects)
    lastfm_history._run("vale", "sync")

    assert settings.lastfm_session_key is None
    assert lastfm_auth.status()["authorized"] is False
    assert "connect it again" in lastfm_auth.status()["error"]
    assert "connect it again" in lastfm_history.status()["error"]
    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM user_settings WHERE key = 'lastfm.session_key'")
        assert cur.fetchone() == (0,)


def test_a_walk_interrupted_by_a_restart_resumes_from_its_cursor(walk):
    _FakeLastFm.history = [_scrobble(m) for m in range(0, 70, 10)]

    class _Dies(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            if len(self.calls) == 1:
                raise RuntimeError("the process went away")
            return super().recent_tracks_page(user, before, after)

    import lastfm as lastfm_module
    lastfm_module.LastFmService = _Dies
    try:
        lastfm_history._run("vale", "connected")
    finally:
        lastfm_module.LastFmService = _FakeLastFm
    with walk.cursor() as cur:
        cur.execute("SELECT walk_top_at IS NOT NULL, walk_cursor_at FROM lastfm_import")
        in_progress, cursor = cur.fetchone()
        assert in_progress and cursor == T0 + timedelta(minutes=40, seconds=1)
    _FakeLastFm.calls = []

    lastfm_history._run("vale", "resume")

    assert _FakeLastFm.calls[0][0] == T0 + timedelta(minutes=40, seconds=1)
    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (7,)
        cur.execute("SELECT walk_top_at FROM lastfm_import")
        assert cur.fetchone() == (None,)


def test_remove_takes_every_imported_listen_and_the_waiting_room(walk):
    track = uuid.uuid4()
    with walk.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 't')", (str(track),))
        cur.execute("""INSERT INTO listening_history (track_id, started_at, completed, source)
                       VALUES (%s, %s, TRUE, 'lastfm'), (%s, %s, TRUE, 'sautium')""",
                    (str(track), T0 - timedelta(days=1), str(track), T0 + timedelta(hours=1)))
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10)]
    lastfm_history._run("vale", "connected")

    removed = lastfm_history.remove_imported()

    assert removed == {"listens": 1, "sessions": 0, "waiting": 2}
    with walk.cursor() as cur:
        cur.execute("SELECT source FROM listening_history")
        assert cur.fetchall() == [("sautium",)]
        cur.execute("SELECT (SELECT count(*) FROM lastfm_import), (SELECT count(*) FROM pending_scrobble_artists)")
        assert cur.fetchone() == (0, 0)


def test_a_nameless_scrobble_does_not_end_the_walk(walk):
    # A full page whose one scrobble has no title reads as full: the walk
    # goes on to the older pages instead of taking it for the last one.
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10, 20, 30, 40)]
    _FakeLastFm.history[3]["title"] = ""

    lastfm_history._run("vale", "connected")

    with walk.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (4,)
        cur.execute("SELECT walk_fetched FROM lastfm_import")
        assert cur.fetchone() == (4,)



def test_a_page_in_flight_while_remove_runs_is_never_written(walk, monkeypatch):
    # Remove lands while a page is being fetched: the page comes back after
    # the removal and must not bring back what was just removed.
    _FakeLastFm.history = [_scrobble(m) for m in (0, 10)]

    class _RemovedMidFetch(_FakeLastFm):
        def recent_tracks_page(self, user, before, after):
            lastfm_history.remove_imported()
            return super().recent_tracks_page(user, before, after)

    monkeypatch.setattr(lastfm, "LastFmService", _RemovedMidFetch)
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
