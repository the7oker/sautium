"""What an empty Home is told (B-586, F9): how the owner's own music stands and
how the curated albums do, on real databases
built from the migrations — skipped without a cluster. And Edit profile's
country, taken back to none."""

import sys
import threading
from pathlib import Path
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
