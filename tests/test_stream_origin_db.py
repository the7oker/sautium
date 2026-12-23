"""Where a streamed analysis came from, and the stream that is another title's
audio (WRONG-REC-1, 2026-12-23), on a real PostgreSQL built from the
migrations — skipped without a cluster.

A stream's source row names the item its provider served and the revision of
the matcher that chose it (analysis_sources.provider_ref, matcher_rev). That is
this node's own knowledge: no wire, share file, seed or support bundle carries
it — one test each. And a stream whose print is another title's by the same
artist, held here and nearer its own length, is not registered under this one
(provenance.create_stream_source); the item is remembered while the source it
was found to be is held (stream_refusals). Fingerprints are generated
(tests/p2p/fingerprints.py); fpcalc and ffprobe are stood in for."""

import gzip
import io
import json
import logging
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
import sqlalchemy.exc  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import provenance  # noqa: E402
from canon import identity  # noqa: E402
from desktop.p2p import material, record_sig as rs, sync_queries  # noqa: E402
from streaming.video_title import one_title  # noqa: E402
from tests.p2p.fingerprints import encode, flip, noise  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
NODE = Ed25519PrivateKey.generate()
FP = encode(noise(950, 21))
NEAR = encode(flip(material.decode(FP), 0.02, 22))      # FP out of another encoding
OTHER = encode(noise(950, 23))
ITEM = "dQw4w9SENTINEL"         # the item's id, looked for in everything that leaves
REV = 31337
KINDS = ("embeddings", "audio_features")


@pytest.fixture
def conn(scratch_dsn):
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches, track_mbids, "
                    "stream_providers CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (MODEL, rs.SEGMENT_MODEL_NAME))
        cur.execute("INSERT INTO stream_providers (id, name, lossless) VALUES ('lossy-test', 'Lossy', false)")
    yield c
    c.close()


@pytest.fixture
def session(conn, scratch_dsn):
    engine = database.make_engine(scratch_dsn)
    s = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    yield s
    s.rollback()
    s.close()
    engine.dispose()


@pytest.fixture
def cur(conn):
    with conn.cursor() as c:
        yield c


def _artist(cur, name="Band") -> str:
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    return artist


def _track(cur, artist, title, *lengths, recording=None) -> str:
    """A track of `artist`'s, listed at each of `lengths` on an album of its own."""
    track = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    for length in lengths:
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'LP')", (album,))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms, recording_mbid) "
                    "VALUES (%s, %s, 1, %s, %s)", (album, track, int(length * 1000), recording))
    return track


def _source(cur, track, fp=FP, duration=236, provider="lossy-test", imported=False) -> int:
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, provider_id,
                                                 imported, is_lossless)
                   VALUES (%s, %s, %s, %s, %s, false) RETURNING id""",
                (track, fp, duration, None if imported else provider, imported))
    return cur.fetchone()[0]


def _record(cur, table, track, source) -> None:
    """A record of `table`'s kind made from `source`."""
    if table == "embeddings":
        cur.execute("INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id) "
                    "VALUES (%s, %s, %s::vector, %s)",
                    (track, MODEL, "[" + ",".join(["0.1"] * 512) + "]", source))
    elif table == "audio_features":
        cur.execute("INSERT INTO audio_features (track_id, analysis_source_id) VALUES (%s, %s)", (track, source))
    else:
        cur.execute("INSERT INTO track_instruments (track_id, instruments, analysis_version, analysis_source_id) "
                    "VALUES (%s, '{}', 1, %s)", (track, source))


@pytest.fixture
def stream(session, monkeypatch):
    """A stream of `track` registered as the enricher does, its print and its
    length the call's: the row's id, or None."""
    def register(track, lengths, fp=NEAR, duration=236, ref=ITEM, rev=REV):
        monkeypatch.setattr(provenance, "chromaprint_stream", lambda path: fp)
        monkeypatch.setattr(provenance, "_probe_audio", lambda path: (44100, None, duration))
        sid = provenance.create_stream_source(session, track, "/spool/stream.audio", "lossy-test", False,
                                              KINDS, lengths, ref, rev)
        session.commit()
        return sid
    return register


def _refused(session, track, ref=ITEM) -> bool:
    return provenance.refused_stream(session, track, "lossy-test", ref)


# -- whose audio it is ------------------------------------------------------------

