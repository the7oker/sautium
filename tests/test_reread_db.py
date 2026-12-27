"""The re-read of old tracks (KEY-TEMPO-2; backend/reread.py), on a real
PostgreSQL built from the migrations (conftest.scratch_dsn), skipped without a
cluster: what its queue holds, that it starts by the owner's word alone and
goes on after a restart, that a second run repeats nothing, when it rests, and
what a file that cannot be read leaves; which received records it reads anew
from the files here, and what becomes of them (REREAD-ALL-1). The decode, the
print and librosa are fakes, as in the passes' tests, but in the last one,
which runs the node's own tools over a CUE image."""

import sys
import threading
import time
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
import provenance  # noqa: E402
import reread as reread_module  # noqa: E402
from desktop.p2p import load_meter  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from tests.test_analysis_passes_db import (  # noqa: E402,F401
    FP, NEAR, OTHER, _embedding, _file, _instruments, _profile, _queued, _source, _track, cur, models, prints)

_REAL_DECODE_AS_READ = audio_analysis.decode_as_read
NEW = record_sig.FEATURES_ANALYSIS_VERSION
OLD = NEW - 1


@pytest.fixture
def node(cur, prints, monkeypatch):  # noqa: F811
    """A node that analyses, its decodes and librosa stood in for: `read` the
    files decoded, `on_read` called at each, `fails` how a file's decode ends,
    `prints` what fpcalc says of a file, FP where nothing is said, and
    `printed` the files it was asked about, with their slice."""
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
    def print_of(path, *cue):
        ns.printed.append((path.rsplit("/", 1)[-1], *cue))
        return prints.get(path, FP)
    ns.printed, ns.prints = [], prints
    monkeypatch.setattr(provenance, "chromaprint_file", print_of)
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
    src = _source(cur, track, source.pop("fingerprint", FP), **{"media_file": file, **source})
    _embedding(cur, track, src)
    _instruments(cur, track, src)
    cur.execute("INSERT INTO audio_features (track_id, bpm, key, analysis_source_id, analysis_version, "
                "author_pubkey, signature) VALUES (%s, 99, 'C', %s, %s, %s, %s)",
                (track, src, version, "a" * 64, "b" * 128))
    return track


def _received(cur, path, lossless=True, here=True, **source) -> str:  # noqa: F811
    """A track whose whole analysis came from another node, by an older method,
    of a copy its author calls `lossless`, and whose file `path` is here."""
    track = _old(cur, path, **{"media_file": None, "imported": True, **source})
    cur.execute("UPDATE analysis_sources SET is_lossless = %s WHERE track_id = %s", (lossless, track))
    if not here:
        cur.execute("DELETE FROM media_files WHERE track_id = %s", (track,))
    elif path.endswith(".mp3"):
        cur.execute("UPDATE media_files SET is_lossless = false, bit_depth = NULL WHERE track_id = %s", (track,))
    return track


def _sources(cur, track) -> dict:  # noqa: F811
    """Each record's source: whether it is another node's, and the file it names."""
    cur.execute("""SELECT k.kind, s.imported, f.file_path
                     FROM (SELECT 'embeddings' AS kind, analysis_source_id FROM embeddings WHERE track_id = %(t)s
                           UNION ALL SELECT 'features', analysis_source_id FROM audio_features WHERE track_id = %(t)s
                           UNION ALL SELECT 'instruments', analysis_source_id FROM track_instruments
                                      WHERE track_id = %(t)s) k
                     JOIN analysis_sources s ON s.id = k.analysis_source_id
                     LEFT JOIN media_files f ON f.id = s.media_file_id""", {"t": track})
    return {kind: rest for kind, *rest in cur.fetchall()}


def _everything(cur) -> list:  # noqa: F811
    """Every analysis row as it was last written."""
    out = []
    for table in ("analysis_sources", "embeddings", "embedding_segments", "audio_features", "track_instruments"):
        cur.execute(f"SELECT '{table}', id, xmin::text FROM {table} ORDER BY id")
        out += cur.fetchall()
    return out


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


