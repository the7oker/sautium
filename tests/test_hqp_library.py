"""The HQPlayer library as a source of album variants (backend/hqp_library.py).

The parser runs on a hand-written LibraryGet answer; the sync runs on a real
PostgreSQL — a throwaway database built from the migrations, the pool and
the sessions pointed at it — after a local scan minted the same album, so
the copy at the HQPlayer must land on the existing tracks as a second
variant. Skipped where there is no cluster.
"""

import os
import sys
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")
hqp_library = pytest.importorskip("hqp_library")

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
DBNAME = "sautium_hqp_library_test"
PI = ("192.168.1.53", 4321)
PI_INFO = {"name": "HQPlayerEmbedded", "product": "Signalyst HQPlayer Embedded",
           "version": "6", "engine": "6.2.3", "platform": "Linux"}

PRODIGY_DIR = "Electronic/Big beat/The Prodigy/[Vinyl]/Albums/Music for the Jilted Generation"

LIBRARY = """<?xml version="1.0" encoding="utf-8"?><LibraryGet>\
<LibraryDirectory album="Music for the Jilted Generation" artist="The Prodigy" bitrate="1411" bits="16" \
channels="2" date="1994" genre="Big beat" hash="d1" path="/smb/{prodigy}" rate="44100">\
<LibraryFile hash="f1" length="46" name="The Prodigy - 01. Intro.flac" number="1" song="Intro"/>\
<LibraryFile hash="f2" length="505" name="02. Break &amp; Enter.flac" song="Break &amp; Enter"/>\
<LibraryFile hash="f3" length="0" name="notes.xyz" song="notes"/>\
</LibraryDirectory>\
<LibraryDirectory album="Days to Come" artist="Bonobo" bitrate="2304" bits="24" channels="2" date="2006-10-02" \
genre="Downtempo" hash="d2" path="E:\\Music\\Bonobo\\Days to Come\\CD2" rate="48000">\
<LibraryFile artist="Bonobo feat. Bajka" hash="f4" length="240" name="01. Ketto.flac" number="1" song="Ketto"/>\
</LibraryDirectory></LibraryGet>
""".format(prodigy=PRODIGY_DIR)

PRODIGY_ONLY = LIBRARY[:LIBRARY.index('<LibraryDirectory album="Days to Come"')] + "</LibraryGet>\n"
EMPTY = '<?xml version="1.0" encoding="utf-8"?><LibraryGet/>\n'


def test_parse_shapes_entries_like_the_scanner():
    entries, counts = hqp_library.parse_library(LIBRARY)
    assert counts == {"files": 4, "unsupported": 1}
    assert [d for d, _ in entries] == [f"/smb/{PRODIGY_DIR}"] * 2 + ["E:/Music/Bonobo/Days to Come/CD2"]
    intro, break_enter, ketto = (md for _, md in entries)
    assert intro["file_path"] == f"/smb/{PRODIGY_DIR}/The Prodigy - 01. Intro.flac"
    assert (intro["title"], intro["artist"], intro["album_artist"], intro["album"]) == (
        "Intro", "The Prodigy", "The Prodigy", "Music for the Jilted Generation")
    assert (intro["track_number"], intro["disc_number"], intro["duration_seconds"]) == (1, 1, 46.0)
    assert (intro["sample_rate"], intro["bit_depth"], intro["bitrate"], intro["channels"]) == (44100, 16, 1411, 2)
    assert (intro["file_format"], intro["is_lossless"], intro["release_year"], intro["genre"]) == ("FLAC", True, 1994, "Big beat")
    assert (intro["hqp_file_hash"], intro["hqp_dir_hash"]) == ("f1", "d1")
    # No `number`: the file name's leading digits stand in; entities unescape.
    assert (break_enter["title"], break_enter["track_number"]) == ("Break & Enter", 2)
    # Windows paths take forward slashes; a CD2 folder is disc 2; a file-level
    # artist is the track credit while the directory's stays the album credit.
    assert (ketto["artist"], ketto["album_artist"], ketto["disc_number"], ketto["release_year"]) == (
        "Bonobo feat. Bajka", "Bonobo", 2, 2006)


def test_parse_survives_raw_bytes_and_control_characters():
    # the control character as it is, and written as a reference
    for control in ("\x01", "&#1;", "&#x1;"):
        raw = LIBRARY.replace('song="Intro"', f'song="Intr{control}o \ufffd"').encode("utf-8") + b""
        raw = raw.replace('song="Ketto"'.encode(), b'song="Ket\xb2to"')
        entries, _ = hqp_library.parse_library(raw.decode("utf-8", "replace"))
        titles = [md["title"] for _, md in entries]
        assert titles[0] == "Intr o \ufffd" and titles[2].startswith("Ket") and titles[2].endswith("to")


