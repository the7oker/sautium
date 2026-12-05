"""A text-embedding pass the device's memory stops (backend/text_embedder.py
and the four passes over it: genre wikis, artist bios, lyrics, track
metadata). A full device — a text of a few tokens does not fit alone — stops
the pass with one line, never one per batch, and never "done"; what it did
not embed is selected again by the next pass. A text that does not fit alone
fails its own row (a row of several chunks whole), and the rest of its batch
is written, a batch of long texts only included. On 2026-10-18
one pass wrote an error line per batch, 314 of them, then "Genre desc
embeddings done: 0 genres, 0 chunks".

On MPS the encoder's attention is eager, its scores PyTorch tensors (SDPA
there kept 8 bytes a score for every shape until the process ended: a 24 GB
Mac held 32 GiB after four batches of bios on 2026-10-25): a forward's texts
fit a share of the device's working set and its cache is given back after
it, and a text over the share alone goes to a copy of the encoder on the
CPU, given back at the end of the pass.

The encoder is a fake that fails as MPS fails; the database is real. What
the real MPS keeps is tests/test_mps_encoder.py's.
"""

import logging
import sys
import threading
import types
import uuid
import zlib
from pathlib import Path

import numpy as np
import pytest
import torch

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

FULL = ("MPS backend out of memory (MPS allocated: 18.13 GB, other allocations: 1.98 GB, max "
        "allowed: 20.13 GB). Tried to allocate 256.00 MB on private pool.")
# A word in the one text too long for what the device has free
LONG = "zylophant"
NAME = "a/text-encoder"
# The working set, in GB, whose share (1/8, 40 bytes a score, 16 heads) is
# 10,000 for a forward's texts times its padded length squared: one text of 100
# tokens, four of 50, sixteen of 25
SHARE_GB = "0.0512"


class Encoder:
    """sentence-transformers' encode, as the passes call it; out of memory
    whenever `full(texts, batch_size)` says so."""

    def __init__(self, full=lambda texts, batch_size: False):
        self.full, self.calls = full, []

    def encode(self, texts, batch_size, show_progress_bar, normalize_embeddings):
        self.calls.append((len(texts), batch_size))
        if self.full(texts, batch_size):
            raise RuntimeError(FULL)
        return np.stack([_vector(_mark(t)) for t in texts])


PAD = 1


class Tokenized(Encoder):
    """The encoder as a device that materializes its attention sees it: it
    tokenizes a word a token and two for the ends — as sentence-transformers'
    preprocess does — it has 16 heads, and a forward on it (a call of the model
    with the features, as the closed set of shapes makes it) says its texts and
    its padded length, and fails if a text is not whole in it: the mask of a
    row must count the tokens of its text."""

    # BGE-M3's: its tokenizer cuts a text there, and its position table has two entries
    # more, which a forward fails past (as the embeddings do)
    max_seq_length = 8192

    def __init__(self, full=lambda texts, batch_size: False):
        super().__init__(full)
        self.forwards = []
        self.tokenizer = types.SimpleNamespace(pad_token_id=PAD)
        self.device = "cpu"
        self._texts = []

    def preprocess(self, texts):
        self._texts = list(texts)
        longest = max(map(_tokens, texts), default=0)
        ids = torch.full((len(texts), longest), PAD)
        mask = torch.zeros(len(texts), longest, dtype=torch.long)
        for row, text in enumerate(texts):
            mask[row, :_tokens(text)] = 1
            ids[row, :_tokens(text)] = zlib.crc32(text.encode()) % 1000 + 2      # its mark, not PAD
        return {"input_ids": ids, "attention_mask": mask}

    def eval(self):
        return self

    def __getitem__(self, i):
        return types.SimpleNamespace(auto_model=types.SimpleNamespace(
            config=types.SimpleNamespace(num_attention_heads=16)))

    def __call__(self, features):
        rows, length = features["input_ids"].shape
        assert length <= self.max_seq_length + 2, f"padded to {length}, past the position table"
        self.forwards.append((rows, length))
        assert features["attention_mask"].sum(1).tolist() == [_tokens(t) for t in self._texts], \
            "a text was cropped or lost its mask"
        if self.full(self._texts, rows):
            raise RuntimeError(FULL)
        marks = (features["input_ids"][:, 0].double() - 1) / 1000
        return {"sentence_embedding": torch.stack([torch.from_numpy(_vector(float(m)))
                                                   for m in marks])}

    def encode(self, texts, batch_size, show_progress_bar, normalize_embeddings):
        self.forwards.append((len(texts), max(_tokens(t) for t in texts)))
        return super().encode(texts, batch_size, show_progress_bar, normalize_embeddings)


def _vector(mark: float) -> np.ndarray:
    """A unit vector whose first component is `mark`: normalized, it stays."""
    v = np.zeros(1024, dtype=np.float32)
    v[0], v[1] = mark, (1 - mark ** 2) ** 0.5
    return v


def _tokens(text: str) -> int:
    return len(text.split()) + 2


def _words(n: int, i: int = 0) -> str:
    """A text of n tokens (n - 2 words), its own by i."""
    return " ".join([f"w{i}"] * (n - 2))


def _mark(text: str) -> float:
    """The value of every component of the fake's vector for `text`: a row
    written with another text's vector shows."""
    return (zlib.crc32(text.encode()) % 1000 + 1) / 1000


def _id(i: int) -> uuid.UUID:
    """The i-th row's id: every pass selects in the order of its ids, so the
    i-th row is the i-th of its pass."""
    return uuid.UUID(int=i + 1)


def _genres(db, texts):
    from sqlalchemy import text
    for i, content in enumerate(texts):
        gid = _id(i)
        db.execute(text("INSERT INTO genres (id, name) VALUES (:id, :name)"),
                   {"id": gid, "name": f"demo-genre-{i}"})
        db.execute(text("INSERT INTO genre_descriptions (genre_id, source, content) "
                        "VALUES (:id, 'lastfm', :content)"), {"id": gid, "content": content})


def _bios(db, texts):
    from sqlalchemy import text
    for i, content in enumerate(texts):
        aid = _id(i)
        db.execute(text("INSERT INTO artists (id, name) VALUES (:id, :name)"),
                   {"id": aid, "name": f"demo-artist-{i}"})
        db.execute(text("INSERT INTO artist_bios (artist_id, source, content) "
                        "VALUES (:id, 'lastfm', :content)"), {"id": aid, "content": content})


def _lyrics(db, texts):
    from sqlalchemy import text
    for i, lyric in enumerate(texts):
        tid = _id(i)
        db.execute(text("INSERT INTO tracks (id, title) VALUES (:id, :title)"),
                   {"id": tid, "title": f"demo-track-{i}"})
        db.execute(text("INSERT INTO track_lyrics (track_id, source, plain_lyrics) "
                        "VALUES (:id, 'lrclib', :lyric)"), {"id": tid, "lyric": lyric})


def _owned(db, texts):
    from sqlalchemy import text
    artist, album = uuid.uuid4(), uuid.uuid4()
    db.execute(text("INSERT INTO artists (id, name) VALUES (:id, 'demo-artist')"), {"id": artist})
    db.execute(text("INSERT INTO albums (id, title) VALUES (:id, 'demo-album')"), {"id": album})
    variant = db.execute(text("INSERT INTO album_variants (album_id, directory_path) "
                              "VALUES (:id, '/music/demo-album') RETURNING id"),
                         {"id": album}).scalar()
    for i, title in enumerate(texts):
        tid = _id(i)
        db.execute(text("INSERT INTO tracks (id, title) VALUES (:id, :title)"),
                   {"id": tid, "title": title})
        db.execute(text("INSERT INTO track_artists (track_id, artist_id, role) "
                        "VALUES (:t, :a, 'primary')"), {"t": tid, "a": artist})
        db.execute(text("INSERT INTO media_files (track_id, album_variant_id, file_path) "
                        "VALUES (:t, :v, :p)"), {"t": tid, "v": variant, "p": f"/music/{i:02d}.flac"})


def _genre_pass(db):
    from enrichment_embeddings import GenreDescEmbeddingGenerator
    return GenreDescEmbeddingGenerator(batch_size=4, device="cpu")


def _bio_pass(db):
    from enrichment_embeddings import ArtistBioEmbeddingGenerator
    return ArtistBioEmbeddingGenerator(batch_size=4, device="cpu")


def _lyrics_pass(db):
    from lyrics_embeddings import LyricsEmbeddingGenerator
    return LyricsEmbeddingGenerator(batch_size=4, device="cpu")


def _text_pass(db):
    from text_embeddings import TextEmbeddingGenerator
    return TextEmbeddingGenerator(batch_size=4, device="cpu")


