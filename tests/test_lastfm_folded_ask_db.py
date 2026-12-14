"""LASTFM-MBID-1 (B-407, 2026-12-11): Last.fm is asked an artist's name with
its typographic marks folded (lastfm.asked_name) — the canon keeps
MusicBrainz's spelling, Last.fm's canonical pages are the ASCII one — and,
where the name's page is found but empty, once more by the artist's one MBID
when MusicBrainz names him otherwise than we do (the answer taken only when
it is his MBID's page and has a bio). Every artist asked under a typographic
spelling before is marked `reask` once (db_migrate.lastfm_folded_ask_v1):
each of his calls is due again, no text is taken, and Last.fm's word spends
the mark.

Last.fm's road is a fake Worker at the node's one door to it
(tests/lastfm_fakes.py); the database is real (conftest.scratch_dsn, and a
database of its own for a node upgraded from 109)."""

import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import background_enrichment  # noqa: E402
import database  # noqa: E402
import lastfm  # noqa: E402
from tests import conftest  # noqa: E402
from tests.lastfm_fakes import FakeWorker, artist_info  # noqa: E402

pytestmark = pytest.mark.lastfm_asks

EMPTY = {"summary": '<a href="https://www.last.fm/music/x">Read more on Last.fm</a>', "content": ""}


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import psycopg2.pool
    import db_pool
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lastfm, "_asked", set())
    monkeypatch.setattr(lastfm, "_asking", set())
    import api_cooldown
    monkeypatch.setattr(api_cooldown, "_cache", {})
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, tracks, albums, tags, external_metadata, lastfm_calls, "
                  "lastfm_shares, mb_artist, external_api_cooldown CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def worker(monkeypatch):
    fake = FakeWorker().install(monkeypatch)
    fake.top_tags = []
    return fake


@pytest.fixture
def woken(monkeypatch):
    from routers import artists as artists_router
    done = threading.Semaphore(0)
    monkeypatch.setattr(artists_router, "wake_artist_clients", lambda ids: done.release())
    return lambda: done.acquire(timeout=30)


def _artist(cur, name: str, *mbids, mb_name=None, artist=None) -> str:
    artist = artist or str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    for mbid in mbids:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence, name) "
                    "VALUES (%s, %s, 'overlap_verified', %s)", (mbid, artist, mb_name or name))
    return artist


def _bio(cur, artist: str):
    cur.execute("SELECT summary, content, url, listeners FROM artist_bios "
                "WHERE artist_id = %s AND source = 'lastfm'", (artist,))
    return cur.fetchone()


def _rows(cur, artist: str) -> dict:
    cur.execute("SELECT metadata_type::text, fetch_status::text FROM external_metadata "
                "WHERE entity_type = 'artist' AND entity_id = %s AND source = 'lastfm'", (artist,))
    return dict(cur.fetchall())


def _reask(cur, artist: str) -> None:
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data) "
                "VALUES ('artist', %s, 'lastfm', 'reask', '{}')", (artist,))


def _lacks(cur, artist: str) -> dict:
    from sql_queries import ARTIST_LASTFM_LACKS
    cur.execute(f"SELECT {ARTIST_LASTFM_LACKS} FROM artists a WHERE a.id = %s", (artist,))
    info, tags, similar = cur.fetchone()
    return {"info": info, "tags": tags, "similar": similar}


def _enrich(artist: str, name: str, parts=lastfm.ARTIST_PARTS) -> dict:
    with database.get_db_context() as db:
        return lastfm.LastFmService(lastfm.BACKGROUND).enrich_artist(db, artist, name, parts)


# -- the folded ask ------------------------------------------------------------

