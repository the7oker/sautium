"""HQP-HERE-1: the node yields to HQPlayer on its own machine whoever plays
through it. While the node's output is not the HQPlayer it drives here, the
link keeps one read-only subscribed connection (hqp_link._Watch) and
HQPlayer's pushed PLAYING is the switch's second source
(load_meter.listening, `hqplayer_here`). No real HQPlayer: FakeHqp, and
another controller on a connection of its own."""

import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT / "backend", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from config import settings  # noqa: E402
from desktop.p2p import load_meter  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from test_hqp_backend import FakeHqp, _fresh_links  # noqa: E402

import hqp_here  # noqa: E402

pytestmark = pytest.mark.hqp_watch

FIRST, MOST, SILENCE, ASKED = 0.3, 1.2, 0.8, 0.4


def _until(cond, timeout=5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class Other:
    """Another controller — Roon, HQPlayer Client, another node — on a
    connection of its own: one command at a time, its answer read."""

    def __init__(self, fake):
        self.sock = socket.create_connection(("127.0.0.1", fake.port), timeout=5)
        self.buf = b""

    def send(self, xml: str) -> str:
        self.sock.sendall(xml.encode())
        while b"\n" not in self.buf:
            self.buf += self.sock.recv(65536)
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode()

    def close(self):
        self.sock.close()


@pytest.fixture
def here(monkeypatch):
    """A node that drives the HQPlayer on this machine (the fake at
    127.0.0.1) and plays elsewhere: its manager's output is the browser."""
    fake = FakeHqp()
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    monkeypatch.setattr(settings, "hqplayer_port", fake.port)
    monkeypatch.setattr(hl, "WATCH_PAUSE_FIRST_S", FIRST)
    monkeypatch.setattr(hl, "WATCH_PAUSE_MOST_S", MOST)
    monkeypatch.setattr(hl, "PUSH_SILENCE_S", SILENCE)
    monkeypatch.setattr(hl, "QUESTION_WAIT_S", ASKED)
    import hqp_library
    monkeypatch.setattr(hqp_library, "endpoint_by_address", lambda host, port: None)
    from playback import manager as manager_mod
    node = types.SimpleNamespace(active=types.SimpleNamespace(id="browser"), held=None)
    monkeypatch.setattr(manager_mod, "manager", node)
    from routers import settings as settings_router
    told = []
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda kind: told.append(kind))
    monkeypatch.setattr(hqp_here, "_watching", None)
    _fresh_links()
    fake.node, fake.told = node, told
    yield fake
    with hqp_here._watch_lock:
        watch = hqp_here._watching
    _fresh_links()
    if watch is not None:
        assert watch.ended.wait(5), "the watch outlived its link"
    fake.close()


def _playing(fake, other=None):
    assert _until(lambda: fake.subscribers() == 1), "the watch never subscribed"
    other = other or Other(fake)
    other.send('<PlaylistAdd uri="http://roon/stream.raw" queued="0" clear="1"/>')
    other.send('<Play/>')
    return other


def _watch():
    with hqp_here._watch_lock:
        return hqp_here._watching


def test_another_controllers_play_through_hqplayer_here_holds_the_node(here):
    hqp_here.follow()
    assert _until(lambda: here.subscribers() == 1)
    assert not load_meter.listening.active
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    assert hqp_here.plays() and _until(lambda: "hqplayer_here" in here.told)
    held = []
    t = threading.Thread(target=lambda: held.append(load_meter.listening.hold()))
    t.start()
    time.sleep(0.1)
    assert t.is_alive()                         # a pass at its seam waits the listen out
    other.send('<Stop/>')
    assert _until(lambda: not load_meter.listening.active)
    t.join(2)
    assert held == [True] and not hqp_here.plays()
    other.close()


def test_a_pause_is_not_a_play_and_its_play_again_is(here):
    hqp_here.follow()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    other.send('<Pause/>')
    assert _until(lambda: not load_meter.listening.active)
    other.send('<Play/>')
    assert _until(lambda: load_meter.listening.active)
    other.close()