def test_the_queue_is_the_older_records_the_files_here_can_give_anew(cur, node):  # noqa: F811
    mine = _old(cur, "mine.flac")
    left = [_old(cur, "new.flac", version=NEW), _received(cur, "new-peer.flac", version=NEW),
            _received(cur, "longer.flac", duration=250),         # another performance: the passes' work
            _old(cur, "stream.flac", media_file=None, provider="lossless-test")]
    refused, away = _old(cur, "refused.flac"), _old(cur, "away.flac")
    cur.execute("UPDATE media_files SET unread = 'short', unread_rev = 1 WHERE track_id = %s", (refused,))
    cur.execute("UPDATE album_variants SET absent_since = now() WHERE id = "
                "(SELECT album_variant_id FROM media_files WHERE track_id = %s)", (away,))
    before = [_state(cur, t) for t in left + [refused, away]]
    import main
    figures = main.library_figures()
    assert figures["tracks_read_older"] == 1
    assert figures["tracks_with_features"] == figures["analysable_tracks"] - 2      # the last two's files wait
    one = node.make()
    one.begin()
    one.join()
    assert node.read == ["mine.flac"] and node.printed == [] and _state(cur, mine) == IS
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
    node.fails = {"bad.flac": ValueError("no samples"), "short.flac": audio_analysis.EndsEarly("short")}
    one = node.make()
    one.begin()
    one.join()
    assert (_state(cur, bad), _state(cur, short), _state(cur, good)) == (WAS, WAS, IS)
    # the bad one's fault was not shown to be the file's: it waits, and his word stands for it
    assert (one.state()["waiting"], one.state()["total"], one.state()["done"]) == (1, 2, 1) and _wanted(cur) is True
    cur.execute("SELECT unread FROM media_files WHERE track_id = %s", (short,))
    assert cur.fetchone() == ("short",)                         # as the other passes mark it: until it is read again


def test_files_not_there_keep_his_word_until_the_library_says_they_are_back(cur, node, monkeypatch):  # noqa: F811
    gone, here = _old(cur, "gone.flac"), _old(cur, "here.flac")
    one = node.make()
    one.start()
    one.begin()
    one.join()
    assert (_state(cur, gone), _state(cur, here)) == (WAS, IS)
    assert _wanted(cur) is True and one.state()["waiting"] == 1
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
    assert node.read == [] and _wanted(cur) is True and one.state()["waiting"] == 2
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
    from fastapi import HTTPException
    track = _old(cur, "a.flac")
    one = node.make()
    monkeypatch.setattr(reread_module, "reread", one)
    library_counts.moved()
    said = settings_router.get_library_state()["reread"]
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


def test_an_analysis_says_whether_the_quiet_hours_hold_it(cur, node, monkeypatch):  # noqa: F811
    """The page puts the way to the hours under a run's line by this word,
    and it is the line's own: alone, beside another half's, or gone."""
    import main
    quiet = load_meter.QUIET_WAIT.format(end="08:00")
    said = []
    for line in (quiet, f"{quiet} | Lyrics: 3 / 40", load_meter.LISTENING_WAIT, "Sonic pass: 3 / 40", None):
        monkeypatch.setitem(main._enrich_state, "progress", line)
        said.append(settings_router.get_library_state()["enrich"]["quiet"])
    assert said == [True, True, False, False, False]


# -- the records received from another node (REREAD-ALL-1) ------------------------

THEIRS = [True, None]


def test_a_received_record_of_the_file_here_is_read_anew_and_is_this_nodes_own(cur, node):  # noqa: F811
    """The file is registered as what it is and the record is made from it,
    whole and unsigned: this node's to sign. The received embedding and
    instruments stay as they came, and no pass is owed anything for it."""
    track = _received(cur, "here.flac")
    node.prints["/music/here.flac"] = NEAR                      # this machine's decoder moved the print
    import main
    assert main.library_figures()["tracks_read_older"] == 1
    one = node.make()
    one.begin()
    one.join()
    assert _state(cur, track) == IS and one.state()["done"] == 1 and _wanted(cur) is False
    assert _sources(cur, track) == {"embeddings": THEIRS, "instruments": THEIRS,
                                    "features": [False, "/music/here.flac"]}
    cur.execute("SELECT chromaprint, duration_seconds, sample_rate, bit_depth, is_lossless, material_of IS NOT NULL "
                "FROM analysis_sources WHERE track_id = %s AND NOT imported", (track,))
    assert cur.fetchall() == [(NEAR, 240, 44100, 16, True, True)]
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}
    library_counts.moved()
    figures = main.library_figures()
    assert (figures["tracks_read_older"], figures["tracks_to_analyse_again"]) == (0, 0)

    was = _everything(cur)                                      # a second run reads and writes nothing
    node.read.clear()
    one.begin()
    one.join()
    assert node.read == [] and node.printed == [("here.flac", None, None)] and _everything(cur) == was