# (rows, generator, the rows embedded, the chunks' text and vector, its logger,
# the end line's heads: stopped and done, and the done line of ten)
PASSES = {
    "genre wikis": (_genres, _genre_pass, "SELECT DISTINCT genre_id FROM genre_desc_embeddings",
                    "SELECT chunk_text, (vector::real[])[1] FROM genre_desc_embeddings",
                    "enrichment_embeddings", "Genre desc embeddings stopped: ",
                    "Genre desc embeddings done: ",
                    "Genre desc embeddings done: 10 genres, 10 chunks, 0 failed"),
    "artist bios": (_bios, _bio_pass, "SELECT DISTINCT artist_id FROM artist_bio_embeddings",
                    "SELECT chunk_text, (vector::real[])[1] FROM artist_bio_embeddings",
                    "enrichment_embeddings", "Artist bio embeddings stopped: ",
                    "Artist bio embeddings done: ",
                    "Artist bio embeddings done: 10 artists, 10 chunks, 0 failed"),
    "lyrics": (_lyrics, _lyrics_pass, "SELECT DISTINCT track_id FROM lyrics_embeddings",
               "SELECT chunk_text, (vector::real[])[1] FROM lyrics_embeddings",
               "lyrics_embeddings", "Lyrics embedding generation stopped: ",
               "Lyrics embedding generation complete: ",
               "Lyrics embedding generation complete: 10 tracks, 10 chunks, 0 failed, 0 skipped"),
    "track metadata": (_owned, _text_pass, "SELECT track_id FROM text_embeddings", None,
                       "text_embeddings", "Text embedding generation stopped: ",
                       "Text embedding generation complete: ",
                       "Text embedding generation complete: 10 success, 0 failed"),
}


@pytest.fixture
def db(scratch_dsn):
    import database
    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    session.execute(text("TRUNCATE genres, artists, tracks, albums, embedding_models CASCADE"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _texts(*long_at):
    """Ten texts, those at `long_at` far the longest and too long for what
    the device has free."""
    return [(" ".join([LONG] * 40) if i in long_at else f"A synthetic text, number {i}.")
            for i in range(10)]


def _run(db, kind, encoder):
    import text_embedder
    gen = PASSES[kind][1](db)
    key = (gen.model_name, gen.device)
    text_embedder._cache[key] = encoder
    try:
        return gen.generate_all(db)
    finally:
        text_embedder._cache.pop(key, None)


def _encoder(monkeypatch, gen, model):
    """`model` as the process's encoder where `gen` reads it: the text
    encoder's module cache, its one owner (a generator keeps none)."""
    import text_embedder
    monkeypatch.setitem(text_embedder._cache, (gen.model_name, gen.device), model)


def _embedded(db, kind) -> set:
    """The rows written, by their place (_id), each chunk with its own text's
    vector where the pass keeps the chunk."""
    from sqlalchemy import text
    places = {uuid.UUID(int=i + 1): i for i in range(10)}
    if PASSES[kind][3] is not None:
        for chunk, value in db.execute(text(PASSES[kind][3])):
            assert abs(value - _mark(chunk)) < 1e-6, (chunk, value)
    return {places[r[0]] for r in db.execute(text(PASSES[kind][2]))}


def _lines(caplog, kind, level):
    logger = PASSES[kind][4]
    return [r.getMessage() for r in caplog.records if r.name == logger and r.levelno == level]


@pytest.fixture(autouse=True)
def said_afresh(monkeypatch):
    import text_embedder
    monkeypatch.setattr(text_embedder, "_one_at_a_time", set())
    monkeypatch.setattr(text_embedder, "_refusing", set())
    monkeypatch.setattr(text_embedder, "_took_now", set())
    monkeypatch.setattr(text_embedder, "_refused_now", set())


@pytest.mark.parametrize("kind", PASSES)
def test_a_pass_the_full_device_stops_says_so_once_and_leaves_the_rest_to_the_next(db, caplog,
                                                                                   kind):
    PASSES[kind][0](db, _texts())
    db.commit()
    caplog.set_level(logging.DEBUG)
    full = Encoder(lambda texts, batch_size: True)
    stats = _run(db, kind, full)
    # tried at its batch size, then its first text alone, then a text of a few tokens — and no
    # batch after it
    assert full.calls == [(4, 4), (1, 1), (1, 1)]
    assert stats["stopped"].startswith("out of memory on cpu: MPS backend out of memory")
    assert (stats["success"], stats["failed"], _embedded(db, kind)) == (0, 4, set())
    errors = _lines(caplog, kind, logging.ERROR)
    assert len(errors) == 1 and errors[0].startswith(PASSES[kind][5]), errors
    assert not [m for m in _lines(caplog, kind, logging.INFO) if m.startswith(PASSES[kind][6])]
    # the next pass selects them all again
    caplog.clear()
    stats = _run(db, kind, Encoder())
    assert (stats["success"], stats["failed"], "stopped" in stats, _embedded(db, kind)) == (
        10, 0, False, set(range(10)))
    done = [m for m in _lines(caplog, kind, logging.INFO) if m.startswith(PASSES[kind][6])]
    assert len(done) == 1 and done[0].startswith(PASSES[kind][7]), done


@pytest.mark.parametrize("kind", PASSES)
def test_a_pass_begun_while_hqplayer_plays_loads_its_encoder_only_after_the_stop(db, kind,
                                                                               monkeypatch):
    """RELEASE-READ-1 L2: a pass begun while the music plays (a person's run
    started then, the text half beginning after the music started) loads its
    encoder at its first seam, after the wait — never at its start, only to
    give it back at that wait."""
    from desktop.p2p import load_meter
    PASSES[kind][0](db, _texts())
    db.commit()
    gen = PASSES[kind][1](db)
    _encoder(monkeypatch, gen, Encoder())
    loads, at_the_wait = [], []
    real = gen.load_model
    monkeypatch.setattr(gen, "load_model", lambda: loads.append(load_meter.listening.active) or real())

    def the_music(held):
        if held:
            at_the_wait.append(list(loads))
            load_meter.listening.set(False)

    def seam():
        load_meter.listening.hold(on_wait=the_music)
        return False
    load_meter.listening.set(True)
    try:
        stats = gen.generate_all(db, cancel_flag=seam)
    finally:
        load_meter.listening.set(False)
    assert at_the_wait == [[]]                    # nothing loaded before the wait
    assert loads and not any(loads)               # each load after the music's stop
    assert stats["success"] == 10 and _embedded(db, kind) == set(range(10))


@pytest.mark.parametrize("kind", PASSES)
def test_a_text_that_does_not_fit_alone_fails_its_row_and_the_rest_are_written(db, caplog, kind):
    PASSES[kind][0](db, _texts(0))
    db.commit()
    caplog.set_level(logging.DEBUG)
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    stats = _run(db, kind, tight)
    assert (stats["success"], stats["failed"], "stopped" in stats) == (9, 1, False), stats
    assert _embedded(db, kind) == set(range(1, 10))     # the long one alone left out
    # the long text's batch at its size, then one text at a time — the long one, a text of a
    # few tokens after it, the other three — and the batches after it at their size
    assert tight.calls == [(4, 4), (1, 1), (1, 1), (1, 1), (1, 1), (1, 1), (4, 4), (2, 4)], \
        tight.calls
    assert not _lines(caplog, kind, logging.ERROR)
    warned = [m for m in _lines(caplog, kind, logging.WARNING) if "finished with failures" in m]
    assert len(warned) == 1, warned
    assert [r.getMessage() for r in caplog.records
            if r.name == "text_embedder" and r.levelno == logging.WARNING] == [
        "Text encoder out of memory on cpu at 4 texts a batch: such a batch goes one text at a "
        "time"]


@pytest.mark.parametrize("kind", PASSES)
def test_a_batch_of_long_texts_only_fails_its_rows_and_the_pass_goes_on(db, caplog, kind):
    """The rows a pass left out come first in the next (the selection is by
    id): a batch may hold nothing but texts too long for what the device has
    free. Its texts fail, never the device: the pass goes on past it."""
    PASSES[kind][0](db, _texts(0, 1, 2, 3))
    db.commit()
    caplog.set_level(logging.DEBUG)
    stats = _run(db, kind, Encoder(lambda texts, batch_size: any(LONG in t for t in texts)))
    assert (stats["success"], stats["failed"], "stopped" in stats) == (6, 4, False), stats
    assert _embedded(db, kind) == set(range(4, 10))
    assert not _lines(caplog, kind, logging.ERROR)


def test_a_row_of_several_chunks_fails_whole_when_one_does_not_fit(db, caplog):
    """A bio long enough for two chunks, the second too long for what the
    device has free: the artist is written with neither — a row with a chunk
    is a row embedded, never selected again — and the others are written."""
    words = [f"w{i}" for i in range(1600)] + [LONG]
    texts = _texts()
    texts[2] = " ".join(words)
    _bios(db, texts)
    db.commit()
    caplog.set_level(logging.DEBUG)
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    stats = _run(db, "artist bios", tight)
    assert tight.calls[0] == (5, 4)             # the first batch's four artists: five chunks
    assert (stats["success"], stats["failed"], "stopped" in stats) == (9, 1, False), stats
    assert _embedded(db, "artist bios") == set(range(10)) - {2}
    assert not _lines(caplog, "artist bios", logging.ERROR)


def test_a_bio_is_embedded_without_lastfms_tail_and_an_older_rules_chunks_are_made_again(
        db, monkeypatch):
    """A bio's text is what a person reads, without Last.fm's link and
    licence (B-27: the same ~25 words at the end of every bio pulled every
    vector together). A bio whose chunks are of the older rule is embedded
    again — after the bios never embedded, its old chunks searched until the
    new ones replace them in one transaction."""
    from sqlalchemy import text
    from enrichment_embeddings import BIO_TEXT_RULE
    from uuid_utils import embedding_model_uuid
    tail = (' <a href="https://www.last.fm/music/x">Read more on Last.fm</a>. User-contributed '
            "text is available under the Creative Commons By-SA License; additional terms may apply.")
    _bios(db, [f"A synthetic bio, number {i}.{tail}" for i in range(3)])
    gen = _bio_pass(db)
    _encoder(monkeypatch, gen, Encoder())
    model = embedding_model_uuid(gen.model_name)
    db.execute(text("INSERT INTO embedding_models (id, name, dimension) VALUES (:id, :n, 1024)"),
               {"id": model, "n": gen.model_name})
    old = "Artist: demo-artist-0. A synthetic bio, number 0. Read more on Last.fm. User-contributed"
    db.execute(text("INSERT INTO artist_bio_embeddings (artist_id, model_id, vector, chunk_index, "
                    "chunk_text, text_rule) VALUES (:a, :m, CAST(:v AS vector), 0, :t, 1)"),
               {"a": _id(0), "m": model, "t": old,
                "v": "[" + ",".join(str(x) for x in _vector(_mark(old))) + "]"})
    db.commit()

    def rows():
        return sorted(db.execute(text("SELECT artist_id, chunk_text, text_rule "
                                      "FROM artist_bio_embeddings")).fetchall())

    assert gen.generate_all(db, limit=2)["success"] == 2
    assert [(r[0], r[2]) for r in rows()] == [(_id(0), 1), (_id(1), BIO_TEXT_RULE),
                                              (_id(2), BIO_TEXT_RULE)]
    assert gen.generate_all(db)["success"] == 1
    assert rows() == [(_id(i), f"Artist: demo-artist-{i}. A synthetic bio, number {i}.",
                       BIO_TEXT_RULE) for i in range(3)]
    assert _embedded(db, "artist bios") == {0, 1, 2}
    assert gen.generate_all(db)["processed"] == 0


def test_a_batch_of_one_text_that_does_not_fit_is_tried_alone_once():
    import text_embedder
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    vectors, left_out = text_embedder.encode(tight, [" ".join([LONG] * 40)], batch_size=4,
                                             device="cpu", name=NAME)
    assert (vectors, left_out) == ([None], {0})
    assert tight.calls == [(1, 4), (1, 1)]          # the text, then a text of a few tokens


def test_a_batch_of_one_text_on_a_full_device_stops_in_the_few_tokens_own_words(monkeypatch):
    """The batch's try was its text alone; then the text of a few tokens,
    which does not fit either: the stop quotes what that one met, and the
    device's cache is freed before it and before the stop."""
    import device
    import text_embedder
    events = []
    monkeypatch.setattr(device, "empty_cache", lambda dev: events.append("freed"))

    class Naming(Encoder):
        def encode(self, texts, **kw):
            events.append(texts[0])
            raise RuntimeError(f"{FULL} [{texts[0]}]")

    with pytest.raises(text_embedder.OutOfMemory) as stop:
        text_embedder.encode(Naming(), ["A short one."], batch_size=4, device="cpu", name=NAME)
    assert events == ["A short one.", "freed", text_embedder._CANARY, "freed"]
    assert str(stop.value).endswith(f"[{text_embedder._CANARY}]"), stop.value


def test_the_devices_cache_is_freed_before_every_try_after_a_failed_one(monkeypatch):
    import device
    import text_embedder
    events = []
    monkeypatch.setattr(device, "empty_cache", lambda dev: events.append("freed"))

    class Logged(Encoder):
        def encode(self, texts, **kw):
            events.append(len(texts))
            return super().encode(texts, **kw)

    tight = Logged(lambda texts, batch_size: any(LONG in t for t in texts))
    text_embedder.encode(tight, [" ".join([LONG] * 40), "A short one."], batch_size=2,
                         device="cpu", name=NAME)
    assert events == [2, "freed", 1, "freed", 1, 1]


def test_the_fall_back_to_one_text_at_a_time_is_said_once_a_process(caplog):
    import text_embedder
    caplog.set_level(logging.DEBUG, logger="text_embedder")
    tight = Encoder(lambda texts, batch_size: len(texts) > 1)     # every text fits alone
    for _ in range(2):
        vectors, left_out = text_embedder.encode(tight, ["A first.", "A second."], batch_size=2,
                                                 device="cpu", name=NAME)
        assert left_out == set() and [float(v[0]) for v in vectors] == pytest.approx(
            [_mark("A first."), _mark("A second.")])
    said = [r.levelno for r in caplog.records if r.name == "text_embedder"]
    assert said == [logging.WARNING, logging.DEBUG], said


def test_an_analysis_run_whose_text_pass_stopped_is_no_success(monkeypatch):
    monkeypatch.chdir(BACKEND)        # main mounts static/ relative to its directory
    import main
    import track_enrichment
    stopped = {"processed": 4, "success": 0, "skipped": 0, "failed": 4, "chunks": 0,
               "stopped": "out of memory on mps: " + FULL}
    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment", lambda **kw: {
        "text_embeddings": {"processed": 0, "success": 0, "failed": 0},
        "lyrics_embeddings": {"success": 0},
        "enrichment_embeddings": {"artist_bios": {"success": 3}, "genre_descs": stopped}})
    # The run's state is the process's: this test's own, put back after it
    monkeypatch.setattr(main, "_enrich_state", {**main._enrich_state, "running": True})
    main._enrich_worker(None, True)
    assert main._enrich_state["result"]["success"] is False
    assert main._enrich_state["progress"].endswith(
        "| Bio emb: 3 | not finished: genre emb stopped (out of memory)")


