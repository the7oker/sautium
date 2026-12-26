"""The two analysis passes and the owner's switch (2026-11-11), on a real
PostgreSQL built from the migrations — the module's scratch database
(conftest.scratch_dsn), skipped without a cluster.

A node analyses its files in two passes, each one decode a track: the sonic
pass (the fingerprint, the segment grid, CLAP, librosa — segments and
features) and the instrument pass (the AST+PaSST tagger), the second behind
"Recognise instruments" (enrichment.instruments: on for full and standard,
off for lite while the owner never set it). Every track's sonic pass goes
before any track's instruments: the instrument pass gives way at its batch
seams to files a scan added. Both register before they compute and skip what
the material group holds at a rank no lower; an embedding without its
segments holds nothing. Each records its pace after every batch, and the
Library screen's estimate is the instrument pass's pending audio at it, no
model loaded. A stream runs the tagger only with the switch on, alone when
the track's sonic records are held, and is "already held" per kind.

The models are fakes (CLAP one unit vector, librosa a fixed map, the tagger
fixed scores), as fpcalc and ffprobe are where a registration would decode."""

import json
import gc
import logging
import math
import sys
import time
import types
import uuid
import weakref
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
for p in (REPO, BACKEND):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
np = pytest.importorskip("numpy")
import psycopg2.pool  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import analysis_pace  # noqa: E402
import audio_analysis  # noqa: E402
import database  # noqa: E402
import db_pool  # noqa: E402
import embeddings  # noqa: E402
import hardware_profile  # noqa: E402
import notary  # noqa: E402
import provenance  # noqa: E402
from desktop.p2p import material  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from tests.p2p.fingerprints import encode, flip, noise  # noqa: E402
from uuid_utils import embedding_model_uuid  # noqa: E402

MODEL = str(embedding_model_uuid("clap"))
FP = encode(noise(950, 11))
NEAR = encode(flip(material.decode(FP), 0.01, 12))     # FP under another decoder
OTHER = encode(noise(950, 13))                         # another material
UNIT = np.full(512, 1 / np.sqrt(512), dtype=np.float32)
VECTOR = "[" + ",".join([str(float(UNIT[0]))] * 512) + "]"
_REAL_LOAD_AUDIO = embeddings.AudioEmbeddingGenerator._load_audio
_GENERATOR = embeddings.AudioEmbeddingGenerator      # the class, where `run` puts its maker


def _profile(name="full", device="cpu", ml=True, cores=4):
    return hardware_profile.HardwareProfile(
        name=name, source="env", device=device, accel_name=None, accel_memory_gb=16.0,
        ram_gb=16.0, cores=cores, models="on" if ml else "absent")


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(analysis_pace, "_said_gb", None)
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE tracks, albums, embedding_models, signing_batches, stream_providers, host_requests, "
                  "analysis_pace, user_settings CASCADE")
        c.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)",
                  (MODEL,))
        c.execute("INSERT INTO stream_providers (id, name, lossless) VALUES "
                  "('lossless-test', 'A lossless provider', true)")
        yield c
    conn.close()
    engine.dispose()
    pool.closeall()


@pytest.fixture
def prints(monkeypatch):
    """What fpcalc prints for a file (by its name) or a stream ("stream"),
    and what ffprobe reads of a stream."""
    printed = {}
    monkeypatch.setattr(provenance, "fingerprinter",
                        lambda: provenance.Fingerprinter("ok", "/usr/bin/fpcalc"))
    monkeypatch.setattr(provenance, "chromaprint_file", lambda path, *a: printed.get(
        "/music/" + path.rsplit("/", 1)[-1], printed.get("stream")))
    monkeypatch.setattr(provenance, "chromaprint_stream", lambda path: printed.get("stream"))
    monkeypatch.setattr(provenance, "_probe_audio", lambda path: (44100, 16, printed["stream_dur"]))
    return printed


class _Tagger:
    WINDOW_SECONDS = 10

    def __init__(self, scores, on_tag=None):
        self.scores, self.on_tag, self.calls, self.forwards = scores, on_tag, 0, []

    def tag_full_track(self, audio, batch_size=12):
        self.calls += 1
        self.forwards.append((len(audio) / 48000, batch_size))
        if self.on_tag:
            self.on_tag(self.calls)
        return dict(self.scores)


@pytest.fixture
def models(monkeypatch):
    """The passes' models stood in for, each call said in `calls`: every
    decode twenty seconds of silence (by pass and file name), CLAP one unit
    vector, librosa a fixed map, the tagger `models.tagger`. Loading CLAP or
    the tagger is said too; the notary's wakes are kept. CLAP's calls by
    their number: `clap_fails` answer None (a failed forward), `clap_full`
    find the device full."""
    calls = []
    silence = np.zeros(48000 * 20, dtype=np.float32)
    gen = embeddings.AudioEmbeddingGenerator
    ns = types.SimpleNamespace(calls=calls, wakes=[], tagger=_Tagger({"piano": 0.62}),
                               on_clap=None, tagger_load_seconds=0.0, clap_load_seconds=0.0,
                               unreadable=set(),
                               decode_seconds=0.0, clap_fails=set(), clap_full=set())

    def decoded(kind):
        def load(*args):
            name = next(a for a in args if isinstance(a, str)).rsplit("/", 1)[-1]
            calls.append((kind, name))
            time.sleep(ns.decode_seconds)
            if name in ns.unreadable:
                if kind == "sonic decode":
                    return None                     # _load_audio's answer to a failure
                raise ValueError(f"ffmpeg produced no samples for {name}")
            return silence
        return load

    monkeypatch.setattr(provenance, "reanalyze_imported", lambda: False)
    monkeypatch.setattr(notary, "wake", lambda reason, **kw: ns.wakes.append(reason))
    # any track fits: what this machine holds is the tests of the bound's own
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)
    # The models in memory (the modules' caches, as the passes read them):
    # a load is said once, until a test gives the model back
    ns.loaded = set()

    def clap(self):
        if "CLAP" not in ns.loaded:
            calls.append(("load", "CLAP"))
            time.sleep(ns.clap_load_seconds)
            ns.loaded.add("CLAP")
        return None, None
    monkeypatch.setattr(gen, "clap", clap)
    monkeypatch.setattr(gen, "model_loaded", lambda self: "CLAP" in ns.loaded)
    monkeypatch.setattr(gen, "_load_audio", lambda self, *a: decoded("sonic decode")(*a))
    def clap(self, audio):
        calls.append(("CLAP", None))
        if ns.on_clap:
            ns.on_clap()
        call = len([c for c in calls if c[0] == "CLAP"])
        if call in ns.clap_full:
            import device
            raise device.DeviceFull("CLAP out of memory on cpu: not enough memory")
        if call in ns.clap_fails:
            return None
        return [0], np.stack([UNIT]), UNIT
    monkeypatch.setattr(gen, "_compute_segments", clap)
    monkeypatch.setattr(audio_analysis.AudioAnalyzer, "features_from_array",
                        lambda self, audio, sr=48000: (calls.append(("librosa", None)),
                                                       {"bpm": 77.0, "energy": 0.5})[1])
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", decoded("instrument decode"))

    def load_tagger(self):
        if "AST+PaSST" not in ns.loaded:
            calls.append(("load", "AST+PaSST"))
            time.sleep(ns.tagger_load_seconds)
            ns.loaded.add("AST+PaSST")
        return ns.tagger
    monkeypatch.setattr(audio_analysis.AudioAnalyzer, "load_model", load_tagger)
    monkeypatch.setattr(audio_analysis.AudioAnalyzer, "model_loaded",
                        lambda self: "AST+PaSST" in ns.loaded)
    ns.sonic = lambda track_ids=None, **kw: gen(model_name="clap", device="cpu").sonic_pass(
        track_ids=track_ids, **kw)
    ns.instruments = lambda track_ids=None, **kw: audio_analysis.AudioAnalyzer(
        device="cpu").instrument_pass(track_ids=track_ids, **kw)
    return ns


def _until(cond, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


def _track(cur, title="t") -> str:
    tid = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, title))
    return tid


def _file(cur, track, path, bit_depth=16, lossless=True, duration=240, source=True,
          away=False) -> int:
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'LP')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path, absent_since) "
                "VALUES (%s, %s, %s) RETURNING id",
                (album, path.rsplit("/", 1)[0] + "/" + album, "2026-11-01" if away else None))
    variant = cur.fetchone()[0]
    cur.execute("""INSERT INTO media_files (track_id, album_variant_id, file_path, bit_depth,
                                            sample_rate, is_lossless, duration_seconds,
                                            is_analysis_source)
                   VALUES (%s, %s, %s, %s, 44100, %s, %s, %s) RETURNING id""",
                (track, variant, path, bit_depth, lossless, duration, source))
    return cur.fetchone()[0]


def _source(cur, track, fp, *, imported=False, duration=240, media_file=None, provider=None,
            bit_depth=16, material_of=None) -> int:
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, imported,
                                                 media_file_id, provider_id, is_lossless,
                                                 bit_depth, material_of)
                   VALUES (%s, %s, %s, %s, %s, %s, true, %s, %s) RETURNING id""",
                (track, fp, duration, imported, media_file, provider,
                 None if imported else bit_depth, material_of))
    return cur.fetchone()[0]


def _embedding(cur, track, source, segments=True) -> int:
    cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id,
                                           analysis_version)
                   VALUES (%s, %s, %s::vector, %s, 2) RETURNING id""",
                (track, MODEL, VECTOR, source))
    eid = cur.fetchone()[0]
    if segments:
        cur.execute("INSERT INTO embedding_segments (embedding_id, segment_index, vector) "
                    "VALUES (%s, 0, %s::vector)", (eid, VECTOR))
    return eid


def _features(cur, track, source):
    cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id, analysis_version) "
                "VALUES (%s, 99, %s, 2)", (track, source))


def _instruments(cur, track, source, scores='{"organ": 0.4}'):
    cur.execute("INSERT INTO track_instruments (track_id, instruments, analysis_source_id, "
                "analysis_version) VALUES (%s, %s, %s, 2)", (track, scores, source))


def _sonic(cur, track, source):
    _embedding(cur, track, source)
    _features(cur, track, source)


def _records(cur, track) -> dict:
    cur.execute("""SELECT 'embeddings', analysis_source_id FROM embeddings WHERE track_id = %(t)s
                   UNION ALL SELECT 'features', analysis_source_id FROM audio_features
                    WHERE track_id = %(t)s
                   UNION ALL SELECT 'instruments', analysis_source_id FROM track_instruments
                    WHERE track_id = %(t)s""", {"t": track})
    return dict(cur.fetchall())


def _queued(track, reanalyze=False) -> dict:
    """Which record each pass's own queue holds the track for."""
    from sqlalchemy import text
    params = {"min_seconds": provenance.MIN_MATERIAL_SECONDS, "reanalyze": reanalyze,
              "t": track}
    out = {}
    with database.get_db_context() as db:
        row = db.execute(text(f"SELECT q.embedding_pending, q.features_pending "
                              f"FROM ({embeddings.SOURCE_FILES_SQL}) q WHERE q.track_id = :t"),
                         params).first()
        out["embeddings"], out["features"] = (bool(row[0]), bool(row[1])) if row else (False, False)
        out["instruments"] = bool(db.execute(text(
            f"SELECT 1 FROM ({analysis_pace.INSTRUMENTS_PENDING_SQL}) q WHERE q.track_id = :t"),
            params).first())
    return out


# -- The two passes --------------------------------------------------------------

def test_each_pass_decodes_a_track_once_and_makes_its_own_records(cur, prints, models):
    track = _track(cur)
    _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    assert _queued(track) == {"embeddings": True, "features": True, "instruments": True}

    sonic = models.sonic([uuid.UUID(track)])
    assert (sonic["success"], sonic["embeddings"], sonic["features"]) == (1, 1, 1)
    # CLAP loaded by the batch that embeds, after its decode (RELEASE-READ-1 L2)
    assert models.calls == [("sonic decode", "a.flac"), ("librosa", None), ("load", "CLAP"),
                            ("CLAP", None)]
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": True}

    models.calls.clear()
    stats = models.instruments([uuid.UUID(track)])
    assert (stats["success"], stats["skipped"], stats["failed"]) == (1, 0, 0)
    # the pair loaded at the first track it tags, after the batch's decode, as CLAP (B-295)
    assert models.calls == [("instrument decode", "a.flac"), ("load", "AST+PaSST")]
    assert models.tagger.calls == 1
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}
    records = _records(cur, track)
    assert set(records) == {"embeddings", "features", "instruments"}
    assert len(set(records.values())) == 1        # one registration, every record under it
    cur.execute("SELECT pass::text, batches FROM analysis_pace ORDER BY analysis_pace.pass")
    assert cur.fetchall() == [("sonic", 1), ("instruments", 1)]


def test_the_notary_is_woken_after_an_instrument_save_and_not_for_a_batch_that_saved_none(
        cur, prints, models):
    """sign() leaves a record re-saved while it signed unsigned until the
    next wake, so the instrument pass wakes the notary after each batch it
    saved in."""
    track = _track(cur)
    _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    models.sonic([uuid.UUID(track)])
    assert models.wakes == ["sonic pass"]
    models.instruments([uuid.UUID(track)])
    assert models.wakes == ["sonic pass", "instrument pass"]


def test_both_passes_register_first_and_skip_what_the_group_holds(cur, prints, models):
    """Another rip of the analysed master at a rank no higher (a 24-bit copy
    of a CD's, the CD gone): registered, joined to the group, nothing
    decoded or computed, the notary not woken — and not asked again."""
    track = _track(cur)
    cd = _source(cur, track, FP, bit_depth=16)
    _sonic(cur, track, cd)
    _instruments(cur, track, cd)
    _file(cur, track, "/music/hr.flac", bit_depth=24)
    prints["/music/hr.flac"] = NEAR
    assert _queued(track) == {"embeddings": True, "features": True, "instruments": True}

    assert models.sonic([uuid.UUID(track)])["skipped"] == 1
    # the sonic pass's registration joined the file to the group, which
    # holds the instruments too: the instrument pass has nothing queued
    assert _queued(track)["instruments"] is False
    assert models.instruments([uuid.UUID(track)])["processed"] == 0
    assert models.calls == [] and models.tagger.calls == 0     # nothing to embed loads nothing
    assert models.wakes == []
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}
    assert set(_records(cur, track).values()) == {cd}


def test_the_instrument_pass_registers_first_and_skips_what_the_group_holds(cur, prints, models):
    """Run on its own over such a file (no sonic pass registered it): the
    registration finds the group holding the instruments, and the pair is
    never loaded, nothing decoded."""
    track = _track(cur)
    cd = _source(cur, track, FP, bit_depth=16)
    _instruments(cur, track, cd)
    _file(cur, track, "/music/hr.flac", bit_depth=24)
    prints["/music/hr.flac"] = NEAR
    stats = models.instruments([uuid.UUID(track)])
    assert (stats["processed"], stats["skipped"], stats["success"]) == (1, 1, 0)
    assert models.calls == [] and models.wakes == []
    assert _queued(track)["instruments"] is False


# -- The instrument pass's queue ---------------------------------------------------

@pytest.mark.parametrize("record,pending,with_reanalyze", [
    ("none", True, True),
    ("unlinked", True, True),
    ("another material", True, True),
    ("this material, a rank no higher", False, False),
    ("imported", False, True),
])
def test_the_instrument_queue_asks_what_the_file_does_not_hold(cur, prints, record, pending,
                                                               with_reanalyze):
    track = _track(cur)
    mf = _file(cur, track, "/music/a.flac")
    if record == "unlinked":
        _instruments(cur, track, None)
    elif record == "another material":
        _instruments(cur, track, _source(cur, track, OTHER))
    elif record == "this material, a rank no higher":
        _instruments(cur, track, _source(cur, track, FP, media_file=mf))
    elif record == "imported":
        _instruments(cur, track, _source(cur, track, NEAR, imported=True))
    assert _queued(track)["instruments"] is pending
    assert _queued(track, reanalyze=True)["instruments"] is with_reanalyze


@pytest.mark.parametrize("how", ["under the floor", "away", "not the analysis source"])
def test_the_instrument_queue_never_holds_a_file_no_pass_reads(cur, how):
    track = _track(cur)
    _file(cur, track, "/music/a.flac", duration=5 if how == "under the floor" else 240,
          away=how == "away", source=how != "not the analysis source")
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}


def test_an_owned_track_whose_old_instruments_were_absent_is_the_instrument_pass_s(
        cur, prints, models):
    """The cutover copied only maps: a track whose instruments were SQL NULL
    or JSON null before it has sonic records and no instruments row, and the
    instrument pass makes them."""
    track = _track(cur)
    mf = _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    _sonic(cur, track, _source(cur, track, FP, media_file=mf))
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": True}
    assert models.instruments([uuid.UUID(track)])["success"] == 1
    assert _queued(track)["instruments"] is False


# -- The legacy mean ---------------------------------------------------------------

@pytest.mark.parametrize("imported", [False, True])
def test_a_first_hand_embedding_without_segments_is_the_sonic_pass_s_again(
        cur, prints, models, imported):
    """A portrait without its segments derives no zero-shot score: first-hand,
    it is pending and held for nothing, and the sonic pass makes its segments;
    imported, the sync fills the gap."""
    track = _track(cur)
    mf = _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    sid = _source(cur, track, FP, imported=imported, media_file=None if imported else mf)
    eid = _embedding(cur, track, sid, segments=False)
    _features(cur, track, sid)
    assert _queued(track)["embeddings"] is not imported
    if imported:
        return
    with database.get_db_context() as db:
        assert not provenance.held_in_group(db, sid, "embeddings", model_id=MODEL)
        assert provenance.held_in_group(db, sid, "audio_features")
    stats = models.sonic([uuid.UUID(track)])
    assert (stats["embeddings"], stats["features"]) == (1, 0)
    cur.execute("SELECT count(*) FROM embedding_segments WHERE embedding_id = %s", (eid,))
    assert cur.fetchone() == (1,)
    assert _queued(track)["embeddings"] is False


# -- The order rule --------------------------------------------------------------

@pytest.fixture
def run(cur, prints, models, monkeypatch):
    """run_parallel_enrichment with the passes' models stood in for, one
    track a batch (so the instrument pass has a seam between any two), the
    text half and the canon out of the way."""
    import device
    import enrichment_embeddings
    import instrument_tagger
    import lyrics_embeddings
    import shutil
    import text_embeddings
    import track_enrichment
    from canon import migrations
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 1.0)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(migrations, "normalize_artists", lambda db, pass1: {})
    monkeypatch.setattr(instrument_tagger, "release_instrument_tagger", lambda dev: None)
    for module, name in ((text_embeddings, "generate_text_embeddings"),
                         (lyrics_embeddings, "generate_lyrics_embeddings"),
                         (enrichment_embeddings, "generate_all_enrichment_embeddings")):
        monkeypatch.setattr(module, name, lambda **kw: {})
    _on_cpu(monkeypatch)
    switch = {"on": True}
    monkeypatch.setattr(settings_router, "instruments_on", lambda: switch["on"])
    return types.SimpleNamespace(
        go=lambda **kw: track_enrichment.run_parallel_enrichment(skip_lyrics=True, **kw),
        switch=switch)


def _on_cpu(monkeypatch):
    """The passes' classes as the run and the pipeline construct them: CLAP
    by the name the scratch database knows, every model on the CPU."""
    real_gen, real_analyzer = embeddings.AudioEmbeddingGenerator, audio_analysis.AudioAnalyzer
    monkeypatch.setattr(embeddings, "AudioEmbeddingGenerator",
                        lambda *a, **kw: real_gen(model_name="clap", device="cpu"))
    monkeypatch.setattr(audio_analysis, "AudioAnalyzer",
                        lambda *a, **kw: real_analyzer(device="cpu"))


