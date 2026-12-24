"""A thread read a page at a time (B-591): what GET /api/p2p/friends/{id}/messages
gives before a place and from one on, on a real PostgreSQL (skipped without a
cluster). A place is a row's `key`, never a count of rows: a message that
comes, goes or stands on the same instant loses, repeats and shifts nothing."""

import sys
import time
from urllib.parse import urlparse

import pytest

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

psycopg2 = pytest.importorskip("psycopg2")
from fastapi import FastAPI                                 # noqa: E402
from fastapi.testclient import TestClient                   # noqa: E402


@pytest.fixture(scope="module")
def cur(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    yield conn.cursor()
    conn.close()


@pytest.fixture
def thread(cur, scratch_dsn, monkeypatch):
    """`thread(rows)`: a friend's thread of (content, time), and the route's reader of it."""
    import db_pool
    from config import settings
    from routers import p2p
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    db_pool.close_pool()
    app = FastAPI()
    app.include_router(p2p.router)
    client = TestClient(app)

    def make(rows):
        cur.execute("TRUNCATE friends CASCADE")
        cur.execute("""INSERT INTO friends (username, public_key_hex, invite_code)
                       VALUES ('ada', %s, 'ada#AAAA-BBBB-CCCC') RETURNING id""", ("ab" * 32,))
        friend = cur.fetchone()[0]
        for content, at in rows:
            say(cur, friend, content, at)

        def read(**asked):
            answer = client.get(f"/api/p2p/friends/{friend}/messages", params=asked)
            assert answer.status_code == 200, answer.text
            return answer.json()
        read.friend = friend
        read.raw = lambda **asked: client.get(f"/api/p2p/friends/{friend}/messages", params=asked)
        return read
    yield make
    db_pool.close_pool()


def say(cur, friend, content, at):
    cur.execute("INSERT INTO p2p_messages (friend_id, direction, content, timestamp) VALUES (%s, 'in', %s, %s)",
                (friend, content, at))


def words(rows):
    return [row["content"] for row in rows]


def whole(read, limit):
    """The thread read up to its first message, a page at a time."""
    rows = read(limit=limit)
    pages = 1
    while got := read(limit=limit, before=rows[0]["key"]):
        rows = got + rows
        pages += 1
    return rows, pages


def test_the_pages_are_the_thread_whole_and_once(cur, thread):
    """Seven of a dozen messages on one instant, over a page's edge."""
    times = ["2026-12-01 10:00:00.5+00"] * 7 + [f"2026-12-01 11:00:0{i}+00" for i in range(5)]
    read = thread((f"m{i}", at) for i, at in enumerate(times))
    rows, pages = whole(read, 3)
    assert words(rows) == [f"m{i}" for i in range(12)] and pages == 4
    # from a place on: the row itself first, however many follow
    assert words(read(since=rows[2]["key"], limit=1)) == [f"m{i}" for i in range(2, 12)]
    assert words(read(since="")) == [f"m{i}" for i in range(12)]


def test_what_comes_and_goes_meanwhile_shifts_no_page(cur, thread):
    read = thread((f"m{i}", f"2026-12-01 10:00:{i:02d}+00") for i in range(10))
    page = read(limit=4)
    assert words(page) == ["m6", "m7", "m8", "m9"]
    say(cur, read.friend, "new", "2026-12-01 10:01:00+00")
    say(cur, read.friend, "late", "2026-12-01 10:00:03.5+00")         # written long ago, come now
    cur.execute("DELETE FROM p2p_messages WHERE content IN ('m6', 'm4')")      # the place asked by, among them
    assert words(read(limit=4, before=page[0]["key"])) == ["m2", "m3", "late", "m5"]
    assert words(read(since=page[0]["key"])) == ["m7", "m8", "m9", "new"]


def test_a_time_no_reader_can_take_is_still_a_place(cur, thread):
    """A row stored before peer_time's rule reads as 1970 or 9998 (wire.readable_sql):
    its place is the time it has."""
    times = ["-infinity", "0044-03-15 00:00:00+00 BC", "2026-12-01 10:00:00+00", "20000-01-01 00:00:00+00", "infinity"]
    read = thread((f"m{i}", at) for i, at in enumerate(times))
    rows, _ = whole(read, 1)
    assert words(rows) == [f"m{i}" for i in range(5)]
    assert [row["timestamp"][:4] for row in rows] == ["1970", "1970", "2026", "9998", "9998"]


def test_a_place_that_is_none_is_refused(thread):
    read = thread([("m", "2026-12-01 10:00:00+00")])
    for key in ("x", "yesterday-ish|1", "2026-12-01|x", "2026-12-01|99999999999999", "|1"):
        assert read.raw(before=key).status_code == 400, key
        assert read.raw(since=key).status_code == 400, key


def test_a_page_of_a_long_thread_reads_a_page(cur, thread):
    """Five thousand messages: the plan is the index's own order from the key on."""
    read = thread([])
    cur.execute("""INSERT INTO p2p_messages (friend_id, direction, content, timestamp)
                   SELECT %s, (ARRAY['in', 'out'])[1 + i %% 2]::message_direction, 'message ' || i || repeat(' word', i %% 40),
                          '2026-01-01 00:00:00+00'::timestamptz + i * interval '1 minute'
                     FROM generate_series(0, 4999) i""", (read.friend,))
    cur.execute("ANALYZE p2p_messages")
    middle = read(limit=1, before="2026-01-02 17:40:00+00|0")[0]
    statements = []
    from routers import p2p
    query = p2p._db_query
    p2p._db_query = lambda sql, params=None: statements.append((sql, params)) or query(sql, params)
    try:
        page = read(limit=51, before=middle["key"])
        took = time.perf_counter()
        rows = read(since="")
        took = time.perf_counter() - took
    finally:
        p2p._db_query = query
    assert len(page) == 51 and len(rows) == 5000
    print(f"the whole thread of 5,000: {took * 1000:.0f} ms, {len(read.raw(since='').content) // 1024} KB")
    sql, params = statements[0]
    cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
    plan = cur.fetchone()[0][0]["Plan"]
    while "Index Name" not in plan:
        assert plan["Node Type"] in ("Limit", "Result", "Subquery Scan"), plan      # no sort over the thread
        plan = plan["Plans"][0]
    assert plan["Index Name"] == "idx_p2p_messages_thread" and "timestamp" in plan["Index Cond"]
    assert plan["Actual Rows"] == 51 and not plan.get("Rows Removed by Filter")
