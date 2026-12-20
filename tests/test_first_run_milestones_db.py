"""A new node's first steps reach the support desk (FIRST-RUN-MILESTONES-1,
B-512): `first_run.folder_added`, `first_run.scan_done` and
`first_run.first_play`, each once in the node's life, carrying only the
fact and its time — the scan whether its walk found an audio file.

- Each fires where its step is taken, on either runtime: the first folder
  at the one writer of the library's folders (the launcher's host-signed
  Add, the Web UI's on a node that picks under roots, a setup node's .env
  folder at the start); the first scan round that walked a folder and was
  not cancelled; the first listen at its start, on the tracker's writer —
  an excerpt never.
- "Once" is first_run_milestones' PRIMARY KEY: a second folder, scan or
  listen, and the same after a restart, say nothing; with diagnostics off
  the step is kept and never said, then or later.
- An update says none of the steps its node took before (db_migrate's
  first_run_milestones_v1); a fresh node after that step says each once.
- Delivery: what a node made offline, with no account or before the
  Support contact resolved, waits and goes at the master's reconnect — a
  first step at any age, an incident of the same age not — on the worker
  as the launcher builds it and as the Docker backend does.
- The desk's node view gives each node's first steps, plain beside the
  node's text.

On a real PostgreSQL: the module's scratch database (conftest.scratch_dsn),
the master's ingress on the same database as in test_diag_docker_db.
Skipped without a cluster."""

import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "mcp"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
settings_router = pytest.importorskip("routers.settings")

import lastfm_auth  # noqa: E402
import library_root  # noqa: E402
import scanner  # noqa: E402
from config import settings  # noqa: E402
from desktop import db_init, node_identity  # noqa: E402
from desktop.p2p import diag_events, master_node  # noqa: E402
from desktop.p2p.diag_protocol import FIRST_RUN_KINDS  # noqa: E402
from desktop.p2p.diag_worker import DiagIdentity, DiagWorker, seal_with  # noqa: E402
from playback import tracker  # noqa: E402
from playback.queue import QueueItem  # noqa: E402
from tests.test_scan_unreachable import _owned_file, cur, library, main_module  # noqa: E402,F401


def _who(name):
    key = ed25519.Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes_raw()
    return SimpleNamespace(key=key, pub=raw.hex(), seed=key.private_bytes_raw(),
                           invite=node_identity.make_invite_code(name, raw))


ME, MASTER = _who("newcomer"), _who("Sautium")
ADDR = ("192.0.2.1", 8801)


@pytest.fixture
def node(cur, monkeypatch):
    """A node on the scratch database with no step taken: a setup node whose
    .env names the library's folder (test_scan_unreachable.library), nothing
    in its diagnostics log, its tracker as a fresh process has it."""
    cur.execute("TRUNCATE first_run_milestones, diag_events, support_reports")
    cur.execute("TRUNCATE listening_history, friends CASCADE")
    cur.execute(f"DELETE FROM {db_init.MIGRATIONS_TABLE} WHERE filename = 'first_run_milestones_v1'")
    monkeypatch.setattr(settings, "sautium_library_roots", "")
    monkeypatch.setattr(library_root, "kind", lambda: "setup")
    monkeypatch.setattr(tracker, "_first_play_said", False)
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_carried", False)
    monkeypatch.setattr(lastfm_auth, "_account", {"username": None, "sk": None, "ticket": None})
    yield cur
    assert tracker.written(10)


def _steps(cur) -> list:
    """The steps taken, by name."""
    cur.execute("SELECT milestone::text AS name FROM first_run_milestones ORDER BY name")
    return [r[0] for r in cur.fetchall()]


def _said(cur) -> list:
    """The first steps the node's diagnostics log holds: (kind, detail)."""
    cur.execute("SELECT kind, detail FROM diag_events WHERE kind = ANY(%s) ORDER BY id", (list(FIRST_RUN_KINDS),))
    return cur.fetchall()


