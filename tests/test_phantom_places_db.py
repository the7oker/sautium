"""Where music beyond the library shows (PHANTOM-PLACES-1, B-425): one switch
per place (`phantoms.<place>`, routers/settings.py PHANTOM_PLACES), each on by
default, each AND Discover new (`discovery.phantom_layer`) — the one rule,
routers.settings.phantoms_shown. Off, a place lists the owner's own music,
cut before its limit so his own fill it; a page of an artist he does not own
opens whole but for its neighbours. The switches are said on the page's
stream (`phantoms`) at its connect and at every move, and the move of the
Recommendations place is said to the ranking's listener. Against a real
PostgreSQL — a throwaway database built from the migrations; skipped without
a cluster.

The library: two artists he owns (Mine One, Mine Two) and two he does not
(Them One, Them Two), an album each, a phantom album of Mine One's besides
(Mine Rarities), every track analysed at cosine 0.81 to every other, one
genre tagging all four, Last.fm's neighbours of Mine One, a listen of a
track of each first album and two seed picks."""

import asyncio
import itertools
import json
import math
import select
import sys
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")

import psycopg2.pool  # noqa: E402

DIM = 512
_axes = itertools.count(1)


def _vec() -> str:
    v = [0.0] * DIM
    v[0], v[next(_axes)] = 0.9, math.sqrt(1.0 - 0.81)
    return "[" + ",".join(repr(x) for x in v) + "]"


PLACES = ("favourite_artists", "recommendations", "similar_tracks", "similar_artists", "missing_albums",
          "popular_tracks", "similar_albums", "genre_artists", "discovery", "assistant")


@pytest.fixture(scope="module")
def library(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    model = str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap-test', %s)",
                (model, DIM))
    ids = {"tracks": {}}
    for name in ("Mine One", "Mine Two", "Them One", "Them Two"):
        ids[name] = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (ids[name], name))

    def album(title, artist, owned, n):
        album_id = str(uuid.uuid4())
        ids[title] = album_id
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album_id, title))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (album_id, ids[artist]))
        variant = None
        if owned:
            cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) "
                        "RETURNING id", (album_id, f"/lib/{title}"))
            variant = cur.fetchone()[0]
        for k in range(1, n + 1):
            tid = str(uuid.uuid4())
            ids["tracks"][f"{title} {k}"] = tid
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, f"{title} {k}"))
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                        (tid, ids[artist]))
            if owned:
                cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                            "track_number, duration_seconds) VALUES (%s, %s, %s, 'FLAC', %s, 200)",
                            (tid, variant, f"/lib/{title}/{k}.flac", k))
            else:
                cur.execute("INSERT INTO album_tracks (album_id, track_id, position) VALUES (%s, %s, %s)",
                            (album_id, tid, k))
            cur.execute("INSERT INTO embeddings (vector, model_id, track_id, analysis_version) "
                        "VALUES (%s::vector, %s, %s, 2)", (_vec(), model, tid))

    album("Mine LP", "Mine One", True, 4)
    album("Mine Two LP", "Mine Two", True, 3)
    album("Their LP", "Them One", False, 4)
    album("Their Two LP", "Them Two", False, 3)
    album("Mine Rarities", "Mine One", False, 2)
    # a listen of each first album: the seeds of the ranking, and the
    # favourite artists (Them One heard the longer)
    for title, seconds in (("Mine LP 1", 200), ("Their LP 1", 400)):
        cur.execute("INSERT INTO listening_history (track_id, started_at, duration_listened, completed) "
                    "VALUES (%s, now() - interval '1 hour', %s, TRUE)", (ids["tracks"][title], seconds))
    # ListenBrainz's counts rank the artists' popular tracks: Mine One's
    # rarity above his own four, its second below them
    for title, listens in (("Mine Rarities 1", 1000), ("Mine Rarities 2", 1), ("Mine LP 1", 13),
                           ("Mine LP 2", 12), ("Mine LP 3", 11), ("Mine LP 4", 10), ("Their LP 1", 9),
                           ("Their LP 2", 8), ("Their LP 3", 7), ("Their LP 4", 6)):
        recording = str(uuid.uuid4())
        cur.execute("INSERT INTO track_mbids (recording_mbid, track_id) VALUES (%s, %s)",
                    (recording, ids["tracks"][title]))
        cur.execute("INSERT INTO lb_recording (recording_mbid, listen_count, user_count, dump_version) "
                    "VALUES (%s, %s, 1, '20261201-000000')", (recording, listens))
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1), (%s, 1, 2)",
                (ids["Their Two LP"], ids["Mine Two LP"]))
    ids["genre"] = str(uuid.uuid4())
    tag = str(uuid.uuid4())
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'Ambient')", (ids["genre"],))
    cur.execute("INSERT INTO tags (id, name) VALUES (%s, 'Ambient')", (tag,))
    for name in ("Mine One", "Mine Two", "Them One", "Them Two"):
        cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) VALUES (%s, %s, 50, 'lastfm')",
                    (ids[name], tag))
    for other, score in (("Them One", 0.9), ("Mine Two", 0.5)):
        cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                    "VALUES (%s, %s, %s, 'lastfm')", (ids["Mine One"], ids[other], score))
    conn.close()
    return ids


