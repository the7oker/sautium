"""scripts/lb-tables.py: ListenBrainz's statistics dump into the ready tables every node loads. The counts are sums over
the users, the same archive gives the same bytes on any machine, and what a node loads of them is what they say."""

import hashlib
import importlib.util
import io
import json
import random
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

zstandard = pytest.importorskip("zstandard")
_spec = importlib.util.spec_from_file_location("lb_tables", REPO_ROOT / "scripts" / "lb-tables.py")
T = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(T)

VERSION = "20261215-000003"
COMPUTED = int(datetime(2026, 10, 25, 4, tzinfo=timezone.utc).timestamp())
BOTH, ONE, UNKNOWN = (str(uuid.UUID(int=n)) for n in (0xA1, 0xA2, 0xA3))
HIS, HERS = str(uuid.UUID(int=0xB1)), str(uuid.UUID(int=0xB2))
USERS = [
    {"user_id": 1, "last_updated": COMPUTED - 86400 * 28,
     "artists": [(HIS, 7), (HERS, 1)], "recordings": [(BOTH, 3, [HIS]), (ONE, 1, [HERS, HIS])]},
    {"user_id": 2, "last_updated": COMPUTED,
     "artists": [(HIS, 4), (None, 9)], "recordings": [(BOTH, 4, [HIS]), (None, 99, []), (UNKNOWN, 2, None)]},
]


def _jsonl(docs) -> bytes:
    return b"".join(json.dumps(d).encode() + b"\n" for d in docs)


def _docs(users, kind):
    fields = {"artists": ("artist_mbid", "listen_count"),
              "recordings": ("recording_mbid", "listen_count", "artist_mbids", "artists")}[kind]

    def item(values):
        d = dict(zip(fields, values))
        if d.get("artists"):
            d["artists"] = [{"artist_credit_name": "x", "artist_mbid": a, "join_phrase": ""} for a in d["artists"]]
        return d
    return _jsonl({"user_id": u["user_id"], "last_updated": u["last_updated"], "data": [item(i) for i in u[kind]]}
                  for u in users)


def _archive(folder: Path, users=USERS, without: str = "", version=VERSION) -> Path:
    """As the dump tool packs it: a member a stat and range, one zstd stream."""
    poison = b"not for this reader\n"
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, text in (("artists_all_time", _docs(users, "artists")), ("artists_this_week", poison),
                           ("recordings_all_time", _docs(users, "recordings")), ("releases_all_time", poison)):
            if name != without:
                info = tarfile.TarInfo(f"listenbrainz-statistics-dump-{version}/lbdump/statistics/{name}.jsonl")
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text))
    folder.mkdir(exist_ok=True)
    path = folder / f"listenbrainz-statistics-dump-{version}.tar.zst"
    path.write_bytes(zstandard.ZstdCompressor().compress(raw.getvalue()))
    Path(f"{path}.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest())
    return path


def _texts(pack: Path) -> dict:
    with tarfile.open(pack) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar}


def _text(pack: Path, name: str) -> str:
    return zstandard.ZstdDecompressor().decompressobj().decompress(_texts(pack)[name]).decode()


