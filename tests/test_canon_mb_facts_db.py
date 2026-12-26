"""The canon decides when its MusicBrainz facts are here (NODE-FIXES-2): a
dump's arrival makes every owned artist decide again (B-215, MASTER-PI F26 —
on the Pi 208 artists a pass had stamped on a minute's slices waited after
its dump load until a hand-made wake); on a node fed by slices a pass stamps
no artist the rows here name no candidate for while its own slice is
unanswered, so it stays in the slice pool; the one-time step wakes those a
pass stamped before (`mb_facts_wake_v1`). And MusicBrainz's genre vocabulary
is an item of the one queue of MusicBrainz's pace (B-217): a dump load queues
it, a node with the dump keeps it when it drops the rest, and a pause or a
failure leaves it queued, asked again, until it is stored.

On a scratch PostgreSQL built from the migrations; the slices and the dump
are rows in the mb_* tables (tests/mb_fakes.Slice), MusicBrainz is
FakeMusicBrainz, the loader's download and COPY stood in for."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from tests.mb_fakes import FakeMusicBrainz, Library, Slice, credit, drain, mbid, slice_fed  # noqa: E402

SONGS = [("Wouldn't It Be Nice", 153), ("You Still Believe in Me", 157),
         ("That's Not Me", 149), ("Don't Talk", 173)]
VERSION = "20261128-002205"


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    conn, pool, engine = slice_fed(scratch_dsn, monkeypatch)
    import mb_answers
    monkeypatch.setattr(mb_answers, "_wakers", {})
    with conn.cursor() as cur:
        cur.execute("TRUNCATE mb_slice_fetches, mb_genre, album_genres")
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def mb(monkeypatch):
    return FakeMusicBrainz().install(monkeypatch)


def _catalogue(cur, band, name, group, rel, songs=SONGS) -> list:
    s = Slice(cur)
    a = s.artist(band, name)
    c = s.credit((a, name))
    g = s.release_group(group, "Pet Sounds", c)
    recs = [mbid() for _ in songs]
    s.release(rel, "Pet Sounds", g, c, [(t, sec * 1000, r) for (t, sec), r in zip(songs, recs)])
    return recs


def _answered(cur, name: str, matched: int) -> None:
    """The slice cycle's ledger row: a peer answered the name."""
    cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (lower(btrim(%s)), %s)",
                (name, matched))


def _stamp(cur, name: str):
    cur.execute("SELECT last_mb_sync FROM artists WHERE name = %s", (name,))
    return cur.fetchone()[0]


def _settle(run, rounds=6):
    for _ in range(rounds):
        out = run()
        if not out.get("waiting"):
            return out
        drain()
    raise AssertionError("still waiting after %d rounds" % rounds)


@pytest.fixture
def loader(node, monkeypatch, tmp_path):
    """mb_dump_load.download_and_load with the download and the COPY stood
    in for: `rows(cur)` is what the load's archives hold."""
    import mb_dump_load
    from canon import genres
    held, handle = [], SimpleNamespace(rows=lambda cur: None)
    monkeypatch.setattr(mb_dump_load, "latest_version", lambda: VERSION)
    monkeypatch.setattr(mb_dump_load, "loaded_version", lambda: None)
    monkeypatch.setattr(mb_dump_load, "expected_sha256", lambda version, archive: "")
    monkeypatch.setattr(mb_dump_load, "download", lambda version, archive, *a: str(
        (tmp_path / archive).touch() or tmp_path / archive))

    def stream_load(archive, version, cb, **kw):
        if not held:
            with node.cursor() as cur:
                held.append(True)
                handle.rows(cur)
    monkeypatch.setattr(mb_dump_load, "_look", lambda *a: None)
    monkeypatch.setattr(mb_dump_load, "stream_load", stream_load)
    monkeypatch.setattr(genres, "refresh_album_mb_genres", lambda cb=None: 0)
    monkeypatch.setattr(mb_dump_load, "_rename_composers", lambda why: None)
    monkeypatch.setattr(mb_dump_load, "_DATA", str(tmp_path))
    monkeypatch.setattr(mb_dump_load, "VERSION_PATH", str(tmp_path / "VERSION"))
    return handle