@pytest.fixture
def node(scratch_dsn, library, monkeypatch):
    """The pool and the sessions on the module's database, every switch at
    its default, the page's stream words recorded."""
    import database
    import db_pool
    from sqlalchemy.orm import sessionmaker
    from routers import settings as settings_router
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn, options="-c timezone=UTC")
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'phantoms.%%' "
                    "OR key IN ('discovery.phantom_layer', 'radio.streamed')")
    told: list = []
    monkeypatch.setattr(settings_router, "_tell_library_streams", told.append)
    from streaming import service as streaming_service
    from canon import scrobbles
    monkeypatch.setattr(streaming_service, "follow_switch", lambda settings: None)
    monkeypatch.setattr(scrobbles, "wake", lambda: None)
    import seed_import
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    yield types.SimpleNamespace(conn=conn, ids=library, told=told, s=settings_router, dsn=scratch_dsn)
    conn.close()
    pool.closeall()
    engine.dispose()


def _put(node, **prefs):
    return node.s.put_phantom_prefs(node.s.PhantomPrefs(**prefs))


def _off(node, *places):
    _put(node, places={p: False for p in places})


# -- the switches --------------------------------------------------------------


def test_every_place_is_on_by_default_and_discover_new_off_hides_every_one(node):
    said = node.s.phantom_places()
    assert set(node.s.PHANTOM_PLACES) == set(PLACES)
    assert said["enabled"] is True and said["places"] == said["shown"] == {p: True for p in PLACES}
    _put(node, enabled=False)
    said = node.s.phantom_places()
    assert said["places"] == {p: True for p in PLACES}            # each wish kept
    assert said["shown"] == {p: False for p in PLACES}
    assert not any(node.s.phantoms_shown(p) for p in PLACES)
    # the screen's read carries the switches beside its figures
    section = node.s.get_phantom_state()
    assert section["places"] == said["places"] and section["shown"] == said["shown"]


def test_a_place_is_its_own_key_and_an_unknown_place_is_refused(node):
    from pydantic import ValidationError
    _off(node, "genre_artists")
    with node.conn.cursor() as cur:
        cur.execute("SELECT key, value FROM user_settings WHERE key LIKE 'phantoms.%%'")
        assert cur.fetchall() == [("phantoms.genre_artists", False)]
    assert node.s.phantom_places()["shown"]["genre_artists"] is False
    assert node.s.phantom_places()["shown"]["similar_albums"] is True
    with pytest.raises(ValidationError):
        node.s.PhantomPrefs(places={"nowhere": False})
    assert node.s.get_phantom_places() == node.s.phantom_places()


def test_the_switches_travel_with_the_persons_settings():
    import life_merge
    from desktop import node_backup
    from routers.settings import _DEFAULTS
    keys = {f"phantoms.{p}" for p in PLACES}
    assert keys == {k for k in _DEFAULTS if k.startswith("phantoms.")}
    assert keys <= life_merge.SETTINGS_ALLOWLIST and keys <= node_backup.PERSON_SETTINGS


