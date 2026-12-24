"""What an empty Home is told (B-586, F9): how the owner's own music stands and
how the curated albums do — those that wait for the node's network among them
(B-611) —, on real databases
built from the migrations — skipped without a cluster. And Edit profile's
country, taken back to none."""

import asyncio
import errno
import hashlib
import io
import itertools
import sys
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.pool  # noqa: E402

import seed_import  # noqa: E402

VERSION = 5


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    import db_pool
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(seed_import, "bundle_info", lambda: {"version": VERSION})
    yield db_pool
    pool.closeall()


def test_where_the_curated_albums_stand(node, monkeypatch):
    assert seed_import.standing() == "missing"                  # no start brought their bundle here
    node.db_execute("""INSERT INTO seed_attempts (version, started_at, attempts, release, memory_mib, by_owner)
                       VALUES (%(v)s, now(), 1, 'r', 993, false)""", {"v": VERSION})
    assert seed_import.standing() == "stopped"
    lock = threading.Lock()
    monkeypatch.setattr(seed_import, "_running", lock)
    with lock:
        assert seed_import.standing() == "loading"
    node.db_execute("INSERT INTO _schema_migrations (filename) VALUES (%(m)s)", {"m": f"seed_v{VERSION}"})
    assert seed_import.standing() == "here"
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    assert seed_import.standing() is None                       # a tree with no seed


def test_a_load_is_said_before_its_bundle_is_downloaded(node, monkeypatch):
    """The button that asked for it lets go at the tap: the download takes a
    minute, and a button that stood through it would then go by itself."""
    node.db_execute("INSERT INTO _schema_migrations (filename) VALUES ('analysis_records_v4') ON CONFLICT DO NOTHING")
    monkeypatch.setattr(seed_import, "bundle_info", lambda: {"version": VERSION + 1})     # one no test here loaded
    said = []
    monkeypatch.setattr(seed_import, "_notify_notices", lambda: said.append(seed_import.standing()))
    monkeypatch.setattr(seed_import, "ensure_bundle", lambda info: said.append("downloads"))
    assert seed_import.load_again()["skipped"] == "bundle_unavailable"
    assert said == ["loading", "downloads", "missing"]


# -- a first start with no network -------------------------------------------------

_versions = itertools.count(100)
LAN, WIFI = "192.168.7.30", "192.168.7.41"


class _Feed:
    """The machine's word of its addresses, said by the test."""

    def open(self, _loop, news):
        self.news = news

    def close(self):
        pass