@pytest.fixture(scope="module")
def dsn():
    try:
        admin = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the HQPlayer library test: {e}")
    admin.autocommit = True
    from desktop import db_init, node_backup as nb
    nb._drop_database(admin, DBNAME)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {DBNAME}")
    conn = psycopg2.connect(dbname=DBNAME, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
    nb._drop_database(admin, DBNAME)
    admin.close()


@pytest.fixture
def db(dsn, monkeypatch):
    import database
    import db_pool
    from sqlalchemy.orm import sessionmaker
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=dsn, options="-c timezone=UTC")
    engine = database.make_engine(dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    conn = psycopg2.connect(dsn, options="-c timezone=UTC")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, genres, user_settings, hqp_endpoints CASCADE")
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def _one(conn, sql, *params):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()[0]


def _local_scan(title, number):
    """What extract_metadata hands the import for a Prodigy rip on this node's disk."""
    return {"file_path": f"E:/Music/{PRODIGY_DIR}/The Prodigy - {number:02d}. {title}.flac",
            "title": title, "artist": "The Prodigy", "album_artist": "The Prodigy",
            "album": "Music for the Jilted Generation", "date": "1994", "release_year": 1994,
            "genre": "Big beat", "track_number": number, "disc_number": 1, "duration_seconds": 100.0,
            "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16}


def test_sync_lands_on_the_local_scan_and_is_idempotent(db, monkeypatch):
    from scanner import LOCAL_FILES, import_metadata
    local_dir = f"E:/Music/{PRODIGY_DIR}"
    import_metadata([(local_dir, _local_scan("Intro", 1)), (local_dir, _local_scan("Break & Enter", 2))],
                    sink=LOCAL_FILES, stats={})
    assert _one(db, "SELECT count(*) FROM tracks") == 2

    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: LIBRARY)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    stats = hqp_library.sync(*PI)
    assert (stats["library_files"], stats["unsupported"], stats["known"], stats["added"], stats["errors"]) == (4, 1, 0, 3, 0)
    # the library got its row, named after what HQPlayer calls itself
    assert _one(db, "SELECT name || '@' || host || ':' || port || '#' || library_hash FROM hqp_endpoints") == \
        f"HQPlayerEmbedded@{PI[0]}:{PI[1]}#h1"
    # The Prodigy copy at the HQPlayer is a second VARIANT of the album a local
    # scan minted — no twin tracks, no twin album; Bonobo is new and HQP-only.
    assert _one(db, "SELECT count(*) FROM tracks") == 3
    assert _one(db, "SELECT count(*) FROM albums") == 2
    assert _one(db, """SELECT count(*) FROM album_variants av JOIN albums al ON al.id = av.album_id
                       WHERE al.title = 'Music for the Jilted Generation'""") == 2
    assert _one(db, """SELECT count(*) FROM album_variants av JOIN hqp_endpoints e ON e.id = av.hqp_endpoint_id
                       WHERE av.location = 'hqplayer' AND e.host = %s AND e.port = %s""", *PI) == 2
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 3
    assert _one(db, """SELECT count(*) FROM hqp_library_files f JOIN tracks t ON t.id = f.track_id
                       JOIN media_files mf ON mf.track_id = t.id""") == 2
    assert _one(db, "SELECT sample_rate FROM album_variants WHERE directory_path = 'E:/Music/Bonobo/Days to Come/CD2'") == 48000

    # Same hash: nothing to do. Forced: everything is known, nothing added.
    assert hqp_library.sync(*PI)["unchanged"] is True
    again = hqp_library.sync(*PI, force=True)
    assert (again["known"], again["added"]) == (3, 0)
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 3

    # The explicit rescan forgets what the library no longer lists — the
    # Bonobo variant, album and (analysis-less) track go, the Prodigy variant
    # at the HQPlayer stays, the local rip is untouched.
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    gone = hqp_library.forget_missing(*PI)
    assert (gone["forgotten"], gone["orphan_variants"], gone["orphan_albums"], gone["orphan_tracks"]) == (1, 1, 1, 1)
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 2
    assert _one(db, "SELECT count(*) FROM tracks") == 2
    assert _one(db, "SELECT count(*) FROM media_files") == 2
    # An empty answer is refused, like the scanner's empty tree.
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: EMPTY)
    assert hqp_library.forget_missing(*PI)["refused"] is True
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 2