def test_a_stream_that_is_another_titles_audio_has_no_row_and_its_item_is_remembered(cur, session, stream):
    artist = _artist(cur)
    held = _source(cur, _track(cur, artist, "Taller", 236.0))
    track = _track(cur, artist, "Paper Streets", 241.0)
    assert not _refused(session, track)
    assert stream(track, (241.0,)) is None
    cur.execute("SELECT count(*) FROM analysis_sources WHERE track_id = %s", (track,))
    assert cur.fetchone() == (0,)
    cur.execute("SELECT track_id::text, provider_id, provider_ref, heard_source_id FROM stream_refusals")
    assert cur.fetchall() == [(track, "lossy-test", ITEM, held)]
    assert _refused(session, track) and not _refused(session, track, "another-item")
    assert not _refused(session, track, None)
    assert stream(track, (241.0,)) is None              # judged again (a restart between): one row still
    cur.execute("SELECT count(*) FROM stream_refusals")
    assert cur.fetchone() == (1,)


def test_an_item_no_provider_named_is_refused_and_not_remembered(cur, session, stream):
    artist = _artist(cur)
    _source(cur, _track(cur, artist, "Taller", 236.0))
    track = _track(cur, artist, "Paper Streets", 241.0)
    assert stream(track, (241.0,), ref=None) is None
    cur.execute("SELECT count(*) FROM stream_refusals")
    assert cur.fetchone() == (0,)


def test_the_owners_file_is_its_titles_audio_whatever_a_catalogue_lists(cur, stream):
    artist = _artist(cur, "The Pair")
    _source(cur, _track(cur, artist, "Restless"), provider=None)         # listed nowhere
    assert stream(_track(cur, artist, "Improbable", 242.0), (242.0,)) is None


@pytest.mark.parametrize("why, title, length, held_title, held_length, kw", [
    ("this title fits its own length", "Paper Streets", 236.4, "Taller", 236.0, {}),
    ("a second nearer says nothing", "Paper Streets", 238.0, "Taller", 237.0, {}),
    ("the other title fits its own worse", "Paper Streets", 239.0, "Taller", 246.0, {}),
    ("the other title has no length to fit", "Paper Streets", 241.0, "Taller", None, {}),
    ("a part of the title left out", "Taller", 241.0, "Taller (2011 Remaster)", 236.0, {}),
    ("a take of the title", "Taller", 241.0, "Taller (live)", 236.0, {}),
    ("another recording", "Paper Streets", 241.0, "Taller", 236.0, {"fp": OTHER}),
    ("another length of one opening", "Paper Streets", 241.0, "Taller", 233.0, {"held_duration": 233}),
    ("another artist's title", "Paper Streets", 241.0, "Taller", 236.0, {"elsewhere": True}),
    ("a peer's word for it", "Paper Streets", 241.0, "Taller", 236.0, {"imported": True}),
    ("one recording under two titles", "Mode II", 241.0, "Second Movement", 236.0, {"one": True}),
])
def test_a_stream_is_analysed_where_a_sign_is_missing(cur, session, stream, why, title, length, held_title,
                                                      held_length, kw):
    artist = _artist(cur)
    recording = str(uuid.uuid4()) if kw.get("one") else None
    other = _track(cur, _artist(cur, "Another") if kw.get("elsewhere") else artist, held_title,
                   *([held_length] if held_length else []), recording=recording)
    _source(cur, other, duration=kw.get("held_duration", 236), imported=kw.get("imported", False))
    track = _track(cur, artist, title, length, recording=recording)
    sid = stream(track, (length,), fp=kw.get("fp", NEAR))
    assert sid is not None, why
    cur.execute("SELECT provider_ref, matcher_rev FROM analysis_sources WHERE id = %s", (sid,))
    assert cur.fetchone() == (ITEM, REV)
    assert not _refused(session, track)


def test_a_catalogues_own_item_is_never_held_to_the_other_titles(cur, session, stream):
    """A provider that states no matcher picked nothing by a search: its item is
    the title's, though the owner's file calls the recording otherwise."""
    artist = _artist(cur)
    _source(cur, _track(cur, artist, "Evening Bells"), provider=None)
    track = _track(cur, artist, "Abendglocken", 241.0)
    sid = stream(track, (241.0,), rev=None)
    cur.execute("SELECT id, provider_ref, matcher_rev FROM analysis_sources WHERE track_id = %s", (track,))
    assert cur.fetchall() == [(sid, ITEM, None)] and not _refused(session, track)


def test_the_nearest_of_the_tracks_lengths_is_the_one_it_is_held_to(cur, stream):
    artist = _artist(cur)
    _source(cur, _track(cur, artist, "Taller", 236.0))
    track = _track(cur, artist, "Paper Streets", 241.0, 236.5)
    assert stream(track, (241.0, 236.5)) is not None


