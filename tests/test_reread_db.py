"""The re-read of old tracks (KEY-TEMPO-2; backend/reread.py), on a real
PostgreSQL built from the migrations (conftest.scratch_dsn), skipped without a
cluster: what its queue holds, that it starts by the owner's word alone and
goes on after a restart, that a second run repeats nothing, when it rests, and
what a file that cannot be read leaves. The decode and librosa are fakes, as in
the passes' tests."""

import sys
import threading
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
np = pytest.importorskip("numpy")

import analysis_pace  # noqa: E402
import audio_analysis  # noqa: E402
import device  # noqa: E402
import hardware_profile  # noqa: E402
import library_counts  # noqa: E402
import notary  # noqa: E402
import record_sig  # noqa: E402
import reread as reread_module  # noqa: E402
from desktop.p2p import load_meter  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from tests.test_analysis_passes_db import (  # noqa: E402,F401
    FP, _embedding, _file, _instruments, _profile, _source, _track, cur)

NEW = record_sig.FEATURES_ANALYSIS_VERSION
OLD = NEW - 1


@pytest.fixture
def node(cur, monkeypatch):  # noqa: F811
    """A node that analyses, its decodes and librosa stood in for: `read` the
    files decoded, `on_read` called at each, `fails` how a file's decode ends."""
    monkeypatch.chdir(REPO / "backend")                         # main mounts ./static at its import
    ns = types.SimpleNamespace(read=[], fails={}, on_read=lambda name: None, wakes=[], told=[])
    switch = load_meter.Listening()
    monkeypatch.setattr(load_meter, "listening", switch)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(cores=1))     # one track at a time
    monkeypatch.setattr(hardware_profile, "into_the_share", lambda *a: False)
    monkeypatch.setattr(hardware_profile, "reshare", lambda: None)
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)
    monkeypatch.setattr(device, "_lane", device._Lane())
    monkeypatch.setattr(notary, "wake", lambda reason, **kw: ns.wakes.append(reason))
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: ns.told.append(1))

    def decoded(path, *args):
        name = path.rsplit("/", 1)[-1]
        ns.read.append(name)
        ns.on_read(name)
        if name in ns.fails:
            raise ns.fails[name]
        return np.zeros(48000 * 20, dtype=np.float32)
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", decoded)
    monkeypatch.setattr(audio_analysis, "decode_as_read",
                        lambda row, path, decode: None if path.endswith("gone.flac") else decode())
    monkeypatch.setattr(audio_analysis.AudioAnalyzer, "features_from_array",
                        lambda self, audio, sr=48000: {"bpm": 77.0, "key": "D", "mode": "minor", "energy": 0.5})
    ns.passes = []

    def make():
        one = reread_module.Reread()
        ns.passes.append(one)
        return one
    ns.make, ns.switch = make, switch
    yield ns
    for one in ns.passes:
        one._closing = True
        one._interrupt()
        one.join()
        library_counts.unsubscribe(one.resume)


def _old(cur, path, version=OLD, **source) -> str:  # noqa: F811
    """A track whose features this node made from its file `path` by an older
    method, sealed as far as the guard reads (a signature stands)."""
    track = _track(cur, path)
    file = _file(cur, track, "/music/" + path)
    src = _source(cur, track, FP, **{"media_file": file, **source})
    _embedding(cur, track, src)
    _instruments(cur, track, src)
    cur.execute("INSERT INTO audio_features (track_id, bpm, key, analysis_source_id, analysis_version, "
                "author_pubkey, signature) VALUES (%s, 99, 'C', %s, %s, %s, %s)",
                (track, src, version, "a" * 64, "b" * 128))
    return track


def _state(cur, track) -> tuple:  # noqa: F811
    cur.execute("SELECT bpm, key, analysis_version, signature IS NOT NULL FROM audio_features WHERE track_id = %s",
                (track,))
    return cur.fetchone()


def _wanted(cur):  # noqa: F811
    cur.execute("SELECT value FROM user_settings WHERE key = %s", (reread_module.SETTING,))
    row = cur.fetchone()
    return row and row[0]


WAS, IS = (99.0, "C", OLD, True), (77.0, "D", NEW, False)       # made anew, its seal shed for the notary's


