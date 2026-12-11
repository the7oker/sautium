"""The text half's coverage on This machine › Background work (BG-ROWS-1, the
owner's word of 2026-12-11): per kind — the tracks' metadata, lyrics,
artist bios, genre descriptions — what is embedded and what still waits.

"Waiting" is what the kind's step would take: each count runs the step's own
pick (`pending_sql`), so a pass that takes N leaves the count N lower, and a
pass with no limit leaves none — the scope is the step's (owned tracks for
the metadata; every lyric, bio and description the step embeds), an older
rule's bio chunks are waiting again. Counted where vectors are made, never
at a page's read: the loop's start, before a first pass a listen may hold
for hours; every pass's end; an analysis run's end. A count that fails costs
the pass nothing else. A node whose text model does not run (the owner's
switch off, or no models installed) counts nothing and says why.

The encoder is tests/test_text_embedding_passes.py's fake; the database is
real (conftest.scratch_dsn)."""

import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from test_text_embedding_passes import Encoder  # noqa: E402

WAIT = 10.0


@pytest.fixture
def db(scratch_dsn, monkeypatch):
    import database
    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    session = factory()
    session.execute(text("TRUNCATE genres, artists, tracks, albums, embedding_models CASCADE"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _sql(db, sql, **params):
    from sqlalchemy import text
    return db.execute(text(sql), params)


def _seed(db):
    """Five owned tracks (the first of two files) and a phantom; lyrics of
    seven tracks — two too long or instrumental, one of a phantom, one from
    two sources; four bios and a row of counts alone; three descriptions,
    one a summary alone, and a genre with none."""
    artist, album = uuid.uuid4(), uuid.uuid4()
    _sql(db, "INSERT INTO artists (id, name) VALUES (:id, 'demo-artist')", id=artist)
    _sql(db, "INSERT INTO albums (id, title) VALUES (:id, 'demo-album')", id=album)
    variant = _sql(db, "INSERT INTO album_variants (album_id, directory_path) VALUES (:id, '/music/a') "
                       "RETURNING id", id=album).scalar()
    tracks = [uuid.UUID(int=i + 1) for i in range(8)]
    for i, tid in enumerate(tracks):
        _sql(db, "INSERT INTO tracks (id, title) VALUES (:id, :t)", id=tid, t=f"demo-track-{i}")
        _sql(db, "INSERT INTO track_artists (track_id, artist_id, role) VALUES (:t, :a, 'primary')",
             t=tid, a=artist)
    for i, tid in enumerate(tracks[:5]):
        _sql(db, "INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (:t, :v, :p)",
             t=tid, v=variant, p=f"/music/a/{i:02d}.flac")
    _sql(db, "INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (:t, :v, '/music/a/00b.flac')",
         t=tracks[0], v=variant)
    lyrics = [(0, "lrclib", "A sung line, number zero.", False), (1, "lrclib", "A sung line, number one.", False),
              (1, "genius", "A sung line, number one, longer as genius has it.", False),
              (2, "lrclib", "word " * 1200, False), (3, "lrclib", None, True), (4, "lrclib", "A line.", False),
              (6, "lrclib", "A phantom's line.", False), (7, "lrclib", "Another phantom's line.", False)]
    for i, source, lyric, instrumental in lyrics:
        _sql(db, "INSERT INTO track_lyrics (track_id, source, plain_lyrics, instrumental) "
                 "VALUES (:t, :s, :l, :i)", t=tracks[i], s=source, l=lyric, i=instrumental)
    for i in range(5):
        aid = uuid.UUID(int=100 + i)
        _sql(db, "INSERT INTO artists (id, name) VALUES (:id, :n)", id=aid, n=f"demo-bio-artist-{i}")
        if i < 4:
            _sql(db, "INSERT INTO artist_bios (artist_id, source, content) VALUES (:id, 'lastfm', :c)",
                 id=aid, c=f"A synthetic bio, number {i}.")
        else:
            _sql(db, "INSERT INTO artist_bios (artist_id, source, listeners) VALUES (:id, 'lastfm', 10)", id=aid)
    for i in range(4):
        gid = uuid.UUID(int=200 + i)
        _sql(db, "INSERT INTO genres (id, name) VALUES (:id, :n)", id=gid, n=f"demo-genre-{i}")
        if i == 1:
            _sql(db, "INSERT INTO genre_descriptions (genre_id, source, summary) VALUES (:id, 'lastfm', 'Short.')",
                 id=gid)
        elif i < 3:
            _sql(db, "INSERT INTO genre_descriptions (genre_id, source, content) VALUES (:id, 'lastfm', :c)",
                 id=gid, c=f"A synthetic genre text, number {i}.")
    db.commit()


# What each kind's step embeds: the owned tracks (five; the phantoms not),
# the lyrics within bounds (tracks 0, 1, 4 and the two phantoms'), the bios
# with a text (four) and the genres with one (three)
WHOLE = {"tracks": 5, "lyrics": 5, "bios": 4, "genres": 3}


def _passes():
    from enrichment_embeddings import ArtistBioEmbeddingGenerator, GenreDescEmbeddingGenerator
    from lyrics_embeddings import LyricsEmbeddingGenerator
    from text_embeddings import TextEmbeddingGenerator
    return {"tracks": TextEmbeddingGenerator, "lyrics": LyricsEmbeddingGenerator,
            "bios": ArtistBioEmbeddingGenerator, "genres": GenreDescEmbeddingGenerator}


def _run(db, kind, monkeypatch, limit=None):
    import text_embedder
    gen = _passes()[kind](batch_size=4, device="cpu")
    monkeypatch.setitem(text_embedder._cache, (gen.model_name, gen.device), Encoder())
    return gen.generate_all(db, limit=limit)


def _coverage():
    import background_enrichment
    return background_enrichment._count_coverage()


@pytest.mark.parametrize("kind", list(WHOLE))
def test_the_waiting_count_is_what_the_step_would_take(db, kind, monkeypatch):
    _seed(db)
    before = _coverage()
    assert before[kind] == {"embedded": 0, "waiting": WHOLE[kind]}

    stats = _run(db, kind, monkeypatch, limit=2)
    assert stats["processed"] == 2 and stats["failed"] == 0
    assert _coverage()[kind] == {"embedded": 2, "waiting": WHOLE[kind] - 2}

    stats = _run(db, kind, monkeypatch)
    assert stats["processed"] == WHOLE[kind] - 2
    assert _coverage()[kind] == {"embedded": WHOLE[kind], "waiting": 0}
    # every other kind as it was: a step's count is its own
    assert {k: v for k, v in _coverage().items() if k != kind} == \
        {k: v for k, v in before.items() if k != kind}


def test_a_bio_whose_chunks_are_of_an_older_rule_waits_until_the_step_makes_it_again(db, monkeypatch):
    _seed(db)
    _run(db, "bios", monkeypatch)
    _sql(db, "UPDATE artist_bio_embeddings SET text_rule = text_rule - 1 WHERE artist_id = :id",
         id=uuid.UUID(int=101))
    db.commit()
    assert _coverage()["bios"] == {"embedded": 3, "waiting": 1}
    assert _run(db, "bios", monkeypatch)["processed"] == 1
    assert _coverage()["bios"] == {"embedded": 4, "waiting": 0}


# ── the loop ────────────────────────────────────────────────────────────────

@pytest.fixture
def bg(db, monkeypatch):
    import background_enrichment as bg
    from routers import host as host_router
    from routers import settings as settings_router
    monkeypatch.setattr(bg, "_pass_wake", threading.Event())
    monkeypatch.setattr(bg, "_db_wake", threading.Event())
    monkeypatch.setattr(bg, "_state", {**bg._state, "running": True, "cancel": False, "waiting": None,
                                       "total": dict(bg._state["total"]), "last_batch": None,
                                       "coverage": {"tracks": "a stopped loop's"}})
    told = []
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: told.append(bg.status()))
    monkeypatch.setattr(host_router, "check_if_due", lambda: None)
    monkeypatch.setattr(bg, "_run_network_steps", lambda: ({}, False))
    monkeypatch.setattr(bg, "_run_local_model_steps", lambda: ({}, False))
    monkeypatch.setattr(bg, "_run_db_steps", lambda: {})
    bg.told = told
    return bg


def _profile(monkeypatch, models):
    import hardware_profile
    profile = hardware_profile.HardwareProfile(name="lite", source="auto", device="cpu", accel_name=None,
                                               accel_memory_gb=0.0, ram_gb=8.0, cores=4, models=models)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: profile)
    monkeypatch.setattr(hardware_profile, "into_the_share", lambda: None)


