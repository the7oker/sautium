"""The seed import bounded by a chunk and kept on record (SEED-MEM-1,
B-306), on real databases built from the migrations — skipped without a
cluster.

- A bundle handed to the gate a chunk at a time lands the rows it lands
  handed whole (one chunk the size of the bundle: the import of before).
- An attempt the start finds open — its process killed in it — is said and
  not run again under the same release: a start never runs into the same
  kill. Under another release it runs once; the owner's Load again runs it
  now; a complete import is a no-op at the next start."""

import gzip
import json
import logging
import sys
import threading
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")
import psycopg2.pool  # noqa: E402

import seed_import  # noqa: E402
from desktop import sync_client  # noqa: E402
from desktop.p2p import birth_cert, record_sig as rs, witness  # noqa: E402
from tests import conftest  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402
from tests.p2p.test_witness import ISSUER  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
AUTHOR = Ed25519PrivateKey.generate()
SCORES = {"piano": 0.5, "violin": 0.25}
TRACKS = 7
VERSION = 5
INFO = {"version": VERSION}


@pytest.fixture(autouse=True)
def trusted(monkeypatch):
    for mirror in (birth_cert, witness, sync_client):
        monkeypatch.setattr(mirror, "TRUSTED_AUTHORITIES", [ISSUER])


@pytest.fixture(scope="module")
def bundle_path(scratch_dsn, tmp_path_factory) -> Path:
    """The master's bundle of one pick of TRACKS sealed tracks, written as
    seed_export writes it."""
    import seed_export
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512) "
                    "ON CONFLICT DO NOTHING", (MODEL, rs.SEGMENT_MODEL_NAME))
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Seeded')", (album,))
        for n in range(1, TRACKS + 1):
            track = str(uuid.uuid4())
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"Track {n}"))
            seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()), instruments=SCORES,
                       chromaprint=f"AQAAsealed{n}")
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                        "VALUES (%s, %s, %s, 95000)", (album, track, n))
    pick = {"album_id": album, "tier": 1, "rank": 1, "artist": "a", "title": "Seeded",
            "owned_on_master": False}
    bundle = seed_export.build_bundle(conn, [pick])
    conn.close()
    assert bundle["version"] == VERSION
    path = tmp_path_factory.mktemp("seed") / f"seed_v{VERSION}.json.gz"
    with gzip.open(path, "wb") as gz:
        gz.write(json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    return path


def _dsn(name: str) -> str:
    pg = conftest.PG
    return f"postgresql://{pg['user']}:{pg['password']}@{pg['host']}:{pg['port']}/{name}"


@pytest.fixture
def fresh(request):
    """Fresh nodes by name, each built from the migrations; dropped after."""
    from desktop import db_init
    made = []

    def make(suffix: str):
        name = f"sautium_test_seed_attempts_{suffix}"
        if not conftest._recreate(name, create=True):
            pytest.skip("no PostgreSQL for a scratch database")
        conn = psycopg2.connect(dbname=name, **conftest.PG)
        db_init.apply_migrations(conn)
        conn.commit()
        made.append((name, conn))
        return _dsn(name), conn

    yield make
    for name, conn in made:
        conn.close()
        conftest._recreate(name, create=False)


@pytest.fixture
def bundle(bundle_path, monkeypatch):
    """The bundle as ensure_bundle hands it over; how often it was asked."""
    asked = []
    monkeypatch.setattr(seed_import, "ensure_bundle", lambda info: asked.append(info) or bundle_path)
    monkeypatch.setattr(seed_import, "bundle_info", lambda: dict(INFO))
    return asked


@pytest.fixture
def on(monkeypatch):
    """The node's settings and pool pointed at `dsn`, as its own process
    holds them."""
    import db_pool
    from config import settings
    pools = []

    def point(dsn: str):
        url = urlparse(dsn)
        for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                               postgres_user=url.username, postgres_password=url.password,
                               postgres_db=url.path.lstrip("/")).items():
            monkeypatch.setattr(settings, key, value)
        pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=dsn)
        pools.append(pool)
        monkeypatch.setattr(db_pool, "_pool", pool)

    yield point
    for pool in pools:
        pool.closeall()


def _row(conn) -> dict | None:
    return seed_import.attempt(conn, VERSION)


def _marked(conn) -> bool:
    return seed_import.marked(conn, VERSION)


def _cut_over(conn) -> None:
    """The records' cutover taken, as on every node that serves."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO _schema_migrations (filename) VALUES ('analysis_records_v4') "
                    "ON CONFLICT DO NOTHING")
    conn.commit()


def _open(conn, release, attempts=1) -> None:
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO seed_attempts (version, started_at, attempts, release, memory_mib, by_owner)
                       VALUES (%s, '2026-12-08 14:01:10+00', %s, %s, 993, false)""",
                    (VERSION, attempts, release))
    conn.commit()


