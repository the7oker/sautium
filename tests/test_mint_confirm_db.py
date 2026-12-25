"""A click in Discovery — or the assistant minting a search's top result — on
a node with catalogue slices and no MusicBrainz database mints the artist
only on MusicBrainz's word (backend/mb_discovery.mint): MusicBrainz must know
the MBID, and know it by the name the person clicked or the assistant was
asked for (case, accents and punctuation aside); the artist then carries
MusicBrainz's own name, a merged MBID its target's. A MusicBrainz that does not answer in time is a retry, never a
mint. On a real PostgreSQL built from the migrations, MusicBrainz faked —
skipped without a cluster."""

import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Slice, drain  # noqa: E402

G = "6b2e0000-0000-4000-8000-000000000001"
G_TARGET = "6b2e0000-0000-4000-8000-000000000002"


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    fake = FakeMusicBrainz().install(monkeypatch)
    import mb_answers

    def ask_now(items, priority=mb_answers.PRIORITY_PERSON, timeout=15.0):
        # The consumer's work done in the test's thread: what the waiting
        # click would see answered by the time it looks.
        items = list(items)
        mb_answers.enqueue(items, priority)
        drain()
        return all((a := mb_answers.answer(*i)) is not None and a.fresh for i in items)
    monkeypatch.setattr(mb_answers, "ask_now", ask_now)
    yield conn, fake
    conn.close()
    pool.closeall()
    engine.dispose()


def _slice_artist(conn, gid: str, name: str) -> None:
    with conn.cursor() as cur:
        Slice(cur).artist(gid, name)


def _artists(conn) -> list:
    with conn.cursor() as cur:
        cur.execute("""SELECT a.name, am.mbid::text, am.confidence::text FROM artists a
                         LEFT JOIN artist_mbids am ON am.artist_id = a.id ORDER BY a.name""")
        return cur.fetchall()


def test_a_click_mints_nothing_for_an_mbid_musicbrainz_does_not_know(node):
    conn, fake = node
    _slice_artist(conn, G, "Ghost Act")
    import mb_discovery
    assert mb_discovery.mint(G, artist_name="Ghost Act") == {"status": "unknown_artist"}
    assert _artists(conn) == []
    assert ("artist", G) in fake.asked


def test_a_click_mints_nothing_when_musicbrainz_does_not_know_the_name_shown(node):
    conn, fake = node
    _slice_artist(conn, G, "Sade")
    fake.artist(G, "A Different Artist Altogether")
    import mb_discovery
    assert mb_discovery.mint(G, artist_name="Sade") == {"status": "unknown_artist"}
    assert _artists(conn) == []


def test_a_click_mints_the_artist_under_musicbrainz_s_own_name(node):
    conn, fake = node
    _slice_artist(conn, G, "Sade Adu")
    fake.artist(G, "Sade", aliases=["Sade Adu"])
    import mb_discovery
    out = mb_discovery.mint(G, artist_name="Sade Adu")
    from uuid_utils import artist_uuid
    assert out["artist_id"] == str(artist_uuid("Sade"))
    assert _artists(conn) == [("Sade", G, "user")]


def test_a_merged_mbid_mints_the_artist_it_was_merged_into(node):
    conn, fake = node
    _slice_artist(conn, G, "Sade")
    fake.artist(G_TARGET, "Sade")
    fake.merge("artist", G, G_TARGET)
    import mb_discovery
    mb_discovery.mint(G, artist_name="Sade")
    assert _artists(conn) == [("Sade", G_TARGET, "user")]


def test_the_assistant_mints_a_top_result_only_under_the_name_it_was_asked_for(node):
    conn, fake = node
    _slice_artist(conn, G, "Radiohead")
    fake.artist(G, "Radiohead", aliases=["On a Friday"])
    import mb_discovery
    assert mb_discovery.mint(G, artist_name="Radiohead",
                             asked_name="Radiohedd") == {"status": "unknown_artist"}
    assert _artists(conn) == []
    mb_discovery.mint(G, artist_name="Radiohead", asked_name="on a friday")
    assert _artists(conn) == [("Radiohead", G, "user")]