def _one_pass(bg):
    """What the loop's start said, and its first pass's end."""
    t = threading.Thread(target=bg._loop, daemon=True)
    t.start()
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline and len(bg.told) < 2:
        time.sleep(0.01)
    bg.stop()
    t.join(WAIT)
    assert not t.is_alive() and len(bg.told) >= 2, "the pass never ended"
    return bg.told[0], bg.told[1]


def _counts(embedded=None):
    return {kind: {"embedded": (embedded or {}).get(kind, 0),
                   "waiting": n - (embedded or {}).get(kind, 0)} for kind, n in WHOLE.items()}


def test_the_loop_counts_before_its_first_pass_and_again_at_every_passs_end(bg, db, monkeypatch):
    _seed(db)
    _profile(monkeypatch, "on")
    seen = []

    def network_steps():
        seen.append(bg._state["coverage"])
        return {}, False

    def text_half():
        _run(db, "tracks", monkeypatch, limit=2)
        return {}, False
    monkeypatch.setattr(bg, "_run_network_steps", network_steps)
    monkeypatch.setattr(bg, "_run_local_model_steps", text_half)
    started, ended = _one_pass(bg)
    # said at the loop's start, before the pass's steps — not a stopped loop's
    assert started["text_model"] == "on" and started["coverage"] == _counts()
    assert seen == [_counts()]
    assert ended["coverage"] == _counts({"tracks": 2})


