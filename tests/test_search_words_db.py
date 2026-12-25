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
- "and" finds the "&" and the "+" a title is written with.
- No part of a question is put again for each of the tracks he owns.
Skipped without a cluster."""

import re
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

from discovery_engine import _typed as discovery_typed  # noqa: E402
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
    ("The Lena Orlova Strings Band", "Room", ("Hall",)),
    ("The Tarn Valley Brass Band", "Meadow", ("Lane",)),
    ("Quiet Harbour Ensemble of Lindholm", "Shelf", ("The Winter Road to Nowhere",)),
    ("Marsh Choir", "Reeds", ("Marsh",)),
    ("Aina Holm", "Opera", ("Aida", "愛の歌")),
    ("Etta Quill", "Symphony No 5 in C", ("Symphony No 5 in C Allegro", "No Way Out of Here", "Say No")),
    ("Ilse Marrow & Tobin Fell", "Songs of Rain & Snow (Live)", ("Salt & Smoke Revisited", "On & On Again", "Reed and Wind")),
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
    ("The Band", "Cahoots", ("Rag",)),
    ("愛", "Heartline", ("愛",)),
    ("Lindholm", "Fjord", ("Ferry",)),
    ("Marsh", "Marsh", ("Marsh",)),
    ("Tall Order", "No No", ("No No", "No No No")),
    ("Corin Tull & Hester Vane with the Quarry Street Orchestra", "Pewter", ("Rolling Home On & On",)),
    ("Vera + the Lamps", "Kiln", ("Bread + Butter", "Smoke Rises, Salt Falls", "On the Shore and the Lamp")),
) + tuple((f"The Band {n}", f"No No {n}", (f"No No {n}",)) for n in ("Alba", "Birch", "Cedar", "Dune"))
GENRE = "Chamber Pop"       # of the albums of these
OF_GENRE = ("Marsh Choir", "Marsh")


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
            if artist in OF_GENRE:
                cur.execute("INSERT INTO genres (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                            (str(uuid.uuid5(uuid.NAMESPACE_DNS, GENRE)), GENRE))
                cur.execute("INSERT INTO album_genres (album_id, genre_id, source) "
                            "SELECT %s, id, 'musicbrainz' FROM genres WHERE name = %s", (album_id, GENRE))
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

    def run(target, q, corpus="all", limit=50, offset=0, **filters):
        out = discovery.run_search(q=q, target=target, limit=limit, offset=offset, corpus=corpus, **filters)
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


def test_his_own_with_the_words_apart_is_no_lost_one(search):
    """The likeness of a long name to two words of it is under the dominance
    cut: the words themselves are what it is found by."""
    rows = search("artist", "the band")
    assert set(_names(rows)[:2]) == {"The Lena Orlova Strings Band", "The Tarn Valley Brass Band"}
    assert rows[2][0] == "The Band"
    assert [s for _, s in rows[:3]] == [_norm(0.7), _norm(0.7), 1.0]


def test_one_word_said_over_is_looked_for_as_it_was_said(search, ask):
    """"no no" is no title with a "no" in it, whoever owns it."""
    assert search("track", "no no")[0] == ("No No", 1.0)
    assert search("album", "no no")[0] == ("No No", 1.0)
    noise = {"Say No", "No Way Out of Here", "Symphony No 5 in C Allegro"}
    assert all(s < _norm(0.7) for name, s in search("track", "no no") if name in noise)
    assert ask("no no", corpus="all")[0] == ("No No", False)


@pytest.mark.parametrize("q", ["no no no", "no way no way out no", "moon moon", "la la de la", "Ода Ода"])
def test_a_word_said_over_is_likened_once(scratch_dsn, library, q):
    """The likeness of a text is of its set of trigrams, so each word is given
    to it once and says the same: 255 letters of "a a a …" were read again for
    each of a million titles, 16 s on a large library."""
    typed = discovery_typed(q)
    assert typed.params["ql_once"].split() == list(dict.fromkeys(typed.ql.split()))
    assert typed.params["q_once"].split() == list(dict.fromkeys(q.split()))
    conn = psycopg2.connect(scratch_dsn)
    with conn.cursor() as cur:
        for whole, once, col in (("ql", "ql_once", "title_latin"), ("q", "q_once", "title")):
            cur.execute(f"SELECT count(*), count(*) FILTER (WHERE similarity({col}, %(whole)s) = similarity({col}, %(once)s) "
                        f"AND strict_word_similarity(%(whole)s, {col}) = strict_word_similarity(%(once)s, {col})) "
                        f"FROM tracks WHERE {col} IS NOT NULL", {"whole": typed.params[whole], "once": typed.params[once]})
            assert len(set(cur.fetchone())) == 1
    conn.close()
    clauses = " ".join(part for match in (typed.name("n", "c"), typed.title("n", "c")) for part in match)
    assert {name for pair in re.findall(r"similarity\([^)]*:(\w+)|% :(\w+)", clauses) for name in pair if name} == {"ql_once", "q_once"}


def test_a_filter_leaves_the_order_as_it_was(search):
    """Under a genre no name brings a candidate by itself, and whose name says
    so is read of those the genre's tracks bring."""
    assert _names(search("artist", "marsh", genres=[GENRE])) == ["Marsh Choir", "Marsh"]


