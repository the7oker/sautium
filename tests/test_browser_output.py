"""The browser output ("This device", playback.browser_backend) at its node's
side: the tab's <audio> plays, the node follows it by its events and tells it
by its channel. The page's side is tests/test_browser_output_js.py. No browser
and no database here."""

import sys

import pytest

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

pytest.importorskip("sqlalchemy")
import media_urls  # noqa: E402
from playback.browser_backend import BrowserBackend  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import QueueItem  # noqa: E402

LENGTH = 200.0


def _file(n: int) -> QueueItem:
    return QueueItem(track_id=f"t{n}", media_file_id=n,
                     source={"kind": "file", "path": f"/music/{n}.flac", "format": "FLAC"},
                     title=f"T{n}", artist="A", duration_seconds=LENGTH)


class _Loop:
    """The channel's event loop: a push lands at once."""

    @staticmethod
    def call_soon_threadsafe(fn, *args):
        fn(*args)


class Tab:
    """A renderer tab as the node sees one: the channel it opens and what it
    was told on it, and the events it posts, counted."""

    def __init__(self, output, name: str = "tab-1"):
        self.output, self.name = output, name
        self.told: list = []
        self.seq = 0

    def put_nowait(self, directive):
        self.told.append(directive)

    def attach(self, **holds):
        """Its channel opens, and says what the tab holds."""
        self.output.b.attach_tab(self.name, self, _Loop, **({"holds": self._state(**holds)} if holds else {}))
        return self

    def drop(self):
        self.output.b.detach_tab(self.name, self)

    def _state(self, event, slot, at, epoch, media=None, seq=None):
        self.seq += 1
        return {"event": event, "position": at, "duration": LENGTH, "queue_index": slot, "epoch": epoch,
                "seq": self.seq if seq is None else seq, "media": media}

    def post(self, event, slot, at, epoch=None, **more):
        state = self._state(event, slot, at, self.output.b._epoch if epoch is None else epoch, **more)
        return self.output.b.on_client_event(
            self.name, state["event"], state["position"], state["duration"], state["queue_index"], state["epoch"])

    def take(self) -> list:
        """What it was told since the last look, in short."""
        told, self.told = self.told, []
        return [(d["cmd"], *(d[k] for k in ("queue_index", "play", "position") if k in d)) for d in told]


class Output:
    """The browser output of a node with a queue: the real manager and
    backend. `restart()` is the node's: a new process, the queue restored."""

    def __init__(self, monkeypatch, items):
        self.monkeypatch, self.items = monkeypatch, items
        self.restart()

    def restart(self):
        self.mgr = PlaybackManager()
        self.monkeypatch.setattr(self.mgr, "_schedule_persist", lambda: None)
        self.monkeypatch.setattr(self.mgr.lane, "maintain", lambda: None)
        self.mgr.queue.replace(self.items)
        self.b = BrowserBackend(emit=self.mgr._on_backend_status, queue=self.mgr.queue)
        self.mgr._active = self.b
        self.b.start()

    def said(self) -> tuple:
        st = self.mgr.latest_status
        return st.get("state"), st.get("track_index"), st.get("position")


@pytest.fixture
def output(monkeypatch):
    import routers.settings as settings_router
    from playback import browser_backend, tracker
    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    monkeypatch.setattr(media_urls, "signed_media_url", lambda kind, ident, q=None: f"/m/{kind}/{ident}")
    monkeypatch.setattr(browser_backend, "_DISCONNECT_GRACE_S", 60.0)
    monkeypatch.setattr(tracker, "_save_play_session", lambda s: None)
    monkeypatch.setattr(tracker, "_lastfm_report", lambda *a, **k: True)
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_last_heard", None)
    made = Output(monkeypatch, [_file(n) for n in range(1, 7)])
    yield made
    made.b._cancel_grace()


def test_a_later_start_ends_the_one_parked_before_it(output):
    """A tap on a slot whose stream is still coming parks a start; a tap on
    another, which plays, is the person's newer word. The parked one stayed:
    the tab's next reconnect, an hour later or a second, started it over what
    played."""
    streamed = output.items[1]
    streamed.play = {"kind": "pending"}
    tab = Tab(output).attach()
    assert output.b.select(2) and output.said() == ("loading", 2, 0.0)
    assert output.b.select(3)
    tab.post("playing", 3, 1.0)
    streamed.play = {"kind": "proxy", "token": "tok"}
    tab.take()
    tab.drop()
    tab.attach()
    assert not [d for d in tab.told if d["cmd"] == "load" and d["play"]], tab.told
    assert output.b._index == 3
