"""What a person typed, against names and titles (SEARCH-WORDS-1,
sql_queries.Typed), through routers.discovery.run_search and the assistant's
search_tracks on a real database.

- A title is found by any whole word of it, one of two letters too; the words
  side by side weigh a beginning's 0.85, every word somewhere in it 0.7, a
  fragment of a word nothing.
- What the person owns and what is NAMED so comes before anything he does not
  own, one named exactly so included; what is only lifted by its tracks'
  titles passes nothing.
- A title and its artist, a word from each, in any order.
- A name of initials (R.E.M.) or with signs for letters (P!nk) by its plain
  spelling, and what has no Latin form ("!!!", "÷") typed exactly.
Skipped without a cluster."""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

from transliterate import latinize  # noqa: E402

# (artist, album, its tracks), what the person owns
OWNED = (
    ("Pink Floyd", "The Dark Side of the Moon", ("Time", "Brain Damage")),
    ("Solar Moon", "Orbit", ("First Light",)),
    ("Nina Vale", "Harbour", ("Under the Moon", "The End of the Night", "Moonlight Sonata No 14")),
    ("Johann Sebastian Bach", "Cello Suites", ("Prelude in G",)),
    ("Adele", "25", ("Hello", "Hello (live at home)")),
    ("R.E.M.", "Green", ("Stand",)),
    ("Pixel Radio", "Loops", ("Harvest Moon Radio Edit",)),
)
# and what he does not
PHANTOM = (
    ("Moon", "Moon", ("Moon", "Tides")),
    ("Radar Men from the Moon", "Echo Forever", ("Moon",)),
    ("Bach", "Bach", ("Bach",)),
    ("Metallica", "Metal Up", ("One", "Sad But True")),
    ("Cover Band", "Nights", ("One", "Metal", "Moonshine Honeymoon")),
    ("P!nk", "Funhouse", ("Sober",)),
    ("Pink", "Pastels", ("Rose",)),
    ("N.W.A", "Compton", ("Express",)),
    ("AC/DC", "Powerage", ("Riff",)),
    ("P.I.N.O.", "Keys", ("Ebony",)),
    ("!!!", "!!!", ("!!!",)),
    ("Ed", "Multiply", ("÷", "+")),
    ("U2", "Boy", ("Do You Go To It",)),
    ("Offenbach", "Cancan", ("Remoteness",)),
)


def _norm(raw: float) -> float:
    """The calibrated score of a raw one (floor 0.3)."""
    return round(max(0.0, min(1.0, (raw - 0.3) / 0.7)), 4)


@pytest.fixture(scope="module")
def library(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    for owned, shelf in ((True, OWNED), (False, PHANTOM)):
        for artist, album, tracks in shelf:
            artist_id, album_id = str(uuid.uuid4()), str(uuid.uuid4())
            cur.execute("INSERT INTO artists (id, name, name_latin) VALUES (%s, %s, %s)",
                        (artist_id, artist, latinize(artist)))
            cur.execute("INSERT INTO albums (id, title, title_latin) VALUES (%s, %s, %s)",
                        (album_id, album, latinize(album)))
            cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                        (album_id, artist_id))
            if owned:
                cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                            (album_id, f"/lib/{album_id}"))
                variant = cur.fetchone()[0]
            for n, title in enumerate(tracks, 1):
                track_id = str(uuid.uuid4())
                cur.execute("INSERT INTO tracks (id, title, title_latin) VALUES (%s, %s, %s)",
                            (track_id, title, latinize(title)))
                cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                            (track_id, artist_id))
                if owned:
                    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                                "track_number, duration_seconds) VALUES (%s, %s, %s, 'FLAC', %s, 200)",
                                (track_id, variant, f"/lib/{album_id}/{n}.flac", n))
                else:
                    cur.execute("INSERT INTO album_tracks (album_id, track_id, position) VALUES (%s, %s, %s)",
                                (album_id, track_id, n))
    conn.close()


@pytest.fixture(scope="module")
def pool(scratch_dsn, library):
    import db_pool
    import psycopg2.pool
    mp = pytest.MonkeyPatch()
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    # the place's switch (routers.settings.phantoms_shown) is read from the pool
    mp.setattr(db_pool, "_pool", pool)
    yield pool
    mp.undo()
    pool.closeall()


