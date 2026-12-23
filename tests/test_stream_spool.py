"""The stream's spool (MODELS-RUN-1, B-183, 2026-12-01): a stream the
enricher takes waits on disk for its analysis — while HQPlayer plays on this
machine, and across a restart — never in the process past the proxy's own
budget. One pair a track (the bytes as fetched, a record written last), a
bound of its own beside the transcode cache, a replacement only at a higher
material rank; the files the node's own and no way
in of playback's; the pair gone at its job's end, kept when the node stops
first. The analysis itself is a fake here (`analysed`); the real one from the
spool, on PostgreSQL, is test_analysis_passes_db's."""

import json
import os
import sys
import time
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
for p in (REPO, BACKEND):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("numpy")

import provenance  # noqa: E402
from streaming import enrichment  # noqa: E402

WAIT = 10


def _until(cond, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


@pytest.fixture
def spool(tmp_path, monkeypatch):
    """An enricher on a spool of the test's own, the music playing here so
    nothing is analysed until the test stops it; `analysed` says what each
    job read off the spool."""
    from desktop.p2p import load_meter
    monkeypatch.setattr(provenance, "fingerprinter",
                        lambda: provenance.Fingerprinter("ok", "/usr/bin/fpcalc"))
    ns = types.SimpleNamespace(dir=tmp_path, analysed=[], items=[], made=[])

    def make():
        enricher = enrichment.PreviewEnricher(tmp_path)

        def enrich(track_id, data, audio_path, lengths, lossless, provider_id, source_ref, matcher_rev):
            ns.analysed.append((track_id, data, lengths, lossless, provider_id))
            ns.items.append((source_ref, matcher_rev))
            return True
        enricher._enrich = enrich
        ns.made.append(enricher)
        return enricher

    def written(enricher):
        enricher._writer.submit(lambda: None).result(WAIT)

    ns.make, ns.written = make, written
    ns.files = lambda: sorted(p.name for p in tmp_path.iterdir())
    load_meter.listening.set(True)
    yield ns
    for enricher in ns.made:        # stopped first: no job wakes into the next test
        enricher.stop()
    load_meter.listening.set(False)


def _track():
    return str(uuid.uuid4())


def test_a_stream_is_spooled_as_its_bytes_and_a_record_of_what_they_do_not_say(spool):
    enricher = spool.make()
    track = _track()
    enricher.submit(track, b"the stream", (181.0, 182.0), False, "youtube", mime="audio/flac",
                    source_ref="a-video", matcher_rev=1)
    spool.written(enricher)
    assert spool.files() == [f"{track}.audio", f"{track}.json"]
    assert (spool.dir / f"{track}.audio").read_bytes() == b"the stream"
    record = json.loads((spool.dir / f"{track}.json").read_bytes())
    assert {k: v for k, v in record.items() if k != "spooled_at"} == {
        "track_id": track, "provider_id": "youtube", "lossless": False,
        "lengths": [181.0, 182.0], "mime": "audio/flac",
        "source_ref": "a-video", "matcher_rev": 1}
    assert spool.analysed == []                     # HQPlayer plays: it waits


def test_a_pair_the_release_before_spooled_is_analysed_with_no_item_named(spool):
    from desktop.p2p import load_meter
    old, new = _track(), _track()
    enricher = spool.make()
    enricher.submit(old, b"old", (181.0,), False, "youtube", source_ref="a-video", matcher_rev=1)
    enricher.submit(new, b"new", (181.0,), False, "youtube", source_ref="a-video", matcher_rev=1)
    spool.written(enricher)
    record = json.loads((spool.dir / f"{old}.json").read_bytes())
    del record["source_ref"], record["matcher_rev"]
    (spool.dir / f"{old}.json").write_text(json.dumps(record))
    load_meter.listening.set(False)
    assert _until(lambda: len(spool.items) == 2)
    assert dict(zip((t for t, *_ in spool.analysed), spool.items)) == {old: (None, None), new: ("a-video", 1)}


def test_a_job_ends_without_its_analysis_when_the_switch_closes_during_the_music(spool, monkeypatch):
    """The switch closed while the music plays (the services stopping, the
    worker not yet): a hold no longer waits and the music is still on, so a
    job that took its turn then would ask for it again at once, forever. It
    ends instead, its stream kept on the spool for the next start
    (RELEASE-READ-1, MODELS-RUN-1's review)."""
    import device
    from desktop.p2p import load_meter
    monkeypatch.setattr(device, "_lane", device._Lane())     # an open lane, whatever ran before
    enricher = spool.make()
    track = _track()
    load_meter.listening.close()
    try:
        enricher.submit(track, b"the stream", (181.0,), False, "youtube")
        spool.written(enricher)
        assert _until(lambda: enricher._jobs == {})
        assert spool.analysed == []
        assert spool.files() == [f"{track}.audio", f"{track}.json"]
    finally:
        load_meter.listening.open()


def test_a_stream_past_the_bound_is_not_spooled_and_said(spool, monkeypatch, caplog):
    """T8: the spool's bound is the backlog's: a stream past it is left, as a
    dropped job always was — it gets another chance at its next full stream."""
    caplog.set_level("INFO", logger="streaming.enrichment")
    monkeypatch.setattr(enrichment, "SPOOL_BYTES", 25)
    enricher = spool.make()
    first, second = _track(), _track()
    enricher.submit(first, b"x" * 20, (181.0,), False, "youtube")
    enricher.submit(second, b"y" * 20, (181.0,), False, "youtube")
    spool.written(enricher)
    assert spool.files() == [f"{first}.audio", f"{first}.json"]
    assert f"stream spool full (0 MiB): {second} not analysed" in caplog.text
    from desktop.p2p import load_meter
    load_meter.listening.set(False)                 # the first analysed: room again
    assert _until(lambda: enricher._jobs == {} and enricher._spool_bytes == 0)
    assert spool.files() == []
    load_meter.listening.set(True)
    enricher.submit(second, b"y" * 20, (181.0,), False, "youtube")
    spool.written(enricher)
    assert spool.files() == [f"{second}.audio", f"{second}.json"]


def test_a_replay_replaces_the_spooled_stream_only_at_a_higher_rank(spool):
    """T8: one pair a track; a lossless stream of it replaces a lossy one
    still waiting, a lossy one replaces nothing — the bytes and the record
    always one stream's."""
    enricher = spool.make()
    track = _track()
    enricher.submit(track, b"lossy", (181.0,), False, "youtube")
    enricher.submit(track, b"lossy again", (181.0,), False, "youtube")
    spool.written(enricher)
    assert (spool.dir / f"{track}.audio").read_bytes() == b"lossy"
    enricher.submit(track, b"lossless", (181.0,), True, "lossless-test")
    enricher.submit(track, b"lossy after it", (181.0,), False, "youtube")
    spool.written(enricher)
    assert spool.files() == [f"{track}.audio", f"{track}.json"]
    assert (spool.dir / f"{track}.audio").read_bytes() == b"lossless"
    assert json.loads((spool.dir / f"{track}.json").read_bytes())["lossless"] is True
    assert enricher._spool_bytes == len(b"lossless") and list(enricher._jobs) == [track]
    from desktop.p2p import load_meter
    load_meter.listening.set(False)
    assert _until(lambda: spool.analysed)
    assert spool.analysed == [(track, b"lossless", (181.0,), True, "lossless-test")]
    assert _until(lambda: spool.files() == [] and enricher._spool_bytes == 0)


def test_a_stream_of_a_track_whose_analysis_runs_is_not_spooled(spool, monkeypatch):
    enricher = spool.make()
    track = _track()
    enricher._running = track
    enricher.submit(track, b"lossless", (181.0,), True, "lossless-test")
    spool.written(enricher)
    assert spool.files() == []


def test_a_restart_queues_the_spool_oldest_first_and_removes_what_is_half_written(spool):
    """T10: a record with its bytes is a stream to analyse; bytes without a
    record, a record without bytes, a part, a record that does not read go.
    What is not the enricher's is left alone."""
    older, newer, no_record, no_bytes, unreadable = (_track() for _ in range(5))
    for track, at in ((newer, 2000.0), (older, 1000.0), (no_bytes, 500.0)):
        (spool.dir / f"{track}.json").write_text(json.dumps({
            "track_id": track, "provider_id": "youtube", "lossless": False,
            "lengths": [181.0], "mime": "audio/flac", "spooled_at": at}))
    for track in (newer, older, no_record, unreadable):
        (spool.dir / f"{track}.audio").write_bytes(track.encode())
    (spool.dir / f"{unreadable}.json").write_text("{not json")
    (spool.dir / f"{_track()}.audio.part").write_bytes(b"cut short")
    (spool.dir / "someone else's.txt").write_text("not the spool's")
    enricher = spool.make()
    spool.written(enricher)
    assert spool.files() == sorted([f"{older}.audio", f"{older}.json", f"{newer}.audio",
                                    f"{newer}.json", "someone else's.txt"])
    assert list(enricher._jobs) == [older, newer]
    from desktop.p2p import load_meter
    load_meter.listening.set(False)
    assert _until(lambda: len(spool.analysed) == 2)
    assert [a[0] for a in spool.analysed] == [older, newer]
    assert _until(lambda: spool.files() == ["someone else's.txt"])


def test_a_node_that_stops_while_its_worker_waits_for_the_music_keeps_the_spool(spool):
    """T14: the stop ends the worker at its wait; the pair stays for the next
    start, which analyses it."""
    enricher = spool.make()
    track = _track()
    enricher.submit(track, b"the stream", (181.0,), False, "youtube")
    spool.written(enricher)
    worker = enricher._jobs[track]
    assert not _until(worker.done, timeout=0.3)     # held on the music
    enricher.stop()
    assert _until(worker.done)
    assert spool.analysed == [] and spool.files() == [f"{track}.audio", f"{track}.json"]
    assert enricher._hold is None
    again = spool.make()
    from desktop.p2p import load_meter
    load_meter.listening.set(False)
    assert _until(lambda: spool.analysed)
    assert spool.analysed[0][:2] == (track, b"the stream")
    assert _until(lambda: spool.files() == [] and again._jobs == {})


def test_the_node_stopping_before_the_analysis_began_keeps_the_pair(spool, monkeypatch):
    """The accelerator closed under a job (device.close_heavy_passes): its
    analysis did not begin, and the spool keeps it."""
    import device
    monkeypatch.setattr(device, "_lane", device._Lane())
    device.close_heavy_passes()
    enricher = spool.make()
    track = _track()
    enricher.submit(track, b"the stream", (181.0,), False, "youtube")
    spool.written(enricher)
    from desktop.p2p import load_meter
    load_meter.listening.set(False)
    assert _until(lambda: enricher._jobs == {})
    assert spool.files() == [f"{track}.audio", f"{track}.json"] and spool.analysed == []


@pytest.mark.skipif(os.name != "posix", reason="file modes")
def test_the_spools_files_are_the_nodes_own(spool):
    enricher = spool.make()
    track = _track()
    enricher.submit(track, b"the stream", (181.0,), False, "youtube")
    spool.written(enricher)
    for name in spool.files():
        assert (spool.dir / name).stat().st_mode & 0o777 == 0o600, name


def test_a_spooled_stream_is_never_a_way_in_of_playback():
    """Q8 (the design session's answer, 2026-12-01): the spool is analysis's
    input and nothing else. No module but the enricher names it — no route,
    token, proxy path or `substitute` way in opens it (the play paths read
    the proxy's buffer or the transcode cache) — and it lies beside the
    transcode cache, outside every folder the node serves."""
    from streaming import transcode
    named = []
    data = BACKEND / "data"         # what the node writes, not the tree
    for path in list(BACKEND.rglob("*.py")) + list((REPO / "desktop").rglob("*.py")):
        if "tests" in path.parts or data in path.parents:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if "stream_spool" in text or "SPOOL_DIR" in text:
            named.append(path.relative_to(REPO).as_posix())
    assert named == ["backend/streaming/enrichment.py"]
    spool = enrichment.SPOOL_DIR.resolve()
    for served in (transcode._CACHE_DIR.resolve(), (BACKEND / "static").resolve()):
        assert served not in spool.parents and spool != served
    assert spool.parent == transcode._CACHE_DIR.resolve().parent       # beside it


def test_a_landed_stream_is_handed_over_with_its_item_and_its_matcher(monkeypatch):
    """The proxy's hook is where a stream's origin is said or lost: the item
    off the bytes, the revision off the manifest of the provider that served."""
    from streaming import service
    from streaming.base import FetchedAudio, ProviderManifest, TrackQuery
    seen = []
    monkeypatch.setattr(service, "_lyrics_enricher", None)
    monkeypatch.setattr(service, "_enricher", types.SimpleNamespace(
        submit=lambda *a, **kw: seen.append((a, kw))))
    query = TrackQuery(artist="A", title="T", album="LP", duration=181.0, track_id="t")
    manifest = ProviderManifest(id="searches", name="S", kind="direct_url", lossless=False, matcher_rev=7)
    service._on_track_ready(types.SimpleNamespace(
        query=query, provider=types.SimpleNamespace(manifest=manifest),
        audio=FetchedAudio(data=b"x", mime="audio/flac", lossless=False, source_id="an-item")))
    [(args, named)] = seen
    assert args == ("t", b"x", (181.0,), False, "searches")
    assert named == {"mime": "audio/flac", "source_ref": "an-item", "matcher_rev": 7}
