"""A segment bundle the import gate refuses is not pulled again
(NODE-FIXES-2, B-212): the refusal is remembered against the bundle itself —
its track, the digest of its seals the inventory names it by, the gate's
revision (table sync_refusals) — never against the peer, so no walk asks any
peer for it while those stand, and one whose seals changed (a re-analysis,
another author) is asked for at once. Only a refusal on what the seals cover,
of a bundle whose every seal checks out: one a peer altered on the way is
asked for again of another. Until 2026-12-01 a node pulled the same ~36
off-the-grid segment bundles from the master at every walk (~2.5 min) and
dropped each (MASTER-PI F25).

On a real PostgreSQL built from the migrations: the peer's answers are this
database's own inventory and pulls of records sealed by an author, which are
then forgotten here (as tests/test_records_v4_wire_db.py serves them)."""

import copy
import sys
import uuid
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")

from desktop import sync_client  # noqa: E402
from desktop.p2p import birth_cert, sync_queries, witness  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402
from tests.p2p.test_witness import ISSUER  # noqa: E402

MODEL = sync_client.model_uuid("clap")
AUTHOR, OTHER_AUTHOR = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
CATEGORIES = {"segments": "segments", "audio-features": "audio_features",
              "instruments": "instruments"}


@pytest.fixture(autouse=True)
def trusted(monkeypatch):
    for mirror in (birth_cert, witness, sync_client):
        monkeypatch.setattr(mirror, "TRUSTED_AUTHORITIES", [ISSUER])


@pytest.fixture
def conn(scratch_dsn):
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)",
                    (MODEL,))
    yield c
    c.close()


def _forget(cur, track) -> None:
    for table in ("embeddings", "audio_features", "track_instruments", "track_mbids",
                  "analysis_sources"):
        cur.execute(f"DELETE FROM {table} WHERE track_id = %s", (track,))


class _Peer:
    """A peer serving what `author` sealed of `track` (its inventory, its
    pulls), the pulls it was asked for counted; `digests=False` a peer older
    than the inventory's digest."""
    base_url = "https://peer:1"

    def __init__(self, conn, track, author, **seal):
        self.peer_pubkey = uuid.uuid4().hex * 2
        with conn.cursor() as cur:
            _forget(cur, track)
            seal_track(cur, author, track, MODEL, recording=str(uuid.uuid4()),
                       instruments={"piano": 0.5}, **seal)
            self.inventory = sync_queries.get_inventory(conn, [track])
            # a peer of a release before CANON-SYNC-1, whose pull served an
            # off-the-grid bundle (sync_queries.off_grid_sql) as any other
            grid = sync_queries.off_grid_sql
            sync_queries.off_grid_sql = lambda *a, **k: "false"
            try:
                self.payloads = {c: sync_queries.PULL_HANDLERS[k](conn, [track])
                                 for c, k in CATEGORIES.items()}
            finally:
                sync_queries.off_grid_sql = grid
            _forget(cur, track)
        self.pulls = []

    def elsewhere(self, digests=True) -> "_Peer":
        """Another peer serving the same records (a carrier, a replica);
        `digests=False` one older than the inventory's digest."""
        peer = _Peer.__new__(_Peer)
        peer.peer_pubkey, peer.payloads, peer.pulls = uuid.uuid4().hex * 2, self.payloads, []
        peer.inventory = self.inventory if digests else {
            k: rows if k == "tracks" else [row[:3] if k == "embeddings" else row[:2] for row in rows]
            for k, rows in self.inventory.items()}
        return peer

    def get_health(self):
        return {"capabilities": ["segments"]}

    def sync_inventory(self, track_uuids):
        return self.inventory

    def sync_pull(self, category, uuids, headers=None):
        self.pulls.append(category)
        return self.payloads[category]


def _walk(peer, dsn, track) -> None:
    sync_client.SyncClient(peer, dsn).run_sync(sync_client.Gaps([track]))


def _segments(conn, track) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM embedding_segments es JOIN embeddings e "
                    "ON e.id = es.embedding_id WHERE e.track_id = %s", (track,))
        return cur.fetchone()[0]


def _refusals(conn) -> list:
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text, seal_digest, gate_rev, reason "
                    "FROM sync_refusals ORDER BY refused_at")
        return cur.fetchall()