def test_what_he_owns_is_not_cut_away_by_exact_titles(search, scratch_dsn, monkeypatch):
    """Each list is cut to its best by the same order as it is shown in."""
    import discovery_engine
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    for table in ("tracks", "albums"):
        cur.execute(f"INSERT INTO {table} (id, title, title_latin) "
                    "SELECT gen_random_uuid(), 'Moon', 'moon' FROM generate_series(1, 9)")
    try:
        monkeypatch.setattr(discovery_engine._matched_core, "__defaults__", (3, None))
        monkeypatch.setattr(discovery_engine._build_higher, "__defaults__", (3,))
        assert "Under the Moon" in _names(search("track", "moon"))
        assert _names(search("album", "moon"))[0] == "The Dark Side of the Moon"
    finally:
        for table, link in (("tracks", "track_artists"), ("albums", "album_artists")):
            cur.execute(f"DELETE FROM {table} x WHERE title = 'Moon' AND NOT EXISTS "
                        f"(SELECT 1 FROM {link} l WHERE l.{table[:-1]}_id = x.id)")
        conn.close()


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


@pytest.mark.parametrize("q", ["moon", "the band", "no no"])
def test_the_pages_of_the_order_are_one_order(search, q):
    """And each is full: one that is not reads as the list's end."""
    for target in ("artist", "album", "track"):
        whole = search(target, q)
        paged = [search(target, q, limit=2, offset=at) for at in range(0, len(whole), 2)]
        assert all(len(page) == 2 for page in paged[:-1]), target
        assert [row for page in paged for row in page] == whole, target


@pytest.mark.parametrize("q", ["adele hello", "hello adele", "Hello, Adele"])
def test_a_title_and_its_artist_share_the_words(search, q):
    rows = search("track", q)
    assert rows[0] == ("Hello", 1.0)
    assert dict(rows)["Hello (live at home)"] >= _norm(0.7)
    assert _names(search("artist", q))[0] == "Adele"
    assert _names(search("album", q))[0] == "25"         # what holds the track


def test_what_holds_a_title_found_so_is_found_by_it(search):
    """Neither the album's title nor the artist's name is like the question,
    and another Lindholm, the shorter name, is looked at first."""
    assert _names(search("track", "lindholm winter"))[0] == "The Winter Road to Nowhere"
    assert "Shelf" in _names(search("album", "lindholm winter"))
    assert "Quiet Harbour Ensemble of Lindholm" in _names(search("artist", "lindholm winter"))


def test_every_word_of_a_question_counts(search):
    assert dict(search("track", "night end prelude")).get("The End of the Night", 0) < _norm(0.7)


