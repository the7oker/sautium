"""PHANTOM-ANCHOR-1 (B-487): an artist the phantom canon anchored by name and
genres while he had no file ('phantom') is raised to 'overlap_verified' by
content verification of the same pair, and his first-hand analysis is
offered to carriers from then on.

- the cascade's plan raises the artist's own phantom anchor of the MBID it
  verifies, never a namesake's — another artist's plan neither takes it nor
  raises it (the track-only pass: test_canon_group_word_db);
- the promote step raises a phantom anchor the artist's own files'
  recordings credit, leaves one they do not credit, an 'ai' one and one of an
  artist with no file, and is idempotent (name_exact: test_background_cost_db);
- the carry's offer, which takes no phantom anchor as an identity, takes the
  raised artist's sealed tracks.

On the module's scratch database; MusicBrainz is tests/mb_fakes.py's fake."""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice, mbid  # noqa: E402


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node with the MusicBrainz dump (its marker set), the catalogue empty."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE listening_history, similar_artists, artist_name_aliases CASCADE")
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"d1\"')")
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def _anchors(conn) -> list:
    with conn.cursor() as cur:
        cur.execute("SELECT mbid::text, artist_id::text, confidence::text FROM artist_mbids")
        return sorted(cur.fetchall())


def _phantom(cur, gid: str, artist_id: str) -> None:
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom')",
                (gid, artist_id))


def _owned_recording(cur, s: Slice, album: str, credit_id: int, rec: str) -> None:
    """The album's one file stamped with `rec`, a recording MusicBrainz
    credits as `credit_id`."""
    s.release(mbid(), "LP", s.release_group(mbid(), "LP", credit_id), credit_id, [("T1", 200000, rec)])
    cur.execute("UPDATE media_files SET recording_mbid = %s WHERE album_variant_id IN "
                "(SELECT id FROM album_variants WHERE album_id = %s)", (rec, album))


def test_the_cascade_raises_the_artists_own_phantom_anchor_never_a_namesakes(node):
    from canon import content
    gid, namesakes = mbid(), mbid()
    with node.cursor() as cur:
        aurora = Library(cur, "Aurora")
        aurora.album("LP", [("T1", 200.0)])
        other = Library(cur, "Aurora Borealis")
        other.album("EP", [("N1", 100.0)])
        _phantom(cur, gid, aurora.id)
        _phantom(cur, namesakes, other.id)

    # another artist's plan naming either MBID takes neither, raises neither
    content.apply_artist(other.id, "Aurora Borealis", {"albums": [], "artist_mbids": [gid]})
    content.apply_artist(aurora.id, "Aurora", {"albums": [], "artist_mbids": [namesakes]})
    assert _anchors(node) == sorted([(gid, aurora.id, "phantom"), (namesakes, other.id, "phantom")])

    # the artist's own plan verifies the pair: the cascade's anchor now
    assert content.apply_artist(aurora.id, "Aurora", {"albums": [], "artist_mbids": [gid]})["artist_mbids"] == 1
    assert _anchors(node) == sorted([(gid, aurora.id, "overlap_verified"), (namesakes, other.id, "phantom")])
    # and again: nothing left to raise
    assert content.apply_artist(aurora.id, "Aurora", {"albums": [], "artist_mbids": [gid]})["artist_mbids"] == 0


def test_the_promote_step_raises_a_phantom_anchor_its_own_files_credit(node):
    from canon.content import promote_name_anchors
    gid, elsewhere, judged, unowned = mbid(), mbid(), mbid(), mbid()
    with node.cursor() as cur:
        s = Slice(cur)
        aurora = Library(cur, "Aurora")
        _owned_recording(cur, s, aurora.album("LP", [("T1", 200.0)]),
                         s.credit((s.artist(gid, "Aurora"), "Aurora")), mbid())
        _phantom(cur, gid, aurora.id)
        # a phantom anchor his files do not credit: another namesake's records
        stranger = Library(cur, "Nimbus")
        _owned_recording(cur, s, stranger.album("LP", [("T1", 200.0)]),
                         s.credit((s.artist(mbid(), "Nimbus"), "Nimbus")), mbid())
        _phantom(cur, elsewhere, stranger.id)
        # the AI canon's link his files credit: its group may be what stamped them
        ai = Library(cur, "Cirrus")
        _owned_recording(cur, s, ai.album("LP", [("T1", 200.0)]),
                         s.credit((s.artist(judged, "Cirrus"), "Cirrus")), mbid())
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'ai')",
                    (judged, ai.id))
        # a similar-artist stub, no file
        stub = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Stratus')", (stub,))
        s.artist(unowned, "Stratus")
        _phantom(cur, unowned, stub)

    assert promote_name_anchors() == {"promoted": 1}
    assert _anchors(node) == sorted([(gid, aurora.id, "overlap_verified"), (elsewhere, stranger.id, "phantom"),
                                     (judged, ai.id, "ai"), (unowned, stub, "phantom")])
    assert promote_name_anchors() == {"promoted": 0}


def test_the_carry_offers_the_raised_artists_sealed_tracks(node):
    """The B-487 case: an owned artist whose only anchor is the phantom
    canon's, his album bound by the cascade, its analysis first-hand and
    sealed — nothing of it is offered until the promote step raises the
    anchor, then the track is, under its binding's recording."""
    from canon.content import promote_name_anchors
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from desktop import sync_client
    from desktop.p2p import sync_queries
    from tests.p2p.sealed_records import seal_track
    model = sync_client.model_uuid("clap")
    gid, rec = mbid(), mbid()
    with node.cursor() as cur:
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512) "
                    "ON CONFLICT DO NOTHING", (model,))
        s = Slice(cur)
        aurora = Library(cur, "Aurora")
        _owned_recording(cur, s, aurora.album("LP", [("T1", 200.0)]),
                         s.credit((s.artist(gid, "Aurora"), "Aurora")), rec)
        _phantom(cur, gid, aurora.id)
        cur.execute("SELECT track_id::text FROM media_files")
        (track,), = cur.fetchall()
        seal_track(cur, Ed25519PrivateKey.generate(), track, model, recording=rec, first_hand=True)

    assert sync_queries.get_pushable_tracks(node, 500) == []
    assert promote_name_anchors() == {"promoted": 1}
    assert [(r["track_uuid"], r["recordings"]) for r in sync_queries.get_pushable_tracks(node, 500)] == \
        [(track, [rec])]