def _decodes(models):
    return [(kind.split()[0], name) for kind, name in models.calls if kind.endswith("decode")]


def test_the_instrument_pass_gives_way_at_a_seam_to_files_a_scan_added(cur, prints, models, run):
    tracks = {name: _track(cur, name) for name in ("a", "b")}
    for name, track in tracks.items():
        _file(cur, track, f"/music/{name}.flac")
        prints[f"/music/{name}.flac"] = encode(noise(950, ord(name)))
    prints["/music/c.flac"] = encode(noise(950, ord("c")))

    def a_scan_adds_a_file(call):
        if call == 1:
            _file(cur, _track(cur, "c"), "/music/c.flac")
    models.tagger.on_tag = a_scan_adds_a_file

    result = run.go()
    decodes = _decodes(models)
    assert set(decodes[:2]) == {("sonic", "a.flac"), ("sonic", "b.flac")}
    first = decodes[2]
    assert first[0] == "instrument"
    assert decodes[3] == ("sonic", "c.flac")           # before any other track's instruments
    rest = {"a.flac", "b.flac", "c.flac"} - {first[1]}
    assert set(decodes[4:]) == {("instrument", name) for name in rest}
    gpu = result["gpu"]
    assert (gpu["sonic"]["success"], gpu["instruments"]["success"]) == (3, 3)


def test_a_file_the_sonic_pass_could_not_analyse_never_calls_it_back(cur, prints, models, run):
    """One without a fingerprint stays pending, never decoded (no address,
    nothing to save), and the instrument pass, which cannot address it
    either, does not give way to it at every seam."""
    for name in ("a", "b", "x"):
        _file(cur, _track(cur, name), f"/music/{name}.flac")
        if name != "x":
            prints[f"/music/{name}.flac"] = encode(noise(950, ord(name)))
    result = run.go()
    assert result["gpu"]["sonic"]["failed"] == result["gpu"]["instruments"]["failed"] == 1
    assert result["gpu"]["instruments"]["success"] == 2
    assert sorted(_decodes(models)) == [("instrument", "a.flac"), ("instrument", "b.flac"),
                                        ("sonic", "a.flac"), ("sonic", "b.flac")]


def test_with_the_switch_off_the_run_makes_no_instruments_and_removes_none(
        cur, prints, models, run):
    keep = _track(cur, "kept")
    _instruments(cur, keep, None, '{"harp": 0.3}')
    track = _track(cur, "a")
    _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    run.switch["on"] = False
    result = run.go()
    assert "instruments" not in result["gpu"] and models.tagger.calls == 0
    assert ("load", "AST+PaSST") not in models.calls
    assert set(_records(cur, track)) == {"embeddings", "features"}
    cur.execute("SELECT instruments FROM track_instruments WHERE track_id = %s", (keep,))
    assert cur.fetchone() == ({"harp": 0.3},)


# -- A received record of the file's length and another print (ANALYSE-ONCE-1) -------
#
# Until the file is registered its length is all that speaks for the record
# (provenance.file_material_sql); its print then says it is another recording's,
# and the record is pending. The run that registered the file makes it too.

NOTHING = {"embeddings": False, "features": False, "instruments": False}


def _heard_elsewhere(cur, prints, name, fp=OTHER) -> tuple:
    """A track whose sonic records came from another node, of the length of its
    file `name` here, whose print is `fp`; and their source."""
    track = _track(cur, name)
    _file(cur, track, f"/music/{name}.flac")
    prints[f"/music/{name}.flac"] = fp
    theirs = _source(cur, track, FP, imported=True)
    _sonic(cur, track, theirs)
    return track, theirs


@pytest.mark.parametrize("features", ["none", "another cut's"])
def test_the_sonic_pass_makes_the_embedding_its_own_registration_asks_for(cur, prints, models, features):
    """The queue held the track for its features alone; the registration shows
    the received embedding to be another recording's."""
    track, theirs = _heard_elsewhere(cur, prints, "a")
    if features == "none":
        cur.execute("DELETE FROM audio_features WHERE track_id = %s", (track,))
    else:
        cur.execute("UPDATE audio_features SET analysis_source_id = %s WHERE track_id = %s",
                    (_source(cur, track, NEAR, imported=True, duration=298), track))
    assert _queued(track) == {"embeddings": False, "features": True, "instruments": True}
    stats = models.sonic()
    assert (stats["processed"], stats["success"], stats["embeddings"], stats["features"]) == (1, 1, 1, 1)
    assert _decodes(models) == [("sonic", "a.flac")]            # both of the one decode
    assert _queued(track) == {**NOTHING, "instruments": True}
    records = _records(cur, track)
    assert records["embeddings"] == records["features"] != theirs


def test_the_received_embedding_of_the_files_own_material_is_left(cur, prints, models, run):
    """The print joins: the features are made, the embedding stands as it
    came, CLAP is not loaded, and the run's end asks for nothing more."""
    track, theirs = _heard_elsewhere(cur, prints, "a", fp=NEAR)
    cur.execute("DELETE FROM audio_features WHERE track_id = %s", (track,))
    cur.execute("SELECT xmin::text FROM embeddings WHERE track_id = %s", (track,))
    was = cur.fetchone()
    result = run.go()
    assert (result["gpu"]["sonic"]["embeddings"], result["gpu"]["sonic"]["features"]) == (0, 1)
    assert _decodes(models) == [("sonic", "a.flac"), ("instrument", "a.flac")]
    assert ("load", "CLAP") not in models.calls and _queued(track) == NOTHING
    cur.execute("SELECT xmin::text FROM embeddings WHERE track_id = %s", (track,))
    assert cur.fetchone() == was and _records(cur, track)["embeddings"] == theirs


@pytest.mark.parametrize("ends", ["at the last track", "switched off"])
def test_a_run_makes_what_its_instrument_pass_found_to_be_another_recordings(cur, prints, models, run, ends):
    """The sonic queue held neither track: the instrument pass registers them,
    and the run's sonic pass comes back for what that showed, once — also
    where the switch ended the instruments. The next run finds nothing."""
    tracks = dict(sorted((_heard_elsewhere(cur, prints, n)[0], n) for n in ("a", "b")))
    assert all(_queued(t) == {**NOTHING, "instruments": True} for t in tracks)
    if ends == "switched off":
        models.tagger.on_tag = lambda call: run.switch.update(on=False)
    gpu, (first, second) = run.go()["gpu"], tracks.values()
    if ends == "switched off":
        assert _decodes(models) == [("instrument", f"{first}.flac"), ("sonic", f"{first}.flac")]
        assert [_queued(t) for t in tracks] == [NOTHING, {**NOTHING, "instruments": True}]
        return
    assert (gpu["sonic"]["success"], gpu["sonic"]["embeddings"], gpu["sonic"]["features"],
            gpu["instruments"]["success"]) == (2, 2, 2, 2)
    assert _decodes(models) == [(kind, f"{n}.flac") for kind in ("instrument", "sonic") for n in (first, second)]
    assert all(_queued(t) == NOTHING and len(set(_records(cur, t).values())) == 1 for t in tracks)
    models.calls.clear()
    records = [_records(cur, t) for t in tracks]
    run.go()
    assert models.calls == [] and [_records(cur, t) for t in tracks] == records


def test_a_file_the_returning_sonic_pass_cannot_read_is_tried_once(cur, prints, models, run):
    """The rounds end: what the sonic pass took once it does not take again."""
    track, _ = _heard_elsewhere(cur, prints, "a")
    models.unreadable.add("a.flac")
    result = run.go()
    assert (result["gpu"]["sonic"]["failed"], result["gpu"]["instruments"]["failed"]) == (1, 1)
    assert _decodes(models) == [("instrument", "a.flac"), ("sonic", "a.flac")]
    assert _queued(track) == {"embeddings": True, "features": True, "instruments": True}


# -- The switch ------------------------------------------------------------------

@pytest.mark.parametrize("name,ml,stored,on", [
    ("full", True, None, True), ("standard", True, None, True), ("lite", True, None, False),
    ("lite", True, True, True), ("full", True, False, False), ("lite", False, True, False),
    ("full", False, None, False),
])
def test_the_switch_is_the_profiles_until_the_owner_sets_it(cur, monkeypatch, name, ml, stored,
                                                            on):
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(name, ml=ml))
    if stored is not None:
        settings_router._write("enrichment.instruments", stored)
    assert settings_router.instruments_on() is on


def test_the_switch_is_written_and_the_library_event_carries_the_new_estimate(cur, monkeypatch):
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite"))
    woken = []
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: woken.append(1))
    assert settings_router._instruments_state()["enabled"] is False
    answer = settings_router.set_instruments(settings_router.InstrumentsReq(enabled=True))
    assert answer == {"success": True, "enabled": True} and woken == [1]
    assert settings_router._instruments_state()["enabled"] is True


def test_lite_runs_the_sonic_pass_and_keeps_the_instruments_behind_the_switch():
    lite = _profile("lite")
    assert lite.local_analysis and not lite.instruments_by_default
    assert _profile("standard", device="cuda").instruments_by_default
    assert not _profile("lite", ml=False).local_analysis


def test_the_guidance_trail_points_a_lite_node_at_analyse_library(cur, monkeypatch):
    monkeypatch.chdir(BACKEND)
    import main  # noqa: F401  — the trail reads its workers' state
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite"))
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)   # any track fits
    monkeypatch.setattr(settings_router, "_synced_since_scan", lambda: True)
    monkeypatch.setattr(settings_router, "_notices_state", lambda: {"items": []})
    track = _track(cur)
    _file(cur, track, "/music/a.flac")
    assert "analyse_library" in settings_router._guidance_state()["tasks"]


def test_the_analysis_run_on_lite_runs_its_sonic_pass(monkeypatch):
    monkeypatch.chdir(BACKEND)
    import main
    import track_enrichment
    asked = {}
    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment",
                        lambda **kw: asked.update(kw) or {})
    monkeypatch.setattr(main, "_notify_library_subs_safe", lambda: None)
    # The run's state is the process's: this test's own, put back after it
    monkeypatch.setattr(main, "_enrich_state", {**main._enrich_state, "running": True})
    main._enrich_worker(None, _profile("lite").local_analysis)
    assert asked["skip_sonic"] is False and asked["skip_instruments"] is False


# -- The estimate --------------------------------------------------------------

@pytest.fixture
def no_model(monkeypatch):
    """Loading either model for an estimate fails the test."""
    import clap_model
    import instrument_tagger

    def refused(*a, **kw):
        raise AssertionError("a model was loaded for an estimate")
    monkeypatch.setattr(instrument_tagger, "get_instrument_tagger", refused)
    monkeypatch.setattr(clap_model, "get_clap_model", refused)


def _pending_files(cur, durations):
    for i, d in enumerate(durations):
        _file(cur, _track(cur), f"/music/p{i}.flac", duration=d)


