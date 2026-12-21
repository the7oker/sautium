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

A lyric vector set likewise since 2026-12-15 (LYRIC-SEALS-1, B-463), by the
digest the inventory's lyrics row ends with — an asker older than it reads
the row's first four fields as before. A set whose seals do not check out is
asked for again, and its drop names the node that served it: the same ten
sets were dropped at every sync for a day, by a line that named no holder.

On a real PostgreSQL built from the migrations: the peer's answers are this
database's own inventory and pulls of records sealed by an author, which are
then forgotten here (as tests/test_records_v4_wire_db.py serves them)."""

import base64
import contextlib
import copy
import logging
import sys
import uuid
from pathlib import Path
from unittest import mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")

from desktop import sync_client  # noqa: E402
from desktop.p2p import birth_cert, record_sig as rs, sync_queries, terms, witness  # noqa: E402
from tests.p2p.sealed_records import (STAMPED_AT, TERMS_TEXT, hold_lyric_set,  # noqa: E402
                                      lyric_set, pub, seal_track)
from tests.p2p.test_witness import ISSUER  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
OTHER_MODEL = sync_client.model_uuid("clap-2")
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
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512), "
                    "(%s, 'clap-2', 512)", (MODEL, rs.SEGMENT_MODEL_NAME, OTHER_MODEL))
    yield c
    c.close()


def _forget(cur, track) -> None:
    for table in ("embeddings", "audio_features", "track_instruments", "track_mbids",
                  "analysis_sources"):
        cur.execute(f"DELETE FROM {table} WHERE track_id = %s", (track,))


class _Peer:
    """A peer serving what `author` sealed of `track` under `model` (its
    inventory, its pulls), the pulls it was asked for counted; `digests=False`
    a peer older than the inventory's digest. `beside`: (author, model,
    segments) of a second grid it holds of the track; `any_model`: a peer of a
    release before SYNC-SEAL-2, which served every model's sealed segments of
    a track as one bundle."""
    base_url = "https://peer:1"

    def __init__(self, conn, track, author, model=MODEL, beside=None, any_model=False, **seal):
        self.peer_pubkey = uuid.uuid4().hex * 2
        with conn.cursor() as cur:
            _forget(cur, track)
            seal_track(cur, author, track, model, recording=str(uuid.uuid4()),
                       instruments={"piano": 0.5}, **seal)
            if beside:
                other_author, other_model, segments = beside
                cur.execute("DELETE FROM audio_features WHERE track_id = %s", (track,))  # one a track
                seal_track(cur, other_author, track, other_model, recording=str(uuid.uuid4()),
                           segments=segments, chromaprint="AQAAother")
            with contextlib.ExitStack() as older:
                # a peer of a release before CANON-SYNC-1, whose pull served an
                # off-the-grid bundle (sync_queries.off_grid_sql) as any other
                older.enter_context(mock.patch.object(sync_queries, "off_grid_sql",
                                                      lambda *a, **k: "false"))
                if any_model:
                    older.enter_context(mock.patch.object(sync_queries, "served_model",
                                                          lambda *a, **k: "true"))
                self.inventory = sync_queries.get_inventory(conn, [track])
                self.payloads = {c: sync_queries.PULL_HANDLERS[k](conn, [track])
                                 for c, k in CATEGORIES.items()}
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


# The rules each gate revision refuses by — the grid, a segment's dimensions,
# its unit band, a lyric set's text rule and its vectors' dimensions, and the
# one model a segment is of (since 2026-12-21, SYNC-SEAL-2: a stricter gate,
# under which every refusal of revision 1 stands). A row is history: never
# edited, only added to.
GATE_REVISIONS = {1: (1, 10, 8640, 512, (0.99, 1.01), 1, 1024,
                      "389b93e6-7387-5c65-bef6-4efc6088472d")}


def test_the_gate_revision_moves_with_the_formats_this_release_makes():
    """A refusal stands under GATE_REV: a release whose gate refuses
    otherwise — any of the rules GATE_REVISIONS names — moves GATE_REV with
    it, or the records refused before are never asked for again (a bundle of
    a model no longer pinned, refused for good). Moving one of these moves
    GATE_REV and adds its row here (and so does a change of _on_the_grid's
    rule, which no constant names)."""
    rules = (rs.GRID_VERSION, sync_client.GRID_WINDOW_S, sync_client.MAX_GRID_WINDOWS,
             sync_client.VECTOR_DIM, sync_client.UNIT_NORM, rs.LYRICS_TEXT_RULE, rs.LYRICS_DIM,
             rs.SEGMENT_MODEL_UUID)
    assert sync_client.GATE_REV == max(GATE_REVISIONS)
    assert GATE_REVISIONS[sync_client.GATE_REV] == rules


def test_the_inventorys_digest_is_the_one_the_importer_computes(conn):
    """The two spellings of one rule — the inventory's SQL and the importer's
    Python — agree on a holder's bundle of a track it holds two models'
    grids of: the pinned model's alone, as the pull serves it (B-467)."""
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 't')", (track,))
        seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()), segments=4)
        cur.execute("DELETE FROM audio_features WHERE track_id = %s", (track,))   # one a track
        seal_track(cur, OTHER_AUTHOR, track, OTHER_MODEL, recording=str(uuid.uuid4()),
                   segments=2, chromaprint="AQAAother")
    inventory = sync_queries.get_inventory(conn, [track])
    [bundle] = sync_queries.PULL_HANDLERS["segments"](conn, [track])["items"]
    assert (bundle["model_uuid"], len(bundle["segments"])) == (MODEL, 4)
    assert [row[:3] for row in inventory["embeddings"]] == [[track, 2, 4]]
    assert inventory["embeddings"][0][3] == sync_client._seals_digest(bundle["segments"])