# ── on a device that materializes its attention ────────────────────────────

@pytest.fixture
def pinned(monkeypatch):
    """The test's encoder name with a pinned commit (model_cache.from_hub
    refuses a model without one), whole in the cache; the commit, for what
    the test expects."""
    import model_cache
    monkeypatch.setitem(model_cache.HUB_REVISIONS, NAME, "0" * 40)
    monkeypatch.setattr(model_cache, "_snapshot", lambda name, revision: f"{name}@{revision}")
    return "0" * 40


@pytest.fixture
def cpu_copy(monkeypatch):
    """A working set whose share is 10,000 (SHARE_GB), and the encoder's copy
    on the CPU a fake that says what it took and how often it was loaded. No
    MPS here to free a cache of."""
    import device
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", SHARE_GB)
    monkeypatch.setattr(device, "empty_cache", lambda dev=None: None)
    cpu = Tokenized()
    cpu.loads = []
    monkeypatch.setattr(text_embedder, "_load", lambda name, device: cpu.loads.append(
        (name, device)) or cpu)
    monkeypatch.setattr(text_embedder, "_cpu", None)
    return cpu


def test_on_mps_a_forward_takes_no_more_attention_than_its_share(cpu_copy):
    import text_embedder
    mps = Tokenized()
    texts = ([_words(50, i) for i in range(5)] + [_words(100)] + [_words(20, i) for i in range(6)]
             + [_words(101)])
    vectors, left_out = text_embedder.encode(mps, texts, batch_size=4, device="mps", name=NAME)
    # the rungs of this share are 64 and 100 (_rungs), the longest first, each forward's texts
    # times its rung squared within 10,000: 1 × 100², then the eleven of 64 or less, two at a time
    # (2 × 64² = 8,192) with the one left over alone
    assert mps.forwards == [(1, 100)] + [(2, 64)] * 5 + [(1, 64)]
    # the one over the share alone went to the CPU
    assert cpu_copy.forwards == [(1, 101)] and cpu_copy.loads == [(NAME, "cpu")]
    assert left_out == set()
    assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])


