"""An HQPlayer 5 is registered, picked and shown like a 6 (HQP5-COMPAT-1, B-253).

5's control protocol has no <LibraryGetHash/>, and the registry asked every
HQPlayer for its library hash: an HQPlayer 5 got no hqp_endpoints row, the
screen had nothing to key its facts, the Benchmark and the comparisons by
ear on, and the words called it "not answering" while it played. A FakeHqp
speaking 5 (FakeHqp.as_5) and one speaking 6 go through the same steps — the
person's "Add device by address", the pick, the HQPlayer screen — on the
module's scratch database."""

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")

import hqp_library  # noqa: E402
from config import settings  # noqa: E402
from routers import hqplayer as hqp_router  # noqa: E402
from routers import player  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from tests.test_hqp_backend import FakeHqp, _fresh_links  # noqa: E402
from tests.test_scan_unreachable import cur, library, main_module  # noqa: E402,F401

SIX_REQUESTS = {"LibraryGetHash", "GetJunkFilters", "SetJunkFilter"}


@pytest.fixture(params=[5, 6])
def hqp(request, cur, scratch_dsn, monkeypatch):
    """An HQPlayer on loopback, of each protocol, that nobody picked yet —
    on a pool of the node's own size: the test drives a whole output (its
    poller, its meter, the library's check on a thread of its own) beside
    the test's own reads, more at once than the scan tests' pool of two
    holds (`cur`)."""
    import db_pool
    import psycopg2.pool
    monkeypatch.setattr(db_pool, "_pool", psycopg2.pool.ThreadedConnectionPool(
        1, db_pool.MAX_CONNECTIONS, dsn=scratch_dsn))
    fake = FakeHqp()
    if request.param == 5:
        fake.as_5()
    else:
        fake.replies["LibraryGetHash"] = '<LibraryGetHash value="h6"/>'
    cur.execute("DELETE FROM hqp_endpoints")
    cur.execute("DELETE FROM user_settings WHERE key IN ('output.type', 'hqplayer.host', 'hqplayer.port')")
    monkeypatch.setattr(settings, "hqplayer_host", None)
    monkeypatch.setattr(settings, "hqplayer_port", 4321)
    monkeypatch.setattr(settings, "hqplayer_enabled", False)
    _fresh_links()
    yield fake
    _fresh_links()
    fake.close()
    db_pool._pool.closeall()
    # the pick the test saved is the test's alone
    cur.execute("DELETE FROM user_settings WHERE key IN ('output.type', 'hqplayer.host', 'hqplayer.port')")
    cur.execute("DELETE FROM hqp_endpoints")


def test_an_hqplayer_added_by_address_is_registered_picked_and_shown_as_a_6_is(hqp, cur, library, main_module,
                                                                              caplog, monkeypatch):
    fake = hqp
    caplog.set_level("INFO")
    firsts = []
    real_request = hqp_library.request_sync

    def request_sync(host, port, *, first):
        firsts.append(first)
        real_request(host, port, first=first)
    monkeypatch.setattr(hqp_library, "request_sync", request_sync)
    entry = player._probe_hqplayer("127.0.0.1", fake.port)
    assert entry is not None and entry["endpoint_id"] is not None
    cur.execute("SELECT id, hqp_version, hqp_engine, library_hash, last_synced_at FROM hqp_endpoints")
    rows = cur.fetchall()
    version, engine = ("5.17.3", "5.36.3") if fake.protocol == 5 else ("6", "6.2.3")
    assert rows == [(entry["endpoint_id"], version, engine, None, None)]

    settings_router._apply_hqplayer_address("127.0.0.1", fake.port)
    state = hqp_router.get_state(dsp=True)
    assert state["connected"] is True
    assert (state["endpoint_id"], state["label"]) == (entry["endpoint_id"], "HQPlayer · fake")
    assert state["info"]["version"] == version
    assert state["library"]["synced"] is False
    # what keys on the row has one: the Benchmark's block names no missing
    # registration (with no queue, what it lacks is a source to plan from)
    assert state["benchmark"]["no_estimate"] == "source", state["benchmark"]

    # its library is looked at by the link's first answer alone: a return,
    # or a re-attach (a hold's end, the play gate's), is no first answer
    from playback import hqp_link
    from playback.manager import manager
    try:
        manager.activate("hqplayer", stop_old=False)
        assert firsts == [True]
        assert hqp_link.link_for("127.0.0.1", fake.port).library_looked
        manager.activate("hqplayer", again=True, stop_old=False)
        manager.active._library_check(answered=True)
        assert firsts == [True, False, False]
    finally:
        manager.activate(None, stop_old=False)
    # the output gone and its threads ended, it holds no connection
    import threading
    import db_pool
    for thread in threading.enumerate():
        if thread.name in ("hqp-library-check", "hqp-status-poller"):
            thread.join(10)
    assert not db_pool._pool._used

    # the hash is asked of a 6 alone; no 6-only request reaches a 5
    sent = {c for c, _ in fake.commands}
    assert ("LibraryGetHash" in sent) is (fake.protocol == 6)
    if fake.protocol == 5:
        assert not sent & SIX_REQUESTS
    assert "not answering" not in caplog.text