def test_a_holder_of_two_models_grids_of_a_track_serves_one_bundle_the_asker_takes(conn,
                                                                                  scratch_dsn):
    """B-467: a holder of two models' grids of a track (a peer's bundle of
    another model beside its own) served every sealed segment as one bundle
    under the first's model and provenance; every asker's gate dropped it —
    duplicate windows, seals that do not verify under those fields — and,
    not every seal of it checking out as served, asked for it again at every
    sync.
    The holder serves the pinned model's grid alone: taken at the first
    walk, held at the next."""
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'two models')", (track,))
    holder = _Peer(conn, track, AUTHOR, segments=4, beside=(OTHER_AUTHOR, OTHER_MODEL, 2))
    _walk(holder, scratch_dsn, track)
    assert holder.pulls == ["segments", "audio-features", "instruments"]
    with conn.cursor() as cur:
        cur.execute("""SELECT e.model_id::text, count(*) FROM embedding_segments es
                         JOIN embeddings e ON e.id = es.embedding_id
                        WHERE e.track_id = %s GROUP BY 1""", (track,))
        assert cur.fetchall() == [(MODEL, 4)]
    holder.pulls.clear()
    _walk(holder, scratch_dsn, track)
    assert holder.pulls == [] and _refusals(conn) == []


def test_a_bundle_of_another_model_is_refused_once(conn, scratch_dsn):
    """A grid in another model's space compares with none of this one's: the
    gate refuses an author's bundle of any model but the pinned one, as an
    older holder serves it, and remembers it by its seals (the model is in
    every one): no peer is asked for it again. A holder older than
    SYNC-SEAL-2 holding both models' grids serves them as one bundle, which
    the gate drops as before and never remembers — not every seal of it
    checks out as served."""
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'another model')", (track,))
    older = _Peer(conn, track, AUTHOR, model=OTHER_MODEL, any_model=True)
    # under the CLAP's name, as a release that took a peer's word for the
    # pair may hold it (db_migrate's zero-shot step names such a row): the
    # name, which no seal covers, says nothing of whose the bundle is
    older.payloads["segments"]["items"][0]["model_name"] = rs.SEGMENT_MODEL_NAME
    _walk(older, scratch_dsn, track)
    assert older.pulls == ["segments", "audio-features", "instruments"]
    assert _segments(conn, track) == 0
    assert _refusals(conn) == [(track, older.inventory["embeddings"][0][3], sync_client.GATE_REV,
                                "a model this release does not compute")]
    older.pulls.clear()
    _walk(older, scratch_dsn, track)
    assert older.pulls == []

    merged = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'two models, one bundle')", (merged,))
    both = _Peer(conn, merged, AUTHOR, segments=4, beside=(OTHER_AUTHOR, OTHER_MODEL, 2),
                 any_model=True)
    assert len(both.payloads["segments"]["items"][0]["segments"]) == 6
    _walk(both, scratch_dsn, merged)
    assert both.pulls == ["segments", "audio-features", "instruments"]
    assert _segments(conn, merged) == 0 and len(_refusals(conn)) == 1
    both.pulls.clear()
    _walk(both, scratch_dsn, merged)
    assert both.pulls == ["segments"]