@pytest.mark.parametrize("path,lossless,read", [
    ("a.flac", True, True), ("a.flac", False, True), ("a.flac", None, True),
    ("a.mp3", False, True), ("a.mp3", None, False), ("a.mp3", True, False)])
def test_a_received_record_of_a_better_copy_never_loses_to_a_poorer_file(
        cur, node, path, lossless, read):  # noqa: F811
    track = _received(cur, path, lossless)
    import main
    was = _everything(cur)
    assert main.library_figures()["tracks_read_older"] == int(read)
    one = node.make()
    one.begin()
    one.join()
    assert _state(cur, track) == (IS if read else WAS)
    assert read or (_everything(cur) == was and node.printed == [])


def test_of_a_tracks_two_files_its_analysis_source_is_read(cur, node):  # noqa: F811
    track = _received(cur, "best.flac")
    _file(cur, track, "/music/other.mp3", bit_depth=None, lossless=False, source=False)
    gone = _received(cur, "phantom.flac", here=False)           # no file here at all
    one = node.make()
    one.begin()
    one.join()
    assert node.read == ["best.flac"] and _sources(cur, track)["features"] == [False, "/music/best.flac"]
    assert _state(cur, gone) == WAS


def test_each_slice_of_a_cue_image_is_its_own_material(cur, node):  # noqa: F811
    slices = {}
    for start in (0, 240):
        track = _received(cur, f"image-{start}.flac")
        cur.execute("UPDATE media_files SET file_path = '/music/image.flac', cue_start_seconds = %s, "
                    "cue_end_seconds = %s WHERE track_id = %s", (start, start + 240, track))
        slices[start] = track
    one = node.make()
    one.begin()
    one.join()
    assert sorted(node.printed) == [("image.flac", 0.0, 240.0), ("image.flac", 240.0, 480.0)]
    assert all(_state(cur, t) == IS for t in slices.values())
    cur.execute("SELECT count(DISTINCT media_file_id), count(*) FROM analysis_sources WHERE NOT imported")
    assert cur.fetchone() == (2, 2)


def test_a_file_registered_before_is_not_printed_again(cur, node):  # noqa: F811
    """Its embedding was made here, its features came: the file's row is
    there, and the record joins it."""
    track = _received(cur, "half.flac")
    cur.execute("SELECT id FROM analysis_sources WHERE track_id = %s", (track,))
    root = cur.fetchone()[0]
    cur.execute("SELECT id FROM media_files WHERE track_id = %s", (track,))
    mine = _source(cur, track, FP, media_file=cur.fetchone()[0], material_of=root)
    cur.execute("UPDATE embeddings SET analysis_source_id = %s WHERE track_id = %s", (mine, track))
    one = node.make()
    one.begin()
    one.join()
    assert node.printed == [] and _state(cur, track) == IS
    cur.execute("SELECT analysis_source_id FROM audio_features WHERE track_id = %s", (track,))
    assert cur.fetchone() == (mine,)


def test_a_received_record_that_is_another_recording_is_replaced_and_the_passes_say_so(
        cur, node, request):  # noqa: F811
    """The lengths agreed, the prints do not: the file's own record stands,
    and its registration tells the passes that the received embedding and
    instruments are of another recording — their work, as wherever a pass
    registers such a file. The Library is told, its figures and the trail to
    its button say so, and one analysis makes both."""
    track = _received(cur, "other.flac")
    node.prints["/music/other.flac"] = OTHER
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}
    one = node.make()
    one.begin()
    one.join()
    assert _state(cur, track) == IS and _sources(cur, track)["embeddings"] == THEIRS
    assert _queued(track) == {"embeddings": True, "features": False, "instruments": True}
    import main
    assert node.told and settings_router._analysis_pending()
    assert main.library_figures()["tracks_with_embeddings"] == 0
    models = request.getfixturevalue("models")                  # its librosa is not the re-read's
    models.sonic()
    models.instruments()
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}
    assert main.library_figures()["tracks_with_embeddings"] == 1 and not settings_router._analysis_pending()