def test_the_cpu_copy_is_loaded_once_a_pass_and_given_back_at_its_end(cpu_copy, caplog):
    import device
    import text_embedder
    caplog.set_level(logging.INFO, logger="text_embedder")
    mps = Tokenized()
    with device.heavy_pass("a text pass"):
        for i in range(2):
            text_embedder.encode(mps, [_words(101, i), _words(10, i)], batch_size=4, device="mps",
                                 name=NAME)
        assert cpu_copy.loads == [(NAME, "cpu")]
    assert text_embedder._cpu is None
    assert [r.getMessage() for r in caplog.records if r.name == "text_embedder"] == [
        f"Text embedding model on the CPU released: {NAME}"]
    with device.heavy_pass("the next text pass"):
        text_embedder.encode(mps, [_words(101)], batch_size=4, device="mps", name=NAME)
    assert cpu_copy.loads == [(NAME, "cpu"), (NAME, "cpu")]


def test_a_bio_pass_on_mps_writes_the_bio_over_the_share_from_the_cpu(db, cpu_copy, monkeypatch):
    from enrichment_embeddings import ArtistBioEmbeddingGenerator
    texts = _texts()
    texts[3] = _words(150, 3)
    _bios(db, texts)
    db.commit()
    gen = ArtistBioEmbeddingGenerator(batch_size=4, device="mps")
    _encoder(monkeypatch, gen, Tokenized())
    stats = gen.generate_all(db)
    assert (stats["success"], stats["failed"], "stopped" in stats) == (10, 0, False), stats
    assert _embedded(db, "artist bios") == set(range(10))
    assert cpu_copy.forwards == [(1, 152)]      # that bio alone, with its "Artist: …." words


def _refusals(caplog):
    return [r for r in caplog.records
            if r.name == "text_embedder" and r.getMessage().startswith("Text encoder: mps refused")]


def test_what_mps_refuses_goes_to_the_cpu_said_once_until_a_pass_goes_by_without(cpu_copy,
                                                                                  caplog):
    import device
    import text_embedder
    caplog.set_level(logging.DEBUG, logger="text_embedder")
    refusing = Tokenized(lambda texts, batch_size: True)      # not a text of a few tokens either
    taking = Tokenized()
    texts = [_words(10, i) for i in range(3)]

    def a_pass(*models):
        with device.heavy_pass("a text pass"):
            for model in models:
                vectors, left_out = text_embedder.encode(model, texts, batch_size=4,
                                                         device="mps", name=NAME)
                assert left_out == set()
                assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])

    a_pass(refusing, refusing)
    said = _refusals(caplog)
    assert [r.levelno for r in said] == [logging.WARNING]
    assert said[0].getMessage().startswith(
        "Text encoder: mps refused a text of a few tokens (out of memory on mps: MPS backend out "
        "of memory")
    a_pass(refusing, taking, refusing)      # the same episode, however it alternates
    assert len(_refusals(caplog)) == 1
    a_pass()                                # a pass that encodes no text (a stream's analysis)
    a_pass(refusing)
    assert len(_refusals(caplog)) == 1
    a_pass(taking)                          # a pass that encodes without a refusal ends it
    a_pass(refusing)
    assert len(_refusals(caplog)) == 2


def test_a_text_the_cpu_leaves_out_is_the_one_left_out(cpu_copy):
    import text_embedder
    cpu_copy.full = lambda texts, batch_size: any(LONG in t for t in texts)
    texts = ["A short one.", " ".join([LONG] * 8), "Another short one."]
    vectors, left_out = text_embedder.encode(Tokenized(lambda texts, batch_size: True), texts,
                                             batch_size=4, device="mps", name=NAME)
    assert left_out == {1} and vectors[1] is None
    assert [float(vectors[i][0]) for i in (0, 2)] == pytest.approx([_mark(texts[0]),
                                                                    _mark(texts[2])])


@pytest.mark.parametrize("cycle, collected", [("model_card_data", 0), ("another", 1)])
def test_the_cpu_copy_given_back_at_the_end_of_a_pass_is_freed_then(cpu_copy, monkeypatch,
                                                                    cycle, collected):
    """sentence-transformers' model and its model card refer to each other:
    parted, the copy goes with its last reference; another cycle is collected."""
    import gc
    import weakref
    import device
    import text_embedder

    class Cyclic(Tokenized):
        def __init__(self):
            super().__init__()
            setattr(self, cycle, types.SimpleNamespace(model=self))

    loaded, collections = [], []

    def load(name, device, **kw):
        model = Cyclic()
        loaded.append(weakref.ref(model))
        return model

    monkeypatch.setattr(text_embedder, "_load", load)
    real_collect = gc.collect
    monkeypatch.setattr(gc, "collect", lambda *a: collections.append(1) or real_collect(*a))
    with device.heavy_pass("a text pass"):
        text_embedder.encode(Tokenized(), [_words(101)], batch_size=4, device="mps", name=NAME)
        assert loaded[0]() is not None
    assert loaded[0]() is None and len(collections) == collected


def _a_bin_load_refused(tmp_path, monkeypatch):
    """The CPU copy's load as BGE-M3 ships it, a .bin read by transformers'
    load_state_dict, whose torch.load the system refuses the mmap of its
    2.27 GB (ENOMEM): what reaches the loader is transformers' own OSError."""
    import torch
    from transformers.modeling_utils import load_state_dict
    path = tmp_path / "pytorch_model.bin"
    torch.save({"w": torch.zeros(1)}, path)

    def refused(*a, **kw):
        raise RuntimeError(f"unable to mmap 2271064456 bytes from file <{path}>: "
                           "Cannot allocate memory (12)")

    monkeypatch.setattr(torch, "load", refused)
    return lambda name, device, **kw: load_state_dict(str(path))


@pytest.mark.parametrize("load", ["the allocator", "a .bin's mmap"])
def test_a_cpu_with_no_memory_for_the_copy_stops_the_pass(db, caplog, cpu_copy, monkeypatch,
                                                          tmp_path, load):
    import text_embedder
    _bios(db, _texts())
    db.commit()

    def no_room(name, device, **kw):
        raise RuntimeError("DefaultCPUAllocator: not enough memory: you tried to allocate "
                           "1048576 bytes.")

    monkeypatch.setattr(text_embedder, "_load", no_room if load == "the allocator"
                        else _a_bin_load_refused(tmp_path, monkeypatch))
    gen = PASSES["artist bios"][1](db)
    gen.device = "mps"
    _encoder(monkeypatch, gen, Tokenized(lambda texts, batch_size: True))
    stats = gen.generate_all(db)
    # in the words of the error that says so, not transformers' of a checkpoint
    said = {"the allocator": "DefaultCPUAllocator: not enough memory",
            "a .bin's mmap": "unable to mmap 2271064456 bytes"}[load]
    assert stats["stopped"].startswith(f"out of memory loading {gen.model_name} on the cpu: {said}")
    assert (stats["success"], _embedded(db, "artist bios")) == (0, set())
    # one stop, not an error and a new load for every batch
    assert len(_lines(caplog, "artist bios", logging.ERROR)) == 1


def test_an_mps_node_caps_the_threads_of_its_cpu_inference():
    import hardware_profile

    def threads(device, name="full"):
        return hardware_profile.HardwareProfile(
            name=name, source="auto", device=device, accel_name=None, accel_memory_gb=24.0,
            ram_gb=24.0, cores=10, models="on").torch_cpu_threads

    assert (threads("mps"), threads("mps", "lite"), threads("cpu"), threads("cuda")) == (
        8, 5, 8, None)


def test_a_text_mps_cannot_take_alone_goes_to_the_cpu(cpu_copy):
    import text_embedder
    tight = Tokenized(lambda texts, batch_size: any(LONG in t for t in texts))
    texts = ["A short one.", " ".join([LONG] * 8), "Another short one."]
    vectors, left_out = text_embedder.encode(tight, texts, batch_size=4, device="mps", name=NAME)
    assert left_out == set()
    assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])
    assert cpu_copy.forwards == [(1, 10)]       # that one alone; MPS still took a few tokens


@pytest.mark.parametrize("kind", PASSES)
def test_a_pass_on_a_refusing_mps_is_done_on_the_cpu(db, caplog, cpu_copy, kind, monkeypatch):
    """The Mac's case: every allocation on MPS refused. The pass is done, not
    stopped every half hour."""
    PASSES[kind][0](db, _texts())
    db.commit()
    caplog.set_level(logging.DEBUG)
    gen = PASSES[kind][1](db)
    gen.device = "mps"
    _encoder(monkeypatch, gen, Tokenized(lambda texts, batch_size: True))
    stats = gen.generate_all(db)
    assert (stats["success"], stats["failed"], "stopped" in stats, _embedded(db, kind)) == (
        10, 0, False, set(range(10)))
    assert not _lines(caplog, kind, logging.ERROR)
    done = [m for m in _lines(caplog, kind, logging.INFO) if m.startswith(PASSES[kind][6])]
    assert len(done) == 1 and done[0].startswith(PASSES[kind][7]), done
    assert len(_refusals(caplog)) == 1