def test_a_count_that_fails_keeps_the_figures_and_costs_the_pass_nothing_else(bg, db, monkeypatch,
                                                                              caplog):
    _seed(db)
    _profile(monkeypatch, "on")
    count = bg._count_coverage
    calls = []

    def failing():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("canceling statement due to statement timeout")
        return count()
    db_steps = []
    monkeypatch.setattr(bg, "_count_coverage", failing)
    monkeypatch.setattr(bg, "_run_db_steps", lambda: db_steps.append(1) or {"canon": {"artists": 0}})
    with caplog.at_level("ERROR", logger=bg.logger.name):
        _, ended = _one_pass(bg)
    assert db_steps == [1] and ended["last_batch"] == {"canon": {"artists": 0}}
    assert ended["coverage"] == _counts()
    assert any("Counting the text embeddings failed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("fails", [False, True])
def test_an_analysis_runs_end_counts_what_it_embedded(bg, db, monkeypatch, fails):
    """A run that failed after its lyrics' pass counts what it made too."""
    _seed(db)
    _profile(monkeypatch, "on")
    monkeypatch.chdir(BACKEND)        # main mounts static/ relative to its directory
    import main
    import track_enrichment
    bg.recount()
    assert bg._state["coverage"] == _counts()

    def analysis_run(**kw):
        made = _run(db, "lyrics", monkeypatch)
        if fails:
            raise RuntimeError("the bios' pass failed")
        return {"lyrics_embeddings": made}
    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment", analysis_run)
    told = []
    monkeypatch.setattr(main, "_notify_library_subs_safe", lambda: told.append(bg.status()["coverage"]))
    monkeypatch.setattr(main, "_enrich_state", {**main._enrich_state, "running": True})
    main._enrich_worker(None, True)
    assert told[-1] == _counts({"lyrics": WHOLE["lyrics"]})


@pytest.mark.parametrize("models", ["off", "absent"])
def test_a_node_whose_text_model_does_not_run_counts_nothing_and_says_why(bg, db, monkeypatch, models):
    _seed(db)
    _profile(monkeypatch, models)
    counted = []
    monkeypatch.setattr(bg, "_count_coverage", lambda: counted.append(1) or {})
    started, ended = _one_pass(bg)
    assert counted == []
    for said in (started, ended):
        assert said["text_model"] == models and said["coverage"] is None
