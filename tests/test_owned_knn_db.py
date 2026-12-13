"""An owned-only vector search keeps the owned matches however many imported
vectors lie nearer the query (OWNED-KNN-1, B-421), on a real database.

The Discovery engine's knn branches — sound's segments, lyrics' chunks, a
seed's track means — took the HNSW's nearest rows (1 000 segments or chunks,
600 means) and only then kept the owned tracks: where imported vectors (phantom
tracks', peers') lie nearer than any owned one, the owned search found none.
The gates and the corpus now filter inside the scan, and pgvector's iterative
scan walks the graph on past the rows they refuse. The CLI's search-text (the
media_files join refuses a phantom after the scan) walks on the same way, and
radio's station of the owner's own tracks (track_similarity's served arm)
already did.

The vectors are made here, on a cap of the sphere within 20° of a unit query
axis e0, in three dimensions (e0..e2): the IMPORTED tracks of a phantom album
spread evenly over it — two segments, two lyric chunks and a mean each — and
the OWNED tracks among them between 16.5° and 19.5°, past more imported rows of
every kind than its knn takes, above every floor. The seed track is owned and
lies on e0. Among the imported rows, not on a rim past them, every owned row
is a neighbour's link: in 500 random dimensions, or on a rim, the farther rows
are every row's last neighbour and no row's link, and no scan of the graph
reaches them, whatever its gate. The points stand apart at half precision, as
lyrics keep them.
Owned 1 and 4 are held as MP3s alone, Owned 2 as a FLAC and an MP3, so the
CLI's --lossless and --lossy refuse owned tracks inside the walk too (B-423).
The encoders answer e0 and no model loads. Skipped without a cluster."""

import json
import math
import re
import sys
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import psycopg2.extras  # noqa: E402
import psycopg2.pool  # noqa: E402

IMPORTED = 1000
AHEAD = (16.5 / 20) ** 2  # the share of an even cap's rows nearer e0 than the first owned row
OWNED = 5
# An owned track's files, lossless and/or lossy (an MP3 in a variant of its
# own); one not named is a FLAC alone
HELD = {"own1": (False,), "own2": (True, False), "own4": (False,)}


def _at(deg: float, turn: float, dim: int) -> str:
    """The unit vector `deg` degrees from e0, turned `turn` radians about it
    in the plane of e1 and e2."""
    a = math.radians(deg)
    return "[" + ",".join([repr(math.cos(a)), repr(math.sin(a) * math.cos(turn)),
                           repr(math.sin(a) * math.sin(turn))] + ["0"] * (dim - 3)) + "]"


def _cap(imported: int, owned: int, dim: int) -> tuple:
    """(the imported rows' vectors, spread evenly over the cap; the owned
    rows', among them past the nearest AHEAD of them)"""
    golden = math.pi * (3 - math.sqrt(5))
    return ([_at(20 * math.sqrt((i + 0.5) / imported), i * golden, dim) for i in range(imported)],
            [_at(16.5 + 3 * k / (owned - 1), 2 * math.pi * k / owned + 0.3, dim)
             for k in range(owned)])


CLAP_Q, LYRICS_Q = _at(0, 0, 512), _at(0, 0, 1024)