@pytest.fixture(scope="module")
def search(scratch_dsn, pool):
    database = pytest.importorskip("database")
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    mp = pytest.MonkeyPatch()
    mp.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    from routers import discovery

    def run(target, q, corpus="all", limit=50, offset=0):
        out = discovery.run_search(q=q, target=target, limit=limit, offset=offset, corpus=corpus)
        name = "artist" if target == "artist" else "album" if target == "album" else "title"
        return [(r[name], r["similarity"]) for r in out["results"]]
    yield run
    mp.undo()
    engine.dispose()


def _names(rows):
    return [name for name, _ in rows]


@pytest.mark.parametrize("corpus", ["all", "owned"])
def test_a_title_is_found_by_any_whole_word_of_it(search, corpus):
    assert dict(search("album", "moon", corpus))["The Dark Side of the Moon"] == _norm(0.85)
    tracks = dict(search("track", "moon", corpus))
    assert tracks["Under the Moon"] == tracks["Harvest Moon Radio Edit"] == _norm(0.85)
    # the words side by side, and each of them somewhere
    assert dict(search("track", "the end", corpus))["The End of the Night"] == _norm(0.85)
    assert dict(search("track", "night end", corpus))["The End of the Night"] == _norm(0.7)
    assert dict(search("track", "moonlight sonata", corpus))["Moonlight Sonata No 14"] == _norm(0.85)
    assert dict(search("track", "sonata moonlight", corpus))["Moonlight Sonata No 14"] >= _norm(0.7)


def test_a_word_of_two_letters_is_a_word_and_a_fragment_is_none(search):
    assert dict(search("track", "go"))["Do You Go To It"] == _norm(0.85)
    assert _names(search("artist", "u2"))[0] == "U2"
    assert "Remoteness" not in _names(search("track", "mote"))
    assert "Moonshine Honeymoon" in _names(search("track", "moonshine"))
    assert "Moonshine Honeymoon" not in _names(search("track", "honey"))


def test_what_he_owns_and_is_named_so_comes_before_what_he_does_not_own(search):
    """In all three blocks, an exact name and title included; among his own
    and among the rest, the score."""
    artists = _names(search("artist", "moon"))
    assert artists[:2] == ["Solar Moon", "Moon"]
    assert search("artist", "bach")[0] == ("Johann Sebastian Bach", _norm(0.85))
    assert search("artist", "bach")[1][0] == "Bach"
    assert _names(search("album", "moon"))[:2] == ["The Dark Side of the Moon", "Moon"]
    tracks = _names(search("track", "moon"))
    assert set(tracks[:3]) == {"Under the Moon", "Harvest Moon Radio Edit", "Moonlight Sonata No 14"}
    assert tracks[3:5] == ["Moon", "Moon"]


def test_what_only_holds_a_track_named_so_passes_no_name(search):
    """Nina Vale owns "Under the Moon" and her album holds it: neither is
    named Moon, and both follow what is, owned or not. Nor does a lift raise a
    name over one it lost to: "Radar Men from the Moon" have a track "Moon"."""
    artists = _names(search("artist", "moon"))
    assert artists.index("Moon") < artists.index("Radar Men from the Moon") < artists.index("Nina Vale")
    albums = _names(search("album", "moon"))
    assert albums.index("Moon") < albums.index("Harbour")
    assert dict(search("artist", "moon"))["Radar Men from the Moon"] == _norm(0.85)


def test_the_owned_corpus_is_ranked_by_the_score_alone(search):
    """Where only his own is shown nothing goes before the score: a title like
    the one typed stands over one that holds its words apart."""
    rows = search("track", "moonlight sonata", "owned")
    assert [s for _, s in rows] == sorted((s for _, s in rows), reverse=True)


def test_the_pages_of_the_order_are_one_order(search):
    for target in ("artist", "album", "track"):
        whole = search(target, "moon")
        paged = [row for at in range(0, len(whole), 2) for row in search(target, "moon", limit=2, offset=at)]
        assert paged == whole, target


