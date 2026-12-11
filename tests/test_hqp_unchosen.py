"""No connection to an HQPlayer the person never chose (PI-NODE-2C DESIGN §4, H1).

Before this, "the HQPlayer this node drives" had no single home: readers
fell back from the saved address to the config's default (127.0.0.1:4321),
so on a node whose owner chose no HQPlayer the Library route connected there
at every wake of its stream, five routes and the assistant's tools asked it,
the picker's scan could mint a registry row at it, and a pick with no
address wrote it down as the choice. Now the saved pick is the one fact
(hqp_library.driven); with none there is no link, one refusal, and the
link's own connect refuses an address nobody chose, registered or is
probing.

A FakeHqp listens on loopback as the address the environment names; it
counts every connection it accepts. On the module's scratch database."""

import asyncio
import contextlib
import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")

import db_migrate  # noqa: E402
import hqp_library  # noqa: E402
from config import settings  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from playback import hqp_link  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from routers import hqplayer as hqp_router  # noqa: E402
from routers import player  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from tests.test_hqp_backend import FakeHqp, _fresh_links  # noqa: E402
from tests.test_scan_unreachable import cur, library, main_module  # noqa: E402,F401
from tools import definitions  # noqa: E402


@pytest.fixture
def default_hqp(cur, monkeypatch):
    """An HQPlayer at the address the environment names, on a node whose
    owner chose none: the start's overlay finds no saved pick."""
    fake = FakeHqp()
    cur.execute("DELETE FROM hqp_endpoints")
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    monkeypatch.setattr(settings, "hqplayer_port", fake.port)
    monkeypatch.setattr(settings, "hqplayer_enabled", False)
    _fresh_links()
    settings_router.load_hqplayer_from_db()
    yield fake
    _fresh_links()
    fake.close()


def _refused(call, *a, **kw):
    with pytest.raises(HTTPException) as refused:
        call(*a, **kw)
    assert (refused.value.status_code, refused.value.detail) == (409, hqp_link.NOT_CHOSEN)


def _rows(cur):
    cur.execute("SELECT count(*) FROM hqp_endpoints")
    return cur.fetchone()[0]


def test_with_no_hqplayer_chosen_nothing_connects_to_the_default_address(default_hqp, cur, library,
                                                                        main_module, monkeypatch):
    fake = default_hqp
    assert hqp_library.driven() is None and hqp_link.selected() is None

    lib = asyncio.run(settings_router._library_state())["hqp_library"]
    assert (lib["endpoint"], lib["endpoints"]) == (None, [])
    assert settings_router.get_hqplayer_prefs()["host"] is None
    assert settings_router.get_output_prefs()["busy"] is None
    assert [e for e in player._hqplayer_entries() if e["configured"]] == []

    _refused(hqp_router.get_state)
    _refused(hqp_router.get_state, dsp=True)
    _refused(hqp_router.get_facts, "filter", "poly-sinc-gauss-long")
    _refused(hqp_router.set_config, hqp_router.ConfigRequest(shaper="NS9"))
    _refused(hqp_router.set_filter, hqp_router.FilterRequest(name="poly-sinc-gauss-long"))
    _refused(hqp_router.nudge_volume, hqp_router.VolumeRequest(delta=1))
    _refused(settings_router.trigger_hqp_sync)
    _refused(settings_router.trigger_hqp_sync, confirm=True)
    _refused(settings_router.trigger_hqp_rescan)

    # the assistant, both surfaces: an unset output is this device, not "HQPlayer may have it"
    for tool in hqp_router.hqp_assistant.READS:
        assert hqp_router._assistant_read(tool, {}).output == "browser"
    with pytest.raises(ConnectionError, match="not the active audio output"):
        definitions._hqp_gate()
    with pytest.raises(ConnectionError, match="not the active audio output"):
        with definitions._hqp_asking():
            pass

    # the start: nothing chosen is the browser, whatever the environment enables
    monkeypatch.setattr(settings, "hqplayer_enabled", True)
    monkeypatch.setattr(PlaybackManager, "_schedule_persist", lambda self: None)
    manager = PlaybackManager()
    manager.init_from_settings()
    try:
        assert manager.active.id == "browser"
    finally:
        manager.activate(None)
    player.start_status_poller()

    assert fake._conns == []
    assert _rows(cur) == 0