def test_a_count_is_the_sum_over_the_users_and_the_pin_says_what_is_packed(scratch_dsn, tmp_path):
    archive, out = _archive(tmp_path), tmp_path / "out"
    pin = T.make(archive, scratch_dsn, out, None)
    pack = out / f"listenbrainz-statistics-tables-{VERSION}.tar"
    # An unmapped listen is nobody's; the rows go in the order of the artists, then of the recordings
    assert _text(pack, "recordings.tsv.zst") == (f"{UNKNOWN}\t2\t1\t{{}}\n{BOTH}\t7\t2\t{{{HIS}}}\n"
                                                 f"{ONE}\t1\t1\t{{{HERS},{HIS}}}\n")
    assert _text(pack, "artists.tsv.zst") == f"{HIS}\t11\t2\n{HERS}\t1\t1\n"
    assert pin == json.loads((out / "lb_tables.json").read_text())
    assert (pin["version"], pin["computed"], pin["size"]) == (VERSION, "2026-10-25", pack.stat().st_size)
    assert pin["sha256"] == hashlib.sha256(pack.read_bytes()).hexdigest()
    assert pin["archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert pin["url"].endswith(f"/lb-tables-{VERSION}/{pack.name}")
    for name, rows, listens in (("recordings", 3, 10), ("artists", 2, 12)):
        text = _text(pack, f"{name}.tsv.zst")
        assert pin[name] == {"rows": rows, "listens": listens, "sha256": hashlib.sha256(text.encode()).hexdigest()}
    with tarfile.open(pack) as tar:             # no hour of the making in it
        assert {m.mtime for m in tar} == {datetime(2026, 12, 15, 0, 0, 3, tzinfo=timezone.utc).timestamp()}
    notice = _texts(pack)["NOTICE"].decode()
    assert VERSION in notice and "CC0 1.0" in notice and "{" not in notice.replace("{artist MBIDs}", "")
    assert sorted(p.name for p in out.iterdir()) == ["lb_tables.json", pack.name]


def test_the_same_numbers_are_the_same_bytes(scratch_dsn, tmp_path):
    """Whoever makes them again compares two sums: neither the users' order nor the machine is in them."""
    users = [{"user_id": u, "last_updated": COMPUTED,
              "artists": [(str(uuid.uuid5(uuid.NAMESPACE_OID, f"a{n % 7}")), n + 1) for n in range(u, u + 40)],
              "recordings": [(str(uuid.uuid5(uuid.NAMESPACE_OID, f"r{n}")), n + 1,
                              [str(uuid.uuid5(uuid.NAMESPACE_OID, f"a{n % 7}"))]) for n in range(u, u + 40)]}
             for u in range(9)]
    first = T.make(_archive(tmp_path / "1", users), scratch_dsn, tmp_path / "out1", None)
    again = T.make(tmp_path / "1" / f"listenbrainz-statistics-dump-{VERSION}.tar.zst", scratch_dsn, tmp_path / "out2", None)
    assert first == again
    random.Random(4).shuffle(users)
    other = T.make(_archive(tmp_path / "3", users), scratch_dsn, tmp_path / "out3", None)
    assert other["archive_sha256"] != first["archive_sha256"]
    assert [other[k] for k in ("sha256", "recordings", "artists")] == [first[k] for k in ("sha256", "recordings", "artists")]


def test_the_summing_takes_a_gigabyte_whatever_the_server_allows(scratch_dsn, tmp_path):
    """December's real archive, 46 million items, ended the server at its first summing (2026-12-28)."""
    import psycopg2
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SET parallel_setup_cost = 0")
        cur.execute("SET parallel_tuple_cost = 0")
        cur.execute("SET min_parallel_table_scan_size = 0")
        T.stage(conn, _archive(tmp_path))
        T.export(conn, tmp_path)
        cur.execute("SELECT pg_size_bytes(current_setting('work_mem')) * current_setting('hash_mem_multiplier')::float")
        assert cur.fetchone()[0] <= 2 ** 30
        for _, table, _, _, query in T.MEMBERS.values():
            cur.execute(f"ANALYZE {table}")
            cur.execute(f"EXPLAIN {query}")
            assert "Gather" not in "".join(line for line, in cur.fetchall())
    conn.close()


@pytest.mark.parametrize("text", ["recordings", "artists"])
@pytest.mark.parametrize("what", ["rows", "listens"])
def test_a_tenth_gone_is_refused_until_it_is_explained(scratch_dsn, tmp_path, text, what):
    archive = _archive(tmp_path)
    now = T.make(archive, scratch_dsn, tmp_path / "out", None)
    last = {**now, "version": "20261101-000003", text: {**now[text], what: 2 * now[text][what]}}
    with pytest.raises(SystemExit, match=f"a tenth is gone: {text}: .* {what} against .* in 20261101-000003"):
        T.make(archive, scratch_dsn, tmp_path / "again", last)
    assert not (tmp_path / "again" / "lb_tables.json").exists()
    assert T.make(archive, scratch_dsn, tmp_path / "again", last, smaller_is_right=True) == now
    by = lambda n: {**now, text: {**now[text], what: n}}    # noqa: E731
    assert T.shrunk(by(1000), by(900)) is None and T.shrunk(by(1000), by(899))


def test_an_archive_that_is_not_metabrainzs_or_not_whole_makes_nothing(scratch_dsn, tmp_path):
    archive = _archive(tmp_path)
    Path(f"{archive}.sha256").write_text("0" * 64)
    with pytest.raises(SystemExit, match="is not MetaBrainz's"):
        T.make(archive, scratch_dsn, tmp_path / "out", None)
    with pytest.raises(SystemExit, match="the archive lacks .*recordings_all_time"):
        T.make(_archive(tmp_path, without="recordings_all_time"), scratch_dsn, tmp_path / "out", None)
    other = archive.rename(tmp_path / "dump.tar.zst")
    with pytest.raises(SystemExit, match="is not named as"):
        T.make(other, scratch_dsn, tmp_path / "out", None)


def test_a_node_loads_what_was_made(scratch_dsn, tmp_path, monkeypatch):
    """The one place where the two halves meet: names, columns and their order."""
    import sys
    sys.path.insert(0, str(REPO_ROOT / "backend"))
    lb = pytest.importorskip("lb_dump_load")
    import db_pool
    import psycopg2
    pin = T.make(_archive(tmp_path), scratch_dsn, tmp_path / "out", None)
    pool = db_pool.WaitedPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lb, "_DATA", str(tmp_path / "out"))
    monkeypatch.setattr(lb.published, "LB_PACKAGE", tmp_path / "out" / "lb_tables.json")
    monkeypatch.setattr(lb, "download_resumable", lambda *a, **k: None)
    conn = psycopg2.connect(scratch_dsn)
    try:
        assert lb.download_and_load()["rows"] == {"lb_recording": pin["recordings"]["rows"], "lb_artist": pin["artists"]["rows"]}
        with conn.cursor() as cur:
            cur.execute("SELECT recording_mbid::text, listen_count, user_count, artist_mbids::text[], dump_version "
                        "FROM lb_recording ORDER BY 1")
            assert cur.fetchall() == [(BOTH, 7, 2, [HIS], VERSION), (ONE, 1, 1, [HERS, HIS], VERSION),
                                      (UNKNOWN, 2, 1, [], VERSION)]
            cur.execute("SELECT artist_mbid::text, listen_count, user_count, dump_version FROM lb_artist ORDER BY 1")
            assert cur.fetchall() == [(HIS, 11, 2, VERSION), (HERS, 1, 1, VERSION)]
            cur.execute("SELECT indexname FROM pg_indexes WHERE tablename = ANY(%s) ORDER BY 1", (list(lb.TABLES),))
            assert [r[0] for r in cur.fetchall()] == ["idx_lb_recording_artists", "lb_artist_pkey", "lb_recording_pkey"]
            cur.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = ANY(%s) "
                        "AND column_name = 'dump_version' AND column_default IS NOT NULL", (list(lb.TABLES),))
            assert cur.fetchone()[0] == 0           # a slice's rows bring a version of their own
        # What its slices are signed under: the dump's version, which MetaBrainz published (P2P_NETWORK § LB slices)
        from desktop.p2p import lb_slice_queries
        assert lb.loaded_version() == lb_slice_queries.local_dump_available(conn) == VERSION
    finally:
        conn.close()
        pool.closeall()