def test_a_removal_waits_for_the_sync_batch_that_adds_a_copy_of_its_track(db, monkeypatch):
    """B-67: a Rescan's yes removes the last local file of a track while an
    HQPlayer sync's batch is adding that library's copy of it, not yet
    committed. The removal judges orphans only between batches (one
    transaction-scoped advisory lock, the scanner's and the sync's import
    alike: credits.lock_credits): it waits for the batch, sees the copy, and
    the track stays with it. Judged before the commit, the track went and
    its cascade took the copy just imported, which the stored library hash
    then kept away."""
    import threading
    import scanner
    from scanner import LOCAL_FILES, import_metadata
    local_dir = f"E:/Music/{PRODIGY_DIR}"
    import_metadata([(local_dir, _local_scan("Intro", 1))], sink=LOCAL_FILES, stats={})
    local = _one(db, "SELECT id FROM media_files")
    track = _one(db, "SELECT track_id::text FROM media_files")
    written, go = threading.Event(), threading.Event()
    settle = scanner.settle_copies

    def held_before_its_commit(*args, **kw):
        written.set()
        assert go.wait(20)
        return settle(*args, **kw)

    monkeypatch.setattr(scanner, "settle_copies", held_before_its_commit)
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    synced: list = []
    sync = threading.Thread(target=lambda: synced.append(hqp_library.sync(*PI)))
    sync.start()
    assert written.wait(20)                        # the batch's rows are in, uncommitted
    removed: list = []
    removal = threading.Thread(target=lambda: removed.append(scanner._prune_files(
        [local], scanner._prune_stats(), dry_run=False, progress_cb=None, cancel_check=None)))
    removal.start()
    # the removal waits on the batch: on its lock, or (without it) on a row the batch locked
    end = time.monotonic() + 20
    while not _one(db, "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                       "AND wait_event_type = 'Lock'") and time.monotonic() < end:
        time.sleep(0.02)
    assert time.monotonic() < end and removal.is_alive()
    go.set()
    sync.join(20)
    removal.join(20)
    assert synced and synced[0]["added"] == 2 and removed and removed[0]["orphan_tracks"] == 0
    assert _one(db, "SELECT count(*) FROM media_files") == 0
    assert _one(db, "SELECT count(*) FROM hqp_library_files WHERE track_id = %s", track) == 1
    assert _one(db, "SELECT count(*) FROM tracks WHERE id = %s", track) == 1


CREDITS = """<?xml version="1.0" encoding="utf-8"?><LibraryGet>\
<LibraryDirectory album="Black Sands" artist="Bonobo" bitrate="1411" bits="16" channels="2" date="2010" \
genre="Downtempo" hash="d3" path="/media/FLASH/Bonobo/Black Sands" rate="44100">\
<LibraryFile hash="f5" length="327" name="04 - Eyesdown ft. Andreya Triana.flac" number="4" song="Eyesdown ft. Andreya Triana"/>\
<LibraryFile hash="f6" length="236" name="03 - Kong.flac" number="3" song="Kong"/>\
</LibraryDirectory>\
<LibraryDirectory album="Duets" artist="Andrea Bocelli" bitrate="1411" bits="16" channels="2" date="2017" \
genre="Classical" hash="d4" path="/media/FLASH/Bocelli/Duets" rate="44100">\
<LibraryFile hash="f7" length="240" name="06 - Canto (feat. Lauren).flac" number="6" song="Canto della terra (feat. Lauren Daigle)"/>\
<LibraryFile hash="f8" length="242" name="20 - Canto (feat. A-Lin).flac" number="20" song="Canto della terra (feat. A-Lin)"/>\
</LibraryDirectory></LibraryGet>
"""


def test_an_hqplayer_file_moves_to_its_identity_and_its_last_file_takes_the_track(db, dsn, monkeypatch):
    """A featuring credit spelt two ways — a rip here and the HQPlayer's
    reading of a copy — is two tracks: "feat." is a distinction, and the fold
    that read both rows is retired (CANON-SYNC-1). The HQPlayer's file whose
    tag carries a remaster note goes, once bound, to the title without it, by
    its row; as its track's last file it takes the track whole (no row left
    behind). Two duets with different guests in ONE folder are two tracks and
    stay."""
    import database
    from sqlalchemy.orm import sessionmaker
    from scanner import LOCAL_FILES, import_metadata
    from canon import occurrence
    from tests.mb_fakes import Slice, mbid
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=database.make_engine(dsn)))
    local_dir = "E:/Music/Bonobo/Black Sands"

    def scan(title, number, seconds):
        return {"file_path": f"{local_dir}/{number:02d}. {title}.flac", "title": title, "artist": "Bonobo",
                "album_artist": "Bonobo", "album": "Black Sands", "date": "2010", "release_year": 2010,
                "genre": "Downtempo", "track_number": number, "disc_number": 1, "duration_seconds": seconds,
                "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16}
    import_metadata([(local_dir, scan("Eyesdown (feat. Adreya Triana)", 4, 331.0)),
                     (local_dir, scan("Kong", 3, 236.0))], sink=LOCAL_FILES, stats={})
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h2")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: CREDITS)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    hqp_library.sync(*PI)
    assert _one(db, "SELECT count(*) FROM tracks") == 5          # Eyesdown x2, Kong, Canto x2
    assert _one(db, "SELECT count(*) FROM tracks WHERE title LIKE %s", "Eyesdown%") == 2

    with db.cursor() as c:
        c.execute("TRUNCATE mb_artist, mb_artist_credit, mb_artist_credit_name, mb_recording, "
                  "track_mbids CASCADE")
        mb = Slice(c)
        bonobo = mb.artist(mbid(), "Bonobo")
        rec = mbid()
        c.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
                  "VALUES (90001, %s, 'Eyesdown', %s, 331000)", (rec, mb.credit((bonobo, "Bonobo"))))
        c.execute("UPDATE media_files SET recording_mbid = %s WHERE raw_track_name LIKE 'Eyesdown%%'", (rec,))
        c.execute("UPDATE hqp_library_files SET recording_mbid = %s, "
                  "raw_track_name = 'Eyesdown (2010 Remastered Version)' "
                  "WHERE raw_track_name LIKE 'Eyesdown%%'", (rec,))
    with database.SessionLocal() as s:
        occurrence.settle_copies(s, complete=True)
        s.commit()
    assert _one(db, "SELECT count(*) FROM tracks WHERE title LIKE %s", "Eyesdown%") == 2
    assert _one(db, """SELECT count(*) FROM hqp_library_files hf JOIN tracks t ON t.id = hf.track_id
                       WHERE t.title = 'Eyesdown'""") == 1
    assert _one(db, """SELECT count(*) FROM media_files mf JOIN tracks t ON t.id = mf.track_id
                       WHERE t.title = 'Eyesdown (feat. Adreya Triana)'""") == 1
    assert _one(db, "SELECT count(*) FROM tracks WHERE title = 'Eyesdown ft. Andreya Triana'") == 0
    assert _one(db, "SELECT count(*) FROM tracks WHERE title LIKE %s", "Canto della terra%") == 2


def test_the_same_library_at_a_new_address_keeps_its_row(db, monkeypatch):
    """A DHCP lease later the Pi answers from another address with the same
    library: the endpoint row moves, nothing is imported twice. A different
    HQPlayer that inherits the old address is a new library."""
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    assert hqp_library.sync(*PI)["added"] == 2
    moved = ("192.0.2.77", 4321)
    again = hqp_library.sync(*moved)
    assert (again["unchanged"], again.get("added", 0)) == (True, 0)
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 1
    assert _one(db, "SELECT host FROM hqp_endpoints") == moved[0]
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 2
    # a Desktop on another computer that took the old address is a library
    # of its own — a new row — and the Pi's row, evidently not there any
    # more, keeps its files and loses only the address
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h9")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: {"name": "LAPTOP", "product": "Signalyst HQPlayer Desktop"})
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: EMPTY)
    assert hqp_library.sync(*moved)["added"] == 0
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 2
    assert _one(db, "SELECT host FROM hqp_endpoints WHERE hqp_name = 'HQPlayerEmbedded'") is None
    assert _one(db, "SELECT host FROM hqp_endpoints WHERE hqp_name = 'LAPTOP'") == moved[0]
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 2
    # the endpoint that went home is forgotten by its row, address or not
    gone = hqp_library.forget_endpoint_id(_one(db, "SELECT id FROM hqp_endpoints WHERE hqp_name = 'HQPlayerEmbedded'"))
    assert gone["forgotten"] == 2
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 1
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 0