@pytest.mark.parametrize("q", ["adele hello", "hello adele", "Hello, Adele"])
def test_a_title_and_its_artist_share_the_words(search, q):
    rows = search("track", q)
    assert rows[0] == ("Hello", 1.0)
    assert dict(rows)["Hello (live at home)"] >= _norm(0.7)
    assert _names(search("artist", q))[0] == "Adele"
    assert _names(search("album", q))[0] == "25"         # what holds the track


def test_the_artist_a_word_names_brings_his_title_and_no_one_elses(search):
    out = search("track", "metallica one")
    assert out[0] == ("One", 1.0)
    assert [s for name, s in out if name == "One"][1:] == [] or out[1][1] < 0.5
    assert _names(search("album", "metallica metal up"))[0] == "Metal Up"
    # a name alone, of one word or of two, brings none of its titles
    assert "Sad But True" not in _names(search("track", "metallica"))
    assert not {"Time", "Brain Damage"} & set(_names(search("track", "pink floyd")))
    assert _names(search("track", "pink floyd time"))[0] == "Time"


@pytest.mark.parametrize("q, name", [
    ("rem", "R.E.M."), ("r.e.m.", "R.E.M."), ("nwa", "N.W.A"), ("acdc", "AC/DC"), ("ac dc", "AC/DC"),
    ("p!nk", "P!nk"), ("!!!", "!!!")])
def test_a_name_of_initials_or_signs_is_found_as_it_is_said(search, q, name):
    assert dict(search("artist", q))[name] == 1.0


def test_a_sign_for_a_letter_stands_beside_the_letter(search):
    hits = dict(search("artist", "pink"))
    assert hits["P!nk"] == hits["Pink"] == 1.0
    assert "P.I.N.O." not in _names(search("artist", "in"))     # a stretch of a longer spelling


def test_what_has_no_latin_form_is_found_typed_exactly(search):
    assert search("track", "÷") == [("÷", 1.0)]
    assert search("track", "+") == [("+", 1.0)]
    assert search("track", "!!!") == [("!!!", 1.0)]
    assert search("album", "!!!")[0] == ("!!!", 1.0)
    assert _names(search("artist", "÷")) == ["Ed"]              # who has it


@pytest.fixture(scope="module")
def ask(pool):
    import assistant_queries
    from db_pool import db_query

    def run(query="", corpus="owned", **terms):
        rows = assistant_queries.search_tracks(lambda sql, params=None: db_query(sql, params),
                                               query, corpus=corpus, **terms)
        return [(r["title"], r["is_owned"]) for r in rows]
    return run


def test_the_assistant_finds_by_the_same_words_in_the_same_order(ask):
    assert ("Under the Moon", True) in ask("moon")
    assert all(owned for _, owned in ask("moon"))
    everything = ask("moon", corpus="all")
    last_owned = max(i for i, (title, owned) in enumerate(everything) if owned and "Moon" in title)
    assert last_owned < everything.index(("Moon", False))
    assert ask("bach", corpus="all")[0] == ("Prelude in G", True)
    assert ask("hello adele")[0] == ("Hello", True)
    assert ask("metallica one", corpus="all")[0] == ("One", False)
    assert ask(artist="rem") == [("Stand", True)]
    assert ask(artist="pink", corpus="all", album="funhouse") == [("Sober", False)]
    assert ask("÷", corpus="all") == [("÷", False)]
    assert [t for t, _ in ask(album="dark side moon")] and {t for t, _ in ask(album="dark side moon")} == {"Time", "Brain Damage"}


def test_the_assistants_own_are_cut_among_his_own(ask, scratch_dsn):
    """Asked for his own, a word that a thousand titles he does not own begin
    with leaves his in the cut."""
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("INSERT INTO tracks (id, title, title_latin) SELECT gen_random_uuid(), 'Harvest', 'harvest' "
                "FROM generate_series(1, 400) RETURNING id")
    ids = [r[0] for r in cur.fetchall()]
    try:
        assert ("Harvest Moon Radio Edit", True) in ask("harvest")
        assert ask("harvest", corpus="all")[0] == ("Harvest Moon Radio Edit", True)
    finally:
        cur.execute("DELETE FROM tracks WHERE id = ANY(%s::uuid[])", (ids,))
        conn.close()
