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
it. One model, the lane's (B-25): a text past what several may take goes
alone, a text over what the device takes alone is left out, and a device that
refuses a text of a few tokens stops the pass — a copy of the encoder on the
CPU took them until 2026-12-05. No text of a pass is over that: a pass chunks
its texts by the encoder's own count (text_embedder.chunked), and a query is
cut to its index's chunk (encode_query, B-18).

On a CPU a forward is a run of texts of about one length (B-329): a CPU pays
for a forward's padding as for its words, and for reading the encoder's
weights once a forward.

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
# 10,000 for a forward's texts times its padded length squared: four texts of
# 50 tokens, sixteen of 25 — and 40,000 for a text alone (10 bytes a score),
# up to 200 tokens
SHARE_GB = "0.0512"
# An 8 GB Mac's working set: a chunk of 2,000 tokens alone is within its share
SMALL_MAC_GB = "5.72"
# A character of a script written without spaces: a token each, a word of
# them as many tokens as characters
CJK = "字"
PAD = 1


class Encoder:
    """sentence-transformers' encode, as the passes call it; out of memory
    whenever `full(texts, batch_size)` says so. Its preprocess tokenizes a
    word a token — a character of CJK one each — and two for the ends, as
    sentence-transformers' does."""

    def __init__(self, full=lambda texts, batch_size: False):
        self.full, self.calls, self.texts = full, [], []

    def preprocess(self, texts):
        longest = max(map(_tokens, texts), default=0)
        ids = torch.full((len(texts), longest), PAD)
        mask = torch.zeros(len(texts), longest, dtype=torch.long)
        for row, text in enumerate(texts):
            mask[row, :_tokens(text)] = 1
            ids[row, :_tokens(text)] = zlib.crc32(text.encode()) % 1000 + 2      # its mark, not PAD
        return {"input_ids": ids, "attention_mask": mask}

    def encode(self, texts, batch_size, show_progress_bar, normalize_embeddings):
        self.calls.append((len(texts), batch_size))
        self.texts += texts
        if self.full(texts, batch_size):
            raise RuntimeError(FULL)
        return np.stack([_vector(_mark(t)) for t in texts])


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
        return super().preprocess(texts)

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
        self.texts += self._texts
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
    return sum(len(w) if w.startswith(CJK) else 1 for w in text.split()) + 2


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


def _genre_pass(db, device_name="cpu"):
    from enrichment_embeddings import GenreDescEmbeddingGenerator
    return GenreDescEmbeddingGenerator(batch_size=4, device=device_name)


def _bio_pass(db, device_name="cpu"):
    from enrichment_embeddings import ArtistBioEmbeddingGenerator
    return ArtistBioEmbeddingGenerator(batch_size=4, device=device_name)


def _lyrics_pass(db, device_name="cpu"):
    from lyrics_embeddings import LyricsEmbeddingGenerator
    return LyricsEmbeddingGenerator(batch_size=4, device=device_name)


def _text_pass(db, device_name="cpu"):
    from text_embeddings import TextEmbeddingGenerator
    return TextEmbeddingGenerator(batch_size=4, device=device_name)