def test_every_call_asks_the_folded_name_and_the_stored_name_stays(cur, worker):
    artist = _artist(cur, "Jane’s Addiction")
    worker.artists["Jane's Addiction"] = artist_info("Jane's Addiction", listeners=1_437_478)
    worker.similar = [{"name": "Porno for Pyros", "mbid": "", "match": 0.8, "url": ""}]

    assert _enrich(artist, "Jane’s Addiction")["status"] == "success"

    assert sorted(worker.log) == [("artist.getInfo", "Jane's Addiction"),
                                  ("artist.getSimilar", "Jane's Addiction"),
                                  ("artist.getTopTags", "Jane's Addiction")]
    assert _bio(cur, artist)[3] == 1_437_478
    cur.execute("SELECT id::text, name FROM artists WHERE id = %s", (artist,))
    assert cur.fetchone() == (artist, "Jane’s Addiction")

    with database.get_db_context() as db:
        lastfm.LastFmService(lastfm.BACKGROUND).fetch_and_store_similar(db, artist, "Jane’s Addiction")
    assert worker.log[-1] == ("artist.getSimilar", "Jane's Addiction")


def test_a_similar_named_in_ascii_lands_on_the_typographic_artists_row(cur, worker):
    """Item 4: Last.fm names similar artists by its canonical, ASCII pages;
    the identity rule (normalize v2) already reads "Jane's Addiction" and
    "Jane’s Addiction" as one, so the edge goes to the row the library holds
    and no namesake row is minted."""
    from uuid_utils import artist_uuid
    seed, janes, aha = (_artist(cur, n, artist=str(artist_uuid(n)))
                        for n in ("Porno for Pyros", "Jane’s Addiction", "a‐ha"))
    worker.artists["Porno for Pyros"] = artist_info("Porno for Pyros")
    worker.similar = [{"name": "Jane's Addiction", "mbid": "", "match": 0.9, "url": ""},
                      {"name": "a-ha", "mbid": "", "match": 0.2, "url": ""}]

    _enrich(seed, "Porno for Pyros", ("similar",))

    cur.execute("SELECT similar_artist_id::text FROM similar_artists WHERE artist_id = %s "
                "ORDER BY match_score DESC", (seed,))
    assert [r[0] for r in cur.fetchall()] == [janes, aha]
    cur.execute("SELECT count(*) FROM artists")
    assert cur.fetchone() == (3,)


# -- the MBID's second ask -------------------------------------------------------

OURS = "243c6f61-d83b-4459-bebd-5899df0da111"
OTHER = "5fd2652e-df72-468f-a5a4-bbdb7139b13c"


def _variant_and_canonical(worker, mbid=OURS, bio=True):
    worker.artists["Lil' Jon & The East Side Boyz"] = artist_info(
        "Lil' Jon & The East Side Boyz", mbid=OURS, listeners=9_212, **EMPTY)
    worker.mbids[OURS] = artist_info(
        "Lil Jon & The East Side Boyz", mbid=mbid, listeners=1_025_262,
        **({} if bio else EMPTY))


def test_an_empty_page_takes_the_mbids_page_where_mb_names_him_otherwise(cur, worker):
    artist = _artist(cur, "Lil' Jon & The East Side Boyz", OURS, mb_name="Lil Jon & The East Side Boyz")
    _variant_and_canonical(worker)

    result = _enrich(artist, "Lil' Jon & The East Side Boyz", ("info",))

    assert result["status"] == "success" and result["by_mbid"] is True
    assert worker.log == [("artist.getInfo", "Lil' Jon & The East Side Boyz"), ("artist.getInfo", OURS)]
    summary, content, url, listeners = _bio(cur, artist)
    assert content.startswith("Lil Jon & The East Side Boyz is a band") and listeners == 1_025_262
    cur.execute("SELECT lastfm_mbid::text FROM artists WHERE id = %s", (artist,))
    assert cur.fetchone() == (OURS,)
    assert "bio" not in _rows(cur, artist)


@pytest.mark.parametrize("why", ["another artist's page", "a page with no bio", "not found"])
def test_the_mbids_answer_is_taken_only_as_his_page_with_a_bio(cur, worker, why):
    artist = _artist(cur, "Lil' Jon & The East Side Boyz", OURS, mb_name="Lil Jon & The East Side Boyz")
    _variant_and_canonical(worker, mbid=OTHER if why == "another artist's page" else OURS,
                           bio=why != "a page with no bio")
    if why == "not found":
        del worker.mbids[OURS]

    result = _enrich(artist, "Lil' Jon & The East Side Boyz", ("info",))

    assert result["status"] == "success" and result["by_mbid"] is True
    summary, content, url, listeners = _bio(cur, artist)
    assert (summary, content, listeners) == (None, None, 9_212)
    assert _rows(cur, artist)["bio"] == "success"           # found, no bio: its window