def test_a_dump_loaded_on_a_slice_fed_node_makes_its_stamped_artists_decide_again(node, loader):
    import mb_answers
    import mb_dump_load
    from canon.content import canonicalize_pending
    band, group, rel = mbid(), mbid(), mbid()
    with node.cursor() as cur:
        Library(cur, "The Beach Boys").album("Pet Sounds", SONGS)
        # what the first slice's pass left: stamped, on a minute's rows that named nothing of it
        cur.execute("UPDATE artists SET last_mb_sync = now() + interval '1 second'")
    assert canonicalize_pending()["pending"] == 0                # not due: its watermark is past its files

    loader.rows = lambda cur: _catalogue(cur, band, "The Beach Boys", group, rel)
    mb_dump_load.download_and_load()
    with node.cursor() as cur:
        assert _stamp(cur, "The Beach Boys") is None                # due again
        cur.execute("SELECT kind::text, mbid::text FROM mbws_queue")
        assert cur.fetchall() == [mb_answers.GENRE_LIST]         # the vocabulary, queued

    done = canonicalize_pending()                                  # the post-load pass
    assert (done["pending"], done["artists"]) == (1, 1)
    with node.cursor() as cur:
        cur.execute("SELECT musicbrainz_id::text FROM albums WHERE title = 'Pet Sounds'")
        assert cur.fetchone() == (group,)
        assert _stamp(cur, "The Beach Boys") is not None


def test_a_slice_fed_pass_stamps_no_artist_whose_slice_is_unanswered(node, mb):
    from canon.content import canonicalize_pending
    from desktop.p2p import mb_slice_queries
    band, group, rel = mbid(), mbid(), mbid()
    with node.cursor() as cur:
        Library(cur, "The Beach Boys").album("Pet Sounds", SONGS)
        Library(cur, "Stereolab").album("Dots and Loops", [("Brakhage", 300)])
        # a trailing no-break space: the ledger keys it as the pool does, by
        # name_key over SQL's lower(btrim()) — which keeps it
        Library(cur, "M\u00fam\u00a0").album("Finally We Are No One", [("Sleep/Swim", 285)])
        cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (%s, 0)",
                    (mb_slice_queries.name_key("m\u00fam\u00a0"),))
        recs = _catalogue(cur, band, "The Beach Boys", group, rel)
        _answered(cur, "The Beach Boys", 1)
    by = credit(("The Beach Boys", band))
    mb.artist(band, "The Beach Boys")
    mb.release_group(group, "Pet Sounds", by)
    mb.release(rel, "Pet Sounds", group, by,
               [{"title": t, "length": sec * 1000, "recording": r} for (t, sec), r in zip(SONGS, recs)])

    out = _settle(canonicalize_pending)
    with node.cursor() as cur:
        assert _stamp(cur, "The Beach Boys") is not None
        assert _stamp(cur, "Stereolab") is None                      # its rows are not here yet
        assert _stamp(cur, "M\u00fam\u00a0") is not None            # answered: no such name
        assert out["unanswered"] == 1                                # left before any work
    assert "stereolab" in mb_slice_queries.pending_slice_names(node, limit=10)
    # woken while stamped (a pass stamped it on candidates refuted since): due again
    with node.cursor() as cur:
        cur.execute("UPDATE artists SET last_mb_sync = now() WHERE name = 'Stereolab' RETURNING id::text")
        stereolab = cur.fetchone()[0]
    assert canonicalize_pending(artist_ids=[stereolab])["unanswered"] == 1
    with node.cursor() as cur:
        assert _stamp(cur, "Stereolab") is None
    assert "stereolab" in mb_slice_queries.pending_slice_names(node, limit=10)

    with node.cursor() as cur:
        _answered(cur, "Stereolab", 0)                             # a slice: MusicBrainz knows no such name
    canonicalize_pending()
    with node.cursor() as cur:
        assert _stamp(cur, "Stereolab") is not None
    assert "stereolab" not in mb_slice_queries.pending_slice_names(node, limit=10)