def test_the_assistant_asked_for_a_name_without_its_marks_mints_the_artist(node):
    conn, fake = node
    _slice_artist(conn, G, "Björk")
    fake.artist(G, "Björk")
    import mb_discovery
    mb_discovery.mint(G, artist_name="Björk", asked_name="Bjork")
    assert _artists(conn) == [("Björk", G, "user")]


def test_a_name_is_matched_folded_as_identities_fold_and_unaccented():
    import mb_discovery
    bjork = {"name": "Björk", "aliases": [{"name": "Bjork Gudmundsdottir"}]}
    guns = {"name": "Guns N’ Roses", "aliases": []}
    sigur = {"name": "Sigur Rós", "aliases": []}
    assert mb_discovery._names_artist("Bjork", bjork)
    assert mb_discovery._names_artist("bjork  gudmundsdottir", bjork)
    assert mb_discovery._names_artist("Guns N Roses", guns)
    assert mb_discovery._names_artist("guns n' roses", guns)
    assert mb_discovery._names_artist("SIGUR ROS", sigur)
    assert not mb_discovery._names_artist("Bork", bjork)
    assert not mb_discovery._names_artist("Guns and Roses", guns)
    assert not mb_discovery._names_artist("", bjork)


def test_a_click_musicbrainz_does_not_answer_in_time_is_a_retry_not_a_mint(node):
    conn, fake = node
    _slice_artist(conn, G, "Sade")
    fake.down = True
    import mb_discovery
    out = mb_discovery.mint(G, artist_name="Sade")
    assert out["status"] == "rate_limited" and out["retry_after"] > 0
    assert _artists(conn) == []


@pytest.mark.parametrize("wait", [None, 40])
def test_an_artist_no_node_gave_the_rows_of_is_a_retry_not_unknown(node, monkeypatch, wait):
    """A search on another node showed the artist a moment ago; none that was
    asked for the rows gave them. That says nothing of the artist."""
    conn, _fake = node
    import mb_discovery
    monkeypatch.setattr(mb_discovery, "remote_sources", lambda kind=None: [{"url": "", "kind": "dump", "node": ""}])
    monkeypatch.setattr(mb_discovery, "_fetch_remote_slice", lambda name: {"ok": False, "retry_after": wait})
    assert mb_discovery.mint(G, artist_name="Sade", asked_name="Sade") == {
        "status": "rate_limited", "retry_after": wait}
    assert _artists(conn) == []


def _a_guest(conn, fake, monkeypatch, gives: bool = True) -> list:
    """The artist G is here as a guest on another's record alone; a peer holds
    his own slice, and `gives` it or not. Returns the names it is asked for."""
    import mb_discovery
    songs = [(f"Song {w}", 200) for w in ("ash", "bay", "cob", "dew", "elm")]
    host = "6b2e0000-0000-4000-8000-000000000003"
    with conn.cursor() as cur:
        cur.execute("TRUNCATE mb_slice_fetches, albums, artists CASCADE")
        s = Slice(cur)
        mb_fakes.record(s, s.credit((s.artist(host, "Queen"), "Queen"), (s.artist(G, "David Bowie"), "David Bowie")),
                        "Under Pressure", [("Under Pressure", 248)], primary="Single")
        cur.execute("INSERT INTO mb_slice_fetches (name_key, dump_version, matched_ids) VALUES ('queen', 'v', 1)")
    cr = mb_fakes.credit(("David Bowie", G))
    fake.artist(G, "David Bowie")
    group = fake.release_group(mb_fakes.gid("group Low"), "Low", cr, first_release_date="1977")
    fake.release(mb_fakes.gid("release Low"), "Low", group, cr,
                 [{"title": t, "length": n * 1000, "recording": mb_fakes.gid(f"Low/{t}")} for t, n in songs])
    asked = []

    def fetch(name):
        asked.append(name)
        if not gives:
            return {"ok": False, "retry_after": None}
        with conn.cursor() as cur:
            s = Slice(cur)
            cur.execute("SELECT id FROM mb_artist WHERE gid = %s", (G,))
            mb_fakes.record(s, s.credit((cur.fetchone()[0], "David Bowie")), "Low", songs, key="Low")
            cur.execute("INSERT INTO mb_slice_fetches (name_key, dump_version, matched_ids) "
                        "VALUES (lower(%s), 'v', 1)", (name,))
        return {"ok": True}
    monkeypatch.setattr(mb_discovery, "remote_sources", lambda kind=None: [{"url": "", "kind": "dump", "node": ""}])
    monkeypatch.setattr(mb_discovery, "_fetch_remote_slice", fetch)
    return asked