def _switch(cur, on: bool) -> None:
    cur.execute("""INSERT INTO user_settings (key, value, updated_at)
                   VALUES ('support.diagnostics_enabled', %s::jsonb, now())
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
                (str(on).lower(),))


# -- the first folder -------------------------------------------------------------------------

@pytest.mark.parametrize("kind, signer", [("launcher", "host"), ("pick", "device")])
def test_the_first_folder_is_said_once_whoever_adds_it(node, main_module, tmp_path, monkeypatch, kind, signer):
    """The launcher's window (its host-signed call) and the Web UI of a node
    that picks under roots: the first folder is said, a second is not."""
    import library_watch
    folders = [tmp_path / "picked" / "first", tmp_path / "picked" / "second"]
    for folder in folders:
        folder.mkdir(parents=True)
    monkeypatch.setattr(settings, "music_library_path", "")
    monkeypatch.setattr(settings, "music_host_path", None)
    monkeypatch.setattr(settings, "sautium_library_roots", str(tmp_path / "picked") if kind == "pick" else "")
    monkeypatch.setattr(library_root, "kind", lambda: kind)
    monkeypatch.setattr(library_watch, "add", lambda path: None)
    monkeypatch.setattr(main_module, "request_scan", lambda scopes, **kw: None)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(library_root, "offer_again", lambda: None)
    request = SimpleNamespace(state=SimpleNamespace(signer=signer))

    for folder in folders:
        settings_router.add_library_folder(settings_router.LibraryFolderAdd(path=str(folder)), request)

    assert len(library_root.given()) == 2
    assert _steps(node) == ["folder_added"]
    assert _said(node) == [("first_run.folder_added", {})]


def test_a_setup_nodes_folder_is_said_at_its_first_start_and_never_again(node, library):
    library_root.apply()
    library_root.invalidate()
    library_root.apply()                                 # a restart: its row stands
    assert [f["path"] for f in library_root.given()] == [settings.music_host_path]
    assert _said(node) == [("first_run.folder_added", {})]


# -- the first scan ---------------------------------------------------------------------------

def _scan(main_module, monkeypatch, **kw):
    from canon import post_import
    monkeypatch.setattr(post_import, "run", lambda *a, **k: None)
    main_module.request_scan(**kw)
    main_module._scan_thread.join()
    return main_module._scan_state["progress"]


@pytest.mark.parametrize("found", [False, True], ids=["an-empty-folder", "a-file"])
def test_the_first_scan_is_said_once_with_whether_its_walk_found_an_audio_file(
        node, library, main_module, monkeypatch, found):
    if found:
        (library / "A").mkdir()
        (library / "A" / "01.flac").write_bytes(b"not read: found is enough")
    assert _scan(main_module, monkeypatch).startswith("Scan complete" if found else "No audio files found")
    (library / "B").mkdir()
    (library / "B" / "02.flac").write_bytes(b"x")
    _scan(main_module, monkeypatch)
    _scan(main_module, monkeypatch, scopes={f"{settings.music_host_path}/B": True})
    assert _said(node) == [("first_run.scan_done", {"found_audio": found})]


def test_a_round_that_walked_no_folder_of_the_library_is_no_first_scan(node, library, main_module, monkeypatch):
    """Cancelled, refused (its folder gone), with no folder at all: none is
    the first scan, and the first that walks one is."""
    real = scanner.LibraryScanner.find_audio_files

    def cancelled(self, **kw):
        main_module._scan_state["cancel_requested"] = True
        return real(self, **kw)

    monkeypatch.setattr(scanner.LibraryScanner, "find_audio_files", cancelled)
    assert _scan(main_module, monkeypatch) == "Scan cancelled"
    monkeypatch.setattr(scanner.LibraryScanner, "find_audio_files", real)

    library.rmdir()
    assert _scan(main_module, monkeypatch).startswith("Scan failed")
    library.mkdir()

    monkeypatch.setattr(settings, "music_library_path", "")
    assert _scan(main_module, monkeypatch).startswith("Scan failed")
    assert _said(node) == [] and _steps(node) == []

    monkeypatch.setattr(settings, "music_library_path", str(library))
    assert _scan(main_module, monkeypatch) == "No audio files found"
    assert _said(node) == [("first_run.scan_done", {"found_audio": False})]


# -- the first listen -------------------------------------------------------------------------

def _item(cur, excerpt=False) -> QueueItem:
    tid = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'A Title')", (tid,))
    return QueueItem(track_id=tid, media_file_id=None, source={"kind": "proxy", "token": "tok" + tid},
                     title="A Title", artist="An Artist", duration_seconds=200.0,
                     preview=True, provider="youtube", excerpt=excerpt)


def _play(item, positions=(0.0, 1.0)) -> None:
    for pos in positions:
        tracker.track_play_event("playing", pos, 200.0, item)
    assert tracker.written(10)


def test_the_first_listen_is_said_at_its_start_once_and_an_excerpt_never(node):
    _play(_item(node, excerpt=True))
    assert _steps(node) == []

    _play(_item(node))                                   # still playing: a quit now writes no listen
    started = tracker._play_session.started_at
    node.execute("SELECT reached_at FROM first_run_milestones")
    assert node.fetchone()[0] == started
    node.execute("SELECT ts FROM diag_events WHERE kind = 'first_run.first_play'")
    assert node.fetchone()[0] == started
    assert tracker._first_play_said

    _play(_item(node))
    tracker._first_play_said = False                     # a restart: the process knows nothing
    _play(_item(node))
    assert tracker._first_play_said                      # the row stands: no more hand-overs
    assert _said(node) == [("first_run.first_play", {})]


def test_with_diagnostics_off_a_step_is_kept_and_never_said(node, library):
    _switch(node, False)
    library_root.apply()
    _play(_item(node))
    assert _steps(node) == ["first_play", "folder_added"] and _said(node) == []
    _switch(node, True)
    _play(_item(node))
    assert _said(node) == [] and diag_events.pending_count(node.connection) == 0


# -- delivery -------------------------------------------------------------------------------

@pytest.fixture
def master(node, scratch_dsn, tmp_path, monkeypatch):
    """The master: a test key, this node its friend and it the node's
    Support contact, its ingress on the same database; the node's worker as
    either runtime builds it, its POSTs reaching that ingress."""
    import diag_node
    import master_node as backend_master
    from routers import peer_diag
    invite = node_identity.make_invite_code("Sautium", bytes.fromhex(MASTER.pub))
    for mod in (master_node, backend_master):
        monkeypatch.setattr(mod, "MASTER_PUBKEY_HEX", MASTER.pub)
        monkeypatch.setattr(mod, "MASTER_INVITE_CODE", invite)
    monkeypatch.setattr(peer_diag, "resolve_identity", lambda _s: {"public_key_hex": MASTER.pub})
    monkeypatch.setattr(peer_diag, "own_seed", lambda: MASTER.seed)
    monkeypatch.setattr(peer_diag, "get_peer_chat", lambda: SimpleNamespace(
        friend_for_key=lambda key: {"is_blocked": False} if key == ME.pub else None))
    monkeypatch.setattr(peer_diag, "_report_hits", {})
    node.execute("INSERT INTO friends (public_key_hex, invite_code, username, source) "
                 "VALUES (%s, %s, 'Sautium', 'master')", (MASTER.pub, invite))
    state = SimpleNamespace(invite=invite, posts=[], looked=[], peers=[],
                            ident=DiagIdentity(ME.pub, ME.key.sign, seal_with(ME.seed)))

    async def find_master(row):
        state.looked.append(row["public_key_hex"])
        return state.peers

    async def send(addr, target, body, headers, total_s):
        """The master's ingress, as its peer surface runs it."""
        from starlette.requests import Request
        assert target == "/api/diag/report"
        request = Request({"type": "http", "method": "POST", "path": target, "raw_path": target.encode(),
                           "query_string": b"",
                           "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]})
        answer = await asyncio.to_thread(peer_diag._store_report, request, body)
        state.posts.append(target)
        return (200, "ok") if isinstance(answer, dict) else (answer.status_code, answer.body.decode())

    def worker(runtime: str) -> DiagWorker:
        if runtime == "launcher":
            # P2PManager's own: its database, its master found by the chat client
            built = DiagWorker(scratch_dsn, identity=lambda: state.ident, stage_dir=tmp_path / "diag",
                               find_master=find_master, collect=None)
        else:
            url = urlparse(scratch_dsn)
            for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                                   postgres_user=url.username, postgres_password=url.password,
                                   postgres_db=url.path.lstrip("/"), data_dir=str(tmp_path / "data")).items():
                monkeypatch.setattr(settings, key, value)
            monkeypatch.setattr(diag_node, "_identity", lambda: state.ident)
            built = diag_node.worker(find_master=find_master)
        built._send = send
        return built

    state.worker = worker
    yield state


class _Jobs:
    """The worker's jobs as they end: False for one its gate closed (no
    account, no Support contact), True for one whose look at the
    unreported events is through — sent or not."""

    def __init__(self, worker: DiagWorker):
        self.ended: asyncio.Queue = asyncio.Queue()
        allowed, report = worker._allowed, worker._report

        async def gate():
            ident = await allowed()
            if ident is None:
                self.ended.put_nowait(False)
            return ident

        async def look(ident):
            await report(ident)
            self.ended.put_nowait(True)

        worker._allowed, worker._report = gate, look

    async def next(self) -> bool:
        return await asyncio.wait_for(self.ended.get(), 30)


def _reports(cur) -> dict:
    """What the master stored of this node: kind -> (ts, detail)."""
    cur.execute("SELECT kind, ts, detail FROM support_reports WHERE node_pubkey = %s ORDER BY id", (ME.pub,))
    rows = cur.fetchall()
    assert len({r[0] for r in rows}) == len(rows), rows          # each once
    return {r[0]: (r[1], r[2]) for r in rows}


@pytest.mark.parametrize("runtime", ["launcher", "docker"])
def test_steps_made_offline_go_at_the_masters_reconnect_whatever_their_age(node, master, runtime):
    """Made while the master could not be found — the first a week and more
    before — they wait, and go at its stream's reconnect; an incident of
    the same age does not (the report's age bound)."""
    long_ago = datetime.now(timezone.utc) - timedelta(days=8)
    conn = node.connection
    diag_events.reached(conn, "folder_added", ts=long_ago)
    diag_events.record(conn, "chat.error", {"error": "boom"}, ts=long_ago.isoformat())
    diag_events.reached(conn, "scan_done", {"found_audio": True})
    diag_events.reached(conn, "first_play")
    worker = master.worker(runtime)

    async def offline_then_found():
        jobs = _Jobs(worker)
        await worker.start()
        try:
            assert await jobs.next() is True                     # the start's look: no master found
            assert master.looked == [MASTER.pub] and master.posts == []
            worker.master_reachable(ADDR)
            assert await jobs.next() is True
        finally:
            await worker.stop()

    asyncio.run(offline_then_found())
    assert master.posts == ["/api/diag/report"]
    got = _reports(node)
    assert sorted(got) == sorted(FIRST_RUN_KINDS)
    assert got["first_run.folder_added"] == (long_ago, {})
    assert got["first_run.scan_done"][1] == {"found_audio": True}
    assert diag_events.pending_count(conn) == 0
    node.execute("SELECT count(*) FROM diag_events WHERE kind = 'chat.error' AND reported_at IS NULL")
    assert node.fetchone()[0] == 1                               # left behind, as before


@pytest.mark.parametrize("missing", ["account", "contact"])
def test_a_step_made_before_the_node_may_speak_to_support_goes_once_it_may(node, master, missing):
    """No account yet, or the Support contact not yet resolved (its row
    waits under `pending:` of the invite code): nothing goes and nothing is
    lost; the account made, or the contact resolved, the next reconnect
    sends it."""
    ident = master.ident
    if missing == "account":
        master.ident = None
    else:
        node.execute("UPDATE friends SET public_key_hex = %s WHERE source = 'master'",
                     (f"pending:{master.invite}",))
    diag_events.reached(node.connection, "first_play")
    master.peers = [ADDR]
    worker = master.worker("launcher")

    async def waits_then_goes():
        jobs = _Jobs(worker)
        await worker.start()
        try:
            assert await jobs.next() is False
            assert master.posts == []
            if missing == "account":
                master.ident = ident
            else:
                node.execute("UPDATE friends SET public_key_hex = %s WHERE source = 'master'", (MASTER.pub,))
            worker.master_reachable(ADDR)
            assert await jobs.next() is True
        finally:
            await worker.stop()

    asyncio.run(waits_then_goes())
    assert list(_reports(node)) == ["first_run.first_play"]


# -- an update, a fresh node ------------------------------------------------------------------

def _start(scratch_dsn, monkeypatch) -> dict:
    """db_migrate.apply_pending at a start, on the scratch database, with
    every step of its ledger but the first steps' taken as done."""
    import db_migrate
    url = urlparse(scratch_dsn)
    with monkeypatch.context() as m:
        for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                               postgres_user=url.username, postgres_password=url.password,
                               postgres_db=url.path.lstrip("/")).items():
            m.setattr(settings, key, value)
        marked = db_migrate._marked
        m.setattr(db_migrate, "_marked", lambda conn, step: (
            marked(conn, step) if step == "first_run_milestones_v1" else True))
        return db_migrate.apply_pending()


def _go_on(node, library, main_module, monkeypatch) -> None:
    """The node's life from its start: the folder's row, a scan, a listen —
    twice."""
    for _ in range(2):
        library_root.invalidate()
        library_root.apply()
        _scan(main_module, monkeypatch)
        _play(_item(node))


def _ship(master) -> None:
    worker = master.worker("launcher")
    master.peers = [ADDR]

    async def run():
        jobs = _Jobs(worker)
        await worker.start()
        try:
            assert await jobs.next() is True
        finally:
            await worker.stop()

    asyncio.run(run())


def test_an_update_says_none_of_the_steps_its_node_took_before(
        node, master, library, main_module, scratch_dsn, monkeypatch):
    """A node of before: its folder's row, a file in its library, a scan
    stamped, a listen of its own. The update's step marks the three with no
    event, and the node going on says none of them."""
    node.execute("INSERT INTO library_folders (path) VALUES (%s)", (settings.music_host_path,))
    _owned_file(node, album="A/LP")
    (library / "A" / "LP").mkdir(parents=True)
    (library / "A" / "LP" / "01.flac").write_bytes(b"x")
    node.execute("INSERT INTO user_settings (key, value) VALUES ('library.last_scan_at', '\"2026-12-01T10:00:00Z\"')")
    node.execute("INSERT INTO listening_history (track_id, media_file_id, started_at, completed, source) "
                 "SELECT track_id, id, now() - interval '1 day', true, 'sautium' FROM media_files")

    assert _start(scratch_dsn, monkeypatch)["first_steps"] == ["first_play", "folder_added", "scan_done"]
    assert "first_steps" not in _start(scratch_dsn, monkeypatch)
    _go_on(node, library, main_module, monkeypatch)
    _ship(master)

    assert _said(node) == [] and _reports(node) == {}


def test_imported_listens_are_no_first_play_of_the_node(node, scratch_dsn, monkeypatch):
    node.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Heard elsewhere')", (str(uuid.uuid4()),))
    node.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                 "SELECT id, now() - interval '1 year', true, 'lastfm' FROM tracks")
    assert _start(scratch_dsn, monkeypatch)["first_steps"] == []
    _play(_item(node))
    assert _said(node) == [("first_run.first_play", {})]


