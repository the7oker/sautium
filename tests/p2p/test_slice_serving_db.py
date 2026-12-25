"""What a dump node builds and keeps for strangers (desktop/p2p/
mb_slice_queries.serve_slices, desktop/p2p/lb_slice_queries.serve_slices),
on a real PostgreSQL built from the migrations — skipped without a cluster:
one subtree per match set, whatever the spelling asked, and only a few
spellings kept, each the blob its own build would make; a zero-match served
signed and never kept; a name past the rules or the build budget is
`missing`, with no build — only a build that found something counts, and a
requester has a share of the minute; a name_key is answered once and an
answer is bounded; a blob cut from an earlier dump is rebuilt and replaced;
LB builds share the loader's lock among themselves. Every entry of the node's
own build carries its birth certificate, and a node without one serves none."""

import base64
import os
import sys
import uuid
from pathlib import Path

import psycopg2
import pytest

REPO = Path(__file__).resolve().parents[2]
for _p in (REPO, REPO / "backend"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from desktop.p2p import lb_slice_queries as lb  # noqa: E402
from desktop.p2p import mb_slice_queries as q  # noqa: E402
from tests.slice_certs import certificate, trust  # noqa: E402

BUILD = q.get_slice_one

ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
DBNAME = "sautium_slice_serving_test"
KEY = ed25519.Ed25519PrivateKey.generate()
PUB = KEY.public_key().public_bytes_raw().hex()
OWN_CERT = (certificate(PUB), None)          # this node's certificate and, for `pow`, its proof
VERSION = "20261101-001500"


@pytest.fixture(autouse=True)
def _authority(monkeypatch):
    trust(monkeypatch)


@pytest.fixture(scope="module")
def dsn():
    try:
        admin = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the slice serving test: {e}")
    admin.autocommit = True
    from desktop import db_init, node_backup as nb
    nb._drop_database(admin, DBNAME)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {DBNAME}")
    c = psycopg2.connect(dbname=DBNAME, **PG)
    db_init.apply_migrations(c)
    c.commit()
    with c.cursor() as cur:
        cur.execute("""INSERT INTO mb_artist (id, gid, name, sort_name)
                       VALUES (1, %s, 'Sigur Rós', 'Sigur Rós')""", (str(uuid.uuid4()),))
        cur.execute("""INSERT INTO mb_artist (id, gid, name, sort_name)
                       VALUES (2, %s, 'Simon & Garfunkel', 'Simon & Garfunkel')""", (str(uuid.uuid4()),))
        cur.execute("""INSERT INTO user_settings (key, value)
                       VALUES ('listenbrainz.db_version', %s::jsonb)""", (f'"{VERSION}"',))
        cur.execute("""INSERT INTO lb_recording (recording_mbid, listen_count, user_count,
                                                 artist_mbids, dump_version)
                       VALUES (%s, 10, 3, ARRAY[%s::uuid], %s)""",
                    (str(uuid.uuid4()), str(uuid.UUID(int=7)), VERSION))
    c.commit()
    c.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
    nb._drop_database(admin, DBNAME)
    admin.close()


@pytest.fixture
def conn(dsn):
    c = psycopg2.connect(dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("DELETE FROM mb_slice_blobs")
        cur.execute("DELETE FROM lb_slice_blobs")
    yield c
    c.close()


@pytest.fixture
def dump_node(monkeypatch):
    """A node holding the MB dump at VERSION, its builds counted."""
    monkeypatch.setattr(q, "local_dump_available", lambda conn: VERSION)
    monkeypatch.setattr(q, "dump_version_file", lambda: VERSION)
    monkeypatch.setattr(q, "_builds", q.BuildBudget(q.BUILD_CONCURRENCY, q.BUILDS_PER_MINUTE))
    builds = []
    real = q.get_slice_one
    monkeypatch.setattr(q, "get_slice_one",
                        lambda conn, name, ids=None: builds.append(name) or real(conn, name, ids))
    return builds


def _serve(conn, names, requester="", own_cert=OWN_CERT):
    return q.serve_slices(conn, names, KEY.sign, PUB, requester, own_cert, PUB)


def _blob(entry) -> bytes:
    import gzip
    return gzip.decompress(base64.b64decode(entry["blob_gz"]))


def _kept(conn) -> list:
    with conn.cursor() as cur:
        cur.execute("SELECT name_key FROM mb_slice_blobs ORDER BY name_key")
        return [r[0] for r in cur.fetchall()]


def _verifies(name, entry) -> bool:
    return q.verify_slice_entry(name, entry) is not None


def test_one_subtree_per_match_set_kept_under_musicbrainz_s_spellings_alone(conn, dump_node, monkeypatch):
    """The cache is no record of who asked what: a build is kept only under a
    spelling MusicBrainz itself has — the artist's name or an alias — and
    dated to the day; a requester's own spelling is served, cut from the
    kept subtree, and never kept."""
    monkeypatch.setattr(q, "VARIANTS_PER_MATCH", 2)
    spellings = ["Sigur Rós", "sigur ros", "SIGUR  RÓS"]              # three name_keys, one match set
    out = _serve(conn, spellings)
    assert out["missing"] == []
    assert all(_verifies(n, out["slices"][n]) for n in spellings)
    assert dump_node == ["Sigur Rós"]                     # one build for the three
    assert _kept(conn) == ["sigur rós"]                   # MusicBrainz's spelling alone
    for name in spellings:                                # a spelling cut from the stored subtree
        assert _blob(out["slices"][name]) == q.name_blob(name, BUILD(conn, name))
    again = _serve(conn, ["sigur ros"])                     # cut again from the kept one: no build
    assert _verifies("sigur ros", again["slices"]["sigur ros"]) and dump_node == ["Sigur Rós"]
    with conn.cursor() as cur:
        cur.execute("INSERT INTO mb_artist_alias (id, artist, name, sort_name) "
                    "VALUES (901, 1, 'Sigur Ros', 'Sigur Ros')")
    try:
        _serve(conn, ["SIGUR ROS"])                          # now one of MusicBrainz's spellings
        assert _kept(conn) == ["sigur ros", "sigur rós"]
        with conn.cursor() as cur:
            # The days the test ran in: two, where a midnight fell inside it (`conn` connects as it begins)
            cur.execute("SELECT bool_and(created_at IN (SELECT date_trunc('day', t) FROM pg_stat_activity, "
                        "unnest(ARRAY[backend_start, now()]) t WHERE pid = pg_backend_pid())) FROM mb_slice_blobs")
            assert cur.fetchone()[0] is True
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM mb_artist_alias WHERE id = 901")


def test_a_spelling_musicbrainz_lacks_is_built_once_and_kept_under_musicbrainz_s(conn, dump_node):
    """Asked first, a requester's spelling found no subtree to be cut from:
    its build is kept under the name MusicBrainz gives the same artists, so
    no ask of any spelling builds it again."""
    out = _serve(conn, ["sigur ros"])
    assert _verifies("sigur ros", out["slices"]["sigur ros"])
    assert dump_node == ["sigur ros"] and _kept(conn) == ["sigur rós"]
    again = _serve(conn, ["SIGUR ROS", "Sigur Rós"])
    assert all(_verifies(n, again["slices"][n]) for n in ("SIGUR ROS", "Sigur Rós"))
    assert dump_node == ["sigur ros"]                     # cut from the kept one, no build
    assert _blob(again["slices"]["Sigur Rós"]) == q.name_blob("Sigur Rós", BUILD(conn, "Sigur Rós"))


def test_a_name_key_is_answered_once_and_an_answer_is_bounded(conn, dump_node, monkeypatch):
    out = _serve(conn, ["Sigur Rós", "sigur rós", "Simon & Garfunkel"])
    assert sorted(out["slices"]) == ["Sigur Rós", "Simon & Garfunkel"]
    assert out["missing"] == ["sigur rós"]                # one name_key, asked again later
    monkeypatch.setattr(q, "ANSWER_MAX_BYTES", 1)
    out = _serve(conn, ["Sigur Rós", "Simon & Garfunkel"])
    assert list(out["slices"]) == ["Sigur Rós"] and out["missing"] == ["Simon & Garfunkel"]


def test_a_zero_match_is_served_signed_and_never_kept(conn, dump_node):
    out = _serve(conn, ["Nobody By This Name", "Nobody At All"])
    assert out["missing"] == []
    assert all(_verifies(n, e) for n, e in out["slices"].items())
    assert _kept(conn) == []


def test_a_build_carries_this_nodes_certificate_and_a_node_without_one_serves_none(conn, dump_node):
    out = _serve(conn, ["Sigur Rós"])
    entry = out["slices"]["Sigur Rós"]
    assert (entry["author_cert"], entry["author_proof"]) == OWN_CERT
    assert q.verify_slice_entry("Sigur Rós", entry)[2] == OWN_CERT[0]
    out = _serve(conn, ["Sigur Rós", "Nobody By This Name"], own_cert=None)
    assert out["slices"] == {} and out["missing"] == ["Sigur Rós", "Nobody By This Name"]
    out = lb.serve_slices(conn, [str(uuid.UUID(int=7))], None, KEY.sign, PUB, "", None, PUB)
    assert out["slices"] == {} and out["missing"] == [str(uuid.UUID(int=7))]


@pytest.mark.parametrize("name", ["x" * 256, "Bell\u0007", "[unknown]", "Various Artists"])
def test_a_name_past_the_rules_is_missing_with_no_build(conn, dump_node, name):
    out = _serve(conn, [name, "Simon & Garfunkel"])
    assert out["missing"] == [name] and "Simon & Garfunkel" in out["slices"]
    assert dump_node == ["Simon & Garfunkel"]


def test_a_build_past_the_budget_is_missing(conn, dump_node, monkeypatch):
    monkeypatch.setattr(q, "_builds", q.BuildBudget(1, 4))          # one a minute for any one requester
    nobody = [f"Unknown Name {i}" for i in range(5)]
    out = _serve(conn, nobody + ["Sigur Rós", "Simon & Garfunkel"], "a")
    assert sorted(out["slices"]) == sorted(nobody + ["Sigur Rós"])     # a zero-match costs no build
    assert out["missing"] == ["Simon & Garfunkel"]                    # a's share is spent
    assert list(_serve(conn, ["Simon & Garfunkel"], "b")["slices"]) == ["Simon & Garfunkel"]
    with conn.cursor() as cur:
        cur.execute("DELETE FROM mb_slice_blobs")
    monkeypatch.setattr(q, "_builds", q.BuildBudget(1, 1))
    assert list(_serve(conn, ["Sigur Rós"], "a")["slices"]) == ["Sigur Rós"]
    assert _serve(conn, ["Simon & Garfunkel"], "b")["missing"] == ["Simon & Garfunkel"]   # the minute is spent


def test_a_blob_cut_from_an_earlier_dump_is_rebuilt(conn, dump_node):
    one = q.get_slice_one(conn, "Sigur Rós")
    one["dump_version"] = "20200101-000000"
    blob = q.name_blob("Sigur Rós", one)
    import gzip
    q.store_slice_blob(conn, q.name_key("Sigur Rós"), "20200101-000000", PUB,
                       KEY.sign(q.receipt_message_for(blob)).hex(), gzip.compress(blob), cap=False)
    dump_node.clear()
    out = _serve(conn, ["Sigur Rós"])
    assert dump_node == ["Sigur Rós"]
    assert out["slices"]["Sigur Rós"]["dump_version"] == VERSION
    with conn.cursor() as cur:
        cur.execute("SELECT dump_version, match_key FROM mb_slice_blobs")
        assert cur.fetchall() == [(VERSION, q.match_key([1]))]


def test_an_earlier_dumps_blob_is_replaced_when_its_match_set_is_full(conn, dump_node, monkeypatch):
    import gzip
    monkeypatch.setattr(q, "VARIANTS_PER_MATCH", 1)
    with conn.cursor() as cur:                                           # a spelling of MusicBrainz's own
        cur.execute("INSERT INTO mb_artist_alias (id, artist, name, sort_name) "
                    "VALUES (902, 1, 'Sigur Ros', 'Sigur Ros')")
    try:
        _serve(conn, ["Sigur Rós"])                                      # the one spelling kept
        one = BUILD(conn, "sigur ros")
        one["dump_version"] = "20200101-000000"
        blob = q.name_blob("sigur ros", one)
        q.store_slice_blob(conn, q.name_key("sigur ros"), "20200101-000000", PUB,
                           KEY.sign(q.receipt_message_for(blob)).hex(), gzip.compress(blob), cap=False)
        dump_node.clear()
        assert _serve(conn, ["sigur ros"])["slices"]["sigur ros"]["dump_version"] == VERSION
        assert dump_node == []                                           # cut from the kept subtree
        with conn.cursor() as cur:
            cur.execute("SELECT dump_version FROM mb_slice_blobs WHERE name_key = 'sigur ros'")
            assert cur.fetchall() == [(VERSION,)]
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM mb_artist_alias WHERE id = 902")


def test_an_mbid_listenbrainz_does_not_know_is_served_and_never_kept(conn):
    unknown, known = str(uuid.UUID(int=99)), str(uuid.UUID(int=7))
    out = lb.serve_slices(conn, [unknown, known], None, KEY.sign, PUB, "", OWN_CERT, PUB)
    assert set(out["slices"]) == {unknown, known} and out["missing"] == []
    assert lb.verify_slice_entry(unknown, out["slices"][unknown]) is not None
    with conn.cursor() as cur:
        cur.execute("SELECT artist_mbid::text FROM lb_slice_blobs")
        assert [r[0] for r in cur.fetchall()] == [known]


def test_lb_builds_share_the_loaders_lock_among_themselves(conn, dsn):
    other = psycopg2.connect(dsn)
    other.autocommit = True
    try:
        with other.cursor() as cur:                          # a build under way elsewhere
            cur.execute("SELECT pg_advisory_lock_shared(%s)", (lb.LB_LOAD_LOCK_KEY,))
        assert lb.get_slice_one(conn, str(uuid.UUID(int=7)), VERSION)["recordings"]
        with other.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock_shared(%s)", (lb.LB_LOAD_LOCK_KEY,))
            cur.execute("SELECT pg_advisory_lock(%s)", (lb.LB_LOAD_LOCK_KEY,))   # the loader
        with pytest.raises(lb.DumpBusy):
            lb.get_slice_one(conn, str(uuid.UUID(int=7)), VERSION)
    finally:
        other.close()


def test_what_a_node_kept_of_who_asked_is_cut_once(conn, dump_node):
    """The contact rows of the requests about artists, a build kept under a
    requester's spelling, and the moment each build was first asked for go —
    once, at the first start of a release that keeps none of them."""
    import db_migrate
    with conn.cursor() as cur:
        for endpoint in ("mb.slice", "lb.slice", "mb.search", "sync.inventory"):
            cur.execute("""INSERT INTO p2p_contact_events (endpoint, status, wall_ms, cpu_ms, pubkey)
                           VALUES (%s, 200, 1, 1, %s)""", (endpoint, "ab" * 32))
        for key in ("sigur rós", "sigur  rós"):
            cur.execute("""INSERT INTO mb_slice_blobs (name_key, dump_version, author_pubkey, sig, blob_gz,
                                                       match_key, created_at)
                           VALUES (%s, %s, %s, %s, %s, 'm', now() - interval '3 hours')""",
                        (key, VERSION, PUB, "00" * 64, psycopg2.Binary(b"\x00")))
        cur.execute("""INSERT INTO lb_slice_blobs (artist_mbid, dump_version, author_pubkey, sig, blob_gz,
                                                   created_at)
                       VALUES (%s, %s, %s, %s, %s, now() - interval '3 hours')""",
                    (str(uuid.UUID(int=7)), VERSION, PUB, "00" * 64, psycopg2.Binary(b"\x00")))
        cur.execute("UPDATE mb_slice_blobs SET checked_at = now() - interval '3 hours'")
        cur.execute("UPDATE lb_slice_blobs SET checked_at = now() - interval '3 hours'")
        cur.execute("""INSERT INTO slice_check_plans (family, key, subjects, releases, recordings, planned_at)
                       VALUES ('mb', 'sigur rós', '{}', '{}', '{}', now() - interval '3 hours')""")
    out = db_migrate._cut_slice_records(conn)
    assert out["contact_rows"] == 3 and out["spellings_dropped"] == 1
    assert out["checks_dated"] == 2 and out["plans_dated"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT endpoint FROM p2p_contact_events")
        assert cur.fetchall() == [("sync.inventory",)]
        cur.execute("DELETE FROM p2p_contact_events")
        cur.execute("SELECT name_key, created_at = date_trunc('day', created_at) FROM mb_slice_blobs")
        assert cur.fetchall() == [("sigur rós", True)]
        cur.execute("SELECT created_at = date_trunc('day', created_at) FROM lb_slice_blobs")
        assert cur.fetchall() == [(True,)]
        for table, col in (("mb_slice_blobs", "checked_at"), ("lb_slice_blobs", "checked_at"),
                           ("slice_check_plans", "planned_at")):
            cur.execute(f"SELECT bool_and({col} = date_trunc('day', {col})) FROM {table}")
            assert cur.fetchone() == (True,), table
        cur.execute("DELETE FROM slice_check_plans")



def test_a_request_for_a_later_dump_builds_nothing_from_an_older_one(conn, dump_node):
    """`min_version`: the requester holds an answer and wants one of that dump
    or a later — an older one, built or kept, is `missing` and costs no build."""
    def ask(min_version):
        return q.serve_slices(conn, ["Sigur Rós"], KEY.sign, PUB, "", OWN_CERT, PUB, min_version)
    assert ask("20261102-000000") == {"v": q.PROTOCOL_VERSION, "slices": {}, "missing": ["Sigur Rós"]}
    assert dump_node == []
    assert ask(VERSION)["slices"]["Sigur Rós"]["dump_version"] == VERSION and dump_node == ["Sigur Rós"]
    assert ask("20261102-000000")["missing"] == ["Sigur Rós"]           # the kept one no more
    assert list(ask("20261001-000000")["slices"]) == ["Sigur Rós"] and len(dump_node) == 1


@pytest.mark.parametrize("version", ["", "soon", 5, ["20261101-000000"], {}, "20261101-000000\n", "20261101"])
def test_a_version_that_is_none_is_a_malformed_request(conn, dump_node, version):
    with pytest.raises(ValueError):
        q.serve_slices(conn, ["Sigur Rós"], KEY.sign, PUB, "", OWN_CERT, PUB, version)
    assert dump_node == []