def test_the_watch_sends_nothing_but_its_subscribe(here):
    hqp_here.follow()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    for _ in range(3):
        here.push()
    other.send('<Stop/>')
    assert _until(lambda: not load_meter.listening.active)
    watch_port = [port for port, cmd, attrs in here.received
                  if cmd == "Status" and attrs.get("subscribe") == "1"]
    assert len(watch_port) == 1
    assert [cmd for port, cmd, _ in here.received if port == watch_port[0]] == ["Status"]
    other.close()


@pytest.mark.parametrize("host", ["", "192.0.2.10"])
def test_no_pick_or_an_hqplayer_on_another_machine_is_never_watched(here, monkeypatch, host):
    monkeypatch.setattr(settings, "hqplayer_host", host)
    hqp_here.follow()
    other = Other(here)
    other.send('<PlaylistAdd uri="http://roon/stream.raw" queued="0" clear="1"/>')
    other.send('<Play/>')
    time.sleep(0.3)
    assert here.subscribers() == 0 and _watch() is None and not load_meter.listening.active
    other.close()


def test_with_hqplayer_here_the_output_its_own_status_says_it_and_the_watch_goes(here):
    hqp_here.follow()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    here.node.active = types.SimpleNamespace(id="hqplayer")
    hqp_here.follow()                           # the output moved to HQPlayer here
    assert _watch() is None and not load_meter.listening.active
    assert _until(lambda: here.subscribers() == 0)
    here.node.active = types.SimpleNamespace(id="dlna")
    hqp_here.follow()                           # and away again
    assert _until(lambda: load_meter.listening.active)
    other.close()


def test_the_switch_is_the_or_of_the_node_and_hqplayer_here(here):
    edges = []
    load_meter.listening.subscribe(edges.append)
    hqp_here.follow()
    load_meter.listening.set(True, "node")
    other = _playing(here)
    assert _until(lambda: load_meter.listening._sources.get("hqplayer_here"))
    load_meter.listening.set(False, "node")
    assert load_meter.listening.active          # HQPlayer here still plays for another
    other.send('<Stop/>')
    assert _until(lambda: not load_meter.listening.active)
    assert edges == [True, False]
    other.close()


def test_an_hqplayer_that_takes_the_connection_and_answers_nothing_is_dialled_at_a_pace(here):
    """B-231: the master reconnected to a wedged HQPlayer every ~19 s for
    four hours. The watch's subscribe unanswered is a loss, and the next
    dial waits a pause that grows — never one at once."""
    here.silence(30)
    hqp_here.follow()
    time.sleep(4.0)
    dials = [t for t, conn, what, cmd in here.wire if what == "in" and cmd == "Status"]
    gaps = [b - a for a, b in zip(dials, dials[1:])]
    # 0.4 s unanswered, then pauses 0.3, 0.6, 1.2, 1.2…: at most 5 dials in 4 s
    assert 2 <= len(dials) <= 5, dials
    assert all(gap >= FIRST + ASKED - 0.05 for gap in gaps), gaps
    assert not load_meter.listening.active
    here.silence(0)


def test_a_refused_dial_waits_its_pause_and_an_event_dials_at_once(here, monkeypatch):
    monkeypatch.setattr(hl, "WATCH_PAUSE_FIRST_S", 30.0)
    here.close()
    hqp_here.follow()
    time.sleep(0.2)
    here.come_back()                            # the host agent started it
    time.sleep(0.5)
    assert here.subscribers() == 0              # the pause is waited: no dial of its own
    hqp_here.answered_on_the_host()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active, timeout=2.0)
    other.close()