# (rows, generator, the rows embedded, the chunks' text and vector, its logger,
# the end line's heads: stopped and done, and the done line of ten)
PASSES = {
    "genre wikis": (_genres, _genre_pass, "SELECT DISTINCT genre_id FROM genre_desc_embeddings",
                    None,       # a genre's vector keeps its text's digest, never a chunk (Last.fm's)
                    "enrichment_embeddings", "Genre desc embeddings stopped: ",
                    "Genre desc embeddings done: ",
                    "Genre desc embeddings done: 10 genres, 10 chunks, 0 failed"),
    "artist bios": (_bios, _bio_pass, "SELECT DISTINCT artist_id FROM artist_bio_embeddings",
                    None,       # a bio's vector keeps its text's digest, never a chunk (Last.fm's)
                    "enrichment_embeddings", "Artist bio embeddings stopped: ",
                    "Artist bio embeddings done: ",
                    "Artist bio embeddings done: 10 artists, 10 chunks, 0 failed"),
    "lyrics": (_lyrics, _lyrics_pass, "SELECT DISTINCT track_id FROM lyrics_embeddings",
               None,                     # a lyric's vector keeps its text's hash, never a chunk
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


def _run(db, kind, encoder, device_name="cpu"):
    import text_embedder
    gen = PASSES[kind][1](db, device_name)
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


@pytest.fixture(autouse=True)
def roomy(monkeypatch):
    """What this machine has left is no matter to a stand-in's load."""
    import model_cache
    monkeypatch.setattr(model_cache, "ask_room", lambda model: None)


# A CPU's run of four texts of one length is the batch's forward
@pytest.mark.parametrize("device_name", ["cuda", "cpu"])
@pytest.mark.parametrize("kind", PASSES)
def test_a_pass_the_full_device_stops_says_so_once_and_leaves_the_rest_to_the_next(db, caplog,
                                                                                   kind, device_name):
    PASSES[kind][0](db, _texts())
    db.commit()
    caplog.set_level(logging.DEBUG)
    full = Encoder(lambda texts, batch_size: True)
    stats = _run(db, kind, full, device_name)
    # tried at its batch size, then its first text alone, then a text of a few tokens — and no
    # batch after it
    assert full.calls == [(4, 4), (1, 1), (1, 1)]
    assert stats["stopped"].startswith(f"out of memory on {device_name}: MPS backend out of memory")
    assert (stats["success"], stats["failed"], _embedded(db, kind)) == (0, 4, set())
    errors = _lines(caplog, kind, logging.ERROR)
    assert len(errors) == 1 and errors[0].startswith(PASSES[kind][5]), errors
    assert not [m for m in _lines(caplog, kind, logging.INFO) if m.startswith(PASSES[kind][6])]
    # the next pass selects them all again
    caplog.clear()
    stats = _run(db, kind, Encoder(), device_name)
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
def test_a_pass_keeps_no_encoder_of_its_own_across_its_seams(db, kind, monkeypatch):
    """MODELS-RUN-1's rule (B-195), the chunking passes' too: at a seam —
    where a wait for the music gives the encoder back — nothing of the
    pass's frame holds the encoder its batches used, so a give-back frees
    it. The module's cache is its one owner."""
    import gc
    import weakref
    import text_embedder
    PASSES[kind][0](db, _texts())
    db.commit()
    gen = PASSES[kind][1](db)
    key = (gen.model_name, gen.device)
    monkeypatch.setitem(text_embedder._cache, key, Encoder())
    kept = []

    def a_give_back():
        used = weakref.ref(text_embedder._cache.pop(key))
        gc.collect()
        kept.append(used() is not None)
        text_embedder._cache[key] = Encoder()
        return False
    stats = gen.generate_all(db, cancel_flag=a_give_back)
    assert len(kept) >= 3 and not any(kept)
    assert stats["success"] == 10 and _embedded(db, kind) == set(range(10))


@pytest.mark.parametrize("device_name, tries, said", [
    # the long text's batch at its size, then one text at a time — the long one, a text of a
    # few tokens after it, the other three — and the batches after it at their size
    ("cuda", [(4, 4), (1, 1), (1, 1), (1, 1), (1, 1), (1, 1), (4, 4), (2, 4)],
     ["Text encoder out of memory on cuda at 4 texts a batch: such a batch goes one text at a "
      "time"]),
    # the long text's batch in two runs: the three short ones, then the long one alone and a
    # text of a few tokens after it — no batch to fall back from; the runs after it whole
    ("cpu", [(3, 3), (1, 1), (1, 1), (4, 4), (2, 2)], []),
])
@pytest.mark.parametrize("kind", PASSES)
def test_a_text_that_does_not_fit_alone_fails_its_row_and_the_rest_are_written(db, caplog, kind,
                                                                               device_name, tries,
                                                                               said):
    PASSES[kind][0](db, _texts(0))
    db.commit()
    caplog.set_level(logging.DEBUG)
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    stats = _run(db, kind, tight, device_name)
    assert (stats["success"], stats["failed"], "stopped" in stats) == (9, 1, False), stats
    assert _embedded(db, kind) == set(range(1, 10))     # the long one alone left out
    assert tight.calls == tries, tight.calls
    assert not _lines(caplog, kind, logging.ERROR)
    warned = [m for m in _lines(caplog, kind, logging.WARNING) if "finished with failures" in m]
    assert len(warned) == 1, warned
    assert [r.getMessage() for r in caplog.records
            if r.name == "text_embedder" and r.levelno == logging.WARNING] == said


@pytest.mark.parametrize("device_name", ["cuda", "cpu"])
@pytest.mark.parametrize("kind", PASSES)
def test_a_batch_of_long_texts_only_fails_its_rows_and_the_pass_goes_on(db, caplog, kind,
                                                                        device_name):
    """The rows a pass left out come first in the next (the selection is by
    id): a batch may hold nothing but texts too long for what the device has
    free. Its texts fail, never the device: the pass goes on past it."""
    PASSES[kind][0](db, _texts(0, 1, 2, 3))
    db.commit()
    caplog.set_level(logging.DEBUG)
    stats = _run(db, kind, Encoder(lambda texts, batch_size: any(LONG in t for t in texts)),
                 device_name)
    assert (stats["success"], stats["failed"], "stopped" in stats) == (6, 4, False), stats
    assert _embedded(db, kind) == set(range(4, 10))
    assert not _lines(caplog, kind, logging.ERROR)


@pytest.mark.parametrize("device_name, tries", [
    # the first batch's four artists, five chunks, at once; then one at a time, a text of a few
    # tokens after the one that did not fit; the batches after it at their size
    ("cuda", [(5, 4)] + [(1, 1)] * 6 + [(4, 4), (2, 4)]),
    # the first batch's three one-chunk artists, then the two chunks of about one length together,
    # then one at a time, a text of a few tokens after the one that did not fit; the runs after it
    ("cpu", [(3, 3), (2, 2), (1, 1), (1, 1), (1, 1), (4, 4), (2, 2)]),
])
def test_a_row_of_several_chunks_fails_whole_when_one_does_not_fit(db, caplog, device_name, tries):
    """A bio long enough for two chunks, the second too long for what the
    device has free: the artist is written with neither — a row with a chunk
    is a row embedded, never selected again — and the others are written."""
    words = [f"w{i}" for i in range(2100)] + [LONG]
    texts = _texts()
    texts[2] = " ".join(words)
    _bios(db, texts)
    db.commit()
    caplog.set_level(logging.DEBUG)
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    stats = _run(db, "artist bios", tight, device_name)
    assert tight.calls == tries, tight.calls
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
                    "text_rule) VALUES (:a, :m, CAST(:v AS vector), 0, 1)"),
               {"a": _id(0), "m": model,
                "v": "[" + ",".join(str(x) for x in _vector(_mark(old))) + "]"})
    db.commit()

    def rows():
        return sorted(db.execute(text("SELECT artist_id, (vector::real[])[1], text_rule "
                                      "FROM artist_bio_embeddings")).fetchall())

    assert gen.generate_all(db, limit=2)["success"] == 2
    assert [(r[0], r[2]) for r in rows()] == [(_id(0), 1), (_id(1), BIO_TEXT_RULE),
                                              (_id(2), BIO_TEXT_RULE)]
    assert gen.generate_all(db)["success"] == 1
    made = rows()
    assert [(r[0], r[2]) for r in made] == [(_id(i), BIO_TEXT_RULE) for i in range(3)]
    for i, row in enumerate(made):
        assert abs(row[1] - _mark(f"Artist: demo-artist-{i}. A synthetic bio, number {i}.")) < 1e-6
    assert _embedded(db, "artist bios") == {0, 1, 2}
    assert gen.generate_all(db)["processed"] == 0


def test_a_batch_of_one_text_that_does_not_fit_is_tried_alone_once():
    import text_embedder
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    vectors, left_out = text_embedder.encode(tight, [" ".join([LONG] * 40)], batch_size=4,
                                             device="cuda")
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
        text_embedder.encode(Naming(), ["A short one."], batch_size=4, device="cuda")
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
                         device="cuda")
    assert events == [2, "freed", 1, "freed", 1, 1]


def test_the_fall_back_to_one_text_at_a_time_is_said_once_a_process(caplog):
    import text_embedder
    caplog.set_level(logging.DEBUG, logger="text_embedder")
    tight = Encoder(lambda texts, batch_size: len(texts) > 1)     # every text fits alone
    for _ in range(2):
        vectors, left_out = text_embedder.encode(tight, ["A first.", "A second."], batch_size=2,
                                                 device="cuda")
        assert left_out == set() and [float(v[0]) for v in vectors] == pytest.approx(
            [_mark("A first."), _mark("A second.")])
    said = [r.levelno for r in caplog.records if r.name == "text_embedder"]
    assert said == [logging.WARNING, logging.DEBUG], said