def _estimate(device="cpu", cores=4, threads=2, share=None):
    share = share or (max(1, cores // 2) if device == "cpu" else cores)
    with database.get_db_context() as db:
        analysis_pace._machine = lambda: (device, cores, share)
        analysis_pace._tagger_threads = lambda: threads
        return analysis_pace.estimate(db, reanalyze=False)


@pytest.fixture
def machine(monkeypatch):
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)   # any track fits
    monkeypatch.setattr(analysis_pace, "_machine", analysis_pace._machine)
    monkeypatch.setattr(analysis_pace, "_tagger_threads", analysis_pace._tagger_threads)


@pytest.mark.parametrize("name,cores,threads,pace", [
    ("lite", 4, 2, 18.9),                                          # the Pi 5 measured
    ("standard", 6, 3, 18.9 + (2.89 - 18.9) * math.log(1.5) / math.log(8)),   # the share's 3 (Linux)
    ("lite", 32, 16, 2.89),                                        # the 32-core x86 measured
])
def test_the_estimate_before_any_batch_is_the_taggers_measured_pace_at_this_machines_threads(
        cur, no_model, machine, monkeypatch, name, cores, threads, pace):
    """Round 2's Q2: the Pi's sonic pace scaled by the cores, times a ratio
    already chosen by the threads, counted the cores twice — a 32-core lite
    x86 read 0.73 s a minute against its measured 2.89."""
    _pending_files(cur, [240, 120, None])     # an unknown length counts as five minutes
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(name, cores=cores))
    assert analysis_pace._tagger_threads() == threads
    analysis_pace._machine = lambda: ("cpu", cores, max(1, cores // 2))
    with database.get_db_context() as db:
        e = analysis_pace.estimate(db, reanalyze=False)
    assert (e["tracks"], e["audio_seconds"], e["basis"]) == (3, 660.0, "reference")
    assert e["pace"] == pytest.approx(pace)
    assert e["seconds"] == pytest.approx(11 * pace)


def test_the_estimate_takes_the_sonic_pace_then_the_instrument_pace_of_this_machine(
        cur, no_model, machine):
    _pending_files(cur, [600])
    with database.get_db_context() as db:
        analysis_pace._machine = lambda: ("cpu", 4, 2)
        analysis_pace.record(db, analysis_pace.SONIC, 30.0, 600.0)          # 3 s a minute
        analysis_pace.record(db, analysis_pace.SONIC, 10.0, 600.0)          # 1 s a minute
    e = _estimate()
    assert (e["basis"], e["pace"]) == ("sonic", pytest.approx(2.0 * 8.5))
    with database.get_db_context() as db:
        analysis_pace.record(db, analysis_pace.INSTRUMENTS, 200.0, 600.0)   # 20 s a minute
        analysis_pace.record(db, analysis_pace.INSTRUMENTS, 0.0, 0.0)       # nothing tagged
    e = _estimate()
    assert (e["basis"], e["pace"], e["seconds"]) == ("measured", pytest.approx(20.0),
                                                      pytest.approx(200.0))
    cur.execute("SELECT pass::text, batches FROM analysis_pace ORDER BY analysis_pace.pass")
    assert cur.fetchall() == [("sonic", 2), ("instruments", 1)]
    # another machine — a GPU added, other cores — measures anew
    assert _estimate(device="mps")["basis"] == "measuring"
    assert _estimate(cores=8)["basis"] == "reference"


def test_a_pace_on_a_narrowed_share_is_its_own_and_leaves_the_good_supplys_row(cur, no_model, machine):
    """MORE-BUILD-1 (Q7): the pace is kept per share — a weak supply's one
    CPU records under share 1 and its slower pace never pulls the good
    supply's estimate, kept under the share's usual width."""
    _pending_files(cur, [600])
    with database.get_db_context() as db:
        analysis_pace._machine = lambda: ("cpu", 4, 2)
        analysis_pace.record(db, analysis_pace.INSTRUMENTS, 200.0, 600.0)   # 20 s a minute on two CPUs
        analysis_pace._machine = lambda: ("cpu", 4, 1)
        analysis_pace.record(db, analysis_pace.INSTRUMENTS, 400.0, 600.0)   # 40 s a minute on one
    cur.execute("SELECT share, batches, wall_seconds FROM analysis_pace ORDER BY share")
    assert cur.fetchall() == [(1, 1, 400.0), (2, 1, 200.0)]
    assert _estimate()["pace"] == pytest.approx(20.0)
    assert _estimate(share=1)["pace"] == pytest.approx(40.0)


def test_a_weak_supplys_run_records_its_pace_under_one_cpu_from_the_kept_read(cur, no_model, machine, monkeypatch):
    """B-302 (a), the design session's word on Q7: the CLI's analysis reads
    the kept power answer at its start (its process hears no dip): a 3 A
    supply records under share 1, and the good supply's row is untouched."""
    from desktop import machine_tier
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite", cores=4))
    monkeypatch.setattr(machine_tier.os, "sched_getaffinity", lambda pid: {0, 1, 2, 3})
    monkeypatch.setattr(machine_tier, "usable_cores", lambda *a: 4)
    with database.get_db_context() as db:
        analysis_pace.record(db, analysis_pace.SONIC, 30.0, 600.0)           # the good supply's: two CPUs
    cur.execute("""INSERT INTO host_requests (verb, asked_at, outcome, report, answered_at)
                   VALUES ('power', now(), 'done', %s, now())""",
                (json.dumps({"v": 1, "model": "Raspberry Pi 5", "max_current_ma": 3000, "usb_high": False}),))
    import host_channel
    monkeypatch.setattr(host_channel, "available", lambda: False)
    hardware_profile.supply_from_kept()
    assert not hardware_profile.supply_weak()        # no agent now to correct it: an old read governs nothing
    monkeypatch.setattr(host_channel, "available", lambda: True)
    hardware_profile.supply_from_kept()
    assert hardware_profile.supply_weak() and hardware_profile.share_width() == 1
    assert hardware_profile.supply_read()["kept"]
    with database.get_db_context() as db:
        analysis_pace.record(db, analysis_pace.SONIC, 60.0, 600.0)
    cur.execute("SELECT share, batches, wall_seconds FROM analysis_pace ORDER BY share")
    assert cur.fetchall() == [(1, 1, 60.0), (2, 1, 30.0)]
    # this start's answer corrects it either way: a 5 A read widens the share again
    hardware_profile.note_supply_read(5000)
    assert not hardware_profile.supply_weak() and hardware_profile.share_width() == 2
    hardware_profile.note_supply_dip()
    assert hardware_profile.supply_weak()


def test_the_delta_keys_the_kept_paces_by_their_share_once(scratch_dsn):
    """Delta 097 on a database at 096's schema: the kept rows take the
    share's width of today (half the cores, at least one, on the CPU; the
    cores elsewhere), the key and the check take the share, and a second run
    changes nothing; host_requests takes a `power` row."""
    from tests import conftest
    name = "sautium_test_delta_097"
    if not conftest._recreate(name, create=True):
        pytest.skip("no PostgreSQL for a scratch database")
    from desktop import db_init
    conn = psycopg2.connect(dbname=name, **conftest.PG)
    try:
        db_init.apply_migrations(conn)
        conn.commit()
        conn.autocommit = True
        cur = conn.cursor()
        # back to 096's analysis_pace
        cur.execute("""ALTER TABLE analysis_pace DROP CONSTRAINT analysis_pace_pkey;
                       ALTER TABLE analysis_pace DROP CONSTRAINT chk_analysis_pace;
                       ALTER TABLE analysis_pace DROP COLUMN share;
                       ALTER TABLE analysis_pace ADD PRIMARY KEY (pass, device, cores);
                       ALTER TABLE analysis_pace ADD CONSTRAINT chk_analysis_pace CHECK (cores > 0 AND batches > 0
                           AND audio_seconds > 0 AND wall_seconds >= 0)""")
        cur.execute("""INSERT INTO analysis_pace (pass, device, cores, batches, audio_seconds, wall_seconds)
                       VALUES ('sonic', 'cpu', 4, 3, 600, 30), ('sonic', 'cpu', 1, 1, 60, 9),
                              ('instruments', 'cuda', 16, 2, 600, 4)""")
        delta = (REPO / "desktop" / "migrations" / "097_host_power.sql").read_text()

        def shape():
            cur.execute("""SELECT pg_get_constraintdef(oid), oid FROM pg_constraint
                            WHERE conrelid = 'analysis_pace'::regclass ORDER BY conname""")
            return cur.fetchall()
        cur.execute(delta)
        first = shape()
        assert "PRIMARY KEY (pass, device, cores, share)" in [d for d, _ in first]
        assert any("share > 0" in d for d, _ in first)
        cur.execute(delta)
        assert shape() == first                                  # the same constraints, not made again
        cur.execute("SELECT pass::text, device::text, cores, share FROM analysis_pace ORDER BY device, cores")
        assert sorted(cur.fetchall()) == [("instruments", "cuda", 16, 16), ("sonic", "cpu", 1, 1),
                                          ("sonic", "cpu", 4, 2)]
        cur.execute("INSERT INTO host_requests (verb, asked_at) VALUES ('power', now())")
    finally:
        conn.close()
        conftest._recreate(name, create=False)


def test_with_no_ratio_for_the_device_class_the_row_says_it_is_measuring(cur, no_model, machine):
    _pending_files(cur, [240])
    with database.get_db_context() as db:
        analysis_pace._machine = lambda: ("mps", 16, 16)
        analysis_pace.record(db, analysis_pace.SONIC, 4.0, 240.0)
    e = _estimate(device="mps", cores=16)
    assert (e["tracks"], e["basis"], e["pace"], e["seconds"]) == (1, "measuring", None, None)


def test_on_cuda_the_estimate_waits_for_a_sonic_batch_then_takes_its_ratio(cur, no_model,
                                                                          machine):
    """No reference pace for a GPU: before any batch here it is measuring;
    after the sonic pass's first batch, its pace × the measured ratio."""
    _pending_files(cur, [240])
    assert _estimate(device="cuda", cores=16)["basis"] == "measuring"
    with database.get_db_context() as db:
        analysis_pace._machine = lambda: ("cuda", 16, 16)
        analysis_pace.record(db, analysis_pace.SONIC, 2.0, 240.0)          # 0.5 s a minute
    e = _estimate(device="cuda", cores=16)
    assert (e["basis"], e["pace"]) == ("sonic", pytest.approx(0.5 * analysis_pace.CUDA_RATIO))


def test_nothing_pending_is_no_time_at_all(cur, no_model, machine):
    e = _estimate()
    assert (e["tracks"], e["audio_seconds"], e["seconds"]) == (0, 0.0, 0.0)


# -- The coverage rows --------------------------------------------------------------

def test_the_coverage_rows_count_the_analysable_tracks_with_instruments(cur, monkeypatch):
    monkeypatch.chdir(BACKEND)
    import main
    tagged, untagged, short = _track(cur), _track(cur), _track(cur)
    a = _file(cur, tagged, "/music/a.flac")
    _file(cur, untagged, "/music/b.flac")
    c = _file(cur, short, "/music/c.flac", duration=5)
    _instruments(cur, tagged, _source(cur, tagged, FP, media_file=a))
    _instruments(cur, short, _source(cur, short, OTHER, media_file=c, duration=5))  # under the floor: in neither side
    stats = main.get_stats()
    assert (stats["analysable_tracks"], stats["tracks_with_instruments"]) == (2, 1)


_RECORDS = ("none", "own, of this file", "own, of a file whose row is gone",
            "own, of another material", "imported, of this material", "imported, of another material",
            "own, a portrait without segments", "legacy, linked to no source")


@pytest.mark.parametrize("reanalyze", [False, True])
@pytest.mark.parametrize("record", _RECORDS)
def test_the_coverage_rows_count_as_done_what_the_passes_do_not_ask_for(cur, monkeypatch, record,
                                                                         reanalyze):
    """B-281: the Embeddings, Features and Instruments rows — and the
    guidance trail — say "analysed" exactly where the passes' queues do not
    list the file, the owner's re-analysis policy read as the passes read
    it. Any record used to count: the master's rows said 13 874 / 13 874
    while the sonic pass worked on 884 tracks whose analysis was made on
    another machine from a file whose row is gone (the move's analysis the
    Pi's files did not relink to)."""
    monkeypatch.chdir(BACKEND)
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)   # any track fits
    import main
    settings_router._write("enrichment.reanalyze_imported", reanalyze)
    track = _track(cur)
    mf = _file(cur, track, "/music/a.flac")
    sid = {"none": None,
           "own, of this file": lambda: _source(cur, track, FP, media_file=mf),
           "own, of a file whose row is gone": lambda: _source(cur, track, FP),
           "own, of another material": lambda: _source(cur, track, OTHER, duration=200),
           "imported, of this material": lambda: _source(cur, track, NEAR, imported=True),
           "imported, of another material": lambda: _source(cur, track, OTHER, imported=True,
                                                            duration=200),
           "own, a portrait without segments": lambda: _source(cur, track, FP, media_file=mf),
           "legacy, linked to no source": lambda: None,
           }[record]
    if record != "none":
        sid = sid()
        _embedding(cur, track, sid, segments=record != "own, a portrait without segments")
        _features(cur, track, sid)
        _instruments(cur, track, sid)
    queued = _queued(track, reanalyze=reanalyze)

    stats = main.get_stats()

    assert stats["analysable_tracks"] == 1
    assert {kind: stats[f"tracks_with_{kind}"] == 0 for kind in queued} == queued
    assert settings_router._analysis_pending() is (queued["embeddings"] or queued["features"])
    # the line under the rows: a record of another copy the sonic pass makes anew
    assert stats["tracks_to_analyse_again"] == int(
        record not in ("none", "own, a portrait without segments", "legacy, linked to no source")
        and (queued["embeddings"] or queued["features"]))


def test_the_coverage_rows_follow_the_queue_whatever_the_library_holds(cur, monkeypatch):
    """A library of every class at once, a refused file and a copy away
    among them: each row's "not done" is its pass's queue, file for file, and
    the denominator what the passes can analyse — neither the copy away nor
    the file whose decode was refused."""
    monkeypatch.chdir(BACKEND)
    import main
    tracks = []
    for i, record in enumerate(_RECORDS):
        track = _track(cur)
        mf = _file(cur, track, f"/music/{i}.flac")
        if record != "none":
            own = record.startswith("own")
            sid = None if record.startswith("legacy") else _source(
                cur, track, FP if "other" not in record else OTHER, imported=not own,
                media_file=mf if "this file" in record or "portrait" in record else None,
                duration=200 if "other" in record else 240)
            _embedding(cur, track, sid, segments="portrait" not in record)
            _features(cur, track, sid)
            if i % 2:
                _instruments(cur, track, sid)
        tracks.append(track)
    refused = _track(cur)
    cur.execute("UPDATE media_files SET unread = 'short', unread_rev = 1 WHERE id = %s",
                (_file(cur, refused, "/music/refused.flac"),))
    _sonic(cur, refused, _source(cur, refused, OTHER, duration=200))      # in no queue, in neither side
    away = _track(cur)
    _file(cur, away, "/music/away.flac", away=True)                        # in neither side
    queued = [_queued(t) for t in tracks]
    assert _queued(refused) == {"embeddings": False, "features": False, "instruments": False}

    stats = main.get_stats()

    assert stats["analysable_tracks"] == len(tracks)
    for kind in ("embeddings", "features", "instruments"):
        assert stats[f"tracks_with_{kind}"] == len(tracks) - sum(q[kind] for q in queued)
    assert stats["tracks_to_analyse_again"] == sum(
        1 for record, q in zip(_RECORDS, queued)
        if record not in ("none", "own, a portrait without segments", "legacy, linked to no source")
        and (q["embeddings"] or q["features"]))


# -- Streams ----------------------------------------------------------------------

@pytest.fixture
def stream(cur, prints, models, monkeypatch, tmp_path):
    """A stream of a phantom track, its decode said in `models.calls`; the
    stream's own models are the passes' fakes."""
    import librosa
    from streaming import enrichment
    switch = {"on": True}
    monkeypatch.setattr(settings_router, "instruments_on", lambda: switch["on"])
    monkeypatch.setattr(librosa, "load", lambda f, sr, mono: (
        models.calls.append(("stream decode", None)), (np.zeros(48000 * 60, dtype=np.float32), sr))[1])
    prints.update(stream=FP, stream_dur=60)
    enricher = enrichment.PreviewEnricher(tmp_path / "spool")
    analyzer = audio_analysis.AudioAnalyzer(device="cpu")
    enricher._embedder = embeddings.AudioEmbeddingGenerator(model_name="clap", device="cpu")
    enricher._analyzer = analyzer
    loads = []
    monkeypatch.setattr(enricher, "_models", lambda sonic, tag: (
        loads.append((sonic, tag)), (enricher._embedder, analyzer))[1])
    yield types.SimpleNamespace(
        run=lambda track, lengths=(60.0,), data=b"stream": enricher._enrich(
            track, data, tmp_path / "spool" / f"{track}.audio", lengths, True, "lossless-test"),
        switch=switch, loads=loads, enricher=enricher, spool=tmp_path / "spool")
    enricher.stop()             # a job left waiting ends here, not after the test


@pytest.fixture
def playing():
    """HQPlayer plays on this machine until the test stops it."""
    from desktop.p2p import load_meter
    load_meter.listening.set(True)
    yield load_meter.listening
    load_meter.listening.set(False)


def _spooled(stream, track, data=b"stream", lossless=True):
    stream.enricher.submit(track, data, (60.0,), lossless, "lossless-test", mime="audio/flac")
    stream.enricher._writer.submit(lambda: None).result(10)


def test_a_streamed_tracks_analysis_is_made_from_the_spool_after_the_musics_stop(
        cur, models, stream, playing):
    """MODELS-RUN-1 T7: a stream that lands while HQPlayer plays here waits on
    disk, its bytes out of the process, nothing decoded and no model held;
    at the stop it is analysed from there, its records under the stream's
    own row, and its files go."""
    import model_cache
    track = _track(cur)
    data = bytes(range(256)) * 400
    refs = sys.getrefcount(data)
    _spooled(stream, track, data)
    assert sorted(p.name for p in stream.spool.iterdir()) == [f"{track}.audio", f"{track}.json"]
    assert (stream.spool / f"{track}.audio").read_bytes() == data
    assert sys.getrefcount(data) == refs                # the enricher keeps no reference to it
    assert not _until(lambda: models.calls, timeout=0.3)
    assert stream.enricher._hold is None and "a stream's analysis" not in model_cache.holders("clap")
    playing.set(False)
    assert _until(lambda: not any(stream.spool.iterdir()))
    assert ("stream decode", None) in models.calls and models.tagger.calls == 1
    records = _records(cur, track)
    assert set(records) == {"embeddings", "features", "instruments"}
    cur.execute("SELECT provider_id, media_file_id FROM analysis_sources WHERE id = %s",
                (records["embeddings"],))
    assert cur.fetchone() == ("lossless-test", None)
    assert _until(lambda: stream.enricher._hold is None)


def _by(cur, artist, title, length=None) -> str:
    """A track of `artist`'s, its catalogue length on an album of its own."""
    track, album = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Band') ON CONFLICT DO NOTHING", (artist,))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    if length is not None:
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, title))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                    "VALUES (%s, %s, 1, %s)", (album, track, int(length * 1000)))
    return track


def _listeners(cur) -> dict:
    """What a listener spends or is told: the demo ledger, the listens and
    what they add up to, the scrobbles that wait."""
    said = {}
    for table in ("demo_plays", "listening_history", "local_play_stats", "lastfm_outbox",
                  "listenbrainz_outbox"):
        cur.execute(f"SELECT coalesce(json_agg(x ORDER BY x::text)::text, '') FROM {table} x")
        said[table] = cur.fetchone()[0]
    return said


def test_a_streams_row_names_the_item_and_the_revision_that_chose_it(cur, models, stream):
    """WRONG-REC-1 W1: through the spool onto the source row; a stream whose
    provider names neither has neither."""
    named, plain = _track(cur), _track(cur)
    stream.enricher.submit(named, b"stream", (60.0,), True, "lossless-test", source_ref="a-video", matcher_rev=3)
    stream.enricher.submit(plain, b"stream", (60.0,), True, "lossless-test")
    stream.enricher._writer.submit(lambda: None).result(10)
    assert _until(lambda: not any(stream.spool.iterdir()))
    cur.execute("SELECT track_id::text, provider_ref, matcher_rev FROM analysis_sources")
    assert {t: (ref, rev) for t, ref, rev in cur.fetchall()} == {named: ("a-video", 3), plain: (None, None)}


def test_a_stream_that_is_another_titles_audio_is_not_analysed_nor_looked_at_again(
        cur, prints, models, stream, caplog):
    """WRONG-REC-1 W1: the audio is that of another title by the same artist,
    analysed here, which fits its own length while this one is four seconds
    off. Nothing is saved, no model loads, one line says both titles; the
    same item is not decoded again, another one is; and none of it costs the
    listener anything."""
    artist = str(uuid.uuid4())
    held = _by(cur, artist, "Taller", 60.0)
    _sonic(cur, held, _source(cur, held, FP, provider="lossless-test", duration=60))
    track = _by(cur, artist, "Paper Streets", 64.0)
    cur.execute("INSERT INTO demo_plays (track_id, provider) VALUES (%s, 'lossless-test')", (track,))
    before, records = _listeners(cur), _records(cur, held)
    prints.update(stream=NEAR)

    def play(ref):
        models.calls.clear()
        stream.enricher._enrich(track, b"stream", stream.spool / f"{track}.audio", (64.0,), False,
                                "lossless-test", ref, 1)
        return [c[0] for c in models.calls]

    with caplog.at_level("INFO"):
        assert play("the-video") == ["stream decode"]
    said = [r.getMessage() for r in caplog.records if "not analysed" in r.getMessage()]
    assert said == ["stream of “Paper Streets” by Band not analysed: its audio is that of “Taller”, "
                    "held here (60 s; the catalogue lists 64 s)"]
    assert _records(cur, track) == {} and _records(cur, held) == records and stream.loads == []
    cur.execute("SELECT count(*) FROM analysis_sources WHERE track_id = %s", (track,))
    assert cur.fetchone() == (0,)

    assert play("the-video") == []                       # the same item: not even decoded
    assert play("another-video") == ["stream decode"]    # another: judged by its own audio
    assert _listeners(cur) == before
    prints.update(stream=OTHER)
    play("the-right-video")
    assert set(_records(cur, track)) == {"embeddings", "features", "instruments"}
    cur.execute("SELECT provider_ref FROM analysis_sources WHERE track_id = %s", (track,))
    assert cur.fetchall() == [("the-right-video",)]


def test_a_play_inside_a_streams_analysis_keeps_its_pair_and_analyses_it_after_the_stop(
        cur, models, stream, playing):
    """B-417: a play that comes while a stream's job runs cuts its forward at
    the next layer (device.cut_forwards, the music its one reason): nothing
    is saved, the pair stays in the spool, and the job, queued again, runs
    at the stop."""
    import device
    track = _track(cur)

    def play_again(call):
        if call == 1:
            playing.set(True)
            device._at_module(None, None)        # the tagger's next layer
    models.tagger.on_tag = play_again
    _spooled(stream, track)
    playing.set(False)
    assert _until(lambda: models.tagger.calls == 1)
    assert not _until(lambda: models.tagger.calls == 2, timeout=0.3)
    assert sorted(p.name for p in stream.spool.iterdir()) == [f"{track}.audio", f"{track}.json"]
    assert _records(cur, track) == {}
    playing.set(False)
    assert _until(lambda: not any(stream.spool.iterdir()))
    assert models.tagger.calls == 2
    assert set(_records(cur, track)) == {"embeddings", "features", "instruments"}
    assert _until(lambda: not stream.enricher._jobs and stream.enricher._spool_bytes == 0)


def test_a_spooled_streams_address_is_printed_from_its_spooled_file_where_it_lies(
        cur, prints, models, stream, playing, monkeypatch):
    """B-236 O2: the chromaprint and the probe read the spool's own file —
    the bytes as fetched, so the same address — never a copy of them written
    again (25-60 MB of I/O a stream). fpcalc reads it only as the node's
    ffmpeg decodes it, piped (provenance.chromaprint_stream,
    IMAGE-FFMPEG-1)."""
    track = _track(cur)
    data = bytes(range(256)) * 400
    _spooled(stream, track, data)
    read = []

    def printed(path):
        read.append(("print", path, Path(path).read_bytes() == data))
        return FP

    def probed(path):
        read.append(("probe", path, Path(path).read_bytes() == data))
        return 44100, 16, 60
    monkeypatch.setattr(provenance, "chromaprint_stream", printed)
    monkeypatch.setattr(provenance, "_probe_audio", probed)
    playing.set(False)
    assert _until(lambda: not any(stream.spool.iterdir()))
    spooled = str(stream.spool / f"{track}.audio")
    assert read == [("print", spooled, True), ("probe", spooled, True)]
    assert set(_records(cur, track)) == {"embeddings", "features", "instruments"}


@pytest.mark.parametrize("meanwhile", ["the canon rewrote the track", "its records arrived"])
def test_a_spooled_stream_whose_track_changed_meanwhile_makes_nothing_and_goes(
        cur, models, stream, playing, caplog, meanwhile):
    """T11: what the job finds at the stop decides: a track no longer in the
    catalogue is said and nothing is made; one that gained its records
    meanwhile (an owned rip analysed, a peer's imported) needs nothing."""
    caplog.set_level(logging.INFO, logger="streaming.enrichment")
    track = _track(cur)
    _spooled(stream, track)
    if meanwhile == "the canon rewrote the track":
        cur.execute("DELETE FROM tracks WHERE id = %s", (track,))
    else:
        imported = _source(cur, track, NEAR, imported=True, duration=60)
        _sonic(cur, track, imported)
        _instruments(cur, track, imported)
    playing.set(False)
    assert _until(lambda: not any(stream.spool.iterdir()))
    assert models.calls == [] and models.tagger.calls == 0
    if meanwhile == "the canon rewrote the track":
        assert f"preview enrich SKIP {track}: the track is no longer in the catalogue" in caplog.text


def test_a_stream_of_a_track_with_its_sonic_records_held_runs_the_tagger_alone(
        cur, models, stream):
    """Its instruments bind the stream's own first-hand row, beside the
    imported twin that holds the sonic records."""
    track = _track(cur)
    twin = _source(cur, track, NEAR, imported=True, duration=60)
    _sonic(cur, track, twin)
    stream.run(track)
    assert ("CLAP", None) not in models.calls and ("librosa", None) not in models.calls
    assert models.tagger.calls == 1
    records = _records(cur, track)
    assert records["embeddings"] == records["features"] == twin
    cur.execute("SELECT imported, provider_id, material_of FROM analysis_sources WHERE id = %s",
                (records["instruments"],))
    assert cur.fetchone() == (False, "lossless-test", twin)
    assert "preview analysis" in models.wakes


@pytest.mark.parametrize("why", ["the switch off", "the instruments held"])
def test_a_stream_of_a_track_with_an_embedding_returns_early(cur, models, stream, why):
    track = _track(cur)
    _sonic(cur, track, _source(cur, track, NEAR, imported=True, duration=60))
    if why == "the switch off":
        stream.switch["on"] = False
    else:
        _instruments(cur, track, _source(cur, track, OTHER, imported=True, duration=60))
    stream.run(track)
    assert models.calls == [] and models.tagger.calls == 0      # not even decoded


def test_a_stream_with_the_switch_off_makes_its_sonic_records_and_no_instruments(
        cur, models, stream):
    track = _track(cur)
    stream.switch["on"] = False
    stream.run(track)
    assert models.tagger.calls == 0
    assert set(_records(cur, track)) == {"embeddings", "features"}


