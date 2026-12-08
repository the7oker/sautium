"""The carry by a track's own id (CARRY-BY-ID-1), on two real PostgreSQL
databases built from the migrations — a pusher's and a carrier's, skipped
without a cluster: a first-hand analysis is offered with no tracklist row at
all, by its sealed binding's recording, so long as its identity is vouched
for; a carrier finds an owned track by its binding alone; a track id only the
pusher holds (a raw tag's, a wrong one) is never asked for and never taken,
however the push comes."""

import sys
import uuid
from pathlib import Path

import psycopg2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop import sync_client  # noqa: E402
from desktop.p2p import sync_queries  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = sync_client.model_uuid("clap")
AUTHOR = Ed25519PrivateKey.generate()


@pytest.fixture(scope="module")
def carrier_dsn(scratch_dsn):
    """The carrier's database (the module's is the pusher's)."""
    from desktop import db_init
    from tests.conftest import PG, _recreate
    name = "sautium_test_carry_by_id_carrier"
    assert _recreate(name, create=True)
    c = psycopg2.connect(dbname=name, **PG)
    db_init.apply_migrations(c)
    c.commit()
    c.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{name}"
    _recreate(name, create=False)


def _fresh(dsn):
    c = psycopg2.connect(dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches, track_mbids CASCADE")
        cur.execute("DELETE FROM user_settings WHERE key = 'discovery.phantom_layer'")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)", (MODEL,))
    return c


@pytest.fixture
def pusher(scratch_dsn):
    c = _fresh(scratch_dsn)
    yield c
    c.close()


@pytest.fixture
def carrier(carrier_dsn):
    c = _fresh(carrier_dsn)
    yield c
    c.close()


def _track(cur, title: str, artist: str, anchor: str = None) -> str:
    """A track and its primary artist, the artist anchored in MusicBrainz at
    `anchor`'s confidence when given."""
    track = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, f"A {artist[:8]}"))
    if anchor:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, %s)",
                    (str(uuid.uuid4()), artist, anchor))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    return track


def _owned(cur, track: str) -> None:
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Copy')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m') RETURNING id",
                (album,))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (%s, %s, %s)",
                (track, cur.fetchone()[0], f"/m/{track}.flac"))


def _offered(conn) -> dict:
    return {r["track_uuid"]: sorted(r["recordings"])
            for r in sync_queries.get_pushable_tracks(conn, sync_queries.CARRY_MAX_TRACKS)}


def test_a_first_hand_analysis_with_no_tracklist_row_is_offered_by_its_binding(pusher):
    recording = str(uuid.uuid4())
    with pusher.cursor() as cur:
        anchored = _track(cur, "Rare B-side", str(uuid.uuid4()), anchor="name_exact")
        _owned(cur, anchored)                   # the copy has no MusicBrainz place for it
        seal_track(cur, AUTHOR, anchored, MODEL, recording=recording, first_hand=True)
        # beside it, what the track-level conditions still hold back
        guessed = _track(cur, "Guess", str(uuid.uuid4()), anchor="phantom")
        seal_track(cur, AUTHOR, guessed, MODEL, recording=str(uuid.uuid4()), first_hand=True)
        pulled = _track(cur, "Pulled", str(uuid.uuid4()), anchor="name_exact")
        seal_track(cur, AUTHOR, pulled, MODEL, recording=str(uuid.uuid4()))      # imported
        cur.execute("SELECT count(*) FROM album_tracks")
        assert cur.fetchone()[0] == 0
    assert _offered(pusher) == {anchored: [recording]}


def test_a_slot_under_an_anchored_album_vouches_for_a_phantom_anchored_artist(pusher):
    """MusicBrainz's own recording under its own release group needs no
    artist guess — and no seal on the album or the slot."""
    recording = str(uuid.uuid4())
    with pusher.cursor() as cur:
        track = _track(cur, "Streamed", str(uuid.uuid4()), anchor="phantom")
        seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()), first_hand=True)
        cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (track,))
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s)",
                    (album, str(uuid.uuid4())))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid)
                       VALUES (%s, %s, 1, %s)""", (album, track, recording))
    assert _offered(pusher) == {track: [recording]}


def test_an_owned_track_is_matched_by_its_binding_alone(carrier):
    recording = str(uuid.uuid4())
    with carrier.cursor() as cur:
        track = _track(cur, "Rare B-side", str(uuid.uuid4()))
        _owned(cur, track)
        cur.execute("""INSERT INTO track_mbids (track_id, recording_mbid, confidence, matcher_version)
                       VALUES (%s, %s, 'name_exact', 3)""", (track, recording))
    wanted = sync_queries.wanted_tracks(carrier, [recording, str(uuid.uuid4())], budget=100)
    assert wanted["segments"] == [track]
    assert wanted["track_mbids"] == []                  # its own binding is held
    taken = sync_queries.wanted_for_push(carrier, "segments", [{"track_uuid": track}], 100)
    assert [it["track_uuid"] for it in taken] == [track]
    # a binding pushed for it names this node's recording, or is not taken
    other = sync_queries.wanted_for_push(
        carrier, "track_mbids", [{"track_uuid": track, "recording_mbid": str(uuid.uuid4())}], 100)
    assert other == []


def test_a_damaged_id_is_never_asked_for_and_never_taken(pusher, carrier):
    """The pusher's track bears a raw tag's id; the carrier knows the same
    recording on its MusicBrainz-minted track. The carrier answers with its
    own id, which the pusher does not hold, so nothing moves; a push of the
    pusher's id is not taken."""
    recording = str(uuid.uuid4())
    with pusher.cursor() as cur:
        raw = _track(cur, "01 - rare b-side (remaster)", str(uuid.uuid4()), anchor="name_exact")
        _owned(cur, raw)
        seal_track(cur, AUTHOR, raw, MODEL, recording=recording, first_hand=True)
    with carrier.cursor() as cur:
        minted = _track(cur, "Rare B-side", str(uuid.uuid4()))
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s)",
                    (album, str(uuid.uuid4())))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid)
                       VALUES (%s, %s, 1, %s)""", (album, minted, recording))

    offer = sorted({r for recs in _offered(pusher).values() for r in recs})
    assert offer == [recording]
    answer = sync_queries.wanted_tracks(carrier, offer, budget=100)
    assert answer["segments"] == [minted] and raw not in sum(answer.values(), [])
    for category, uuids in answer.items():
        assert sync_queries.PULL_HANDLERS[category](pusher, uuids)["items"] == []
    pushed = sync_queries.PULL_HANDLERS["segments"](pusher, [raw])
    assert pushed["items"]                                      # what a stray push would carry
    assert sync_queries.wanted_for_push(carrier, "segments", pushed["items"], 100) == []