@pytest.mark.parametrize("lengths, batch_size, runs", [
    ([100, 40, 124, 49, 300, 50, 126, 125], 16, [[1, 3, 5], [0, 2, 7], [6], [4]]),
    ([50, 50, 50], 2, [[0, 1], [2]]),           # never more than the caller's batch
    ([60, 61, 62], 1, [[0], [1], [2]]),
    ([], 16, []),
])
def test_on_a_cpu_a_forward_is_a_run_of_texts_of_about_one_length(lengths, batch_size, runs):
    """Sorted by tokens, a run goes on while its longest is within the spread
    of its shortest — 25 %, the measured one (HARDWARE-TIERS § 7): 50 joins
    40, 126 does not join 100."""
    import text_embedder
    assert text_embedder._runs(lengths, batch_size) == runs


@pytest.mark.parametrize("device_name, forwards", [
    # 7, 12, then 40-42 together, 90, 300: runs of about one length
    ("cpu", [(1, 1), (1, 1), (3, 3), (1, 1), (1, 1)]),
    ("cuda", [(7, 16)]),            # the caller's batch
])
def test_the_forwards_follow_the_device_the_encoder_runs_on(device_name, forwards):
    """B-329: a CPU pays for a forward's padding as for its words — a bio took
    17.7 s in a pass's padded forward on a Pi 5, 8.6 s alone, the same vector
    (INT8-EMBED-1) — and for reading the weights once a forward, which short
    texts of one length share. So on a CPU every caller's texts go in runs of
    about one length; a GPU keeps the caller's batches. Each vector comes back
    in its text's place."""
    import text_embedder
    texts = [_words(n, i) for i, n in enumerate((40, 7, 300, 41, 12, 42, 90))]
    encoder = Encoder()
    vectors, left_out = text_embedder.encode(encoder, texts, batch_size=16, device=device_name)
    assert encoder.calls == forwards
    assert left_out == set()
    assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])


def test_on_a_cpu_the_text_that_does_not_fit_alone_is_left_out_and_the_rest_encoded_once(caplog):
    """A long text runs alone: out of memory, it has no batch to fall back
    from — it is tried against the text of a few tokens and left out, the run
    of the short ones around it is encoded once, and no fall-back is said."""
    import text_embedder
    caplog.set_level(logging.DEBUG, logger="text_embedder")
    texts = ["A first.", " ".join([LONG] * 40), "A third."]
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    vectors, left_out = text_embedder.encode(tight, texts, batch_size=16, device="cpu")
    assert left_out == {1} and vectors[1] is None
    assert [float(vectors[i][0]) for i in (0, 2)] == pytest.approx([_mark(texts[0]), _mark(texts[2])])
    assert tight.texts == [texts[0], texts[2], texts[1], text_embedder._CANARY]
    assert not [r for r in caplog.records if r.name == "text_embedder" and r.levelno >= logging.WARNING]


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
    monkeypatch.setattr(model_cache, "fetch", lambda name: None)
    monkeypatch.setattr(model_cache, "_snapshot", lambda name, revision: f"{name}@{revision}")
    return "0" * 40


@pytest.fixture
def mps_share(monkeypatch):
    """A working set whose share is 10,000 for several texts and 40,000 for a
    text alone (SHARE_GB), no MPS here to free a cache of — and no load of
    the encoder at all: one model, the lane's, which the test hands over
    (B-25: a copy of it on the CPU took what MPS should not, 2.3 GB more)."""
    import device
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", SHARE_GB)
    monkeypatch.setattr(device, "empty_cache", lambda dev=None: None)

    def a_second_copy(name, device):
        raise AssertionError(f"{name} loaded on {device}: a second copy of the encoder")

    monkeypatch.setattr(text_embedder, "_load", a_second_copy)


def test_on_mps_a_forward_takes_no_more_attention_than_its_share(mps_share):
    import text_embedder
    mps = Tokenized()
    texts = ([_words(50, i) for i in range(5)] + [_words(100)] + [_words(20, i) for i in range(6)]
             + [_words(101), _words(201)])
    vectors, left_out = text_embedder.encode(mps, texts, batch_size=4, device="mps")
    # the rungs of this share are 64, 128 and 200 (_rungs at 40,000), the longest first: the two
    # of 128 alone — no forward of several within 10,000 holds one — then the eleven of 64 or
    # less two at a time (2 × 64² = 8,192), the one left over alone
    assert mps.forwards == [(1, 128), (1, 128)] + [(2, 64)] * 5 + [(1, 64)]
    # the one over what the device takes alone is left out, on the device's word alone
    assert left_out == {13} and vectors[13] is None
    assert [float(v[0]) for v in vectors[:13]] == pytest.approx([_mark(t) for t in texts[:13]])


def test_a_bio_pass_on_mps_writes_the_bio_over_the_share_alone_on_the_device(db, mps_share,
                                                                            monkeypatch):
    from enrichment_embeddings import ArtistBioEmbeddingGenerator
    texts = _texts()
    texts[3] = _words(150, 3)
    _bios(db, texts)
    db.commit()
    gen = ArtistBioEmbeddingGenerator(batch_size=4, device="mps")
    mps = Tokenized()
    _encoder(monkeypatch, gen, mps)
    stats = gen.generate_all(db)
    assert (stats["success"], stats["failed"], "stopped" in stats) == (10, 0, False), stats
    assert _embedded(db, "artist bios") == set(range(10))
    assert mps.forwards.count((1, 200)) == 1    # that bio alone, with its "Artist: …." words


def test_a_text_is_chunked_by_the_encoders_own_count():
    """A chunk is at most its tokens as the encoder counts them, where the old
    estimate (a word three quarters of a token) let a text of an unspaced
    script through whole: one word, up to the encoder's 8,192. The chunks are
    as even as the words allow, and a word longer than a chunk is cut where
    the chunk is full, its rest going on in the next."""
    import text_embedder
    model = Encoder()
    assert text_embedder.chunked(model, "A  short\ntext.", 2000) == ["A  short\ntext."]
    assert text_embedder.chunked(model, "  ", 2000) == []
    words = [f"w{i}" for i in range(5000)]
    chunks = text_embedder.chunked(model, " ".join(words), 2000)
    assert [_tokens(c) for c in chunks] == [1669, 1669, 1668]
    assert " ".join(chunks) == " ".join(words)
    bio = "Artist: demo-artist-0. " + CJK * 5000 + " and after it"
    chunks = text_embedder.chunked(model, bio, 2000)
    assert [_tokens(c) for c in chunks] == [2000, 2000, 1011]
    assert chunks[0] == "Artist: demo-artist-0. " + CJK * 1996
    assert " ".join(chunks).replace(CJK + " " + CJK, CJK * 2) == bio


