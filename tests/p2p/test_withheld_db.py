"""The records a node does not serve (withheld_records, TERMS-1: clause 8 of
the network's terms, "the maintainer stops his nodes serving that record"),
on a real PostgreSQL built from the migrations — skipped without a cluster:
a kind withheld for a track leaves it out of every serve path of that kind —
the pull (so the carry's push, the seed and the share file, which read the
pulls), the inventory, the holdings filter and the carry's offer — and
deletes nothing; served again once taken back; the holdings version moves
both ways; the CLI says what it did; a canon merge keeps the stop on the
survivor; delta 118 brings an older database to 001's and runs twice."""

import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import psycopg2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop.p2p import record_sig as rs, sync_queries, terms  # noqa: E402
from tests.p2p.sealed_records import TERMS_TEXT, hold_lyric_set, lyric_set, seal_track  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
AUTHOR = Ed25519PrivateKey.generate()
KINDS = ("lyrics_vector", "segments", "audio_features", "instruments")


@pytest.fixture
def conn(scratch_dsn, monkeypatch):
    monkeypatch.setattr(terms, "TEXTS", {1: TERMS_TEXT})
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches, track_mbids, "
                    "terms_accepted CASCADE")
        cur.execute("DELETE FROM user_settings WHERE key = 'discovery.phantom_layer'")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (MODEL, rs.SEGMENT_MODEL_NAME))
        cur.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)", (TERMS_TEXT,))
    yield c
    c.close()


@pytest.fixture
def cli(scratch_dsn, monkeypatch):
    """backend/withhold.py's main on the module's database."""
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    import withhold
    return withhold.main


def _track(cur, title="Held", artist_name="An Artist") -> str:
    """An owned first-hand track, its artist anchored in MusicBrainz, every
    kind sealed: what the carry offers and every pull serves."""
    track, artist, album = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, artist_name))
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                (str(uuid.uuid4()), artist))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Copy')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m') RETURNING id",
                (album,))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (%s, %s, %s)",
                (track, cur.fetchone()[0], f"/m/{track}.flac"))
    seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()), first_hand=True,
               instruments={"piano": 0.5})
    item, batches = lyric_set(AUTHOR, track, chunks=1)
    hold_lyric_set(cur, item, batches, first_hand=True)
    return track


def _served(conn, track) -> set:
    """Every serve path's answer for `track`, as the set of what names it."""
    said = set()
    pulls = {"segments": sync_queries.pull_segments, "audio_features": sync_queries.pull_audio_features,
             "instruments": sync_queries.pull_instruments}
    for kind, pull in pulls.items():
        if any(i["track_uuid"] == track for i in pull(conn, [track])["items"]):
            said.add(f"pull:{kind}")
    if sync_queries.pull_lyrics_vectors(conn, [track], terms_version=1)["items"]:
        said.add("pull:lyrics_vector")
    inv = sync_queries.get_inventory(conn, [track])
    if any(r[0] == track for r in inv["embeddings"]):
        said.add("inventory:segments")
    for kind in ("audio_features", "instruments"):
        if any(r[0] == track for r in inv[kind]):
            said.add(f"inventory:{kind}")
    if any(r[0] == track for r in inv["lyrics"]):
        said.add("inventory:lyrics_vector")
    with conn.cursor() as cur:
        for name, sql in (("tracks", sync_queries._HOLDINGS_TRACKS_SQL),
                          ("instruments", sync_queries._HOLDINGS_INSTRUMENTS_SQL),
                          ("lyrics", sync_queries._holdings_lyrics_sql(1))):
            cur.execute(sql)
            if track in {r[0] for r in cur.fetchall()}:
                said.add(f"holdings:{name}")
    for row in sync_queries.get_pushable_tracks(conn, sync_queries.CARRY_MAX_TRACKS):
        if row["track_uuid"] == track:
            said.add("offer")
            said |= {f"offer:{k}" for k in ("features", "instruments") if row[f"gives_{k}"]}
    return said


EVERYTHING = {"pull:segments", "pull:audio_features", "pull:instruments", "pull:lyrics_vector",
              "inventory:segments", "inventory:audio_features", "inventory:instruments",
              "inventory:lyrics_vector", "holdings:tracks", "holdings:instruments", "holdings:lyrics",
              "offer", "offer:features", "offer:instruments"}


def _rows(conn, track) -> dict:
    with conn.cursor() as cur:
        counts = {}
        for name, sql in (("segments", "SELECT count(*) FROM embedding_segments s JOIN embeddings e "
                                       "ON e.id = s.embedding_id WHERE e.track_id = %s"),
                          ("features", "SELECT count(*) FROM audio_features WHERE track_id = %s"),
                          ("instruments", "SELECT count(*) FROM track_instruments WHERE track_id = %s"),
                          ("lyrics", "SELECT count(*) FROM lyrics_embeddings WHERE track_id = %s")):
            cur.execute(sql, (track,))
            counts[name] = cur.fetchone()[0]
        return counts