def test_only_the_owners_word_starts_it_and_its_end_clears_the_word(cur, node):  # noqa: F811
    tracks = [_old(cur, f"{n}.flac") for n in range(3)]
    one = node.make()
    one.start()                                                 # a node's start, a release's first too
    assert one._thread is None and [_state(cur, t) for t in tracks] == [WAS] * 3
    one.begin()
    one.join()
    assert [_state(cur, t) for t in tracks] == [IS] * 3 and node.wakes
    assert _wanted(cur) is False and one.state()["done"] == 3 and not one.state()["running"]
    # the other records are not its work
    cur.execute("SELECT count(*) FROM track_instruments WHERE instruments ? 'organ'")
    assert cur.fetchone() == (3,)
    node.read.clear()
    one.begin()                                                 # a second run repeats nothing
    one.join()
    assert node.read == [] and [_state(cur, t) for t in tracks] == [IS] * 3


def test_the_queue_is_this_nodes_own_records_of_its_own_files(cur, node):  # noqa: F811
    mine = _old(cur, "mine.flac")
    left = [_old(cur, "new.flac", version=NEW), _old(cur, "peer.flac", media_file=None, imported=True),
            _old(cur, "stream.flac", media_file=None, provider="lossless-test")]
    refused, away = _old(cur, "refused.flac"), _old(cur, "away.flac")
    cur.execute("UPDATE media_files SET decode_refused = true WHERE track_id = %s", (refused,))
    cur.execute("UPDATE album_variants SET absent_since = now() WHERE id = "
                "(SELECT album_variant_id FROM media_files WHERE track_id = %s)", (away,))
    before = [_state(cur, t) for t in left + [refused, away]]
    import main
    figures = main.library_figures()
    assert figures["tracks_read_older"] == 1
    assert figures["tracks_with_features"] == figures["analysable_tracks"] - 1      # the stream's: the file waits
    one = node.make()
    one.begin()
    one.join()
    assert node.read == ["mine.flac"] and _state(cur, mine) == IS
    assert [_state(cur, t) for t in left + [refused, away]] == before
    assert main.library_figures()["tracks_read_older"] == 0


def test_a_stop_ends_it_at_its_track_and_the_next_start_takes_the_rest(cur, node):  # noqa: F811
    tracks = [_old(cur, f"{n}.flac") for n in range(4)]
    one = node.make()
    node.on_read = lambda name: len(node.read) == 2 and one.cancel()
    one.begin()
    one.join()
    done = sum(_state(cur, t) == IS for t in tracks)
    assert done == len(node.read) == 2 and _wanted(cur) is False
    one.resume()                                                # his Stop stands: no event starts it
    assert one._thread is None
    node.on_read = lambda name: None
    one.begin()
    one.join()
    assert [_state(cur, t) for t in tracks] == [IS] * 4 and len(node.read) == len(set(node.read)) == 4


def test_the_nodes_stop_keeps_his_word_and_the_next_start_goes_on(cur, node):  # noqa: F811
    tracks = [_old(cur, f"{n}.flac") for n in range(3)]
    one = node.make()
    one.start()
    node.on_read = lambda name: one.stop()
    one.begin()
    one.join()
    assert len(node.read) == 1 and _wanted(cur) is True
    node.on_read = lambda name: None
    after = node.make()
    after.start()
    after.join()
    assert [_state(cur, t) for t in tracks] == [IS] * 3 and len(node.read) == 3 and _wanted(cur) is False


@pytest.mark.parametrize("reason", ["music", "hours", "tail", "another pass"])
def test_it_rests_with_nothing_under_way_and_goes_on(cur, node, reason):  # noqa: F811
    tracks = [_old(cur, f"{n}.flac") for n in range(3)]
    switch, waits, ended = node.switch, threading.Event(), []
    if reason == "tail":
        switch.set_tail(3600)

    def begins(name):
        if len(node.read) > 1:
            return
        if reason == "hours":
            switch.set_quiet("08:00")
        elif reason == "another pass":
            lane = device._lane
            lane.holder, lane.thread = "an analysis run", -1
        else:
            switch.set(True)
            if reason == "tail":
                switch.set(False)
    node.on_read = begins
    one = node.make()
    says = one._says
    one._says = lambda line: (says(line), line and (ended.append(line), waits.set()))
    one._off_idle = device.on_idle(one._woken.set)
    one.begin()
    assert waits.wait(20)
    state = one.state()
    assert state["running"] and state["line"] == ended[0] and state["done"] == 1
    assert sum(_state(cur, t) == IS for t in tracks) == 1       # what was under way is saved before the wait
    if reason == "hours":
        switch.set_quiet(None)
    elif reason == "tail":
        switch.set_tail(0)
    elif reason == "music":
        switch.set(False)
    else:
        device._leave(device._lane)
    one.join()
    assert [_state(cur, t) for t in tracks] == [IS] * 3 and one.state()["line"] is None


