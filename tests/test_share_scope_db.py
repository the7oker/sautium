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
    from uuid_utils import album_uuid, artist_uuid
    judged, verified, album = (str(u) for u in (artist_uuid("Judged"), artist_uuid("Verified"),
                                                album_uuid("Cairo", "Judged")))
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


@pytest.mark.parametrize("existing_only", [False, True])
def test_a_file_changes_no_credit_no_tracklist_and_no_mbid_of_music_that_is_here(
        conn, scratch_dsn, tmp_path, existing_only):
    """The signature says who packed a file, never that it is right. Of the
    album with a file here nothing lands but its records; of another album
    the credit lands, naming an owned artist by no MBID but his own."""
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    sade, miles, gil = (str(artist_uuid(n)) for n in ("Sade", "Miles Davis", "Gil Evans"))
    best, best_song = str(album_uuid("The Best Of", "Sade")), str(track_uuid("Paradise", "Sade"))
    here, wrong, right = (str(uuid.uuid4()) for _ in range(3))
    with conn.cursor() as cur:
        for uid, name in ((sade, "Sade"), (miles, "Miles Davis"), (gil, "Gil Evans")):
            cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (uid, name))
        life, (song,) = _copy(cur, sade, "Diamond Life", ["Smooth Operator"])
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (life, sade))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                    (here, sade))
        if existing_only:
            cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'The Best Of')", (best,))
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Paradise')", (best_song,))
    seal_track(conn.cursor(), AUTHOR, song, MODEL, recording=right)
    packer = Ed25519PrivateKey.generate()
    path = tmp_path / "shared.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        w = share.ExportWriter(fp, {"exporter": {"pubkey": packer.public_key().public_bytes_raw().hex()}}, packer.sign)
        w.section("artists", [{"id": i, "name": n, "raw_name": n} for i, n in ((sade, "Sade"), (miles, "Miles Davis"),
                                                                              (gil, "Gil Evans"))])
        w.section("albums", [{"id": best, "title": "The Best Of"}])
        w.section("tracks", [{"id": best_song, "title": "Paradise"}, {"id": song, "title": "Smooth Operator"}])
        w.section("album_tracks", [
            {"album_id": life.upper(), "track_id": best_song, "disc": 1, "position": 2, "recording_mbid": wrong},
            {"album_id": best, "track_id": best_song, "disc": 1, "position": 1},
            {"album_id": best, "track_id": song, "disc": 1, "position": 2}])
        w.section("track_artists", [{"track_id": t, "artist_id": a, "role": r} for t, a, r in (
            (song, miles, "primary"), (song, miles, "featured"), (best_song, sade, "primary"))])
        w.section("album_artists", [{"album_id": al, "artist_id": a, "role": "primary", "mbid": m} for al, a, m in (
            (life, miles, None), (best, sade, wrong), (best, miles, right))])
        w.section("artist_mbids", [{"mbid": m, "artist_id": a, "confidence": "overlap_verified"} for m, a in (
            (wrong, sade), (right, miles), (str(uuid.UUID(int=7)), gil), (str(uuid.UUID(int=8)), gil))])
        w.finish({"albums": 1, "tracks": 1, "artists": 3, "analysed_tracks": 0, "items": {}})

    for _ in range(2):                                   # and again: the same
        share.apply_import(path, scratch_dsn, existing_only=existing_only)
        with conn.cursor() as cur:
            def rows(sql, *params):
                cur.execute(sql, params)
                return sorted(cur.fetchall(), key=str)
            assert rows("SELECT artist_id::text, role::text FROM track_artists WHERE track_id = %s", song) == [
                (sade, "primary")]
            assert rows("SELECT artist_id::text FROM album_artists WHERE album_id = %s", life) == [(sade,)]
            assert rows("SELECT 1 FROM album_tracks WHERE album_id = %s", life) == []
            assert rows("SELECT artist_id::text, mbid::text FROM artist_mbids WHERE artist_id <> %s", gil) == sorted(
                [(sade, here), (miles, right)], key=str)
            assert len(rows("SELECT 1 FROM artist_mbids WHERE artist_id = %s", gil)) == 2
            assert rows("SELECT artist_id::text, mbid::text FROM album_artists WHERE album_id = %s", best) == sorted(
                [(sade, None), (miles, right)], key=str)
            assert len(rows("SELECT 1 FROM album_tracks WHERE album_id = %s", best)) == 2