def test_a_bio_of_an_unspaced_script_is_embedded_on_a_small_mac_with_no_copy_of_the_encoder(
        db, mps_share, monkeypatch):
    """B-25: such a bio was one chunk of up to 8,192 tokens, over the share of
    a text alone on every Mac but the largest, and a pass of 500 bios loaded the
    CPU copy at its third batch. Chunked by the encoder's count, each chunk is
    a forward of one text on an 8 GB Mac's share."""
    import text_embedder
    from sqlalchemy import text
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", SMALL_MAC_GB)
    texts = _texts()
    texts[1] = CJK * 5000
    _bios(db, texts)
    db.commit()
    gen = _bio_pass(db)
    gen.device = "mps"
    mps = Tokenized()
    _encoder(monkeypatch, gen, mps)
    stats = gen.generate_all(db)
    assert (stats["success"], stats["failed"], "stopped" in stats) == (10, 0, False), stats
    # by the rows alone: a chunk's text is kept to 500 characters, the fake's vector is of it whole
    written = dict(db.execute(text("SELECT artist_id, count(*) FROM artist_bio_embeddings "
                                   "GROUP BY artist_id")).fetchall())
    assert written == {_id(i): 3 if i == 1 else 1 for i in range(10)}
    longest = text_embedder._rungs(5.72e9 * text_embedder._ATTENTION_SHARE
                                   / (text_embedder._BYTES_PER_SCORE_ALONE * 16), 8192)
    assert max(rung for _, rung in mps.forwards) == 2016 < longest[-1]
    assert max(map(_tokens, mps.texts)) == 2000


def test_a_text_mps_cannot_take_alone_is_left_out(mps_share):
    import text_embedder
    tight = Tokenized(lambda texts, batch_size: any(LONG in t for t in texts))
    texts = ["A short one.", " ".join([LONG] * 8), "Another short one."]
    vectors, left_out = text_embedder.encode(tight, texts, batch_size=4, device="mps")
    assert left_out == {1} and vectors[1] is None
    assert [float(vectors[i][0]) for i in (0, 2)] == pytest.approx([_mark(texts[0]),
                                                                    _mark(texts[2])])


@pytest.mark.parametrize("kind", PASSES)
def test_a_pass_on_a_refusing_mps_stops_as_on_any_device(db, caplog, mps_share, kind, monkeypatch):
    """The Mac's case: every allocation on MPS refused, a text of a few tokens
    too. The pass stops with one line, as on a full card, and what it did not
    embed is selected again by the next — where the encoder's copy on the CPU
    took it all, 2.3 GB more of the memory MPS had just found full."""
    PASSES[kind][0](db, _texts())
    db.commit()
    gen = PASSES[kind][1](db)
    gen.device = "mps"
    _encoder(monkeypatch, gen, Tokenized(lambda texts, batch_size: True))
    stats = gen.generate_all(db)
    assert stats["stopped"].startswith("out of memory on mps: MPS backend out of memory")
    assert (stats["success"], stats["failed"], _embedded(db, kind)) == (0, 4, set())
    errors = _lines(caplog, kind, logging.ERROR)
    assert len(errors) == 1 and errors[0].startswith(PASSES[kind][5]), errors


@pytest.mark.parametrize("cycle, parted", [("model_card_data", True), ("another", False)])
def test_the_encoder_given_back_is_parted_from_its_model_card(monkeypatch, no_collection, cycle,
                                                               parted):
    """sentence-transformers' model and its model card refer to each other:
    parted, the model goes with its last reference; another cycle waits for
    model_cache's give-back, which collects what is still referenced."""
    import weakref
    import text_embedder

    class Cyclic(Tokenized):
        def __init__(self):
            super().__init__()
            setattr(self, cycle, types.SimpleNamespace(model=self))

    monkeypatch.setattr(text_embedder, "_cache", {(NAME, "mps"): Cyclic()})
    dropped = text_embedder.release()
    gone = weakref.ref(dropped[0])
    del dropped
    assert (gone() is None) == parted and text_embedder._cache == {}


def test_an_mps_node_caps_the_threads_of_its_cpu_inference(monkeypatch):
    import hardware_profile
    monkeypatch.setattr(hardware_profile, "has_share", lambda: False)    # a Mac: no background share

    def threads(device, name="full"):
        return hardware_profile.HardwareProfile(
            name=name, source="auto", device=device, accel_name=None, accel_memory_gb=24.0,
            ram_gb=24.0, cores=10, models="on").torch_cpu_threads

    assert (threads("mps"), threads("mps", "lite"), threads("cpu"), threads("cuda")) == (
        8, 5, 8, None)


def test_on_mps_the_cache_is_given_back_where_each_forward_ends_and_only_there(mps_share,
                                                                                monkeypatch):
    """A forward's scores are PyTorch tensors there and its cache grew across
    forwards of different sizes (12 GiB inside one pass at a relaxed share): it
    is given back where the forward ends. The other devices' forwards leave
    the cache alone."""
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
    text_embedder.encode(Logged(), texts, batch_size=4, device="mps")
    # the forwards of test_on_mps_a_forward_takes_no_more_attention_than_its_share, each then freed
    shapes = [(1, 128), (1, 128)] + [(2, 64)] * 5 + [(1, 64)]
    assert events == [e for shape in shapes for e in (("forward", *shape), ("freed", "mps"))]
    events.clear()
    text_embedder.encode(Logged(), [_words(10)], batch_size=4, device="cuda")
    assert events == [("forward", 1, 10)]


def _shares(working_set_gb: float):
    """The share of a forward of several texts and of a text alone at this
    working set, as texts times padded length squared (Tokenized's 16 heads)."""
    import text_embedder
    share = working_set_gb * 1e9 * text_embedder._ATTENTION_SHARE / 16
    return share / text_embedder._BYTES_PER_SCORE, share / text_embedder._BYTES_PER_SCORE_ALONE