def test_a_stream_held_for_its_sonic_records_but_not_its_instruments_is_tagged(
        cur, models, stream):
    """Per kind: a lossless stream's sonic records held at a better copy of
    the material leave a stream of it its instruments to add."""
    track = _track(cur)
    owned = _source(cur, track, NEAR, duration=60)       # the owned file's row, never tagged
    _sonic(cur, track, owned)
    stream.run(track)
    assert models.tagger.calls == 1
    assert _records(cur, track)["embeddings"] == owned


# -- What this node saves is unit vectors ----------------------------------------

def _off_unit(what: str):
    """What CLAP answers when it went wrong in one way: a segment or the
    portrait off the unit sphere, or not a number at all."""
    bad = {"a long segment": (np.stack([UNIT, 3 * UNIT]), UNIT),
           "a short segment": (np.stack([0.5 * UNIT]), UNIT),
           "the portrait": (np.stack([UNIT]), 1.5 * UNIT),
           "not a number": (np.stack([np.full(512, np.nan, dtype=np.float32)]), UNIT)}[what]
    return list(range(len(bad[0]))), bad[0], bad[1]


def _clap_answers(monkeypatch, models, answers: dict) -> None:
    """The n-th CLAP call (1-based) answers `answers[n]`; any other, the unit vector."""
    def clap(self, audio):
        models.calls.append(("CLAP", None))
        n = len([c for c in models.calls if c[0] == "CLAP"])
        return answers.get(n, ([0], np.stack([UNIT]), UNIT))
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_compute_segments", clap)


def _segments(cur, track) -> int:
    cur.execute("SELECT count(*) FROM embedding_segments s JOIN embeddings e ON e.id = s.embedding_id "
                "WHERE e.track_id = %s", (track,))
    return cur.fetchone()[0]


@pytest.mark.parametrize("what", ["a long segment", "a short segment", "the portrait", "not a number"])
def test_the_sonic_pass_saves_no_embedding_of_a_track_whose_vectors_are_not_unit(
        cur, prints, models, monkeypatch, caplog, what, one_batch):
    """The band the import gate holds a peer's bundle to, held to this node's
    own. The refused kind is the embedding alone: the track's features are
    not CLAP's and are saved, as when the forward fails; the rest of the
    batch saves; the pass counts the track and says so. The three tracks are
    one batch whatever memory this machine has free (`one_batch`): the
    batch's size is read off free memory, and where that was short the one
    wake below was three."""
    tracks = _three(cur, prints, fixed=True)
    _clap_answers(monkeypatch, models, {2: _off_unit(what)})
    with caplog.at_level(logging.ERROR, logger="embeddings"):
        stats = models.sonic()
    assert {k: stats[k] for k in ("processed", "success", "failed", "not_unit", "embeddings",
                                  "features")} == {"processed": 3, "success": 3, "failed": 0,
                                                   "not_unit": 1, "embeddings": 2, "features": 3}
    # whichever of the batch's three the second forward was (its decodes race)
    held = {n: set(_records(cur, track)) for n, track in tracks.items()}
    refused = [n for n in held if held[n] == {"features"}]
    assert len(refused) == 1 and all(held[n] == {"embeddings", "features"}
                                     for n in held if n not in refused), held
    bad = tracks[refused[0]]
    assert [_segments(cur, tracks[n]) for n in "abc"] == [0 if n in refused else 1 for n in "abc"]
    said = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    named = [m for m in said if "not unit vectors:" in m]
    assert len(named) == 1 and bad in named[0] and "model clap" in named[0] \
        and "segment norms" in named[0] and "portrait" in named[0], said
    assert any("1 track(s) had their new embedding refused" in m for m in said)
    assert models.wakes == ["sonic pass"]
    assert _queued(bad)["embeddings"] and not _queued(bad)["features"]

    # still in the queue: once the node analyses rightly again, it is saved
    _clap_answers(monkeypatch, models, {})
    again = models.sonic()
    assert (again["success"], again["failed"], again["not_unit"], again["embeddings"]) == (1, 0, 0, 1)
    assert set(_records(cur, bad)) == {"embeddings", "features"}


def test_a_batch_refused_whole_with_nothing_else_to_save_fails_whole_and_wakes_no_notary(
        cur, prints, models, monkeypatch):
    """Tracks that hold their features and lack only the embedding: refused,
    nothing is saved — failed, as a track whose forward failed with nothing
    else to save is — the notary is not woken, and the registrations stay
    for the run that analyses rightly."""
    tracks = _three(cur, prints, fixed=True)
    assert models.sonic()["success"] == 3
    cur.execute("DELETE FROM embeddings")
    cur.execute("SELECT array_agg(id ORDER BY id) FROM analysis_sources")
    registered = cur.fetchone()[0]
    models.wakes.clear()
    models.calls.clear()
    _clap_answers(monkeypatch, models, {n: _off_unit("the portrait") for n in (1, 2, 3)})
    stats = models.sonic()
    assert {k: stats[k] for k in ("processed", "success", "failed", "not_unit", "embeddings",
                                  "features")} == {"processed": 3, "success": 0, "failed": 3,
                                                   "not_unit": 3, "embeddings": 0, "features": 0}
    assert models.wakes == []
    assert all(set(_records(cur, t)) == {"features"} for t in tracks.values())
    _clap_answers(monkeypatch, models, {})
    again = models.sonic()
    assert (again["success"], again["failed"], again["not_unit"], again["embeddings"]) == (3, 0, 0, 3)
    cur.execute("SELECT array_agg(id ORDER BY id) FROM analysis_sources")
    assert cur.fetchone()[0] == registered


def test_a_forced_re_analysis_refused_leaves_the_old_embedding_and_its_segments(
        cur, prints, models, monkeypatch):
    track = _track(cur)
    _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    assert models.sonic([uuid.UUID(track)])["success"] == 1

    def held():
        cur.execute("""SELECT e.id, e.updated_at, e.vector::text,
                              (SELECT array_agg(s.id ORDER BY s.id) FROM embedding_segments s
                                WHERE s.embedding_id = e.id),
                              (SELECT f.bpm FROM audio_features f WHERE f.track_id = e.track_id)
                         FROM embeddings e WHERE e.track_id = %s""", (track,))
        return cur.fetchall()
    before = held()
    assert len(before) == 1 and before[0][3]
    _clap_answers(monkeypatch, models, {1: _off_unit("a short segment")})
    models.calls.clear()
    stats = models.sonic([uuid.UUID(track)], force=True)
    assert (stats["not_unit"], stats["embeddings"], stats["failed"]) == (1, 0, 0)
    assert held() == before


def test_an_analysis_the_rank_declines_is_not_saved_and_not_checked(cur, models):
    """A lower-ranked copy's analysis is declined before the check: what is
    not saved is not this node's to refuse."""
    track = _track(cur)
    owned = _source(cur, track, FP)
    _embedding(cur, track, owned)
    lesser = _source(cur, track, NEAR, imported=True)
    generator = embeddings.AudioEmbeddingGenerator(model_name="clap", device="cpu")
    with database.get_db_context() as db:
        model = db.get(embeddings.EmbeddingModel, uuid.UUID(MODEL))
        assert generator._persist_analysis(db, track, model, *_off_unit("a long segment"), lesser) is False
        with pytest.raises(embeddings.NotUnitVectors):
            generator._persist_analysis(db, track, model, *_off_unit("a long segment"), owned)
    assert _records(cur, track)["embeddings"] == owned


def test_what_the_pass_refuses_to_save_is_what_the_import_gate_refuses(cur, models):
    """One function decides both (desktop/sync_client.is_unit): a vector at
    either edge of the band is saved here and taken there, one past it is
    neither."""
    from desktop import sync_client
    assert embeddings.is_unit is sync_client.is_unit
    low, high = sync_client.UNIT_NORM
    axis = np.zeros(512, dtype=np.float32)
    axis[0] = 1.0
    generator = embeddings.AudioEmbeddingGenerator(model_name="clap", device="cpu")
    for norm, unit in ((low + 1e-4, True), (high - 1e-4, True), (low - 1e-4, False), (high + 1e-4, False)):
        track = _track(cur)
        vector = (norm * axis).astype(np.float32)
        assert sync_client.is_unit(vector.tolist()) is unit
        with database.get_db_context() as db:
            model = db.get(embeddings.EmbeddingModel, uuid.UUID(MODEL))
            if unit:
                assert generator._persist_analysis(db, track, model, [0], np.stack([vector]), UNIT, None)
            else:
                with pytest.raises(embeddings.NotUnitVectors, match=f"track {track}.*model clap"):
                    generator._persist_analysis(db, track, model, [0], np.stack([vector]), UNIT, None)
        assert bool(_records(cur, track)) is unit


def test_the_vectors_the_encoders_own_chain_makes_pass_the_check(cur, monkeypatch):
    """The real _compute_segments — float32 unit rows from the forward, their
    normalized mean — over grids from one window to four hours and rows from
    nearly equal to nearly unrelated, into the real save: every vector
    inside the band by five orders, as computed and as stored."""
    from desktop import sync_client
    rng = np.random.default_rng(1)
    generator = embeddings.AudioEmbeddingGenerator(model_name="clap", device="cpu")
    spread = {"x": 1.0}

    def forward(windows):
        base = rng.standard_normal(512).astype(np.float32)
        rows = base + rng.standard_normal((len(windows), 512)).astype(np.float32) * spread["x"]
        return (rows / np.linalg.norm(rows, axis=1, keepdims=True)).astype(np.float32)
    monkeypatch.setattr(generator, "_generate_batch_embeddings", forward)
    second = np.zeros(48000, dtype=np.float32)
    worst = 0.0
    with database.get_db_context() as db:
        model = db.get(embeddings.EmbeddingModel, uuid.UUID(MODEL))
        for seconds in (10, 20, 35, 60, 240, 600, 3600, 4 * 3600):
            for spread["x"] in (0.01, 1.0, 30.0):
                audio = np.lib.stride_tricks.as_strided(second, shape=(48000 * seconds,), strides=(0,))
                idxs, vecs, portrait = generator._compute_segments(audio)
                assert vecs.dtype == portrait.dtype == np.float32
                for vector in list(vecs) + [portrait]:
                    values = vector.tolist()
                    assert sync_client.is_unit(values)
                    worst = max(worst, abs(math.sqrt(math.fsum(x * x for x in values)) - 1))
                assert generator._persist_analysis(db, _track(cur), model, idxs, vecs, portrait, None)
                db.commit()
    assert worst < 1e-6
    cur.execute("""SELECT (SELECT max(abs(vector_norm(vector) - 1)) FROM embedding_segments),
                          (SELECT max(abs(vector_norm(vector) - 1)) FROM embeddings),
                          (SELECT count(*) FROM embeddings)""")
    stored_segments, stored_portraits, saved = cur.fetchone()
    assert saved == 24 and stored_segments < 1e-6 and stored_portraits < 1e-6


@pytest.mark.parametrize("what", ["a long segment", "the portrait"])
def test_a_stream_whose_vectors_are_not_unit_keeps_its_other_records_and_no_embedding(
        cur, models, stream, monkeypatch, caplog, what):
    """The stream path saves through the same check, and the refused kind is
    the embedding alone: the stream may be the track's one full listen, so
    its features and instruments are saved and sealed, as when the forward
    fails. Streamed again and analysed rightly, the embedding joins them
    under the same registration."""
    track = _track(cur)
    _clap_answers(monkeypatch, models, {1: _off_unit(what)})
    from streaming import enrichment
    with caplog.at_level(logging.ERROR, logger=enrichment.__name__):
        stream.run(track)
    records = _records(cur, track)
    assert set(records) == {"features", "instruments"} and _segments(cur, track) == 0
    assert models.wakes == ["preview analysis"]
    said = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(said) == 1 and track in said[0] and "model clap" in said[0] \
        and "no embedding saved" in said[0], said
    cur.execute("SELECT id FROM analysis_sources WHERE track_id = %s", (track,))
    registered = [r[0] for r in cur.fetchall()]
    assert registered == [records["features"]] == [records["instruments"]]

    stream.run(track)                                       # the forward is right this time
    assert _records(cur, track) == dict(records, embeddings=registered[0])
    assert _segments(cur, track) == 1 and models.tagger.calls == 1
    assert models.wakes == ["preview analysis", "preview analysis"]
    cur.execute("SELECT id FROM analysis_sources WHERE track_id = %s", (track,))
    assert [r[0] for r in cur.fetchall()] == registered


@pytest.mark.parametrize("why", ["clap_fails", "clap_full"])
def test_a_stream_whose_forward_fails_keeps_its_other_records_the_same_way(cur, models, stream,
                                                                           why):
    """What the refusal is counted as: CLAP answering nothing — or finding
    the device full, which stops a pass and is one job's alone here (B-17)."""
    track = _track(cur)
    getattr(models, why).add(1)
    stream.run(track)
    assert set(_records(cur, track)) == {"features", "instruments"}
    assert models.wakes == ["preview analysis"]


def test_a_refusal_is_counted_when_the_tracks_features_save_then_raises(
        cur, prints, models, monkeypatch):
    """The track's other failure does not take the refusal out of the count:
    refused, then its features' save raises — the savepoint rolls back, the
    track fails, and not_unit still says its embedding was refused."""
    _three(cur, prints, fixed=True)
    _clap_answers(monkeypatch, models, {2: _off_unit("the portrait")})
    real, seen = audio_analysis.save_features, []

    def save(db, track_id, features, src_id):
        seen.append(str(track_id))
        if len(seen) == 2:
            raise RuntimeError("the save broke")
        return real(db, track_id, features, src_id)
    monkeypatch.setattr(audio_analysis, "save_features", save)
    stats = models.sonic()
    assert {k: stats[k] for k in ("processed", "success", "failed", "not_unit", "embeddings",
                                  "features")} == {"processed": 3, "success": 2, "failed": 1,
                                                   "not_unit": 1, "embeddings": 2, "features": 2}
    assert _records(cur, seen[1]) == {}


def _holds(cur, track) -> dict:
    """What the sync says this node holds of a track, and whose it is."""
    from desktop.p2p import sync_queries
    out = {}
    for kind, sql in (("segments", sync_queries.HOLDS_SEGMENTS), ("features", sync_queries.HOLDS_FEATURES),
                      ("instruments", sync_queries.HOLDS_INSTRUMENTS),
                      ("own", sync_queries._OWN_ANALYSIS), ("carried", sync_queries._CARRIED)):
        cur.execute(f"SELECT {sql.format(t='%s::uuid')}", (track,) * sql.count("{t}"))
        out[kind] = cur.fetchone()[0]
    return out


def test_a_node_whose_clap_is_at_fault_for_every_track_from_its_first_run(
        cur, prints, models, run, monkeypatch):
    """The whole run on such a node: every track keeps its features and its
    instruments and no embedding, one forward each (no loop); the node holds
    no segments of them, so a peer's fill the gap; the tracks stay the sonic
    pass's, the run says how many were refused, and the next run counts
    them failed — nothing else left to save."""
    tracks = _three(cur, prints, fixed=True)
    generator = type(embeddings.AudioEmbeddingGenerator())      # the run's fixture stands a factory in
    monkeypatch.setattr(generator, "_compute_segments", lambda self, audio: (
        models.calls.append(("CLAP", None)), _off_unit("the portrait"))[1])
    said = []
    sonic = run.go(progress_cb=said.append)["gpu"]["sonic"]
    assert {k: sonic[k] for k in ("processed", "success", "failed", "not_unit", "embeddings",
                                  "features")} == {"processed": 3, "success": 3, "failed": 0,
                                                   "not_unit": 3, "embeddings": 0, "features": 3}
    assert len([c for c in models.calls if c[0] == "CLAP"]) == 3
    assert any("3 sonic, 3 had their new embedding refused" in line for line in said), said
    assert all(set(_records(cur, t)) == {"features", "instruments"} for t in tracks.values())
    for track in tracks.values():
        assert _holds(cur, track) == {"segments": False, "features": True, "instruments": True,
                                      "own": True, "carried": False}
        assert _queued(track) == {"embeddings": True, "features": False, "instruments": False}
    monkeypatch.setattr(settings_router, "_synced_since_scan", lambda: True)
    assert settings_router._analysis_pending() is True
    again = run.go()["gpu"]["sonic"]
    assert (again["processed"], again["success"], again["failed"], again["not_unit"]) == (3, 0, 3, 3)
    assert len([c for c in models.calls if c[0] == "CLAP"]) == 6


def test_a_refused_stream_with_nothing_else_to_save_saves_nothing_and_wakes_no_notary(
        cur, models, stream, monkeypatch, caplog):
    """A track that holds its features and instruments and lacks only the
    embedding, streamed while CLAP is at fault: nothing is saved, so there
    is nothing to seal."""
    track = _track(cur)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_compute_segments", lambda self, audio: (
        models.calls.append(("CLAP", None)), _off_unit("a short segment"))[1])
    stream.run(track)
    held = _records(cur, track)
    assert set(held) == {"features", "instruments"} and models.wakes == ["preview analysis"]
    models.wakes.clear()
    caplog.clear()
    from streaming import enrichment
    with caplog.at_level(logging.ERROR, logger=enrichment.__name__):
        stream.run(track)                                   # the embedding alone is asked for
    assert _records(cur, track) == held and _segments(cur, track) == 0
    assert models.wakes == [] and models.tagger.calls == 1
    assert len([r for r in caplog.records if "no embedding saved" in r.getMessage()]) == 1


def test_the_cli_says_how_many_tracks_had_their_new_embedding_refused(cur, monkeypatch):
    from click.testing import CliRunner
    monkeypatch.chdir(BACKEND)
    import cli
    import track_enrichment
    monkeypatch.setattr(hardware_profile, "cap_torch_threads", lambda *a: None)
    counted = {"processed": 5, "success": 4, "failed": 1, "skipped": 0, "embeddings": 3,
               "features": 4, "too_long": 0, "not_unit": 2}
    monkeypatch.setattr(embeddings, "sonic_pass", lambda **_kw: dict(counted))
    said = CliRunner().invoke(cli.cli, ["sonic-pass"])
    assert said.exit_code == 0, said.output
    assert ("   • New embedding not saved: 2 tracks — this node's own analysis made vectors that "
            "are not unit vectors; the log has the details") in said.output.splitlines()
    monkeypatch.setattr(embeddings, "sonic_pass", lambda **_kw: dict(counted, not_unit=0))
    assert "New embedding not saved" not in CliRunner().invoke(cli.cli, ["sonic-pass"]).output

    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment",
                        lambda **_kw: {"gpu": {"sonic": dict(counted)}})
    run = CliRunner().invoke(cli.cli, ["enrich-tracks"])
    assert run.exit_code == 0, run.output
    line = next(l for l in run.output.splitlines() if "Sonic pass:" in l)
    assert line == ("   • Sonic pass: 4 success, 1 failed, 2 had their new embedding refused (this "
                    "node's own analysis made vectors that are not unit vectors; the log has the "
                    "details)")
    assert track_enrichment.refused_said({"not_unit": 2}) == ", 2 had their new embedding refused"
    assert track_enrichment.refused_said({"not_unit": 0}) == "" == track_enrichment.refused_said({})


# -- Review round 1 -------------------------------------------------------------

def _three(cur, prints, names=("a", "b", "c"), fixed=False):
    """Three owned tracks, a file each, in the queue's order when `fixed`."""
    tracks = {}
    for i, n in enumerate(names, 1):
        if fixed:
            tracks[n] = f"00000000-0000-4000-8000-00000000000{i}"
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tracks[n], n))
        else:
            tracks[n] = _track(cur, n)
        _file(cur, tracks[n], f"/music/{n}.flac")
        prints[f"/music/{n}.flac"] = encode(noise(950, ord(n[0]) + 7 * i))
    return tracks