_STATE = {
    "embeddings": "SELECT track_id::text, vector::text, analysis_version FROM embeddings",
    "segments": """SELECT e.track_id::text, s.segment_index, s.vector::text, s.author_pubkey, s.signature,
                          s.batch_root, s.merkle_proof::text
                     FROM embedding_segments s JOIN embeddings e ON e.id = s.embedding_id""",
    "features": "SELECT track_id::text, bpm, energy, author_pubkey, signature, batch_root FROM audio_features",
    "instruments": "SELECT track_id::text, instruments::text, signature, batch_root FROM track_instruments",
    "bindings": "SELECT recording_mbid::text, track_id::text, matcher_version, signature FROM track_mbids",
    "sources": "SELECT track_id::text, chromaprint, duration_seconds, imported FROM analysis_sources",
    "batches": "SELECT batch_root, author_pubkey, worker_sig FROM signing_batches",
    "albums": "SELECT id::text, title, imported FROM albums",
    "slots": "SELECT album_id::text, track_id::text, disc, position, length_ms, imported FROM album_tracks",
    "tracks": "SELECT id::text, title FROM tracks",
    "picks": "SELECT album_id::text, tier, rank FROM seed_picks",
}


def _state(conn) -> dict:
    out = {}
    with conn.cursor() as cur:
        for name, sql in _STATE.items():
            cur.execute(sql)
            out[name] = sorted(cur.fetchall(), key=repr)
    return out


def test_chunks_land_the_rows_the_whole_bundle_lands(bundle, fresh, monkeypatch):
    """Two nodes, one bundle: handed to the gate two tracks at a time, and
    whole in one call per category (the import of before) — the same rows."""
    calls = []
    real = sync_client.SyncClient._import_items
    monkeypatch.setattr(sync_client.SyncClient, "_import_items",
                        lambda self, category, result: calls.append((category, len(result["items"])))
                        or real(self, category, result))
    states = []
    for chunk in (2, 10_000):
        calls.clear()
        monkeypatch.setattr(seed_import, "CHUNK_TRACKS", chunk)
        dsn, conn = fresh(f"chunk{chunk}")
        out = seed_import.apply_seed(conn, dsn, INFO)
        assert out["complete"], out
        assert out["counts"] == {"seed_picks": 1, "albums": 1, "segments": TRACKS, "audio_features": TRACKS,
                                 "instruments": TRACKS, "track_mbids": TRACKS}
        if chunk == 2:
            assert [n for c, n in calls if c == "segments"] == [2, 2, 2, 1]
        else:
            assert sorted(calls) == sorted((c, TRACKS) for c in seed_import._ANALYSIS_CATEGORIES)
        states.append(_state(conn))
        assert _marked(conn) and _row(conn)["outcome"] == "complete"
    assert states[0] == states[1]
    assert len(states[0]["segments"]) == TRACKS * 3 and len(states[0]["instruments"]) == TRACKS


def test_an_open_attempt_is_said_at_the_start_and_not_run(bundle, fresh, on, caplog):
    """The process that began it never closed it, under this release: the
    start leaves it — no bundle read, nothing written — says it in the log
    and to support, and the owner's notice stands on the Streaming library."""
    dsn, conn = fresh("open")
    _open(conn, seed_import._release())
    with caplog.at_level(logging.WARNING, logger="seed_import"):
        out = seed_import.apply_seed(conn, dsn, INFO)
    assert out == {"complete": False, "skipped": "interrupted"}
    assert bundle == [] and not _marked(conn)
    assert _row(conn)["attempts"] == 1 and _row(conn)["ended_at"] is None
    assert "never ended (attempt 1" in caplog.text and "not run at this start" in caplog.text
    with conn.cursor() as cur:
        cur.execute("SELECT detail FROM diag_events WHERE kind = 'migration.waiting'")
        assert cur.fetchall() == [({"step": f"seed_v{VERSION}", "why": "interrupted", "attempts": 1,
                                    "release": seed_import._release(), "memory_mib": 993},)]
    on(dsn)
    notice = seed_import.notice()
    assert notice == {"key": "seed.interrupted", "kind": "warning", "domain": "streaming",
                      "since": _row(conn)["started_at"].isoformat(), "until": None,
                      "data": {"attempts": 1, "memory_mib": 993}}
    from routers import settings as settings_router
    assert "seed.interrupted" in {n["key"] for n in settings_router._notice_items()}
    # the streaming library switched off: nothing to load, nothing said
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', 'false')")
    conn.commit()
    assert seed_import.notice() is None


class _Killed(BaseException):
    """The process gone mid-import: nothing after it runs."""


