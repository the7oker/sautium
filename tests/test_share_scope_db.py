"""A share export's scopes read an owned album by its files (CARRY-BY-ID-1):
an owned album's tracks are its copy's, with or without MusicBrainz's
places, so an album with no tracklist row is in the analysed scope by its
files' analysis and in an artist's scope by its files' credits, and its
files' tracks and their analysis are what the export carries. On a real
PostgreSQL built from the migrations, skipped without a cluster."""

import gzip
import json
import sys
import uuid
from pathlib import Path

import psycopg2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import share  # noqa: E402
from desktop import sync_client  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = sync_client.model_uuid("clap")
AUTHOR = Ed25519PrivateKey.generate()


@pytest.fixture
def conn(scratch_dsn):
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches, track_mbids CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)", (MODEL,))
    yield c
    c.close()


def _copy(cur, artist: str, title: str, tracks: list) -> tuple[str, list]:
    """An owned album of `tracks` with no tracklist row: its copy alone."""
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, title))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                (album, f"/m/{title}"))
    variant = cur.fetchone()[0]
    ids = []
    for n, name in enumerate(tracks, 1):
        t = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, name))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (t, artist))
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, track_number) "
                    "VALUES (%s, %s, %s, %s)", (t, variant, f"/m/{title}/{n:02d}.flac", n))
        ids.append(t)
    return album, ids


def test_an_owned_album_with_no_tracklist_row_is_exported_by_its_files(conn, tmp_path):
    with conn.cursor() as cur:
        artist = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Solar Fields')", (artist,))
        album, (analysed, plain) = _copy(cur, artist, "Movements", ["Sol", "Circles of Motion"])
        unheard, _ = _copy(cur, artist, "Unheard", ["Nothing Yet"])
        seal_track(cur, AUTHOR, analysed, MODEL, recording=str(uuid.uuid4()), first_hand=True)
        cur.execute("SELECT count(*) FROM album_tracks")
        assert cur.fetchone() == (0,)

    assert share.scope_albums(conn, "analysed")[0] == [album]
    assert share.scope_counts(conn)["analysed"] == 1
    assert set(share.scope_albums(conn, "artists", artists=["Solar Fields"])[0]) == {album, unheard}

    result = share.export_file(conn, tmp_path, kind="analysed",
                               exporter={"pubkey": "ab" * 32, "username": "test"},
                               sign=lambda digest: b"\x00" * 64)
    assert result["summary"]["tracks"] == 2 and result["summary"]["analysed_tracks"] == 1
    lines = [ln for ln in gzip.open(result["path"], "rt").read().splitlines() if ln]
    body = [json.loads(ln) for ln in lines[1:-1]]
    sections = {o["section"]: o["rows"] for o in body if "section" in o}
    assert sorted(r["id"] for r in sections["tracks"]) == sorted([analysed, plain])
    assert sections.get("album_tracks", []) == []
    segments = [i for o in body if o.get("envelope") == "segments" for i in o["data"]["items"]]
    assert {i["track_uuid"] for i in segments} == {analysed}