@pytest.mark.parametrize("kind, gone", [
    ("lyrics_vector", {"pull:lyrics_vector", "inventory:lyrics_vector", "holdings:lyrics"}),
    ("segments", {"pull:segments", "inventory:segments", "offer", "offer:features", "offer:instruments"}),
    ("audio_features", {"pull:audio_features", "inventory:audio_features", "offer:features"}),
    ("instruments", {"pull:instruments", "inventory:instruments", "holdings:instruments",
                     "offer:instruments"}),
])
def test_a_withheld_kind_leaves_every_serve_path_of_it_and_nothing_else(conn, cli, kind, gone):
    with conn.cursor() as cur:
        track, other = _track(cur), _track(cur, "Other", "Another Artist")
    assert _served(conn, track) == EVERYTHING
    rows = _rows(conn, track)
    before = sync_queries.holdings_version(conn)

    assert cli(["add", track, kind, "--note", "letter of 2026-12-13"]) == 0
    assert _served(conn, track) == EVERYTHING - gone
    assert _served(conn, other) == EVERYTHING
    assert _rows(conn, track) == rows                       # nothing deleted
    withheld = sync_queries.holdings_version(conn)
    assert withheld != before

    assert cli(["remove", track, kind]) == 0
    assert _served(conn, track) == EVERYTHING
    # served as before, so the version before: a filter of that version is this one
    assert sync_queries.holdings_version(conn) == before


def test_all_withholds_every_kind_and_the_seed_ships_none_of_it(conn, cli):
    seed_export = pytest.importorskip("seed_export")
    with conn.cursor() as cur:
        track = _track(cur)
    assert cli(["add", track, "all"]) == 0
    assert _served(conn, track) == set()
    shipped = {category: envelope["items"] for category, envelope in seed_export.envelope_chunks(conn, [track])}
    assert shipped["segments"] == shipped["audio_features"] == shipped["instruments"] == []
    assert shipped["track_mbids"]                               # a binding is no withheld kind
    with conn.cursor() as cur:
        cur.execute("SELECT kind::text, note FROM withheld_records WHERE track_id = %s ORDER BY kind", (track,))
        assert cur.fetchall() == [(k, None) for k in sorted(KINDS)]


@pytest.mark.parametrize("kind, waiver", [
    ("segments", False), ("audio_features", False), ("segments", True), ("instruments", False)])
def test_the_seeds_coverage_says_what_its_bundle_leaves_out(conn, cli, monkeypatch, kind, waiver):
    """W0 of WRONG-REC-1: the coverage counted the sealed rows while the bundle
    left the withheld out, so a report said green of a bundle with a hole. Both
    are read off one thing now, kind by kind: what is missing of a pick is a
    gap (or waived, or for the instruments a word), and it is said to be
    withheld — the rows are here and sealed."""
    seed_export = pytest.importorskip("seed_export")
    album = str(uuid.uuid4())
    with conn.cursor() as cur:
        kept, stopped = _track(cur), _track(cur, "Stopped", "Another Artist")
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Pick')", (album,))
        cur.execute("INSERT INTO album_descriptions (album_id, source, summary) VALUES (%s, 'test', 'A pick')",
                    (album,))
        for position, track in enumerate((kept, stopped), 1):
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                        "VALUES (%s, %s, %s, 95000)", (album, track, position))
    pick = {"rank": 1, "tier": 1, "artist": "a", "title": "Pick", "analysis_waiver": waiver, "album_id": album,
            "owned_on_master": False, "_found": True,
            "_row": {"mbid": str(uuid.uuid4()), "cover_url": None, "ai_minted": False}}
    monkeypatch.setattr(seed_export, "_manifest_cache", {"picks": [{"rank": 1, "owned_on_master": False}]})

    def said() -> tuple:
        fatal, warns, [row] = seed_export._coverage(conn, [pick])
        bundle = seed_export.build_bundle(conn, [pick])
        return fatal, warns, row["status"], {i["track_uuid"] for i in bundle["analysis"][kind]["items"]}

    assert said() == ([], [], "ok", {kept, stopped})
    assert cli(["add", stopped, kind]) == 0
    line = f"# 1 a — Pick: 1/2 tracks without sealed {kind}, 1 of them withheld from serving"
    if kind == "instruments":
        assert said() == ([], [f"{line} (informational)"], "ok", {kept})
    elif waiver:
        assert said() == ([], [f"{line} (waived)"], "ok", {kept})
    else:
        assert said() == ([line], [], "EXCLUDED (1)", {kept})
        assert pick["_problems"] == [line]
    assert cli(["remove", stopped, kind]) == 0
    assert said() == ([], [], "ok", {kept, stopped})


