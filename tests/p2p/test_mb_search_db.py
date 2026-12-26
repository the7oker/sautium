"""The search a dump node answers for the nodes without the MusicBrainz
database (mb_slice_queries.search_artists, both peer surfaces' /api/mb/search):
a name typed in part brings the likeliest artists that begin so, not any
hundred of them (B-626); namesakes leave room for them; one character of Han,
kana or Hangul is a question (B-611); and no question reads more than its
share of the catalogue. On a real PostgreSQL built from the migrations."""

import asyncio
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from desktop.p2p import lb_slice_queries, mb_slice_queries as q  # noqa: E402
from desktop.p2p.sync_server import SyncServer  # noqa: E402

GROUP, OTHER = 2, 3


@pytest.fixture
def dump(scratch_dsn):
    """`dump.artist(name, …)` puts an artist into the catalogue: his groups,
    the listeners the statistics give him, his other names, the credits he
    shares."""
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("""TRUNCATE mb_artist, mb_artist_alias, mb_artist_credit_name, mb_release_group, lb_artist""")
    cur.execute("DELETE FROM user_settings WHERE key = %s", (lb_slice_queries.DB_VERSION_KEY,))
    ids = iter(range(1, 10**6))

    def artist(name, groups=0, listeners=None, aliases=(), type=GROUP, comment=None, guest_on=0):
        i, gid = next(ids), str(uuid.uuid4())
        cur.execute("INSERT INTO mb_artist (id, gid, name, sort_name, type, comment) VALUES (%s, %s, %s, %s, %s, %s)",
                    (i, gid, name, name, type, comment))
        cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name) VALUES (%s, 0, %s, %s)",
                    (i, i, name))
        for _ in range(guest_on):
            cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name) "
                        "VALUES (%s, 1, %s, %s)", (next(ids), i, name))
        cur.execute("""INSERT INTO mb_release_group (id, gid, name, artist_credit)
                       SELECT %s * 1000 + n, gen_random_uuid(), 'r', %s FROM generate_series(1, %s) n""",
                    (i, i, groups))
        for alias in aliases:
            cur.execute("INSERT INTO mb_artist_alias (id, artist, name, sort_name) VALUES (%s, %s, %s, %s)",
                        (next(ids), i, alias, alias))
        if listeners is not None:
            cur.execute("""INSERT INTO lb_artist (artist_mbid, listen_count, user_count, dump_version)
                           VALUES (%s, %s, %s, 'v')""", (gid, listeners * 10, listeners))
        return i, gid

    def statistics():
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"20261201-000000\"')",
                    (lb_slice_queries.DB_VERSION_KEY,))

    yield SimpleNamespace(dsn=scratch_dsn, conn=conn, cur=cur, artist=artist, statistics=statistics,
                          names=lambda asked, **kw: [a["name"] for a in q.search_artists(conn, asked, **kw)])
    conn.close()


def _strangers(dump, begins, n=400):
    for i in range(n):
        dump.artist(f"{begins}{i:03}")


def test_a_name_typed_in_part_finds_the_artist_meant_among_hundreds(dump):
    dump.statistics()
    _strangers(dump, "Radio Alpha ")
    dump.artist("Radiohead Tribute", groups=9, listeners=4)
    dump.artist("Radiohead", groups=3, listeners=29_669, comment="the band")
    dump.artist("On a Friday", groups=1, listeners=900, aliases=["Radio On"])
    found = q.search_artists(dump.conn, "radi")
    assert [a["name"] for a in found[:3]] == ["Radiohead", "On a Friday", "Radiohead Tribute"]
    assert len(found) == 10
    assert found[0].keys() == {"gid", "name", "comment", "rg_count"}
    assert (found[0]["comment"], found[0]["rg_count"]) == ("the band", 3)


def test_without_the_listening_statistics_the_artist_with_more_records_is_the_likelier(dump):
    """And what the node got as slices orders nothing: those rows are of its
    owner's own artists."""
    _strangers(dump, "Radio Alpha ")
    dump.artist("Radiohead", groups=40, guest_on=1)
    dump.artist("Radio Owner", groups=2, guest_on=5, listeners=5_000)
    assert dump.names("radi")[:2] == ["Radiohead", "Radio Owner"]


def test_an_artist_nobody_is_known_to_hear_goes_by_his_records(dump):
    dump.statistics()
    dump.artist("Radio None")
    dump.artist("Radio Some", groups=5)
    dump.artist("Radio Heard", listeners=1)
    assert dump.names("radio") == ["Radio Heard", "Radio Some", "Radio None"]