@pytest.mark.parametrize("case", ["a bio by name", "MB's name in another case or typography",
                                  "two MBIDs", "no MBID", "not found by name", "the AI canon's MBID"])
def test_no_second_ask_outside_its_narrow_case(cur, worker, case):
    """Nor by an MBID the AI canon gave (B-433): the bio's is_vocalist
    travels, and a fact read through a judgment is the judgment."""
    name = "Jane’s Addiction"
    mb_name = {"MB's name in another case or typography": "JANE'S ADDICTION"}.get(case, "Jane's Addiction Live")
    mbids = {"two MBIDs": (OURS, OTHER), "no MBID": ()}.get(case, (OURS,))
    artist = _artist(cur, name, *mbids, mb_name=mb_name)
    if case == "the AI canon's MBID":
        cur.execute("UPDATE artist_mbids SET confidence = 'ai' WHERE artist_id = %s", (artist,))
    if case != "not found by name":
        worker.artists["Jane's Addiction"] = artist_info(
            "Jane's Addiction", **({} if case == "a bio by name" else EMPTY))
    worker.mbids[OURS] = artist_info("Jane's Addiction", mbid=OURS)

    result = _enrich(artist, name, ("info",))

    assert result.get("by_mbid", False) is False
    assert worker.log == [("artist.getInfo", "Jane's Addiction")]


def test_the_background_step_counts_the_second_asks(cur, worker):
    artist = _artist(cur, "Lil' Jon & The East Side Boyz", OURS, mb_name="Lil Jon & The East Side Boyz")
    track, album = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Get Low')", (track,))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Kings of Crunk')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/music/lj') "
                "RETURNING id", (album,))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, duration_seconds) "
                "VALUES (%s, %s, '/music/lj/01.flac', 300)", (track, cur.fetchone()[0]))
    _variant_and_canonical(worker)

    out = background_enrichment._step_missing_artists(30)

    assert out["success"] == 1 and out["by_mbid"] == 1


# -- the reask mark ---------------------------------------------------------------

def test_the_mark_makes_every_call_due_whatever_he_holds(cur):
    artist = _artist(cur, "Aphrodite’s Child")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'A band.', 'A Greek band.', 1535)", (artist,))
    cur.execute("INSERT INTO tags (id, name) VALUES (%s, 'prog') RETURNING id", (str(uuid.uuid4()),))
    cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) VALUES (%s, %s, 50, 'lastfm')",
                (artist, cur.fetchone()[0]))
    cur.execute("UPDATE artists SET last_similar_sync = now() WHERE id = %s", (artist,))
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data, "
                "fetch_status) VALUES ('artist', %s, 'lastfm', 'bio', '{}', 'not_found')", (artist,))
    assert _lacks(cur, artist) == {"info": False, "tags": False, "similar": False}

    _reask(cur, artist)

    assert _lacks(cur, artist) == {"info": True, "tags": True, "similar": True}


@pytest.mark.parametrize("answer", ["a bio", "found, no bio", "not found", "a Last.fm error code"])
def test_last_fms_word_spends_the_mark_and_takes_no_text(cur, worker, answer):
    artist = _artist(cur, "Aphrodite’s Child")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'A band.', 'A Greek band.', 1535)", (artist,))
    _reask(cur, artist)
    if answer == "a bio":
        worker.artists["Aphrodite's Child"] = artist_info("Aphrodite's Child", listeners=420_000)
    elif answer == "found, no bio":
        worker.artists["Aphrodite's Child"] = artist_info("Aphrodite's Child", listeners=420_000, **EMPTY)
    elif answer == "a Last.fm error code":
        worker.next.append((200, {"ok": False, "lastfm": {"error": 8, "message": "Operation failed"},
                                  "charged": True}))

    result = _enrich(artist, "Aphrodite’s Child")

    assert "reask" not in _rows(cur, artist)
    summary, content, url, listeners = _bio(cur, artist)
    if answer == "a bio":
        assert result["status"] == "success"
        assert (summary, listeners) == ("Aphrodite's Child is a band.", 420_000)
    else:
        assert (summary, content) == ("A band.", "A Greek band.")
    assert _lacks(cur, artist)["info"] is False