def test_forgetting_the_driven_hqplayers_library_keeps_it_registered(db, monkeypatch):
    """The owner's explicit goodbye to the library of the HQPlayer the node
    drives takes the library and what was measured on it — not the pick: a
    fresh row, no library, and nothing imported again."""
    from config import settings
    from routers import settings as settings_router
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(settings, "hqplayer_host", PI[0])
    monkeypatch.setattr(settings, "hqplayer_port", PI[1])
    assert hqp_library.sync(*PI)["added"] == 2
    old = hqp_library.endpoint_by_address(*PI)["id"]
    assert settings_router.forget_hqp_library(old)["forgotten"] == 2
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and hqp_library.endpoint_by_address(*PI) is None:
        time.sleep(0.05)
    fresh = hqp_library.endpoint_by_address(*PI)
    assert fresh is not None and fresh["id"] != old and fresh["library_hash"] is None
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 0
    # with its build: a listen's DSP sample is written for a row that has one
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _one(
            db, f"SELECT hqp_engine FROM hqp_endpoints WHERE id = {fresh['id']}") is None:
        time.sleep(0.05)
    assert _one(db, f"SELECT hqp_engine FROM hqp_endpoints WHERE id = {fresh['id']}") == "6.2.3"


def test_native_plays_follow_the_output(db, monkeypatch):
    """Each output opens its own copy of a queued track: a rip here for the
    browser, this HQPlayer's held copy when it is the output (outranking
    the rip), a stream only where no copy is reachable."""
    from scanner import LOCAL_FILES, import_metadata
    from playback.queue import items_for_hqp_ids, items_for_media_ids
    from playback.substitute import native_plays
    local_dir = f"E:/Music/{PRODIGY_DIR}"
    import_metadata([(local_dir, _local_scan("Intro", 1)), (local_dir, _local_scan("Break & Enter", 2))],
                    sink=LOCAL_FILES, stats={})
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h4")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: LIBRARY)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    hqp_library.sync(*PI)
    ep = _one(db, "SELECT id FROM hqp_endpoints")
    with db.cursor() as cur:
        cur.execute("SELECT hf.id FROM hqp_library_files hf JOIN tracks t ON t.id = hf.track_id ORDER BY t.title")
        hqp_ids = [r[0] for r in cur.fetchall()]           # Break & Enter, Intro, Ketto
        cur.execute("SELECT mf.id FROM media_files mf JOIN tracks t ON t.id = mf.track_id ORDER BY t.title")
        media_ids = [r[0] for r in cur.fetchall()]         # Break & Enter, Intro
    held = list(map(items_for_hqp_ids(hqp_ids).get, hqp_ids))
    assert [it.source["kind"] for it in held] == ["hqp"] * 3

    # the browser: the Prodigy copies fall back to the rips here, Bonobo waits for a stream
    plays = native_plays(held, "browser", None)
    assert [p and p["kind"] for p in plays] == ["file", "file", "pending"]
    assert plays[1]["path"] == f"{local_dir}/The Prodigy - 01. Intro.flac"
    assert plays[1]["media_file_id"] == media_ids[1]
    # the HQPlayer that holds them: as queued
    assert native_plays(held, "hqplayer", ep) == [None, None, None]
    # another HQPlayer: the rips here, and Bonobo, with nothing it could open
    # itself, streams there too (behind its horizon until it lands)
    other = native_plays(held, "hqplayer", ep + 1)
    assert [p and p["kind"] for p in other] == ["file", "file", "pending"]
    # a rip queued on the browser, played on the HQPlayer that holds a copy: its copy
    local = items_for_media_ids(media_ids)
    assert [p and p["kind"] for p in native_plays(local, "hqplayer", ep)] == ["hqp", "hqp"]
    assert native_plays(local, "browser", None) == [None, None]
    assert native_plays(local, "hqplayer", ep + 1) == [None, None]


def test_an_hqplayer_on_this_machine_is_never_synced(db, monkeypatch):
    """An HQPlayer on this machine — whatever the product — reads this
    node's own library: a sync refuses it before any row is minted,
    whatever its library lists. One on another machine has a library of
    its own, a Desktop included."""
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h5")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: LIBRARY)
    monkeypatch.setattr(hqp_library, "get_info",
                        lambda h, p: {"name": "STUDIO-PC", "product": "Signalyst HQPlayer Desktop"})
    stats = hqp_library.sync("localhost", 4321)
    assert (stats["refused"], stats["added"]) == ("here", 0)
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 0
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 0
    assert hqp_library.forget_missing("127.0.0.1", 4321)["refused"] == "here"
    assert not hqp_library.has_own_library("host.docker.internal")
    assert hqp_library.has_own_library("192.0.2.77")
    monkeypatch.setattr(hqp_library, "get_info",
                        lambda h, p: {"name": "LAPTOP", "product": "Signalyst HQPlayer Desktop"})
    assert hqp_library.sync("192.0.2.77", 4321)["added"] == 3
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 1


def test_a_chosen_hqplayer_is_registered_once_across_its_own_aliases(db, monkeypatch):
    """The Output picker registers every HQPlayer the owner chose, a Desktop
    included; this machine's aliases — localhost, the Docker host, its LAN
    address — are one HQPlayer and share the row, which keeps the address
    it was registered at. A sync still refuses the Desktop and leaves its
    row alone; a library row that moved away from that address loses it."""
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h0")
    monkeypatch.setattr(hqp_library, "get_info",
                        lambda h, p: {"name": "STUDIO-PC", "product": "Signalyst HQPlayer Desktop"})
    first = hqp_library.register("host.docker.internal", 4321)
    assert (first["name"], first["host"]) == ("STUDIO-PC", "host.docker.internal")
    again = hqp_library.register("localhost", 4321)
    assert (again["id"], again["host"]) == (first["id"], "host.docker.internal")
    assert hqp_library.endpoint_by_address("127.0.0.1", 4321)["id"] == first["id"]
    assert hqp_library.address_key("localhost", 4321) == hqp_library.address_key("host.docker.internal", 4321)
    assert hqp_library.address_key("192.168.1.53", 4321) == ("192.168.1.53", 4321)
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 1
    # the sync refuses an HQPlayer on this machine — and its own row keeps
    # its address
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: LIBRARY)
    assert hqp_library.sync("localhost", 4321)["refused"] == "here"
    assert _one(db, "SELECT host FROM hqp_endpoints") == "host.docker.internal"
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 0
    # a library row that moved away still names an address an HQPlayer on
    # this machine now answers at (its LAN address): that row is freed, the
    # local one keeps the alias it was registered at
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    assert hqp_library.sync(*PI)["added"] == 2
    monkeypatch.setattr(hqp_library, "get_info",
                        lambda h, p: {"name": "STUDIO-PC", "product": "Signalyst HQPlayer Desktop"})
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h0")
    monkeypatch.setattr(hqp_library, "has_own_library", lambda h: False)
    assert hqp_library.sync(*PI)["refused"] == "here"
    assert _one(db, "SELECT host FROM hqp_endpoints WHERE hqp_name = 'HQPlayerEmbedded'") is None
    assert _one(db, "SELECT host FROM hqp_endpoints WHERE hqp_name = 'STUDIO-PC'") == "host.docker.internal"
    # not answering: no row, no error — the choice stands
    def down(h, p):
        raise OSError("refused")
    monkeypatch.setattr(hqp_library, "get_info", down)
    assert hqp_library.register("192.168.1.99", 4321) is None
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 2


