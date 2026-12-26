"""An album is by the same people wherever it is named (TILE-NAME-1, B-674):
its page's header — MusicBrainz's credit with its joins, a composer out as
the page takes him out, without a credit the tracks' one primary artist or
the one on more than half of them, else Various Artists — and every tile,
list and history row, all from one piece of SQL (sql_queries.album_header,
album_artist). Before it a tile named the artist on most tracks: a
compilation that opened as "Various Artists" stood on Home under whoever had
two tracks of it.

Each place that names an album is one test over one library that holds every
kind of credit, owned and not, on a node with MusicBrainz's dump and on one
fed by slices (a phantom's credit is MusicBrainz's kept answer there).

On a real PostgreSQL built from the migrations — the module's scratch
database; the names are made up. Skipped without a cluster."""

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from test_album_credits_db import VA, _derive, _gid, _header, _page, node  # noqa: E402,F401  (its node)

STRAND, MORROW, QUIST, DELLE = _gid(), _gid(), _gid(), _gid()
ONE = [("V. Strand", STRAND, "Vela Strand", "")]
TWO = [("Vela Strand", STRAND, "Vela Strand", " & "), ("Kael Morrow", MORROW, "Kael Morrow", "")]
THREE = [("Vela Strand", STRAND, "Vela Strand", ", "), ("Kael Morrow", MORROW, "Kael Morrow", " & "),
         ("Mara Quist", QUIST, "Mara Quist", "")]
COMPOSED = [("Arvo Delle", DELLE, "Arvo Delle", "; "), ("Mara Quist", QUIST, "Mara Quist", "")]
NOBODY = [("Various Artists", VA, "Various Artists", "")]
WRONG = [("Never Said", _gid(), "Never Said", "")]

BY_ONE = [["Vela Strand"], ["Vela Strand"]]
BY_MANY = [["Vela Strand"], ["Vela Strand"], ["Vela Strand"], ["Tessa Varga"], ["Okkerlund"]]
BY_NOBODY = [["Vela Strand"], ["Vela Strand"], ["Tessa Varga"], ["Okkerlund"]]
BY_QUIST = [["Mara Quist"], ["Mara Quist"]]

# title: (MusicBrainz's credit or None, each track's primary artists, its composer, whom the page names)
OWNED = {
    "Harbour one": (ONE, BY_ONE, None, "V. Strand"),
    "Harbour two": (TWO, BY_ONE, None, "Vela Strand & Kael Morrow"),
    "Harbour three": (THREE, BY_MANY, None, "Vela Strand, Kael Morrow & Mara Quist"),
    "Harbour composed": (COMPOSED, BY_QUIST, "Arvo Delle", "Mara Quist"),
    "Harbour sampler": (NOBODY, BY_MANY, None, "Various Artists"),
    "Harbour mostly": (None, BY_MANY, None, "Vela Strand"),
    "Harbour loose": (None, BY_NOBODY, None, "Various Artists"),
}
NOT_OWNED = {
    "Harbour afar two": (TWO, BY_ONE, None, "Vela Strand & Kael Morrow"),
    "Harbour afar composed": (COMPOSED, BY_QUIST, "Arvo Delle", "Mara Quist"),
    "Harbour afar sampler": (NOBODY, BY_MANY, None, "Various Artists"),
    "Harbour afar mostly": (None, BY_MANY, None, "Vela Strand"),
    "Harbour afar loose": (None, BY_NOBODY, None, "Various Artists"),
}
NAMES = {title: case[3] for title, case in {**OWNED, **NOT_OWNED}.items()}
HIS_NAMES = {title: case[3] for title, case in OWNED.items()}


def _answered(node, rg: str, credit: list) -> None:
    """MusicBrainz's kept answer for a group, as a node with no dump holds it."""
    node.cur.execute("INSERT INTO mbws_answers (kind, mbid, status, target) "
                     "VALUES ('release_group', %s, 'found', %s)", (rg, rg))
    for pos, (name, gid, mb_name, join) in enumerate(credit):
        node.cur.execute("INSERT INTO mbws_credits (owner_kind, owner, position, artist, artist_name, "
                         "credited_as, join_phrase) VALUES ('release_group', %s, %s, %s, %s, %s, %s)",
                         (rg, pos, gid, mb_name, name, join))