def _grids(conn, track) -> set:
    """The track's grids: (embedding id, model, imported, segments)."""
    with conn.cursor() as cur:
        cur.execute("""SELECT e.id, e.model_id::text, s.imported, count(es.id)
                         FROM embeddings e JOIN analysis_sources s ON s.id = e.analysis_source_id
                         LEFT JOIN embedding_segments es ON es.embedding_id = e.id
                        WHERE e.track_id = %s GROUP BY 1, 2, 3""", (track,))
        return set(cur.fetchall())


def _grid_of_another_model(conn, track, first_hand: bool) -> None:
    """This node's grid of the track in another model's space alone — a
    peer's taken before the gate refused them, or its own (a node that once
    ran another CLAP)."""
    with conn.cursor() as cur:
        seal_track(cur, OTHER_AUTHOR, track, OTHER_MODEL, recording=str(uuid.uuid4()),
                   chromaprint="AQAAother", first_hand=first_hand)
        for table in ("audio_features", "track_instruments", "track_mbids"):
            cur.execute(f"DELETE FROM {table} WHERE track_id = %s", (track,))


def test_a_grid_of_another_model_is_held_by_nobody_and_the_served_one_replaces_it(conn,
                                                                                  scratch_dsn):
    """What a node says it holds is what its inventory serves (P2P_NETWORK §
    the holdings filter): a grid of another model alone is no holding — not
    in the holdings, nor the announce, nor the inventory — but a gap, and the
    served model's grid, once it lands, replaces an imported one: one grid a
    track. A grid of this node's own analysis is never touched: the served
    grid lands beside it (SYNC-SEAL-2, 2026-12-21)."""
    def holds(track) -> bool:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {sync_queries.HOLDS_SEGMENTS.format(t='%s::uuid')}", (track,))
            return cur.fetchone()[0]

    def holdings() -> set:
        with conn.cursor() as cur:
            cur.execute(sync_queries._HOLDINGS_TRACKS_SQL)
            return {r[0] for r in cur.fetchall()}

    taken, own = str(uuid.uuid4()), str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'taken'), (%s, 'own')", (taken, own))
    peers = {track: _Peer(conn, track, AUTHOR) for track in (taken, own)}
    _grid_of_another_model(conn, taken, first_hand=False)
    _grid_of_another_model(conn, own, first_hand=True)
    (own_grid,) = _grids(conn, own)
    for track in (taken, own):
        assert not holds(track)
        assert track not in holdings()
        assert sync_queries.get_inventory(conn, [track])["embeddings"] == []

    for track, peer in peers.items():
        _walk(peer, scratch_dsn, track)
        assert peer.pulls == ["segments", "audio-features", "instruments"]
        assert holds(track) and track in holdings()
    assert {g[1:] for g in _grids(conn, taken)} == {(MODEL, True, 3)}
    assert {g[1:] for g in _grids(conn, own)} == {(MODEL, True, 3), own_grid[1:]}
    assert own_grid in _grids(conn, own)
    for track, peer in peers.items():
        peer.pulls.clear()
        _walk(peer, scratch_dsn, track)
        assert peer.pulls == [] and _refusals(conn) == []