def test_the_reading_of_another_script_is_no_initials():
    """And one word of it, read as several, is looked for side by side."""
    reading, typed = discovery_typed("你好"), discovery_typed("ni hao")
    assert reading.ql == typed.ql == "ni hao"
    assert "spelt0" in typed.params and "spelt0" not in reading.params
    assert reading.halves("tracks", "t") is None


def test_what_only_sounds_like_the_question_is_not_named_so(search):
    """愛 is read "ai", as Aida begins: an owned Aida is found and stands by
    its score, and an owned 愛の歌, which has the letter, goes first."""
    tracks = _names(search("track", "愛"))
    assert tracks[:2] == ["愛の歌", "愛"]
    assert "Aida" in tracks
    assert _names(search("track", "ai"))[0] == "Aida"       # typed in letters it is what was typed
    assert _names(search("artist", "愛"))[0] == "愛"


def test_the_artist_a_word_names_brings_his_title_and_no_one_elses(search):
    out = search("track", "metallica one")
    assert out[0] == ("One", 1.0)
    assert [s for name, s in out if name == "One"][1:] == [] or out[1][1] < 0.5
    assert _names(search("album", "metallica metal up"))[0] == "Metal Up"
    # a name alone, of one word or of two, brings none of its titles
    assert "Sad But True" not in _names(search("track", "metallica"))
    assert not {"Time", "Brain Damage"} & set(_names(search("track", "pink floyd")))
    assert _names(search("track", "pink floyd time"))[0] == "Time"


def test_and_finds_the_sign_a_title_is_written_with(search, ask):
    """Whose Latin form has nothing for it: a "+" too, in a part of a title as
    in all of it, for a name as for a title."""
    assert search("album", "rain and snow")[0] == ("Songs of Rain & Snow (Live)", _norm(0.85))
    assert search("track", "salt and smoke")[0] == ("Salt & Smoke Revisited", _norm(0.85))
    assert dict(search("track", "smoke and salt"))["Salt & Smoke Revisited"] == _norm(0.7)     # apart
    assert dict(search("track", "smoke and salt"))["Smoke Rises, Salt Falls"] == _norm(0.7)
    assert dict(search("album", "and snow"))["Songs of Rain & Snow (Live)"] >= _norm(0.7)
    assert search("track", "bread and butter")[0] == ("Bread + Butter", 1.0)
    assert search("artist", "vera and the lamps")[0] == ("Vera + the Lamps", 1.0)
    assert search("artist", "marrow and fell")[0] == ("Ilse Marrow & Tobin Fell", _norm(0.7))
    assert search("artist", "marrow and tobin")[0] == ("Ilse Marrow & Tobin Fell", _norm(0.85))
    # of a long name, which is not alike what was typed
    assert _names(search("artist", "tull and vane")) == ["Corin Tull & Hester Vane with the Quarry Street Orchestra"]
    assert ask("salt and smoke")[0] == ("Salt & Smoke Revisited", True)
    # shared with its artist
    assert ask("marrow and fell revisited")[0] == ("Salt & Smoke Revisited", True)


def test_a_title_written_with_and_is_found_as_it_was(search):
    assert search("track", "reed and wind")[0] == ("Reed and Wind", 1.0)
    assert dict(search("track", "reed & wind"))["Reed and Wind"] >= _norm(0.7)


def test_and_is_a_word_where_no_other_tells(search):
    assert dict(search("track", "and"))["Reed and Wind"] == _norm(0.85)
    assert "Salt & Smoke Revisited" not in _names(search("track", "and"))
    assert "Under the Moon" not in _names(search("track", "and the"))
    on = dict(search("track", "on and on"))
    assert on["On & On Again"] == on["Rolling Home On & On"] == _norm(0.85)
    assert on.get("On the Shore and the Lamp") == _norm(0.7)     # which has them both
    # one word is left of it: nothing for a title and its artist to share
    assert discovery_typed("moon and").halves("tracks", "t") is None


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


TOO_LONG = "the search took too long"