@pytest.fixture
def one_a_batch(monkeypatch):
    import device
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 1.0)


def test_a_track_renamed_under_the_instrument_pass_fails_alone(cur, prints, models, one_a_batch):
    """Probe P1: the canon renamed a queued track (ON UPDATE CASCADE) while
    the batch before it was tagged; its registration's insert named a track
    that was gone and ended the whole pass. Now it fails alone."""
    tracks = _three(cur, prints, fixed=True)
    models.sonic()
    renamed = str(uuid.uuid4())

    def the_canon_renames_b(call):
        if call == 1:
            cur.execute("UPDATE tracks SET id = %s WHERE id = %s", (renamed, tracks["b"]))
    models.tagger.on_tag = the_canon_renames_b
    stats = models.instruments()
    assert (stats["success"], stats["failed"]) == (2, 1)
    assert "instruments" in _records(cur, tracks["c"])


def test_a_registration_that_raises_fails_its_track_alone_in_both_passes(cur, prints, models,
                                                                        monkeypatch, one_a_batch):
    """Probe P1b: the same error for one track — the sonic pass counted it
    failed and went on, the instrument pass ended."""
    tracks = _three(cur, prints, fixed=True)
    real = provenance.get_or_create_local

    def flaky(db, track_id, *a, **kw):
        if str(track_id) == tracks["b"]:
            raise RuntimeError("the analysis source of the track changed under two registrations")
        return real(db, track_id, *a, **kw)
    monkeypatch.setattr(provenance, "get_or_create_local", flaky)
    sonic = models.sonic()
    assert (sonic["success"], sonic["failed"]) == (2, 1)
    stats = models.instruments()
    assert (stats["success"], stats["failed"]) == (2, 1)
    assert [n for n in tracks if "instruments" in _records(cur, tracks[n])] == ["a", "c"]


def test_an_audio_half_that_failed_is_no_success_of_the_run(monkeypatch):
    monkeypatch.chdir(BACKEND)
    import main
    import track_enrichment
    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment", lambda **kw: {
        "gpu": {"error": "ForeignKeyViolation"}, "text_embeddings": {"success": 2}})
    monkeypatch.setattr(main, "_notify_library_subs_safe", lambda: None)
    monkeypatch.setattr(main, "_enrich_state", {**main._enrich_state, "running": True})
    main._enrich_worker(None, True)
    assert main._enrich_state["result"]["success"] is False
    assert "not finished: audio analysis failed" in main._enrich_state["progress"]


def test_switched_off_under_way_the_instrument_pass_ends_at_its_next_seam(cur, prints, models,
                                                                         run):
    """Probe P2: off after the first track, the run tagged the other two."""
    _three(cur, prints)

    def the_owner_switches_off(call):
        if call == 1:
            run.switch["on"] = False
    models.tagger.on_tag = the_owner_switches_off
    result = run.go()
    assert models.tagger.calls == 1 and result["gpu"]["instruments"]["success"] == 1


def test_switched_on_during_the_sonic_pass_the_run_recognises_instruments(cur, prints, models,
                                                                          run):
    _three(cur, prints)
    run.switch["on"] = False
    models.on_clap = lambda: run.switch.update(on=True)
    result = run.go()
    assert result["gpu"]["instruments"]["success"] == 3


def test_a_forced_instrument_pass_is_the_owners_whatever_the_switch_says(cur, prints, models, run):
    _three(cur, prints)
    run.switch["on"] = False
    result = run.go(force_instruments=True)
    assert result["gpu"]["instruments"]["success"] == 3


def test_a_legacy_mean_of_a_better_copy_is_replaced_once(cur, prints, models):
    """Probe P3: the CD's portrait of before 2026-07-05 (no segments), its
    file gone, a 24-bit copy elected: computed and refused on every run. A
    portrait without its segments outranks nothing."""
    track = _track(cur)
    cd = _source(cur, track, FP, bit_depth=16)
    _embedding(cur, track, cd, segments=False)
    _features(cur, track, cd)
    _file(cur, track, "/music/hr.flac", bit_depth=24)
    prints["/music/hr.flac"] = NEAR
    stats = models.sonic([uuid.UUID(track)])
    assert (stats["embeddings"], stats["features"]) == (1, 0)
    assert _queued(track)["embeddings"] is False
    cur.execute("SELECT count(*) FROM embedding_segments s JOIN embeddings e ON e.id = s.embedding_id "
                "WHERE e.track_id = %s", (track,))
    assert cur.fetchone() == (1,)
    assert models.sonic([uuid.UUID(track)])["processed"] == 0
    assert sum(1 for c in models.calls if c[0] == "CLAP") == 1


@pytest.mark.parametrize("switch", [False, True])
def test_a_stream_of_a_phantom_with_imported_segments_makes_its_features(cur, models, stream,
                                                                         switch):
    """Probe P4: after the records' cutover a phantom holds imported segments
    and no features; its stream — maybe its one full listen — made none.
    Per kind now: librosa alone, the tagger too with the switch on."""
    track = _track(cur)
    twin = _source(cur, track, NEAR, imported=True, duration=60)
    _embedding(cur, track, twin)
    stream.switch["on"] = switch
    stream.run(track)
    records = _records(cur, track)
    assert records["embeddings"] == twin
    assert "features" in records and records["features"] != twin
    assert ("CLAP", None) not in models.calls
    assert models.tagger.calls == int(switch) and ("instruments" in records) is switch


def test_a_stream_of_a_phantom_with_a_legacy_mean_makes_its_segments(cur, models, stream):
    track = _track(cur)
    own = _source(cur, track, NEAR, provider="lossless-test", duration=60)
    eid = _embedding(cur, track, own, segments=False)
    _features(cur, track, own)
    stream.switch["on"] = False
    stream.run(track)
    cur.execute("SELECT count(*) FROM embedding_segments WHERE embedding_id = %s", (eid,))
    assert cur.fetchone() == (1,) and ("librosa", None) not in models.calls


def test_a_give_way_takes_only_the_new_files_and_tries_nothing_twice(cur, prints, models, run,
                                                                     monkeypatch):
    """Probe P6: every give-way read the whole sonic queue again, and the
    resumed instrument pass the whole instrument queue: three files no
    fingerprint addresses were fingerprinted 5-6 times in one run."""
    for n in ("a", "b"):
        _file(cur, _track(cur, n), f"/music/{n}.flac")
        prints[f"/music/{n}.flac"] = encode(noise(950, ord(n)))
    for n in ("x1", "x2", "x3"):
        _file(cur, _track(cur, n), f"/music/{n}.flac")
    asked = []
    real = provenance.chromaprint_file
    monkeypatch.setattr(provenance, "chromaprint_file",
                        lambda path, *a: (asked.append(path.rsplit("/", 1)[-1]), real(path, *a))[1])

    def a_scan_adds_files(call):
        if call in (1, 2):
            prints[f"/music/n{call}.flac"] = encode(noise(950, 100 + call))
            _file(cur, _track(cur, f"n{call}"), f"/music/n{call}.flac")
    models.tagger.on_tag = a_scan_adds_files
    result = run.go()
    assert {n: asked.count(f"{n}.flac") for n in ("x1", "x2", "x3")} == {"x1": 2, "x2": 2, "x3": 2}
    assert result["gpu"]["instruments"]["success"] == 4
    assert sorted(d for d in _decodes(models) if d[0] == "sonic") == [
        ("sonic", n) for n in ("a.flac", "b.flac", "n1.flac", "n2.flac")]


def test_the_give_way_asks_only_within_the_runs_scope(cur):
    """A run scoped to some tracks gives way to new files of those alone."""
    mine, analysed = _track(cur), _track(cur)
    _file(cur, _track(cur), "/music/elsewhere.flac")         # a new file outside the scope
    mf = _file(cur, analysed, "/music/a.flac")
    _sonic(cur, analysed, _source(cur, analysed, FP, media_file=mf))
    with database.get_db_context() as db:
        assert embeddings.sonic_work_since(db, 0)
        assert not embeddings.sonic_work_since(db, 0, [uuid.UUID(mine), uuid.UUID(analysed)])
    _file(cur, mine, "/music/b.flac")
    with database.get_db_context() as db:
        assert embeddings.sonic_work_since(db, 0, [uuid.UUID(mine), uuid.UUID(analysed)])


def test_the_paces_leave_out_the_seams_waits_and_the_tagger_load(cur, prints, models, one_a_batch):
    """Probe P7: three one-second seam waits gave the sonic pace 3 s of no
    work; the instrument pace must not take the tagger's load either."""
    _three(cur, prints)

    def a_stream_goes_first():
        time.sleep(1.0)
        return False
    models.tagger_load_seconds = 1.0
    models.sonic(cancel_flag=a_stream_goes_first)
    models.instruments(cancel_flag=a_stream_goes_first)
    cur.execute("SELECT pass::text, batches, wall_seconds FROM analysis_pace")
    rows = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    assert rows["sonic"][0] == 3 and rows["sonic"][1] < 0.5
    assert rows["instruments"][0] == 3 and rows["instruments"][1] < 0.5


def test_a_model_given_back_at_a_seam_is_loaded_again_out_of_the_paces(cur, prints, models,
                                                                        one_a_batch):
    """MODELS-RUN-1 D3: a wait for the music gave CLAP and the pair back; the
    batch after it loads them again, and that load is no part of its pace."""
    _three(cur, prints)
    models.clap_load_seconds = models.tagger_load_seconds = 1.0

    def given_back():
        models.loaded.clear()
        return False
    models.sonic(cancel_flag=given_back)
    models.instruments(cancel_flag=given_back)
    # CLAP and the pair by each batch (never at the pass's start: RELEASE-READ-1 L2)
    assert [c for c in models.calls if c[0] == "load"] == [("load", "CLAP")] * 3 + [
        ("load", "AST+PaSST")] * 3
    cur.execute("SELECT pass::text, batches, wall_seconds FROM analysis_pace")
    rows = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    assert rows["sonic"][0] == 3 and rows["sonic"][1] < 0.5
    assert rows["instruments"][0] == 3 and rows["instruments"][1] < 0.5


def test_a_sonic_pass_begun_while_hqplayer_plays_loads_clap_only_after_the_stop(
        cur, prints, models, one_a_batch):
    """RELEASE-READ-1 L2: a person's run started during the music loads CLAP
    at its first batch, after the seam's wait — never at the pass's start,
    only to give it back at that wait."""
    from desktop.p2p import load_meter
    _three(cur, prints)
    at_the_wait = []

    def the_music(held):
        if held:
            at_the_wait.append([c for c in models.calls if c[0] == "load"])
            load_meter.listening.set(False)

    def seam():
        load_meter.listening.hold(on_wait=the_music)
        return False
    load_meter.listening.set(True)
    try:
        models.sonic(cancel_flag=seam)
    finally:
        load_meter.listening.set(False)
    assert at_the_wait == [[]]
    assert [c for c in models.calls if c[0] == "load"] == [("load", "CLAP")]


def test_the_sonic_passs_batches_leave_room_for_clap_while_it_is_to_load(cur, prints, models,
                                                                       monkeypatch):
    """CLAP loads at the first batch that embeds (RELEASE-READ-1 L2), after the
    batches are cut: their audio budget leaves room for it while it is to
    load, as the instrument pass's does for the tagger (PASSES-FIXES-1 round
    2's M1)."""
    import device
    asked = []
    real = device.audio_batch_budget_seconds
    monkeypatch.setattr(device, "audio_batch_budget_seconds",
                        lambda reserve_gb=0.0: asked.append(reserve_gb) or real(reserve_gb))
    resident = {"clap": False}
    monkeypatch.setattr(analysis_pace, "resident", lambda model: resident.get(model, False))
    _three(cur, prints)
    models.sonic()
    assert asked == [analysis_pace.model_gb("clap")]
    asked.clear()
    track = _track(cur)
    _file(cur, track, "/music/x.flac")
    prints["/music/x.flac"] = FP
    resident["clap"] = True
    models.sonic([uuid.UUID(track)])
    assert asked == [0.0]                       # loaded: nothing to leave room for
    asked.clear()
    # queued for its features alone, it may owe its embedding once registered
    resident["clap"] = False
    track, _ = _heard_elsewhere(cur, prints, "received")
    cur.execute("DELETE FROM audio_features WHERE track_id = %s", (track,))
    assert models.sonic([uuid.UUID(track)])["embeddings"] == 1
    assert asked == [analysis_pace.model_gb("clap")]


def test_the_batch_decoded_ahead_is_dropped_at_the_musics_wait_and_decoded_again(
        cur, prints, models, one_a_batch, monkeypatch):
    """MODELS-RUN-1 Q2: the sonic pass decodes the next batch while the
    accelerator works; a wait for the music at the seam gives that decode back
    with the models, and it is decoded again after the wait — registered
    once, and no pace of its own (its decode overlapped nothing)."""
    from desktop.p2p import load_meter
    _three(cur, prints, fixed=True)
    registered = []
    real = provenance.get_or_create_local
    monkeypatch.setattr(provenance, "get_or_create_local",
                        lambda db, track, *a: registered.append(track) or real(db, track, *a))
    seams, arrays, at_the_wait = [], {}, []
    decode = embeddings.AudioEmbeddingGenerator._load_audio

    def load(self, *args):
        audio = decode(self, *args).copy()           # an array of each decode's own
        name = next(a for a in args if isinstance(a, str)).rsplit("/", 1)[-1]
        arrays.setdefault(name, []).append(weakref.ref(audio))
        return audio
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", load)

    def the_music(held):
        if held:
            gc.collect()
            at_the_wait.append([r() is None for r in arrays["a.flac"]])
            load_meter.listening.set(False)          # ...and stops once the wait has begun

    def the_run_seam():
        seams.append(True)
        if len(seams) == 2:          # b decoded ahead: HQPlayer starts here
            assert _until(lambda: ("sonic decode", "b.flac") in models.calls)
            load_meter.listening.set(True)
        load_meter.listening.hold(on_wait=the_music)
        return False
    try:
        stats = models.sonic(cancel_flag=the_run_seam)
    finally:
        load_meter.listening.set(False)
    assert stats["success"] == 3
    assert _decodes(models) == [("sonic", "a.flac"), ("sonic", "b.flac"), ("sonic", "b.flac"),
                                ("sonic", "c.flac")]
    assert len(registered) == len(set(registered)) == 3
    assert at_the_wait == [[True]]                  # the batch before it held through no wait
    cur.execute("SELECT batches FROM analysis_pace WHERE pass = 'sonic'")
    assert cur.fetchone() == (2,)


def test_a_batch_of_features_alone_is_no_sonic_pace(cur, prints, models):
    track = _track(cur)
    mf = _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    _embedding(cur, track, _source(cur, track, FP, media_file=mf))
    assert models.sonic([uuid.UUID(track)])["features"] == 1
    cur.execute("SELECT count(*) FROM analysis_pace")
    assert cur.fetchone() == (0,)


def test_the_first_seam_of_the_sonic_pass_holds_no_open_write(cur, prints, models, one_a_batch):
    """A seam may wait for another pass, which may write the same rows: the
    first batch's registrations are committed before it."""
    _three(cur, prints)
    seen = []

    def seam():
        cur.execute("SELECT count(*) FROM analysis_sources")
        seen.append(cur.fetchone()[0])
        return False
    models.sonic(cancel_flag=seam)
    assert seen[0] == 1


def test_no_track_waits_for_the_batch_that_registered_the_next_one(cur, prints, models, one_a_batch):
    """B-625: the batch ahead is registered while the one before it is still
    to be embedded; its rows were held until that was written, and a re-read's
    save, a listen or a scan of its track waited behind them."""
    tracks = _three(cur, prints, fixed=True)
    met = []

    def the_accelerator_works():
        ahead = [t for t in sorted(tracks.values()) if "features" not in _records(cur, t)][1:2]
        for track in ahead:
            cur.execute("SELECT count(*) FROM analysis_sources WHERE track_id = %s", (track,))
            registered = cur.fetchone()[0]
            cur.execute("SELECT id FROM tracks WHERE id = %s FOR UPDATE SKIP LOCKED", (track,))
            met.append((registered, cur.fetchone() is not None))
    models.on_clap = the_accelerator_works
    assert models.sonic()["success"] == 3
    assert met == [(1, True), (1, True)]


def test_the_running_mean_forgets_the_machine_it_was(cur, machine):
    with database.get_db_context() as db:
        analysis_pace._machine = lambda: ("cuda", 16, 16)
        analysis_pace.record(db, analysis_pace.SONIC, 36000.0, 360000.0)     # 6 s a minute
        for _ in range(30):
            analysis_pace.record(db, analysis_pace.SONIC, 60.0, 3600.0)      # 1 s a minute
        assert analysis_pace.pace(db, analysis_pace.SONIC) < 1.5


@pytest.mark.parametrize("threads,ratio", [
    (1, 8.5), (2, 8.5), (4, 8.5 - (8.5 - 2.66) / 3), (8, 8.5 - 2 * (8.5 - 2.66) / 3),
    (16, 2.66), (64, 2.66),
])
def test_the_cpu_ratio_follows_the_taggers_threads(no_model, machine, threads, ratio):
    analysis_pace._tagger_threads = lambda: threads
    assert analysis_pace.tagger_to_sonic("cpu") == pytest.approx(ratio)
    assert analysis_pace.tagger_to_sonic("cuda") == analysis_pace.CUDA_RATIO
    assert analysis_pace.tagger_to_sonic("mps") is None


def test_the_tagger_threads_are_the_profiles(monkeypatch):
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite", cores=4))
    assert analysis_pace._tagger_threads() == 2                # the Pi: the 8.5 point
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite", cores=32))
    assert analysis_pace._tagger_threads() == 16


@pytest.mark.parametrize("device,memory,reserve,minutes", [
    ("cuda", 4.0, 0.0, 5),            # a lite card: the budget's floor
    ("mps", 5.3, 0.0, 5),             # an 8 GB Mac's working set: the floor
    ("cuda", 8.0, 0.0, (8.0 * 0.85 - 4.0) / 0.12),
    ("cuda", 8.0, 2.0, (8.0 * 0.85 - 4.0 - 2.0) / 0.12),
])
def test_the_batch_budget_on_small_devices_and_with_the_tagger_to_come(monkeypatch, device, memory,
                                                                      reserve, minutes):
    import device as device_module
    monkeypatch.delenv("SAUTIUM_AUDIO_BUDGET_MIN", raising=False)
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", str(memory))
    monkeypatch.setattr(device_module, "get_device", lambda: device)
    assert device_module.audio_batch_budget_seconds(reserve_gb=reserve) == int(minutes * 60)


def test_the_switch_is_refused_without_the_ml_stack(cur, monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite", ml=False))
    with pytest.raises(HTTPException) as refused:
        settings_router.set_instruments(settings_router.InstrumentsReq(enabled=True))
    assert refused.value.status_code == 400
    cur.execute("SELECT count(*) FROM user_settings WHERE key = 'enrichment.instruments'")
    assert cur.fetchone() == (0,)


def test_an_estimate_that_fails_leaves_the_library_screen_standing(cur, monkeypatch):
    def broken(db, reanalyze):
        raise RuntimeError("the estimate's query failed")
    monkeypatch.setattr(analysis_pace, "estimate", broken)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("full"))
    state = settings_router._instruments_state()
    assert state["enabled"] is True and state["tracks"] is None and state["seconds"] is None


# -- Review round 2 -------------------------------------------------------------