@pytest.mark.parametrize("bound_is_other", [True, False])
def test_a_track_whose_binding_names_the_others_recording_is_no_other(cur, stream, bound_is_other):
    artist, recording = _artist(cur), str(uuid.uuid4())
    other = _track(cur, artist, "Second Movement", 236.0, recording=None if bound_is_other else recording)
    track = _track(cur, artist, "Mode II", 241.0, recording=recording if bound_is_other else None)
    _source(cur, other)
    cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version) "
                "VALUES (%s, %s, 'name_exact', 1)", (recording, other if bound_is_other else track))
    assert stream(track, (241.0,)) is not None


@pytest.mark.parametrize("a, b, one", [
    ("Harbour Nine", "Harbour Nine ii", False), ("Old Tom & Nell", "Old Tom and Nell ii", False),
    ("Paper Streets", "Taller", False), ("Low Fires", "Low Fires (2011 Remaster)", True),
    ("Old Tom & Nell", "Old Tom and Nell", True), ("Peace", "平和", True)])
def test_what_is_one_title(a, b, one):
    assert one_title(a, b, "The Harbour Trio") is one_title(b, a, "The Harbour Trio") is one


def test_a_refusal_goes_with_the_source_it_was_found_to_be_or_with_the_other_track(cur, session, stream):
    artist = _artist(cur)
    other, track = _track(cur, artist, "Taller", 236.0), _track(cur, artist, "Paper Streets", 241.0)
    held = _source(cur, other)
    assert stream(track, (241.0,)) is None and _refused(session, track)
    session.rollback()
    cur.execute("DELETE FROM analysis_sources WHERE id = %s", (held,))      # withdrawn
    assert not _refused(session, track)
    session.rollback()

    held = _source(cur, other)
    assert stream(track, (241.0,)) is None and _refused(session, track)
    renamed = str(uuid.uuid4())
    identity._update_track_uuid(session, track, renamed)                     # the refusal follows its track
    session.commit()
    assert _refused(session, renamed)
    survivor = _track(cur, artist, "Paper Streets!", 241.0)                  # a merge takes it along
    identity._update_track_uuid(session, renamed, survivor)
    session.commit()
    assert _refused(session, survivor)
    renamed = survivor
    _record(cur, "embeddings", other, held)
    identity._update_track_uuid(session, other, renamed)                     # the canon makes them one track
    session.commit()
    cur.execute("SELECT count(*) FROM analysis_sources WHERE track_id = %s", (renamed,))
    assert cur.fetchone() == (1,)
    assert not _refused(session, renamed)


# -- the row's origin -------------------------------------------------------------

def test_a_stream_registered_again_keeps_the_item_its_records_were_made_from(cur, stream):
    track = _track(cur, _artist(cur), "Low Fires", 236.0)
    sid = stream(track, (236.0,))
    _record(cur, "embeddings", track, sid)
    assert stream(track, (236.0,), ref="another-upload-of-the-same-audio") == sid
    cur.execute("SELECT provider_ref, matcher_rev FROM analysis_sources")
    assert cur.fetchall() == [(ITEM, REV)]


def test_a_row_no_record_was_made_from_takes_the_item_it_is_served_as(cur, stream):
    """A stream from before the columns, or one whose analysis failed: its row
    waits with nothing linked to it, and names the item its records will be
    made from, another provider's of the same print among them."""
    cur.execute("INSERT INTO stream_providers (id, name, lossless) VALUES ('before-test', 'Before', false)")
    track = _track(cur, _artist(cur), "Low Fires", 236.0)
    old = _source(cur, track, NEAR, provider="before-test")
    named = "SELECT provider_id, provider_ref, matcher_rev FROM analysis_sources WHERE track_id = %s"
    assert stream(track, (236.0,)) == old
    cur.execute(named, (track,))
    assert cur.fetchall() == [("lossy-test", ITEM, REV)]
    for table in ("embeddings", "audio_features", "track_instruments"):
        cur.execute("UPDATE analysis_sources SET provider_ref = NULL, matcher_rev = NULL WHERE id = %s", (old,))
        for made in ("embeddings", "audio_features", "track_instruments"):
            cur.execute(f"DELETE FROM {made} WHERE track_id = %s", (track,))
        _record(cur, table, track, old)
        assert stream(track, (236.0,)) == old
        cur.execute(named, (track,))
        assert cur.fetchall() == [("lossy-test", None, None)], table