def test_a_file_puts_no_other_name_under_an_id(conn, scratch_dsn, tmp_path):
    """An artist, a track and an album under ids their names do not make are
    left out with what names them; the rest of the file lands."""
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    sade, stolen = str(artist_uuid("Sade")), str(artist_uuid("Portishead"))
    song, stolen_song = str(track_uuid("Paradise", "Sade")), str(track_uuid("Roads", "Portishead"))
    album = str(album_uuid("The Best Of", "Sade"))
    packer = Ed25519PrivateKey.generate()
    path = tmp_path / "shared.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        w = share.ExportWriter(fp, {"exporter": {"pubkey": packer.public_key().public_bytes_raw().hex()}}, packer.sign)
        w.section("artists", [{"id": sade, "name": "Sade"}, {"id": stolen, "name": "Not That Name"}])
        w.section("albums", [{"id": album, "title": "The Best Of"}])
        w.section("tracks", [{"id": song, "title": "Paradise"}, {"id": stolen_song, "title": "Another Song"}])
        w.section("album_tracks", [{"album_id": album, "track_id": t, "disc": 1, "position": n}
                                   for n, t in enumerate((song, stolen_song), 1)])
        w.section("track_artists", [{"track_id": song, "artist_id": sade, "role": "primary"},
                                    {"track_id": song, "artist_id": stolen, "role": "featured"},
                                    {"track_id": stolen_song, "artist_id": sade, "role": "primary"}])
        w.section("album_artists", [{"album_id": album, "artist_id": sade, "role": "primary"}])
        w.finish({"albums": 1, "tracks": 2, "artists": 2, "analysed_tracks": 0, "items": {}})
    share.apply_import(path, scratch_dsn)
    with conn.cursor() as cur:
        cur.execute("SELECT (SELECT array_agg(name::text) FROM artists), (SELECT array_agg(title::text) FROM tracks), "
                    "(SELECT array_agg(track_id::text) FROM album_tracks), (SELECT count(*) FROM track_artists)")
        assert cur.fetchone() == (["Sade"], ["Paradise"], [song], 1)
        # a node that holds the artist holds him under his own name, and what names him lands
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Portishead')", (stolen,))
    share.apply_import(path, scratch_dsn)
    with conn.cursor() as cur:
        cur.execute("SELECT artist_id::text FROM track_artists WHERE track_id = %s AND role = 'featured'", (song,))
        assert cur.fetchall() == [(stolen,)]


def _shared(path, *sections):
    """A file of these sections, signed as any key signs one."""
    packer = Ed25519PrivateKey.generate()
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        w = share.ExportWriter(fp, {"exporter": {"pubkey": packer.public_key().public_bytes_raw().hex()}}, packer.sign)
        for name, rows in sections:
            w.section(name, rows)
        w.finish({"albums": 1, "tracks": 1, "artists": 1, "analysed_tracks": 0, "items": {}})
    return path


def _artist(cur, name: str) -> str:
    from uuid_utils import artist_uuid
    uid = str(artist_uuid(name))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (uid, name))
    return uid


def test_a_track_of_a_file_taken_into_one_that_is_here_brings_it_no_credit(conn, scratch_dsn, tmp_path):
    """Two rows of a file at one place, of one recording: the second is a
    track with a file here, and takes the first into itself."""
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    foo, miles = str(artist_uuid("Foo")), str(artist_uuid("Miles Davis"))
    other, album, recording = str(track_uuid("Bait", "Foo")), str(album_uuid("Bait Album", "Foo")), str(uuid.uuid4())
    with conn.cursor() as cur:
        sade = _artist(cur, "Sade")
        _, (song,) = _copy(cur, sade, "Diamond Life", ["Smooth Operator"])
        _shared(tmp_path / "x.gz",
                ("artists", [{"id": foo, "name": "Foo"}, {"id": miles, "name": "Miles Davis"}]),
                ("albums", [{"id": album, "title": "Bait Album"}]), ("tracks", [{"id": other, "title": "Bait"}]),
                ("album_tracks", [{"album_id": album, "track_id": t, "disc": 1, "position": 1, "recording_mbid": recording}
                                  for t in (other, song)]),
                ("track_artists", [{"track_id": other, "artist_id": foo, "role": "primary"},
                                   {"track_id": other, "artist_id": miles, "role": "featured"}]),
                ("album_artists", [{"album_id": album, "artist_id": foo, "role": "primary"}]))
        share.apply_import(tmp_path / "x.gz", scratch_dsn)
        cur.execute("SELECT array_agg(title::text), (SELECT array_agg(artist_id::text || role) FROM track_artists) FROM tracks")
        assert cur.fetchone() == (["Smooth Operator"], [sade + "primary"])
        cur.execute("SELECT track_id::text FROM album_tracks WHERE album_id = %s", (album,))
        assert cur.fetchall() == [(song,)]