def _analysed(cur, prints, n):
    """`n` owned tracks whose sonic records are complete and whose
    instruments are none."""
    for i in range(n):
        t = _track(cur, f"t{i}")
        mf = _file(cur, t, f"/music/t{i}.flac")
        fp = encode(noise(950, 500 + i))
        prints[f"/music/t{i}.flac"] = fp
        _sonic(cur, t, _source(cur, t, fp, media_file=mf))


def test_with_the_sonic_pass_skipped_and_the_switch_off_the_run_takes_no_lane(
        cur, prints, models, run, monkeypatch):
    import device
    taken = []
    real = device.heavy_pass
    monkeypatch.setattr(device, "heavy_pass", lambda name, **kw: (taken.append(name), real(name, **kw))[1])
    _analysed(cur, prints, 2)
    run.switch["on"] = False
    run.go(skip_sonic=True)
    assert "the analysis run's audio half" not in taken


def test_a_timed_run_never_gives_way(cur, prints, models, run):
    _three(cur, prints)
    prints["/music/late.flac"] = encode(noise(950, 999))

    def a_scan_adds_a_file(call):
        if call == 1:
            _file(cur, _track(cur, "late"), "/music/late.flac")
    models.tagger.on_tag = a_scan_adds_a_file
    run.go(max_duration_seconds=3600)
    assert ("sonic", "late.flac") not in _decodes(models)


@pytest.fixture
def one_batch(monkeypatch):
    import device
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 100000.0)


@pytest.mark.parametrize("which", ["sonic", "instruments"])
def test_a_batch_whose_decode_failed_records_no_pace(cur, prints, models, which, one_batch):
    _three(cur, prints)
    if which == "instruments":
        models.sonic()
        cur.execute("DELETE FROM analysis_pace")
    models.unreadable.add("b.flac")
    stats = getattr(models, which)()
    assert stats["failed"] == 1 and stats["success"] == 2
    cur.execute("SELECT count(*) FROM analysis_pace")
    assert cur.fetchone() == (0,)


def test_a_batch_whose_tagging_failed_records_no_instruments_pace(cur, prints, models, one_batch):
    _three(cur, prints)
    models.sonic()
    cur.execute("DELETE FROM analysis_pace")

    def the_second_fails(call):
        if call == 2:
            raise RuntimeError("the tagger failed on this track")
    models.tagger.on_tag = the_second_fails
    stats = models.instruments()
    assert (stats["success"], stats["failed"]) == (2, 1)
    cur.execute("SELECT count(*) FROM analysis_pace")
    assert cur.fetchone() == (0,)


def test_a_failed_forward_fails_its_track_alone(cur, prints, models, one_a_batch):
    """A CLAP forward that answers None (it failed, or the track's windows do
    not fit where one window does: embeddings._generate_batch_embeddings):
    that track fails, its features stand, the others go on, and its batch is
    no pace."""
    tracks = _three(cur, prints, fixed=True)
    models.clap_fails.add(2)
    stats = models.sonic()
    assert (stats["success"], stats["embeddings"], stats["features"]) == (3, 2, 3)
    assert "embeddings" not in _records(cur, tracks["b"])
    cur.execute("SELECT batches FROM analysis_pace WHERE pass = 'sonic'")
    assert cur.fetchone() == (2,)


@pytest.mark.parametrize("batches", ["one a batch", "one batch"])
def test_a_full_device_stops_the_sonic_pass_at_its_track(cur, prints, models, monkeypatch,
                                                        batches):
    """B-17: the second track's forward finds the device full. The pass
    stops there: that track and the one after it keep nothing, their
    features neither, and are the next pass's; what came before is saved and
    sealed, the stopped batch is no pace, and the pass says why."""
    import device
    monkeypatch.setattr(device, "audio_batch_budget_seconds",
                        lambda **kw: 1.0 if batches == "one a batch" else 100000.0)
    tracks = _three(cur, prints, fixed=True)
    models.clap_full.add(2)
    stats = models.sonic()
    assert "out of memory" in stats["stopped"]
    assert (stats["processed"], stats["success"], stats["failed"], stats["embeddings"]) == (
        1, 1, 0, 1)
    # a batch's tracks are worked in the order their decodes end: one of three
    saved = [n for n in tracks if _records(cur, tracks[n])]
    assert (saved == ["a"]) if batches == "one a batch" else (len(saved) == 1)
    assert models.wakes == ["sonic pass"]
    cur.execute("SELECT coalesce(sum(batches), 0) FROM analysis_pace WHERE pass = 'sonic'")
    assert cur.fetchone() == ((1,) if batches == "one a batch" else (0,))
    again = models.sonic()
    assert "stopped" not in again and again["success"] == 2
    assert all(set(_records(cur, t)) == {"embeddings", "features"} for t in tracks.values())


def test_a_pass_stopped_with_a_batch_decoding_ahead_ends(cur, prints, models, monkeypatch):
    """The lab's full run of 2026-12-05 (al1-full): the stop at the first
    batch's forward found the next batch decoding ahead — one track begun,
    one waiting in the I/O pool — and the pools' shutdown cancelled the
    waiting one under _load_batch's as_completed, which never hears of a
    future cancelled so: the pass never ended. The decode ahead now ends by
    its own abandon before the pools do."""
    import threading
    import device
    import hardware_profile
    monkeypatch.setattr(hardware_profile.HardwareProfile, "io_workers", property(lambda self: 1))
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 300.0)
    for i, (n, seconds) in enumerate((("a", 400), ("b", 100), ("c", 100)), 1):
        track = f"00000000-0000-4000-8000-00000000000{i}"
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, n))
        _file(cur, track, f"/music/{n}.flac", duration=seconds)
        prints[f"/music/{n}.flac"] = encode(noise(950, ord(n) + 7 * i))
    models.decode_seconds = 0.5
    models.clap_full.add(1)
    # The stop comes once the batch ahead is under way, and b's decode ends
    # only once the pass leaving has abandoned the rest: on a loaded lab the
    # forward stopped the pass before the I/O pool's thread began b, or b's
    # decode outlasted nothing and c began
    began, leaving = threading.Event(), threading.Event()
    load = embeddings.AudioEmbeddingGenerator._load_audio

    def loading(self, *args):
        if any(isinstance(a, str) and a.endswith("/b.flac") for a in args):
            began.set()
            leaving.wait(30)
        return load(self, *args)

    class Pool(embeddings.ThreadPoolExecutor):
        def shutdown(self, *args, **kw):
            leaving.set()                 # the pass's finally: after the abandon, before the wait for b
            super().shutdown(*args, **kw)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", loading)
    monkeypatch.setattr(embeddings, "ThreadPoolExecutor", Pool)
    models.on_clap = lambda: began.wait(30)
    ended = []
    worker = threading.Thread(target=lambda: ended.append(models.sonic()), daemon=True)
    worker.start()
    worker.join(30)
    assert ended and "out of memory" in ended[0]["stopped"]
    assert ("sonic decode", "b.flac") in models.calls          # the batch ahead was under way
    assert ("sonic decode", "c.flac") not in models.calls      # and what had not begun did not


class _Clap:
    """CLAP's processor and model on a device with room for `room` windows
    a forward, where a window of `too_big` (its first sample) fits in no
    forward; `error` raised by every forward instead, when it is set."""

    def __init__(self, room, too_big=float("nan"), error=None):
        import torch
        self.room, self.too_big, self.error, self.batches = room, too_big, error, []
        self.dtype = torch.float32

    def __call__(self, audio, **kw):
        import torch
        return {"input_features": torch.tensor([[float(w[0])] for w in audio])}

    def get_audio_features(self, input_features):
        import torch
        self.batches.append(len(input_features))
        if self.error is not None:
            raise self.error
        if len(input_features) > self.room or (input_features == self.too_big).any():
            raise torch.cuda.OutOfMemoryError("CUDA out of memory. Tried to allocate 96.00 MiB")
        return input_features.repeat(1, 512) + 1.0


@pytest.mark.parametrize("room, too_big, outcome", [
    (24, float("nan"), "one forward"), (4, float("nan"), "one window a forward"),
    (4, 0.5, "the track fails alone"), (0, float("nan"), "a full device")])
def test_a_forward_out_of_memory_goes_one_window_at_a_time_before_the_device_is_full(
        monkeypatch, room, too_big, outcome):
    """B-17, as the text encoder (C1B1(k)): a track's twelve windows that do
    not fit go one at a time, the same vectors; a window that does not fit
    alone is asked again as one window of silence — that fitting, the track
    fails alone (None); not fitting, the device is full."""
    clap = _Clap(room, too_big)
    generator = embeddings.AudioEmbeddingGenerator(model_name="clap", device="cpu")
    monkeypatch.setattr(generator, "clap", lambda: (clap, clap))
    windows = [np.full(48000 * 10, 0.5 if i == 2 else 0.0, dtype=np.float32) for i in range(12)]
    if outcome == "a full device":
        with pytest.raises(embeddings.DeviceFull, match="CLAP out of memory on cpu: CUDA out of"):
            generator._generate_batch_embeddings(windows)
        assert clap.batches == [12, 1, 1]
        return
    vectors = generator._generate_batch_embeddings(windows)
    if outcome == "the track fails alone":
        assert vectors is None and clap.batches == [12, 1, 1, 1, 1]
        return
    assert vectors.shape == (12, 512)
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0)
    assert clap.batches == [12] + ([1] * 12 if outcome == "one window a forward" else [])


def test_a_forward_that_fails_otherwise_is_tried_once(monkeypatch):
    clap = _Clap(24, error=ValueError("the processor broke"))
    generator = embeddings.AudioEmbeddingGenerator(model_name="clap", device="cpu")
    monkeypatch.setattr(generator, "clap", lambda: (clap, clap))
    assert generator._generate_batch_embeddings([np.zeros(48000 * 10, dtype=np.float32)] * 3) is None
    assert clap.batches == [3]


@pytest.mark.parametrize("refused", [{2}, {2, 3}, {2, 3, 4}],
                         ids=["one window a forward fits", "one track too big", "a full device"])
def test_the_instrument_pass_stops_only_where_one_window_does_not_fit(cur, prints, models,
                                                                     one_a_batch, refused):
    """B-17: the second track's tagging runs out of the device's memory; it
    is tagged again one window a forward, and where that does not fit either,
    one window of silence is tagged alone. Then: tagged all the same; or the
    second fails alone and the third is tagged; or, that not fitting either,
    the pass stops there — the second and third tracks are the next pass's."""
    tracks = _three(cur, prints, fixed=True)
    models.sonic()

    def out_of_memory(call):
        if call in refused:
            raise RuntimeError("MPS backend out of memory (MPS allocated: 17.95 GB)")
    models.tagger.on_tag = out_of_memory
    stats = models.instruments()
    tagged = [n for n in tracks if "instruments" in _records(cur, tracks[n])]
    whole, one_a_forward, silence = (20.0, 12), (20.0, 1), (10.0, 1)
    if len(refused) == 1:
        assert "stopped" not in stats
        assert (stats["success"], stats["failed"], tagged) == (3, 0, ["a", "b", "c"])
        assert models.tagger.forwards == [whole, whole, one_a_forward, whole]
    elif len(refused) == 2:
        assert "stopped" not in stats
        assert (stats["success"], stats["failed"], tagged) == (2, 1, ["a", "c"])
        assert models.tagger.forwards == [whole, whole, one_a_forward, silence, whole]
    else:
        assert "MPS backend out of memory" in stats["stopped"]
        assert (stats["processed"], stats["success"], stats["failed"], tagged) == (1, 1, 0, ["a"])
        assert models.tagger.forwards == [whole, whole, one_a_forward, silence]
        models.tagger.on_tag = None
        again = models.instruments()
        assert "stopped" not in again and again["success"] == 2


def test_a_sonic_pass_the_device_stopped_leaves_the_instruments_for_the_next_run(
        cur, prints, models, run):
    """The order rule: the sonic pass of any track goes before the
    instruments of any track, so a sonic pass a full device stopped ends the
    audio half."""
    _three(cur, prints, fixed=True)
    models.clap_full.add(2)
    result = run.go()
    assert "out of memory" in result["gpu"]["sonic"]["stopped"]
    assert "instruments" not in result["gpu"]
    assert not [d for d in _decodes(models) if d[0] == "instrument"]


@pytest.mark.parametrize("part", ["sonic", "instruments"])
def test_an_audio_pass_the_device_stopped_is_said_beside_the_text_passes(monkeypatch, part):
    monkeypatch.chdir(BACKEND)
    import main
    import track_enrichment
    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment", lambda **kw: {
        "gpu": {"sonic": {"success": 3}, part: {"success": 1, "stopped": "out of memory on mps"}},
        "text_embeddings": {"success": 2, "stopped": "out of memory on mps"}})
    monkeypatch.setattr(main, "_notify_library_subs_safe", lambda: None)
    monkeypatch.setattr(main, "_enrich_state", {**main._enrich_state, "running": True})
    main._enrich_worker(None, True)
    assert main._enrich_state["result"]["success"] is False
    assert main._enrich_state["progress"].endswith(
        f"not finished: {part} stopped (out of memory), text stopped (out of memory)")


def test_the_sonic_pace_keeps_the_decode_under_way_beside_a_seam(cur, prints, models, one_a_batch):
    """Round 2: subtracting a seam's whole wait also took out the batch's
    decode, under way beside it in the prefetch."""
    _three(cur, prints)
    models.decode_seconds = 0.6

    def a_stream_goes_first():
        time.sleep(0.6)
        return False
    models.sonic(cancel_flag=a_stream_goes_first)
    cur.execute("SELECT batches, wall_seconds FROM analysis_pace WHERE pass = 'sonic'")
    batches, wall = cur.fetchone()
    assert batches == 3 and wall > 1.2


def test_a_stream_making_features_alone_loads_no_clap(cur, models, stream):
    track = _track(cur)
    _embedding(cur, track, _source(cur, track, NEAR, imported=True, duration=60))
    stream.switch["on"] = False
    stream.run(track)
    assert stream.loads == [(False, False)]
    assert "features" in _records(cur, track)


# -- The longest track this machine can hold -------------------------------------

def test_a_track_longer_than_this_machine_holds_is_left_out_and_counted(cur, prints, models,
                                                                       monkeypatch):
    """Round 2's R2.H1: the decode and its resample grow with a track's
    length, so past what this machine holds now a track is in no queue — by
    its known duration, never decoded — and counted; nothing is deleted."""
    short, long_ = _track(cur, "short"), _track(cur, "long")
    _file(cur, short, "/music/short.flac", duration=120)
    _file(cur, long_, "/music/long.flac", duration=2700)
    prints.update({"/music/short.flac": FP, "/music/long.flac": OTHER})
    monkeypatch.setattr(analysis_pace, "longest_track_seconds", lambda kinds, available=None: 600.0)
    sonic = models.sonic()
    assert (sonic["success"], sonic["too_long"]) == (1, 1)
    instruments = models.instruments()
    assert (instruments["success"], instruments["too_long"]) == (1, 1)
    assert [c for c in models.calls if c[1] == "long.flac"] == []
    with database.get_db_context() as db:
        e = analysis_pace.estimate(db, reanalyze=False)
    assert (e["tracks"], e["waiting"]["tracks"]) == (0, 1)


def _room(available, reserve, forward):
    return (available * 0.85 - reserve) * 1e3 / 1.048576 - 96 - forward


@pytest.mark.parametrize("name,available,resident,kind,minutes", [
    # CLAP's weights, mapped, are among what Linux says is available
    ("lite", 8.0, {"clap", "text"}, "sonic", _room(8.0, 0.6, 620) / 22.0),
    # the tagger still to load; the text encoder, not the pass's, is no matter
    ("lite", 6.0, {"clap"}, "instruments", _room(6.0, 1.0, 1800) / 30.0),
    # nor the translator, which standard loads lazily
    ("standard", 10.0, set(), "sonic", _room(10.0, 0.8, 620) / 22.0),
    ("lite", 1.0, {"clap", "tagger", "text"}, "instruments", 0.0),     # no room: no track
    # the re-read loads no model and reserves for none
    ("standard", 1.0, set(), "features", _room(1.0, 0.0, 0) / 22.0),
])
def test_the_longest_track_follows_what_is_available(monkeypatch, name, available, resident,
                                                     kind, minutes):
    monkeypatch.setattr(analysis_pace.sys, "platform", "linux")
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile(name))
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: available)
    monkeypatch.setattr(analysis_pace, "resident", lambda model: model in resident)
    assert analysis_pace.longest_track_seconds([kind]) == pytest.approx(max(0.0, minutes) * 60)
    both = analysis_pace.longest_track_seconds([analysis_pace.SONIC, analysis_pace.INSTRUMENTS])
    assert both <= analysis_pace.longest_track_seconds([analysis_pace.INSTRUMENTS])


def test_a_containers_limit_bounds_what_is_available(monkeypatch, tmp_path):
    from desktop import machine_tier
    (tmp_path / "memory.max").write_text("4294967296\n")
    (tmp_path / "memory.current").write_text("3221225472\n")
    (tmp_path / "memory.stat").write_text("anon 1\ninactive_file 673741824\nactive_file 400000000\n")
    (tmp_path / "membership").write_text("0::/\n")
    monkeypatch.setattr(machine_tier, "CGROUP_ROOT", str(tmp_path))
    monkeypatch.setattr(machine_tier, "CGROUP_MEMBERSHIP", str(tmp_path / "membership"))
    assert analysis_pace._cgroup_room_bytes() == 2 * 1073741824     # the dropped cache is room
    assert analysis_pace.available_memory_gb() <= 2 * 1073741824 / 1e9
    (tmp_path / "memory.max").write_text("max\n")
    assert analysis_pace._cgroup_room_bytes() is None


def test_the_room_is_read_where_the_tightest_limit_is_set(monkeypatch, tmp_path):
    """A limit one group up (a slice's) is the limit, and the use counted
    against it is that group's — not the process's own leaf."""
    from desktop import machine_tier
    (tmp_path / "s" / "leaf").mkdir(parents=True)
    (tmp_path / "s" / "leaf" / "memory.max").write_text("max\n")
    (tmp_path / "s" / "leaf" / "memory.current").write_text("1\n")
    (tmp_path / "s" / "memory.max").write_text("4294967296\n")
    (tmp_path / "s" / "memory.current").write_text("1073741824\n")
    (tmp_path / "s" / "memory.stat").write_text("inactive_file 0\n")
    (tmp_path / "membership").write_text("0::/s/leaf\n")
    monkeypatch.setattr(machine_tier, "CGROUP_ROOT", str(tmp_path))
    monkeypatch.setattr(machine_tier, "CGROUP_MEMBERSHIP", str(tmp_path / "membership"))
    assert analysis_pace._cgroup_room_bytes() == 3 * 1073741824


def _flac(seconds, rate, subtype, channels=2) -> bytes:
    import io
    import soundfile
    out = io.BytesIO()
    soundfile.write(out, np.zeros((int(seconds * rate), channels), dtype=np.float32), rate,
                    subtype=subtype, format="FLAC")
    return out.getvalue()


@pytest.mark.parametrize("data,length,decoded", [
    (b"stream", 20 * 60, True),
    (b"stream", 25 * 60, False),
    (None, 90 * 60, True),              # a 10 s header over a catalogue length that lies
])
def test_a_stream_longer_than_this_machine_holds_is_not_analysed(cur, models, stream, monkeypatch,
                                                                 data, length, decoded):
    """Round 3's R3.L8: at 1.2 GB the bound was 0 and the test passed
    whatever the bound said. At 2 GB, nothing taken for a model, the sonic
    pass has room for 905 MiB; a stream whose header cannot be read counts as
    stereo at 48 kHz, 43.9 MiB a minute: 20 minutes fit, 25 do not."""
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 2.0)
    monkeypatch.setattr(analysis_pace, "reserve_gb", lambda kinds: 0.0)
    track = _track(cur)
    stream.switch["on"] = False
    stream.run(track, lengths=(float(length),), data=data or _flac(10, 44100, "PCM_16"))
    assert (("stream decode", None) in models.calls) is decoded