def test_the_one_time_wake_takes_the_artists_stamped_before_their_facts(node):
    import db_migrate
    with node.cursor() as cur:
        Library(cur, "The Beach Boys").album("Pet Sounds", SONGS)
        Library(cur, "Stereolab").album("Dots and Loops", [("Brakhage", 300)])
        _answered(cur, "The Beach Boys", 1)
        cur.execute("UPDATE artists SET last_mb_sync = now()")
    assert db_migrate._wake_stamped_without_facts(node) == 1       # a node fed by slices
    with node.cursor() as cur:
        assert _stamp(cur, "Stereolab") is None and _stamp(cur, "The Beach Boys") is not None
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', %s)",
                    (f'"{VERSION}"',))
    assert db_migrate._wake_stamped_without_facts(node) == 2       # a node with the dump: all


def test_the_genre_vocabulary_is_asked_again_after_a_pause_and_kept_on_a_dump_node(node, monkeypatch):
    import mb_answers
    import musicbrainz
    from canon import genres
    with node.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', %s)",
                    (f'"{VERSION}"',))
    asked, refreshed = [], []

    def genre_names():
        asked.append(1)
        if len(asked) == 1:
            raise musicbrainz.RateLimited("pausing for MusicBrainz's pace", 7.0)
        return ["ambient", "rock"]
    monkeypatch.setattr(musicbrainz, "genre_names", genre_names)
    monkeypatch.setattr(genres, "refresh_album_mb_genres", lambda cb=None: refreshed.append(1))

    from desktop.p2p import mb_asks
    mb_answers.ask_genre_list()
    mb_asks.enqueue(node, [("artist", mbid())], mb_answers.PRIORITY_OWNED)   # left from its slice-fed days
    worker = mb_answers._Worker()
    worker._drop_all()                                             # what a node with the dump drops
    with node.cursor() as cur:
        cur.execute("SELECT kind::text, mbid::text FROM mbws_queue")
        assert cur.fetchall() == [mb_answers.GENRE_LIST]

    with node.cursor() as cur:
        cur.execute(mb_answers._NEXT_SQL, {"last": ""})
        kind, mbid_ = cur.fetchone()[:2]
    worker._one(kind, mbid_, "")                                   # MusicBrainz's pause
    assert worker._resume_at > 0 and asked == [1]
    with node.cursor() as cur:
        cur.execute("SELECT count(*) FROM mbws_queue")
        assert cur.fetchone() == (1,)                              # still queued
        cur.execute("SELECT count(*) FROM mb_genre")
        assert cur.fetchone() == (0,)

    worker._one(kind, mbid_, "")                                   # asked again after it
    with node.cursor() as cur:
        cur.execute("SELECT name FROM mb_genre ORDER BY name")
        assert cur.fetchall() == [("ambient",), ("rock",)]
        cur.execute("SELECT count(*) FROM mbws_queue")
        assert cur.fetchone() == (0,)
    assert refreshed == [1]                                        # the albums' genres under it


def test_a_failed_vocabulary_request_backs_off_and_stays_queued(node, monkeypatch):
    import mb_answers
    import musicbrainz

    def genre_names():
        raise musicbrainz.Failed("HTTP 500")
    monkeypatch.setattr(musicbrainz, "genre_names", genre_names)
    mb_answers.ask_genre_list()
    assert drain() == 0
    with node.cursor() as cur:
        cur.execute("SELECT attempts, not_before IS NOT NULL FROM mbws_queue WHERE kind = 'genre_list'")
        assert cur.fetchone() == (1, True)