def _reachable(working_set_gb: float, batch_size: int) -> set:
    """Every shape a forward may have at this working set: a rung of its
    ladder, which the share of a text alone ends, and a power of two of texts
    the batch size and the share of several allow of it — one at the least."""
    import text_embedder
    several, alone = _shares(working_set_gb)
    return {(rows, rung) for rung in text_embedder._rungs(alone, Tokenized.max_seq_length)
            for rows in (1, 2, 4, 8, 16, 32)
            if rows <= batch_size and (rows == 1 or rows * rung ** 2 <= several)}


def test_a_forward_on_mps_is_a_shape_of_the_closed_set_within_its_share(monkeypatch):
    """Whatever the lengths, the batch size and the number of texts: every
    text is in one forward or left out, a forward is a rung of the ladder and a
    power of two of texts, its texts are whole in the rung, a forward of
    several texts times its rung squared fits the share of several and a text
    alone the share of one (at the costs charged a score), and a text left out
    would not have fit alone."""
    import random
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", "1.5")
    several, alone = _shares(1.5)
    ladder = text_embedder._rungs(alone, Tokenized.max_seq_length)
    top = ladder[-1]
    rng = random.Random(7)
    for _ in range(40):
        texts = [_words(rng.randint(3, 1200), i) for i in range(rng.randint(1, 40))]
        batch_size = rng.choice([1, 4, 16])
        forwards, too_long = text_embedder._forwards(Tokenized(), texts, batch_size)
        tokens = [_tokens(t) for t in texts]
        assert sorted([i for _, group in forwards for i in group] + too_long) == list(range(len(texts)))
        for rung, group in forwards:
            assert rung in ladder
            assert len(group) <= batch_size and len(group) & (len(group) - 1) == 0
            assert all(tokens[i] <= rung for i in group)
            assert all(tokens[i] > ladder[ladder.index(rung) - 1] for i in group if rung != ladder[0])
            assert rung ** 2 <= alone and (len(group) == 1 or len(group) * rung ** 2 <= several)
        for i in too_long:
            assert tokens[i] > top and tokens[i] ** 2 > alone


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
        top = rng.choice([100, 400, 1500, 2200])
        texts = [_words(rng.randint(3, top), i) for i in range(rng.randint(1, 60))]
        forwards, _ = text_embedder._forwards(Tokenized(), texts, 16)
        seen |= {(len(group), rung) for rung, group in forwards}
    reachable = _reachable(6, 16)
    assert seen <= reachable, sorted(seen - reachable)
    assert len(reachable) == SHAPES_AT_6_GB
    assert len(seen) >= SHAPES_AT_6_GB - 3          # the test did meet the set, not a corner of it


# The shapes a machine's forwards can ever have, at a batch of 16, by its working
# set in GB — 51 at a 24 GB Mac's (19.07), which at the 4 to 7 MB the host keeps a
# shape is ~0.3 GB for good; 82 at a 64 GB Mac's (51.54), 159 at a 512 GB Mac's
# (412.32), where the encoder's own limit ends the ladder at 8,192. Not derived
# from the ladder, so that a finer one (270 shapes: 1.9 GB) cannot pass: changing
# it is a measurement, then this table. Since 2026-12-05 (B-25) the ladder goes
# on past what several texts may take up to what a text alone may, at eager's
# measured cost with a margin (_BYTES_PER_SCORE_ALONE): a text alone each, met
# only by a text that long — 39 and 62 shapes before.
SHAPES_BY_WORKING_SET = {2: 21, 4: 27, 8: 36, 12: 42, 16: 48, 19.07: 51, 24: 57, 32: 65, 48: 78,
                         51.54: 82, 64: 90, 96: 105, 128: 114, 192: 125, 256: 137, 412.32: 159}
SHAPES_AT_6_GB = 31


@pytest.mark.parametrize("working_set_gb, shapes", SHAPES_BY_WORKING_SET.items())
def test_the_shapes_a_machine_can_ever_have_are_few_and_pinned(working_set_gb, shapes):
    assert len(_reachable(working_set_gb, 16)) == shapes


def test_the_ladder_is_64_128_256_then_steps_of_160_up_to_the_longest_text_the_share_and_the_encoder_admit():
    """Up to the top on any machine: a text between the last step and the top
    is padded to the top and runs alone, so a top far above the last step
    (the ladder of a list ended at 1,856: 3,172 on a 64 GB Mac) made the texts
    there run alone and padded by up to 1,300 tokens."""
    import math
    import text_embedder
    longest = Tokenized.max_seq_length
    assert text_embedder._rungs(_shares(19.07)[1], longest) == (
        64, 128, 256, 416, 576, 736, 896, 1056, 1216, 1376, 1536, 1696, 1856, 2016, 2176, 2336,
        2496, 2656, 2816, 2976, 3136, 3296, 3456, 3616, 3776, 3859)
    assert text_embedder._rungs(40_000, longest) == (64, 128, 200)  # the share of these tests
    assert text_embedder._rungs(2_000, longest) == (44,)            # nothing below the top
    for working_set_gb in SHAPES_BY_WORKING_SET:
        share = _shares(working_set_gb)[1]
        rungs = text_embedder._rungs(share, longest)
        assert rungs[-1] == min(math.isqrt(int(share)), longest)
        assert list(rungs) == sorted(set(rungs))
        steps = [b - a for a, b in zip(rungs[2:-1], rungs[3:-1])]
        assert set(steps) <= {160}, steps
        assert rungs[-1] - rungs[-2] <= 160 or rungs[-2] < 256


def test_the_ladder_never_goes_past_what_the_encoder_takes(mps_share, monkeypatch):
    """BGE-M3's position table ends at 8,194 and its tokenizer cuts every text at
    8,192: a text padded past the table is a RuntimeError in the embeddings, not a
    shape. From a working set of 86 GB the share of a text alone would put the top
    at 8,195 and more (a 512 GB Mac's is 412): the ladder ends at the encoder's
    own limit, and the longest text the tokenizer leaves is a forward of that
    rung."""
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", "412.32")
    mps = Tokenized()
    rungs = text_embedder._rungs(_shares(412.32)[1], mps.max_seq_length)
    assert rungs[-3:] == (7936, 8096, 8192)
    texts = [_words(8192, 1), _words(8097, 2), _words(4000, 3)]
    forwards, too_long = text_embedder._forwards(mps, texts, 16)
    assert too_long == []
    # the share admits one text of that length at a time; the third is in the rung of 4,096
    assert forwards == [(8192, [0]), (8192, [1]), (4096, [2])]
    vectors, left_out = text_embedder.encode(mps, texts, batch_size=16, device="mps")
    assert left_out == set() and mps.forwards == [(1, 8192), (1, 8192), (1, 4096)]
    assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])


