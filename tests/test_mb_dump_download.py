"""The MB dump archive (backend/mb_dump_load.py) resumes only into its own
version and is read only after the version's SHA-256 vouches for it. On
2026-10-20 an older dump's interrupted download, saved under the fixed name
mbdump.tar.bz2, was resumed with the newer dump's bytes: the spliced archive
failed a third of the way into the load — and would at every retry, since a
complete-size file answers the Range request with 416 and reads as done.

Against a local mirror that honours Range, as the MetaBrainz one does. The
last tests need PostgreSQL (a scratch database from the migrations): a
failed COPY leaves the table's rows and indexes as they were, whoever asks
during a COPY reads the old rows at once, and a failed pass leaves no
spooled member behind.
"""

import hashlib
import http.server
import io
import os
import sys
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

mb = pytest.importorskip("mb_dump_load")

OLD, NEW = "20261007-002148", "20261017-002244"
CORE_OLD = os.urandom(300_000)
CORE_NEW = os.urandom(300_000)       # the same length: a full-size file meets 416
DERIVED_NEW = os.urandom(50_000)
TAIL = 5_000                         # of a partial, 64 MB on a node


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    """A fullexport mirror on localhost: ``files`` maps a URL path to its
    bytes, ``seen`` records (path, Range header) per request."""
    files, seen = {}, []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            if not self.path.startswith("/none/"):
                seen.append((self.path, rng))
            body = files.get(self.path)
            if body is None:
                self.send_error(404)
                return
            start = int(rng.removeprefix("bytes=").split("-")[0]) if rng else 0
            if start >= len(body):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(body)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206 if rng else 200)
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.send_header("Content-Length", str(len(body) - start))
            self.end_headers()
            self.wfile.write(body[start:])

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    data = tmp_path / "mbdump"
    data.mkdir()
    monkeypatch.setattr(mb, "_METABRAINZ", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(mb, "_MIRROR", f"http://127.0.0.1:{server.server_port}/none")       # tests/test_mb_mirror.py
    monkeypatch.setattr(mb, "_DATA", str(data))
    monkeypatch.setattr(mb.dump_common, "_TAIL", TAIL, raising=False)
    yield SimpleNamespace(files=files, seen=seen, data=data)
    server.shutdown()
    server.server_close()


def _publish(m, version, core):
    m.files[f"/{version}/mbdump.tar.bz2"] = core
    m.files[f"/{version}/mbdump-derived.tar.bz2"] = DERIVED_NEW
    m.files[f"/{version}/SHA256SUMS"] = (
        f"{hashlib.sha256(DERIVED_NEW).hexdigest()} *mbdump-derived.tar.bz2\n"
        f"{hashlib.sha256(core).hexdigest()} *mbdump.tar.bz2\n").encode()


def test_an_older_dumps_partial_is_never_resumed_with_a_newer_dumps_bytes(mirror):
    _publish(mirror, NEW, CORE_NEW)
    (mirror.data / "mbdump.tar.bz2").write_bytes(CORE_OLD[:100_000])
    (mirror.data / f"mbdump-{OLD}.tar.bz2").write_bytes(CORE_OLD[:50_000])
    kept = {"indexes_mbdump.json": b"{}", "VERSION": OLD.encode(),
            f"mbdump-derived-{NEW}.tar.bz2": DERIVED_NEW[:10]}
    for name, body in kept.items():
        (mirror.data / name).write_bytes(body)

    path = mb.download(NEW, "mbdump")

    assert path == str(mirror.data / f"mbdump-{NEW}.tar.bz2")
    assert Path(path).read_bytes() == CORE_NEW
    assert (f"/{NEW}/mbdump.tar.bz2", None) in mirror.seen
    assert sorted(p.name for p in mirror.data.iterdir()) == sorted(
        [*kept, f"mbdump-{NEW}.tar.bz2"])


def test_the_download_makes_its_folder_and_those_above_it(mirror, monkeypatch, tmp_path):
    """An installed launcher has no data folder."""
    _publish(mirror, NEW, CORE_NEW)
    monkeypatch.setattr(mb, "_DATA", str(tmp_path / "app" / "data" / "mbdump"))
    assert Path(mb.download(NEW, "mbdump")).read_bytes() == CORE_NEW


def test_an_interrupted_download_of_the_same_version_resumes(mirror):
    _publish(mirror, NEW, CORE_NEW)
    (mirror.data / f"mbdump-{NEW}.tar.bz2").write_bytes(CORE_NEW[:123_456])

    path = mb.download(NEW, "mbdump")

    assert Path(path).read_bytes() == CORE_NEW
    assert (f"/{NEW}/mbdump.tar.bz2", f"bytes={123_456 - TAIL}-") in mirror.seen


@pytest.mark.parametrize("on_disk", [200_000, len(CORE_NEW), TAIL // 2], ids=["a part", "the whole", "less than a tail"])
def test_what_a_power_cut_left_at_a_partials_end_is_fetched_again(mirror, on_disk):
    """Its size was on the disk and its last bytes were zeros: 25 GB were fetched to their end and thrown away."""
    _publish(mirror, NEW, CORE_NEW)
    target = mirror.data / f"mbdump-{NEW}.tar.bz2"
    target.write_bytes(CORE_NEW[:on_disk - 2_000] + bytes(2_000))

    assert Path(mb.download(NEW, "mbdump")).read_bytes() == CORE_NEW

    asked = f"bytes={on_disk - TAIL}-" if on_disk > TAIL else None
    assert [rng for name, rng in mirror.seen if name.endswith("mbdump.tar.bz2")] == [asked]
    assert Path(mb.download(NEW, "mbdump")).read_bytes() == CORE_NEW
    assert mirror.seen[-1][1] == f"bytes={len(CORE_NEW)}-"          # its own work it goes on from as it stands


def test_a_complete_but_corrupt_archive_is_fetched_again_instead_of_loaded(mirror):
    """Kept, every retry would load the same bytes and fail at the same row."""
    _publish(mirror, NEW, CORE_NEW)
    target = mirror.data / f"mbdump-{NEW}.tar.bz2"
    target.write_bytes(CORE_OLD)

    assert Path(mb.download(NEW, "mbdump")).read_bytes() == CORE_NEW
    assert [rng for name, rng in mirror.seen if name.endswith("mbdump.tar.bz2")] == [
        f"bytes={len(CORE_OLD) - TAIL}-", None]


def test_each_archive_takes_its_own_checksum_line(mirror):
    _publish(mirror, NEW, CORE_NEW)
    assert mb.expected_sha256(NEW, "mbdump") == hashlib.sha256(CORE_NEW).hexdigest()
    assert mb.expected_sha256(NEW, "mbdump-derived") == hashlib.sha256(DERIVED_NEW).hexdigest()
    with pytest.raises(RuntimeError, match="no SHA-256"):
        mb.expected_sha256(NEW, "mbdump-edit")


def test_no_checksum_no_download(mirror):
    mirror.files[f"/{NEW}/mbdump.tar.bz2"] = CORE_NEW
    mirror.files[f"/{NEW}/SHA256SUMS"] = b"not a checksum line\n"
    (mirror.data / f"mbdump-{OLD}.tar.bz2").write_bytes(CORE_OLD[:10])

    with pytest.raises(RuntimeError, match="no SHA-256"):
        mb.download(NEW, "mbdump")
    assert [path for path, _ in mirror.seen] == [f"/{NEW}/SHA256SUMS"]
    assert [p.name for p in mirror.data.iterdir()] == [f"mbdump-{OLD}.tar.bz2"]


# ── against PostgreSQL ───────────────────────────────────────────────────────

@pytest.fixture
def pool(scratch_dsn, monkeypatch):
    import db_pool
    pool = db_pool.WaitedPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    yield scratch_dsn
    pool.closeall()


def _archive(data, members):
    """The core archive at NEW holding ``members`` (basename, COPY text) in
    the order given."""
    with tarfile.open(data / f"mbdump-{NEW}.tar.bz2", "w:bz2") as tar:
        for name, text in members:
            info = tarfile.TarInfo(f"mbdump/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))


def test_a_failed_copy_keeps_the_old_rows_and_their_indexes(pool, tmp_path, monkeypatch):
    import psycopg2
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    conn = psycopg2.connect(pool)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("INSERT INTO mb_area (id, name) VALUES (1, 'Ukraine'), (2, 'Japan')")
    cur.execute("CREATE INDEX test_mb_area_name ON mb_area (name)")
    indexes = "SELECT indexname FROM pg_indexes WHERE tablename = 'mb_area' ORDER BY 1"
    cur.execute(indexes)
    before = cur.fetchall()
    assert len(before) == 2   # the primary key's and ours
    # Three fields of mb_area's fourteen: the COPY fails on the second row.
    _archive(tmp_path, [("area", b"3\t\\N\tFrance" + b"\t\\N" * 11 + b"\n4\t\\N\tChad\n")])

    with pytest.raises(mb.BadArchive, match="missing data for column"):
        mb.stream_load("mbdump", NEW, tables=[("mb_area", "area")])

    cur.execute("SELECT id, name FROM mb_area ORDER BY id")
    assert cur.fetchall() == [(1, "Ukraine"), (2, "Japan")]
    cur.execute(indexes)
    assert cur.fetchall() == before
    cur.execute("SELECT pg_try_advisory_lock(%s)", (mb.MB_LOAD_LOCK_KEY,))
    assert cur.fetchone()[0] is True
    cur.execute("SELECT pg_advisory_unlock(%s)", (mb.MB_LOAD_LOCK_KEY,))
    conn.close()


def _made_of(cur, table):
    """What the catalogs hold of a table: its columns, keys, indexes, who
    may read it — by name, as another load, a backup and the assistant see
    them."""
    from desktop import db_init
    cur.execute("""
        SELECT array(SELECT concat_ws(' ', attname, format_type(atttypid, atttypmod), attnotnull,
                                      pg_get_expr(d.adbin, d.adrelid))
                       FROM pg_attribute LEFT JOIN pg_attrdef d ON d.adrelid = attrelid AND adnum = attnum
                      WHERE attrelid = %(t)s::regclass AND attnum > 0 AND NOT attisdropped
                      ORDER BY attnum),
               array(SELECT conname || ' ' || pg_get_constraintdef(oid) FROM pg_constraint
                      WHERE conrelid = %(t)s::regclass ORDER BY 1),
               array(SELECT indexdef FROM pg_indexes WHERE tablename = %(t)s ORDER BY 1),
               has_table_privilege(%(who)s, %(t)s, 'SELECT'),
               (SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = %(t)s::regclass)""",
                {"t": table, "who": db_init.ASSISTANT_ROLE})
    return cur.fetchone()


def test_an_artists_other_names_are_read_while_the_artists_are_copied(pool, tmp_path, monkeypatch):
    """A Play of a streamed track asks for an artist's other names. The load
    held MusicBrainz's artists for the whole COPY, a minute on a small board,
    and the Play with them (B-626): the old rows answer it until the new
    ones are in, and the table is the same but for its rows."""
    import db_pool
    import mb_local
    import psycopg2
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    # a wait for a lock is an error here, never a test that hangs
    impatient = db_pool.WaitedPool(1, 4, dsn=pool, options="-c lock_timeout=5s")
    monkeypatch.setattr(db_pool, "_pool", impatient)
    conn = psycopg2.connect(pool)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("INSERT INTO mb_artist (id, name) VALUES (1, 'Contemporary Noise Ensemble')")
    cur.execute("INSERT INTO mb_artist_alias (id, artist, name) VALUES (1, 1, 'Contemporary Noise Quintet')")
    cur.execute("CREATE TABLE mb_artist_loading (left_by text)")       # a load cut as it changed the places
    before = _made_of(cur, "mb_artist")
    assert before[3] and len(before[2]) > 5
    # The key's own build locks nobody out either: an index, then the constraint on it
    assert mb.live_index_ddl(conn, ["mb_artist"])["mb_artist"]["mb_artist_pkey"] == (
        "CREATE UNIQUE INDEX mb_artist_pkey ON public.mb_artist USING btree (id); "
        "ALTER TABLE mb_artist ADD CONSTRAINT mb_artist_pkey PRIMARY KEY USING INDEX mb_artist_pkey")
    none = r"\N"
    _archive(tmp_path, [("artist", "".join(
        "\t".join([str(i), f"7a0e6a7c-0000-4000-8000-{i:012d}", name, name, *[none] * 9, "", "0", none, "f",
                   none, none]) + "\n"
        for i, name in ((1, "Contemporary Noise Orchestra"), (2, "Sade"))).encode())])
    asked = []

    class Reader(mb.ProgressReader):
        def read(self, *a):
            if not asked:                       # the COPY has begun and holds what it holds
                asked.append(mb_local.artist_alt_names("Contemporary Noise Quintet"))
            return super().read(*a)
    monkeypatch.setattr(mb, "ProgressReader", Reader)
    try:
        mb.stream_load("mbdump", NEW, tables=[("mb_artist", "artist")])
        assert asked == [["Contemporary Noise Ensemble"]]
        assert mb_local.artist_alt_names("Contemporary Noise Quintet") == ["Contemporary Noise Orchestra"]
        assert _made_of(cur, "mb_artist") == before
        cur.execute(r"SELECT count(*) FROM pg_class WHERE relname LIKE '%\_loading%'")
        assert cur.fetchone()[0] == 0
    finally:
        cur.execute("DELETE FROM mb_artist_alias")
        cur.execute("DELETE FROM mb_artist")
        conn.close()
        impatient.closeall()


def test_a_failed_pass_leaves_no_spooled_member(pool, tmp_path, monkeypatch):
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    # The link member precedes url, as in the real core archive, so it is
    # spooled; the second url row is a field short, so the url COPY fails after it.
    _archive(tmp_path, [
        ("l_artist_url", b"100\t1\t7\t1\t0\t\\N\t0\t\t\n"),
        ("url", b"1\t\\N\thttps://jonhopkins.bandcamp.com/\t0\t\\N\n"
                b"2\t\\N\thttps://sade.bandcamp.com/\t0\n"),
    ])

    with pytest.raises(mb.BadArchive, match="missing data for column"):
        mb.stream_load("mbdump", NEW,
                       tables=[("mb_url", "url"), ("mb_l_artist_url", "l_artist_url")])
    assert not list(tmp_path.glob("spool_*"))


def test_the_voice_tables_load_from_an_archive_that_streams_them_before_link(pool, tmp_path, monkeypatch):
    """l_artist_artist and l_artist_recording precede link in the core
    archive: spooled, then filtered on the links kept — a vocal and a
    member-of-band one, not an instrument's."""
    import psycopg2
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    rel = "{}\t{}\t5\t6\t0\t\\N\t0\t\t\n"
    _archive(tmp_path, [
        ("l_artist_artist", (rel.format(1, 11) + rel.format(2, 12)).encode()),
        ("l_artist_recording", (rel.format(3, 10) + rel.format(4, 12)).encode()),
        ("link", b"10\t149\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t1\t\\N\tf\n"
                 b"11\t103\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t0\t\\N\tf\n"
                 b"12\t148\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t1\t\\N\tf\n"),
        ("link_attribute", b"10\t4\t\\N\n12\t229\t\\N\n"),
    ])

    mb.stream_load("mbdump", NEW, tables=[t for t in mb.TABLES if t[0] in (
        "mb_link", "mb_link_attribute", "mb_l_artist_artist", "mb_l_artist_recording")])

    conn = psycopg2.connect(pool)
    try:
        with conn.cursor() as cur:
            got = {}
            for t, col in (("mb_link", "id"), ("mb_link_attribute", "link"),
                           ("mb_l_artist_artist", "id"), ("mb_l_artist_recording", "id")):
                cur.execute(f"SELECT {col} FROM {t} ORDER BY 1")
                got[t] = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()
    assert got == {"mb_link": [10, 11], "mb_link_attribute": [10],
                   "mb_l_artist_artist": [1], "mb_l_artist_recording": [3]}
    assert not list(tmp_path.glob("spool_*"))