@pytest.mark.parametrize("road", ["unreachable", "the share spent"])
def test_the_roads_failure_keeps_the_mark(cur, worker, road):
    artist = _artist(cur, "Aphrodite’s Child")
    _reask(cur, artist)
    if road == "unreachable":
        worker.down = True
    else:
        worker.shares["lookup"] = {"spent": 5, "share": 5}

    result = _enrich(artist, "Aphrodite’s Child")

    assert result["status"] == "unavailable"
    assert result["budget_spent"] is (road == "the share spent")
    assert _rows(cur, artist) == {"reask": "success"}
    assert _lacks(cur, artist)["info"] is True


def test_playback_spends_the_mark_with_the_bio_and_leaves_the_tags_and_similars_owed(cur, worker, woken):
    artist = _artist(cur, "Jane’s Addiction")
    cur.execute("INSERT INTO tags (id, name) VALUES (%s, 'variant') RETURNING id", (str(uuid.uuid4()),))
    cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) VALUES (%s, %s, 50, 'lastfm')",
                (artist, cur.fetchone()[0]))
    _reask(cur, artist)                      # the step nulled his similars' stamp
    worker.artists["Jane's Addiction"] = artist_info("Jane's Addiction")

    assert lastfm.ask_shown(artist, "Jane’s Addiction") == "pending"
    assert woken()

    assert worker.log == [("artist.getInfo", "Jane's Addiction")]
    assert _rows(cur, artist) == {"info": "success"}
    assert _lacks(cur, artist) == {"info": False, "tags": True, "similar": True}


# -- the data step -----------------------------------------------------------------

def _scene(cur) -> dict:
    """Artists as a node holds them before the step."""
    s = {}
    s["empty page"] = _artist(cur, "a‐ha")
    cur.execute("INSERT INTO artist_bios (artist_id, source, url, listeners) "
                "VALUES (%s, 'lastfm', 'https://www.last.fm/music/a%%E2%%80%%90ha', 9309)", (s["empty page"],))
    cur.execute("UPDATE artists SET last_similar_sync = now() WHERE id = %s", (s["empty page"],))
    s["variant bio"] = _artist(cur, "Aphrodite’s Child")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'A band.', 'A Greek band.', 1535)", (s["variant bio"],))
    s["not found"] = _artist(cur, "Chillax’n")
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data, "
                "fetch_status) VALUES ('artist', %s, 'lastfm', 'bio', '{}', 'not_found')", (s["not found"],))
    s["tags only"] = _artist(cur, "Bomfunk MC’s")
    cur.execute("INSERT INTO tags (id, name) VALUES (%s, 'electro') RETURNING id", (str(uuid.uuid4()),))
    cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) VALUES (%s, %s, 50, 'lastfm')",
                (s["tags only"], cur.fetchone()[0]))
    s["never asked"] = _artist(cur, "Robert John “Mutt” Lange")
    s["plain name"] = _artist(cur, "Sade")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, listeners) "
                "VALUES (%s, 'lastfm', 'A band.', 5)", (s["plain name"],))
    cur.execute("UPDATE artists SET last_similar_sync = now() WHERE id = %s", (s["plain name"],))
    return s


def _marked(cur) -> set:
    cur.execute("SELECT entity_id FROM external_metadata WHERE metadata_type = 'reask'")
    return {r[0] for r in cur.fetchall()}


def test_the_step_marks_the_typographic_names_last_fm_answered_and_takes_nothing(cur, scratch_dsn):
    """A fresh database (001 holds 'reask'; 110 a no-op on it) runs the step."""
    import db_migrate
    s = _scene(cur)
    cur.execute("SELECT count(*), count(summary) FROM artist_bios")
    bios = cur.fetchone()

    conn = psycopg2.connect(scratch_dsn)
    try:
        assert db_migrate._mark_folded_asks(conn) == {"marked": 4, "similar_unstamped": 1}
        assert db_migrate._mark_folded_asks(conn) == {"marked": 0, "similar_unstamped": 0}
    finally:
        conn.close()

    assert _marked(cur) == {s["empty page"], s["variant bio"], s["not found"], s["tags only"]}
    cur.execute("SELECT count(*), count(summary) FROM artist_bios")
    assert cur.fetchone() == bios
    cur.execute("SELECT name FROM artists WHERE last_similar_sync IS NOT NULL")
    assert cur.fetchall() == [("Sade",)]
    for key in ("empty page", "variant bio", "not found", "tags only"):
        assert _lacks(cur, s[key]) == {"info": True, "tags": True, "similar": True}, key
    assert _lacks(cur, s["plain name"]) == {"info": False, "tags": False, "similar": False}