def test_the_share_is_mpss_whatever_attention_it_is_loaded_with(mps_share, monkeypatch):
    """MPS builds a forward's attention scores in device memory either way —
    eager's are PyTorch tensors, SDPA's the graph's — so the share belongs to
    the device and does not go with the policy that picks the implementation."""
    import device
    import text_embedder
    monkeypatch.setattr(device, "attn_implementation", lambda d: None)
    mps = Tokenized()
    text_embedder.encode(mps, [_words(50, i) for i in range(5)] + [_words(100)], batch_size=4,
                         device="mps")
    assert mps.forwards == [(1, 128), (2, 64), (2, 64), (1, 64)]


def test_a_query_on_mps_is_a_forward_of_the_closed_set_like_a_pass_texts(mps_share):
    """A search query makes no shape of its own: one text, in the rung of its
    length — the first, 64 tokens, for every query up to it."""
    import text_embedder
    mps = Tokenized()
    for n in (3, 10, 40, 64, 70, 99):
        vector = text_embedder.encode_query(mps, _words(n), device="mps", max_tokens=2000)
        assert vector.shape == (1024,) and float(vector[0]) == pytest.approx(_mark(_words(n)))
    # this share's rungs are 64, 128 and 200
    assert mps.forwards == [(1, 64)] * 4 + [(1, 128)] * 2


def test_a_query_the_device_cannot_take_fails(mps_share):
    """A query over what the device takes alone, or one a device that refuses
    a text of a few tokens meets: no vector — and no copy of the encoder
    loaded for it (mps_share)."""
    import text_embedder
    with pytest.raises(text_embedder.OutOfMemory):
        text_embedder.encode_query(Tokenized(), _words(250), device="mps", max_tokens=2000)
    with pytest.raises(text_embedder.OutOfMemory):
        text_embedder.encode_query(Tokenized(lambda texts, batch_size: True), _words(10),
                                   device="mps", max_tokens=2000)


@pytest.mark.parametrize("device_name", ["cuda", "mps"])
@pytest.mark.parametrize("query, kept", [
    (_words(20_000), _words(2000)),                                   # ten times the chunk
    (CJK * 20_000, CJK * 1998),                                       # one word of an unspaced script
    (_words(1999) + " " + CJK * 20_000, _words(1999) + " " + CJK)])   # as much of the next as fits
def test_a_query_ten_times_too_long_reaches_the_encoder_cut_to_its_indexs_chunk(
        mps_share, monkeypatch, device_name, query, kept):
    """B-18: a query reaches the accelerator at most as long as the chunks of
    the index it searches, by the encoder's own count — a forward of one text
    on an 8 GB Mac's share, like a chunk's."""
    import text_embedder
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", SMALL_MAC_GB)
    model = Tokenized() if device_name == "mps" else Encoder()
    vector = text_embedder.encode_query(model, query, device=device_name, max_tokens=2000)
    assert model.texts == [kept] and _tokens(kept) <= 2000
    assert float(vector[0]) == pytest.approx(_mark(kept))
    if device_name == "mps":
        assert model.forwards == [(1, 2016)]


@pytest.mark.parametrize("device_name", ["cuda", "cpu"])
def test_a_query_off_mps_is_the_encoders_vector_and_fails_when_the_device_cannot_take_it(device_name):
    """CUDA and the CPU keep nothing per shape: the query goes through
    sentence-transformers' encode as it always did — a forward of one text, a
    vector — and out of memory only when a text of a few tokens does not fit
    either, or when this text does not fit alone and that one does."""
    import text_embedder
    encoder = Encoder()
    vector = text_embedder.encode_query(encoder, _words(10), device=device_name, max_tokens=2000)
    assert vector.shape == (1024,) and float(vector[0]) == pytest.approx(_mark(_words(10)))
    assert encoder.calls == [(1, 1)]
    tight = Encoder(lambda texts, batch_size: any(LONG in t for t in texts))
    with pytest.raises(text_embedder.OutOfMemory, match=f"does not fit on {device_name} alone"):
        text_embedder.encode_query(tight, " ".join([LONG] * 8), device=device_name, max_tokens=2000)
    with pytest.raises(text_embedder.OutOfMemory, match=f"out of memory on {device_name}"):
        text_embedder.encode_query(Encoder(lambda texts, batch_size: True), _words(10),
                                   device=device_name, max_tokens=2000)


def test_the_search_queries_go_through_the_closed_set(mps_share, monkeypatch):
    """Discovery's bio and lyrics queries meet the encoder the passes meet, in
    the same forwards — and a query ten times their indexes' chunk reaches it
    cut to that chunk (B-18)."""
    import enrichment_embeddings
    import lyrics_embeddings
    import model_cache
    import search
    model = Tokenized()
    monkeypatch.setattr(model_cache, "get_model", lambda key, factory: types.SimpleNamespace(
        model=model, device="mps", model_name=NAME))
    assert float(search._encode_enrichment_query(_words(10))[0]) == pytest.approx(_mark(_words(10)))
    gen = lyrics_embeddings.LyricsEmbeddingGenerator(device="mps")
    _encoder(monkeypatch, gen, model)
    assert float(gen.query_to_embedding(_words(20))[0]) == pytest.approx(_mark(_words(20)))
    assert model.forwards == [(1, 64)] * 2
    monkeypatch.setenv("SAUTIUM_ACCEL_MEMORY_GB", SMALL_MAC_GB)
    model.texts.clear()
    search._encode_enrichment_query(_words(20_000))
    gen.query_to_embedding(_words(20_000))
    assert enrichment_embeddings.MAX_TOKENS_PER_CHUNK == lyrics_embeddings.MAX_TOKENS_PER_CHUNK == 2000
    assert model.texts == [_words(2000)] * 2