def test_a_move_is_said_on_the_pages_stream_and_at_its_connect(node, monkeypatch):
    s = node.s
    said = lambda: [w for w in node.told if w == "phantoms"]     # a count's end wakes the pages besides
    _off(node, "popular_tracks")
    assert said() == ["phantoms"] and s._phantoms_said == s.phantom_places()
    _off(node, "popular_tracks")                                  # nothing moved: nothing said
    assert said() == ["phantoms"]
    _put(node, radio_streamed=True)                               # radio's default is off
    assert said() == ["phantoms", "phantoms"] and s._phantoms_said["radio_streamed"] is True
    stream = s._LibraryStream(asyncio.new_event_loop())
    stream.take()
    stream._owe("phantoms")
    assert s.library_owed_words(stream) == [("phantoms", s.phantom_places())]
    monkeypatch.setattr(s, "_guidance_word", lambda stream: None)
    monkeypatch.setattr(s._guidance, "said", {"seq": 1})
    words = dict(asyncio.run(s.library_connect_words(types.SimpleNamespace(id="ab12"))))
    assert words["phantoms"] == s.phantom_places()
    assert words["phantoms"]["places"]["popular_tracks"] is False


def test_the_recommendations_place_moving_is_said_to_the_rankings_listener(node):
    from routers import home
    listener = psycopg2.connect(node.dsn)
    listener.autocommit = True
    with listener.cursor() as cur:
        cur.execute(f"LISTEN {home.PLACE_CHANNEL}")

    def heard() -> int:
        n = 0
        while select.select([listener], [], [], 0.5) != ([], [], []):
            listener.poll()
            n += len(listener.notifies)
            listener.notifies.clear()
        return n
    try:
        _off(node, "similar_tracks")
        assert heard() == 0
        _off(node, "recommendations")
        assert heard() == 1
        _put(node, enabled=False)                                  # off already: no move
        assert heard() == 0
        _put(node, enabled=True)
        _put(node, places={"recommendations": True})
        assert heard() == 1
        _put(node, enabled=False)
        assert heard() == 1
    finally:
        listener.close()


# -- Home ------------------------------------------------------------------------


def test_favourite_artists_keep_to_the_library_and_fill_from_it(node):
    from routers import home
    names = lambda: [a["name"] for a in home.get_favourite_artists(limit=10)["artists"]]
    # heard, by weight; then the seed picks' artists not heard
    assert names() == ["Them One", "Mine One", "Them Two", "Mine Two"]
    _off(node, "favourite_artists")
    assert names() == ["Mine One", "Mine Two"]
    _put(node, places={"favourite_artists": True}, enabled=False)
    assert names() == ["Mine One", "Mine Two"]


def test_the_recommendations_ranking_and_its_fill_keep_to_the_library(node):
    from routers import home
    ids = node.ids
    # the albums heard leave the shelf: the never-played ones are its candidates
    assert set(home._rank_recommendations(True)) == {ids["Mine Two LP"], ids["Their Two LP"],
                                                     ids["Mine Rarities"]}
    assert home._rank_recommendations(False) == [ids["Mine Two LP"]]
    assert {a["id"] for a in home._seed_fill(5, set(), phantoms=True)} == {ids["Their Two LP"], ids["Mine Two LP"]}
    assert [a["id"] for a in home._seed_fill(5, set(), phantoms=False)] == [ids["Mine Two LP"]]
    ranking = home._Ranking()
    _off(node, "recommendations")
    ranking.rebuild()
    assert ranking.album_ids(False) == [ids["Mine Two LP"]]


def _plan_nodes(plan: dict, path=()):
    yield plan, path
    for child in plan.get("Plans", ()):
        yield from _plan_nodes(child, path + (plan,))