# -- HQP5-COMPAT-1 (B-253): an HQPlayer 5, whose protocol has no library hash --------------------

PI_5_INFO = {**PI_INFO, "version": "5.17.3", "engine": "5.36.3"}


def _no_hash_asked(h, p):
    raise AssertionError("an HQPlayer 5 was asked for its library hash")


def test_the_version_hqplayer_gives_decides_whether_it_speaks_5():
    assert hqp_library.speaks_5({"version": "5.17.3"})
    assert hqp_library.speaks_5({"version": "4.12"})
    assert not hqp_library.speaks_5({"version": "6"})
    assert not hqp_library.speaks_5({"version": "6.2.1"})
    # a build that names no major is asked as a 6
    assert not hqp_library.speaks_5({"version": ""})
    assert not hqp_library.speaks_5({})
    assert hqp_library.current_hash("192.0.2.1", 4321, {"version": "5.17.3"}) is None


def test_an_hqplayer_5_is_synced_whole_every_time_and_known_by_its_address(db, monkeypatch):
    """No hash: registered and imported as a 6 is, its row holding none; each
    sync reads the library whole (nothing new, nothing twice); at a new
    address it is a new library — its address is its identity."""
    monkeypatch.setattr(hqp_library, "library_hash", _no_hash_asked)
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_5_INFO)
    first = hqp_library.sync(*PI)
    assert (first["unchanged"], first["added"]) == (False, 2)
    ep = hqp_library.endpoint_by_address(*PI)
    assert (ep["library_hash"], ep["hqp_version"], ep["hqp_engine"]) == (None, "5.17.3", "5.36.3")
    assert hqp_library.synced(ep) and ep["library_read_rev"] == hqp_library.LIBRARY_READ_REV
    again = hqp_library.sync(*PI)
    assert (again["unchanged"], again["known"], again["added"]) == (False, 2, 0)
    assert _one(db, "SELECT count(*) FROM hqp_library_files") == 2
    # a DHCP lease later: nothing to know it by but its address — a new library
    moved = ("192.0.2.77", 4321)
    assert hqp_library.sync(*moved)["added"] == 2
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 2
    assert _one(db, "SELECT host FROM hqp_endpoints WHERE id = %s", ep["id"]) == PI[0]


def _checked(monkeypatch, info, current, first=True):
    """What request_sync's check starts at a link's first answer, or later."""
    started = []
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: info)
    monkeypatch.setattr(hqp_library, "library_hash", current)
    monkeypatch.setattr(hqp_library, "start_job", lambda h, p, **kw: started.append((h, p)))
    hqp_library.check_library(*PI, first=first)
    return started


def test_an_attach_syncs_an_imported_hqplayer_5_whole_and_a_6_only_when_its_hash_moved(db, monkeypatch):
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    # registered, never imported: the first import is the owner's button, a 5's too
    assert _checked(monkeypatch, PI_5_INFO, _no_hash_asked) == []
    assert hqp_library.endpoint_by_address(*PI)["last_synced_at"] is None
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_5_INFO)
    hqp_library.sync(*PI)
    # imported: a link's first answer from a 5 syncs it, never asking a
    # hash — and nothing after it does (a missed poll is a return: the
    # whole library each time)
    assert _checked(monkeypatch, PI_5_INFO, _no_hash_asked) == [PI]
    assert _checked(monkeypatch, PI_5_INFO, _no_hash_asked, first=False) == []
    # the same box updated to 6: its hash asked, and moved from none, synced once
    assert _checked(monkeypatch, PI_INFO, lambda h, p: "h1") == [PI]
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    hqp_library.sync(*PI)
    assert _checked(monkeypatch, PI_INFO, lambda h, p: "h1") == []
    assert _checked(monkeypatch, PI_INFO, lambda h, p: "h1", first=False) == []
    assert _checked(monkeypatch, PI_INFO, lambda h, p: "h2", first=False) == [PI]
    # a 6 that tells no hash this time: not followed as a 5 — and the hash
    # its library is known by across addresses stays, through a Sync too
    assert _checked(monkeypatch, PI_INFO, lambda h, p: None) == []
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: None)
    assert hqp_library.sync(*PI)["unchanged"] is False
    assert hqp_library.endpoint_by_address(*PI)["library_hash"] == "h1"


def test_another_hqplayer_at_a_synced_address_is_not_followed(db, monkeypatch):
    """The box at a synced library's address is another HQPlayer now (its
    product another — a 5 updated to a 6 named so, another box on the
    lease): its library is the owner's to import by Sync, never synced by an
    attach into a row minted behind their back."""
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: PRODIGY_ONLY)
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_5_INFO)
    monkeypatch.setattr(hqp_library, "library_hash", _no_hash_asked)
    hqp_library.sync(*PI)
    other = {**PI_INFO, "product": "Signalyst HQPlayer Embedded 6"}
    assert _checked(monkeypatch, other, lambda h, p: "h9") == []
    assert _one(db, "SELECT count(*) FROM hqp_endpoints") == 1