def test_a_click_on_an_artist_here_only_as_a_guest_asks_for_his_own_slice(node, monkeypatch):
    conn, fake = node
    import mb_discovery
    asked = _a_guest(conn, fake, monkeypatch)
    out = mb_discovery.mint(G, artist_name="David Bowie")
    assert asked == ["David Bowie"]
    while out["status"] == "waiting" and drain():
        out = mb_discovery.mint(G, artist_name="David Bowie")
    assert (out["status"], asked) == ("success", ["David Bowie"])
    with conn.cursor() as cur:
        cur.execute("SELECT title FROM albums")
        assert cur.fetchall() == [("Low",)]


def test_a_click_opens_the_page_of_a_guest_whose_slice_no_node_gives(node, monkeypatch):
    conn, fake = node
    import mb_discovery
    asked = _a_guest(conn, fake, monkeypatch, gives=False)
    out = mb_discovery.mint(G, artist_name="David Bowie")
    assert asked == ["David Bowie"] and out["status"] == "no_source" and out["artist_id"]
    with conn.cursor() as cur:
        assert "david bowie" in _pool(cur)


def _page(artist_id: str) -> tuple:
    from routers.artists import get_artist
    page = get_artist(artist_id, sort="release_year", mbid=None)
    return page["discography_pending"], [a["title"] for a in page["new_albums"]]


def test_an_opened_page_waits_for_musicbrainz_and_is_told_the_end(node, monkeypatch):
    """The slice is here and MusicBrainz is asked about each album: the page
    says its albums are on their way, and the answers bring them and the word
    to the page at once — not at the bulk step's turn, which takes every
    canonized artist in its own order and waits for the music."""
    import background_enrichment
    import mb_answers
    import mb_discovery
    import routers.artists as artists
    conn, fake = node
    monkeypatch.chdir(REPO / "backend")
    import main
    steps, told = [], threading.Event()
    ids = []
    monkeypatch.setattr(background_enrichment, "wake_db_steps", steps.append)
    monkeypatch.setattr(mb_answers, "_wakers", {"discography": main._wake_shelves})
    monkeypatch.setattr(artists, "wake_artist_clients", lambda said: (ids.extend(said), told.set()))
    _a_guest(conn, fake, monkeypatch)
    out = mb_discovery.mint(G, artist_name="David Bowie")

    assert out["status"] == "waiting"
    assert _page(out["artist_id"]) == ("musicbrainz", [])
    for _ in range(4):                 # his list, then the release of his album
        drain()
        if told.wait(5):
            break
    assert ids == [out["artist_id"]] and steps == []
    assert _page(out["artist_id"]) == (None, ["Low"])


def test_an_ask_that_derives_nothing_says_no_word_to_the_page_that_asked(node, monkeypatch):
    """The page asks again at every word of his while his albums wait: a run
    that ends where it began is no end to tell it."""
    import routers.artists as artists
    conn, _fake = node
    said = []
    monkeypatch.setattr(artists, "wake_artist_clients", said.extend)
    aid = "6b2e0000-0000-4000-8000-000000000009"
    with conn.cursor() as cur:
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Nobody Asked For')", (aid,))
    assert artists.sync_discography(aid, sort="release_year")["status"] == "not_canonized"
    with conn.cursor() as cur:
        cur.execute("INSERT INTO artist_mbids (artist_id, mbid, confidence) VALUES (%s, %s, 'name_exact')", (aid, G))
    assert artists.sync_discography(aid, sort="release_year")["status"] == "no_source"
    assert said == []