def test_a_fresh_node_after_the_update_says_each_step_once(
        node, master, library, main_module, scratch_dsn, monkeypatch):
    assert _start(scratch_dsn, monkeypatch)["first_steps"] == []
    _go_on(node, library, main_module, monkeypatch)
    _ship(master)

    assert [kind for kind, _detail in _said(node)] == list(FIRST_RUN_KINDS)
    got = _reports(node)
    assert sorted(got) == sorted(FIRST_RUN_KINDS)
    assert got["first_run.scan_done"][1] == {"found_audio": False}


# -- the desk ---------------------------------------------------------------------------------

def test_the_desk_gives_each_nodes_first_steps_plain_beside_its_text(node, master, monkeypatch):
    """The earliest of each kind (two machines of one account report under
    one key), the earliest start the master keeps; a node that sent no step
    has its start alone, and a bit no node may set otherwise than true
    reads as false."""
    import json

    import support_desk as desk
    import support_server as read
    from fastapi import FastAPI
    from routers import support
    from starlette.testclient import TestClient

    other = "cd" * 32
    t0 = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    rows = [(ME.pub, "node.started", t0, {}), (ME.pub, "node.started", t0 + timedelta(hours=5), {}),
            (ME.pub, "first_run.folder_added", t0 + timedelta(minutes=3), {}),
            (ME.pub, "first_run.scan_done", t0 + timedelta(minutes=9), {"found_audio": "yes"}),
            (ME.pub, "first_run.scan_done", t0 + timedelta(hours=6), {"found_audio": True}),
            (ME.pub, "first_run.first_play", t0 + timedelta(minutes=20), {}),
            (other, "node.started", t0, {})]
    for key, kind, ts, detail in rows:
        node.execute("INSERT INTO support_reports (node_pubkey, kind, ts, detail) VALUES (%s, %s, %s, %s::jsonb)",
                     (key, kind, ts, json.dumps(detail)))
    monkeypatch.setattr(master_node, "_role", True)
    app = FastAPI()
    app.include_router(support.router)

    class Client(TestClient):
        def __init__(self, base_url, timeout):
            super().__init__(app, base_url=base_url)

    monkeypatch.setattr(desk.httpx, "Client", Client)
    monkeypatch.setattr(desk, "_API_SECRET", b"unchecked here")

    nodes = {n["pubkey"]: n["first_run"] for n in json.loads(read.support_nodes())}
    steps = {k: datetime.fromisoformat(v) if isinstance(v, str) else v for k, v in nodes[ME.pub].items()}
    assert steps == {"started_at": t0, "folder_added_at": t0 + timedelta(minutes=3),
                     "scan_done_at": t0 + timedelta(minutes=9), "scan_found_audio": False,
                     "first_play_at": t0 + timedelta(minutes=20)}
    assert nodes[other] == {"started_at": nodes[other]["started_at"], "folder_added_at": None,
                            "scan_done_at": None, "scan_found_audio": None, "first_play_at": None}
    assert datetime.fromisoformat(nodes[other]["started_at"]) == t0
