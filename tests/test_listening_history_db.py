"""Home's Listening history goes on as its row is scrolled (B-270), by the
last listening — a session a Play from it went on with first (B-503).

The shelf showed the 20 newest cards and nothing older was reachable. The
route now pages by a keyset cursor — the (ended_at, id) of the last card's
oldest member — because sessions keep arriving at the head, and a run of
consecutive replays of one queue is one card however long it is: no page
edge splits it, and the next page starts past it.

On a real PostgreSQL — the module's scratch database (conftest.scratch_dsn),
the pool pointed at it, the route through FastAPI so the cursor makes the
round trip a browser's URLSearchParams gives it. Skipped where there is no
cluster.
"""

import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

import psycopg2.pool  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from routers import home  # noqa: E402

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def shelf(scratch_dsn, monkeypatch):
    """An empty history on the scratch database, the home router behind a
    client, and `play(queue, minutes_ago)`: a session archived with that
    queue's slots (`queue` a letter — one queue is one content — or None
    for a session whose slots are gone)."""
    import db_pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn, options="-c timezone=UTC")
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("TRUNCATE tracks, albums, artists, listening_sessions CASCADE")
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Night Walks')", (album,))
    tracks: dict[str, list[str]] = {}

    def queue(name):
        if name not in tracks:
            tracks[name] = [str(uuid.uuid4()) for _ in range(2)]
            for n, t in enumerate(tracks[name], 1):
                cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, f"{name} {n}"))
        return tracks[name]

    def play(name, minutes_ago, ended=None):
        sid = str(uuid.uuid4())
        ended = ended or T0 - timedelta(minutes=minutes_ago)
        slots = queue(name) if name else []
        cur.execute("INSERT INTO listening_sessions (id, origin, title, track_count, started_at, ended_at) "
                    "VALUES (%s, 'album', %s, %s, %s, %s)",
                    (sid, name or "gone", len(slots), ended - timedelta(minutes=10), ended))
        for pos, t in enumerate(slots):
            cur.execute("INSERT INTO session_tracks (session_id, position, track_id, album_id) "
                        "VALUES (%s, %s, %s, %s)", (sid, pos, t, album))
        return sid

    app = FastAPI()
    app.include_router(home.router)
    client = TestClient(app)

    def page(limit, cursor=None):
        r = client.get("/api/home/listening-history", params={"limit": limit, **(cursor or {})})
        assert r.status_code == 200, r.text
        return r.json()

    def walk(limit):
        """Every page in turn, as the row asks for them: [(title, ×n)] each."""
        pages, cursor = [], None
        while True:
            data = page(limit, cursor)
            pages.append([(s["title"], s["repeat_count"]) for s in data["sessions"]])
            cursor = data["next_cursor"]
            if cursor is None:
                return pages

    yield type("Shelf", (), {"play": staticmethod(play), "page": staticmethod(page),
                             "walk": staticmethod(walk), "client": client, "cur": cur})
    conn.close()
    pool.closeall()


def test_a_run_at_a_page_edge_is_one_card_and_the_next_page_starts_past_it(shelf):
    """A queue replayed six times in a row is one card ×6 at any page size —
    the old shelf counted a run only as far as its window of five sessions a
    card saw — and the page after it starts with the next queue."""
    shelf.play("A", 1)
    for m in range(2, 8):
        shelf.play("B", m)
    shelf.play("C", 8)
    shelf.play("D", 9)

    assert shelf.walk(1) == [[("A", 1)], [("B", 6)], [("C", 1)], [("D", 1)]]
    assert shelf.walk(2) == [[("A", 1), ("B", 6)], [("C", 1), ("D", 1)]]

    shelf.cur.execute(
        "SELECT ended_at, id::text FROM listening_sessions WHERE title = 'B' ORDER BY ended_at LIMIT 1")
    ended, sid = shelf.cur.fetchone()
    assert shelf.page(2)["next_cursor"] == {"before": ended.isoformat(), "before_id": sid}


def test_paging_reads_the_history_the_one_page_reads(shelf):
    """Whatever the page size, the pages laid end to end are the history read
    in one page: runs collapsed only where consecutive (A B A is three
    cards), a session whose slots are gone neither a card nor a break in a
    run, wherever it falls."""
    for m, q in enumerate(["A", "B", None, "B", "A", None, "A", "C", "C", "C", None,
                           "D", "B", "B", None], start=1):
        shelf.play(q, m)

    whole = shelf.page(50)
    assert whole["next_cursor"] is None
    cards = [(s["title"], s["repeat_count"]) for s in whole["sessions"]]
    assert cards == [("A", 1), ("B", 2), ("A", 2), ("C", 3), ("D", 1), ("B", 2)]
    for limit in range(1, 7):
        pages = shelf.walk(limit)
        assert [c for p in pages for c in p] == cards, limit
        assert all(len(p) == limit for p in pages[:-1])