def _killed(*args):
    raise _Killed()


def test_a_kill_leaves_it_open_and_the_next_start_does_not_run_into_it(bundle, fresh, monkeypatch):
    dsn, conn = fresh("killed")
    monkeypatch.setattr(seed_import, "_import_bundle", _killed)
    with pytest.raises(_Killed):
        seed_import.apply_seed(conn, dsn, INFO)
    conn.rollback()
    row = _row(conn)
    assert row["ended_at"] is None and row["attempts"] == 1 and row["release"] == seed_import._release()
    monkeypatch.setattr(seed_import, "ensure_bundle", lambda info: pytest.fail("the start read the bundle"))
    assert seed_import.apply_seed(conn, dsn, INFO)["skipped"] == "interrupted"
    assert seed_import.apply_seed(conn, dsn, INFO)["skipped"] == "interrupted"
    assert _row(conn)["attempts"] == 1


def test_a_kill_mid_chunks_keeps_what_landed_and_the_attempt_open(bundle, fresh, monkeypatch):
    """Killed inside the real import, at the gate's third segments chunk:
    the chunks before it stay landed, the attempt stays open."""
    monkeypatch.setattr(seed_import, "CHUNK_TRACKS", 2)
    real = sync_client.SyncClient._import_items
    seen = []

    def gate(self, category, result):
        seen.append(category)
        if seen.count("segments") == 3:
            raise _Killed()
        return real(self, category, result)
    monkeypatch.setattr(sync_client.SyncClient, "_import_items", gate)
    dsn, conn = fresh("killed_mid")
    with pytest.raises(_Killed):
        seed_import.apply_seed(conn, dsn, INFO)
    conn.rollback()
    assert _row(conn)["ended_at"] is None and not _marked(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT count(DISTINCT embedding_id) FROM embedding_segments")
        assert cur.fetchone()[0] == 4


def test_an_error_closes_it_incomplete_and_the_next_start_runs_it(bundle, fresh, monkeypatch, caplog):
    """Not a kill: an error out of the import is the import's own — said at
    ERROR, the attempt closed incomplete (no notice of a cut-off), and the
    next start runs it again as before."""
    dsn, conn = fresh("error")
    real = seed_import._check_completeness
    monkeypatch.setattr(seed_import, "_check_completeness",
                        lambda *a: (_ for _ in ()).throw(KeyError("disc")))
    with caplog.at_level(logging.ERROR, logger="seed_import"):
        out = seed_import.apply_seed(conn, dsn, INFO)
    assert out == {"complete": False, "error": "KeyError: 'disc'"}
    assert "the import of seed v5 failed" in caplog.text and "KeyError" in caplog.text
    row = _row(conn)
    assert (row["outcome"], row["attempts"]) == ("incomplete", 1) and not _marked(conn)
    monkeypatch.setattr(seed_import, "_check_completeness", real)
    assert seed_import.apply_seed(conn, dsn, INFO)["complete"]
    assert (_row(conn)["outcome"], _row(conn)["attempts"]) == ("complete", 2)


def test_another_release_runs_an_open_attempt_once(bundle, fresh, monkeypatch, caplog):
    """Begun under an earlier release: the first start under this one runs
    it, on record under this release; killed again, the next start under
    this release leaves it."""
    dsn, conn = fresh("release")
    _open(conn, "0.3.5")
    with caplog.at_level(logging.WARNING, logger="seed_import"):
        out = seed_import.apply_seed(conn, dsn, INFO)
    assert out["complete"] and _marked(conn)
    assert "under 0.3.5 never ended — tried once under" in caplog.text
    row = _row(conn)
    assert (row["outcome"], row["attempts"], row["release"], row["by_owner"]) == (
        "complete", 2, seed_import._release(), False)
    # the same, killed: once only
    dsn, conn = fresh("release_killed")
    _open(conn, "0.3.5")
    monkeypatch.setattr(seed_import, "_import_bundle", _killed)
    with pytest.raises(_Killed):
        seed_import.apply_seed(conn, dsn, INFO)
    conn.rollback()
    assert seed_import.apply_seed(conn, dsn, INFO)["skipped"] == "interrupted"
    assert _row(conn)["attempts"] == 2


def test_the_owners_load_again_runs_it_now(bundle, fresh, on):
    """His Load again (POST /api/settings/phantoms/seed) runs the open
    attempt in the running node, as his; one at a time; the notice goes
    while it runs and with its end."""
    from fastapi import HTTPException
    from routers import settings as settings_router
    dsn, conn = fresh("owner")
    _open(conn, seed_import._release())
    on(dsn)
    with seed_import._running:
        assert seed_import.notice() is None
        with pytest.raises(HTTPException) as refused:
            settings_router.post_phantom_seed()
        assert refused.value.status_code == 409
    # before the records' cutover, as at a start: nothing
    with conn.cursor() as cur:
        cur.execute("DELETE FROM _schema_migrations WHERE filename = 'analysis_records_v4'")
    conn.commit()
    assert settings_router.post_phantom_seed() == {"complete": False, "skipped": "records_cutover"}
    assert bundle == [] and _row(conn)["attempts"] == 1
    with conn.cursor() as cur:
        cur.execute("INSERT INTO _schema_migrations (filename) VALUES ('analysis_records_v4')")
    conn.commit()
    out = settings_router.post_phantom_seed()
    assert out["complete"] and out["counts"]["segments"] == TRACKS
    row = _row(conn)
    assert (row["outcome"], row["attempts"], row["by_owner"]) == ("complete", 2, True)
    assert _marked(conn) and seed_import.notice() is None
    assert settings_router.post_phantom_seed() == {"complete": True, "skipped": "imported"}
    assert len(bundle) == 1


@pytest.fixture
def switch(monkeypatch):
    """The streaming library's switch (PUT /api/settings/phantoms) with the
    streaming subsystem and the scrobbles' wake left out; each import its
    event starts, recorded as it ends."""
    from canon import scrobbles
    from routers import settings as settings_router
    from streaming import service
    monkeypatch.setattr(service, "follow_switch", lambda conf: None)
    monkeypatch.setattr(scrobbles, "wake", lambda: None)
    monkeypatch.setattr(settings_router, "_phantom_section", lambda: {})
    ran = []
    ended = threading.Semaphore(0)
    load_again = seed_import.load_again

    def worker(**kw):
        try:
            ran.append(load_again(**kw))
        finally:
            ended.release()
    monkeypatch.setattr(seed_import, "load_again", worker)

    def turn(enabled: bool) -> None:
        settings_router.put_phantom_prefs(settings_router.PhantomPrefs(enabled=enabled))
    return turn, ran, ended


def test_turning_the_streaming_library_on_imports_what_the_start_skipped(bundle, fresh, on, switch):
    """B-317: a start that found the streaming library off imported nothing;
    the owner turns it on, and the switch's own event runs the start's import
    now, in the Load again's worker — as the start's (by_owner false). A tab
    re-sending "on" moves no value and starts nothing."""
    turn, ran, ended = switch
    dsn, conn = fresh("switched_on")
    _cut_over(conn)
    on(dsn)
    turn(False)
    assert seed_import.apply_seed(conn, dsn, INFO) == {"complete": False, "skipped": "phantom_layer_off"}
    assert bundle == [] and _row(conn) is None
    turn(True)
    assert ended.acquire(timeout=30)
    assert ran[0]["complete"] and ran[0]["counts"]["segments"] == TRACKS
    row = _row(conn)
    assert (row["outcome"], row["attempts"], row["by_owner"]) == ("complete", 1, False)
    assert _marked(conn) and seed_import.notice() is None and len(bundle) == 1
    turn(True)                                      # a tab re-sending "on"
    for t in [t for t in threading.enumerate() if t.name == "seed-import"]:
        t.join(30)                                  # one it started has said so before it ends
    assert not ended.acquire(blocking=False) and len(ran) == 1 and len(bundle) == 1


def test_an_attempt_cut_off_under_this_release_stays_behind_its_notice_when_switched_on(
        bundle, fresh, on, switch):
    """The switch runs the start's rule: an attempt a kill left open under
    this release is not run into again — it waits for the owner's Load again
    (or another release), its notice up."""
    turn, ran, ended = switch
    dsn, conn = fresh("switched_on_held")
    _cut_over(conn)
    on(dsn)
    turn(False)
    _open(conn, seed_import._release())
    turn(True)
    assert ended.acquire(timeout=30)
    assert ran == [{"complete": False, "skipped": "interrupted"}]
    assert bundle == [] and _row(conn)["attempts"] == 1 and not _marked(conn)
    assert seed_import.notice()["key"] == "seed.interrupted"


def test_a_complete_import_is_a_no_op_at_the_next_start(bundle, fresh, on, monkeypatch):
    """apply_pending with every other step taken as done: the first start
    imports the seed, the next one reads nothing of it."""
    import db_migrate
    dsn, conn = fresh("restart")
    on(dsn)
    marked = db_migrate._marked
    monkeypatch.setattr(db_migrate, "_marked", lambda c, name: (
        marked(c, name) if name.startswith("seed_v") else True))
    first = db_migrate.apply_pending()
    assert first["seed"]["complete"] and _marked(conn)
    again = db_migrate.apply_pending()
    assert "seed" not in again and len(bundle) == 1
    assert _row(conn)["attempts"] == 1