@pytest.fixture(scope="module")
def library(scratch_dsn):
    """{"seed": the seed track's id, "owned": {id: title}} — the owned tracks
    a search of e0 must find, the seed apart."""
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    clap, lyr = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap-test', 512), "
                "(%s, 'lyrics-test', 1024)", (clap, lyr))
    mine, theirs = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, release_year) VALUES (%s, 'Mine', 1999), "
                "(%s, 'Theirs', 2020)", (mine, theirs))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/lib/mine') "
                "RETURNING id", (mine,))
    variant = cur.fetchone()[0]
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/lib/mine-mp3') "
                "RETURNING id", (mine,))
    mp3 = cur.fetchone()[0]
    # The owned rows go in after the imported ones, as a library's grow into the
    # graph a network's tracks already fill: the graph's first rows, here on a
    # regular lattice, lose every inbound link to the rows built after them.
    tracks = ([(f"imp{i}", f"Imported {i}", False) for i in range(IMPORTED)]
              + [(f"own{i}", f"Owned {i}", True) for i in range(OWNED)] + [("seed", "Seed", True)])
    ids = {key: str(uuid.uuid4()) for key, _, _ in tracks}
    means = dict(zip(("imp", "own"), _cap(IMPORTED, OWNED, 512)))
    segments = dict(zip(("imp", "own"), _cap(2 * IMPORTED, 2 * OWNED, 512)))
    chunks = dict(zip(("imp", "own"), _cap(2 * IMPORTED, OWNED, 1024)))
    rows = {k: [] for k in ("artists", "tracks", "credits", "files", "listed", "means",
                            "segments", "lyrics")}
    for n, (key, title, owned) in enumerate(tracks):
        tid, aid = ids[key], str(uuid.uuid4())
        rows["artists"].append((aid, f"Artist of {title}"))
        rows["tracks"].append((tid, title))
        rows["credits"].append((tid, aid, "primary"))
        for lossless in HELD.get(key, (True,)) if owned else ():
            rows["files"].append((tid, variant, f"/lib/mine/{n}.flac", n + 1, "FLAC", True, 200)
                                 if lossless else
                                 (tid, mp3, f"/lib/mine-mp3/{n}.mp3", n + 1, "MP3", False, 200))
        if not owned:
            rows["listed"].append((theirs, tid, n + 1))
        if key == "seed":
            rows["means"].append((n + 1, CLAP_Q, clap, tid, 2))
            rows["segments"] += [(n + 1, s, CLAP_Q) for s in range(2)]
            continue
        kind, i = key[:3], int(key[3:])
        rows["means"].append((n + 1, means[kind][i], clap, tid, 2))
        rows["segments"] += [(n + 1, s, segments[kind][2 * i + s]) for s in range(2)]
        sung = 2 if kind == "imp" else 1
        rows["lyrics"] += [(tid, lyr, chunks[kind][sung * i + c], c, sung, 1) for c in range(sung)]
    for table, cols, key in (
            ("artists", "id, name", "artists"),
            ("tracks", "id, title", "tracks"),
            ("track_artists", "track_id, artist_id, role", "credits"),
            ("media_files", "track_id, album_variant_id, file_path, track_number, file_format, "
                            "is_lossless, duration_seconds", "files"),
            ("album_tracks", "album_id, track_id, position", "listed"),
            ("embeddings", "id, vector, model_id, track_id, analysis_version", "means"),
            ("embedding_segments", "embedding_id, segment_index, vector", "segments"),
            ("lyrics_embeddings", "track_id, model_id, vector, chunk_index, chunks, text_rule",
             "lyrics")):
        psycopg2.extras.execute_values(cur, f"INSERT INTO {table} ({cols}) VALUES %s", rows[key],
                                       page_size=500)
    cur.execute("ANALYZE")
    conn.close()
    import discovery_engine
    nearer = {"seed": IMPORTED * AHEAD, "sound": 2 * IMPORTED * AHEAD, "lyrics": 2 * IMPORTED * AHEAD}
    for tool, ahead in nearer.items():
        knn_limit = discovery_engine.TOOLS[tool].sources[0].knn_limit
        assert ahead > knn_limit, f"{tool}: {ahead} imported rows ahead do not fill its {knn_limit}-row knn"
    return {"seed": ids["seed"],
            "owned": {ids[f"own{i}"]: f"Owned {i}" for i in range(OWNED)}}


@pytest.fixture(scope="module")
def node(scratch_dsn, library):
    """run_search and the CLI's session on ONE pooled connection, db_pool on
    one more: a setting a search left on its connection would be read by the
    next caller. CLAP and the lyrics encoder answer e0; nothing loads."""
    database = pytest.importorskip("database")
    from sqlalchemy.orm import sessionmaker
    import db_pool
    import discovery_engine
    engine = database.make_engine(scratch_dsn, pool_size=1, max_overflow=0)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 1, dsn=scratch_dsn)
    mp = pytest.MonkeyPatch()
    mp.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    mp.setattr(db_pool, "_pool", pool)
    mp.setattr(discovery_engine, "_model_ready", lambda key: key in ("clap", "lyrics"))
    mp.setattr(discovery_engine, "_kick_model", lambda key: None)
    mp.setattr(discovery_engine, "_clap_servable", lambda active: True)
    mp.setattr(discovery_engine, "_encode_clap", lambda q: CLAP_Q)
    mp.setattr(discovery_engine, "_encode_lyrics", lambda q: LYRICS_Q)
    mp.setattr(discovery_engine, "search_models", lambda scopes, sound_ascii=True: (set(), False))
    yield types.SimpleNamespace(engine=engine, dsn=scratch_dsn, **library)
    mp.undo()
    engine.dispose()
    pool.closeall()


def _search(**kw) -> set:
    from routers import discovery
    return {r["track_id"] for r in discovery.run_search(target="track", limit=30, **kw)["results"]}


def _settings_left(engine) -> dict:
    """What the pooled connection says of the knn settings now (a vector
    expression first: pgvector names its settings once its library loads)."""
    from sqlalchemy import text
    with engine.connect() as c:
        c.execute(text("SELECT '[1]'::vector"))
        return {g: c.execute(text(f"SHOW {g}")).scalar() for g in _KNN_SETTINGS}