def test_the_marks_are_the_folds_own():
    """The step reads its marks from the fold itself (FOLDED_MARKS), so the
    names it marks are exactly the names the fold changes; none of the marks
    is special inside a regular expression's bracket."""
    import re
    pattern = re.compile(f"[{lastfm.FOLDED_MARKS}]")
    for name in ("Jane’s Addiction", "a‐ha", "Us…", "“Mutt”", "Sade", "Lil' Jon", "AC/DC"):
        assert bool(pattern.search(name)) is (lastfm.asked_name(name) != name), name


def test_a_mark_never_counts_as_a_fetch_in_a_support_bundle(cur, scratch_dsn):
    """No 'reask' row leaves the node: sync, carry, the share export, the
    seed and holdings read no external_metadata; the support bundle counts
    its rows by fetch status, and a mark is no fetch."""
    from desktop import diag_bundle
    artist = _artist(cur, "a‐ha")
    _reask(cur, artist)
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data) "
                "VALUES ('artist', %s, 'lastfm', 'bio', '{}')", (artist,))
    conn = psycopg2.connect(scratch_dsn)
    try:
        facts = diag_bundle.jobs_facts(conn, SimpleNamespace(backend=None))
    finally:
        conn.close()
    assert facts["external_metadata"]["by_status"] == {"success": 1}


def test_a_node_upgraded_from_109_takes_110_and_then_runs_the_step():
    """A database as the files through 109 left it — metadata_kind without
    'reask' — gets the value from 110, which commits before the step uses
    it (a value ADD VALUE makes cannot be used in its own transaction)."""
    import db_migrate
    from desktop import db_init

    name = "sautium_test_lastfm_folded_ask_upgrade"
    if not conftest._recreate(name, create=True):
        pytest.skip("no PostgreSQL for a scratch database")
    try:
        node = psycopg2.connect(dbname=name, **conftest.PG)
        db_init.ensure_migrations_table(node)
        with node.cursor() as c:
            deltas = sorted((Path(db_init.__file__).parent / "migrations").glob("*.sql"))
            for path in deltas:
                if path.name >= "110":
                    continue
                sql = path.read_text(encoding="utf-8")
                if path.name == "001_initial.sql":
                    sql = sql.replace("'lyrics', 'description', 'reask');", "'lyrics', 'description');")
                c.execute(sql)
                c.execute(f"INSERT INTO {db_init.MIGRATIONS_TABLE} (filename) VALUES (%s)", (path.name,))
            node.commit()
            c.execute("SELECT enum_range(NULL::metadata_kind)::text")
            assert c.fetchone() == ("{bio,info,stats,lyrics,description}",)
            artist = str(uuid.uuid4())
            c.execute("INSERT INTO artists (id, name) VALUES (%s, 'Jane’s Addiction')", (artist,))
            c.execute("INSERT INTO artist_bios (artist_id, source, url, listeners) "
                      "VALUES (%s, 'lastfm', 'https://www.last.fm/music/x', 11050)", (artist,))
            node.commit()

        assert db_init.apply_migrations(node) == sum(path.name >= "110" for path in deltas)
        assert db_migrate._mark_folded_asks(node) == {"marked": 1, "similar_unstamped": 0}

        with node.cursor() as c:
            c.execute("SELECT entity_id FROM external_metadata WHERE metadata_type = 'reask'")
            assert c.fetchall() == [(artist,)]
            c.execute(f"SELECT filename FROM {db_init.MIGRATIONS_TABLE} WHERE filename LIKE '110%%'")
            assert c.fetchall() == [("110_lastfm_reask.sql",)]
        node.close()
    finally:
        conftest._recreate(name, create=False)