def test_the_guidance_trail_leaves_out_a_track_past_reach(cur, monkeypatch):
    monkeypatch.chdir(BACKEND)
    import main  # noqa: F401
    track = _track(cur)
    _file(cur, track, "/music/a.flac", duration=7200)
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)
    assert settings_router._analysis_pending() is True
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 1.5)
    assert settings_router._analysis_pending() is False


def test_the_screens_lines_do_not_come_and_go_with_every_reading(cur, models, monkeypatch):
    """The page asks at every library event, several a second while a pass
    drains: by a bound, the line under Features and the trail's mark
    followed each reading of an idle machine's memory."""
    monkeypatch.chdir(BACKEND)
    import main  # noqa: F401
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite"))
    monkeypatch.setattr(analysis_pace, "resident", lambda model: False)
    _file(cur, _track(cur), "/music/a.flac", duration=240)
    bound = analysis_pace.needed_gb([analysis_pace.SONIC], 240)

    def said(free):
        monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: free)
        return settings_router._memory_wait() is not None, settings_router._analysis_pending()
    assert [said(bound + d) for d in (0.05, -0.05, 0.1, -0.15)] == [(False, True)] * 4
    assert said(bound - 0.3) == (True, False)               # the memory did move
    assert [said(bound + d) for d in (-0.1, -0.07, -0.4)] == [(True, False)] * 3
    # a run's end says what it met, and the page after it says the same
    assert said(bound - 0.1) == (True, False)
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: bound + 0.01)
    with database.get_db_context() as db:
        assert analysis_pace.waiting(db, analysis_pace.SONIC, False, fresh=True)["tracks"] == 0
    assert said(bound - 0.1) == (False, True)


def test_the_cli_caps_torch_at_the_profiles_threads(monkeypatch):
    import torch
    capped = []
    monkeypatch.setattr(torch, "set_num_threads", capped.append)
    assert hardware_profile.cap_torch_threads(_profile("lite", cores=8)) == 4
    assert hardware_profile.cap_torch_threads(_profile("full", device="cuda")) is None
    assert capped == [4]


def test_enrich_tracks_says_and_exits_on_a_failed_audio_half(monkeypatch):
    from click.testing import CliRunner
    monkeypatch.chdir(BACKEND)
    import cli
    import track_enrichment
    monkeypatch.setattr(hardware_profile, "cap_torch_threads", lambda *a: None)
    monkeypatch.setattr(hardware_profile, "supply_from_kept", lambda: None)    # no node's database here
    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment",
                        lambda **kw: {"gpu": {"error": "ForeignKeyViolation"}})
    result = CliRunner().invoke(cli.cli, ["enrich-tracks", "--skip-lyrics"])
    assert result.exit_code == 1 and "The audio analysis failed" in result.output
    assert "complete!" not in result.output


def test_a_registration_failure_is_logged_with_its_traceback(cur, prints, models, monkeypatch,
                                                             caplog, one_a_batch):
    tracks = _three(cur, prints, fixed=True)
    real = provenance.get_or_create_local

    def flaky(db, track_id, *a, **kw):
        if str(track_id) == tracks["b"]:
            raise RuntimeError("two registrations")
        return real(db, track_id, *a, **kw)
    monkeypatch.setattr(provenance, "get_or_create_local", flaky)
    models.sonic()
    models.instruments()
    failed = [r for r in caplog.records if r.getMessage().startswith("Registration failed")]
    assert len(failed) == 2 and all(r.exc_info and r.levelname == "ERROR" for r in failed)


# -- Review round 3 ---------------------------------------------------------------

@pytest.mark.parametrize("rate,subtype,per_minute,measured", [
    (44100, "PCM_16", 41.27, 34.0),     # P4: 33-34 MiB a minute held
    (96000, "PCM_24", 76.91, 66.0),
])
def test_a_streams_need_is_its_own_decode_read_off_its_header(rate, subtype, per_minute,
                                                              measured):
    """Round 3, the reviewer's P4: a stream is decoded at its native rate and
    channels as float32 (librosa.load), 3x (CD) to 6x (hi-res) what a file's
    48 kHz mono decode holds; its header says how long it is whatever the
    catalogue says."""
    data = _flac(30, rate, subtype)
    fits, need, room = analysis_pace.stream_fits(data, (5400.0,), [analysis_pace.SONIC])
    bytes_mb = len(data) / 2 ** 20
    assert (need - bytes_mb) * 2 == pytest.approx(per_minute, abs=0.05)
    assert per_minute > measured
    _, unread, _ = analysis_pace.stream_fits(b"stream", (5400.0,), [analysis_pace.SONIC])
    # a header it cannot read: stereo at 48 kHz over the catalogue's 90 minutes
    assert unread == pytest.approx(len(b"stream") / 2 ** 20 + 5400 * 48000 * 16 / 2 ** 20)


def test_a_resident_model_is_not_reserved(monkeypatch):
    """Round 3, the reviewer's P3: each pass read "a model still to load" off
    its own fresh instance, so CLAP, resident since the first run, was
    reserved by every later one. Residency is the process-wide caches'."""
    import sys
    import clap_model
    import instrument_tagger
    monkeypatch.setattr(analysis_pace, "_machine", lambda: ("cpu", 4, 2))
    sonic, instruments = [analysis_pace.SONIC], [analysis_pace.INSTRUMENTS]
    monkeypatch.setattr(analysis_pace.sys, "platform", "win32")
    assert analysis_pace.reserve_gb(sonic) == pytest.approx(0.8)
    assert analysis_pace.reserve_gb(sonic + instruments) == pytest.approx(0.8 + 1.0)
    monkeypatch.setitem(clap_model._cache, ("clap", "cpu"), (None, None))
    assert analysis_pace.reserve_gb(sonic) == 0.0
    # Linux counts the pages of a mapped file as available: the weights are not
    monkeypatch.setattr(analysis_pace.sys, "platform", "linux")
    assert analysis_pace.reserve_gb(sonic) == pytest.approx(0.6)
    monkeypatch.setattr(analysis_pace, "_machine", lambda: ("cuda", 4, 2))
    assert analysis_pace.reserve_gb(sonic) == 0.0               # the card holds them
    monkeypatch.setattr(analysis_pace, "_machine", lambda: ("cpu", 4, 2))
    monkeypatch.setattr(analysis_pace.sys, "platform", "win32")
    assert analysis_pace.reserve_gb(instruments) == pytest.approx(1.0)
    monkeypatch.setitem(instrument_tagger._cache, "cpu", None)
    assert analysis_pace.reserve_gb(instruments) == 0.0
    monkeypatch.delitem(sys.modules, "instrument_tagger")      # never imported: nothing held
    assert not analysis_pace.resident("tagger")


@pytest.mark.parametrize("clap_resident", [True, False])
def test_with_clap_resident_a_small_machine_analyses_a_four_minute_track(
        cur, prints, models, monkeypatch, clap_resident):
    """The reviewer's P8: CLAP, resident, was reserved again by the pass's new
    instance and a 4-minute track left out. At 1.6 GB available: room for 7
    minutes with it resident, for none with it still to load."""
    import clap_model
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite"))
    if clap_resident:
        monkeypatch.setitem(clap_model._cache, ("clap", "cpu"), (None, None))
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 1.6)
    _file(cur, _track(cur, "a"), "/music/a.flac", duration=240)
    prints["/music/a.flac"] = FP
    stats = models.sonic()
    assert (stats["success"], stats["too_long"]) == ((1, 0) if clap_resident else (0, 1))


def _ten_songs(cur, prints, run, monkeypatch, free):
    """A node of lite's profile with `free` GB available, no model loaded and
    ten songs of 4 minutes; main, its run not started."""
    monkeypatch.chdir(BACKEND)
    import main
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite"))
    monkeypatch.setattr(analysis_pace, "resident", lambda model: False)
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: free)
    monkeypatch.setattr(main, "_notify_library_subs_safe", lambda: None)
    monkeypatch.setattr(main, "_enrich_state", {**main._enrich_state, "running": True})
    run.switch["on"] = False
    for i in range(10):
        prints[f"/music/s{i}.flac"] = encode(noise(950, 100 + i))
        _file(cur, _track(cur, f"song {i}"), f"/music/s{i}.flac", duration=240)
    return main


@pytest.mark.parametrize("free", [2.0, 2.5, 3.5, 4.5])
def test_a_computer_of_8_gb_analyses_its_ordinary_songs(cur, prints, models, run, monkeypatch, free):
    """H1 of PRECHECK-1: the pass set aside the text encoder's 2.1 GB beside
    its own model, and up to 4.5 GB free the bound was nothing — "Analyse
    library" analysed nothing and called it a success."""
    main = _ten_songs(cur, prints, run, monkeypatch, free)
    assert settings_router._analysis_pending() is True
    assert settings_router._memory_wait() is None
    main._enrich_worker(None, True)
    result = main._enrich_state["result"]
    assert result["success"] is True
    assert result["statistics"]["gpu"]["sonic"]["success"] == 10
    assert result["statistics"]["waiting"] == {}
    assert settings_router._analysis_pending() is False


def test_a_run_that_only_met_songs_past_its_memory_says_so_and_is_no_success(
        cur, prints, models, run, monkeypatch):
    main = _ten_songs(cur, prints, run, monkeypatch, 1.23)
    _file(cur, _track(cur, "a mix"), "/music/mix.flac", duration=4800)
    prints["/music/mix.flac"] = OTHER
    # the screen by the button, before any tap: what they need, what is free
    wait = settings_router._memory_wait()
    assert wait == {"tracks": 11, "needs_gb": [1.8, 4.0], "free_gb": 1.2}
    assert settings_router._analysis_pending() is False     # no tap would do anything
    main._enrich_worker(None, True)
    state = main._enrich_state
    assert state["result"]["success"] is False
    assert state["result"]["statistics"]["waiting"] == {"sonic": wait}
    assert ("sonic: 11 tracks wait for free memory: they need 1.8 to 4.0 GB, 1.2 GB is free now"
            in state["progress"])
    assert models.calls == []
    # what it needs is what it takes
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 2.0)
    assert settings_router._memory_wait()["tracks"] == 1
    assert settings_router._analysis_pending() is True
    main._enrich_worker(None, True)
    result = main._enrich_state["result"]
    # the songs were analysed, the mix waits: a success, and it says so
    assert result["success"] is True and result["statistics"]["gpu"]["sonic"]["success"] == 10
    assert ("sonic: 1 track waits for free memory: it needs 4.0 GB, 2.0 GB is free now"
            in main._enrich_state["progress"])


@pytest.mark.parametrize("limit,done", [(None, 10), (20, 0)])
def test_memory_that_came_free_during_a_run_that_had_done_nothing(cur, prints, models, run, monkeypatch,
                                                                   limit, done):
    """The run looks a second time once its other work is done; one that
    reads its queues once, a limited one, says what fits now and is no
    success."""
    main = _ten_songs(cur, prints, run, monkeypatch, 1.2)
    real = settings_router.instruments_on

    def after_the_sonic_pass():
        monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 8.0)
        return real()
    monkeypatch.setattr(settings_router, "instruments_on", after_the_sonic_pass)
    main._enrich_worker(limit, True)
    state = main._enrich_state
    assert state["result"]["statistics"]["gpu"]["sonic"]["success"] == done
    assert state["result"]["statistics"]["waiting"] == {}
    assert state["result"]["success"] is (done > 0)
    assert ("sonic: 10 tracks waited for free memory, and it is free now: start the analysis again"
            in state["progress"]) is (done == 0)


def _a_dip(monkeypatch, at):
    """What is free on the ten songs' node: 2.5 GB, and 1.2 — no room for a
    song — from the tracks numbered `at` on, each time until `dip.over()`."""
    dip = types.SimpleNamespace(on=False, tracks=0, over=lambda: setattr(dip, "on", False))
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 1.2 if dip.on else 2.5)
    real = _GENERATOR._sonic_track

    def track(self, *args):
        dip.tracks += 1
        dip.on = dip.on or dip.tracks in at
        return real(self, *args)
    monkeypatch.setattr(_GENERATOR, "_sonic_track", track)
    return dip


def test_a_dip_in_free_memory_costs_a_run_no_track(cur, prints, models, run, monkeypatch):
    """The reader's finding on BACKGROUND-1: a moment's want of memory, a
    search's model loading beside the pass, left every track after it — the
    queue is walked in no time when nothing of it fits — and the run ended a
    success of three songs in ten."""
    import text_embeddings
    main = _ten_songs(cur, prints, run, monkeypatch, 2.5)
    dip = _a_dip(monkeypatch, {3})
    monkeypatch.setattr(text_embeddings, "generate_text_embeddings", lambda **kw: dip.over() or {})
    main._enrich_worker(None, True)
    state = main._enrich_state
    sonic = state["result"]["statistics"]["gpu"]["sonic"]
    assert (sonic["processed"], sonic["success"], sonic["too_long"]) == (10, 10, 0)
    assert len(_decodes(models)) == len(set(_decodes(models))) == 10        # each once
    assert "free memory" not in state["progress"]


def test_what_a_run_left_for_a_second_dip_is_said_with_its_number(cur, prints, models, run, monkeypatch):
    """The other half of it: memory back by the outcome, the tracks left were
    in no line at all."""
    import track_enrichment
    main = _ten_songs(cur, prints, run, monkeypatch, 2.5)
    dip = _a_dip(monkeypatch, {3, 6})
    said = track_enrichment._waiting_for_memory
    monkeypatch.setattr(track_enrichment, "_waiting_for_memory", lambda gpu: dip.over() or said(gpu))
    main._enrich_worker(None, True)
    state = main._enrich_state
    sonic = state["result"]["statistics"]["gpu"]["sonic"]
    assert sonic["processed"] == sonic["success"] and 6 <= sonic["success"] < 10
    assert sonic["too_long"] == 10 - sonic["success"]
    assert state["result"]["success"] is True and state["result"]["statistics"]["waiting"] == {}
    assert (f"sonic: {sonic['too_long']} tracks waited for free memory, and it is free now: "
            "start the analysis again") in state["progress"]


def test_what_a_run_says_of_the_tracks_it_left_for_want_of_memory():
    import track_enrichment
    waits = {"tracks": 1, "needs_gb": [4.0, 4.0], "free_gb": 2.0}
    assert track_enrichment.memory_said(
        {"sonic": {"too_long": 3, "outran_tags": 1}, "instruments": {"too_long": 1, "outran_tags": 2}},
        {"sonic": waits}) == [
            "sonic: 1 track waits for free memory: it needs 4.0 GB, 2.0 GB is free now",
            "sonic: 2 tracks waited for free memory, and it is free now: start the analysis again",
            "instruments: 1 track waited for free memory, and it is free now: start the analysis again",
            "sonic: 1 track is longer than its tags say and needs more free memory than there was",
            "instruments: 2 tracks are longer than their tags say and need more free memory than there was"]
    assert track_enrichment.memory_said({"error": "no database"}, {}) == []


def test_a_file_longer_than_its_tags_say_is_no_track_to_start_again_for(cur, prints, models, run,
                                                                      monkeypatch):
    """Its decode stops at what this machine holds, whatever its tags say:
    counted with those that wait it was "free now: start the analysis again"
    at the end of every run."""
    main = _ten_songs(cur, prints, run, monkeypatch, 2.5)
    cur.execute("DELETE FROM media_files WHERE file_path <> '/music/s0.flac'")

    def stops(self, *args):
        raise audio_analysis.TrackTooLong("/music/s0.flac decodes past 22 min")
    monkeypatch.setattr(_GENERATOR, "_load_audio", stops)
    main._enrich_worker(None, True)
    state = main._enrich_state
    assert state["result"]["success"] is False
    assert "sonic: 1 track is longer than its tags say" in state["progress"]
    assert "start the analysis again" not in state["progress"]


def _songs(cur, prints, n):
    """`n` songs of 4 minutes, taken in the order of their names."""
    for i in range(n):
        track = f"00000000-0000-0000-0000-00000000000{i}"
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"s{i}"))
        _file(cur, track, f"/music/s{i}.flac")
        prints[f"/music/s{i}.flac"] = encode(noise(950, 300 + i))


@pytest.mark.parametrize("which", ["sonic", "instruments"])
def test_a_batch_is_no_more_than_this_machine_holds_together(cur, prints, models, monkeypatch, which):
    """A batch is decoded whole: five songs of 4 minutes, each within what
    fits, were 20 minutes of audio in memory where 10 fit."""
    import device
    _songs(cur, prints, 5)
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 1200.0)
    monkeypatch.setattr(analysis_pace, "longest_track_seconds", lambda kinds, available=None: 600.0)
    done = [0]
    stats = getattr(models, which)(on_batch=lambda n, total: done.append(n))
    assert (stats["success"], stats["too_long"]) == (5, 0)
    assert done == [0, 2, 4, 5]


def test_a_batch_with_no_room_beside_the_one_at_work_is_decoded_after_it(cur, prints, models, monkeypatch):
    """Each of its songs would fit there, the two together do not."""
    import device
    _songs(cur, prints, 4)
    clap = lambda: len([c for c in models.calls if c[0] == "CLAP"])
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 480.0)
    # the first batch decoded and not yet through: room for one song beside it
    monkeypatch.setattr(analysis_pace, "longest_track_seconds", lambda kinds, available=None: (
        300.0 if len(_decodes(models)) == 2 and clap() == 0 else 600.0))
    stats = models.sonic()
    assert (stats["processed"], stats["success"], stats["too_long"]) == (4, 4, 0)
    assert [kind for kind, _n in models.calls if kind in ("sonic decode", "CLAP")] == (
        ["sonic decode"] * 2 + ["CLAP"] * 2) * 2


@pytest.mark.parametrize("room,progress", [(300.0, [2, 3, 4]), (100.0, None)])
def test_a_batch_dropped_at_a_wait_is_held_against_what_is_free_after_it(cur, prints, models, monkeypatch,
                                                                         room, progress):
    """The wait may have been a listening: the batch decoded ahead was decoded
    again by the bound from before it."""
    import device
    from desktop.p2p import load_meter
    _songs(cur, prints, 4)
    bound = [600.0]
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 480.0)
    monkeypatch.setattr(analysis_pace, "longest_track_seconds", lambda kinds, available=None: bound[0])
    seams, done = [], []

    def the_music(held):
        if held:
            bound[0] = room
            load_meter.listening.set(False)

    def seam():
        seams.append(True)
        if len(seams) == 2:
            assert _until(lambda: len(_decodes(models)) == 4)
            load_meter.listening.set(True)
        load_meter.listening.hold(on_wait=the_music)
        return False
    try:
        stats = models.sonic(cancel_flag=seam, on_batch=lambda n, total: done.append(n))
    finally:
        load_meter.listening.set(False)
    if progress:            # one at a time after it
        assert done == progress and (stats["success"], stats["too_long"]) == (4, 0)
    else:                   # neither: left, not decoded again
        assert (stats["processed"], stats["success"], stats["too_long"]) == (2, 2, 2)
        assert len(_decodes(models)) == 4