_KNN_SETTINGS = ("hnsw.iterative_scan", "hnsw.ef_search", "hnsw.max_scan_tuples")


def test_an_owned_sound_search_finds_the_owned_tracks_past_nearer_imported_segments(node):
    found = _search(q="slow strings", scope="sound", corpus="owned")
    assert found == set(node.owned) | {node.seed}


def test_an_owned_lyrics_search_finds_the_owned_tracks_past_nearer_imported_chunks(node):
    assert _search(q="the river took her", scope="lyrics", corpus="owned") == set(node.owned)


def test_an_owned_seed_search_finds_the_owned_tracks_past_nearer_imported_means(node):
    assert _search(seed_track_id=node.seed, corpus="owned") == set(node.owned)


def test_a_gate_of_a_search_of_every_layer_filters_inside_the_knn_too(node):
    # the year chip refuses the phantom album: its EXISTS walks the bridge of
    # both layers inside the scan, as the corpus clause does
    found = _search(q="slow strings", scope="sound", corpus="all", year_from=1990, year_to=2000)
    assert found == set(node.owned) | {node.seed}


def test_a_search_of_every_layer_still_answers_the_nearest_first(node):
    # no gate, no corpus: the knn is the bare index order it was
    found = _search(q="the river took her", scope="lyrics", corpus="all")
    assert not found & set(node.owned)
    assert len(found) == 30


def _plan_nodes(plan: dict, path=()):
    yield plan, path
    for child in plan.get("Plans", ()):
        yield from _plan_nodes(child, path + (plan,))


@pytest.mark.parametrize("tool, index", [("lyrics", "idx_lyrics_embeddings_vector"),
                                         ("sound", "idx_embedding_segments_vector"),
                                         ("seed", "idx_embeddings_vector")])
def test_on_the_index_the_gate_filters_inside_the_knn_and_the_scan_walks_on(node, tool, index):
    """The planner takes the exact scan on a table this small; held to the
    index (no seq scan, no sort), the owned gate is a join between the HNSW
    scan and the knn's LIMIT — a semi join, or an inner one over its
    uniquified side — and the router's iterative scan walks the graph past
    the imported rows to the owned ones."""
    from sqlalchemy import text
    import database
    import discovery_engine
    active = {tool: node.seed if tool == "seed" else "a query"}
    sql, params = discovery_engine.build(active, {}, corpus="owned", limit=30)["track"]
    held = database.make_engine(node.dsn, pool_size=1, max_overflow=0)
    try:
        with held.begin() as c:
            c.execute(text("SET LOCAL enable_seqscan = off"))
            c.execute(text("SET LOCAL enable_sort = off"))
            # the router's own (routers.discovery._answer)
            c.execute(text("SET LOCAL hnsw.ef_search = 1000"))
            c.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
            plan = c.execute(text("EXPLAIN (FORMAT JSON) " + sql), params).scalar()[0]["Plan"]
            found = {str(r.id) for r in c.execute(text(sql), params)}
    finally:
        held.dispose()
    scans = [(n, p) for n, p in _plan_nodes(plan) if n.get("Index Name") == index]
    assert scans, json.dumps(plan)[:2000]
    for scan, path in scans:
        below_limit = []
        for ancestor in reversed(path):
            if ancestor["Node Type"] == "Limit":
                break
            below_limit.append(ancestor)
        assert scan.get("Filter") or any("Join Type" in a for a in below_limit), \
            "the owned gate is not between the HNSW scan and the knn's LIMIT"
    assert set(node.owned) <= found


def _held_to_the_index(db) -> None:
    """The planner's exact scan of a table this small would hide the index's
    wave; a node's table is past it."""
    from sqlalchemy import text
    db.execute(text("SET LOCAL enable_seqscan = off"))
    db.execute(text("SET LOCAL enable_sort = off"))


def _titles(node) -> dict:
    from sqlalchemy import text
    with node.engine.connect() as c:
        return dict(c.execute(text("SELECT mf.id, t.title FROM media_files mf "
                                   "JOIN tracks t ON t.id = mf.track_id")).all())


def test_the_cli_text_search_finds_the_owned_tracks_past_nearer_imported_means(node, monkeypatch):
    import model_cache
    import search
    from database import get_db_context
    e0 = [1.0] + [0.0] * 511
    monkeypatch.setattr(model_cache, "get_model", lambda key, loader: types.SimpleNamespace(
        text_to_embedding=lambda q: e0))
    with get_db_context() as db:
        _held_to_the_index(db)
        r = search.search_by_text(db, "slow strings", limit=20)
        # owned 0 lies at 16.5°, owned 1 at 17.25°, owned 2 at 18°: the bound
        # still cuts the nearest-first answer, from outside the walk
        cut = search.search_by_text(db, "slow strings", limit=20,
                                    min_similarity=math.cos(math.radians(17.6)))
    titles = _titles(node)
    assert {titles[x["id"]] for x in r["results"]} == set(node.owned.values()) | {"Seed"}
    assert [titles[x["id"]] for x in cut["results"]] == ["Seed", "Owned 0", "Owned 1"]