def test_a_push_stream_silent_while_it_said_playing_ends_the_word_and_is_dialled_again(here):
    hqp_here.follow()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    seen = []
    load_meter.listening.subscribe(seen.append)
    # HQPlayer pushes nothing more — wedged mid-play: off past the silence
    assert _until(lambda: not load_meter.listening.active, timeout=SILENCE + 1.0)
    # ... and dialled again after the pause: still playing, said again
    assert _until(lambda: load_meter.listening.active, timeout=FIRST + 1.0)
    assert seen[:2] == [False, True]
    other.close()


def test_hqplayer_restarted_or_quit_ends_its_word(here):
    hqp_here.follow()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    here.restart()                              # every connection dropped, the transport empty
    assert _until(lambda: not load_meter.listening.active)
    assert _until(lambda: here.subscribers() == 1, timeout=FIRST + 1.0)
    assert not load_meter.listening.active
    other.close()


def test_the_dacs_leaving_ends_the_word_at_once_and_its_return_dials_again(here, monkeypatch):
    monkeypatch.setattr(hqp_here, "_dac", hqp_here._Dac())
    monkeypatch.setattr(hqp_here, "_said", lambda: None)
    monkeypatch.setattr(hqp_here, "_at_return", lambda: None)
    monkeypatch.setattr(hl, "WATCH_PAUSE_FIRST_S", 30.0)
    hqp_here.follow()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    hqp_here._present("Standa", False)
    assert _until(lambda: not load_meter.listening.active, timeout=0.5)
    assert _until(lambda: here.subscribers() == 0)
    hqp_here._present("Standa", True)           # back: a dial now, not after the pause
    assert _until(lambda: load_meter.listening.active, timeout=2.0)
    other.close()


def test_the_nodes_stop_and_another_pick_end_the_watch(here):
    hqp_here.follow()
    watch = _watch()
    assert _until(lambda: here.subscribers() == 1)
    hl.close_all("the node is stopping")
    assert watch.ended.wait(2)
    assert not load_meter.listening.active
    hqp_here.follow()
    assert _watch() is None                     # a stopping node watches nothing


def test_an_hqplayer_the_node_does_not_play_to_keeps_no_request_connection(here):
    """Q10: nothing attached, the link keeps no request connection — the
    pick included, and whether the node ever played to it (a node started on
    another output): the watch is the node's only connection there."""
    link = hl.link_for("127.0.0.1", here.port)
    with link.asking() as c:                    # the screen's look dials and lets go
        assert c.get_info() is not None
    assert link.client.socket is None
    backend = types.SimpleNamespace(_on_outcome=lambda outcome: None)
    link.attach(backend)
    with link.asking() as c:
        assert c.get_info() is not None
    assert link.client.socket is not None       # kept while it is driven
    link.release(None)                          # believed off the network: no Stop owed
    link.detach(backend)
    assert link.client.socket is None


def test_a_build_of_ours_is_no_silence_and_its_end_asks_again(here):
    """M3: a filter changed from the HQPlayer screen while another app plays:
    HQPlayer builds and pushes nothing — not a loss while the link knows the
    build."""
    hqp_here.follow()
    other = _playing(here)
    assert _until(lambda: load_meter.listening.active)
    link = hl.link_for("127.0.0.1", here.port)
    end = link.build.begin("SetFilter", {})
    time.sleep(SILENCE * 2.5)
    assert load_meter.listening.active          # held through the build
    end("answered")
    assert _until(lambda: not load_meter.listening.active, timeout=SILENCE + 1.0)   # no pushes after it
    other.close()


def test_the_restart_is_promised_only_where_the_node_makes_it(monkeypatch):
    monkeypatch.setattr(hqp_here.host_channel, "available", lambda: False)
    assert hqp_here.restarts_at_return() is False
    monkeypatch.setattr(hqp_here.host_channel, "available", lambda: True)
    monkeypatch.setattr(hqp_here, "host_view", lambda: {"unit": None})
    assert hqp_here.restarts_at_return() is False
    monkeypatch.setattr(hqp_here, "host_view", lambda: {"unit": {"loaded": True, "runs_hqplayer": True}})
    assert hqp_here.restarts_at_return() is True