@pytest.mark.parametrize("newer", ["an analysis run's", "a peer's"])
def test_a_track_made_anew_by_another_since_the_queue_was_read_is_not_read(cur, node, newer):  # noqa: F811
    """With "Re-analyze synced audio" on the sonic pass wants the same tracks,
    and a peer's record of this method may land in the hours a run takes:
    whichever comes first makes the record, the other leaves it."""
    settings_router._write("enrichment.reanalyze_imported", True)
    tracks = [_received(cur, f"{n}.flac") for n in range(3)]
    assert all(_queued(t, reanalyze=True)["features"] for t in tracks)
    one = node.make()

    def on_read(name):
        for t in tracks:
            if newer == "a peer's":
                cur.execute("UPDATE audio_features SET bpm = 88, analysis_version = %s WHERE track_id = %s", (NEW, t))
                continue
            cur.execute("SELECT id FROM media_files WHERE track_id = %s", (t,))
            cur.execute("UPDATE audio_features SET bpm = 88, analysis_version = %s, analysis_source_id = %s "
                        "WHERE track_id = %s", (NEW, _source(cur, t, FP, media_file=cur.fetchone()[0]), t))
    node.on_read = on_read
    one.begin()
    one.join()
    assert len(node.read) == 1 and [_state(cur, t)[0] for t in tracks] == [88.0] * 3
    assert (one.state()["done"], one.state()["total"]) == (0, 0) and _wanted(cur) is False


def test_the_sonic_pass_after_it_makes_the_embedding_alone(cur, node, models, monkeypatch):  # noqa: F811
    """"Re-analyze synced audio" on: what the re-read made stands, and the
    sonic pass owes the track its embedding."""
    monkeypatch.setattr(provenance, "reanalyze_imported", lambda: True)
    track = _received(cur, "here.flac")
    one = node.make()
    one.begin()
    one.join()
    cur.execute("SELECT xmin::text, analysis_version FROM audio_features WHERE track_id = %s", (track,))
    made = cur.fetchone()
    assert made[1] == NEW
    assert _queued(track, reanalyze=True) == {"embeddings": True, "features": False, "instruments": True}
    models.calls.clear()
    stats = models.sonic([uuid.UUID(track)])
    assert (stats["embeddings"], stats["features"]) == (1, 0) and ("librosa", None) not in models.calls
    cur.execute("SELECT xmin::text, analysis_version FROM audio_features WHERE track_id = %s", (track,))
    assert cur.fetchone() == made
    assert _sources(cur, track) == {"embeddings": [False, "/music/here.flac"], "instruments": THEIRS,
                                    "features": [False, "/music/here.flac"]}


def test_a_received_record_and_its_files_source_are_saved_as_one(cur, node, monkeypatch):  # noqa: F811
    """A run cut between the two — the database gone, the process killed —
    leaves neither, and the next one makes both."""
    from sqlalchemy.exc import OperationalError
    track, saved = _received(cur, "here.flac"), audio_analysis.save_features
    was = _everything(cur)

    def cut(*args):
        raise OperationalError("UPDATE", {}, Exception("server closed the connection unexpectedly"))
    monkeypatch.setattr(audio_analysis, "save_features", cut)
    one = node.make()
    one.begin()
    one.join()
    assert _everything(cur) == was and _wanted(cur) is True
    monkeypatch.setattr(audio_analysis, "save_features", saved)
    after = node.make()                                         # the node's next start
    after.start()
    after.join()
    assert _state(cur, track) == IS and _wanted(cur) is False


