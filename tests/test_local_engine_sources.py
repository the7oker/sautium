"""What the built-in output opens (playback/local/engine.py): a rip here or
the proxy's stream, nothing else a slot may name — as the DLNA and browser
outputs — and ffprobe takes its input as an input."""

import subprocess
import sys
import types
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from config import settings  # noqa: E402
from playback.local import engine as engine_mod  # noqa: E402
from playback.queue import CanonicalQueue, QueueItem  # noqa: E402


def _slot(source: dict) -> QueueItem:
    return QueueItem(track_id="t", media_file_id=None, source=source, title="t")


def test_the_built_in_output_opens_a_rip_or_a_stream_and_nothing_else(monkeypatch):
    from streaming import service as streaming_service

    class Proxy:
        def url_for(self, token):
            return f"http://127.0.0.1:8832/preview/{token}"
    monkeypatch.setattr(streaming_service, "get_proxy", lambda: Proxy())
    engine = engine_mod.Engine(CanonicalQueue(), lambda _s: None, None, False)
    assert engine._source_url(_slot({"kind": "file", "path": "/music/a.flac"})) \
        == settings.translate_to_local_path("/music/a.flac")
    assert engine._source_url(_slot({"kind": "proxy", "token": "tok"})).endswith("/preview/tok")
    for source in ({"kind": "uri", "uri": "file:///elsewhere/a.flac"},
                   {"kind": "uri", "uri": "http://192.0.2.4/a.flac"},
                   {"kind": "uri", "uri": "/elsewhere/a.flac"},
                   {"kind": "hqp", "path": "/box/a.flac", "format": "FLAC"},
                   {"kind": "track"}, {"kind": "unplayable", "reason": "x"}):
        assert engine._source_url(_slot(source)) is None, source


def test_ffprobe_takes_the_source_as_its_input(monkeypatch):
    seen = []

    def run(cmd, **_kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="44100,2\n180.5\n", stderr="")
    monkeypatch.setattr(engine_mod.subprocess, "run", run)
    assert engine_mod._probe("-a-name.flac") == (44100, 2, 180.5)
    assert seen[0][-2:] == ["-i", "-a-name.flac"]


def test_a_track_that_ends_before_the_next_ones_stream_has_landed_waits_for_it(monkeypatch):
    """The slot was walked past as unplayable while its stream was on its way,
    and three of them ended the album (B-557)."""
    queue = CanonicalQueue()
    slots = [_slot({"kind": "file", "path": f"/music/{n}.flac"}) for n in (1, 2, 3)]
    slots[1].play = {"kind": "pending"}
    queue.replace(slots)
    said, opened = [], []
    engine = engine_mod.Engine(queue, said.append, None, False)
    monkeypatch.setattr(engine_mod, "_probe", lambda src: (44100, 2, 100.0))
    monkeypatch.setattr(engine, "_spawn_ffmpeg", lambda src, *a, **k: opened.append(src))
    monkeypatch.setattr(engine, "_open_stream", lambda rate, channels: True)
    monkeypatch.setattr(engine, "_prefill_and_start", lambda: True)
    engine._stream_rate, engine._stream_channels = 44100, 2
    engine._ring = types.SimpleNamespace(available_read=lambda: left[0], frames_read=99, closed=False)
    engine._index, engine._current, engine._state = 1, slots[0], "playing"
    engine._boundaries = [(1, 0, 100.0, slots[0])]
    engine._ffmpeg = types.SimpleNamespace(poll=lambda: 0, kill=lambda: None)      # its decode is over
    left = [512]
    engine._advance()
    engine._advance()
    assert not said and not opened                  # what is in the ring plays out
    left[0] = 0
    engine._advance()
    assert (said[-1].state, said[-1].queue_index) == ("loading", 2) and not opened
    slots[1].play = {"kind": "file", "path": "/music/2.flac"}
    engine._handle(engine_mod.Command("slot_ready", index=2))
    assert opened == [settings.translate_to_local_path("/music/2.flac")]
    assert (said[-1].state, said[-1].queue_index) == ("playing", 2)