# ── the reader ───────────────────────────────────────────────────────────────

def test_an_unmapped_item_is_dropped_and_a_credit_is_normalised():
    assert T.recording_item({"recording_mbid": None, "listen_count": 9}) is None
    assert T.recording_item({"recording_mbid": "bad", "listen_count": 9}) is None
    assert T.recording_item({"recording_mbid": BOTH, "listen_count": 0}) is None
    assert T.recording_item({"recording_mbid": "8A5F0F63-0D3B-4C4E-9B1D-1B2C3D4E5F60", "listen_count": "3",
                             "artist_mbids": [HIS.upper(), "nope", None], "artists": [{"artist_mbid": HERS}]}) == (
        "8a5f0f63-0d3b-4c4e-9b1d-1b2c3d4e5f60", 3, f"{{{HIS}}}", "{}")
    assert T.recording_item({"recording_mbid": BOTH, "listen_count": 2, "artist_mbids": None, "artists": None}) == (
        BOTH, 2, "{}", "{}")
    assert T.artist_item({"artist_mbid": HIS, "listen_count": 5}) == (HIS, 5)
    assert T.artist_item({"artist_mbid": None, "listen_count": 5}) is None
    assert T.artist_item({"artist_mbid": HIS, "listen_count": "x"}) is None


def _made(users, dsn, tmp_path) -> dict:
    """{recording: (listens, listeners, credit)} of what is made of `users`' recordings."""
    T.make(_archive(tmp_path, [{"last_updated": COMPUTED, "artists": [(HIS, 1)], **u} for u in users]), dsn,
           tmp_path / "out", None)
    text = _text(tmp_path / "out" / f"listenbrainz-statistics-tables-{VERSION}.tar", "recordings.tsv.zst")
    return {mbid: (int(n), int(users), credit) for mbid, n, users, credit in
            (line.split("\t") for line in text.splitlines())}


@pytest.mark.parametrize("lists, credit", [
    ([[HIS], [], [HIS]], [HIS]),                    # one list without it took the credit from 9,760 others
    ([[HERS], [HIS], [HERS]], [HERS]),
    ([[HERS], [HIS], [], [], []], [HIS]),           # none is no candidate, and of two that tie the smaller
    ([[HIS, HERS], [HIS], [HERS, HIS], [HIS, HERS]], [HIS, HERS]),
    ([[], []], [])])
def test_a_credit_is_the_one_most_lists_have(scratch_dsn, tmp_path, lists, credit):
    made = _made([{"user_id": n, "recordings": [(BOTH, 5, ids)]} for n, ids in enumerate(lists)], scratch_dsn, tmp_path)
    assert made == {BOTH: (5 * len(lists), len(lists), "{" + ",".join(credit) + "}")}