@pytest.mark.parametrize("kinds", [["sonic"], ["instruments"], ["sonic", "instruments"]])
@pytest.mark.parametrize("seconds", [240.0, 480.0, 500.0, 1200.0, 4800.0])      # over CLAP's steps too
def test_what_a_track_needs_is_what_admits_it(monkeypatch, kinds, seconds):
    monkeypatch.setattr(hardware_profile, "resolve", lambda: _profile("lite"))
    monkeypatch.setattr(analysis_pace, "resident", lambda model: False)
    needs = analysis_pace.needed_gb(kinds, seconds)
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: needs)
    assert analysis_pace.longest_track_seconds(kinds) == pytest.approx(seconds)


def test_a_track_with_no_room_beside_the_batch_at_work_is_taken_after_it(cur, prints, models, one_a_batch,
                                                                         monkeypatch):
    """The batch decoded ahead is planned while another's audio and forward
    are in memory: what that leaves is no bound on a track of its own. It was
    counted out of the run (one song in six of 4 minutes, measured in 2 GB)."""
    _three(cur, prints)
    monkeypatch.setattr(analysis_pace, "resident", lambda model: True)
    real = embeddings.AudioEmbeddingGenerator._plan_track
    at_work = []
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 0.8 if at_work else 8.0)
    forward = embeddings.AudioEmbeddingGenerator._sonic_track

    def plan(self, *args):
        at_work.append(1)           # planned, its audio on its way in
        return real(self, *args)

    def track(self, *args):
        made = forward(self, *args)
        at_work.clear()             # done, its audio gone
        return made
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_plan_track", plan)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_sonic_track", track)
    stats = models.sonic()
    assert (stats["processed"], stats["success"], stats["too_long"]) == (3, 3, 0)


@pytest.mark.parametrize("which,available", [("sonic", 3.0), ("instruments", 3.0)])
def test_a_bound_that_falls_under_a_pass_leaves_the_long_track_undecoded(
        cur, prints, models, one_a_batch, monkeypatch, which, available):
    """Round 3, the reviewer's P2: the bound was read once, at the queue read;
    what is available fell after it (a model loaded beside the pass) and the
    90-minute track was decoded anyway. It is read again as each batch is
    planned."""
    reads = []

    def falls():
        reads.append(1)
        return 64.0 if len(reads) == 1 else available
    monkeypatch.setattr(analysis_pace, "resident", lambda model: True)
    monkeypatch.setattr(analysis_pace, "available_memory_gb", falls)
    _file(cur, _track(cur, "a"), "/music/a.flac", duration=240)
    prints["/music/a.flac"] = FP
    _file(cur, _track(cur, "long"), "/music/long.flac", duration=5400)
    prints["/music/long.flac"] = OTHER
    stats = getattr(models, which)()
    assert [n for _k, n in models.calls if _k.endswith("decode")] == ["a.flac"]
    assert (stats["success"], stats["too_long"]) == (1, 1)


@pytest.mark.parametrize("which", ["sonic", "instruments"])
def test_a_decode_past_the_admitted_bound_is_counted_apart(cur, prints, models, one_a_batch,
                                                      monkeypatch, which):
    """The note: a duration a tag under-states let the decode hold more
    than the bound; the decode stops there, and the track is counted apart
    from those known to be too long: memory that comes free does not say it fits."""
    real = audio_analysis.TrackTooLong

    def stops(*args):
        if any(str(a).endswith("/a.flac") for a in args):
            raise real("/music/a.flac decodes past 10 min")
        return np.zeros(48000 * 20, dtype=np.float32)
    monkeypatch.setattr(embeddings, "load_full_track_48k", stops)
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", stops)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", _REAL_LOAD_AUDIO)
    _three(cur, prints)
    stats = getattr(models, which)()
    assert (stats["success"], stats["outran_tags"], stats["too_long"], stats["failed"]) == (2, 1, 0, 0)
    cur.execute("SELECT batches FROM analysis_pace WHERE pass = %s", (which,))
    assert cur.fetchone() == (2,)                   # the stopped decode's batch is no pace


def test_a_track_past_reach_is_counted_once_in_a_run_that_gave_way(cur, prints, models, run,
                                                                   monkeypatch):
    """R3.L1, the reviewer's P1: each pass of a run that gave way counted the
    track past reach again — 2 for 1."""
    monkeypatch.setattr(analysis_pace, "longest_track_seconds", lambda kinds, available=None: 600.0)
    for name in ("a", "b"):
        _file(cur, _track(cur, name), f"/music/{name}.flac")
        prints[f"/music/{name}.flac"] = encode(noise(950, ord(name)))
    _file(cur, _track(cur, "long"), "/music/long.flac", duration=2700)
    prints["/music/long.flac"] = encode(noise(950, 77))
    prints["/music/c.flac"] = encode(noise(950, ord("c")))

    def a_scan_adds_a_file(call):
        if call == 1:
            _file(cur, _track(cur, "c"), "/music/c.flac")
    models.tagger.on_tag = a_scan_adds_a_file
    gpu = run.go()["gpu"]
    assert ("sonic", "c.flac") in _decodes(models)              # it gave way
    assert ("sonic", "long.flac") not in _decodes(models)
    assert gpu["sonic"]["too_long"] == 1 and gpu["instruments"]["too_long"] == 1


def test_a_failed_sample_of_the_sonic_pass_is_logged(monkeypatch, caplog):
    """R3.L9: the CLI's sample was caught and ignored."""
    from click.testing import CliRunner
    monkeypatch.chdir(BACKEND)
    import cli

    def unreadable():
        raise RuntimeError("the database went away")
    monkeypatch.setattr(hardware_profile, "cap_torch_threads", lambda *a: None)
    monkeypatch.setattr(hardware_profile, "supply_from_kept", lambda: None)    # no node's database here
    monkeypatch.setattr(embeddings, "sonic_pass", lambda **_kw: {
        "processed": 1, "success": 1, "failed": 0, "skipped": 0, "embeddings": 1, "features": 1,
        "too_long": 0})
    monkeypatch.setattr(cli, "get_db_context", unreadable)
    result = CliRunner().invoke(cli.cli, ["sonic-pass"])
    assert result.exit_code == 0, result.output
    logged = [r for r in caplog.records if "could not be shown" in r.getMessage()]
    assert len(logged) == 1 and logged[0].levelname == "WARNING" and logged[0].exc_info


# -- The decode ----------------------------------------------------------------------

@pytest.fixture
def flac_file(tmp_path):
    import shutil
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    path = tmp_path / "a.flac"
    path.write_bytes(_flac(20, 44100, "PCM_16"))
    return str(path)


def _children():
    import psutil
    return [p for p in psutil.Process().children() if p.status() != psutil.STATUS_ZOMBIE]


def test_a_decode_stops_once_its_samples_pass_the_bound_and_reaps_ffmpeg(flac_file):
    """The note and R3.L5: a duration a tag under-states (5 s of a 20 s
    file) grew the buffer to twice the bound; the read now stops past the
    admitted 10 s, kills ffmpeg and waits for it — from a `finally`, so a
    read that raises leaves no decoder behind."""
    with pytest.raises(audio_analysis.TrackTooLong):
        audio_analysis.load_full_track_48k(flac_file, duration_seconds=5, max_seconds=10)
    assert _children() == []
    whole = audio_analysis.load_full_track_48k(flac_file, duration_seconds=5, max_seconds=30)
    assert len(whole) == 20 * 48000


@pytest.mark.parametrize("duration,allowed", [(None, 1.0), (8.0, 3.0)])
def test_the_decode_deadline_grows_with_the_track_and_a_kill_is_logged(
        flac_file, monkeypatch, caplog, duration, allowed):
    """R3.L4: the deadline was five minutes for every track; it is five
    minutes and a quarter of the known length, and a decode killed at it
    says so."""
    import subprocess
    real = subprocess.Popen
    monkeypatch.setattr(audio_analysis, "DECODE_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(audio_analysis.subprocess, "Popen",
                        lambda cmd, **kw: real(["sleep", "30"], **kw))
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        audio_analysis.load_full_track_48k(flac_file, duration_seconds=duration)
    assert allowed - 0.2 < time.monotonic() - began < allowed + 2
    assert any("passed its deadline" in r.getMessage() and r.levelname == "WARNING"
               for r in caplog.records)
    assert _children() == []


# -- B-295: a batch ends at the next track --------------------------------------

@pytest.fixture
def one_batch(monkeypatch):
    import device
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 10_000)


def _held(cur, tracks) -> dict:
    """What each track holds, committed."""
    return {n: tuple(sorted(_records(cur, t))) for n, t in tracks.items()}


def test_the_instrument_pass_ends_its_batch_at_the_track_a_reason_came_before(
        cur, prints, models, one_batch):
    """B-295: a reason the seam holds for (the music, the quiet hours, a
    Stop, a pass waiting for the lane) that came while a batch is tagged ends
    it at its next track — what it tagged committed, the seam asked at once —
    and the untagged rest goes first after the seam: decoded again, counted
    once, the cut batch no pace."""
    tracks = _three(cur, prints, fixed=True)
    models.sonic()
    models.calls.clear()
    came, seams = [], []
    models.tagger.on_tag = lambda call: came.append(True) if call == 1 else None

    def seam():
        seams.append({n: "instruments" in h for n, h in _held(cur, tracks).items()})
        came.clear()
        return False
    stats = models.instruments(cancel_flag=seam, end_batch=lambda worked: bool(came))
    assert seams == [{"a": False, "b": False, "c": False}, {"a": True, "b": False, "c": False}]
    assert sorted(_decodes(models)) == [("instrument", n) for n in (
        "a.flac", "b.flac", "b.flac", "c.flac", "c.flac")]
    assert (stats["processed"], stats["success"], models.tagger.calls) == (3, 3, 3)
    cur.execute("SELECT batches FROM analysis_pace WHERE pass = 'instruments'")
    assert cur.fetchone() == (1,)                  # the rest's batch alone


def test_a_reason_that_came_during_the_decode_holds_the_pass_before_its_first_track(
        cur, prints, models, one_batch):
    """Asked before the first track too, and before the pair loads: music
    begun while the batch decoded holds the pass before any track is tagged,
    and the pair is loaded after the seam, not given back at it."""
    tracks = _three(cur, prints, fixed=True)
    models.sonic()
    models.calls.clear()
    came, at_the_seams = [], []

    def seam():
        at_the_seams.append((models.tagger.calls, ("load", "AST+PaSST") in models.calls))
        came[:] = [True] if len(at_the_seams) == 1 else []      # it begins after the first seam
        return False
    stats = models.instruments(cancel_flag=seam, end_batch=lambda worked: bool(came))
    assert at_the_seams == [(0, False), (0, False)]
    assert (stats["processed"], stats["success"]) == (3, 3)
    assert all(h == ("embeddings", "features", "instruments") for h in _held(cur, tracks).values())


def test_a_stop_at_a_cut_batch_leaves_its_rest_for_a_pass_resumed_after_a_give_way(
        cur, prints, models, one_batch):
    """The seam that ends the pass after a cut leaves the rest unattempted:
    the run's instrument pass resumed after giving way takes it."""
    tracks = _three(cur, prints, fixed=True)
    models.sonic()
    stop = []
    models.tagger.on_tag = lambda call: stop.append(True)
    taken = set()
    stats = models.instruments(cancel_flag=lambda: bool(stop), end_batch=lambda worked: bool(stop),
                               attempted=taken)
    cur.execute("SELECT id FROM media_files WHERE track_id = %s", (tracks["a"],))
    assert taken == {cur.fetchone()[0]}
    assert (stats["processed"], stats["success"]) == (1, 1)
    assert {n: "instruments" in h for n, h in _held(cur, tracks).items()} == {
        "a": True, "b": False, "c": False}


def test_the_sonic_pass_ends_its_batch_at_the_next_track_and_keeps_the_rests_features(
        cur, prints, models, one_batch):
    """S2 (the design session's answer): at a cut the rest's features, made
    with its decode, are saved; the tracks go first after the seam for CLAP
    alone — decoded again, librosa not run again, the cut batch no pace (nor
    the rest's, a batch of embeddings alone)."""
    tracks = _three(cur, prints, fixed=True)
    came, seams = [], []
    models.on_clap = lambda: came.append(True) if len(seams) == 1 else None    # in the first batch

    def seam():
        seams.append(_held(cur, tracks))
        came.clear()
        return False
    stats = models.sonic(cancel_flag=seam, end_batch=lambda worked: bool(came))
    assert len(seams) == 2 and sorted(seams[1].values()) == [
        ("embeddings", "features"), ("features",), ("features",)]
    again = sorted(f"{n}.flac" for n, h in seams[1].items() if h == ("features",))
    decodes = [name for kind, name in _decodes(models)]
    assert sorted(decodes) == sorted(["a.flac", "b.flac", "c.flac", *again])
    assert [c[0] for c in models.calls].count("librosa") == 3
    assert [c[0] for c in models.calls].count("CLAP") == 3
    assert {k: stats[k] for k in ("processed", "success", "embeddings", "features")} == {
        "processed": 3, "success": 3, "embeddings": 3, "features": 3}
    assert all(h == ("embeddings", "features") for h in _held(cur, tracks).values())
    cur.execute("SELECT count(*) FROM analysis_pace WHERE pass = 'sonic'")
    assert cur.fetchone() == (0,)


@pytest.mark.parametrize("forward", ["made", "failed"])
def test_at_a_sonic_cut_a_track_of_features_alone_is_done_and_clap_loads_after_the_seam(
        cur, prints, models, one_batch, forward):
    """Of a cut batch's rest, a track whose features alone were to be made
    is finished at the cut; CLAP is asked before the first track too, and
    loads after the seam. A track whose features the cut saved is a success
    whatever its forward after it does (review round 1, L5)."""
    models.clap_fails = {1} if forward == "failed" else set()
    a, f = _track(cur, "a"), _track(cur, "f")
    _file(cur, a, "/music/a.flac")
    prints["/music/a.flac"] = FP
    mf = _file(cur, f, "/music/f.flac")
    prints["/music/f.flac"] = OTHER
    _embedding(cur, f, _source(cur, f, OTHER, media_file=mf))
    tracks = {"a": a, "f": f}
    came, seams = [], []

    def seam():
        seams.append((_held(cur, tracks), ("load", "CLAP") in models.calls))
        came[:] = [True] if len(seams) == 1 else []
        return False
    stats = models.sonic(cancel_flag=seam, end_batch=lambda worked: bool(came))
    assert seams[1] == ({"a": ("features",), "f": ("embeddings", "features")}, False)
    assert sorted(name for _k, name in _decodes(models)) == ["a.flac", "a.flac", "f.flac"]
    assert [c[0] for c in models.calls].count("librosa") == 2
    assert {k: stats[k] for k in ("processed", "success", "failed", "embeddings", "features")} == {
        "processed": 2, "success": 2, "failed": 0, "embeddings": int(forward == "made"), "features": 2}


def test_a_cut_inside_claps_forward_ends_the_batch_at_that_track_and_it_goes_again(
        cur, prints, models, one_batch):
    """B-417 (LISTEN-YIELD-2): the run's stop read inside CLAP's forward
    (device.cut_forwards) leaves it at a layer — on a Pi's CPU a track's
    forward is minutes. Nothing of that track's embedding is saved; the batch
    ends there as at end_batch, the rest's features saved at the cut, and the
    track goes again after the seam."""
    import device
    tracks = _three(cur, prints, fixed=True)
    seams = []

    def cut():
        if [c[0] for c in models.calls].count("CLAP") == 2:     # the batch's second forward
            raise device.ForwardCut()
    models.on_clap = cut

    def seam():
        seams.append(_held(cur, tracks))
        return False
    stats = models.sonic(cancel_flag=seam)
    assert len(seams) == 2
    assert sorted(seams[1].values()) == [("embeddings", "features"), ("features",), ("features",)]
    assert [c[0] for c in models.calls].count("CLAP") == 4
    assert {k: stats[k] for k in ("processed", "success", "embeddings", "features")} == {
        "processed": 3, "success": 3, "embeddings": 3, "features": 3}
    assert all(h == ("embeddings", "features") for h in _held(cur, tracks).values())


def test_a_cut_inside_the_taggers_forward_ends_the_batch_at_that_track_and_it_goes_again(
        cur, prints, models, one_batch):
    import device
    tracks = _three(cur, prints, fixed=True)
    models.sonic()
    models.calls.clear()

    def cut(call):
        if call == 2:
            raise device.ForwardCut()
    models.tagger.on_tag = cut
    seams = []

    def seam():
        seams.append({n: "instruments" in h for n, h in _held(cur, tracks).items()})
        return False
    stats = models.instruments(cancel_flag=seam)
    assert seams == [{"a": False, "b": False, "c": False}, {"a": True, "b": False, "c": False}]
    assert (models.tagger.calls, stats["processed"], stats["success"], stats["failed"]) == (4, 3, 3, 0)
    assert all("instruments" in h for h in _held(cur, tracks).values())


@pytest.mark.parametrize("reason", ["the music", "the quiet hours"])
def test_a_run_holds_its_instrument_pass_at_the_next_track_not_the_next_batch(
        cur, prints, models, run, monkeypatch, reason):
    """B-295: in a run, the music or the quiet hours that begin while a
    batch of instruments is tagged hold the pass after the track under way —
    on a Pi 154-230 s, where the batch ran up to an hour — and it goes on
    from the next track at their end."""
    import threading
    import device
    from desktop.p2p import load_meter
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 10_000)
    _three(cur, prints, fixed=True)
    switch = load_meter.listening
    begins, ends, line = {
        "the music": (lambda: switch.set(True), lambda: switch.set(False), load_meter.LISTENING_WAIT),
        "the quiet hours": (lambda: switch.set_quiet("08:00"), lambda: switch.set_quiet(None),
                            "Waits for the quiet hours to end at 08:00")}[reason]
    models.tagger.on_tag = lambda call: begins() if call == 1 else None
    said, at_the_wait = [], []

    def watch():
        # the run's own hold says its line where it waits (its progress line)
        assert _until(lambda: any(line in m for m in said))
        at_the_wait.append(models.tagger.calls)
        ends()
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    result = run.go(progress_cb=said.append)
    watcher.join(10)
    assert at_the_wait == [1]
    assert result["gpu"]["instruments"]["success"] == 3 and models.tagger.calls == 3


def test_a_pass_waiting_for_the_lane_takes_its_turn_after_a_track_of_the_run_each_time(
        cur, prints, models, run, monkeypatch):
    """Review round 1, M1: a stream's analysis asks for the lane again the
    moment its job ends; were it to cut the run's batch before its first
    track, the run would decode its rest again every turn and tag nothing
    until the streams ran out. It cuts a batch only once the batch has worked
    a track: between two stream jobs the run tags one."""
    import threading
    import device
    monkeypatch.setattr(device, "audio_batch_budget_seconds", lambda **kw: 10_000)
    _three(cur, prints, fixed=True)
    seen = []

    def streams(jobs=4):
        for _ in range(jobs):
            with device.heavy_pass("a stream's analysis") as held:
                assert held
                seen.append(models.tagger.calls)

    def the_first_stream_asks(call):
        if call == 1:
            # the decode after each give-way takes long enough for the next job to ask
            models.decode_seconds = 0.2
            threading.Thread(target=streams, daemon=True).start()
            assert _until(lambda: device.heavy_pass_wanted())
    models.tagger.on_tag = the_first_stream_asks
    result = run.go()
    assert _until(lambda: len(seen) == 4)
    assert seen[:2] == [1, 2]
    assert result["gpu"]["instruments"]["success"] == 3 and models.tagger.calls == 3
