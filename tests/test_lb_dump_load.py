"""backend/lb_dump_load without a database: the package the tree names, the
fail-closed checksum, what is held against an archive and what is not, and
the files a download leaves or takes."""

import hashlib
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
L = pytest.importorskip("lb_dump_load")


def test_the_tree_names_one_package_and_how_large_it_is():
    """The rows say its size before anything is fetched (desktop/dump_sizes.py), the signed release vouches for its
    sum, and its file is the one its address ends with."""
    pinned = L.package()
    assert re.fullmatch(r"\d{8}-\d{6}", pinned["version"]) and L.latest_version() == pinned["version"]
    assert all(re.fullmatch(r"[0-9a-f]{64}", said) for said in (
        pinned["sha256"], pinned["archive_sha256"], pinned["recordings"]["sha256"], pinned["artists"]["sha256"]))
    assert pinned["url"].startswith("https://")
    assert pinned["url"].rsplit("/", 1)[1] == Path(L._package_path(pinned["version"])).name
    assert L.SIZES.archive == pytest.approx(pinned["size"] / 1e9, abs=0.02)
    assert pinned["recordings"]["rows"] > 5_000_000 and pinned["computed"] < pinned["version"][:4] + "-12-31"


def test_checksum_verification_fails_closed(tmp_path):
    from dump_common import sha256_file, verify_sha256
    p = tmp_path / "a.bin"
    p.write_bytes(b"listenbrainz")
    digest = sha256_file(str(p))
    verify_sha256(str(p), digest.upper())
    with pytest.raises(RuntimeError):
        verify_sha256(str(p), "0" * 64)


@pytest.mark.parametrize("fault,its_own", [
    ("no JSON", True), ("a letter in a number", True), ("no room in the database", False),
    ("the disk cannot be read", False), ("the server went away", False), ("the node stops", False)])
def test_only_what_the_archive_holds_is_held_against_it(fault, its_own):
    """psycopg2 makes a QueryCanceled of an error of who it reads: the reader keeps the first one."""
    import errno
    import dump_common
    import psycopg2
    raised = {"no JSON": lambda: json.loads("{"),
              "the disk cannot be read": lambda: (_ for _ in ()).throw(OSError(errno.EIO, "Input/output error"))}
    server = {"a letter in a number": psycopg2.errors.InvalidTextRepresentation("invalid input syntax"),
              "no room in the database": psycopg2.errors.DiskFull("could not extend file"),
              "the server went away": psycopg2.OperationalError("server closed the connection unexpectedly"),
              "the node stops": psycopg2.errors.QueryCanceled("canceling statement due to user request")}

    class Rows:
        def read(self, size):
            return raised[fault]()

    class Cursor:
        def copy_expert(self, statement, rows):
            if fault in server:
                raise server[fault]
            try:
                rows.read(8192)
            except Exception as e:
                raise psycopg2.errors.QueryCanceled(f"COPY from stdin failed: error in .read() call: {e}")
    with pytest.raises(Exception) as said:
        dump_common.copy_rows(Cursor(), "COPY t FROM STDIN", Rows(), "/x/dump.tar.zst")
    assert isinstance(said.value, dump_common.BadArchive) is its_own
    if not its_own:
        assert said.value is server.get(fault) or said.value.errno == errno.EIO


def test_an_older_archives_partial_goes_before_the_download(tmp_path, monkeypatch):
    """H7 of PRECHECK-1: 15 GB of a version nobody would finish stayed for
    good, and the disk check took it for progress of the new one."""
    monkeypatch.setattr(L, "_DATA", str(tmp_path))
    older = (tmp_path / "listenbrainz-statistics-dump-20261215-000003.tar.zst",      # of a Sautium of before
             Path(L._package_path("20261201-000003")))
    new = Path(L._package_path("20261215-000003"))
    for old in older:
        old.write_bytes(b"x" * 1000)
    new.write_bytes(b"the new one, part")
    (tmp_path / "notes.txt").write_text("not an archive")
    body = b"the new one, whole"

    def fetch(url, path, *a, **k):
        assert not any(old.exists() for old in older) and Path(path) == new and new.exists()
        new.write_bytes(body)
    monkeypatch.setattr(L, "download_resumable", fetch)
    digest = hashlib.sha256(body).hexdigest()
    assert L.download({"version": "20261215-000003", "url": "http://releases/new", "sha256": digest}) == str(new)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([new.name, "notes.txt"])


def test_disk_budget_shape(monkeypatch):
    monkeypatch.setattr("dump_common.free_in_database", lambda: None)
    monkeypatch.setattr(L, "stats", lambda: {"size_bytes": 0, "begun_bytes": 0})
    monkeypatch.setattr(L, "working_bytes", lambda: 0)
    b = L.disk_budget()
    assert set(b) == {"download_gb", "required_gb", "free_gb", "kept_gb", "kept_for", "where", "unknown", "can_fit"}
    assert b["where"] == "archive" and b["required_gb"] >= L.SIZES.archive
    assert b["download_gb"] == 0.2              # before a byte of it is here: not "nothing left"