def test_a_pass_whose_cpu_cannot_take_a_few_tokens_either_stops(db, caplog, cpu_copy, monkeypatch):
    _bios(db, _texts())
    db.commit()
    cpu_copy.full = lambda texts, batch_size: True
    gen = PASSES["artist bios"][1](db)
    gen.device = "mps"
    _encoder(monkeypatch, gen, Tokenized(lambda texts, batch_size: True))
    stats = gen.generate_all(db)
    assert stats["stopped"].startswith("out of memory on cpu: MPS backend out of memory")
    assert (stats["success"], stats["failed"], _embedded(db, "artist bios")) == (0, 4, set())


def test_on_mps_the_cpu_takes_its_texts_one_at_a_time(cpu_copy):
    """They are the call's longest: padded together they would build their
    mask at texts x length². And one the CPU cannot take costs none of those
    before it: each is its own try."""
    import text_embedder
    texts = [_words(101 + i, i) for i in range(3)] + ["A short one.", _words(104, 9) + " " + LONG]
    cpu_copy.full = lambda texts, batch_size: any(LONG in t for t in texts)
    vectors, left_out = text_embedder.encode(Tokenized(), texts, batch_size=4, device="mps",
                                             name=NAME)
    assert left_out == {4} and vectors[4] is None
    assert [float(v[0]) for v in vectors[:4]] == pytest.approx([_mark(t) for t in texts[:4]])
    # the longest first, each alone; the one that failed tried once, then a text of a few tokens
    assert cpu_copy.forwards == [(1, 105), (1, 3), (1, 103), (1, 102), (1, 101)]


def test_on_mps_the_cache_is_given_back_where_each_forward_ends_and_only_there(cpu_copy,
                                                                                monkeypatch):
    """A forward's scores are PyTorch tensors there and its cache grew across
    forwards of different sizes (12 GiB inside one pass at a relaxed share): it
    is given back where the forward ends. The CPU copy's forwards and the other
    devices' leave the cache alone."""
    import device
    import text_embedder
    events = []
    monkeypatch.setattr(device, "empty_cache", lambda dev=None: events.append(("freed", dev)))

    class Logged(Tokenized):
        def __call__(self, features):
            events.append(("forward", *features["input_ids"].shape))
            return super().__call__(features)

        def encode(self, texts, **kw):
            events.append(("forward", len(texts), max(_tokens(t) for t in texts)))
            return super().encode(texts, **kw)

    texts = ([_words(50, i) for i in range(5)] + [_words(100)] + [_words(20, i) for i in range(6)]
             + [_words(101)])
    text_embedder.encode(Logged(), texts, batch_size=4, device="mps", name=NAME)
    # the forwards of test_on_mps_a_forward_takes_no_more_attention_than_its_share, each then
    # freed; the one text over the share went to the CPU copy, which frees nothing
    shapes = [(1, 100)] + [(2, 64)] * 5 + [(1, 64)]
    assert events == [e for shape in shapes for e in (("forward", *shape), ("freed", "mps"))]
    assert cpu_copy.forwards == [(1, 101)]
    events.clear()
    text_embedder.encode(Logged(), [_words(10)], batch_size=4, device="cuda", name=NAME)
    assert events == [("forward", 1, 10)]


def _reachable(share: float, batch_size: int) -> set:
    """Every shape a forward may have at this share: a rung of its ladder, a
    power of two of texts the batch size and the share allow of it."""
    import text_embedder
    return {(rows, rung) for rung in text_embedder._rungs(share, Tokenized.max_seq_length)
            for rows in (1, 2, 4, 8, 16, 32) if rows <= batch_size and rows * rung ** 2 <= share}


def test_a_forward_on_mps_is_a_shape_of_the_closed_set_within_its_share(monkeypatch):
    """Whatever the lengths, the batch size and the number of texts: every
    text is in one forward or sent to the CPU, a forward is a rung of the ladder
    and a power of two of texts, its texts are whole in the rung, its texts times
    its rung squared fit the share (at the cost charged a score), and a text sent
    to the CPU would not have fit alone."""
    import random
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", "1.5")
    share = 1.5e9 * text_embedder._ATTENTION_SHARE
    heads = 16                                      # Tokenized's
    ladder = text_embedder._rungs(share / (text_embedder._BYTES_PER_SCORE * heads), Tokenized.max_seq_length)
    top = ladder[-1]
    rng = random.Random(7)
    for _ in range(40):
        texts = [_words(rng.randint(3, 600), i) for i in range(rng.randint(1, 40))]
        batch_size = rng.choice([1, 4, 16])
        forwards, too_long = text_embedder._forwards(Tokenized(), texts, batch_size)
        tokens = [_tokens(t) for t in texts]
        assert sorted([i for _, group in forwards for i in group] + too_long) == list(range(len(texts)))
        for rung, group in forwards:
            assert rung in ladder
            assert len(group) <= batch_size and len(group) & (len(group) - 1) == 0
            assert all(tokens[i] <= rung for i in group)
            assert all(tokens[i] > ladder[ladder.index(rung) - 1] for i in group if rung != ladder[0])
            assert len(group) * heads * rung ** 2 * text_embedder._BYTES_PER_SCORE <= share
        for i in too_long:
            assert tokens[i] > top
            assert heads * tokens[i] ** 2 * text_embedder._BYTES_PER_SCORE > share


def _share(working_set_gb: float) -> float:
    import text_embedder
    return working_set_gb * 1e9 * text_embedder._ATTENTION_SHARE / (text_embedder._BYTES_PER_SCORE * 16)


def test_the_shapes_of_a_process_are_a_closed_set_whatever_the_lengths(monkeypatch):
    """The point of the ladder: forwards of any number of calls of any lengths
    make no shape outside the few a machine's share and batch size admit —
    each one is a graph MPS keeps on the host until the process ends."""
    import random
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", "6")
    rng = random.Random(11)
    seen = set()
    for _ in range(300):
        top = rng.choice([100, 400, 1500])
        texts = [_words(rng.randint(3, top), i) for i in range(rng.randint(1, 60))]
        forwards, _ = text_embedder._forwards(Tokenized(), texts, 16)
        seen |= {(len(group), rung) for rung, group in forwards}
    reachable = _reachable(_share(6), 16)
    assert seen <= reachable, sorted(seen - reachable)
    assert len(reachable) == 25
    assert len(seen) >= 22                          # the test did meet the set, not a corner of it


# The shapes a machine's forwards can ever have, at a batch of 16, by its working
# set in GB — 39 at a 24 GB Mac's (19.07), which at the 4 to 7 MB the host keeps a
# shape is ~0.3 GB for good; 62 at a 64 GB Mac's (51.54), 159 at a 512 GB Mac's
# (412.32), where the encoder's own limit ends the ladder at 8,192. Not derived
# from the ladder, so that a finer one (270 shapes: 1.9 GB) cannot pass: changing
# it is a measurement, then this table.
SHAPES_BY_WORKING_SET = {2: 17, 4: 21, 8: 28, 12: 32, 16: 37, 19.07: 39, 24: 43, 32: 50, 48: 59,
                         51.54: 62, 64: 68, 96: 81, 128: 94, 192: 112, 256: 130, 412.32: 159}


@pytest.mark.parametrize("working_set_gb, shapes", SHAPES_BY_WORKING_SET.items())
def test_the_shapes_a_machine_can_ever_have_are_few_and_pinned(working_set_gb, shapes):
    assert len(_reachable(_share(working_set_gb), 16)) == shapes


def test_the_ladder_is_64_128_256_then_steps_of_160_up_to_the_longest_text_the_share_and_the_encoder_admit():
    """Up to the top on any machine: a text between the last step and the top
    is padded to the top and runs alone, so a top far above the last step
    (the ladder of a list ended at 1,856: 3,172 on a 64 GB Mac) made the texts
    there run alone and padded by up to 1,300 tokens."""
    import math
    import text_embedder
    longest = Tokenized.max_seq_length
    assert text_embedder._rungs(_share(19.07), longest) == (
        64, 128, 256, 416, 576, 736, 896, 1056, 1216, 1376, 1536, 1696, 1856, 1929)
    assert text_embedder._rungs(10_000, longest) == (64, 100)       # the share of these tests
    assert text_embedder._rungs(2_000, longest) == (44,)            # nothing below the top
    for working_set_gb in SHAPES_BY_WORKING_SET:
        share = _share(working_set_gb)
        rungs = text_embedder._rungs(share, longest)
        assert rungs[-1] == min(math.isqrt(int(share)), longest)
        assert list(rungs) == sorted(set(rungs))
        steps = [b - a for a, b in zip(rungs[2:-1], rungs[3:-1])]
        assert set(steps) <= {160}, steps
        assert rungs[-1] - rungs[-2] <= 160 or rungs[-2] < 256