@pytest.fixture(params=["dump", "slices"])
def shelf(node, request, monkeypatch):  # noqa: F811
    """The library of the cases: `ids`, {title: album id}; `tracks`, {title:
    [track ids]}. A phantom's credit stands where this node reads one, and a
    wrong one where it must not."""
    from routers import home
    node.cur.execute("TRUNCATE listening_sessions, listening_history, seed_picks CASCADE")
    for name, mbid in (("Vela Strand", STRAND), ("Mara Quist", QUIST), ("Arvo Delle", DELLE)):
        node.artist(name, mbid, bound=True)
    dump = request.param == "dump"
    ids, tracks = {}, {}
    for title, (credit, primaries, composer, _name) in {**OWNED, **NOT_OWNED}.items():
        owned = title in OWNED
        rg = None
        if credit:
            rg = node.group(title, credit if owned or dump else WRONG)
            if not owned:
                _answered(node, rg, WRONG if dump else credit)
        ids[title], tracks[title] = node.album(
            title, [(f"{title} {n}", names, [], [composer] if composer else [])
                    for n, names in enumerate(primaries, 1)], rg, owned=owned)
    _derive(*(ids[t] for t in OWNED))
    node.dump(dump)
    yield SimpleNamespace(node=node, cur=node.cur, ids=ids, tracks=tracks, home=home, patch=monkeypatch)


def _by_title(rows: list, title: str = "title") -> dict:
    assert len(rows) == len({r[title] for r in rows})
    return {r[title]: r["artist"] for r in rows}


# ─── the places, each {title: whom it says the album is by} ──────────────

def _recommendations(shelf) -> dict:
    from routers.settings import phantoms_shown
    shelf.patch.setattr(shelf.home._ranking, "_said",
                        (phantoms_shown("recommendations"), list(shelf.ids.values())))
    return _by_title(shelf.home.get_recommendations(limit=len(shelf.ids))["albums"])


def _new_in_my_collection(shelf) -> dict:
    return _by_title(shelf.home.get_new_in_library(limit=50, before=None, before_arrived=None,
                                                   before_id=None)["albums"])


def _shuffle(shelf) -> dict:
    from routers.discovery import shuffle_albums
    return _by_title(shuffle_albums(limit=48, seed=7, offset=0)["albums"])


def _similar_albums_and_the_assistants_cards(shelf) -> dict:
    from entity_hydration import hydrate_albums
    return _by_title(hydrate_albums(list(shelf.ids.values())), "album")


def _search(shelf) -> dict:
    from routers.discovery import run_search
    shelf.cur.execute("UPDATE albums SET title_latin = lower(title)")
    return _by_title(run_search("album", q="Harbour", limit=50, corpus="all")["results"], "album")


def _editions_page(shelf) -> dict:
    from routers.release_groups import get_release_group
    return {t: _header(get_release_group(shelf.ids[t])) for t in OWNED}


def _session(shelf, title: str, subtitle: str = None, minute: int = 0) -> str:
    """A listen of the album, archived; or still the live one, where it has
    no line yet."""
    sid = str(uuid.uuid4())
    shelf.cur.execute(
        "INSERT INTO listening_sessions (id, origin, title, subtitle, origin_album_id, track_count, "
        "started_at, ended_at) VALUES (%(id)s, 'album', %(t)s, %(s)s, %(a)s, %(n)s, "
        "now() - make_interval(mins => %(m)s), "
        "CASE WHEN %(s)s::text IS NOT NULL THEN now() - make_interval(mins => %(m)s - 1) END)",
        {"id": sid, "t": title, "s": subtitle, "a": shelf.ids[title], "n": len(shelf.tracks[title]),
         "m": 2 * minute + 2})
    if subtitle is not None:
        for pos, track in enumerate(shelf.tracks[title]):
            shelf.cur.execute("INSERT INTO session_tracks (session_id, position, track_id, album_id) "
                              "VALUES (%s, %s, %s, %s)", (sid, pos, track, shelf.ids[title]))
    return sid


def _the_card_a_listen_leaves(shelf) -> dict:
    from playback import sessions
    out = {}
    for title, album in shelf.ids.items():
        sid = _session(shelf, title)
        sessions._archive_and_open_session([(t, None, album) for t in shelf.tracks[title]],
                                           "mix", None, None, None, open_new=False, target=sid)
        shelf.cur.execute("SELECT title, subtitle FROM listening_sessions WHERE id = %s", (sid,))
        stored = shelf.cur.fetchone()
        out[stored[0]] = stored[1]
    return out