def test_the_fall_back_to_one_text_at_a_time_stays_on_the_closed_set(mps_share):
    """Out of memory, a forward's texts go one at a time, and a text of a few
    tokens tells a full device from a text too long for it: all are shapes of
    the set (this share's rungs are 64, 128 and 200)."""
    import text_embedder
    texts = [_words(30, i) for i in range(4)] + [_words(90, 9)]
    crowded = Tokenized(lambda texts, batch_size: len(texts) > 1)
    vectors, left_out = text_embedder.encode(crowded, texts, batch_size=16, device="mps")
    assert left_out == set()
    assert [float(v[0]) for v in vectors] == pytest.approx([_mark(t) for t in texts])
    assert crowded.forwards == [(1, 128), (2, 64), (1, 64), (1, 64), (2, 64), (1, 64), (1, 64)]
    texts = ["A short one.", " ".join([LONG] * 8)]
    tight = Tokenized(lambda texts, batch_size: any(LONG in t for t in texts))
    vectors, left_out = text_embedder.encode(tight, texts, batch_size=16, device="mps")
    assert left_out == {1} and vectors[1] is None
    # both together, that one alone, the text of a few tokens (the canary), the short one's own
    assert tight.forwards == [(2, 64), (1, 64), (1, 64), (1, 64)]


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
    text_embedder._load(NAME, "cpu")        # a CPU node's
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
    monkeypatch.setattr(ensemble_instruments, "held_passt_checkpoint", lambda: None)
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
    """transformers' loading patches process-wide state: the encoder's
    construction takes the models' lock (model_cache._factory_lock), and a
    pass asking for the model while another load holds it waits on that lock
    and finds it loaded, where a single-flight event of its own had left the
    two waiting on each other. Re-entrant: a caller that holds it already
    takes it again."""
    import text_embedder
    seen = []

    class Loaded:
        def __init__(self, name, device, **kw):
            seen.append((name, device, kw.get("local_files_only"), _held(factory_lock)))

    monkeypatch.setattr(text_embedder, "SentenceTransformer", Loaded)
    monkeypatch.setattr(text_embedder, "_cache", {})

    # a load holds the lock while it constructs; a pass asks meanwhile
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
    assert seen == [(f"{NAME}@{pinned}", "cpu", True, True)]        # one load, the lock held


