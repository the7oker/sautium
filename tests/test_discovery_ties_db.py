"""A tie the clamp makes is ordered by the score it capped (B-269, fix D of
NODE-CHECK §3.5), through routers.discovery.run_search — what the Web UI and
both assistant surfaces call — on a real database.

Each vector source maps its cosine onto [0, 1] between a floor and a ceiling
(discovery_engine._norm_expr): the bio source's [0.47, 0.57] of 2026-07-02
lies under today's corpus, so on the master's copy of 2026-11-30 145 artists
scored 1.0 for "singer", and the order inside that tie was the ownership
tail's — the owned artists A→Z, the best matches after them. The capped score
still combines the sources and decides the dominance cut; a tie of it is
ordered by the score uncapped, before the ownership tail. A lexical tie (an
exact title, the score's own 1.0) keeps that tail alone.

The vectors are made here: a unit query vector e0 and, for a cosine c, the
unit vector c·e0 + √(1−c²)·e_k (k a row's own axis), so every row's cosine to
the query is c exactly. The encoders are replaced by that query vector and no
model loads. Skipped without a cluster."""

import itertools
import math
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

DIM = 1024
_axes = itertools.count(1)


def _vec(cos: float) -> str:
    """A unit vector whose cosine to e0 (the query) is `cos`."""
    v = [0.0] * DIM
    v[0], v[next(_axes)] = cos, math.sqrt(1.0 - cos * cos)
    return "[" + ",".join(repr(x) for x in v) + "]"


QUERY = "[" + ",".join(["1.0"] + ["0.0"] * (DIM - 1)) + "]"

# name → (bio chunks' cosines, owned). The bio source's ceiling is 0.57: every
# one of the first six is at 1.0 capped; the owned ones sort first and A→Z by
# the tail, the opposite of their cosines.
BIOS = {
    "Zora Vale": ((0.69,), False),
    "Yves Tamar": ((0.66,), False),
    "Nina Two": ((0.50, 0.64), False),      # two chunks: the better one counts
    "Mila Ostrova": ((0.63,), True),
    "Brook Anand": ((0.60,), True),
    "Aaron Bell": ((0.58,), True),
    "Cara Doe": ((0.55,), True),            # under the ceiling: 0.8
    "Dan Low": ((0.40,), True),             # under the floor: not a match
}
BIO_ORDER = ["Zora Vale", "Yves Tamar", "Nina Two", "Mila Ostrova", "Brook Anand", "Aaron Bell",
             "Cara Doe"]

# genre → (its description's cosine, its albums: owned or not). genre_desc
# shares the bio source's [0.47, 0.57]: the three tie at 0.7 (its weight), and
# the tail ranked the owned genre, then by album count.
GENRES = {
    "Zydeco": (0.68, ()),
    "Yodel": (0.64, (False,)),
    "Ambient": (0.60, (True,)),
}

# artist → [(a track's lyrics cosine or None, owned)]. The lyrics source's
# ceiling is 0.62: each artist's one match is at 1.0 and rolls up to 1/(1+3);
# the tail ranked the owned artist, then the one with more tracks.
LYRICS = {
    "Ula Rook": [(0.75, False)],
    "Tess Moor": [(0.70, False), (None, False)],
    "Abe Kent": [(0.64, True)],
}

# Five tracks titled alike: a lexical tie, the score's own
INTROS = (("Intro", "Owl Choir", True), ("Intro", "Echo Hill", False), ("Intro", "Fern Row", False),
          ("Intro", "Gale Point", True), ("Intro", "Hart Lane", False))


@pytest.fixture(scope="module")
def library(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    model = str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'bge-test', %s)",
                (model, DIM))
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Shelf')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/lib/shelf') "
                "RETURNING id", (album,))
    variant = cur.fetchone()[0]
    phantom_album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Elsewhere')", (phantom_album,))
    n = itertools.count(1)

    def artist(name: str) -> str:
        aid = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name, name_latin) VALUES (%s, %s, %s)",
                    (aid, name, latinize(name)))
        return aid

    def track(aid: str, title: str, owned: bool) -> str:
        tid, k = str(uuid.uuid4()), next(n)
        cur.execute("INSERT INTO tracks (id, title, title_latin) VALUES (%s, %s, %s)",
                    (tid, title, latinize(title)))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (tid, aid))
        if owned:
            cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                        "track_number, duration_seconds) VALUES (%s, %s, %s, 'FLAC', %s, 200)",
                        (tid, variant, f"/lib/shelf/{k}.flac", k))
        else:
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position) VALUES (%s, %s, %s)",
                        (phantom_album, tid, k))
        return tid

    for name, (cosines, owned) in BIOS.items():
        aid = artist(name)
        track(aid, f"{name} song", owned)
        for chunk, cos in enumerate(cosines):
            cur.execute("INSERT INTO artist_bio_embeddings (artist_id, model_id, vector, chunk_index, "
                        "chunk_text, text_rule) VALUES (%s, %s, %s, %s, %s, 2)",
                        (aid, model, _vec(cos), chunk, f"Artist: {name}."))
    for name, (cos, albums) in GENRES.items():
        gid = str(uuid.uuid4())
        cur.execute("INSERT INTO genres (id, name) VALUES (%s, %s)", (gid, name))
        cur.execute("INSERT INTO genre_desc_embeddings (genre_id, model_id, vector, chunk_text) "
                    "VALUES (%s, %s, %s, %s)", (gid, model, _vec(cos), name))
        for owned in albums:
            cur.execute("INSERT INTO album_genres (album_id, genre_id, source) VALUES (%s, %s, 'mb')",
                        (album if owned else phantom_album, gid))
    for name, tracks in LYRICS.items():
        aid = artist(name)
        for i, (cos, owned) in enumerate(tracks):
            tid = track(aid, f"{name} {i}", owned)
            if cos is not None:
                cur.execute("INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, "
                            "chunks, text_rule) VALUES (%s, %s, %s, 0, 1, 1)", (tid, model, _vec(cos)))
    for title, name, owned in INTROS:
        track(artist(name), title, owned)
    conn.close()