def test_a_file_that_fails_keeps_its_record_and_the_rest_is_read(cur, node):  # noqa: F811
    bad, short, good = _old(cur, "bad.flac"), _old(cur, "short.flac"), _old(cur, "good.flac")
    node.fails = {"bad.flac": ValueError("no samples"), "short.flac": audio_analysis.ShortDecode("short")}
    one = node.make()
    one.begin()
    one.join()
    assert (_state(cur, bad), _state(cur, short), _state(cur, good)) == (WAS, WAS, IS)
    assert one.state()["failed"] == 1 and _wanted(cur) is False
    cur.execute("SELECT decode_refused FROM media_files WHERE track_id = %s", (short,))
    assert cur.fetchone() == (True,)                            # as the other passes mark it: until it is read again


def test_files_not_there_keep_his_word_until_the_library_says_they_are_back(cur, node, monkeypatch):  # noqa: F811
    gone, here = _old(cur, "gone.flac"), _old(cur, "here.flac")
    one = node.make()
    one.start()
    one.begin()
    one.join()
    assert (_state(cur, gone), _state(cur, here)) == (WAS, IS)
    assert _wanted(cur) is True and one.state()["failed"] == 1
    cur.execute("UPDATE media_files SET file_path = '/music/back.flac' WHERE track_id = %s", (gone,))
    library_counts._heard([types.SimpleNamespace(channel="sautium_scan_done", payload="")])
    one.join()
    assert _state(cur, gone) == IS and _wanted(cur) is False


def test_a_record_saved_under_another_file_meanwhile_is_left(cur, node):  # noqa: F811
    """The track's file changed hands while the pass read the old one: the
    better copy's record stands."""
    track = _old(cur, "cd.flac")

    def better(name):
        src = _source(cur, track, FP, bit_depth=24)
        cur.execute("UPDATE analysis_sources SET copy_rank = DEFAULT WHERE id = %s", (src,))
        cur.execute("UPDATE audio_features SET analysis_source_id = (SELECT id FROM analysis_sources WHERE track_id "
                    "= %s ORDER BY copy_rank DESC LIMIT 1), bpm = 88 WHERE track_id = %s", (track, track))
        cur.execute("UPDATE media_files SET file_size_bytes = 5 WHERE track_id = %s", (track,))
    node.on_read = better
    one = node.make()
    one.begin()
    one.join()
    assert _state(cur, track)[0] == 88.0


def test_a_start_while_a_stopped_run_finishes_keeps_his_word_through_the_rest(cur, node):  # noqa: F811
    """Stop, then Start before the track under way is saved: the word he gave
    last stands while the rest is read, so a restart then would go on; it is
    cleared once, at the end."""
    tracks = [_old(cur, f"{i}.flac") for i in range(4)]
    one, words = node.make(), []

    def on_read(name):
        words.append(_wanted(cur))
        if len(node.read) == 1:
            one.cancel()
            one.begin()
    node.on_read = on_read
    one.begin()
    one.join()
    assert words == [True] * 4 and len(node.read) == 4
    assert all(_state(cur, t) == IS for t in tracks) and not _wanted(cur)


def test_a_stop_after_that_start_is_the_last_word(cur, node):  # noqa: F811
    tracks = [_old(cur, f"{i}.flac") for i in range(4)]
    one = node.make()

    def on_read(name):
        one.cancel()
        one.begin()
        one.cancel()
    node.on_read = on_read
    one.begin()
    one.join()
    assert len(node.read) == 1 and _wanted(cur) is False
    assert sorted(_state(cur, t) == IS for t in tracks) == [False] * 3 + [True]