def test_a_page_no_node_gave_the_slice_of_waits_for_the_network(node, monkeypatch):
    conn, fake = node
    import mb_discovery
    from routers.artists import sync_discography
    _a_guest(conn, fake, monkeypatch, gives=False)
    artist = mb_discovery.mint(G, artist_name="David Bowie")["artist_id"]
    assert _page(artist) == ("network", [])
    assert sync_discography(artist, sort="release_year") == {
        "new_albums": [], "new_albums_sort": "release_year", "synced": False,
        "status": "no_source", "discography_pending": "network"}


def _pool(cur) -> list:
    from desktop.p2p.mb_slice_queries import pending_slice_names
    return pending_slice_names(cur.connection)


@pytest.fixture
def dump(node, monkeypatch):
    """The same node, with the MusicBrainz database."""
    conn, fake = node
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"x\"') "
                    "ON CONFLICT DO NOTHING")
    yield conn, fake


def _records(cur, s, artist: int, name: str, n: int) -> None:
    c = s.credit((artist, name))
    for i in range(n):
        s.release_group(mb_fakes.mbid(), f"{name} {i}", c)


def test_the_assistant_mints_no_neighbour_of_the_name_it_was_asked_for(dump):
    """With the dump too (B-623): the search is fuzzy, and its first result
    for an artist who is not there is somebody else."""
    conn, fake = dump
    import mb_discovery
    with conn.cursor() as cur:
        Slice(cur).artist(G, "Chris Rea", aliases=["Christophér Anton Rea"])
    first = mb_discovery.search("Chris Reed")["artists"][0]
    assert first["name"] == "Chris Rea"
    assert mb_discovery.mint(G, artist_name="Chris Rea", asked_name="Chris Reed") == {"status": "unknown_artist"}
    assert _artists(conn) == []
    assert mb_discovery.mint(G, artist_name="Chris Rea", asked_name="christopher anton rea")["artist_id"]
    assert _artists(conn) == [("Chris Rea", G, "user")]
    assert fake.asked == []


def test_a_clicked_album_is_minted_though_its_tile_shows_its_whole_credit(dump):
    conn, _fake = dump
    import mb_discovery
    with conn.cursor() as cur:
        Slice(cur).artist(G, "Mary Main")
    assert mb_discovery.mint(G, artist_name="Mary Main & John Other")["artist_id"]
    assert _artists(conn) == [("Mary Main", G, "user")]


def test_a_search_shows_the_best_known_of_many_names_that_begin_alike(dump):
    """More names begin with the typed text than are kept: those with the most
    records are, whatever order the rows come in (B-623)."""
    conn, _fake = dump
    import mb_discovery
    with conn.cursor() as cur:
        s = Slice(cur)
        for i in range(60):
            s.artist(mb_fakes.mbid(), f"Radio Station Of The Night {i}")
        best = s.artist(G, "Radiohead")
        _records(cur, s, best, "Radiohead", 5)
        many = s.artist(mb_fakes.mbid(), "Various Compilers")
        c = s.credit((many, "Various Compilers"))
        for i in range(60):
            s.release_group(mb_fakes.mbid(), f"Radio Hits Of The Year {i}", c)
        known = s.release_group(mb_fakes.mbid(), "Radio-Activity", c)
        for i in range(3):
            s.release(mb_fakes.mbid(), "Radio-Activity", known, c, [])
    found = mb_discovery.search("radio", limit=20)
    assert found["artists"][0]["name"] == "Radiohead" and found["artists"][0]["rg_count"] == 5
    assert found["albums"][0]["title"] == "Radio-Activity"


def test_a_typed_percent_is_a_character_not_every_name(dump):
    conn, _fake = dump
    import mb_discovery
    with conn.cursor() as cur:
        s = Slice(cur)
        for name in ("Alpha", "Beta", "100% Pure", "1000 Pure", "%wave"):
            s.artist(mb_fakes.mbid(), name)
    assert [a["name"] for a in mb_discovery.search("%")["artists"]] == ["%wave"]
    assert mb_discovery.search("_")["artists"] == []
    assert mb_discovery.search("100% P")["artists"][0]["name"] == "100% Pure"
    assert mb_discovery.search("\\")["artists"] == []
