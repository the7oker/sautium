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
from desktop.p2p import record_sig as rs  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
AUTHOR = Ed25519PrivateKey.generate()


@pytest.fixture
def conn(scratch_dsn):
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches, track_mbids CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (MODEL, rs.SEGMENT_MODEL_NAME))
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


def test_the_discography_minted_off_the_ais_link_stays_until_a_verified_tier_raises_it(
        conn, tmp_path, monkeypatch):
    """B-433 (Q6): an album no copy holds, minted off the artist's MBID the
    AI canon gave — MusicBrainz's group credited to the library's artist by
    that judgment alone — is in no scope, listened or not, nor a seed pick;
    the node's own discography keeps it. Once a verified tier raises the
    link it travels as any other album."""
    import seed_export
    from uuid_utils import album_uuid
    judged, group = str(uuid.uuid4()), str(uuid.uuid4())
    with conn.cursor() as cur:
        artist = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Solar Fields')", (artist,))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'ai')",
                    (judged, artist))
        owned, _ = _copy(cur, artist, "Movements", ["Sol"])
        minted = str(album_uuid("Leaving Home", "Solar Fields"))
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Leaving Home', %s)",
                    (minted, group))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role, mbid) VALUES (%s, %s, 'primary', %s)",
                    (minted, artist, judged))
        heard = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Daydreaming')", (heard,))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (heard, artist))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position) VALUES (%s, %s, 1, 1)",
                    (minted, heard))
        cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                    "VALUES (%s, now(), true, 'sautium')", (heard,))

    manifest = {"picks": [{"rank": 1, "tier": 1, "artist": "Solar Fields", "title": "Leaving Home",
                           "owned_on_master": False}]}
    monkeypatch.setattr(seed_export, "_manifest_cache", manifest)

    def scopes():
        fatal, _warns, _report = seed_export._coverage(conn, seed_export._resolve_picks(conn, manifest))
        return (share.scope_albums(conn, "engaged")[0], share.scope_counts(conn)["engaged"],
                share.scope_albums(conn, "artists", artists=["Solar Fields"])[0],
                share.scope_albums(conn, "albums", albums=[minted, owned])[0],
                any("the AI canon gave" in f for f in fatal))

    assert scopes() == ([owned], 1, [owned], [owned], True)
    result = share.export_file(conn, tmp_path, kind="artists", artists=["Solar Fields"],
                               exporter={"pubkey": "ab" * 32, "username": "test"},
                               sign=lambda digest: b"\x00" * 64)
    body = [json.loads(ln) for ln in gzip.open(result["path"], "rt").read().splitlines()[1:-1] if ln]
    rows = {o["section"]: o["rows"] for o in body if "section" in o}
    assert [a["id"] for a in rows["albums"]] == [owned]
    assert heard not in {t["id"] for t in rows.get("tracks", [])}

    with conn.cursor() as cur:
        cur.execute("UPDATE artist_mbids SET confidence = 'overlap_verified' WHERE artist_id = %s", (artist,))
    both = sorted([owned, minted])
    assert scopes() == (both, 2, both, both, False)


def test_an_imported_files_ai_canon_verdicts_never_land(conn, scratch_dsn, tmp_path):
    """B-433: a file packed at 0.3.12 or before carries its exporter's AI
    canon verdicts — an 'ai' artist MBID, the album credit naming it (its
    line before the MBIDs'), MusicBrainz's type and gender word read through
    it. The import drops them all, and takes the verified link beside them
    as it comes."""
    packer = Ed25519PrivateKey.generate()
    judged, verified, album = (str(uuid.uuid4()) for _ in range(3))
    guess, link = str(uuid.uuid4()), str(uuid.uuid4())

    def artist(aid, name):
        return {"id": aid, "name": name, "raw_name": name, "name_latin": None, "artist_type": "solo",
                "gender": "female", "mb_gender": "female", "is_vocalist": "unknown"}

    path = tmp_path / "older.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        w = share.ExportWriter(fp, {"exporter": {"pubkey": packer.public_key().public_bytes_raw().hex(),
                                                 "username": "older", "created_at": "2026-12-13T00:00:00Z"},
                                    "scope": {"kind": "owned"}}, packer.sign)
        w.section("artists", [artist(judged, "Judged"), artist(verified, "Verified")])
        w.section("albums", [{"id": album, "title": "Cairo"}])
        w.section("album_artists", [
            {"album_id": album, "artist_id": judged, "role": "primary", "mbid": guess},
            {"album_id": album, "artist_id": verified, "role": "primary", "mbid": link}])
        w.section("artist_mbids", [
            {"mbid": guess, "artist_id": judged, "confidence": "ai", "name": "Judged", "about": None},
            {"mbid": link, "artist_id": verified, "confidence": "overlap_verified", "name": "Verified",
             "about": None}])
        w.finish({"albums": 1, "tracks": 0, "artists": 2, "analysed_tracks": 0, "items": {}})

    share.apply_import(path, scratch_dsn)

    with conn.cursor() as cur:
        cur.execute("SELECT mbid::text, artist_id::text, confidence::text FROM artist_mbids")
        assert cur.fetchall() == [(link, verified, "overlap_verified")]
        cur.execute("SELECT artist_id::text, mbid::text FROM album_artists WHERE album_id = %s ORDER BY 2",
                    (album,))
        assert sorted(cur.fetchall(), key=str) == sorted([(judged, None), (verified, link)], key=str)
        cur.execute("SELECT artist_type::text, gender::text, carried_gender::text FROM artists WHERE id = %s",
                    (judged,))
        assert cur.fetchone() == ("unknown", "unknown", None)
        cur.execute("SELECT gender::text, carried_gender::text FROM artists WHERE id = %s", (verified,))
        assert cur.fetchone() == ("female", "female")