def test_the_ladder_never_goes_past_what_the_encoder_takes(cpu_copy, monkeypatch):
    """BGE-M3's position table ends at 8,194 and its tokenizer cuts every text at
    8,192: a text padded past the table is a RuntimeError in the embeddings, not a
    shape. From a working set of 344 GB the share alone would put the top at
    8,195 and more (a 512 GB Mac's is 412): the ladder ends at the encoder's own
    limit, and the longest text the tokenizer leaves is a forward of that rung."""
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", "412.32")
    mps = Tokenized()
    rungs = text_embedder._rungs(_share(412.32), mps.max_seq_length)
    assert rungs[-3:] == (7936, 8096, 8192)
    texts = [_words(8192, 1), _words(8097, 2), _words(4000, 3)]
    forwards, too_long = text_embedder._forwards(mps, texts, 16)
    assert too_long == []
    # the share admits one text of that length at a time; the third is in the rung of 4,096
    assert forwards == [(8192, [0]), (8192, [1]), (4096, [2])]
    vectors, left_out = text_embedder.encode(mps, texts, batch_size=16, device="mps", name=NAME)
    assert left_out == set() and mps.forwards == [(1, 8192), (1, 8192), (1, 4096)]
    assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])


def test_the_share_is_mpss_whatever_attention_it_is_loaded_with(cpu_copy, monkeypatch):
    """MPS builds a forward's attention scores in device memory either way —
    eager's are PyTorch tensors, SDPA's the graph's — so the share belongs to
    the device and does not go with the policy that picks the implementation."""
    import device
    import text_embedder
    monkeypatch.setattr(device, "attn_implementation", lambda d: None)
    mps = Tokenized()
    text_embedder.encode(mps, [_words(50, i) for i in range(5)] + [_words(100)], batch_size=4,
                         device="mps", name=NAME)
    assert mps.forwards == [(1, 100), (2, 64), (2, 64), (1, 64)]


def test_a_query_on_mps_is_a_forward_of_the_closed_set_like_a_pass_texts(cpu_copy):
    """A search query makes no shape of its own: one text, in the rung of its
    length — the first, 64 tokens, for every query up to it."""
    import text_embedder
    mps = Tokenized()
    for n in (3, 10, 40, 64, 70, 99):
        vector = text_embedder.encode_query(mps, _words(n), device="mps", name=NAME)
        assert vector.shape == (1024,) and float(vector[0]) == pytest.approx(_mark(_words(n)))
    # this share's rungs are 64 and 100
    assert mps.forwards == [(1, 64)] * 4 + [(1, 100)] * 2


def test_a_query_the_device_cannot_take_fails_and_never_loads_the_cpu_copy(cpu_copy):
    """A pass gives the CPU copy back at its end and a search is no pass: what
    a query loaded would stay, 2.3 GB, until the next pass ends. The device
    refusing it, or the query over what the share admits alone, is what it
    was before the closed set: no vector."""
    import text_embedder
    with pytest.raises(text_embedder.OutOfMemory):
        text_embedder.encode_query(Tokenized(), _words(150), device="mps", name=NAME)
    with pytest.raises(text_embedder.OutOfMemory):
        text_embedder.encode_query(Tokenized(lambda texts, batch_size: True), _words(10),
                                   device="mps", name=NAME)
    assert cpu_copy.loads == [] and text_embedder._cpu is None
    assert text_embedder._refusing == set()         # a failed search is no refusing episode


def test_a_query_off_mps_is_the_encoders_vector_and_fails_when_the_device_cannot_take_it(cpu_copy):
    """CUDA and the CPU keep nothing per shape: the query goes through
    sentence-transformers' encode as it always did — one text, a vector — and
    out of memory only when a text of a few tokens does not fit either, or when
    this text does not fit alone and that one does."""
    import text_embedder
    vector = text_embedder.encode_query(Encoder(), _words(10), device="cuda", name=NAME)
    assert vector.shape == (1024,) and float(vector[0]) == pytest.approx(_mark(_words(10)))
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    with pytest.raises(text_embedder.OutOfMemory, match="does not fit on cuda alone"):
        text_embedder.encode_query(tight, " ".join([LONG] * 8), device="cuda", name=NAME)
    with pytest.raises(text_embedder.OutOfMemory, match="out of memory on cuda"):
        text_embedder.encode_query(Encoder(lambda texts, batch_size: True), _words(10),
                                   device="cuda", name=NAME)
    assert cpu_copy.loads == [] and text_embedder._cpu is None


def test_the_search_queries_go_through_the_closed_set(cpu_copy, monkeypatch):
    """Discovery's bio and lyrics queries meet the encoder the passes meet, in
    the same forwards."""
    import model_cache
    import search
    from lyrics_embeddings import LyricsEmbeddingGenerator
    model = Tokenized()
    monkeypatch.setattr(model_cache, "get_model", lambda key, factory: types.SimpleNamespace(
        model=model, device="mps", model_name=NAME))
    assert float(search._encode_enrichment_query(_words(10))[0]) == pytest.approx(_mark(_words(10)))
    gen = LyricsEmbeddingGenerator(device="mps")
    _encoder(monkeypatch, gen, model)
    assert float(gen.query_to_embedding(_words(20))[0]) == pytest.approx(_mark(_words(20)))
    assert model.forwards == [(1, 64)] * 2


def test_the_fall_back_to_one_text_at_a_time_stays_on_the_closed_set(cpu_copy):
    """Out of memory, a forward's texts go one at a time, and a text of a few
    tokens tells a full device from a text too long for it: all are shapes of
    the set (this share's rungs are 64 and 100)."""
    import text_embedder
    texts = [_words(30, i) for i in range(4)] + [_words(90, 9)]
    crowded = Tokenized(lambda texts, batch_size: len(texts) > 1)
    vectors, left_out = text_embedder.encode(crowded, texts, batch_size=16, device="mps", name=NAME)
    assert left_out == set()
    assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])
    assert crowded.forwards == [(1, 100), (2, 64), (1, 64), (1, 64), (2, 64), (1, 64), (1, 64)]
    texts = ["A short one.", " ".join([LONG] * 8)]
    tight = Tokenized(lambda texts, batch_size: any(LONG in t for t in texts))
    vectors, left_out = text_embedder.encode(tight, texts, batch_size=16, device="mps", name=NAME)
    assert left_out == set()            # the CPU copy took the one MPS could not
    # both together, that one alone, the text of a few tokens (the canary), the short one's own
    assert tight.forwards == [(2, 64), (1, 64), (1, 64), (1, 64)]
    assert cpu_copy.forwards == [(1, 10)]


def test_a_text_over_its_rung_is_refused_and_never_cropped():
    """torch's pad() with a negative width crops: the vectors would be those of
    fewer tokens, and nothing would say so."""
    import text_embedder
    mps = Tokenized()
    with pytest.raises(ValueError, match="over its rung"):
        text_embedder._padded(mps, [_words(50)], 40)
    assert mps.forwards == []


def test_a_clap_query_is_padded_to_a_rung_after_the_tokenizer():
    """The text tower of the sound search meets a closed set of lengths too: a
    query of any length up to 512 tokens is one of six shapes, its own tokens
    first and the rest the pad token under a mask of 0."""
    import embeddings
    seen = set()
    for n in range(1, 130):
        ids = torch.arange(10, 10 + n).reshape(1, n)
        padded = embeddings._padded_to_rung({"input_ids": ids, "attention_mask": torch.ones_like(ids)}, 1)
        length = padded["input_ids"].shape[1]
        seen.add(length)
        assert padded["input_ids"][0, :n].tolist() == ids[0].tolist()
        assert padded["input_ids"][0, n:].tolist() == [1] * (length - n)
        assert padded["attention_mask"][0].tolist() == [1] * n + [0] * (length - n)
        assert length == next(r for r in embeddings._QUERY_RUNGS if r >= n)
    assert seen == {16, 32, 64, 128, 256}
    long = torch.zeros(1, 600, dtype=torch.long)
    assert embeddings._padded_to_rung({"input_ids": long, "attention_mask": long}, 1)["input_ids"].shape == (1, 600)


def _encodes_the_shared_model(tree) -> list:
    """The lines of `tree` that call encode, encode_query or encode_document on
    something named model, encoder or embedder, or on what get_text_embedder
    returns."""
    import ast
    lines = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"encode", "encode_query", "encode_document"}):
            continue
        receiver = node.func.value
        called = getattr(getattr(receiver, "func", None), "id", None) or \
            getattr(getattr(receiver, "func", None), "attr", None)
        names = {"model", "encoder", "embedder"}
        if (getattr(receiver, "attr", None) in names or getattr(receiver, "id", None) in names
                or called == "get_text_embedder"):
            lines.append(node.lineno)
    return lines