@pytest.mark.parametrize("imported", [True, False])
def test_only_a_stream_of_this_nodes_can_name_an_item(cur, imported):
    track = _track(cur, _artist(cur), "Low Fires")
    for column, value in (("provider_ref", ITEM), ("matcher_rev", 1)):
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute(f"INSERT INTO analysis_sources (track_id, chromaprint, imported, {column}) "
                        "VALUES (%s, %s, %s, %s)", (track, FP, imported, value))


def _shape(cur) -> list:
    cur.execute("""SELECT table_name, column_name, udt_name, is_nullable, column_default
                     FROM information_schema.columns
                    WHERE table_name IN ('stream_refusals', 'analysis_sources') ORDER BY 1, 2""")
    rows = cur.fetchall()
    cur.execute("""SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint
                    WHERE conrelid IN ('stream_refusals'::regclass, 'analysis_sources'::regclass) ORDER BY 1, 2""")
    rows += cur.fetchall()
    cur.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'stream_refusals' ORDER BY 1")
    return rows + cur.fetchall()


def test_delta_135_brings_an_older_database_to_001s_and_runs_twice(cur):
    delta = (REPO / "desktop" / "migrations" / "135_stream_origin.sql").read_text(encoding="utf-8")
    fresh = _shape(cur)
    track = _track(cur, _artist(cur), "Low Fires")
    old = _source(cur, track)
    cur.execute("DROP TABLE stream_refusals")
    cur.execute("ALTER TABLE analysis_sources DROP COLUMN provider_ref, DROP COLUMN matcher_rev")
    for _ in range(2):
        cur.execute(delta)
    assert _shape(cur) == fresh
    cur.execute("SELECT provider_ref, matcher_rev FROM analysis_sources WHERE id = %s", (old,))
    assert cur.fetchone() == (None, None)


# -- what never leaves this node --------------------------------------------------

def _streamed(cur) -> tuple:
    """A phantom album whose one track was analysed here from a stream, every
    kind sealed, its row naming the item: what each way out serves. A refusal
    beside it."""
    artist = _artist(cur)
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                (str(uuid.uuid4()), artist))
    track, album = _track(cur, artist, "Low Fires"), str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Untitled')", (album,))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) VALUES (%s, %s, 1, 95000)",
                (album, track))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (album, artist))
    seal_track(cur, NODE, track, MODEL, recording=str(uuid.uuid4()), first_hand=True, instruments={"piano": 0.5})
    cur.execute("UPDATE analysis_sources SET provider_id = 'lossy-test', provider_ref = %s, matcher_rev = %s "
                "WHERE track_id = %s RETURNING id", (ITEM, REV, track))
    source = cur.fetchone()[0]
    refused = _track(cur, artist, "Shore")
    cur.execute("INSERT INTO stream_refusals (track_id, provider_id, provider_ref, heard_source_id) "
                "VALUES (%s, 'lossy-test', %s, %s)", (refused, ITEM, source))
    return album, track


def _names_no_origin(text: str) -> bool:
    return not any(word in text for word in (ITEM, str(REV), "provider_ref", "matcher_rev", "lossy-test"))


def test_no_wire_carries_where_a_record_came_from(conn, cur, monkeypatch):
    """Every answer a peer can read of the track: the pulls (the walk's and
    the carry's push), the inventory, the holdings and the carry's offer."""
    _, track = _streamed(cur)
    pulled = {name: pull(conn, [track]) for name, pull in (
        ("segments", sync_queries.pull_segments), ("audio_features", sync_queries.pull_audio_features),
        ("instruments", sync_queries.pull_instruments), ("track_mbids", sync_queries.pull_track_mbids))}
    assert all(answer["items"] for answer in pulled.values())
    offered = sync_queries.get_pushable_tracks(conn, sync_queries.CARRY_MAX_TRACKS)
    assert [row["track_uuid"] for row in offered] == [track]
    inventory = sync_queries.get_inventory(conn, [track])
    assert inventory["embeddings"]
    monkeypatch.setattr(sync_queries, "_holdings", dict.fromkeys(sync_queries._holdings) | {"checked_at": 0.0})
    holdings = sync_queries.get_holdings(conn)
    assert holdings["tracks"]
    assert _names_no_origin(json.dumps([pulled, inventory, holdings, [dict(r) for r in offered]], default=str))