def test_tracks_this_machine_has_no_memory_for_now_keep_his_word_and_are_said(
        cur, node, monkeypatch):  # noqa: F811
    """No model is reserved for: 1 GB holds a track. Next to nothing holds
    none; nothing is decoded, the screen counts them, his word stands, and the
    next word of the library reads them."""
    tracks = [_old(cur, f"{i}.flac") for i in range(2)]
    one = node.make()
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 0.1)
    one.begin()
    one.join()
    assert node.read == [] and _wanted(cur) is True and one.state()["failed"] == 2
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 1.0)
    one.resume()
    one.join()
    assert all(_state(cur, t) == IS for t in tracks) and not _wanted(cur)


@pytest.mark.parametrize("back", ["during", "after"])
def test_the_database_gone_ends_the_run_and_its_return_goes_on(cur, node, monkeypatch, back):  # noqa: F811
    """A save that finds no database is no failure of its track: the run ends
    with his word standing, reading no file on for nothing, and the listener's
    reconnect takes it up — heard while the run still ran too."""
    from sqlalchemy.exc import OperationalError
    tracks = [_old(cur, f"{i}.flac") for i in range(3)]
    one, saved = node.make(), audio_analysis.save_features

    def gone(*args):
        monkeypatch.setattr(audio_analysis, "save_features", saved)
        if back == "during":
            one.resume()
        raise OperationalError("UPDATE", {}, Exception("server closed the connection unexpectedly"))
    monkeypatch.setattr(audio_analysis, "save_features", gone)
    one.begin()
    one.join()
    if back == "after":
        assert len(node.read) == 1 and _wanted(cur) is True
        one.resume()
        one.join()
    assert len(node.read) == 4
    assert all(_state(cur, t) == IS for t in tracks) and not _wanted(cur)


def test_the_nodes_stop_ends_its_ear_for_the_library(node, monkeypatch):
    monkeypatch.setattr(library_counts, "_subscribers", [])
    one = node.make()
    one.start()
    assert len(library_counts._subscribers) == 1
    one.stop()
    assert library_counts._subscribers == []


def test_what_the_analyser_hears_is_saved_as_it_is(cur):  # noqa: F811
    """The analyser's own values, no stand-in: a numpy scalar among them would
    reach PostgreSQL as `np.float64(…)` and no track would ever be saved."""
    import database
    track = _track(cur, "click")
    source = _source(cur, track, FP, media_file=_file(cur, track, "/music/click.flac"))
    t = np.arange(48000 * 30) / 48000
    beat = (((t * 125 / 60) % 1 < 0.02) * np.sin(2 * np.pi * 440 * t) * 0.5
            + np.sin(2 * np.pi * 220 * t) * 0.01).astype(np.float32)
    heard = audio_analysis.AudioAnalyzer(device="cpu").features_from_array(beat)
    assert {type(v) for v in heard.values()} <= {float, str}
    with database.SessionLocal() as db:
        assert audio_analysis.save_features(db, track, heard, source)
        db.commit()
    cur.execute("SELECT bpm, key::text, analysis_version, energy FROM audio_features WHERE track_id = %s", (track,))
    bpm, key, version, energy = cur.fetchone()
    assert (bpm, key, version, energy) == (heard["bpm"], heard["key"], NEW, heard["energy"])
    assert min(abs(bpm / (125 * o) - 1) for o in (0.5, 1, 2)) < 0.001


def test_the_switch_on_the_library_screen(cur, node, monkeypatch):  # noqa: F811
    import asyncio
    from fastapi import HTTPException
    track = _old(cur, "a.flac")
    one = node.make()
    monkeypatch.setattr(reread_module, "reread", one)
    library_counts.moved()
    said = asyncio.run(settings_router.get_library_state())["reread"]
    assert said["on"] is False and said["running"] is False
    settings_router.set_reread(settings_router.RereadReq(on=True))
    one.join()
    assert _state(cur, track) == IS
    settings_router.set_reread(settings_router.RereadReq(on=False))
    assert _wanted(cur) is False
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(ml=False))
    with pytest.raises(HTTPException):
        settings_router.set_reread(settings_router.RereadReq(on=True))
    assert _wanted(cur) is False