def test_the_cli_similar_search_finds_the_owned_tracks_past_nearer_imported_means(node):
    import search
    from database import get_db_context
    titles = _titles(node)
    seed_file = next(i for i, t in titles.items() if t == "Seed")
    with get_db_context() as db:
        _held_to_the_index(db)
        r = search.search_similar_tracks(db, seed_file, limit=20)
    assert [titles[x["id"]] for x in r["results"]] == [f"Owned {i}" for i in range(OWNED)]


# a row of the CLI's search table: '#', Sim, Artist, Title, Album, Format
_ROW = re.compile(r"^\d+\s+\S+\s+Artist of .+?\s{2,}(?P<title>\S.*?)\s{2,}Mine\s+(?P<fmt>Lossless|Lossy)\s*$")


@pytest.mark.parametrize("flag", ["--lossless", "--lossy"])
@pytest.mark.parametrize("command", ["search-text", "search-similar"])
def test_the_cli_searches_show_the_files_of_the_format_asked_past_nearer_imported_means(
        node, command, flag, monkeypatch):
    """The format is the file's, which only the LATERAL that picks a track's
    file names: there a track is shown by its best file of that format, and
    one with none drops out inside the walk. Three rows: the nearest three
    owned of any format would hold a track of the other (B-423)."""
    from click.testing import CliRunner
    from sqlalchemy.orm import sessionmaker
    import cli
    import database
    import model_cache
    monkeypatch.setattr(model_cache, "get_model", lambda key, loader: types.SimpleNamespace(
        text_to_embedding=lambda q: [1.0] + [0.0] * 511))
    seed_file = next(i for i, t in _titles(node).items() if t == "Seed")
    held = database.make_engine(node.dsn, pool_size=1, max_overflow=0, connect_args={
        "options": "-c enable_seqscan=off -c enable_sort=off"})
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=held))
    asked = ["-q", "slow strings"] if command == "search-text" else ["-t", str(seed_file)]
    try:
        out = CliRunner().invoke(cli.cli, [command, *asked, "-l", "3", flag])
    finally:
        held.dispose()
    assert out.exit_code == 0, out.output
    lossless = flag == "--lossless"
    nearest = ([("seed", "Seed")] if command == "search-text" else []) + [
        (f"own{i}", f"Owned {i}") for i in range(OWNED)]
    want = [title for key, title in nearest if lossless in HELD.get(key, (True,))][:3]
    shown = [m.group("title", "fmt") for m in map(_ROW.match, out.output.splitlines()) if m]
    assert shown == [(title, "Lossless" if lossless else "Lossy") for title in want], out.output


def test_radio_of_the_owners_tracks_finds_them_past_nearer_imported_means(node, monkeypatch):
    import playback.manager
    import scanner
    import track_similarity
    monkeypatch.setattr(playback.manager, "active_hqp_endpoint", lambda: None)
    monkeypatch.setattr(scanner, "gone_prefixes", lambda: [])
    rows = track_similarity.similar_tracks(node.seed, limit=20, served=True)
    assert {r["track_id"] for r in rows} == set(node.owned)


def test_no_search_leaves_a_knn_setting_on_its_pooled_connection(node, monkeypatch):
    import db_pool
    import model_cache
    import search
    from database import get_db_context
    defaults = _settings_left(node.engine)
    assert defaults == {"hnsw.iterative_scan": "off", "hnsw.ef_search": "40",
                        "hnsw.max_scan_tuples": "20000"}
    _search(q="the river took her", scope="lyrics", corpus="owned")
    _search(seed_track_id=node.seed, corpus="owned")
    assert _settings_left(node.engine) == defaults
    monkeypatch.setattr(model_cache, "get_model", lambda key, loader: types.SimpleNamespace(
        text_to_embedding=lambda q: [1.0] + [0.0] * 511))
    with get_db_context() as db:
        search.search_by_text(db, "slow strings", limit=20)
    assert _settings_left(node.engine) == defaults
    db_pool.db_query_with_ef_search("SELECT 1 FROM embeddings ORDER BY vector <=> %(q)s::vector "
                                    "LIMIT 5", {"q": CLAP_Q}, ef_search=600)
    left = db_pool.db_query("SELECT name, setting FROM pg_settings WHERE name = ANY(%(g)s)",
                            {"g": list(_KNN_SETTINGS)})
    assert {r["name"]: r["setting"] for r in left} == defaults