def test_no_share_file_carries_it(conn, cur, tmp_path):
    import share
    _, track = _streamed(cur)
    result = share.export_file(conn, tmp_path, kind="analysed", exporter={"pubkey": "ab" * 32, "username": "test"},
                               sign=lambda digest: b"\x00" * 64)
    text = gzip.open(result["path"], "rt").read()
    assert result["summary"]["analysed_tracks"] == 1 and track in text
    assert _names_no_origin(text)


def test_no_seed_carries_it(conn, cur):
    import seed_export
    album, track = _streamed(cur)
    bundle = seed_export.build_bundle(conn, [{"album_id": album, "tier": 1, "rank": 1, "artist": "Band",
                                              "title": "Untitled", "owned_on_master": False}])
    assert [i["track_uuid"] for i in bundle["analysis"]["segments"]["items"]] == [track]
    assert _names_no_origin(json.dumps(bundle))


def _heard(proxy, provider, title):
    from streaming.base import TrackQuery
    token = proxy.mint(TrackQuery(artist="Band", title=title, album="LP", duration=236.0, track_id=title),
                       [(provider, ITEM)])
    return proxy.wait_ready(token, timeout=10)


def test_no_support_bundle_carries_it(conn, cur, session, stream, scratch_dsn, tmp_path, caplog, monkeypatch):
    """Every scope, the person's consent to all of them given, and the log at
    its fullest: the demo channel's downloads, one that came and each way one
    fails, the check's own line, which names titles, and an error of the
    statement that writes the item."""
    from desktop import diag_bundle
    from desktop.p2p import diag_protocol
    from streaming.proxy import MediaProxy
    from streaming.youtube import YouTubeProvider
    _streamed(cur)
    youtube = YouTubeProvider()
    proxy = MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"test-key")

    def ytdlp(code):
        """yt-dlp stood in for by a script that has its arguments, the video's
        address first, and the file it is to write in `out`."""
        code = "import sys, time; out = sys.argv[sys.argv.index('-o') + 1].replace('%(ext)s', 'flac'); " + code
        return lambda args: subprocess.Popen([sys.executable, "-c", code, *args], stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, encoding="utf-8")

    with caplog.at_level(logging.DEBUG):
        for title, timeout, code in (
                ("came", 30, "open(out, 'wb').write(b'flac')"), ("silent", 30, "pass"),
                ("refused", 30, "sys.exit('ERROR: [youtube] ' + sys.argv[1][-14:] + ': Video unavailable')"),
                ("late", 0.2, "time.sleep(30)")):
            youtube._timeout = timeout
            monkeypatch.setattr(youtube, "_spawn", ytdlp(code))
            audio = _heard(proxy, youtube, title).audio
            assert (audio and audio.source_id) == (ITEM if title == "came" else None), title
        try:
            session.execute(provenance._REFUSE_SQL,
                            {"tid": str(uuid.uuid4()), "pid": "lossy-test", "ref": ITEM, "sid": -1})
        except sqlalchemy.exc.IntegrityError:
            logging.getLogger("streaming").exception("preview enrichment failed")
        session.rollback()
    for said in ("youtube fetch ok", "holds no audio", "[youtube] the video: Video unavailable",
                 "download timeout", "INSERT INTO stream_refusals"):
        assert said in caplog.text, said
    artist = _artist(cur, "The Harbour Trio")
    _source(cur, _track(cur, artist, "Harbour Nine ii", 236.0))
    with caplog.at_level(logging.DEBUG):
        assert stream(_track(cur, artist, "Harbour Nine", 241.0), (241.0,)) is None        # refused
        assert stream(_track(cur, artist, "Tidal Clock", 236.0), (236.0,), fp=OTHER) is not None     # analysed
    assert "Harbour Nine ii" in caplog.text
    sources = diag_bundle.launcher_sources({}, tmp_path, probe_backend=False)
    sources.logs = lambda: [("backend.log", caplog.text, False)]
    data = diag_bundle.collect(
        db_dsn=scratch_dsn, sources=sources, granted=diag_protocol.SCOPES, node_pubkey="ab" * 32,
        warrant={"id": str(uuid.uuid4()), "scopes": list(diag_protocol.SCOPES), "since": None})
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = {m.name: tar.extractfile(m).read().decode("utf-8") for m in tar.getmembers()}
    assert "Harbour Nine ii" in members["logs/backend.log"]
    # `playback` is the backend process's own memory: none runs here
    assert set(json.loads(members["manifest.json"])["errors"]) <= {"playback"}
    for name, text in members.items():
        assert ITEM not in text, name
        assert str(REV) not in text, name
        # the log quotes the failed statement, its columns' names and no value
        assert "provider_ref" not in text or name == "logs/backend.log", name
