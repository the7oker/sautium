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

from desktop.p2p import record_sig as rs, sync_queries  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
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
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (MODEL, rs.SEGMENT_MODEL_NAME))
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


def _owned(cur, track: str) -> str:
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Copy')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m') RETURNING id",
                (album,))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (%s, %s, %s)",
                (track, cur.fetchone()[0], f"/m/{track}.flac"))
    return album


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


def test_a_slot_under_a_group_the_ai_canon_gave_vouches_for_nothing(pusher):
    """AI-CANON-ALBUM: the AI canon's group is a judgment, not MusicBrainz's
    own release group — no anchor for an artist guess."""
    with pusher.cursor() as cur:
        track = _track(cur, "Streamed", str(uuid.uuid4()), anchor="phantom")
        seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()), first_hand=True)
        cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (track,))
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence) VALUES (%s, 'LP', %s, 'ai')",
                    (album, str(uuid.uuid4())))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid)
                       VALUES (%s, %s, 1, %s)""", (album, track, str(uuid.uuid4())))
    assert _offered(pusher) == {}


def test_an_artist_the_ai_canon_bound_is_no_anchor(pusher):
    """B-433: the AI canon's artist MBID is a judgment, as a phantom's is a
    guess: it vouches for no track's identity — the cascade's verification
    of the same pair does."""
    recording = str(uuid.uuid4())
    with pusher.cursor() as cur:
        artist = str(uuid.uuid4())
        track = _track(cur, "Judged", artist, anchor="ai")
        _owned(cur, track)
        seal_track(cur, AUTHOR, track, MODEL, recording=recording, first_hand=True)
    assert _offered(pusher) == {}
    with pusher.cursor() as cur:
        cur.execute("UPDATE artist_mbids SET confidence = 'overlap_verified' WHERE artist_id = %s", (artist,))
    assert _offered(pusher) == {track: [recording]}


def test_a_slot_of_the_discography_minted_off_the_ais_link_vouches_for_nothing(pusher):
    """B-433 (Q6): MusicBrainz's group of an album minted off the artist's
    MBID the AI canon gave is the judgment in another form — the album is
    "the artist's" only by it — until a verified tier raises the link."""
    recording = str(uuid.uuid4())
    with pusher.cursor() as cur:
        artist = str(uuid.uuid4())
        track = _track(cur, "Streamed", artist, anchor="ai")
        seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()), first_hand=True)
        cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (track,))
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s)",
                    (album, str(uuid.uuid4())))
        cur.execute("""INSERT INTO album_artists (album_id, artist_id, role, mbid)
                       SELECT %s, artist_id, 'primary', mbid FROM artist_mbids WHERE artist_id = %s""",
                    (album, artist))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid)
                       VALUES (%s, %s, 1, %s)""", (album, track, recording))
    assert _offered(pusher) == {}
    with pusher.cursor() as cur:
        cur.execute("UPDATE artist_mbids SET confidence = 'overlap_verified' WHERE artist_id = %s", (artist,))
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