def test_a_vector_place_off_keeps_its_gate_inside_the_knn(node, monkeypatch):
    """The planner takes the exact scan on a table this small; held to the
    index, the owner's gate of the Recommendations ranking and of the album
    page's candidates sits between the HNSW scan and the kNN's LIMIT — a
    filter of the scan, or a join under the LIMIT — and the iterative scan
    walks on past the rows it refuses (OWNED-KNN-1's shape)."""
    import album_similarity
    from routers import home
    said = {}

    class Recorder:
        def execute(self, sql, params):
            said["similar"] = (sql, params)

        def fetchall(self):
            return []
    album_similarity._candidate_albums(Recorder(), node.ids["Mine LP"], False)
    monkeypatch.setattr(home, "db_query_with_ef_search",
                        lambda sql, params, ef_search: said.setdefault("ranking", (sql, params)) and [])
    home._rank_recommendations(False)
    held = psycopg2.connect(node.dsn)
    try:
        for name, (sql, params) in said.items():
            with held.cursor() as cur:
                cur.execute("SET LOCAL enable_seqscan = off")
                cur.execute("SET LOCAL enable_sort = off")
                cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                cur.execute("EXPLAIN (FORMAT JSON) " + sql, params)
                plan = cur.fetchone()[0][0]["Plan"]
            held.rollback()
            scans = [(n, p) for n, p in _plan_nodes(plan) if n.get("Index Name") == "idx_embeddings_vector"]
            assert scans, (name, json.dumps(plan)[:2000])
            for scan, path in scans:
                below_limit = []
                for ancestor in reversed(path):
                    if ancestor["Node Type"] == "Limit":
                        break
                    below_limit.append(ancestor)
                assert scan.get("Filter") or any("Join Type" in a for a in below_limit), name
    finally:
        held.close()


# -- Now Playing, the album page ---------------------------------------------------


def test_now_playings_similar_off_asks_the_tracks_that_open_here(node, monkeypatch):
    from routers import player
    asked = []
    monkeypatch.setattr(player.track_similarity, "similar_tracks",
                        lambda seed, limit=20, served=None, **kw: asked.append(served) or [])
    seed = node.ids["tracks"]["Mine LP 1"]
    player.similar_tracks(seed, limit=7)
    _off(node, "similar_tracks")
    player.similar_tracks(seed, limit=7)
    assert asked == [None, True]


def test_similar_albums_off_are_his_albums_alone(node):
    from routers import albums
    ids = node.ids
    titles = {v: k for k, v in ids.items() if isinstance(v, str)}
    similar = lambda: {titles[r["album_id"]] for r in albums.get_similar_albums(
        ids["Mine LP"], limit=10, min_similarity=0.0, exclude_same_artist=False)["results"]}
    assert similar() == {"Mine Two LP", "Their LP", "Their Two LP", "Mine Rarities"}
    _off(node, "similar_albums")
    assert similar() == {"Mine Two LP"}
    # a page of an album he does not own: its neighbours follow the switch too
    assert {titles[r["album_id"]] for r in albums.get_similar_albums(
        ids["Their LP"], limit=10, min_similarity=0.0, exclude_same_artist=False)["results"]} \
        == {"Mine LP", "Mine Two LP"}


# -- the artist page, the genre page -------------------------------------------------


def _artist(node, name):
    from routers import artists
    return artists.get_artist(node.ids[name], sort="release_year", mbid=None)


def test_his_artists_page_keeps_each_place_to_the_library_alone(node):
    page = _artist(node, "Mine One")
    assert [t["name"] for t in page["similar_artists"]] == ["Them One", "Mine Two"]
    assert [a["title"] for a in page["new_albums"]] == ["Mine Rarities"]
    assert {t["title"] for t in page["popular_tracks"]} == {"Mine Rarities 1", *(f"Mine LP {k}" for k in range(1, 5))}
    _off(node, "similar_artists")
    page = _artist(node, "Mine One")
    assert [t["name"] for t in page["similar_artists"]] == ["Mine Two"]
    assert [a["title"] for a in page["new_albums"]] == ["Mine Rarities"]      # its own switch
    _off(node, "missing_albums", "popular_tracks")
    page = _artist(node, "Mine One")
    assert page["new_albums"] == [] and page["new_albums_stale"] is False
    assert page["discography_pending"] is False
    assert {t["title"] for t in page["popular_tracks"]} == {f"Mine LP {k}" for k in range(1, 5)}