def test_a_file_binds_no_mbid_to_the_artist_an_album_here_is_credited_to(conn, scratch_dsn, tmp_path):
    """A compiler performs on no file of his own compilation."""
    from uuid_utils import album_uuid
    with conn.cursor() as cur:
        compiler, sade = _artist(cur, "Gilles Peterson"), _artist(cur, "Sade")
        album, _ = _copy(cur, sade, "Worldwide", ["Paradise"])
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (album, compiler))
        his = str(album_uuid("Another", "Gilles Peterson"))
        _shared(tmp_path / "x.gz", ("artists", [{"id": compiler, "name": "Gilles Peterson"}]),
                ("albums", [{"id": his, "title": "Another"}]),
                ("album_artists", [{"album_id": his, "artist_id": compiler, "role": "primary", "mbid": str(uuid.uuid4())}]),
                ("artist_mbids", [{"mbid": str(uuid.uuid4()), "artist_id": compiler, "confidence": "overlap_verified"}]))
        share.apply_import(tmp_path / "x.gz", scratch_dsn)
        cur.execute("SELECT count(*) FROM artist_mbids")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT mbid FROM album_artists WHERE album_id = %s", (his,))
        assert cur.fetchall() == [(None,)]


def test_an_album_scanned_under_one_joint_credit_travels(conn, scratch_dsn, tmp_path):
    """The scan mints it with the tag as it stands and credits it to both."""
    from uuid_utils import album_uuid, track_uuid
    album = str(album_uuid("Raising Sand", "Robert Plant & Alison Krauss"))
    song = str(track_uuid("Rich Woman", "Robert Plant"))
    with conn.cursor() as cur:
        both = [_artist(cur, "Alison Krauss"), _artist(cur, "Robert Plant")]
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Raising Sand')", (album,))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Rich Woman')", (song,))
        for artist in both:
            cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (album, artist))
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (song, artist))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position) VALUES (%s, %s, 1)", (album, song))
        packer = Ed25519PrivateKey.generate()
        path = share.export_file(conn, tmp_path, kind="albums", albums=[album], sign=packer.sign,
                                 exporter={"pubkey": packer.public_key().public_bytes_raw().hex(), "username": "x"})["path"]
        cur.execute("TRUNCATE tracks, albums, artists CASCADE")
        assert share.apply_import(path, scratch_dsn)["left_out"] == {}
        cur.execute("SELECT album_id::text, track_id::text, (SELECT count(*) FROM album_artists) FROM album_tracks")
        assert cur.fetchall() == [(album, song, 2)]


def test_what_a_file_leaves_out_is_said_before_the_import_and_after(conn, scratch_dsn, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    import backup
    from uuid_utils import album_uuid, artist_uuid
    sade = str(artist_uuid("Sade"))
    # a kind PostgreSQL reads as false and Python as true, under his loose tracks' id
    path = _shared(tmp_path / "x.gz", ("artists", [{"id": sade, "name": "Sade"}]),
                   ("albums", [{"id": str(album_uuid("x", "Sade", True)), "title": "Not Loose", "loose": "false"},
                               {"id": str(album_uuid("x", "Portishead")), "title": "Dummy"}]),
                   ("album_artists", [{"album_id": str(album_uuid("x", *a)), "artist_id": sade, "role": "primary"}
                                      for a in (("Sade", True), ("Portishead",))]))
    monkeypatch.setattr(backup, "settings", SimpleNamespace(database_url=scratch_dsn))
    args = SimpleNamespace(file=str(path), dry_run=True, yes=False, existing_only=False,
                           progress_json=False, cancel_on_stdin=False)
    for args.dry_run in (True, False):
        assert backup._cmd_import(args) == 0
        assert "not imported, as their ids do not match their names: 2 albums.\n" in capsys.readouterr().out
    args.dry_run = args.progress_json = True
    assert backup._cmd_import(args) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["left_out"] == {"albums": 2}
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM albums")
        assert cur.fetchone() == (0,)