def test_a_library_imported_before_the_registry_is_stamped_synced_once(db, dsn):
    import db_migrate
    with db.cursor() as cur:
        cur.execute("INSERT INTO hqp_endpoints (name, host, port, library_hash) VALUES "
                    "('old', '192.0.2.1', 4321, 'h'), ('picked', '192.0.2.2', 4321, NULL)")
    conn = psycopg2.connect(dsn)
    try:
        assert db_migrate._stamp_synced_libraries(conn) == 1
        assert db_migrate._stamp_synced_libraries(conn) == 0
    finally:
        conn.close()
    assert hqp_library.synced(hqp_library.endpoint_by_address("192.0.2.1", 4321))
    assert not hqp_library.synced(hqp_library.endpoint_by_address("192.0.2.2", 4321))


def test_a_hash_request_answered_with_none_is_no_hash_and_a_value_not_a_token_an_error(db, monkeypatch):
    """A 6-numbered build that answers <LibraryGetHash/> with no value — a
    refusal, a request it does not know — is known by its address as a 5 is,
    with a warning, never left unregistered; a value that is no token is
    still refused, never stored."""
    answers = {"<GetInfo/>": b'<GetInfo name="HQPlayerEmbedded" product="Signalyst HQPlayer Embedded" '
                             b'version="6" engine="6.2.3"/>',
               "<LibraryGetHash/>": b'<LibraryGetHash result="Error"/>'}
    monkeypatch.setattr(hqp_library, "_command", lambda h, p, xml, timeout, limit=None: answers[xml])
    assert hqp_library.library_hash(*PI) is None
    ep = hqp_library.register(*PI)
    assert ep is not None and ep["library_hash"] is None
    answers["<LibraryGetHash/>"] = b'<LibraryGetHash value="\xc3\xa9t\xc3\xa9"/>'
    with pytest.raises(ConnectionError):
        hqp_library.library_hash(*PI)


# ─── A forget and a derive bounded by set (MEM-BOUND-1, B-373) ───────────
#
# PostgreSQL parses and plans an array literal element by element: a 35 000
# track library forgotten in one statement took 70 MB above a backend's own.
# Each statement names db_pool.ID_BATCH of the step's ids at most, and the
# step lands where one statement over the whole set lands.

def _shelf(albums, composers):
    """A LibraryGet of `albums` albums of two files each, file t of album i
    by `composers(i, t)`."""
    out = ['<?xml version="1.0" encoding="utf-8"?><LibraryGet>']
    for i in range(albums):
        out.append(f'<LibraryDirectory album="Shelf {i}" artist="Shelver {i % 2}" bits="16" channels="2" '
                   f'date="1990" genre="Rock" hash="s{i}" path="/shelf/Shelver {i % 2}/Shelf {i}" rate="44100">')
        for t in range(2):
            out.append(f'<LibraryFile hash="s{i}_{t}" length="200" name="0{t + 1}. Piece {t}.flac" number="{t + 1}" '
                       f'song="Piece {i}-{t}" composer="{composers(i, t)}"/>')
        out.append("</LibraryDirectory>")
    return "".join(out) + "</LibraryGet>\n"


class _Arrays:
    """Every statement the sessions send while entered, with its
    parameters: [(statement, {name: value})]."""

    def __enter__(self):
        from sqlalchemy import event
        from sqlalchemy.engine import Engine
        self.sent = []

        def seen(conn, cursor, statement, params, context, executemany):
            if isinstance(params, dict):
                self.sent.append((statement, dict(params)))
        self._off = lambda: event.remove(Engine, "before_cursor_execute", seen)
        event.listen(Engine, "before_cursor_execute", seen)
        return self

    def __exit__(self, *exc):
        self._off()

    def most(self, ids, where=""):
        """The most of `ids` one statement (whose text holds `where`) named."""
        ids = {str(i) for i in ids}
        return max((len({str(x) for x in v} & ids) for s, ps in self.sent if where in s for v in ps.values()
                    if isinstance(v, (list, tuple))), default=0)


def _state(s):
    """What a forget or a derive leaves: the catalogue's rows, and of each
    artist whether it stood before the transaction (a removed and re-minted
    artist loses its own facts)."""
    from sqlalchemy import text
    q = {
        "files": "SELECT id FROM hqp_library_files ORDER BY 1",
        "variants": "SELECT id, album_id::text FROM album_variants ORDER BY 1",
        "albums": "SELECT id::text FROM albums ORDER BY 1",
        "tracks": "SELECT id::text, title FROM tracks ORDER BY 1",
        "track_artists": "SELECT track_id::text, artist_id::text, role::text FROM track_artists ORDER BY 1, 2, 3",
        "credits": "SELECT track_id::text, artist_id::text, role::text, source::text, position "
                   "FROM track_credits ORDER BY 1, 3, 4, 5",
        "artists": "SELECT id::text, name, created_at < now() FROM artists ORDER BY 1",
        "credits_due": "SELECT track_id::text FROM credits_due ORDER BY 1",
    }
    return {k: [tuple(r) for r in s.execute(text(v))] for k, v in q.items()}


def _twice(monkeypatch, step):
    """`step(session)` from one state twice — every id in one statement, then
    one id a statement — each rolled back: [(its result, the state it left)]."""
    import database
    import db_pool
    out = []
    for batch in (10 ** 9, 1):
        monkeypatch.setattr(db_pool, "ID_BATCH", batch)
        with database.SessionLocal() as s:
            got = step(s)
            out.append((got, _state(s)))
            s.rollback()
    return out