@pytest.fixture
def too_slow(scratch_dsn, search, monkeypatch):
    """A catalogue the limit is too short for; `left()` counts what still runs."""
    import database
    import discovery_engine
    import assistant_queries
    monkeypatch.setattr(database, "SEARCH_LIMIT", "200ms")
    slept = "(SELECT 'x' AS sleeper FROM pg_sleep(4))"
    monkeypatch.setattr(discovery_engine, "build", lambda *a, **k: {"track": (f"SELECT * FROM {slept} s", {})})
    monkeypatch.setattr(assistant_queries, "_COMPOSERS", slept)

    def left():
        with psycopg2.connect(scratch_dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND state = 'active' AND query LIKE '%sleeper%' AND pid <> pg_backend_pid()")
            return cur.fetchone()[0]
    return left


def test_a_search_nobody_waits_for_ends_in_the_database(search, too_slow, monkeypatch):
    """The list has no answer, which is what the page then says; the next
    search on the same connection is whole."""
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as refused:
        search("track", "moon")
    assert refused.value.status_code == 503 and TOO_LONG in refused.value.detail
    assert too_slow() == 0
    monkeypatch.undo()
    assert "Under the Moon" in _names(search("track", "moon"))


def test_the_assistant_reads_that_a_search_was_ended_whatever_model_asks(search, too_slow, scratch_dsn, monkeypatch):
    """Never an empty list, which would read as nothing found; the same words
    from the MCP server, whose login ends the statement itself."""
    import importlib.util
    from tools.executor import execute_tool
    api = execute_tool("search_tracks", {"query": "moon"})
    assert TOO_LONG in api and "Name an artist" in api and "Traceback" not in api and "SELECT" not in api
    assert too_slow() == 0
    spec = importlib.util.spec_from_file_location("assistant_server_limit", REPO / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    conn = psycopg2.connect(scratch_dsn, options="-c statement_timeout=200ms")
    conn.autocommit = True
    monkeypatch.setattr(server, "_db_conn", conn)
    monkeypatch.setattr(server, "_backend_get", lambda path, params: {"shown": {"assistant": True}})
    assert server.search_tracks(query="moon") == api
    monkeypatch.undo()
    assert "Under the Moon" in execute_tool("search_tracks", {"query": "moon"})
    conn.close()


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
    assert ask("bach", corpus="all")[0] == ("Prelude in G", True)       # his artist's, named so
    # as likely by their own title as by their album or artist: their own first
    assert [t for t, _ in ask("moon")][-3:] == ["Brain Damage", "Time", "First Light"]
    assert ask("hello adele")[0] == ("Hello", True)
    assert ask("metallica one", corpus="all")[0] == ("One", False)
    assert ask(artist="rem") == [("Stand", True)]
    assert ask(artist="pink", corpus="all", album="funhouse") == [("Sober", False)]
    assert ask("÷", corpus="all") == [("÷", False)]
    assert [t for t, _ in ask(album="dark side moon")] and {t for t, _ in ask(album="dark side moon")} == {"Time", "Brain Damage"}


def test_a_title_that_is_the_word_over_again_is_not_cut(search, scratch_dsn, monkeypatch):
    """A common word's titles are cut by their order alone (Match.order): one
    that repeats the word is as like it as the word itself."""
    import discovery_engine
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("INSERT INTO tracks (id, title, title_latin) SELECT gen_random_uuid(), t, lower(t) FROM "
                "(SELECT 'Ember ' || chr(96 + g) || ' tale' FROM generate_series(1, 9) g "
                " UNION ALL SELECT 'Ember Ember Ember') x(t) RETURNING id")
    ids = [r[0] for r in cur.fetchall()]
    try:
        monkeypatch.setattr(discovery_engine._matched_core, "__defaults__", (3, None))
        assert search("track", "ember")[0] == ("Ember Ember Ember", 1.0)
    finally:
        cur.execute("DELETE FROM tracks WHERE id = ANY(%s::uuid[])", (ids,))
        conn.close()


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


def _nodes(plan):
    yield plan
    for part in plan.get("Plans", ()):
        yield from _nodes(part)


def _most_handled(plan):
    """The most rows a step of the plan went through, all its runs together."""
    return max(n["Actual Loops"] * max(1, n["Actual Rows"] + sum(
        n.get(f"Rows Removed by {by}", 0) for by in ("Filter", "Join Filter", "Index Recheck"))) for n in _nodes(plan))


OWNED_MANY, NAMED_YOU = 1000, 200


@pytest.fixture(scope="module")
def many_named_you(scratch_dsn, library):
    """A thousand owned tracks, and artists he does not own who hold one word,
    sixty tracks each, one of them "for" something. The planner expects a few
    such artists and 200 owned tracks."""
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    sizes = {"owned": OWNED_MANY, "you": NAMED_YOU}
    cur.execute("INSERT INTO artists (id, name, name_latin) SELECT md5('you' || g)::uuid, 'You Beside ' || g, "
                "'you beside ' || g FROM generate_series(1, %(you)s) g", sizes)
    cur.execute("INSERT INTO tracks (id, title, title_latin) "
                "SELECT md5('mine' || g)::uuid, 'Slow Piece ' || g, 'slow piece ' || g FROM generate_series(1, %(owned)s) g "
                "UNION ALL SELECT md5('theirs' || a || '-' || g)::uuid, w || ' ' || g, lower(w) || ' ' || g "
                "FROM generate_series(1, %(you)s) a, generate_series(1, 60) g, "
                "LATERAL (SELECT CASE g WHEN 1 THEN 'Lines for' ELSE 'Lines of' END) t(w)", sizes)
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) "
                "SELECT md5('mine' || g)::uuid, (SELECT id FROM artists WHERE name = 'Nina Vale'), 'primary'::credit_role "
                "FROM generate_series(1, %(owned)s) g "
                "UNION ALL SELECT md5('theirs' || a || '-' || g)::uuid, md5('you' || a)::uuid, 'primary' "
                "FROM generate_series(1, %(you)s) a, generate_series(1, 60) g", sizes)
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, track_number, duration_seconds) "
                "SELECT md5('mine' || g)::uuid, (SELECT min(id) FROM album_variants), '/lib/many/' || g || '.flac', 'FLAC', g, 200 "
                "FROM generate_series(1, %(owned)s) g", sizes)
    cur.execute("INSERT INTO albums (id, title, title_latin) "
                "SELECT md5('shelf' || g)::uuid, 'Slow Shelf ' || g, 'slow shelf ' || g FROM generate_series(1, %(owned)s) g "
                "UNION ALL SELECT md5('volume' || g)::uuid, 'Pages for ' || g, 'pages for ' || g FROM generate_series(1, %(you)s) g", sizes)
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) "
                "SELECT md5('shelf' || g)::uuid, (SELECT id FROM artists WHERE name = 'Nina Vale'), 'primary'::credit_role "
                "FROM generate_series(1, %(owned)s) g "
                "UNION ALL SELECT md5('volume' || g)::uuid, md5('you' || g)::uuid, 'primary' FROM generate_series(1, %(you)s) g", sizes)
    cur.execute("INSERT INTO album_genres (album_id, genre_id, source) SELECT md5('shelf' || g)::uuid, "
                "(SELECT id FROM genres WHERE name = %(genre)s), 'musicbrainz' FROM generate_series(1, %(owned)s) g",
                {**sizes, "genre": GENRE})
    cur.execute("INSERT INTO track_credits (track_id, artist_id, role, position, source) "
                "SELECT md5('mine' || g)::uuid, md5('you' || 1 + g %% %(you)s)::uuid, 'composer', 1, 'tag' "
                "FROM generate_series(1, %(owned)s) g", sizes)
    cur.execute("INSERT INTO album_variants (album_id, directory_path) "
                "SELECT md5('shelf' || g)::uuid, '/lib/shelf/' || g FROM generate_series(1, %(owned)s) g", sizes)
    cur.execute("ANALYZE")
    yield conn
    conn.close()