def test_a_refused_record_is_pulled_once_from_any_peer_and_again_once_its_seals_change(conn,
                                                                                         scratch_dsn):
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'off the grid')", (track,))
    # three sealed segments of a track its seals call 15 s long: two windows
    master = _Peer(conn, track, AUTHOR, duration=15, segments=3)
    digest = master.inventory["embeddings"][0][3]

    _walk(master, scratch_dsn, track)
    assert master.pulls == ["segments", "audio-features", "instruments"]
    assert _segments(conn, track) == 0                        # the gate refused it
    assert _refusals(conn) == [(track, digest, sync_client.GATE_REV, "segments off the grid")]

    master.pulls.clear()
    _walk(master, scratch_dsn, track)                         # the next walk
    assert master.pulls == []
    replica = master.elsewhere()                              # the same record elsewhere
    _walk(replica, scratch_dsn, track)
    assert replica.pulls == []

    older = master.elsewhere(digests=False)
    _walk(older, scratch_dsn, track)                          # names no record: asked as before
    assert older.pulls == ["segments"] and _segments(conn, track) == 0

    # another author's analysis of the track, on its grid (what this node
    # held of it forgotten: the peer is made from this database)
    other = _Peer(conn, track, OTHER_AUTHOR, duration=95, segments=3)
    assert other.inventory["embeddings"][0][3] != digest
    _walk(other, scratch_dsn, track)
    assert other.pulls == ["segments", "audio-features", "instruments"]
    assert _segments(conn, track) == 3


def test_a_refusal_stands_under_its_gate_revision_alone(conn, scratch_dsn, monkeypatch):
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'off the grid')", (track,))
    peer = _Peer(conn, track, AUTHOR, duration=15, segments=3)
    _walk(peer, scratch_dsn, track)
    peer.pulls.clear()
    monkeypatch.setattr(sync_client, "GATE_REV", sync_client.GATE_REV + 1)
    _walk(peer, scratch_dsn, track)
    assert peer.pulls == ["segments"]
    assert [r[2] for r in _refusals(conn)] == [sync_client.GATE_REV]   # the new gate's verdict


def test_a_record_altered_on_the_way_is_not_remembered_and_comes_whole_from_another(conn,
                                                                                    scratch_dsn):
    """A peer that serves records altered under their real seals (the same
    digest in its inventory) costs this node that one pull: no refusal is
    remembered, and the records come from a peer that serves them whole —
    a field a seal covers altered (a duration) or one none does (a model's
    name), and a features record, whose refusals are never remembered."""
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'altered')", (track,))
    honest = _Peer(conn, track, AUTHOR, duration=95, segments=3)
    altering = honest.elsewhere()
    altering.payloads = {c: copy.deepcopy(p) for c, p in honest.payloads.items()}
    altering.payloads["audio-features"]["items"][0]["bpm"] = 99.0     # not what its author sealed
    bundle = altering.payloads["segments"]["items"][0]
    bundle["provenance"]["duration_seconds"] = 15                    # its grid, off by a lie
    _walk(altering, scratch_dsn, track)
    assert altering.pulls == ["segments", "audio-features", "instruments"]
    assert _refusals(conn) == [] and _segments(conn, track) == 0
    bundle["provenance"]["duration_seconds"] = 95
    bundle["model_name"] = "clap-other"                              # no seal covers it
    altering.pulls.clear()
    _walk(altering, scratch_dsn, track)
    assert altering.pulls == ["segments", "audio-features"]
    assert _refusals(conn) == [] and _segments(conn, track) == 0
    _walk(honest, scratch_dsn, track)
    assert honest.pulls == ["segments", "audio-features"]          # its instruments came whole
    assert _segments(conn, track) == 3
    with conn.cursor() as cur:
        cur.execute("SELECT bpm FROM audio_features WHERE track_id = %s", (track,))
        assert cur.fetchone()[0] != 99.0


def test_the_gate_revision_moves_with_the_formats_this_release_makes():
    """A refusal stands under GATE_REV: a release whose gate refuses
    otherwise — the grid, a segment's dimensions, its unit band — moves
    GATE_REV with it, or the bundles refused before are never asked for
    again. Moving one of these moves GATE_REV and this pin (and so does a
    change of _on_the_grid's rule, which no constant names)."""
    from desktop.p2p import record_sig as rs
    assert (sync_client.GATE_REV, rs.GRID_VERSION, sync_client.GRID_WINDOW_S,
            sync_client.MAX_GRID_WINDOWS, sync_client.VECTOR_DIM, sync_client.UNIT_NORM) == (
        1, 1, 10, 8640, 512, (0.99, 1.01))


def test_the_inventorys_digest_is_the_one_the_importer_computes(conn):
    """The two spellings of one rule — the inventory's SQL and the importer's
    Python — agree on a bundle of segments from two embeddings."""
    track, second_model = str(uuid.uuid4()), sync_client.model_uuid("clap-2")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 't')", (track,))
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap-2', 512)",
                    (second_model,))
        seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()), segments=4)
        cur.execute("DELETE FROM audio_features WHERE track_id = %s", (track,))   # one a track
        seal_track(cur, OTHER_AUTHOR, track, second_model, recording=str(uuid.uuid4()),
                   segments=2, chromaprint="AQAAother")
    inventory = sync_queries.get_inventory(conn, [track])
    bundle = sync_queries.PULL_HANDLERS["segments"](conn, [track])["items"][0]
    assert len(bundle["segments"]) == 6
    assert inventory["embeddings"][0][3] == sync_client._bundle_digest(bundle)