# -- lyric vector sets (LYRIC-SEALS-1, B-463) ---------------------------------

@pytest.fixture
def accepted(conn, monkeypatch):
    """This node's owner accepted the test's version 1 of the network's terms:
    it searches lyrics, and pulls lyric vector sets."""
    monkeypatch.setattr(terms, "TEXTS", {1: TERMS_TEXT})
    with conn.cursor() as cur:
        cur.execute("TRUNCATE terms_accepted")
        cur.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)",
                    (TERMS_TEXT,))


class _LyricPeer(_Peer):
    """A peer serving an author's sealed lyric set (its inventory, its pull),
    the pulls it was asked for counted: held here only while it is made."""

    def __init__(self, conn, item, batches):
        self.peer_pubkey = uuid.uuid4().hex * 2
        track = item["track_uuid"]
        with conn.cursor() as cur:
            hold_lyric_set(cur, item, batches, first_hand=True)
            self.inventory = sync_queries.get_inventory(conn, [track])
            self.payloads = {"lyrics-vectors": sync_queries.pull_lyrics_vectors(
                conn, [track], terms_version=1)}
            cur.execute("DELETE FROM lyrics_embeddings WHERE track_id = %s", (track,))
        self.pulls = []

    def elsewhere(self, digests=True) -> "_LyricPeer":
        """Another peer serving the same set; `digests=False` one older than
        the lyrics row's digest (0.3.12, 0.3.13)."""
        peer = _LyricPeer.__new__(_LyricPeer)
        peer.peer_pubkey, peer.payloads, peer.pulls = uuid.uuid4().hex * 2, self.payloads, []
        peer.inventory = self.inventory if digests else {
            k: [row[:4] for row in rows] if k == "lyrics" else rows
            for k, rows in self.inventory.items()}
        return peer

    def get_health(self):
        return {"capabilities": ["lyrics-vectors"]}


def _walk_lyrics(peer, dsn, track) -> None:
    sync_client.SyncClient(peer, dsn, searches_lyrics=lambda: True).run_sync(
        sync_client.Gaps([track]))


def _lyric_rows(conn, track) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM lyrics_embeddings WHERE track_id = %s", (track,))
        return cur.fetchone()[0]


def _own_digest(item) -> str:
    return sync_queries.seals_digest([(v["i"], v["signature"], v["batch_root"])
                                      for v in item["vectors"]])


def _sung(conn) -> str:
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung')", (track,))
    return track


def test_a_refused_lyric_set_is_pulled_once_from_any_peer_and_again_once_its_seals_change(
        conn, accepted, scratch_dsn):
    """An author sealed a set of two chunks off the unit sphere: its gate's
    refusal is remembered by the set — its track, the digest the inventory's
    lyrics row ends with —, and no peer is asked for it again; a peer older
    than the digest is, as before; the author's newer set, whose seals are
    others, is taken at once."""
    track = _sung(conn)
    bent = _LyricPeer(conn, *lyric_set(AUTHOR, track, chunks=2, stretch=2.0))
    [row] = bent.inventory["lyrics"]
    digest = row[4]

    _walk_lyrics(bent, scratch_dsn, track)
    assert bent.pulls == ["lyrics-vectors"]
    assert _lyric_rows(conn, track) == 0                      # the gate refused it
    assert _refusals(conn) == [(track, digest, sync_client.GATE_REV, "a vector off the unit sphere")]

    bent.pulls.clear()
    _walk_lyrics(bent, scratch_dsn, track)                    # the next walk
    assert bent.pulls == []
    replica = bent.elsewhere()                                # the same set elsewhere
    _walk_lyrics(replica, scratch_dsn, track)
    assert replica.pulls == []

    older = bent.elsewhere(digests=False)
    _walk_lyrics(older, scratch_dsn, track)                   # names no set: asked as before
    assert older.pulls == ["lyrics-vectors"] and _lyric_rows(conn, track) == 0
    assert len(_refusals(conn)) == 1                          # the same verdict, once

    newer = _LyricPeer(conn, *lyric_set(AUTHOR, track, chunks=2, seed=2,
                                        stamped_at="2026-11-10T10:00:00Z"))
    assert newer.inventory["lyrics"][0][4] != digest
    _walk_lyrics(newer, scratch_dsn, track)
    assert newer.pulls == ["lyrics-vectors"]
    assert _lyric_rows(conn, track) == 2