@pytest.mark.parametrize("table, owned", [("tracks", "track"), ("albums", "album")])
def test_what_title_and_artist_share_is_asked_once_whatever_it_is_joined_with(many_named_you, table, owned):
    from sql_queries import OWNED_IDS, Typed
    typed = Typed("for you", "for you", style="psycopg")
    with many_named_you.cursor() as cur:
        cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) SELECT t.id FROM {table} t JOIN ({OWNED_IDS[owned]}) own ON own.id = t.id "
                    f"WHERE {typed.halves(table, 't').retrieve}", typed.params)
        nodes = _nodes(cur.fetchone()[0][0]["Plan"])
    # the one scan for the one word that tells an artist
    assert [n["Actual Loops"] for n in nodes if n.get("Relation Name") == "artists" and n["Alias"].startswith("hn")] == [1]


def _assistants_plan(conn, corpus, *off, **terms):
    import assistant_queries
    asked = []
    assistant_queries.search_tracks(lambda sql, params=None: asked.append((sql, params)) or [], corpus=corpus, **terms)
    with conn.cursor() as cur:
        for way in off:
            cur.execute(f"SET enable_{way} = off")
        cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + asked[-1][0], asked[-1][1])
        plan = cur.fetchone()[0][0]["Plan"]
        cur.execute("RESET ALL")
    return plan