@pytest.fixture
def machine(node, tmp_path, monkeypatch):
    """A node whose curated albums are due, on a machine whose network the
    test plugs in: `address`, the default route's; `up`, whether the bundle's
    host answers; `fails`, the error it fails with while it does not. Every
    fetch counted; an import that has its bundle is complete."""
    data = b"the bundle"
    m = SimpleNamespace(address=None, up=False, fetches=0, during=None, said=[], node=node, feed=_Feed(),
                        version=next(_versions), fails=urllib.error.URLError(OSError(-3, "no name")))
    info = {"version": m.version, "url": "https://example.invalid/seed", "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}

    def urlopen(*_args, **_kwargs):
        m.fetches += 1
        if m.during is not None:
            during, m.during = m.during, None
            during()
        if not m.up:
            raise m.fails
        return io.BytesIO(data)

    def told():
        m.said.append(seed_import.standing())
    from desktop.p2p.lan_address import AddressWatch
    monkeypatch.setattr(seed_import, "bundle_info", lambda: info)
    monkeypatch.setattr(seed_import.settings, "seed_dir", str(tmp_path / "seed"))
    monkeypatch.setattr(seed_import.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(seed_import, "default_source", lambda: m.address)
    monkeypatch.setattr(seed_import, "AddressWatch", lambda moved, on_open: AddressWatch(
        moved, on_open=on_open, feed=m.feed, source=lambda: m.address))
    monkeypatch.setattr(seed_import, "_import_bundle", lambda *_args: {"complete": True})
    monkeypatch.setattr(seed_import, "_notify_notices", told)
    monkeypatch.setattr(seed_import, "_running", threading.Lock())
    monkeypatch.setattr(seed_import, "_unreached", False)
    monkeypatch.setattr(seed_import, "_fetched_from", None)
    node.db_execute("INSERT INTO _schema_migrations (filename) VALUES ('analysis_records_v4') ON CONFLICT DO NOTHING")
    return m


def _start(m) -> None:
    """A start's own import, before anything is heard or served."""
    conn = psycopg2.connect(seed_import.settings.database_url)
    try:
        seed_import.apply_seed(conn, seed_import.settings.database_url, seed_import.bundle_info())
    finally:
        conn.close()


async def _tried() -> None:
    """Every try a word began has ended, and those its end began."""
    def joined():
        while running := [t for t in threading.enumerate() if t.name == "seed-import"]:
            for thread in running:
                thread.join(10)
    for _ in range(5):
        await asyncio.sleep(0)
    await asyncio.to_thread(joined)


async def _said(m) -> None:
    while not m.said:
        await asyncio.sleep(0)


def _served(m, scene) -> None:
    """`scene` with the machine's addresses heard, as while the node serves."""
    async def run():
        task = asyncio.create_task(seed_import.follow_network())
        await _tried()
        try:
            await scene()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_curated_albums_wait_for_the_network_and_load_as_it_comes(machine):
    """The owner's rule: with no network the node tries again by itself, so no
    button stands; the address it gets is the event, and one try follows it."""
    _start(machine)
    assert seed_import.standing() == "missing"                  # nothing hears the network's return yet

    async def scene():
        assert seed_import.standing() == "waiting" and machine.fetches == 1
        machine.said.clear()
        machine.address, machine.up = LAN, True
        machine.feed.news()
        await _tried()
        assert machine.said == ["loading", "here"] and machine.fetches == 2
        machine.address = WIFI                                  # in: a later move fetches nothing
        machine.feed.news()
        await _tried()
        assert machine.fetches == 2
    _served(machine, scene)


def test_an_address_with_no_internet_behind_it_leaves_the_button_and_the_next_word_tries_again(machine):
    """A router up before its line, an address before its names resolve: the
    try it brings fails, and the internet's own word brings the next."""
    _start(machine)

    async def scene():
        machine.address = LAN
        machine.feed.news()
        await _tried()
        assert seed_import.standing() == "missing" and machine.fetches == 2
        # the cable out: said, and nothing fetched
        machine.said.clear()
        machine.address = None
        machine.feed.news()
        await asyncio.wait_for(_said(machine), 10)
        assert machine.said == ["waiting"] and machine.fetches == 2
        machine.address, machine.up = LAN, True
        seed_import.internet_answers()
        await _tried()
        assert seed_import.standing() == "here" and machine.fetches == 3
        seed_import.internet_answers()                          # heard at every reconnect
        await _tried()
        assert machine.fetches == 3
    _served(machine, scene)


def test_an_address_that_came_before_the_node_listened_is_a_word_too(machine):
    _start(machine)
    machine.address, machine.up = LAN, True

    async def scene():
        assert seed_import.standing() == "here" and machine.fetches == 2
    _served(machine, scene)


def test_the_address_the_start_tried_from_is_no_news(machine):
    machine.address = LAN
    _start(machine)

    async def scene():
        assert seed_import.standing() == "missing" and machine.fetches == 1
    _served(machine, scene)


def test_a_word_that_comes_during_a_try_is_one_more_try_after_it(machine):
    """One at a time: the try in flight may have failed before the network
    came. And no word at its end is no try, however often it failed."""
    _start(machine)

    async def scene():
        machine.during = lambda: (seed_import.internet_answers(), seed_import.internet_answers())
        await asyncio.to_thread(seed_import.load_again)
        await _tried()
        assert machine.fetches == 3 and seed_import.standing() == "waiting"
    _served(machine, scene)


def test_an_attempt_a_kill_left_open_keeps_its_button_with_no_network_too(machine):
    """A start's rule holds for a word's try: what was cut off is the owner's
    alone to run again, so nothing waits — and a held-back try begins no other."""
    machine.node.db_execute(
        """INSERT INTO seed_attempts (version, started_at, attempts, release, memory_mib, by_owner)
           VALUES (%(v)s, now(), 1, %(r)s, 993, false)""", {"v": machine.version, "r": seed_import._release()})

    async def scene():
        await asyncio.to_thread(seed_import.load_again)         # his tap, with no network
        assert machine.fetches == 1 and seed_import.standing() == "stopped"
        seed_import.internet_answers()
        await _tried()
        assert machine.fetches == 1
    _served(machine, scene)


@pytest.mark.parametrize("fails, waits", [
    (urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused")), True),
    (TimeoutError("timed out"), True),
    (ConnectionResetError(errno.ECONNRESET, "reset"), True),
    (urllib.error.HTTPError("https://example.invalid/seed", 404, "Not Found", {}, None), False),
    (OSError(errno.ENOSPC, "No space left on device"), False),
])
def test_only_a_missing_network_is_waited_for(machine, fails, waits):
    machine.fails = fails
    _start(machine)

    async def scene():
        assert seed_import.standing() == ("waiting" if waits else "missing")
        seed_import.internet_answers()
        await _tried()
        assert machine.fetches == (2 if waits else 1)
    _served(machine, scene)


def test_where_a_start_listens_for_its_network(machine, monkeypatch):
    """Where the machine's addresses are this process's to hear, and while the
    bundle is not in."""
    import claude_code_runner
    for docker, host, wanted in [(False, False, True), (True, True, True), (True, False, False)]:
        monkeypatch.setattr(claude_code_runner, "IN_DOCKER", docker)
        monkeypatch.setattr(seed_import.settings, "sautium_host_network", host)
        assert seed_import.network_wanted() is wanted
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    machine.node.db_execute("INSERT INTO _schema_migrations (filename) VALUES (%(m)s)",
                            {"m": f"seed_v{machine.version}"})
    assert seed_import.network_wanted() is False


def test_the_launchers_word_reaches_the_import(machine):
    """In launcher mode the DHT and the master's stream are the launcher's
    process's: what it hears comes as a NOTIFY."""
    from routers import settings as settings_router
    _start(machine)
    machine.address, machine.up = LAN, True
    settings_router._on_sync_notify([SimpleNamespace(channel="sautium_internet", payload="")])
    asyncio.run(_tried())
    assert seed_import.standing() == "here" and machine.fetches == 2
    assert "sautium_internet" in settings_router._sync_listener.channels


def test_what_an_empty_home_is_told(node, monkeypatch):
    import library_root
    monkeypatch.chdir(BACKEND)                       # main mounts static/ from its folder
    import main
    from routers import home
    from routers import settings as settings_router
    monkeypatch.setattr(library_root, "env_folder", lambda: None)
    monkeypatch.setattr(seed_import, "standing", lambda: "missing")
    monkeypatch.setitem(main._scan_state, "running", False)
    monkeypatch.setattr(main, "_scan_pending", None)
    assert home.why_empty() == {"own": "none", "curated": "missing"}
    monkeypatch.setattr(library_root, "_rows", [{"id": 1, "path": "/music", "label": None}])
    assert home.why_empty()["own"] == "unread"                  # and no scan is about to read it
    # a folder just added, its watch being armed: its scan comes by itself
    with settings_router.folder_coming:
        assert home.why_empty()["own"] == "reading"
    # a scan waiting its turn is one under way: no button stands for it to take away
    monkeypatch.setattr(main, "_scan_pending", object())
    assert home.why_empty()["own"] == "reading"
    monkeypatch.setattr(main, "_scan_pending", None)
    monkeypatch.setitem(main._scan_state, "running", True)
    assert home.why_empty()["own"] == "reading"
    monkeypatch.setitem(main._scan_state, "running", False)
    settings_router._write("library.last_scan_at", "2026-12-23T10:00:00+00:00")
    # neither shelf shows music beyond the library: the curated albums would not come here
    monkeypatch.setattr(settings_router, "phantoms_shown", lambda place, places: False)
    assert home.why_empty() == {"own": "nothing", "curated": None}


def test_a_profiles_country_can_be_taken_back(node):
    """The form's "(none)" sends null; a request that names no country leaves it."""
    from routers.profile import ProfileUpdate, update_profile
    assert update_profile(ProfileUpdate(country="ua"))["country"] == "UA"
    assert update_profile(ProfileUpdate(city="Lviv"))["country"] == "UA"
    assert update_profile(ProfileUpdate(country=None))["country"] is None