@pytest.fixture(scope="module")
def search(scratch_dsn, library):
    """run_search with the text models "loaded": BGE-M3 and the lyrics
    encoder answer the query vector, CLAP stays cold and nothing loads."""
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
    mp.setattr(discovery_engine, "_model_ready", lambda key: key in ("enrichment", "lyrics"))
    mp.setattr(discovery_engine, "_kick_model", lambda key: None)
    mp.setattr(discovery_engine, "_encode_bge", lambda q: QUERY)
    mp.setattr(discovery_engine, "_encode_lyrics", lambda q: QUERY)
    mp.setattr(discovery_engine, "search_models", lambda scopes, sound_ascii=True: (set(), False))
    from routers import discovery

    def run(target, q, scope, **kw):
        return discovery.run_search(target=target, q=q, scope=scope, **kw)["results"]
    yield run
    mp.undo()
    engine.dispose()
    pool.closeall()


def _said(results, name: str) -> list:
    return [(r[name], r["similarity"]) for r in results]


def test_artists_past_the_bio_ceiling_are_ranked_by_their_cosine_not_owned_and_by_name(search):
    hits = _said(search("artist", "a singer", "bio", limit=30), "artist")
    assert [name for name, _ in hits] == BIO_ORDER
    # what the score says is the capped value still: the six past the ceiling are 1.0
    assert [s for _, s in hits] == [1.0] * 6 + [0.8]


def test_the_ordered_tie_pages_without_a_row_twice(search):
    pages = [search("artist", "a singer", "bio", limit=3, offset=o) for o in (0, 3, 6)]
    assert [r["artist"] for page in pages for r in page] == BIO_ORDER


def test_a_higher_levels_ordered_tie_pages_without_a_row_twice(search):
    # a level above the atom picks its first limit + offset rows (score, uncapped, …) and
    # pages them after the dominance cut: both sorts carry the uncapped key
    pages = [search("artist", "the river took her", "lyrics", limit=1, offset=o) for o in (0, 1, 2)]
    assert [r["artist"] for page in pages for r in page] == ["Ula Rook", "Tess Moor", "Abe Kent"]


def test_genres_past_the_description_ceiling_are_ranked_by_their_cosine(search):
    # sound scope with CLAP cold: the genre descriptions answer alone, on the genre target
    hits = _said(search("genre", "slow accordion", "sound", limit=10), "genre")
    assert hits == [("Zydeco", 0.7), ("Yodel", 0.7), ("Ambient", 0.7)]


def test_a_roll_up_of_tied_matches_is_ranked_by_their_cosines(search):
    tracks = _said(search("track", "the river took her", "lyrics", limit=10), "title")
    assert tracks == [("Ula Rook 0", 1.0), ("Tess Moor 0", 1.0), ("Abe Kent 0", 1.0)]
    # each artist's one match rolls up as 1/(1+3) capped; uncapped it keeps its cosine's order
    artists = _said(search("artist", "the river took her", "lyrics", limit=10), "artist")
    assert artists == [("Ula Rook", 0.125), ("Tess Moor", 0.125), ("Abe Kent", 0.125)]


def test_a_lexical_tie_keeps_the_ownership_tail(search):
    # an exact title is the score's own 1.0: what the person owns first, as before
    hits = search("track", "Intro", "names", limit=10)
    assert [(r["similarity"], r["is_owned"]) for r in hits] == [(1.0, True)] * 2 + [(1.0, False)] * 3


def test_a_query_of_lexical_sources_alone_computes_no_uncapped_score():
    import discovery_engine
    built = discovery_engine.build({"text": "Intro"}, {}, limit=10)
    assert "(NULL::float) AS uncapped" in built["track"][0]
    assert all(f"(NULL::float) AS {c}" in built["artist"][0] for c in ("u_up", "u_lex", "uncapped"))