@pytest.fixture
def beside(cur, scratch_dsn):  # noqa: F811
    """Another session of the node's, its transaction open until it commits —
    or for 10 s, so that a test that goes wrong fails and never hangs.
    `waited_for()` returns once another session waits for it."""
    import psycopg2
    conn = psycopg2.connect(scratch_dsn, options="-c idle_in_transaction_session_timeout=10s")

    def waited_for():
        until = time.monotonic() + 8
        while time.monotonic() < until:
            cur.execute("SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                        (conn.info.backend_pid,))
            if cur.fetchone():
                return
            time.sleep(0.02)
        pytest.fail("nothing waited for the other session")
    yield types.SimpleNamespace(conn=conn, waited_for=waited_for)
    conn.close()


def test_a_scan_that_reads_the_file_again_at_the_save_comes_first(cur, node, beside):  # noqa: F811
    """The scan's word on the file is not committed when the decode ends: a
    source registered then would name the new file by the old one's print, and
    the scan's unlink, which had passed, would never see it. The same run
    reads the file as it is now."""
    track = _received(cur, "here.flac")

    def rescan(name):
        if len(node.read) == 1:
            beside.conn.cursor().execute(
                "UPDATE media_files SET file_size_bytes = 5, stat_mtime_ns = 7 WHERE track_id = %s", (track,))
    node.on_read = rescan
    was = _everything(cur)
    one = node.make()
    one.begin()
    beside.waited_for()
    assert _everything(cur) == was
    beside.conn.commit()
    one.join()
    assert len(node.read) == len(node.printed) == 2
    assert _state(cur, track) == IS and _wanted(cur) is False and one.state()["waiting"] == 0


def test_a_peers_record_landing_at_the_save_is_left_whole(cur, node, beside):  # noqa: F811
    """Never a record with one node's key beside another's tempo, nor a source
    row nothing was made from."""
    track = _received(cur, "here.flac")
    node.on_read = lambda name: beside.conn.cursor().execute(
        "UPDATE audio_features SET bpm = 88, key = 'E', analysis_version = %s, signature = %s "
        "WHERE track_id = %s", (NEW, "c" * 128, track))
    one = node.make()
    one.begin()
    beside.waited_for()
    beside.conn.commit()
    one.join()
    assert _state(cur, track) == (88.0, "E", NEW, True) and _sources(cur, track)["features"] == THEIRS
    cur.execute("SELECT count(*) FROM analysis_sources WHERE NOT imported")
    assert cur.fetchone() == (0,)
    assert len(node.read) == 1 and _wanted(cur) is False


def test_the_sonic_pass_on_the_same_track_makes_its_record_and_the_save_leaves_it(cur, node, beside):  # noqa: F811
    """It registers the file, then saves the record, in one transaction: the
    save takes the two in the same order, or they would be a deadlock."""
    track = _received(cur, "here.flac")
    sonic = beside.conn.cursor()

    def registers(name):
        file = f"(SELECT id FROM media_files WHERE track_id = '{track}')"
        sonic.execute("INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, media_file_id, "
                      f"sample_rate, bit_depth, is_lossless) VALUES (%s, %s, 240, {file}, 44100, 16, true) "
                      "RETURNING id", (track, FP))
    node.on_read = registers
    one = node.make()
    one.begin()
    beside.waited_for()
    sonic.execute("UPDATE audio_features SET bpm = 66, key = 'F', analysis_version = %s, "
                  "analysis_source_id = %s WHERE track_id = %s", (NEW, sonic.fetchone()[0], track))
    beside.conn.commit()
    one.join()
    assert _state(cur, track)[:3] == (66.0, "F", NEW) and one.state()["waiting"] == 0
    assert _sources(cur, track)["features"] == [False, "/music/here.flac"] and _wanted(cur) is False


def test_the_canon_at_work_on_a_track_goes_on_and_the_save_waits(cur, node, beside):  # noqa: F811
    """A merge or a rename locks the track first (canon.identity.lock_listens)
    and rewrites its sources, its file and its records after: the save holds
    none of them meanwhile, or one of the two would be a deadlock's victim."""
    track, renamed = _received(cur, "here.flac"), str(uuid.uuid4())
    canon = beside.conn.cursor()

    def rewrites(name):
        if len(node.read) == 1:
            canon.execute("SELECT 1 FROM tracks WHERE id = %s FOR NO KEY UPDATE", (track,))
            canon.execute("UPDATE analysis_sources SET track_id = track_id WHERE track_id = %s", (track,))
    node.on_read = rewrites
    one = node.make()
    one.begin()
    beside.waited_for()
    canon.execute("UPDATE audio_features SET signature = NULL WHERE track_id = %s", (track,))
    canon.execute("UPDATE media_files SET sample_rate = sample_rate WHERE track_id = %s", (track,))
    canon.execute("UPDATE tracks SET id = %s WHERE id = %s", (renamed, track))
    beside.conn.commit()
    one.join()
    assert _state(cur, renamed) == IS and _wanted(cur) is False


def test_a_track_renamed_since_the_queue_was_read_is_read_in_the_same_run(cur, node):  # noqa: F811
    tracks = sorted(_received(cur, f"{n}.flac") for n in range(2))
    renamed = str(uuid.uuid4())
    node.on_read = lambda name: len(node.read) == 1 and cur.execute(
        "UPDATE tracks SET id = %s WHERE id = %s", (renamed, tracks[1]))
    one = node.make()
    one.begin()
    one.join()
    assert (_state(cur, tracks[0]), _state(cur, renamed)) == (IS, IS)
    assert len(node.read) == 2 and _wanted(cur) is False


def test_a_track_whose_file_to_analyse_is_another_one_now_is_read_from_it(cur, node):  # noqa: F811
    track = _received(cur, "here.flac")
    other = _file(cur, track, "/music/other.flac", source=False)

    def elected(name):
        if name == "here.flac":
            cur.execute("UPDATE media_files SET is_analysis_source = false WHERE id <> %s", (other,))
            cur.execute("UPDATE media_files SET is_analysis_source = true WHERE id = %s", (other,))
    node.on_read = elected
    one = node.make()
    one.begin()
    one.join()
    assert node.read == ["here.flac", "other.flac"] and _wanted(cur) is False
    assert _state(cur, track) == IS and _sources(cur, track)["features"] == [False, "/music/other.flac"]


def test_a_file_a_scan_read_again_under_the_decode_is_no_refusal(cur, node):  # noqa: F811
    """Its tags written by the owner in the middle of the run: nothing marks
    the file, and the same run reads it as it is now."""
    track = _received(cur, "here.flac")

    def tagged(name):
        if len(node.read) == 1:
            cur.execute("UPDATE media_files SET stat_mtime_ns = 7")
            raise audio_analysis.ChangedUnderDecode("changed since its last read")
    node.on_read = tagged
    one = node.make()
    one.begin()
    one.join()
    cur.execute("SELECT unread FROM media_files")
    assert cur.fetchone() == (None,) and len(node.read) == 2
    assert _state(cur, track) == IS and _wanted(cur) is False


def test_the_print_and_the_sound_are_of_one_version_of_the_file(cur, node, tmp_path, monkeypatch):  # noqa: F811
    """The file changes while it is printed: neither is kept."""
    from config import settings
    from file_stat import stat_of
    file = tmp_path / "here.flac"
    file.write_bytes(b"as it was read")
    monkeypatch.setattr(audio_analysis, "decode_as_read", _REAL_DECODE_AS_READ)
    monkeypatch.setattr(type(settings), "translate_to_local_path", lambda self, path: str(file))
    track, st = _received(cur, "here.flac"), stat_of(str(file))
    cur.execute("UPDATE media_files SET file_size_bytes = %s, stat_mtime_ns = %s, stat_ctime_ns = %s", tuple(st))

    def printed(path, *cue):
        file.write_bytes(b"another recording's bytes")
        return FP
    monkeypatch.setattr(provenance, "chromaprint_file", printed)
    one = node.make()
    one.begin()
    one.join()
    assert _state(cur, track) == WAS and _sources(cur, track)["features"] == THEIRS
    cur.execute("SELECT count(*) FROM analysis_sources WHERE NOT imported")
    assert cur.fetchone() == (0,)


def test_a_stop_leaves_the_received_records_it_did_not_reach_as_they_came(cur, node):  # noqa: F811
    tracks = [_received(cur, f"{n}.flac") for n in range(3)]
    one = node.make()
    node.on_read = lambda name: one.cancel()
    one.begin()
    one.join()
    done = [t for t in tracks if _state(cur, t) == IS]
    assert len(done) == 1
    assert all(_sources(cur, t)["features"] == THEIRS and _state(cur, t) == WAS for t in tracks if t not in done)
    cur.execute("SELECT count(*) FROM analysis_sources WHERE NOT imported")
    assert cur.fetchone() == (1,)


def test_a_received_record_whose_file_fails_or_gives_no_print_stays_as_it_came(cur, node):  # noqa: F811
    bad, short, mute = (_received(cur, f"{n}.flac") for n in ("bad", "short", "mute"))
    node.fails = {"bad.flac": ValueError("no samples"), "short.flac": audio_analysis.EndsEarly("short")}
    node.prints["/music/mute.flac"] = None
    one = node.make()
    one.begin()
    one.join()
    assert [_state(cur, t) for t in (bad, short, mute)] == [WAS] * 3 and one.state()["waiting"] == 2
    assert "mute.flac" not in node.read                         # nothing decoded that could not be saved
    cur.execute("SELECT count(*) FILTER (WHERE imported), count(*) FROM analysis_sources")
    assert cur.fetchone() == (3, 3)


@pytest.mark.parametrize("asked_again", ["a print", "none"])
def test_a_received_files_print_is_asked_for_again(cur, node, monkeypatch, asked_again):  # noqa: F811
    """The first gave none: the second is used, or its word is the file's."""
    track = _received(cur, "mute.flac")
    node.prints["/music/mute.flac"] = None

    def again(row, path):
        if asked_again == "none":
            raise audio_analysis.NoAddress("asked twice")
        return FP
    monkeypatch.setattr(audio_analysis, "print_again", again)
    one = node.make()
    one.begin()
    one.join()
    cur.execute("SELECT unread::text FROM media_files WHERE track_id = %s", (track,))
    assert cur.fetchone() == (None if asked_again == "a print" else "no_address",)
    assert _state(cur, track) == (IS if asked_again == "a print" else WAS)
    assert one.state()["waiting"] == 0


def test_with_no_fingerprinter_the_received_ones_wait_and_keep_his_word(cur, node, monkeypatch):  # noqa: F811
    """No print, no address: nothing read of them could be saved, so none is
    decoded; this node's own have their address already."""
    mine, theirs = _old(cur, "mine.flac"), _received(cur, "theirs.flac")
    works = provenance.fingerprinter
    monkeypatch.setattr(provenance, "fingerprinter", lambda: provenance.Fingerprinter("missing", None))
    one = node.make()
    one.begin()
    one.join()
    assert node.read == ["mine.flac"] and (_state(cur, mine), _state(cur, theirs)) == (IS, WAS)
    assert _wanted(cur) is True and one.state()["waiting"] == 1
    monkeypatch.setattr(provenance, "fingerprinter", works)
    one.resume()
    one.join()
    assert _state(cur, theirs) == IS and _wanted(cur) is False


def test_the_nodes_own_tools_read_a_received_cue_slice(cur, tmp_path, monkeypatch):  # noqa: F811
    """Nothing stood in for but the author: an image of two tones a fourth
    apart, printed, decoded and heard by this machine's fpcalc, ffmpeg and
    librosa. Each slice's record is its own sound's."""
    import shutil
    import wave
    if not (shutil.which("ffmpeg") and provenance.fingerprinter().ok):
        pytest.skip("no ffmpeg, or no fpcalc that prints as the release's")
    from config import settings
    image, half, rate = tmp_path / "image.wav", 30, 44100
    t = np.arange(half * rate) / rate
    triad = lambda root: sum(np.sin(2 * np.pi * root * r * t) for r in (1, 1.2599, 1.4983)) * 0.2   # noqa: E731
    with wave.open(str(image), "wb") as out:
        out.setnchannels(1), out.setsampwidth(2), out.setframerate(rate)
        out.writeframes((np.concatenate([triad(261.63), triad(349.23)]) * 32767).astype("<i2").tobytes())
    monkeypatch.setattr(type(settings), "translate_to_local_path", lambda self, path: str(image))
    monkeypatch.setattr(notary, "wake", lambda reason, **kw: None)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(device, "_lane", device._Lane())
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(cores=2))
    monkeypatch.setattr(hardware_profile, "reshare", lambda: None)
    tracks = {}
    for start, key in ((0, "C"), (half, "F")):
        fp = provenance.chromaprint_file(str(image), start, start + half)
        tracks[key] = _received(cur, f"{key}.flac", fingerprint=fp, duration=half)
        cur.execute("UPDATE media_files SET cue_start_seconds = %s, cue_end_seconds = %s, duration_seconds = %s "
                    "WHERE track_id = %s", (start, start + half, half, tracks[key]))
    one = reread_module.Reread()
    one.begin()
    one.join()
    assert one.state()["done"] == 2, one.state()
    for key, track in tracks.items():
        assert _state(cur, track)[1:] == (key, NEW, False)
        assert _sources(cur, track)["features"][0] is False
        assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}   # one material
