"""Discovery's higher targets read the per-row owned guard and ordering tail
only for the rows that can reach the page, and the genre target of a query
no atom source rolls up to genre retrieves no atoms (UI-READS-1) — with the
results the full order gives, phantoms in them as before: the unheard
phantom layer is where discovery lives (the owner, 2026-12-11).

Through routers.discovery.run_search on a real database, the text models
cold: the lexical arm, what the names scope searches."""

import itertools
import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

from transliterate import latinize  # noqa: E402

# artist → (owned, its tracks' titles): exact titles tie at the lexical
# ceiling, the owned and the phantom alike; the artists' names match too
ARTISTS = {
    "Love Unit": (True, ["Love", "Love Again", "Quiet"]),
    "Lovecraft": (False, ["Love", "Love"]),
    "Ana Love": (False, ["Love Song"]),
    "Bo Lake": (True, ["Love", "Summer Love"]),
    "Cy Moss": (False, ["Love"]),
    "Di Rowe": (True, ["Lovely"]),
    "Ed Pine": (False, ["Love", "Loveless"]),
    "Fay Ash": (True, ["Glove"]),
    "Gus Ore": (False, ["Love Me"]),
    "Hal Fen": (True, ["Love"]),
}
GENRES = ("Love Metal", "Lovers Rock", "Rock")


@pytest.fixture(scope="module")
def library(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("TRUNCATE artists, tracks, albums, genres CASCADE")
    n = itertools.count(1)
    genres = []
    for name in GENRES:
        gid = str(uuid.uuid4())
        cur.execute("INSERT INTO genres (id, name) VALUES (%s, %s)", (gid, name))
        genres.append(gid)
    for i, (name, (owned, titles)) in enumerate(ARTISTS.items()):
        aid = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name, name_latin) VALUES (%s, %s, %s)", (aid, name, latinize(name)))
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, f"{name} — {titles[0]}"))
        cur.execute("INSERT INTO album_genres (album_id, genre_id, source) VALUES (%s, %s, 'mb')",
                    (album, genres[i % len(genres)]))
        variant = None
        if owned:
            cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                        (album, f"/lib/{i}"))
            variant = cur.fetchone()[0]
        for position, title in enumerate(titles, 1):
            tid, k = str(uuid.uuid4()), next(n)
            cur.execute("INSERT INTO tracks (id, title, title_latin) VALUES (%s, %s, %s)",
                        (tid, title, latinize(title)))
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                        (tid, aid))
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position) VALUES (%s, %s, %s)",
                        (album, tid, position))
            if owned:
                cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                            "track_number, duration_seconds) VALUES (%s, %s, %s, 'FLAC', %s, 200)",
                            (tid, variant, f"/lib/{i}/{k}.flac", position))
    conn.close()


@pytest.fixture(scope="module")
def search(scratch_dsn, library):
    database = pytest.importorskip("database")
    from sqlalchemy.orm import sessionmaker
    import discovery_engine
    engine = database.make_engine(scratch_dsn)
    mp = pytest.MonkeyPatch()
    mp.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    # the place's switch (routers.settings.phantoms_shown) is read from the pool
    import db_pool
    import psycopg2.pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    mp.setattr(db_pool, "_pool", pool)
    mp.setattr(discovery_engine, "_model_ready", lambda key: False)
    mp.setattr(discovery_engine, "_kick_model", lambda key: None)
    from routers import discovery

    def run(target, q, **kw):
        return discovery.run_search(target=target, q=q, scope="names", **kw)["results"]
    yield run
    mp.undo()
    engine.dispose()
    pool.closeall()


_KEY = {"artist": "artist", "album": "album", "genre": "genre"}


@pytest.mark.parametrize("target", ["artist", "album", "genre"])
@pytest.mark.parametrize("q", ["love", "Love Unit"])
def test_every_page_is_its_slice_of_the_whole_order(search, target, q):
    whole = [r[_KEY[target]] for r in search(target, q, limit=200)]
    assert whole, "the scene matches nothing"
    for limit, offset in ((1, 0), (2, 1), (3, 2), (4, 4), (5, 3)):
        page = [r[_KEY[target]] for r in search(target, q, limit=limit, offset=offset)]
        assert page == whole[offset:offset + limit], (limit, offset)


def test_the_phantoms_stay_in_the_results(search):
    artists = {r["artist"]: r["is_owned"] for r in search("artist", "love", limit=200)}
    assert {"Lovecraft", "Ana Love", "Cy Moss", "Ed Pine", "Gus Ore"} <= set(artists)
    assert artists["Lovecraft"] is False and artists["Love Unit"] is True
    titles = [(r["title"], r["is_owned"]) for r in search("track", "love", limit=200)]
    assert ("Love", False) in titles and ("Love", True) in titles


def test_a_genre_search_of_track_titles_retrieves_no_track(search):
    import discovery_engine
    built = discovery_engine.build({"text": "love"}, {}, limit=10)
    assert "cand AS (" not in built["genre"][0]
    # the album and artist targets keep the title's lift
    for target in ("album", "artist"):
        assert "cand AS (" in built[target][0]
    genres = [r["genre"] for r in search("genre", "love", limit=200)]
    assert genres[0] == "Love Metal" and "Rock" not in genres