def test_a_lyric_set_whose_seals_do_not_check_out_is_asked_again_and_its_server_named(
        conn, accepted, scratch_dsn, caplog):
    """B-463's shape: a peer serves a set whose bytes are not the ones its
    seals were made over (it flipped a zero's sign; any peer may alter what
    it serves under real seals). Nothing is remembered — the same seals are
    asked for again, and a holder that serves them right is taken —, and the
    drop names the node that served it by its node id, never its address."""
    track = _sung(conn)
    honest = _LyricPeer(conn, *lyric_set(AUTHOR, track))
    wrong = honest.elsewhere()
    wrong.payloads = copy.deepcopy(honest.payloads)
    chunk = wrong.payloads["lyrics-vectors"]["items"][0]["vectors"][0]
    raw = bytearray(base64.b64decode(chunk["v"]))
    raw[1] ^= 0x80                                            # the first value's sign
    chunk["v"] = base64.b64encode(bytes(raw)).decode("ascii")

    with caplog.at_level(logging.WARNING, logger="desktop.sync_client"):
        _walk_lyrics(wrong, scratch_dsn, track)
    assert wrong.pulls == ["lyrics-vectors"] and _lyric_rows(conn, track) == 0
    assert _refusals(conn) == []
    [line] = [r.getMessage() for r in caplog.records if "dropping lyric vectors" in r.getMessage()]
    assert line == (f"sync import: dropping lyric vectors {track[:8]} — seal invalid "
                    f"(served by node {wrong.peer_pubkey[:16]}…)")
    assert wrong.base_url not in line

    _walk_lyrics(wrong, scratch_dsn, track)
    assert wrong.pulls == ["lyrics-vectors"] * 2              # asked for again
    _walk_lyrics(honest, scratch_dsn, track)
    assert honest.pulls == ["lyrics-vectors"] and _lyric_rows(conn, track) == 1


# _needed_lyrics' reading of an inventory's lyrics row on dev main db92a573
# (0.3.12 and 0.3.13 read it so), verbatim but for its module's names: the
# oracle of what an asker older than the row's digest makes of it.
def _offered_before_the_digest(rows, accepted):
    _is_uuid, _is_pubkey, _is_int = (sync_client._is_uuid, sync_client._is_pubkey,
                                     sync_client._is_int)
    return {row[0]: (row[1], row[2]) for row in rows
            if isinstance(row, list) and len(row) >= 4 and _is_uuid(row[0])
            and _is_pubkey(row[1]) and _is_int(row[2]) and _is_int(row[3])
            and 0 < row[3] <= accepted}


def test_an_asker_older_than_the_lyric_digest_reads_the_row_as_before(conn, accepted):
    """The digest ends the inventory's lyrics row: an asker of 0.3.12 or
    0.3.13 reads the row by index — its track, its author, its newest stamp,
    its terms version — and keeps the row whole when it merges inventories
    (_asked reads the first field), so it plans the set as it did."""
    track = _sung(conn)
    item, batches = lyric_set(AUTHOR, track, chunks=3)
    with conn.cursor() as cur:
        hold_lyric_set(cur, item, batches, first_hand=True)
    [row] = sync_queries.get_inventory(conn, [track])["lyrics"]
    assert len(row) == 5 and sync_client._is_digest(row[4])
    assert sync_client._asked([row], {track}) == [row]
    stamped = sync_client._unix(STAMPED_AT)
    assert _offered_before_the_digest([row], 1) == _offered_before_the_digest([row[:4]], 1) == {
        track: (pub(AUTHOR), stamped)}