def _listening_history(shelf) -> dict:
    """The cards archived under another name: what MusicBrainz credits came
    after the listen."""
    for n, title in enumerate(shelf.ids):
        _session(shelf, title, "Whoever it said then", n)
    cards = shelf.home.get_listening_history(limit=30, before=None, before_id=None)["sessions"]
    return {c["title"]: c["subtitle"] for c in cards}


def _a_sessions_page(shelf) -> dict:
    out = {}
    for n, title in enumerate(shelf.ids):
        page = shelf.home.get_listening_session(_session(shelf, title, "Whoever it said then", n))
        assert list(page["credits"]) == [shelf.ids[title]]
        out[title] = _header({"credit": page["credits"][shelf.ids[title]]})
        assert page["subtitle"] == out[title]
    return out


def _what_a_play_answers(shelf) -> dict:
    from routers import player
    shelf.patch.setattr(player, "manager", SimpleNamespace(
        queue=None, replace_queue=lambda items, **_kw: (len(items), 1)))
    shelf.patch.setattr(player, "_ensure_streaming_ready", lambda: None)
    shelf.patch.setattr(player, "_known_unstreamable", lambda queries: {})
    out = {t: player.play_album(player.PlayAlbumRequest(album_id=a))["artist"] for t, a in shelf.ids.items()}
    # an album not owned that nothing streams here: the queue as it was, the answer names it too
    shelf.patch.setattr(player, "_known_unstreamable",
                        lambda queries: {q.track_id: "not_found" for q in queries})
    for t in NOT_OWNED:
        assert player.play_album(player.PlayAlbumRequest(album_id=shelf.ids[t]))["artist"] == out[t]
    return out


@pytest.mark.parametrize("place, names", [
    (_recommendations, NAMES), (_new_in_my_collection, HIS_NAMES), (_shuffle, HIS_NAMES),
    (_similar_albums_and_the_assistants_cards, NAMES), (_search, NAMES), (_editions_page, HIS_NAMES),
    (_the_card_a_listen_leaves, NAMES), (_listening_history, NAMES), (_a_sessions_page, NAMES),
    (_what_a_play_answers, NAMES),
], ids=lambda v: v.__name__.strip("_") if callable(v) else "")
def test_a_place_names_whom_the_albums_page_does(shelf, place, names):
    assert place(shelf) == names
    assert {t: _header(_page(shelf.ids[t])) for t in names} == names


# ─── while the dump is loaded anew ───────────────────────────────────────

def _group_scans(shelf) -> list:
    """How often each node that reads mb_release_group ran, the names of
    every album asked for at once."""
    from sql_queries import album_artist
    shelf.cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) SELECT {album_artist('al')} FROM albums al")
    found, nodes = [], [shelf.cur.fetchone()[0][0]["Plan"]]
    while nodes:
        n = nodes.pop()
        nodes += n.get("Plans", [])
        if n.get("Relation Name") == "mb_release_group":
            found.append(n["Actual Loops"])
    assert found                                         # the plan names the table, run or not
    return found


@pytest.mark.parametrize("shelf", ["dump"], indirect=True)
def test_no_name_scans_the_groups_while_their_index_is_built(shelf):
    """A load puts a new mb_release_group in place and builds its index on
    gid after: an album not owned is by its own primary artist meanwhile, on
    its page as on every tile, and by the credit again once the index is
    there. An owned album's credit is its own."""
    from sql_queries import RELEASE_GROUP_INDEX
    for title, name, mbid in (("Harbour afar two", "Vela Strand", STRAND), ("Harbour afar two", "Kael Morrow", MORROW),
                              ("Harbour afar sampler", "Various Artists", VA)):
        shelf.cur.execute("INSERT INTO album_artists (album_id, artist_id, role, mbid) VALUES (%s, %s, 'primary', %s)",
                          (shelf.ids[title], shelf.node.artist(name), mbid))
    shelf.cur.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'mb_release_group' AND indexname = %s",
                      (RELEASE_GROUP_INDEX,))
    [index] = shelf.cur.fetchone()
    assert index.endswith("USING btree (gid)")
    assert min(_group_scans(shelf)) > 0
    shelf.cur.execute(f"DROP INDEX {RELEASE_GROUP_INDEX}")
    try:
        assert set(_group_scans(shelf)) == {0}
        meanwhile = {**NAMES, "Harbour afar two": "Kael Morrow"}
        assert _similar_albums_and_the_assistants_cards(shelf) == meanwhile
        pages = {t: _page(a) for t, a in shelf.ids.items()}
        assert {t: _header(p) for t, p in pages.items()} == meanwhile
        assert pages["Harbour afar two"]["credit"][0]["id"] == shelf.node.artist("Kael Morrow")
        assert pages["Harbour afar sampler"]["credit"][0]["id"] is None
    finally:
        shelf.cur.execute(index)
    assert _similar_albums_and_the_assistants_cards(shelf) == NAMES
    assert {t: _header(_page(a)) for t, a in shelf.ids.items()} == NAMES