@pytest.mark.parametrize("which", ["clap", "instruments"])
def test_clap_and_the_instrument_pair_load_under_the_same_lock(monkeypatch, factory_lock, which):
    """Loaded from a pass (a stream's analysis, the run) beside another load,
    they would race it as the text encoder would: the construction holds the
    lock (re-entrant: a caller holding it takes it again), and what it reads
    is fetched before it, the lock not held (B-22)."""
    import model_cache
    monkeypatch.setitem(model_cache.HUB_REVISIONS, "clap", "0" * 40)
    monkeypatch.setattr(model_cache, "_snapshot", lambda name, revision: f"{name}@{revision}")
    held, fetched = [], []
    monkeypatch.setattr(model_cache, "fetch", lambda name: fetched.append(_held(factory_lock)))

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

            @staticmethod
            def fetch():
                model_cache.fetch("AST")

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
        with factory_lock:                          # a caller holding it already
            searched.append(get())

    t = threading.Thread(target=search, daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive() and len(searched) == 1
    assert held == [True, True]                     # a load each, the lock held
    assert fetched[0] is False                      # the pass's fetch, outside it


@pytest.fixture
def models_kept(monkeypatch):
    """model_cache's registries of the test's own, the models kept: nothing
    is given back meanwhile."""
    import model_cache
    for name, value in (("_cache", {}), ("_load_events", {}), ("_fetches", {}),
                        ("_owed", set()), ("_holds", {m: [] for m in model_cache.MODELS}),
                        ("_kept", True), ("_listeners", [])):
        monkeypatch.setattr(model_cache, name, value)
    return model_cache


def test_a_pass_loads_its_encoder_while_a_search_load_downloads_and_warms_up(
        monkeypatch, factory_lock, pinned, models_kept):
    """B-22: a search's MADLAD load fetched its 3 GB and warmed up holding
    the models' lock, and a pass whose load came meanwhile waited for all of
    it, holding the accelerator's lane. The lock is the construction's alone:
    the pass loads beside the slow fetch and the slow warm-up, and nobody is
    handed the translator before it is warm."""
    pytest.importorskip("transformers")
    import text_embedder
    mc = models_kept
    translation = mc.model_module("translation")
    fetching, fetched = threading.Event(), threading.Event()
    warming, warmed = threading.Event(), threading.Event()
    seen = []

    def ensure():
        seen.append(("fetch", _held(factory_lock)))
        fetching.set()
        assert fetched.wait(10)
        return "/a/prebuilt/snapshot"

    def to_english(self, text):
        seen.append(("warm-up", _held(factory_lock)))
        warming.set()
        assert warmed.wait(10)
        return text

    monkeypatch.setattr(translation, "ensure_ct2_model", ensure)
    monkeypatch.setattr(translation, "AutoTokenizer", types.SimpleNamespace(
        from_pretrained=lambda *a, **kw: seen.append(("construction", _held(factory_lock)))))
    monkeypatch.setitem(sys.modules, "ctranslate2",
                        types.SimpleNamespace(Translator=lambda *a, **kw: object()))
    monkeypatch.setattr(translation.QueryTranslator, "to_english", to_english)

    class Loaded:
        def __init__(self, name, device, **kw):
            seen.append(("the pass's encoder", _held(factory_lock)))

    monkeypatch.setattr(text_embedder, "SentenceTransformer", Loaded)
    monkeypatch.setattr(text_embedder, "_cache", {})

    def a_pass():
        got = []
        t = threading.Thread(target=lambda: got.append(
            text_embedder.get_text_embedder(NAME, "cpu")), daemon=True)
        t.start()
        t.join(5)
        return got

    search = threading.Thread(target=lambda: mc.get_model("translate", mc.LOADERS["translate"]),
                              daemon=True)
    search.start()
    assert fetching.wait(10)                        # the search's load fetches its files
    assert a_pass()                                 # the pass loads meanwhile
    fetched.set()
    assert warming.wait(10)                         # constructed, warming up
    text_embedder._cache.clear()
    assert a_pass()                                 # beside the warm-up too
    assert mc.is_loading("translate") and not mc.is_loaded("translate")
    warmed.set()
    search.join(10)
    assert not search.is_alive() and mc.is_loaded("translate")
    assert seen == [("fetch", False), ("the pass's encoder", True), ("construction", True),
                    ("warm-up", False), ("the pass's encoder", True)]


def _a_bin_load_refused(tmp_path, monkeypatch):
    """A model's load as BGE-M3 ships it, a .bin read by transformers'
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


def test_the_systems_own_out_of_memory_is_out_of_memory(tmp_path, monkeypatch):
    """A weights file's mmap that ENOMEM refuses — a model's load on a Mac
    out of memory — is no other failure, re-raised by transformers too: the
    words of the error that says so, read down the chain its traceback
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


def test_a_try_out_of_memory_leaves_nothing_of_itself_kept(no_collection):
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

    vectors, why = text_embedder._encoded(types.SimpleNamespace(encode=failing), ["a"], 1)
    assert len(allocated) == 1 and allocated[0]() is None
    assert vectors is None and why.startswith("MPS backend out of memory")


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


@pytest.mark.parametrize("kind", ["genre wikis", "artist bios", "lyrics"])
def test_on_a_cpu_a_batch_takes_four_rows_and_the_music_holds_the_pass_after_them(db, kind):
    """B-295 (T1): on a CPU a chunked text pass's batch is four rows, their
    chunks in runs of about one length (B-329) — so music that begins during a
    batch holds the pass after four rows, not sixteen (a batch of 16 ran 5-15
    min at a Pi's 20-30 s a bio, then padded in forwards of up to 16)."""
    from desktop.p2p import load_meter
    PASSES[kind][0](db, _texts())
    db.commit()
    gen = type(PASSES[kind][1](db))(batch_size=16, device="cpu")

    class TheMusicBegins(Encoder):
        def encode(self, texts, batch_size, show_progress_bar, normalize_embeddings):
            out = super().encode(texts, batch_size, show_progress_bar, normalize_embeddings)
            load_meter.listening.set(True)
            return out
    encoder, at_the_wait = TheMusicBegins(), []

    def the_music(held):
        if held:
            at_the_wait.append(list(encoder.calls))
            load_meter.listening.set(False)

    def seam():
        load_meter.listening.hold(on_wait=the_music)
        return False
    import text_embedder
    text_embedder._cache[(gen.model_name, gen.device)] = encoder
    try:
        stats = gen.generate_all(db, cancel_flag=seam)
    finally:
        text_embedder._cache.pop((gen.model_name, gen.device), None)
        load_meter.listening.set(False)
    assert at_the_wait == [[(4, 4)], [(4, 4), (4, 4)]]
    assert encoder.calls == [(4, 4), (4, 4), (2, 2)]
    assert stats["success"] == 10 and _embedded(db, kind) == set(range(10))


def test_the_track_metadata_pass_keeps_its_batch_on_a_cpu(db):
    """A short text a row: sixteen of them run well inside a minute — the
    pass's seam comes after sixteen rows, texts of one length one forward."""
    PASSES["track metadata"][0](db, _texts())
    db.commit()
    from text_embeddings import TextEmbeddingGenerator
    gen, encoder = TextEmbeddingGenerator(batch_size=16, device="cpu"), Encoder()
    import text_embedder
    text_embedder._cache[(gen.model_name, gen.device)] = encoder
    seams = []
    try:
        assert gen.generate_all(db, cancel_flag=lambda: seams.append(len(encoder.calls)))["success"] == 10
    finally:
        text_embedder._cache.pop((gen.model_name, gen.device), None)
    assert seams == [0]                 # the ten rows, one batch
    assert encoder.calls == [(10, 10)]


def test_a_text_batch_is_four_rows_on_a_cpu_alone():
    from device import text_batch_rows
    assert [text_batch_rows("cpu", 16), text_batch_rows("cpu", 2)] == [4, 2]
    assert [text_batch_rows("cuda", 16), text_batch_rows("mps", 16)] == [16, 16]


# ── a play inside a forward (B-417, LISTEN-YIELD-2) ─────────────────────────

LAYERS = 24


class Layered(Encoder):
    """An encoder whose forward runs LAYERS layers, each through the cut
    point a load gives every forward (device.watch_forwards' hook); at
    `play_at` (its forward, its layer) HQPlayer here begins to play, and
    `then()` is called. `after_play` counts the layers begun after it."""

    def __init__(self, play_at, then=lambda: None):
        super().__init__()
        self.play_at, self.then, self.forward, self.after_play = play_at, then, 0, 0

    def encode(self, texts, batch_size, show_progress_bar, normalize_embeddings):
        import device
        from desktop.p2p import load_meter
        self.forward += 1
        for layer in range(LAYERS):
            if (self.forward, layer) == self.play_at:
                load_meter.listening.set(True)
                self.then()
            if load_meter.listening.active:
                self.after_play += 1
            device._at_module(None, None)
        return super().encode(texts, batch_size, show_progress_bar, normalize_embeddings)


@pytest.mark.parametrize("kind", PASSES)
def test_a_play_inside_a_background_forward_ends_the_pass_at_that_layer_and_writes_none_of_its_batch(
        db, kind, monkeypatch):
    """The background's form: its stop is the seam's (the switch's heavy
    reasons), read before each layer. The second batch's forward is left at
    the layer after the play, nothing of that batch is written, and the next
    pass embeds every row."""
    import device
    from desktop.p2p import load_meter
    PASSES[kind][0](db, _texts())
    db.commit()

    def stop():
        return load_meter.listening.holds(quiet=True, tail=True)
    model = Layered(play_at=(2, 5))
    gen = PASSES[kind][1](db, "cuda")
    _encoder(monkeypatch, gen, model)
    with device.cut_forwards(stop):
        stats = gen.generate_all(db, cancel_flag=stop)
    assert model.after_play == 1 and model.forward == 2
    assert _embedded(db, kind) == {0, 1, 2, 3} and stats["failed"] == 0
    load_meter.listening.set(False)
    with device.cut_forwards(stop):
        gen.generate_all(db, cancel_flag=stop)
    assert _embedded(db, kind) == set(range(10))


@pytest.mark.parametrize("kind", PASSES)
def test_a_play_inside_a_persons_runs_forward_waits_at_its_seam_and_encodes_the_batch_again(
        db, kind, monkeypatch):
    """A person's analysis run: its seam waits the music out, and the batch
    cut at the play is encoded again after the stop — every row in one run."""
    import device
    from desktop.p2p import load_meter
    PASSES[kind][0](db, _texts())
    db.commit()
    seams = []

    def seam():
        seams.append(load_meter.listening.hold())
        return False

    def stop_soon():
        threading.Timer(0.1, load_meter.listening.set, (False,)).start()
    model = Layered(play_at=(2, 5), then=stop_soon)
    gen = PASSES[kind][1](db, "cuda")
    _encoder(monkeypatch, gen, model)
    with device.cut_forwards(lambda: load_meter.listening.active):
        stats = gen.generate_all(db, cancel_flag=seam)
    assert True in seams and model.forward == 4                # three batches, the second twice
    assert _embedded(db, kind) == set(range(10)) and stats["failed"] == 0