@pytest.mark.parametrize("chunks", [1, 2, 3])
def test_the_inventorys_lyric_digest_is_the_one_the_importer_computes(conn, accepted, chunks):
    """The two spellings of one rule — SERVED_LYRICS' SQL and the importer's
    Python (seals_digest) — agree on a set of each size, and on the
    segments' rule."""
    track = _sung(conn)
    item, batches = lyric_set(AUTHOR, track, chunks=chunks)
    with conn.cursor() as cur:
        hold_lyric_set(cur, item, batches, first_hand=True)
    [row] = sync_queries.get_inventory(conn, [track])["lyrics"]
    answer = sync_queries.pull_lyrics_vectors(conn, [track], terms_version=1)
    [served] = answer["items"]
    assert row[4] == sync_client._lyric_set_authored_digest(
        served, sync_client.SyncClient._batch_verifier(answer["batches"])) == _own_digest(item)


@pytest.mark.parametrize("made, handed, why, remembered", [
    ({"text_rule": 2}, {}, "a text rule this build does not cut", True),
    ({"dim": 512}, {}, "a vector of another dimension", True),
    ({"stretch": 2.0}, {}, "a vector off the unit sphere", True),
    ({}, {"model_uuid": str(uuid.uuid4())}, "a model this node does not search with", False)])
def test_a_lyric_set_is_remembered_refused_on_what_its_seals_cover_alone(
        conn, accepted, scratch_dsn, made, handed, why, remembered):
    """A newer author's text rule, a vector of another dimension, one off the
    unit sphere — each sealed over by its author — are verdicts on the set,
    remembered by its seals; a field no seal covers (the model's id) is not,
    and the set is asked for again."""
    track = _sung(conn)
    item, batches = lyric_set(AUTHOR, track, chunks=2, **made)
    client = sync_client.SyncClient(None, scratch_dsn)
    try:
        assert client._import_items("lyrics", {"items": [dict(item, **handed)],
                                               "batches": batches}) == 0
    finally:
        client._close_conn()
    assert _refusals(conn) == ([(track, _own_digest(item), sync_client.GATE_REV, why)]
                               if remembered else [])


@pytest.mark.parametrize("copied", ["lyric set", "segment bundle"])
def test_a_refusal_is_remembered_by_the_seals_checked_never_by_seals_handed_beside_them(
        conn, accepted, scratch_dsn, copied):
    """No peer plants a refusal of another author's record: a lyric set it
    sealed itself off the unit sphere, handed with a list of seals copied
    from the track's honest lyric set or segment bundle beside its chunks
    (and the honest batch), is remembered by its own chunks' seals alone —
    never by the honest record's digest, which every peer's inventory names
    it by, and which stays asked for (LYRIC-SEALS-1's review, 2026-12-15)."""
    track = _sung(conn)
    honest, batches = lyric_set(AUTHOR, track)
    decoy, decoy_digest = honest["vectors"], _own_digest(honest)
    if copied == "segment bundle":
        with conn.cursor() as cur:
            seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()))
        answer = sync_queries.PULL_HANDLERS["segments"](conn, [track])
        decoy, batches = answer["items"][0]["segments"], answer["batches"]
        [row] = sync_queries.get_inventory(conn, [track])["embeddings"]
        decoy_digest = row[3]
    bent, bent_batches = lyric_set(OTHER_AUTHOR, track, seed=3, stretch=2.0)
    planted = dict(bent, segments=[{k: s[k] for k in ("i", "signature", "batch_root")}
                                   for s in decoy])
    client = sync_client.SyncClient(None, scratch_dsn)
    try:
        assert client._import_items("lyrics", {"items": [planted],
                                               "batches": {**batches, **bent_batches}}) == 0
    finally:
        client._close_conn()
    assert _refusals(conn) == [(track, _own_digest(bent), sync_client.GATE_REV,
                                "a vector off the unit sphere")]
    assert decoy_digest != _own_digest(bent)