def test_no_module_encodes_with_the_shared_model_off_the_seam():
    """The closed set holds only while every forward of the text encoder goes
    through text_embedder.encode: an encode of the shared encoder anywhere else
    runs a shape of its own, and the host keeps a graph of it until the process
    ends. Three call sites did (the search queries)."""
    import ast
    offenders = []
    for root in (BACKEND, BACKEND.parent / "desktop"):
        for path in sorted(root.rglob("*.py")):
            if path.name == "text_embedder.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            offenders += [f"{path.relative_to(BACKEND.parent)}:{line}"
                          for line in _encodes_the_shared_model(tree)]
    assert offenders == []


def test_the_static_scan_sees_what_it_is_for():
    """The scan above on code that does what it forbids, and not on what it
    does not."""
    import ast
    source = ("gen.model.encode(q)\nself.encoder.encode_query(q)\nget_text_embedder(n, d).encode([q])\n"
              "text.encode('utf-8')\nself.tokenizer.encode(q)\n")
    assert _encodes_the_shared_model(ast.parse(source)) == [1, 2, 3]


def test_the_loaders_kwargs_ask_for_eager_attention_on_mps_alone():
    """SDPA there keeps 8 bytes a score for every shape until the process ends;
    CUDA's and the CPU's keep nothing per shape, and load as they always did."""
    import torch
    import device
    import text_embedder
    assert [device.attn_implementation(d) for d in ("mps", "cuda", "cpu")] == ["eager", None, None]
    kwargs = text_embedder._model_kwargs
    assert kwargs("mps", torch.bfloat16) == {"torch_dtype": torch.bfloat16,
                                             "attn_implementation": "eager"}
    assert kwargs("cuda", torch.bfloat16) == {"torch_dtype": torch.bfloat16}
    assert kwargs("cuda", torch.float16) == {"torch_dtype": torch.float16}
    assert kwargs("cuda", torch.float32) == {} and kwargs("cpu", torch.float32) == {}


def test_the_encoder_is_loaded_with_its_devices_kwargs(monkeypatch, pinned):
    import torch
    import text_embedder
    seen = []
    monkeypatch.setattr(text_embedder, "SentenceTransformer",
                        lambda name, device, **kw: seen.append((name, device, kw)) or object())
    text_embedder._load(NAME, "mps")
    text_embedder._load(NAME, "cpu")        # the pass's CPU copy
    assert seen == [
        (f"{NAME}@{pinned}", "mps", {"model_kwargs": {"torch_dtype": torch.bfloat16,
                                                      "attn_implementation": "eager"},
                                     "local_files_only": True}),
        (f"{NAME}@{pinned}", "cpu", {"model_kwargs": {}, "local_files_only": True})]


@pytest.mark.parametrize("device_name, attention", [("mps", "eager"), ("cpu", None)])
def test_ast_is_loaded_with_its_devices_attention(monkeypatch, device_name, attention):
    """AST's SDPA kept 8 bytes a score for each batch size it ran: 1.7 GB for
    the 12 windows of a track, and its tail of 1 to 11 another each, until the
    process ended."""
    pytest.importorskip("hear21passt")
    import hear21passt.base
    import transformers
    import ensemble_instruments
    import model_cache
    monkeypatch.setattr(model_cache, "_snapshot", lambda name, revision: f"{name}@{revision}")
    seen = []

    class Ast:
        config = types.SimpleNamespace(id2label={0: "Guitar"})

        @classmethod
        def from_pretrained(cls, name, **kw):
            seen.append(kw)
            return cls()

        def to(self, device):
            return self

        def eval(self):
            return self

    class Passt:
        net = types.SimpleNamespace(to=lambda dtype: "net")

        def to(self, device):
            return self

        def eval(self):
            return self

    monkeypatch.setattr(transformers, "ASTForAudioClassification", Ast)
    monkeypatch.setattr(transformers, "ASTFeatureExtractor",
                        types.SimpleNamespace(from_pretrained=lambda name, **kw: object()))
    monkeypatch.setattr(hear21passt.base, "get_basic_model", lambda mode: Passt())
    monkeypatch.setattr(ensemble_instruments, "pinned_passt_checkpoint", lambda: None)
    ensemble_instruments.InstrumentEnsembleTagger(device=device_name).load()
    assert len(seen) == 1 and seen[0]["attn_implementation"] == attention


def _held(lock) -> bool:
    """Whether a thread holds `lock`: another cannot take it. What the probe
    takes it gives back itself — a lock left owned by a thread that ended
    would hang every later test that takes it."""
    free = []

    def probe():
        if lock.acquire(blocking=False):
            lock.release()
            free.append(True)

    t = threading.Thread(target=probe)
    t.start()
    t.join()
    return not free


@pytest.fixture
def factory_lock(monkeypatch):
    """model_cache._factory_lock, a lock of the test's own: should the waits
    the test is about come back, the threads they leave keep that one, and
    the tests after it fail on their own."""
    import model_cache
    monkeypatch.setattr(model_cache, "_factory_lock", threading.RLock())
    return model_cache._factory_lock


def test_the_encoders_loads_wait_for_any_other_load_of_the_process(monkeypatch, factory_lock,
                                                                   pinned):
    """transformers' loading patches process-wide state: the encoder's loads
    take the search models' lock (model_cache._factory_lock) — the CPU copy,
    loaded every pass, without a hub check — and a pass asking for the model a
    search's factory is loading waits on that lock and finds it loaded, where
    a single-flight event of its own had left the two waiting on each other."""
    import text_embedder
    seen = []

    class Loaded:
        def __init__(self, name, device, **kw):
            seen.append((name, device, kw.get("local_files_only"), _held(factory_lock)))

    monkeypatch.setattr(text_embedder, "SentenceTransformer", Loaded)
    monkeypatch.setattr(text_embedder, "_cpu", None)
    monkeypatch.setattr(text_embedder, "_cache", {})
    text_embedder._cpu_copy(NAME)
    text_embedder._end_pass()
    assert seen == [(f"{NAME}@{pinned}", "cpu", True, True)]

    # a search's factory holds the lock while it loads; a pass asks meanwhile
    passes, searched = [], []
    asking = threading.Thread(target=lambda: passes.append(
        text_embedder.get_text_embedder(NAME, "cpu")), daemon=True)

    def factory():
        with factory_lock:
            asking.start()
            asking.join(0.2)
            searched.append((asking.is_alive(), text_embedder.get_text_embedder(NAME, "cpu")))

    loading = threading.Thread(target=factory, daemon=True)
    loading.start()
    loading.join(10)
    asking.join(10)
    # neither waits for the other: the pass waited on the lock, holding nothing
    assert not loading.is_alive() and not asking.is_alive()
    assert searched[0][0] and passes == [searched[0][1]]
    assert seen[1:] == [(f"{NAME}@{pinned}", "cpu", True, True)]    # one load, the lock held