def test_a_pushed_binding_names_the_recording_of_the_tracks_slot_or_is_not_taken(carrier):
    """An owned track with a MusicBrainz place and no binding of its own:
    a binding pushed for it is taken for the slot's recording alone."""
    recording = str(uuid.uuid4())
    with carrier.cursor() as cur:
        track = _track(cur, "Rare B-side", str(uuid.uuid4()))
        _owned(cur, track)
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s)",
                    (album, str(uuid.uuid4())))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid)
                       VALUES (%s, %s, 1, %s)""", (album, track, recording))
    other = sync_queries.wanted_for_push(
        carrier, "track_mbids", [{"track_uuid": track, "recording_mbid": str(uuid.uuid4())}], 100)
    assert other == []
    same = sync_queries.wanted_for_push(
        carrier, "track_mbids", [{"track_uuid": track, "recording_mbid": recording}], 100)
    assert [it["track_uuid"] for it in same] == [track]


def test_a_binding_of_a_recording_another_track_binds_here_is_never_asked_for(carrier):
    """B-487: MusicBrainz's slot "Super‐Charger Heaven", whose recording
    this node's own file binds under the file's title "Super Charger Heaven".
    A binding is kept by its recording (track_mbids' key, _import_track_mbids),
    so the slot is asked for none and a push of one is not taken — until 2026-12-19
    both were, and the same bindings were carried every walk and kept out
    every time. Once the recording is bound nowhere here, both name it."""
    recording = str(uuid.uuid4())
    with carrier.cursor() as cur:
        slot = _track(cur, "Super‐Charger Heaven", str(uuid.uuid4()))
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s) RETURNING id",
                    (str(uuid.uuid4()), str(uuid.uuid4())))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid)
                       VALUES (%s, %s, 1, %s)""", (cur.fetchone()[0], slot, recording))
        own = _track(cur, "Super Charger Heaven", str(uuid.uuid4()))
        _owned(cur, own)
        cur.execute("""INSERT INTO track_mbids (track_id, recording_mbid, confidence, matcher_version)
                       VALUES (%s, %s, 'overlap_verified', 3)""", (own, recording))
    push = [{"track_uuid": slot, "recording_mbid": recording}]
    answer = sync_queries.wanted_tracks(carrier, [recording], budget=100)
    assert answer["track_mbids"] == [] and answer["segments"] == [own, slot]   # the taken first
    assert sync_queries.wanted_for_push(carrier, "track_mbids", push, 100) == []

    with carrier.cursor() as cur:
        cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (own,))
    assert sync_queries.wanted_tracks(carrier, [recording], budget=100)["track_mbids"] == [slot]
    assert sync_queries.wanted_for_push(carrier, "track_mbids", push, 100) == push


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


def test_an_owned_picks_tracks_are_left_out_of_the_announce_tail_by_its_files(pusher):
    """A seed pick held as a copy with no tracklist row: its files' tracks
    are the pick's, as a tracklist's would be — the seed announces them."""
    with pusher.cursor() as cur:
        picked = _track(cur, "Picked", str(uuid.uuid4()), anchor="name_exact")
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (_owned(cur, picked),))
        seal_track(cur, AUTHOR, picked, MODEL, recording=str(uuid.uuid4()), first_hand=True)
        rare_artist = str(uuid.uuid4())
        rare = _track(cur, "Rare", rare_artist, anchor="name_exact")
        _owned(cur, rare)
        seal_track(cur, AUTHOR, rare, MODEL, recording=str(uuid.uuid4()), first_hand=True)
    tail = sync_queries.db_query(pusher, sync_queries.ANNOUNCE_TAIL_SQL, [10])
    assert [r["artist_uuid"] for r in tail] == [rare_artist]


def test_an_owned_albums_session_snapshot_is_its_copys_files(pusher):
    """An album session whose live queue a foreign one replaced: the
    snapshot is the album's own tracks, its copy's files in their order."""
    from psycopg2.extras import RealDictCursor
    from playback.sessions import _snapshot_slots_for
    with pusher.cursor() as cur:
        first = _track(cur, "First", str(uuid.uuid4()))
        album = _owned(cur, first)
        second = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Second')", (second,))
        cur.execute("SELECT album_variant_id FROM media_files WHERE track_id = %s", (first,))
        variant = cur.fetchone()[0]
        cur.execute("UPDATE media_files SET track_number = 2 WHERE track_id = %s", (first,))
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, track_number) "
                    "VALUES (%s, %s, '/m/second.flac', 1)", (second, variant))
        cur.execute("SELECT track_id::text, id FROM media_files")
        files = dict(cur.fetchall())
    with pusher.cursor(cursor_factory=RealDictCursor) as cur:
        snapshot = _snapshot_slots_for(cur, {"origin": "album", "origin_album_id": album},
                                       [(str(uuid.uuid4()), None, None)])
    assert snapshot == [(second, files[second], album), (first, files[first], album)]