def _shelf_with_rips(db, monkeypatch):
    """Six albums at the HQPlayer, the first two ripped here too under other
    composers, a third's first piece played here (it outlives its files)."""
    from scanner import LOCAL_FILES, import_metadata
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "fetch_library",
                        lambda h, p: _shelf(6, lambda i, t: f"Composer {(i + t) % 4}"))
    assert hqp_library.sync(*PI)["added"] == 12
    rips = []
    for i in range(2):
        for t in range(2):
            d = f"E:/Music/Shelver {i % 2}/Shelf {i}"
            rips.append((d, {"file_path": f"{d}/0{t + 1}. Piece {t}.flac", "title": f"Piece {i}-{t}",
                             "artist": f"Shelver {i % 2}", "album_artist": f"Shelver {i % 2}",
                             "album": f"Shelf {i}", "date": "1990", "release_year": 1990, "genre": "Rock",
                             "track_number": t + 1, "disc_number": 1, "duration_seconds": 200.0,
                             "composers": [f"Writer {t}", f"Composer {(i + t + 1) % 4}"],
                             "file_format": "FLAC", "is_lossless": True, "sample_rate": 96000,
                             "bit_depth": 24}))
    import_metadata(rips, sink=LOCAL_FILES, stats={})
    with db.cursor() as c:
        c.execute("""INSERT INTO local_play_stats (track_id, play_count)
                     SELECT track_id, 1 FROM hqp_library_files WHERE raw_track_name = 'Piece 2-0'""")


@pytest.mark.parametrize("since", [False, True])
def test_a_forget_names_a_part_of_its_set_a_statement_and_lands_as_one_statement_would(db, monkeypatch, since):
    from datetime import datetime, timezone
    from sqlalchemy import text
    import db_pool
    _shelf_with_rips(db, monkeypatch)
    with db.cursor() as c:
        c.execute("SELECT id FROM hqp_library_files WHERE raw_album <> 'Shelf 5'")
        gone = [r[0] for r in c.fetchall()]
    at = datetime(2000, 1, 1, tzinfo=timezone.utc) if since else None
    (whole, whole_state), (parted, parted_state) = _twice(monkeypatch, lambda s: hqp_library._forget(s, gone, at))
    assert parted == whole and parted_state == whole_state
    assert whole["forgotten"] == 10 and whole["orphan_tracks"] == 5      # the ripped four and the played one stay
    # the ripped tracks take their rips' composers; one nothing names any more is gone
    names = dict((a, n) for a, n, _old in whole_state["artists"])
    credited = {(t, names[a]) for t, a, _r, _s, _p in whole_state["credits"]}
    assert {n for _t, n in credited} >= {"Writer 0", "Writer 1"}
    assert "Composer 0" not in names.values()          # the forgotten copies named it alone

    import database
    monkeypatch.setattr(db_pool, "ID_BATCH", 3)
    with database.SessionLocal() as s:
        ids = {"files": gone,
               "tracks": [r[0] for r in s.execute(text(
                   "SELECT DISTINCT track_id FROM hqp_library_files WHERE id = ANY(:g)"), {"g": gone})],
               "variants": [r[0] for r in s.execute(text(
                   "SELECT DISTINCT album_variant_id FROM hqp_library_files WHERE id = ANY(:g)"), {"g": gone})],
               "albums": [r[0] for r in s.execute(text("SELECT id FROM albums"))]}
        artists = [r[0] for r in s.execute(text("SELECT id FROM artists"))]
        with _Arrays() as sent:
            hqp_library._forget(s, gone, at)
        s.rollback()
    # a part's credits name its tracks' artists, however many: the removals
    # of artists name ID_BATCH at most
    most = {**{k: sent.most(v) for k, v in ids.items()}, "artists": sent.most(artists, "DELETE FROM artists")}
    assert max(most.values()) == 3, most


def test_a_derive_judges_an_artist_once_every_part_is_written(db, monkeypatch):
    """Two tracks trade their composers and a third's leaves for one of
    them: whichever part writes first, the artist it drops is the other's
    now, and stays, the row as it was; one nothing names any more goes."""
    import credits
    import db_pool
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "fetch_library",
                        lambda h, p: _shelf(2, lambda i, t: [["Ann Archer", "Bo Brook"], ["Cy Cole", "Di Dale"]][i][t]))
    hqp_library.sync(*PI)
    with db.cursor() as c:
        c.execute("""UPDATE hqp_library_files SET raw_composers = CASE raw_track_name
                         WHEN 'Piece 0-0' THEN ARRAY['Bo Brook'] WHEN 'Piece 0-1' THEN ARRAY['Ann Archer']
                         WHEN 'Piece 1-0' THEN ARRAY['Ann Archer'] ELSE raw_composers END""")
        c.execute("SELECT track_id::text FROM hqp_library_files")
        tids = [r[0] for r in c.fetchall()]
    (whole, whole_state), (parted, parted_state) = _twice(
        monkeypatch, lambda s: credits.derive_composers(s, tids))
    assert parted == whole and parted_state == whole_state
    names = {n: old for _a, n, old in whole_state["artists"]}
    assert names["Ann Archer"] and names["Bo Brook"]           # the rows that stood before, kept
    assert "Cy Cole" not in names and names["Di Dale"]         # Piece 1-0's old composer, swept
    import database
    monkeypatch.setattr(db_pool, "ID_BATCH", 1)
    with database.SessionLocal() as s:
        with _Arrays() as sent:
            credits.derive_composers(s, tids)
        s.rollback()
    assert sent.most(tids) == 1


def test_an_import_settles_its_copies_a_part_of_its_set_a_statement(db, monkeypatch):
    """The settle at an import's end reads its copies, their tracks' slots
    and their albums db_pool.ID_BATCH at a time (a 35 000-file import's
    settle took 45 MB above a backend's own in one statement)."""
    import db_pool
    monkeypatch.setattr(db_pool, "ID_BATCH", 3)
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: _shelf(6, lambda i, t: f"Composer {t}"))
    with _Arrays() as sent:
        assert hqp_library.sync(*PI)["added"] == 12
    with db.cursor() as c:
        c.execute("SELECT id::text FROM tracks UNION ALL SELECT id::text FROM albums "
                  "UNION ALL SELECT id::text FROM album_variants")
        ids = [r[0] for r in c.fetchall()]
    assert sent.most(ids) == 3