def test_the_cli_says_what_it_did(conn, cli, capsys):
    with conn.cursor() as cur:
        track = _track(cur, "Findable Song")
    assert cli(["list"]) == 0
    assert "withholds nothing" in capsys.readouterr().out
    assert cli(["find", "findable"]) == 0
    out = capsys.readouterr().out
    assert f"An Artist — Findable Song ({track})" in out
    assert "lyric vectors: sealed · sound segments: sealed · audio features: sealed · instruments: sealed" in out

    assert cli(["add", track, "lyrics_vector", "--note", "letter of 2026-12-13"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"Withheld from serving: lyric vectors of An Artist — Findable Song ({track}).")
    assert "Nothing was deleted" in out and "run the same command on each of your nodes" in out
    assert "lyric vectors: withheld · sound segments: sealed" in out
    assert cli(["add", track, "lyrics_vector"]) == 0          # again: the first note stays
    capsys.readouterr()
    assert cli(["list"]) == 0
    [line] = capsys.readouterr().out.splitlines()
    assert line.endswith(f"lyric vectors of An Artist — Findable Song ({track}) — letter of 2026-12-13")

    assert cli(["remove", track, "segments"]) == 0
    assert "Nothing of" in capsys.readouterr().out
    assert cli(["remove", track, "lyrics_vector"]) == 0
    assert capsys.readouterr().out.startswith("Served again: lyric vectors of")
    assert cli(["add", str(uuid.uuid4()), "all"]) == 1
    assert "No track" in capsys.readouterr().err
    assert cli(["add", "not-a-uuid", "all"]) == 1
    assert cli(["find", "nothing like it"]) == 1
    with pytest.raises(SystemExit):
        cli(["add", track, "lyrics"])                        # no such kind


def test_a_name_reaches_the_terminal_with_nothing_it_would_act_on(conn, cli, capsys):
    """Titles come from tags and from other nodes' signed slices."""
    with conn.cursor() as cur:
        track = _track(cur, "Bad\x1b[2J\u202eSong", "Odd Artist")
    assert cli(["find", "odd artist"]) == 0
    out = capsys.readouterr().out
    assert f"Odd Artist — Bad\ufffd[2J\ufffdSong ({track})" in out and "\x1b" not in out


def test_a_canon_merge_keeps_the_stop_on_the_survivor(conn, scratch_dsn):
    import database
    from canon import identity
    from sqlalchemy.orm import Session
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'old'), (%s, 'new')", (old, new))
        cur.execute("""INSERT INTO withheld_records (track_id, kind, note) VALUES
                       (%s, 'lyrics_vector', 'the letter'), (%s, 'segments', NULL),
                       (%s, 'segments', 'kept')""", (old, old, new))
    engine = database.make_engine(scratch_dsn)
    try:
        with Session(engine) as s:
            identity._update_track_uuid(s, old, new)
            s.commit()
    finally:
        engine.dispose()
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text, kind::text, note FROM withheld_records ORDER BY kind")
        assert cur.fetchall() == [(new, "lyrics_vector", "the letter"), (new, "segments", "kept")]


def test_delta_118_brings_an_older_database_to_001s_and_runs_twice(conn):
    delta = (REPO / "desktop" / "migrations" / "118_withheld_records.sql").read_text(encoding="utf-8")
    shape = """SELECT column_name, udt_name, is_nullable, column_default FROM information_schema.columns
                WHERE table_name = 'withheld_records' ORDER BY ordinal_position"""
    with conn.cursor() as cur:
        cur.execute(shape)
        fresh = cur.fetchall()
        cur.execute("SELECT enum_range(NULL::withheld_kind)::text")
        kinds = cur.fetchone()
        cur.execute("DROP TABLE withheld_records")
        cur.execute("DROP TYPE withheld_kind")
        for _ in range(2):
            cur.execute(delta)
        cur.execute(shape)
        assert cur.fetchall() == fresh
        cur.execute("SELECT enum_range(NULL::withheld_kind)::text")
        assert cur.fetchone() == kinds == ("{lyrics_vector,segments,audio_features,instruments}",)
        cur.execute("""SELECT confupdtype, confdeltype FROM pg_constraint
                        WHERE conrelid = 'withheld_records'::regclass AND contype = 'f'""")
        assert cur.fetchall() == [("c", "c")]