def test_namesakes_come_first_and_leave_half_of_the_answer(dump):
    dump.statistics()
    for i in range(120):
        dump.artist("Indigo", listeners=i)
    assert len(dump.names("indigo")) == 10                         # nobody else waits
    dump.artist("Indigo Girls", groups=7, listeners=9_000)
    assert dump.names("indigo") == ["Indigo"] * 9 + ["Indigo Girls"]
    for i in range(6):
        dump.artist(f"Indigo {i}", listeners=i)
    assert dump.names("indigo") == ["Indigo"] * 5 + ["Indigo Girls", "Indigo 5", "Indigo 4", "Indigo 3", "Indigo 2"]
    gids = [a["gid"] for a in q.search_artists(dump.conn, "INDIGO")[:5]]
    dump.cur.execute("SELECT user_count FROM lb_artist JOIN unnest(%s::uuid[]) WITH ORDINALITY g(gid, n) "
                     "ON gid = artist_mbid ORDER BY n", (gids,))
    assert [r[0] for r in dump.cur.fetchall()] == [119, 118, 117, 116, 115]


@pytest.mark.parametrize("asked, name", [("椎", "椎名林檎"), ("あ", "あいみょん"), ("ア", "アイナ"), ("방", "방탄소년단")])
def test_one_character_that_is_a_word_is_a_question(dump, asked, name):
    dump.artist(name)
    dump.artist("Aimyon")
    assert q.searchable(f" {asked} ") and dump.names(f" {asked} ") == [name]


@pytest.mark.parametrize("asked", ["", " ", "a", "ы", "ㅂ", "1", "+", "x" * 256])
def test_less_than_a_word_is_none(dump, asked):
    dump.artist(asked or "a")
    assert not q.searchable(asked) and dump.names(asked) == []


def test_a_typed_sign_is_itself(dump):
    """A pattern's sign would match any name, by reading them all."""
    dump.artist("100% Pure", groups=1)
    dump.artist("100 Gecs", groups=5)
    assert dump.names("100%") == ["100% Pure"]
    assert dump.names("%%") == dump.names("1_0") == []


def test_musicbrainzs_placeholders_are_nobody_and_a_band_in_brackets_is_somebody(dump):
    dump.statistics()
    dump.artist("Various Artists", groups=900, listeners=2_000, type=OTHER)
    dump.artist("Various Artists", groups=1, comment="a band from Bristol")
    dump.artist("[unknown]", groups=900, listeners=11_000, type=OTHER)
    dump.artist("[Alexandros]", groups=2, listeners=700)
    assert [(a["name"], a["comment"]) for a in q.search_artists(dump.conn, "various")] == [
        ("Various Artists", "a band from Bristol")]
    assert dump.names("[u") == [] and dump.names("[a") == ["[Alexandros]"]


def test_a_question_reads_its_share_and_no_more(dump, monkeypatch):
    """The names nearest to what was typed: "the" begins a hundred thousand."""
    dump.statistics()
    monkeypatch.setattr(q, "SEARCH_READ", 3)
    for i, name in enumerate(("The A", "The B", "The C", "The Zed")):
        dump.artist(name, listeners=i, aliases=[f"Them {name}"])
    assert dump.names("the") == ["The C", "The B", "The A"]
    assert dump.names("the z") == ["The Zed"]


def test_the_records_of_an_artist_twice_in_one_credit_are_counted_once(dump):
    i, _gid = dump.artist("Radiohead", groups=3)
    dump.cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name) "
                     "VALUES (%s, 1, %s, 'x')", (i, i))
    assert q.search_artists(dump.conn, "radiohead")[0]["rg_count"] == 3


def test_both_peer_surfaces_answer_one_character_and_refuse_a_letter(dump, monkeypatch):
    from fastapi import HTTPException
    from routers import sync
    dump.artist("椎名林檎", groups=2)
    dump.cur.execute("SELECT gid::text FROM mb_artist")
    answer = {"artists": [{"gid": dump.cur.fetchone()[0], "name": "椎名林檎", "comment": None, "rg_count": 2}]}

    server = SyncServer(dump.dsn, node_id="ab" * 32)
    server._serving_enabled = lambda: True
    server.mb_dump_version = lambda: "20261201-000000"
    server._json_response = lambda request, body, status=200: (status, body)

    async def query(fn, *args):
        return fn(dump.conn, *args)
    server._run_query = query

    @contextmanager
    def get_conn():
        yield dump.conn

    async def lane(fn):
        return fn()
    monkeypatch.setattr(sync, "_require_sharing", lambda: None)
    monkeypatch.setattr(sync, "mb_dump_version", lambda: "20261201-000000")
    monkeypatch.setattr(sync, "get_conn", get_conn)
    monkeypatch.setattr(sync, "in_peer_lane", lane)

    def launcher(asked):
        return asyncio.run(server.handle_mb_search(SimpleNamespace(query={"q": asked})))

    def docker(asked):
        try:
            return 200, asyncio.run(sync.mb_search(asked))
        except HTTPException as e:
            return e.status_code, None

    assert launcher("椎") == docker("椎") == (200, answer)
    assert launcher("s")[0] == docker("s")[0] == 400