def test_a_resync_touches_its_known_files_a_part_at_a_time(db, monkeypatch):
    """A resync's writes over the files it knows — seen, their album tags,
    their composers as read now — name db_pool.ID_BATCH files a statement
    (one statement over a 35 000-file library's took 40 MB above a backend's
    own)."""
    import json
    import db_pool
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: _shelf(6, lambda i, t: f"Composer {t}"))
    hqp_library.sync(*PI)
    monkeypatch.setattr(db_pool, "ID_BATCH", 3)
    from contextlib import contextmanager
    named = []
    real = hqp_library.transaction

    class Seen:
        def __init__(self, cur):
            self.cur = cur

        def execute(self, sql, params=None):
            named.extend(len(v) for v in (params or {}).values() if isinstance(v, list))
            return self.cur.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self.cur, name)

    @contextmanager
    def transaction(*a, **k):
        with real(*a, **k) as cur:
            yield Seen(cur)
    monkeypatch.setattr(hqp_library, "transaction", transaction)
    with _Arrays() as sent:
        assert hqp_library.sync(*PI, force=True)["known"] == 12
    named += [len(json.loads(v)) for _s, ps in sent.sent for v in ps.values()
              if isinstance(v, str) and v.startswith("[")]
    assert named and max(named) == 3


def test_a_rederive_of_comma_names_reads_a_part_at_a_time_and_derives_as_one_read_would(db, monkeypatch):
    """When what the node knows of names changes, every comma track's
    composers are read again: db_pool.ID_BATCH tracks a statement, every
    part before any derive, and the tracks the rule now names otherwise
    derive as after one read of them all."""
    import credits
    import db_pool
    from tests.mb_fakes import Slice, mbid
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: _shelf(
        3, lambda i, t: ["Bach, Johann Sebastian", "Lerner, Loewe", "Gould, Glenn"][i] if t else "Writer"))
    hqp_library.sync(*PI)
    with db.cursor() as c:      # the MB rows that arrive say Bach's sort form is one name
        c.execute("TRUNCATE mb_artist CASCADE")
        Slice(c).artist(mbid(), "Johann Sebastian Bach", sort_name="Bach, Johann Sebastian")
        c.execute("SELECT DISTINCT track_id::text FROM hqp_library_files")
        tids = [r[0] for r in c.fetchall()]
    (whole, whole_state), (parted, parted_state) = _twice(monkeypatch, credits.rederive_commas)
    assert whole == 1 and (parted, parted_state) == (whole, whole_state)
    import database
    monkeypatch.setattr(db_pool, "ID_BATCH", 1)
    with database.SessionLocal() as s:
        with _Arrays() as sent:
            credits.rederive_commas(s)
        s.rollback()
    assert sent.most(tids) == 1



def test_a_rederive_judges_an_artist_once_across_a_set_spanning_parts(db, monkeypatch):
    """The comma tracks the rule now names otherwise derive as one set: the
    first stores a composer its tags no longer name, the second's tags name
    it and its row lost it. One id a part, the composer is still judged once
    every part is written — it stays the row it was, as one statement over
    both leaves it (a derive a part, it went with the first and was minted
    again by the second)."""
    import credits
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: _shelf(
        2, lambda i, t: ["Lerner, Loewe", "Gould, Glenn"][i] if t == 0 else "Writer"))
    hqp_library.sync(*PI)
    with db.cursor() as c:
        c.execute("SELECT DISTINCT track_id::text FROM hqp_library_files WHERE raw_composers[1] LIKE '%,%' "
                  "ORDER BY 1")
        first, second = [r[0] for r in c.fetchall()]
        c.execute("SELECT artist_id::text FROM track_credits WHERE track_id = %s AND position = 0", (second,))
        (named,) = c.fetchone()
        c.execute("DELETE FROM track_credits WHERE track_id = %s AND artist_id = %s", (second, named))
        c.execute("""INSERT INTO track_credits (track_id, role, artist_id, source, position)
                     SELECT %s, 'composer', %s, 'tag', max(position) + 1 FROM track_credits
                      WHERE track_id = %s""", (first, named, first))
        c.execute("UPDATE artists SET created_at = created_at - interval '1 day'")
    (whole, whole_state), (parted, parted_state) = _twice(monkeypatch, credits.rederive_commas)
    assert whole == 2
    assert (named, True) in {(a, before) for a, _n, before in whole_state["artists"]}
    assert (parted, parted_state) == (whole, whole_state)

def test_a_settle_reads_an_album_whose_discs_fall_in_two_parts_once(db, monkeypatch):
    """Two disc folders of one album at the HQPlayer are two variants: a part
    a variant reads its whole album, and a later part's read of it is not
    taken again — the copy's files are four, each once, and the settle lands
    where a read of both variants at once lands."""
    import db_pool
    from canon import occurrence
    two_discs = ('<?xml version="1.0" encoding="utf-8"?><LibraryGet>' + "".join(
        f'<LibraryDirectory album="Twice" artist="Doubler" bits="16" channels="2" date="1990" genre="Rock" '
        f'hash="t{d}" path="/shelf/Doubler/Twice/CD{d}" rate="44100">'
        f'<LibraryFile hash="t{d}1" length="200" name="01. Intro.flac" number="1" song="Intro"/>'
        f'<LibraryFile hash="t{d}2" length="210" name="02. Theme.flac" number="2" song="Theme"/>'
        "</LibraryDirectory>" for d in (1, 2)) + "</LibraryGet>\n")
    monkeypatch.setattr(hqp_library, "library_hash", lambda h, p: "h1")
    monkeypatch.setattr(hqp_library, "get_info", lambda h, p: PI_INFO)
    monkeypatch.setattr(hqp_library, "fetch_library", lambda h, p: two_discs)
    assert hqp_library.sync(*PI)["added"] == 4
    with db.cursor() as c:
        c.execute("SELECT id FROM album_variants ORDER BY id")
        variants = [r[0] for r in c.fetchall()]
    assert len(variants) == 2
    import database
    monkeypatch.setattr(db_pool, "ID_BATCH", 1)
    with database.SessionLocal() as s:
        files = [(f["tbl"], f["id"]) for fs in occurrence._copies(s, variants).values() for f in fs]
    assert len(files) == len(set(files)) == 4
    (whole, whole_state), (parted, parted_state) = _twice(
        monkeypatch, lambda s: occurrence.settle_copies(s, variants))
    assert (parted, parted_state) == (whole, whole_state)