@pytest.mark.parametrize("corpus", ["owned", "all"])
@pytest.mark.parametrize("off", [(), ("hashjoin", "mergejoin")], ids=["the planner's way", "loops alone"])
def test_no_part_of_a_question_is_put_again_for_each_track_he_owns(many_named_you, corpus, off):
    """"for you" looked for the artists who hold a word again beside every
    owned track, 295 s on a library of 38 000, for the planner's guess of
    their number (SEARCH-WORDS-2). It has no such way to take, and where it
    has nothing but loops it loops over what was found."""
    plan = _assistants_plan(many_named_you, corpus, *off, query="for you")
    halves = next(n for n in _nodes(plan) if n.get("Subplan Name") == "CTE hlv")
    assert _most_handled(halves) < OWNED_MANY * NAMED_YOU / 4


@pytest.mark.parametrize("corpus", ["owned", "all"])
@pytest.mark.parametrize("narrowed", [{"album": "slow"}, {"composer": "you"}, {"genre": "chamber"}],
                         ids=["album", "composer", "genre"])
def test_what_narrows_is_not_gone_through_for_each_track_found(many_named_you, corpus, narrowed):
    plan = _assistants_plan(many_named_you, corpus, query="slow", **narrowed)
    assert _most_handled(plan) < OWNED_MANY * NAMED_YOU / 4


@pytest.mark.parametrize("corpus", ["owned", "all"])
def test_the_names_are_read_by_as_many_as_would_read_them_alone(many_named_you, corpus):
    """Beside the asking who is owned the reading of the names weighs nothing
    in the planner's sum, and it gave it to one process: 2.5 s of a "the" among
    what he does not own, where three take 0.3 (SEARCH-WORDS-2)."""
    import assistant_queries
    typed = discovery_typed("the you")
    with many_named_you.cursor() as cur:
        cur.execute("SET parallel_setup_cost = 1")
        cur.execute("SET parallel_tuple_cost = 0")
        cur.execute("SET min_parallel_table_scan_size = 0")
        for match in ("SELECT 1 FROM artists a WHERE " + typed.name("a.name_latin", "a.name").retrieve.replace("%", "%%"),
                      assistant_queries._artist_match(assistant_queries._typed("the you", ""))):
            cur.execute("EXPLAIN (FORMAT JSON) " + re.sub(r"(?<!:):(\w+)", r"%(\1)s", match),
                        {**typed.params, "owned_only": corpus == "owned"})
            assert "Gather" in {n["Node Type"].split(" ")[0] for n in _nodes(cur.fetchone()[0][0]["Plan"])}, match[:20]
        cur.execute("RESET ALL")