def test_the_mcp_servers_gate_refuses_an_unset_output(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "assistant_server_unchosen", BACKEND.parent / "mcp" / "assistant_server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "_output_prefs", lambda: {"type": None, "held": None, "busy": None})
    with pytest.raises(ConnectionError, match="not the active audio output .currently: browser."):
        server._hqp_gate()


def test_a_pick_of_hqplayer_with_no_address_is_refused_and_writes_nothing(default_hqp, cur):
    _refused(settings_router._put_output_prefs, settings_router.OutputPrefs(type="hqplayer"))
    cur.execute("SELECT key FROM user_settings WHERE key IN ('output.type', 'hqplayer.host', 'hqplayer.port')")
    assert cur.fetchall() == []
    assert default_hqp._conns == []
    with pytest.raises(HTTPException) as blank:
        settings_router.put_hqplayer_prefs(settings_router.HqplayerPrefs(host="  "))
    assert blank.value.status_code == 400
    assert hqp_library.driven() is None


def test_the_links_connect_refuses_an_address_nobody_chose_registered_or_probes(default_hqp, cur):
    fake = default_hqp
    at = ("127.0.0.1", fake.port)
    with pytest.raises(hqp_link.NotChosen):
        hqp_library.get_info(*at)
    assert fake._conns == []

    # a registered row's address (a library the person imported, a box they added) is asked
    cur.execute("INSERT INTO hqp_endpoints (name, host, port) VALUES ('box', %s, %s)", at)
    assert hqp_library.get_info(*at)["product"]
    assert len(fake._conns) == 1

    # ...and no longer once the row is forgotten: a link nothing drives kept no socket to ride
    cur.execute("DELETE FROM hqp_endpoints")
    with pytest.raises(hqp_link.NotChosen):
        hqp_library.get_info(*at)

    # the person's own look at an address (the scan, "Add device by address") — while it lasts
    with hqp_link.probing(*at) as link:
        assert hqp_library.get_info(*at)["product"]
        assert link is hqp_link.link_for(*at)
    assert link._probes == 0 and not link._may_dial(at)
    with pytest.raises(hqp_link.NotChosen):
        hqp_library.get_info(*at)
    assert len(fake._conns) == 2


def test_the_chosen_hqplayer_is_asked_as_before(default_hqp, cur):
    fake = default_hqp
    settings_router._apply_hqplayer_address("127.0.0.1", fake.port)
    assert hqp_library.driven() == ("127.0.0.1", fake.port)
    assert hqp_link.selected() is hqp_link.chosen()
    state = hqp_router.get_state()
    assert state["connected"] is True and fake._conns
    # ...and the choice is the saved rows: a start reads it back
    settings.hqplayer_host = None
    settings_router.load_hqplayer_from_db()
    assert hqp_library.driven() == ("127.0.0.1", fake.port)


# -- B-362: the HQPlayer on this machine is saved under the machine's name -------------------
#
# The scan finds the HQPlayer on this machine at one of its LAN addresses, and the
# pick saved that address: the master Pi, moved from Wi-Fi to the wire, kept a pick
# of an address it no longer had. "192.0.2.7" stands in for this machine's Wi-Fi
# address: one of its own while it is in the Host guard's set, gone once it is not.

WIFI = "192.0.2.7"


@pytest.fixture
def wifi(monkeypatch):
    """This machine's Wi-Fi address on its interface while the test holds it
    — `gone()` is the network change, `up()` the network back; a launcher or
    a host-networked node, whose own name is the loopback the fake listens
    on. The Host guard's set holds it too, as it would have learned it, and
    keeps it past `gone()`, as it does."""
    import auth_hmac
    import claude_code_runner
    import tls_gen
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    monkeypatch.setattr(auth_hmac, "_allowed_hosts", auth_hmac._allowed_host_set() | {WIFI})
    monkeypatch.setattr(auth_hmac, "_host_misses", {})
    held = {WIFI}
    monkeypatch.setattr(tls_gen, "detect_own_ipv4s", lambda: sorted(held))

    class Net:
        @staticmethod
        def gone():
            # the Host guard keeps what it learned until the process ends:
            # this machine's HQPlayer is read off the interfaces alone
            held.discard(WIFI)

        @staticmethod
        def up():
            held.add(WIFI)
    return Net


def test_a_pick_of_this_machine_at_its_lan_address_outlives_the_address(default_hqp, cur, wifi):
    fake = default_hqp
    settings_router._apply_hqplayer_address(WIFI, fake.port)
    assert _saved(cur)["hqplayer.host"] == "127.0.0.1"
    wifi.gone()
    settings.hqplayer_host = None
    settings_router.load_hqplayer_from_db()
    assert hqp_library.driven() == ("127.0.0.1", fake.port)
    assert hqp_router.get_state()["connected"] is True


@pytest.mark.parametrize("host", ["192.0.2.10", "127.0.0.1", "localhost", "host.docker.internal"])
def test_another_machine_and_this_machines_names_are_saved_as_picked(default_hqp, cur, wifi, host):
    settings_router._apply_hqplayer_address(host, 4321)
    assert _saved(cur)["hqplayer.host"] == host


def test_a_bridged_docker_node_saves_the_hosts_address_as_picked(default_hqp, cur, wifi, monkeypatch):
    """Its loopback is its own container, and Docker's name for the host
    does not always reach HQPlayer: the host's address is the way the docs
    give for that (HQPLAYER_INTEGRATION § "Docker Connection Issues")."""
    import claude_code_runner
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    monkeypatch.setattr(settings, "sautium_host_network", False)
    settings_router._apply_hqplayer_address(WIFI, 4321)
    assert _saved(cur)["hqplayer.host"] == WIFI
    monkeypatch.setattr(settings, "sautium_host_network", True)      # the Pi's
    settings_router._apply_hqplayer_address(WIFI, 4321)
    assert _saved(cur)["hqplayer.host"] == "127.0.0.1"


# The registry row of this machine's HQPlayer is the loopback's too: at one of
# the machine's LAN addresses it was lost with the address, and the next
# contact minted a row without its measurements.

_SEEN = {"hqp_name": "pi", "product": "Signalyst HQPlayer Embedded", "current_hash": "",
         "info": {"name": "pi", "product": "Signalyst HQPlayer Embedded", "version": "6", "engine": "6.3.3",
                  "platform": "Linux"}}


def _row(cur, host, facts=None, hqp_name="pi") -> int:
    cur.execute("INSERT INTO hqp_endpoints (name, host, port, product, hqp_name, host_cpu, host_cores, host_gpu) "
                "VALUES (%s, %s, 4321, 'Signalyst HQPlayer Embedded', %s, %s, %s, %s) RETURNING id",
                (host, host, hqp_name, *(facts or (None, None, None))))
    return cur.fetchone()[0]


def _speed(cur, endpoint, filter_, seen):
    cur.execute("INSERT INTO hqp_dsp_speed (hqp_endpoint_id, hqp_engine, mode, rate_out, filter, shaper, "
                "convolution, src_rate, src_channels, n, speed_p10, speed_median, last_seen) VALUES "
                "(%s, '6.3.3', 'PCM', 705600, %s, 'none', false, 44100, 2, 9, 1.5, 2.0, %s)",
                (endpoint, filter_, seen))


def _contact(host, name="pi"):
    """The scan's or the attach's first contact at `host`, answered by the
    HQPlayer called `name`: resolve_endpoint's answer, its network read
    standing in (the row at the address, if it met that HQPlayer)."""
    facts = {**_SEEN, "hqp_name": name, "info": {**_SEEN["info"], "name": name}}
    ep = hqp_library.endpoint_by_address(host, 4321)
    same = ep is not None and (ep["hqp_name"] or name) == name
    return hqp_library.ensure_endpoint(host, 4321, (ep, "address", facts) if same else (None, None, facts))


@pytest.fixture
def machine(monkeypatch):
    """This machine's host facts, as a row of its HQPlayer holds them."""
    monkeypatch.setattr(hqp_library, "_unproven_said", set(), raising=False)
    here = hqp_library._this_machine()
    return here["cpu"], here["cores"], here["gpu"]


@pytest.mark.parametrize("row", ["this machine's", "a box's", "none of its own"])
def test_a_saved_pick_of_this_machines_address_is_saved_as_the_loopback_at_a_start(
        default_hqp, cur, wifi, machine, row):
    """A pick saved before the rule takes the loopback at the first start
    that has its address on an interface — never once and for all: an
    address not up yet (a Pi before its network is) is the next start's —
    and only where its own row proves it this machine's HQPlayer: a café's
    DHCP may give the machine the address of the box picked at home. A pick
    with no row of its own is never rewritten, a proven row of this machine
    at the loopback notwithstanding."""
    if row == "none of its own":
        _row(cur, "127.0.0.1", machine)
    else:
        _row(cur, WIFI, machine if row == "this machine's" else None)
    _set(cur, output_type="hqplayer", hqplayer_host=WIFI, hqplayer_port=4321)
    wifi.gone()
    settings_router.load_hqplayer_from_db()
    assert (hqp_library.driven(), _saved(cur)["hqplayer.host"]) == ((WIFI, 4321), WIFI)
    wifi.up()                                               # its network up
    settings_router.load_hqplayer_from_db()
    saved = "127.0.0.1" if row == "this machine's" else WIFI
    assert (hqp_library.driven(), _saved(cur)["hqplayer.host"]) == ((saved, 4321), saved)


def test_this_machines_row_at_its_lan_address_is_the_loopbacks_and_files_go_by_path(
        default_hqp, cur, wifi, machine):
    from playback import hqp_backend
    old = _row(cur, WIFI, machine)
    _speed(cur, old, "sinc-L", "2026-12-01")
    assert _contact(WIFI)["id"] == old
    cur.execute("SELECT host FROM hqp_endpoints WHERE id = %s", (old,))
    assert cur.fetchone()[0] == "127.0.0.1"
    settings_router._apply_hqplayer_address(WIFI, 4321)
    wifi.gone()                                             # the network changed
    assert hqp_library.driven_endpoint()["id"] == old
    assert hqp_backend._stream_mode() is False              # by path, as on this machine
    cur.execute("SELECT count(*) FROM hqp_dsp_speed WHERE hqp_endpoint_id = %s", (old,))
    assert cur.fetchone()[0] == 1


def test_this_machines_two_rows_are_folded_the_newer_speed_kept_nothing_dropped(
        default_hqp, cur, wifi, machine):
    keep, old = _row(cur, "127.0.0.1"), _row(cur, WIFI, machine)
    _speed(cur, keep, "sinc-L", "2026-12-01")
    _speed(cur, old, "sinc-L", "2026-12-05")          # one key on both: the newer stays
    _speed(cur, keep, "sinc-M", "2026-12-02")
    _speed(cur, old, "poly-sinc-gauss", "2026-11-20")
    cur.execute("INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form, from_s, "
                "length_s, tolerance_s) VALUES (%s, '6.3.3', 'pcm', '1x', false, 'pair', 30, 8, 0.15) RETURNING id",
                (old,))
    sitting = cur.fetchone()[0]
    cur.execute("INSERT INTO hqp_ab_duels (sitting_id, n, first_name, second_name, answer) "
                "VALUES (%s, 1, 'sinc-L', 'sinc-M', 'second')", (sitting,))
    cur.execute("INSERT INTO hqp_benchmark_runs (hqp_endpoint_id, hqp_engine, mode, points_planned, pre_mode, "
                "pre_rate, pre_filter, pre_filter1x, pre_shaper, pre_volume) "
                "VALUES (%s, '6.3.3', 'PCM', 4, 0, 0, 0, 0, 0, -3)", (old,))
    # one sitting under both rows (life_merge's key, its start): the survivor's stays, with its duels
    for endpoint, answer in ((keep, "first"), (old, "second")):
        cur.execute("INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form, from_s, "
                    "length_s, tolerance_s, started_at) VALUES (%s, '6.3.3', 'pcm', '1x', false, 'pair', 60, 8, "
                    "0.15, '2026-12-03 20:00+00') RETURNING id", (endpoint,))
        twin = cur.fetchone()[0]
        cur.execute("INSERT INTO hqp_ab_duels (sitting_id, n, first_name, second_name, answer) "
                    "VALUES (%s, 1, 'sinc-L', 'sinc-M', %s)", (twin, answer))
    cur.execute("INSERT INTO hqp_dsp_samples (hqp_endpoint_id, hqp_engine, source, mode, rate_out, filter, shaper, "
                "convolution, adaptive, src_rate, src_channels, src_sdm, process_speed) VALUES "
                "(%s, '6.3.3', 'listen', 'PCM', 705600, 'sinc-L', 'none', false, false, 44100, 2, false, 2.0)", (old,))
    cur.execute("INSERT INTO hqp_ab_slow_starts (hqp_endpoint_id, hqp_engine, mode, convolution, rate_hz, filter, "
                "shaper, src_rate, src_channels) VALUES (%s, '6.3.3', 'PCM', false, 705600, 'sinc-L', 'none', "
                "44100, 2)", (old,))
    album = "6f1c2a3e-0000-4000-8000-0000000000b1"
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Fold')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                "VALUES (%s, '/Fold', 'hqplayer', %s)", (album, old))
    assert _contact(WIFI)["id"] == keep
    cur.execute("SELECT d.answer::text FROM hqp_ab_sittings s JOIN hqp_ab_duels d ON d.sitting_id = s.id "
                "WHERE s.started_at = '2026-12-03 20:00+00'")
    assert cur.fetchall() == [("first",)]
    cur.execute("SELECT hqp_endpoint_id FROM hqp_dsp_samples UNION ALL "
                "SELECT hqp_endpoint_id FROM hqp_ab_slow_starts UNION ALL "
                "SELECT hqp_endpoint_id FROM album_variants WHERE album_id = %s", (album,))
    assert cur.fetchall() == [(keep,), (keep,), (keep,)]
    cur.execute("SELECT filter, last_seen::date::text FROM hqp_dsp_speed WHERE hqp_endpoint_id = %s ORDER BY filter",
                (keep,))
    assert cur.fetchall() == [("poly-sinc-gauss", "2026-11-20"), ("sinc-L", "2026-12-05"), ("sinc-M", "2026-12-02")]
    cur.execute("SELECT s.hqp_endpoint_id, count(d.n) FROM hqp_ab_sittings s JOIN hqp_ab_duels d "
                "ON d.sitting_id = s.id WHERE s.id = %s GROUP BY 1", (sitting,))
    assert cur.fetchall() == [(keep, 1)]
    cur.execute("SELECT hqp_endpoint_id FROM hqp_benchmark_runs")
    assert cur.fetchall() == [(keep,)]
    cur.execute("SELECT id, host FROM hqp_endpoints ORDER BY id")
    assert cur.fetchall() == [(keep, "127.0.0.1")]


def test_a_fold_moves_every_table_that_names_an_endpoint(cur):
    """A table missing from the fold's list loses its rows with the row
    that goes (ON DELETE CASCADE): the list is the catalogue's."""
    cur.execute("SELECT conrelid::regclass::text FROM pg_constraint "
                "WHERE contype = 'f' AND confrelid = 'hqp_endpoints'::regclass")
    assert {name for name, in cur.fetchall()} == set(hqp_library._ENDPOINT_TABLES)


@pytest.mark.parametrize("facts", ["another machine's", "another HQPlayer's", "none"])
def test_a_row_at_this_machines_address_not_proven_its_own_is_left_alone(
        default_hqp, cur, wifi, machine, caplog, facts):
    """DHCP may give this machine an address an Embedded box once held: an
    address being the machine's now proves nothing; its row's hardware, and
    the HQPlayer it met, do."""
    import logging
    caplog.set_level(logging.WARNING, logger="hqp_library")
    box = _row(cur, WIFI, ("Cortex-A76 elsewhere", 99, None) if facts == "another machine's"
               else machine if facts == "another HQPlayer's" else None,
               hqp_name="elsewhere" if facts == "another HQPlayer's" else "pi")
    _speed(cur, box, "sinc-L", "2026-12-01")
    here = _contact(WIFI)
    _contact(WIFI)
    assert here["id"] != box and here["host"] == "127.0.0.1"
    cur.execute("SELECT host FROM hqp_endpoints WHERE id = %s", (box,))
    assert cur.fetchone()[0] == WIFI
    cur.execute("SELECT count(*) FROM hqp_dsp_speed WHERE hqp_endpoint_id = %s", (box,))
    assert cur.fetchone()[0] == 1
    said = [r for r in caplog.records if "is another HQPlayer" in r.getMessage()]
    assert len(said) == (0 if facts == "none" else 1)


def test_this_machines_hardware_is_never_stamped_on_another_boxs_row(default_hqp, cur, wifi, machine):
    """The hardware is the proof: an HQPlayer on this machine stamps it only
    on a row of that HQPlayer — not on a box's row at the machine's address
    — and a box met at an address this machine no longer has (the Host
    guard still holding it) is no HQPlayer of this machine."""
    box = _row(cur, WIFI, None, hqp_name="box")
    hqp_library.note_info(box, _SEEN["info"], here=True)            # this machine's "pi" answering
    cur.execute("SELECT host_cpu, host_cores, host_gpu FROM hqp_endpoints WHERE id = %s", (box,))
    assert cur.fetchone() == (None, None, None)
    wifi.gone()
    _contact(WIFI, "box")                                            # the box, back at its address
    cur.execute("SELECT host, host_cpu, host_cores, host_gpu FROM hqp_endpoints WHERE id = %s", (box,))
    assert cur.fetchone() == (WIFI, None, None, None)
    wifi.up()
    assert not hqp_library.pick_proven_here(WIFI, 4321)


class _Attached:
    """The attached HQPlayer output, as the registry sees it: the row it
    holds, and how often it was told to look it up again."""
    id = "hqplayer"

    def __init__(self, held):
        self.held_endpoint_id, self.told = held, 0

    def endpoint_forgotten(self):
        self.told += 1


def test_a_fold_never_lands_in_another_hqplayers_loopback_row(default_hqp, cur, wifi, machine, monkeypatch):
    """This machine's HQPlayer renamed (a Desktop takes its computer's
    name): the loopback's row is another HQPlayer's now, which has moved on
    — it gives the address up with everything it holds, and the output that
    held it looks its row up again; the proven row at the machine's address
    is the loopback's, with its own."""
    from playback import manager as manager_mod
    other = _row(cur, "127.0.0.1", machine, hqp_name="old-name")
    attached = _Attached(other)
    monkeypatch.setattr(manager_mod.manager, "_active", attached)
    _speed(cur, other, "sinc-L", "2026-11-01")
    mine = _row(cur, WIFI, machine)
    _speed(cur, mine, "sinc-M", "2026-12-01")
    assert _contact(WIFI)["id"] == mine
    cur.execute("SELECT e.id, e.host, s.filter FROM hqp_endpoints e JOIN hqp_dsp_speed s "
                "ON s.hqp_endpoint_id = e.id ORDER BY e.id")
    assert cur.fetchall() == [(other, None, "sinc-L"), (mine, "127.0.0.1", "sinc-M")]
    assert attached.told == 1


def test_no_pick_on_a_node_sharing_the_hosts_network_is_no_error(default_hqp, wifi, monkeypatch):
    """Unset counts as here, as the Host guard says: the HQPlayer screen's
    settings and the diagnostics' log source answer with no pick at all."""
    from playback import hqp_backend
    from playback import hqp_diagnostics as diag
    monkeypatch.setattr(settings, "hqplayer_host", None)
    assert hqp_library.is_here(None) is True
    assert hqp_backend._stream_mode() is False
    assert diag.log_source(hqp_link.selected(), {})["kind"] == "local"


def test_whether_the_hqplayer_driven_is_here_is_decided_at_its_links_events(default_hqp, wifi, monkeypatch):
    """B-362's case: this machine's addresses change under a saved pick (one
    saved at its Wi-Fi address before the rule, no row of its own to prove
    it — never rewritten). Whether the HQPlayer driven is this machine's is
    its link's, decided at the link's events — made, chosen, readdressed,
    attached, a connection made — and read between them: a queue's items
    ask it per item, never the interfaces. The address leaving the machine
    ends the connection; the link's next one, HQPlayer's return, decides it
    again — here, a box that has the address now: streams."""
    import hqplayer_client
    from playback import hqp_backend
    from playback import hqp_diagnostics as diag
    fake = default_hqp
    real = hqplayer_client.connect_address
    monkeypatch.setattr(hqplayer_client, "connect_address", lambda h: "127.0.0.1" if h == WIFI else real(h))
    monkeypatch.setattr(hqp_link, "CIRCUIT_COOLDOWN_S", 0.0)
    monkeypatch.setattr(settings, "hqplayer_host", WIFI)
    monkeypatch.setattr(settings, "hqplayer_port", fake.port)
    link = hqp_link.selected()
    with link.asking() as c:
        assert c.get_status() is not None
    assert hqp_backend._stream_mode() is False                       # by path
    asked = []
    real_is_here = hqp_library.is_here
    monkeypatch.setattr(hqp_library, "is_here", lambda host: asked.append(host) or real_is_here(host))
    wifi.gone()
    for _ in range(3):                                               # a queue's items: no event among them
        assert hqp_backend._stream_mode() is False
        assert diag.log_source(hqp_link.selected(), {})["kind"] == "local"
    assert asked == []
    fake.close()
    with pytest.raises(ConnectionError):
        with link.asking() as c:
            c.get_status()
    fake.come_back()
    with link.asking() as c:
        assert c.get_status() is not None
    assert hqp_link.selected() is link
    assert hqp_backend._stream_mode() is True
    assert diag.log_source(link, {"product": "Signalyst HQPlayer Embedded"})["kind"] == "web"
    assert asked == [WIFI]


def _registry():
    with hqp_link._registry_lock:
        return dict(hqp_link._links)


def test_this_machines_loopback_never_gets_the_link_dialling_an_address_it_lost(default_hqp, wifi, monkeypatch):
    """B-368: a pick at this machine's Wi-Fi address (saved before B-362's
    rule) has its link under this machine's key while the address is here —
    the loopback's one link too. Once the address leaves, the loopback (the
    loopback row's library requests) is never handed the link that dials
    it, though no event of that link's own has come yet: it moves to the
    address's own key, still the one link of the HQPlayer driven — whether
    it is here its own next event's to decide — and the loopback gets a
    link of its own."""
    fake = default_hqp
    monkeypatch.setattr(settings, "hqplayer_host", WIFI)
    monkeypatch.setattr(settings, "hqplayer_port", fake.port)
    link = hqp_link.selected()
    assert hqp_link.link_for("127.0.0.1", fake.port) is link         # one HQPlayer, one link
    wifi.gone()
    loop = hqp_link.link_for("127.0.0.1", fake.port)
    assert loop is not link
    assert (loop.host, loop.client.host, loop.here) == ("127.0.0.1", "127.0.0.1", True)
    assert hqp_link.selected() is link and hqp_link.link_for(WIFI, fake.port) is link
    assert (link.key, link.host, link.here) == ((WIFI, fake.port), WIFI, True)
    assert hqp_link.link_for("127.0.0.1", fake.port) is loop
    assert _registry() == {("here", fake.port): loop, (WIFI, fake.port): link}
    link.decide_here()                                               # its next event: a connection
    assert not link.here and _registry() == {("here", fake.port): loop, (WIFI, fake.port): link}
    assert hqp_link.choose("127.0.0.1", fake.port) is loop and link.state != "open"


def test_a_link_follows_its_address_out_of_this_machine_and_back_at_its_own_events(default_hqp, wifi, monkeypatch):
    """The driven link moves at its own event — a connection made — when its
    address has left this machine, so the loopback's next ask reads no
    interface; and when the address comes back (a Wi-Fi hand-off, a DHCP
    renew), its next event puts it back under this machine's key, where the
    loopback's own link retires: one link for this machine's HQPlayer."""
    fake = default_hqp
    monkeypatch.setattr(settings, "hqplayer_host", WIFI)
    monkeypatch.setattr(settings, "hqplayer_port", fake.port)
    link = hqp_link.selected()
    wifi.gone()
    link._reached((WIFI, fake.port))
    assert (link.key, link.here) == ((WIFI, fake.port), False)
    asked = []
    real_is_here = hqp_library.is_here
    monkeypatch.setattr(hqp_library, "is_here", lambda host: asked.append(host) or real_is_here(host))
    loop = hqp_link.link_for("127.0.0.1", fake.port)
    assert loop is not link and WIFI not in asked
    assert _registry() == {("here", fake.port): loop, (WIFI, fake.port): link}
    wifi.up()
    link._reached((WIFI, fake.port))
    assert (link.key, link.here) == (("here", fake.port), True)
    assert _registry() == {("here", fake.port): link} and loop.state != "open"
    assert hqp_link.link_for("127.0.0.1", fake.port) is link and hqp_link.selected() is link


def test_the_driven_link_dials_the_pick_whichever_alias_made_it(default_hqp, wifi, monkeypatch):
    """The pick is this machine's loopback, but a library row left at its
    Wi-Fi address made the link first (one HQPlayer, one link). Taken as
    the chosen one, it dials the pick: the address leaving the machine moves
    nothing — the driven link is the one `selected()` gives, never a second
    one beside it, which the address's return would retire under a
    backend still attached."""
    fake = default_hqp
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    monkeypatch.setattr(settings, "hqplayer_port", fake.port)
    made = hqp_link.link_for(WIFI, fake.port)
    link = hqp_link.selected()
    assert link is made and (link.host, link.client.host) == ("127.0.0.1", "127.0.0.1")
    wifi.gone()
    link._reached((link.host, link.port))
    assert hqp_link.selected() is link and (link.key, link.here) == (("here", fake.port), True)
    wifi.up()
    link._reached((link.host, link.port))
    assert hqp_link.selected() is link and _registry() == {("here", fake.port): link}


def test_the_picker_keeps_this_machines_row_beside_a_boxs_row_at_its_address(default_hqp, cur, wifi, machine):
    """A row left at an address this machine has now, not proven its own (a
    box that held it), is that box in the picker — never "this computer",
    whose loopback row keeps its own entry."""
    here = _row(cur, "127.0.0.1", machine)
    box = _row(cur, WIFI, ("Cortex-A76 elsewhere", 4, None), hqp_name="box")
    entries = {e["endpoint_id"]: (e["host"], e["here"]) for e in player._hqplayer_entries() if e["known"]}
    assert entries == {here: ("127.0.0.1", True), box: (WIFI, False)}


def test_a_link_made_decides_by_its_key_the_interfaces_read_once(default_hqp, wifi, monkeypatch):
    """Keying the address answered whether it is this machine's: the link
    made for it — under the registry's lock — takes that answer, never reads
    the interfaces a second time."""
    asked = []
    real_is_here = hqp_library.is_here
    monkeypatch.setattr(hqp_library, "is_here", lambda host: asked.append(host) or real_is_here(host))
    link = hqp_link.link_for(WIFI, 4321)
    assert link.here and asked == [WIFI]


def test_a_connections_decision_never_lands_over_an_address_chosen_meanwhile(default_hqp, wifi, monkeypatch):
    """A connection made at the Wi-Fi address decides whether it is this
    machine's while the owner chooses a box's address on a route's thread:
    the decision of the address chosen last stands."""
    box = "192.0.2.10"
    link = hqp_link.link_for(WIFI, 4321)
    real_is_here = hqp_library.is_here
    chose = []

    def is_here(host):
        if host == WIFI and not chose:
            chose.append(box)
            link.readdress(box, 4321)               # the route's choice, between the read and the write
        return real_is_here(host)
    monkeypatch.setattr(hqp_library, "is_here", is_here)
    link._reached((WIFI, 4321))
    assert chose and (link.host, link.here) == (box, False)


def test_the_picker_lists_a_pick_at_an_unproven_row_of_its_address_once(default_hqp, cur, wifi, monkeypatch):
    """A pick saved at this machine's Wi-Fi address before the rule, its row
    there never stamped (no proof either way): one entry, that row, the
    selected one — never the row as a box beside a "this computer" the pick
    made up."""
    row = _row(cur, WIFI)
    monkeypatch.setattr(settings, "hqplayer_host", WIFI)
    monkeypatch.setattr(settings, "hqplayer_port", 4321)
    listed = [(e["endpoint_id"], e["host"], e["configured"]) for e in player._hqplayer_entries()
              if e["known"] or e["configured"]]
    assert listed == [(row, WIFI, True)]


def test_the_nodes_own_re_save_of_a_pick_never_writes_over_a_persons_pick_since(default_hqp, cur, wifi):
    """The re-save is written only over the pick it read: one the person
    made since stays his."""
    settings_router._apply_hqplayer_address("192.0.2.10", 4321)       # the person's, since
    assert settings_router._apply_hqplayer_address("127.0.0.1", None, only_if=WIFI) is False
    assert _saved(cur)["hqplayer.host"] == "192.0.2.10"


def test_the_row_the_attached_output_holds_is_the_one_a_fold_keeps(default_hqp, cur, wifi, machine, monkeypatch):
    """The attached output writes its samples, the Benchmark's run and a
    sitting under the row it holds: a fold keeps that row — at the loopback,
    the other's measurements in it — and tells the output to look it up
    again; nothing it writes next lands on a row that is gone."""
    from playback import manager as manager_mod
    keep = _row(cur, "127.0.0.1", machine)
    _speed(cur, keep, "sinc-L", "2026-12-01")
    held = _row(cur, WIFI, machine)
    _speed(cur, held, "sinc-M", "2026-12-02")
    attached = _Attached(held)
    monkeypatch.setattr(manager_mod.manager, "_active", attached)
    assert _contact(WIFI)["id"] == held
    assert attached.told == 1
    cur.execute("SELECT e.id, e.host, s.filter FROM hqp_endpoints e JOIN hqp_dsp_speed s "
                "ON s.hqp_endpoint_id = e.id ORDER BY s.filter")
    assert cur.fetchall() == [(held, "127.0.0.1", "sinc-L"), (held, "127.0.0.1", "sinc-M")]
    _speed(cur, held, "poly-sinc-gauss", "2026-12-03")                 # what it writes next lands


def test_the_pick_at_the_address_a_row_moves_from_moves_with_it(default_hqp, cur, wifi, machine):
    """The start found the address not up yet; a contact later moves the
    proven row to the loopback — the pick at that address goes with it, on
    the same proof, never left at an address with no row of its own."""
    _row(cur, WIFI, machine)
    _set(cur, output_type="hqplayer", hqplayer_host=WIFI, hqplayer_port=4321)
    wifi.gone()
    settings_router.load_hqplayer_from_db()
    wifi.up()
    _contact(WIFI)
    assert (hqp_library.driven(), _saved(cur)["hqplayer.host"]) == (("127.0.0.1", 4321), "127.0.0.1")


def test_the_attach_finding_this_machines_row_at_its_address_makes_it_the_loopbacks(
        default_hqp, cur, wifi, machine, monkeypatch):
    """The output's attach (check_library) finds the row by the loopback's
    alias of the machine's address: it registers it, so the row is the
    loopback's before the address can go — not only once a scan runs."""
    monkeypatch.setattr(hqp_library, "get_info", lambda host, port: _SEEN["info"])
    monkeypatch.setattr(hqp_library, "current_hash", lambda host, port, info: "")
    old = _row(cur, WIFI, machine)
    settings_router._apply_hqplayer_address(WIFI, 4321)
    hqp_library.check_library("127.0.0.1", 4321, first=True)
    cur.execute("SELECT id, host FROM hqp_endpoints")
    assert cur.fetchall() == [(old, "127.0.0.1")]
    wifi.gone()
    assert hqp_library.driven_endpoint()["id"] == old


def test_a_row_met_on_another_machine_keeps_no_hardware_of_this_one(default_hqp, cur, wifi, machine):
    """The row's hardware proves it this machine's HQPlayer: a box met at the
    address since (the same name, the default one) never inherits it."""
    row = _row(cur, WIFI, machine)
    hqp_library.note_info(row, _SEEN["info"], here=False)
    cur.execute("SELECT host_cpu, host_cores, host_gpu FROM hqp_endpoints WHERE id = %s", (row,))
    assert cur.fetchone() == (None, None, None)


def _scan_finding(monkeypatch, host):
    """One picker scan whose sweep heard an HQPlayer at `host` that no row
    knows; returns the addresses the scan registered."""
    import async_upnp_client.search as search
    import tls_gen
    registered = []

    async def no_search(*_a, **_k):
        return None

    async def sweep(found, found_hqp, course):
        found_hqp[host] = {"name": "desk", "product": "Signalyst HQPlayer Desktop 6"}

    class Link:
        def refuse(self):
            return None
    monkeypatch.setattr(tls_gen, "detect_private_host_ips", lambda: [])
    monkeypatch.setattr(search, "async_search", no_search)
    monkeypatch.setattr(player, "_unicast_sweep", sweep)
    monkeypatch.setattr(player, "_dlna_pins", lambda: {})
    monkeypatch.setattr(player, "_hqp_discovered", {})
    monkeypatch.setattr(player, "_dlna_reached", None)
    monkeypatch.setattr(player, "_hqp_scanned", False)
    monkeypatch.setattr(player, "_scan_said", {"boot": "test", "seq": 0, "running": None, "last": None})
    monkeypatch.setattr(player, "_dlna_discovered", {})
    monkeypatch.setattr(player.hqp_link, "probing", lambda host, port: contextlib.nullcontext(Link()))
    monkeypatch.setattr(hqp_library, "resolve_endpoint", lambda host, port: (None, None, {}))
    monkeypatch.setattr(hqp_library, "register", lambda host, port: registered.append((host, port)))
    asyncio.run(player._scan_run())
    return registered


def test_the_scan_mints_no_row_at_the_default_address(default_hqp, cur, monkeypatch):
    """Found on this machine, where the old default pointed: nobody chose it."""
    assert _scan_finding(monkeypatch, "127.0.0.1") == []
    assert _rows(cur) == 0


def test_the_scan_registers_the_chosen_hqplayer_on_first_contact(default_hqp, cur, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    monkeypatch.setattr(settings, "hqplayer_port", 4321)
    assert _scan_finding(monkeypatch, "127.0.0.1") == [("127.0.0.1", 4321)]


# -- hqp_choice_v1: the choice of an install older than the Output picker, saved once ----------------

def _saved(cur):
    cur.execute("SELECT key, value FROM user_settings WHERE key IN ('output.type', 'hqplayer.host', "
                "'hqplayer.port') ORDER BY key")
    return dict(cur.fetchall())


def _migrate(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    try:
        return db_migrate._save_hqp_choice(conn)
    finally:
        conn.close()


def _set(cur, **rows):
    for key, value in rows.items():
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)",
                    (key.replace("_", ".", 1), json.dumps(value)))


def test_an_install_the_environment_enabled_gets_its_choice_saved_and_still_attaches(
        default_hqp, cur, scratch_dsn, monkeypatch):
    fake = default_hqp
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")     # the environment's, at a start
    monkeypatch.setattr(settings, "hqplayer_enabled", True)
    assert _migrate(scratch_dsn) == {"chosen": True, "written": {
        "output.type": "hqplayer", "hqplayer.host": "127.0.0.1", "hqplayer.port": fake.port}}
    assert _saved(cur) == {"output.type": "hqplayer", "hqplayer.host": "127.0.0.1", "hqplayer.port": fake.port}
    settings_router.load_hqplayer_from_db()
    assert hqp_library.driven() == ("127.0.0.1", fake.port)
    assert player._hqp_configured()
    # ...and the start attaches it, as it did when "configured" was the choice
    attached = []
    monkeypatch.setattr(PlaybackManager, "_restore_persisted_queue", lambda self: None)
    monkeypatch.setattr(PlaybackManager, "activate", lambda self, kind, **kw: attached.append(kind))
    PlaybackManager().init_from_settings()
    assert attached == ["hqplayer"]


def test_the_start_saves_the_old_choice_before_it_drops_the_environments_address():
    """hqp_choice_v1 reads the environment's HQPLAYER_HOST; the overlay drops
    it. Swapped, an install the environment configured would be saved at the
    old default instead of its own address."""
    source = (BACKEND / "main.py").read_text()
    lifespan = source[source.index("async def lifespan("):]
    assert 0 < lifespan.index("db_migrate.apply_pending()") < lifespan.index("load_hqplayer_from_db()")


def test_an_install_with_a_saved_host_and_no_output_gets_the_output_saved(default_hqp, cur, scratch_dsn):
    _set(cur, hqplayer_host="192.0.2.10", hqplayer_port=4321)
    assert _migrate(scratch_dsn)["written"] == {"output.type": "hqplayer"}
    assert _saved(cur) == {"output.type": "hqplayer", "hqplayer.host": "192.0.2.10", "hqplayer.port": 4321}


def test_a_picked_hqplayer_whose_address_was_the_environments_gets_the_address_saved(
        default_hqp, cur, scratch_dsn, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_host", "host.docker.internal")
    monkeypatch.setattr(settings, "hqplayer_port", 4321)
    _set(cur, output_type="hqplayer")
    assert _migrate(scratch_dsn)["written"] == {"hqplayer.host": "host.docker.internal", "hqplayer.port": 4321}
    # ...and with no address in the environment, the address it ran on: the old default
    cur.execute("DELETE FROM user_settings WHERE key LIKE 'hqplayer.%'")
    monkeypatch.setattr(settings, "hqplayer_host", None)
    assert _migrate(scratch_dsn)["written"] == {"hqplayer.host": "127.0.0.1", "hqplayer.port": 4321}


@pytest.mark.parametrize("rows", [{}, {"output_type": "browser"},
                                  {"output_type": "dlna", "hqplayer_host": "192.0.2.10", "hqplayer_port": 4321}])
def test_a_node_that_chose_another_output_or_none_is_untouched(default_hqp, cur, scratch_dsn, monkeypatch,
                                                               rows):
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")     # the environment names one all the same
    _set(cur, **rows)
    before = _saved(cur)
    assert _migrate(scratch_dsn) == {"chosen": False, "written": {}}
    assert _saved(cur) == before
    settings_router.load_hqplayer_from_db()
    assert default_hqp._conns == []