def test_a_page_he_does_not_own_opens_whole_but_for_its_neighbours(node):
    _put(node, enabled=False)
    page = _artist(node, "Them One")
    assert {t["title"] for t in page["popular_tracks"]} == {f"Their LP {k}" for k in range(1, 5)}
    assert [a["title"] for a in page["new_albums"]] == ["Their LP"]
    assert [t["name"] for t in page["similar_artists"]] == ["Mine One"]       # Last.fm's edge, his


def test_the_discography_sync_of_his_artist_answers_no_shelf_while_kept_to_the_library(node, monkeypatch):
    from routers import artists
    monkeypatch.setattr(artists, "sync_artist_discography",
                        lambda *a, **k: pytest.fail("a shelf the page does not draw was fetched"))
    _off(node, "missing_albums")
    out = artists.sync_discography(node.ids["Mine One"], sort="release_year")
    assert out["new_albums"] == [] and out["synced"] is False


def test_the_genre_page_lists_his_artists_alone_and_counts_what_it_lists(node):
    from routers import genres
    names = lambda: {a["name"]: a["is_owned"] for a in genres.get_genre(node.ids["genre"])["artists"]}
    assert names() == {"Mine One": True, "Mine Two": True, "Them One": False, "Them Two": False}
    _off(node, "genre_artists")
    assert names() == {"Mine One": True, "Mine Two": True}
    assert genres.get_genre(node.ids["genre"])["artist_count"] == 2


# -- Discovery, the assistant -------------------------------------------------------


def test_discovery_off_searches_the_library_and_offers_no_musicbrainz(node, monkeypatch):
    from fastapi import HTTPException
    import mb_discovery
    from routers import discovery
    monkeypatch.setattr(mb_discovery, "state", lambda: {"available": True, "remote": False, "state": "local"})
    assert discovery._corpus("discovery", None) == "all"
    assert discovery._corpus("discovery", "phantom") == "phantom"
    assert discovery.mb_status("discovery")["offered"] is True
    _off(node, "discovery")
    assert discovery._corpus("discovery", None) == "owned"
    assert discovery._corpus("discovery", "phantom") == "owned"            # narrowed, never widened
    assert discovery._corpus("assistant", None) == "all"                   # each place its own
    assert discovery.mb_status("discovery") == {"available": True, "remote": False, "state": "local",
                                                "offered": False}
    for refused in (lambda: discovery.mb_search(q="them", limit=5, place="discovery"),
                    lambda: discovery.mb_mint({"artist_gid": str(uuid.uuid4())}, place="discovery")):
        with pytest.raises(HTTPException) as e:
            refused()
        assert e.value.status_code == 409 and "Beyond your library" in e.value.detail
    found = {r["artist"] for r in discovery.run_search(q="them", target="artist", limit=20)["results"]}
    assert "Them One" not in found
    found = {r["artist"] for r in discovery.run_search(q="them", target="artist", limit=20,
                                                         place="assistant")["results"]}
    assert "Them One" in found


def test_the_assistant_off_is_kept_to_his_library(node, monkeypatch):
    import assistant_prompt
    import assistant_queries as aq
    from tools import definitions
    assert assistant_prompt._describe_beyond_library().startswith("- NOT-OWNED music is FIRST-CLASS")
    asked = []
    monkeypatch.setattr(aq, "search_tracks", lambda q, **kw: asked.append(kw["corpus"]) or [])
    definitions._h_search_tracks(query="them", corpus="all")
    _off(node, "assistant")
    definitions._h_search_tracks(query="them", corpus="all")
    assert asked == ["all", "owned"]
    rule = assistant_prompt._describe_beyond_library()
    assert rule.startswith("- The user keeps you to HIS OWN LIBRARY") and "kept_to_library" in rule
    prompt = assistant_prompt.get_system_prompt("anthropic")
    assert "{beyond_library}" not in prompt and rule in prompt and "NOT-OWNED music is FIRST-CLASS" not in prompt