def test_the_header_reads_the_rest_of_the_dump_by_keys_a_load_builds_first(shelf):
    """mb_artist_credit_name by its credit and mb_artist by its id: a
    constraint's index stands on the new table before it takes the old one's
    place (dump_common.is_key), so neither is ever read without it."""
    import db_pool
    import dump_common
    with db_pool.get_conn() as conn:
        ddl = dump_common.live_index_ddl(conn, ["mb_artist_credit_name", "mb_artist", "mb_release_group"])
    keys = {(t, d.split("(", 1)[1].split(")", 1)[0]) for t, by in ddl.items() for d in by.values()
            if dump_common.is_key(d)}
    assert {("mb_artist_credit_name", "artist_credit, \"position\""), ("mb_artist", "id")} <= keys
    assert ("mb_release_group", "gid") not in keys       # else the index would need no asking for


# ─── whom a name opens ───────────────────────────────────────────────────

def test_a_name_opens_its_artist_and_nobody_opens_nothing(shelf):
    from entity_hydration import album_headers
    strand, quist = shelf.node.artist("Vela Strand"), shelf.node.artist("Mara Quist")
    said = album_headers(list(shelf.ids.values()))
    ids = {t: [h["id"] for h in said[a]] for t, a in shelf.ids.items()}
    morrow = shelf.node.artist("Kael Morrow")       # made by the derive, no MBID bound: found by his name
    assert ids["Harbour three"] == [strand, morrow, quist]
    assert ids["Harbour afar two"] == [strand, morrow]
    assert ids["Harbour composed"] == ids["Harbour afar composed"] == [quist]
    # Various Artists, credited or said of a list by no one, even where a row
    # of the name stands (a folder's tag made one)
    shelf.node.artist("Various Artists", VA, bound=True)
    said = album_headers(list(shelf.ids.values()))
    for t in ("Harbour sampler", "Harbour loose", "Harbour afar sampler", "Harbour afar loose"):
        assert said[shelf.ids[t]] == [{"id": None, "name": "Various Artists", "join": ""}]


def test_a_session_of_two_albums_says_whom_each_is_by(shelf):
    sid = _session(shelf, "Harbour sampler", "Harbour")
    other = "Harbour afar two"
    shelf.cur.execute("UPDATE listening_sessions SET origin = 'mix', origin_album_id = NULL WHERE id = %s", (sid,))
    shelf.cur.execute("INSERT INTO session_tracks (session_id, position, track_id, album_id) "
                      "VALUES (%s, 90, %s, %s)", (sid, shelf.tracks[other][0], shelf.ids[other]))
    page = shelf.home.get_listening_session(sid)
    assert {a: _header({"credit": c}) for a, c in page["credits"].items()} == {
        shelf.ids["Harbour sampler"]: "Various Artists", shelf.ids[other]: "Vela Strand & Kael Morrow"}
    assert page["subtitle"] == "Harbour"                 # a mix's line is its own


def test_the_card_of_an_album_that_is_gone_keeps_its_line(shelf):
    sid = _session(shelf, "Harbour loose", "Whoever it said then")
    shelf.cur.execute("DELETE FROM albums WHERE id = %s", (shelf.ids["Harbour loose"],))
    [card] = shelf.home.get_listening_history(limit=30, before=None, before_id=None)["sessions"]
    assert (card["title"], card["subtitle"]) == ("Harbour loose", "Whoever it said then")
    page = shelf.home.get_listening_session(sid)
    assert (page["subtitle"], page["credits"]) == ("Whoever it said then", {})


def test_the_two_lists_of_musicbrainzs_nobodies_are_one():
    from canon.match import SPECIAL_PURPOSE_ARTISTS
    from sql_queries import SPECIAL_PURPOSE_MBIDS
    assert SPECIAL_PURPOSE_MBIDS == SPECIAL_PURPOSE_ARTISTS