@pytest.mark.parametrize("lists, credit", [
    ([([], [HERS, HIS]), ([], [HERS, HIS]), ([], [HIS])], [HERS, HIS]),     # in the order the item names them
    ([([], [HERS]), ([], [HERS]), ([HIS], [HERS])], [HIS]),                 # a list's own credit goes before
    ([([], None), ([], [HERS]), ([], [])], [HERS])])
def test_where_no_list_has_a_credit_the_items_own_artists_are_it(scratch_dsn, tmp_path, lists, credit):
    users = [{"user_id": n, "recordings": [(BOTH, 1, ids, named)]} for n, (ids, named) in enumerate(lists)]
    assert _made(users, scratch_dsn, tmp_path)[BOTH][2] == "{" + ",".join(credit) + "}"


def test_a_user_who_has_a_recording_twice_is_one_listener(scratch_dsn, tmp_path):
    """23,748 of the 101,313 users of December's have one: "lower bounds" said of the listeners was not true."""
    made = _made([{"user_id": 1, "recordings": [(BOTH, 5, []), (ONE, 1, [HIS]), (BOTH, 3, [HERS])]},
                  {"user_id": 2, "recordings": [(BOTH, 2, [])]}], scratch_dsn, tmp_path)
    assert made == {BOTH: (10, 2, f"{{{HERS}}}"), ONE: (1, 1, f"{{{HIS}}}")}
    T.make(_archive(tmp_path, [{"user_id": 1, "last_updated": COMPUTED, "recordings": [],
                                "artists": [(HIS, 7), (HERS, 1), (HIS, 2)]}]), scratch_dsn, tmp_path / "2", None)
    assert _text(tmp_path / "2" / f"listenbrainz-statistics-tables-{VERSION}.tar", "artists.tsv.zst") == (
        f"{HIS}\t9\t1\n{HERS}\t1\t1\n")


def test_item_rows_read_one_document_per_line_and_end_on_row_boundaries():
    docs = [{"user_id": 1, "data": [{"recording_mbid": BOTH, "listen_count": 3, "artist_mbids": [HIS]},
                                    {"recording_mbid": None, "listen_count": 9},
                                    {"recording_mbid": ONE, "listen_count": 2}]},
            {"user_id": 2, "data": []}, {"user_id": 3}]
    rows = T.ItemRows(io.BytesIO(_jsonl(docs)), T.recording_item)
    out = b""
    while chunk := rows.read(16):
        assert chunk.endswith(b"\n")
        out += chunk
    assert out.count(b"\n") == 2
    assert (rows.docs, rows.seen, rows.kept, rows.rows) == (3, 3, 2, 2)


# ── is there anything to make ────────────────────────────────────────────────

LISTING = """<html><body><pre><a href="../">../</a>
<a href="listenbrainz-dump-2647-20260901-000002-full/">listenbrainz-dump-2647-20260901-000002-full/</a>       03-Sep-2026 13:02       -
<a href="listenbrainz-dump-2663-20260915-000002-full/">listenbrainz-dump-2663-20260915-000002-full/</a>       17-Sep-2026 16:59       -
</pre></body></html>"""

COMPLETE = """<a href="listenbrainz-listens-dump-2663-20260915-000002-full.tar.zst">l</a>
<a href="listenbrainz-statistics-dump-20260915-000002.tar.zst">s</a>
<a href="listenbrainz-statistics-dump-20260915-000002.tar.zst.md5">m</a>
<a href="listenbrainz-statistics-dump-20260915-000002.tar.zst.sha256">h</a>"""


def test_the_listing_gives_the_newest_export_and_only_a_whole_one():
    from desktop.p2p import published
    assert published.parse_listing(LISTING) == [
        (2663, "listenbrainz-dump-2663-20260915-000002-full"),
        (2647, "listenbrainz-dump-2647-20260901-000002-full"),
    ]
    assert published.parse_listing("<pre></pre>") == []
    assert published.parse_directory(COMPLETE) == (
        "20260915-000002", "listenbrainz-statistics-dump-20260915-000002.tar.zst")
    assert published.parse_directory(COMPLETE.replace(".tar.zst.sha256", ".tar.zst.sha256.tmp")) is None
    assert published.parse_directory("<a href=\"listenbrainz-listens-dump-1-2-full.tar.zst\">l</a>") is None


@pytest.mark.parametrize("last,made,says", [
    (None, "2026-10-25", "MAKE"),
    ("2026-10-25", "2026-10-25", "Nothing to make"),                    # every dump since that day has the same ones
    ("2026-10-25", "2026-12-10", "MAKE"),
    ("2026-10-25", "2026-12-20", "Not yet")])                           # ListenBrainz has them, its dump of the 15th not
def test_new_numbers_ask_for_a_package_and_not_a_new_dump(last, made, says):
    made = datetime.fromisoformat(made).replace(hour=4, tzinfo=timezone.utc)
    assert T.verdict(last and {"computed": last}, VERSION, made).startswith(says)