@pytest.mark.parametrize("which", ["clap", "instruments"])
def test_clap_and_the_instrument_pair_load_under_the_same_lock(monkeypatch, factory_lock, which):
    """Loaded from a pass (a stream's analysis, the run) beside a search's
    load, they would race it as the text encoder would: a pass's load holds
    the lock, and a search's factory, which holds it already, takes it
    again."""
    import model_cache
    monkeypatch.setitem(model_cache.HUB_REVISIONS, "clap", "0" * 40)
    monkeypatch.setattr(model_cache, "_snapshot", lambda name, revision: f"{name}@{revision}")
    held = []

    def loading():
        held.append(_held(factory_lock))
        return object()

    if which == "clap":
        import clap_model
        monkeypatch.setattr(clap_model, "_cache", {})
        monkeypatch.setattr(clap_model, "ClapProcessor", types.SimpleNamespace(
            from_pretrained=lambda name, **kw: loading()))
        monkeypatch.setattr(clap_model, "ClapModel", types.SimpleNamespace(
            from_pretrained=lambda name, torch_dtype, **kw: types.SimpleNamespace(
                to=lambda device: types.SimpleNamespace(eval=lambda: None))))
        get, drop = lambda: clap_model.get_clap_model("clap", "cpu"), clap_model._cache.clear
    else:
        import ensemble_instruments
        import instrument_tagger
        monkeypatch.setattr(instrument_tagger, "_cache", {})

        class Pair:
            def __init__(self, device):
                pass

            def load(self):
                loading()

        monkeypatch.setattr(ensemble_instruments, "InstrumentEnsembleTagger", Pair)
        get = lambda: instrument_tagger.get_instrument_tagger("cpu")
        drop = instrument_tagger._cache.clear
    first = get()                                   # a pass's, holding no lock
    assert get() == first                           # the same
    drop()
    searched = []

    def search():
        with factory_lock:                          # the search's factory
            searched.append(get())

    t = threading.Thread(target=search, daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive() and len(searched) == 1
    assert held == [True, True]                     # a load each, the lock held


def test_the_systems_own_out_of_memory_is_out_of_memory(tmp_path, monkeypatch):
    """A weights file's mmap that ENOMEM refuses — the CPU copy's load on a
    Mac out of memory — is no other failure, re-raised by transformers too:
    the words of the error that says so, read down the chain its traceback
    shows."""
    import errno
    import device
    enomem = OSError(errno.ENOMEM, "Cannot allocate memory")
    mmap = RuntimeError("unable to mmap 2271064456 bytes from file </x>: Cannot allocate "
                        "memory (12)")
    assert device.out_of_memory(enomem) == "[Errno 12] Cannot allocate memory"
    assert device.out_of_memory(mmap) == str(mmap)
    assert device.out_of_memory(OSError(errno.ENOENT, "No such file or directory")) is None
    with pytest.raises(OSError) as raised:
        _a_bin_load_refused(tmp_path, monkeypatch)(NAME, "cpu")
    assert raised.value.errno is None
    assert device.out_of_memory(raised.value).startswith("unable to mmap 2271064456 bytes")

    def raised_over(over, then):
        try:
            try:
                raise over
            except Exception:
                then()
        except Exception as e:
            return e

    def plain():
        raise ValueError("another failure")

    def from_none():
        raise ValueError("another failure") from None

    def from_full():
        raise ValueError("another failure") from MemoryError("Cannot allocate memory")

    assert device.out_of_memory(raised_over(MemoryError(), plain)) == "MemoryError"
    assert device.out_of_memory(raised_over(KeyError("a key"), from_full)) == (
        "Cannot allocate memory")
    assert device.out_of_memory(raised_over(MemoryError(), from_none)) is None
    assert device.out_of_memory(raised_over(KeyError("a key"), plain)) is None


@pytest.fixture
def no_collection():
    """The cyclic collector off, and as it was after: what the test lets go
    is freed by its last reference, or kept."""
    import gc
    was = gc.isenabled()
    gc.disable()
    yield
    if was:
        gc.enable()


def test_a_try_out_of_memory_leaves_nothing_of_itself_kept(cpu_copy, monkeypatch, no_collection):
    """Only the words of an out of memory are kept: the error's traceback
    holds the frames of the try that failed and what they allocated, which
    the retry after it needs freed — at once, not at a collection."""
    import weakref
    import text_embedder
    allocated = []

    class Activations:
        pass

    def failing(*a, **kw):
        activations = Activations()
        allocated.append(weakref.ref(activations))
        raise RuntimeError("MPS backend out of memory (MPS allocated: 1.36 GiB, other "
                           "allocations: 31.94 GiB, max allowed: 30.19 GiB)")

    monkeypatch.setattr(text_embedder, "_load", failing)
    vectors, why = text_embedder._encoded(types.SimpleNamespace(encode=failing), ["a"], 1)
    try:
        text_embedder._cpu_copy(NAME)
    except text_embedder.OutOfMemory as e:
        stopped = str(e)
    assert len(allocated) == 2 and [kept() for kept in allocated] == [None, None]
    assert vectors is None and why.startswith("MPS backend out of memory")
    assert stopped.startswith(f"out of memory loading {NAME} on the cpu: MPS backend")


def test_a_refusal_said_keeps_nothing_of_the_pass(cpu_copy, monkeypatch, caplog, no_collection):
    """The refusal's line keeps the words of the error, not the error: a log
    handler that keeps its records (pytest's own, a buffer) would keep the
    error's frames, and with them the CPU copy the pass gave back. The copy
    goes by its last reference — no collection, the pass end's own included,
    which would also free an error kept in a cycle."""
    import gc
    import weakref
    import device
    import text_embedder
    caplog.set_level(logging.WARNING, logger="text_embedder")
    copies, collections = [], []
    real_collect = gc.collect
    monkeypatch.setattr(gc, "collect", lambda *a: collections.append(1) or real_collect(*a))

    def load(name, device, **kw):
        copy = Tokenized()
        copies.append(weakref.ref(copy))
        return copy

    monkeypatch.setattr(text_embedder, "_load", load)
    with device.heavy_pass("a text pass"):
        vectors, left_out = text_embedder.encode(Tokenized(lambda texts, batch_size: True),
                                                 [_words(10)], batch_size=4, device="mps",
                                                 name=NAME)
    assert left_out == set() and len(_refusals(caplog)) == 1
    assert len(copies) == 1 and copies[0]() is None and collections == []


@pytest.mark.parametrize("kind", [*PASSES, "audio"])
def test_a_new_model_record_is_committed_at_once(db, scratch_dsn, kind):
    """The run gives way at its seams: a record left uncommitted there would
    hold another pass's insert of the same id, while the run waits for that
    pass (device.give_way)."""
    import database
    from sqlalchemy import text
    if kind == "audio":
        from embeddings import AudioEmbeddingGenerator
        AudioEmbeddingGenerator(device="cpu")._get_or_create_embedding_model(db)
    else:
        PASSES[kind][1](db)._get_or_create_model_record(db)
    other = database.make_engine(scratch_dsn)
    try:
        with other.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM embedding_models")).scalar() == 1
    finally:
        other.dispose()


def _merge_away(dsn: str, kind: str, i: int, into: int) -> None:
    """What the canon does to the i-th row's owner, committed: a track merged
    into the into-th (canon.identity._update_track_uuid, the one track merge);
    an artist or a genre removed, as its merge removes the loser's row."""
    import database
    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(dsn)
    session = sessionmaker(bind=engine)()
    try:
        if kind in ("track metadata", "lyrics"):
            from canon.identity import _update_track_uuid
            assert _update_track_uuid(session, _id(i), _id(into)) == str(_id(into))
        else:
            table = "artists" if kind == "artist bios" else "genres"
            session.execute(text(f"DELETE FROM {table} WHERE id = :id"), {"id": _id(i)})
        session.commit()
    finally:
        session.close()
        engine.dispose()


@pytest.mark.parametrize("kind", PASSES)
def test_an_owner_merged_while_its_batch_is_encoded_leaves_the_rest_written(db, caplog, kind,
                                                                            scratch_dsn):
    """The canon merges the second row's owner while the pass encodes its
    batch (MASTER-PI F23, B-210): that row is not written — its survivor holds
    its own —, the rest of the batch and the batches after it are, and nothing
    fails: until 2026-12-01 its failed flush took the session with it, and the
    eleven saves after it failed, or rolled the first row of the batch back
    while counting it written."""
    PASSES[kind][0](db, _texts())
    db.commit()
    caplog.set_level(logging.INFO)
    merged = []

    def merge_once(texts, batch_size):
        if not merged:
            _merge_away(scratch_dsn, kind, 1, 5)
            merged.append(texts)
        return False

    stats = _run(db, kind, Encoder(merge_once))
    assert (stats["success"], stats["failed"], "stopped" in stats) == (9, 0, False), stats
    assert _embedded(db, kind) == set(range(10)) - {1}
    assert not _lines(caplog, kind, logging.ERROR)
    assert any("merged, removed or embedded while" in m for m in _lines(caplog, kind, logging.INFO))


def test_a_merge_that_commits_while_the_batch_is_written_is_waited_for_and_skipped(db, caplog,
                                                                                    scratch_dsn):
    """The merge is still open when the batch is written: the write waits
    for it on the track's row, which it takes FOR KEY SHARE, and skips the
    track the merge removed — never a row whose owner went under it."""
    import psycopg2
    PASSES["track metadata"][0](db, _texts())
    db.commit()
    merge = psycopg2.connect(scratch_dsn)
    watch = psycopg2.connect(scratch_dsn)
    watch.autocommit = True
    done = threading.Event()

    def commit_once_the_write_waits():
        # PostgreSQL says no word when a backend begins to wait for a lock:
        # its activity row is read until it does (bounded)
        with watch.cursor() as cur:
            for _ in range(400):
                cur.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                            "AND datname = current_database()")
                if cur.fetchone()[0]:
                    break
                done.wait(0.05)
        merge.commit()
        done.set()

    opened = []

    def open_merge(texts, batch_size):
        if not opened:
            opened.append(texts)
            with merge.cursor() as cur:
                cur.execute("DELETE FROM tracks WHERE id = %s", (str(_id(1)),))
            threading.Thread(target=commit_once_the_write_waits, daemon=True).start()
        return False

    try:
        stats = _run(db, "track metadata", Encoder(open_merge))
        assert done.wait(20)
    finally:
        merge.close()
        watch.close()
    assert (stats["success"], stats["failed"]) == (9, 0), stats
    assert _embedded(db, "track metadata") == set(range(10)) - {1}
    assert not _lines(caplog, "track metadata", logging.ERROR)