def test_a_session_arriving_at_the_head_between_two_pages_moves_nothing_past_the_cursor(shelf):
    """The row holds its first page while a queue is replaced: the new card
    lands at the head — a replay of the head's queue joins its run there —
    and the next page the row asks for is the page it would have been."""
    for m, q in enumerate(["A", "B", "C", "D", "E"], start=1):
        shelf.play(q, m)
    first = shelf.page(2)
    assert [s["title"] for s in first["sessions"]] == ["A", "B"]
    second_before = shelf.page(2, first["next_cursor"])

    shelf.play("A", 0, ended=T0 + timedelta(minutes=1))
    shelf.play("F", 0, ended=T0 + timedelta(minutes=2))

    assert shelf.page(2, first["next_cursor"]) == second_before
    assert [(s["title"], s["repeat_count"]) for s in second_before["sessions"]] == [("C", 1), ("D", 1)]
    assert [(s["title"], s["repeat_count"]) for s in shelf.page(3)["sessions"]] == [
        ("F", 1), ("A", 2), ("B", 1)]


def test_the_end_is_said_by_no_cursor(shelf):
    """A history of exactly a page says so on that page — the row asks for
    no empty page after it — and the history's oldest card ends the row."""
    assert shelf.page(5) == {"sessions": [], "next_cursor": None}
    for m, q in enumerate(["A", "B", "B", "C", None], start=1):
        shelf.play(q, m)
    assert shelf.page(3)["next_cursor"] is None
    first = shelf.page(2)
    last = shelf.page(2, first["next_cursor"])
    assert [(s["title"], s["repeat_count"]) for s in last["sessions"]] == [("C", 1)]
    assert last["next_cursor"] is None


def test_sessions_one_instant_apart_or_at_one_instant_page_once_each(shelf):
    """The cursor keeps the microsecond, and two sessions archived at one
    instant are told apart by their ids: each is on exactly one page."""
    at = T0 - timedelta(minutes=5)
    shelf.play("A", 0, ended=at + timedelta(microseconds=2))
    shelf.play("B", 0, ended=at + timedelta(microseconds=1))
    shelf.play("C", 0, ended=at)
    shelf.play("D", 0, ended=at)
    shelf.play("E", 0, ended=at - timedelta(microseconds=1))

    whole = [s["title"] for s in shelf.page(50)["sessions"]]
    assert sorted(whole) == ["A", "B", "C", "D", "E"]
    assert [q for p in shelf.walk(1) for q, _ in p] == whole


def test_a_cursor_is_both_halves_or_none(shelf):
    shelf.play("A", 1)
    r = shelf.client.get("/api/home/listening-history", params={"before": T0.isoformat()})
    assert r.status_code == 400
    r = shelf.client.get("/api/home/listening-history", params={"before_id": str(uuid.uuid4())})
    assert r.status_code == 400
    r = shelf.client.get("/api/home/listening-history", params={"before": "yesterday",
                                                                "before_id": str(uuid.uuid4())})
    assert r.status_code == 422


def _go_on(shelf, sid):
    """A Play from Listening history went on with the session (B-503): it is
    the live queue again — its slots those it had, its first span kept."""
    shelf.cur.execute("UPDATE listening_sessions SET ended_at = NULL, live_spans = "
                      "tstzmultirange(tstzrange(started_at, ended_at, '[]'), tstzrange(%s, NULL)) "
                      "WHERE id = %s", (T0, sid))


def test_a_session_gone_on_with_is_the_first_card_while_it_plays_and_says_it_went_on(shelf):
    """By the last listening: the session a Play from Listening history went
    on with is first while it plays — a run with the ones after it if they
    are its queue — and a list started now, with no slots yet, is no card."""
    shelf.play("A", 1)
    c = shelf.play("C", 2)
    shelf.play("B", 3)
    shelf.play("B", 4)
    fresh = str(uuid.uuid4())
    shelf.cur.execute("INSERT INTO listening_sessions (id, origin) VALUES (%s, 'album')", (fresh,))
    assert shelf.walk(5) == [[("A", 1), ("C", 1), ("B", 2)]]
    shelf.cur.execute("DELETE FROM listening_sessions WHERE id = %s", (fresh,))
    _go_on(shelf, c)
    assert shelf.walk(1) == [[("C", 1)], [("A", 1)], [("B", 2)]]
    assert shelf.walk(5) == [[("C", 1), ("A", 1), ("B", 2)]]
    first = shelf.page(5)["sessions"]
    assert [s["continued"] for s in first] == [True, False, False]
    assert datetime.fromisoformat(first[0]["started_at"]) == T0 - timedelta(minutes=12)   # its first start


def test_a_session_gone_on_with_joins_the_run_of_its_queue_at_the_head(shelf):
    shelf.play("A", 1)
    shelf.play("A", 2)
    a = shelf.play("A", 3)
    shelf.play("B", 4)
    _go_on(shelf, a)
    assert shelf.walk(1) == [[("A", 3)], [("B", 1)]]
    assert shelf.page(1)["sessions"][0]["id"] == a


def test_the_spans_delta_is_a_no_op_on_the_schema_and_run_again(shelf):
    sql = (Path(__file__).resolve().parent.parent / "desktop/migrations/124_session_spans.sql").read_text(
        encoding="utf-8")
    a = shelf.play("A", 1)
    shelf.cur.execute(sql)
    shelf.cur.execute(sql)
    shelf.cur.execute("SELECT live_spans FROM listening_sessions WHERE id = %s", (a,))
    assert shelf.cur.fetchone() == (None,)                 # a session never gone on with: one span
