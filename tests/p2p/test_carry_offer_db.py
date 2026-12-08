"""The carry's offer moves past what the carrier holds (CARRY-OFFER-1,
B-311), on two real PostgreSQL databases built from the migrations — a
pusher's and a carrier's, skipped without a cluster. The pusher reads the
carrier's published holdings filters and leaves out what they show before it
cuts the rarest: a carrier holding the rarest is offered the next ones,
rarest first, and the offer writes nothing on the pusher."""

import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop import sync_client  # noqa: E402
from desktop.p2p import sync_queries, sync_walk  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = sync_client.model_uuid("clap")
AUTHOR = Ed25519PrivateKey.generate()
CAP = sync_queries.CARRY_MAX_TRACKS
TRACKS = 2 * CAP + 37


@pytest.fixture(scope="module")
def carrier_dsn(scratch_dsn):
    """The carrier's database (the module's is the pusher's)."""
    from desktop import db_init
    from tests.conftest import PG, _recreate
    name = "sautium_test_carry_offer_carrier"
    assert _recreate(name, create=True)
    c = psycopg2.connect(dbname=name, **PG)
    db_init.apply_migrations(c)
    c.commit()
    c.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{name}"
    _recreate(name, create=False)


def _connect(dsn):
    c = psycopg2.connect(dsn)
    c.autocommit = True
    return c


@pytest.fixture(scope="module")
def library(scratch_dsn, carrier_dsn):
    """The pusher's first-hand, sealed analysis of TRACKS tracks, each its
    own canon artist's with a distinct listener count, rarest first in this
    list; the carrier knows every track by its MusicBrainz slot and holds
    no analysis yet. -> [(track, recording)] rarest first."""
    tracks = [(str(uuid.uuid4()), str(uuid.uuid4())) for _ in range(TRACKS)]
    pusher, carrier = _connect(scratch_dsn), _connect(carrier_dsn)
    for conn in (pusher, carrier):
        with conn.cursor() as cur:
            cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)",
                        (MODEL,))
            album = str(uuid.uuid4())
            cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s)",
                        (album, str(uuid.uuid4())))
            for rank, (track, recording) in enumerate(tracks):
                artist = str(uuid.uuid4())
                cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, f"A{rank}"))
                cur.execute("INSERT INTO artist_bios (artist_id, source, listeners) VALUES (%s, 'lastfm', %s)",
                            (artist, 10 + rank))
                cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"T{rank}"))
                cur.execute("INSERT INTO track_artists (track_id, artist_id, role) "
                            "VALUES (%s, %s, 'primary')", (track, artist))
                cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                            "VALUES (%s, %s, %s, %s)", (album, track, rank + 1, recording))
    with pusher.cursor() as cur:
        for track, recording in tracks:
            seal_track(cur, AUTHOR, track, MODEL, recording=recording, first_hand=True)
    pusher.close()
    carrier.close()
    return tracks


@pytest.fixture
def carrier(carrier_dsn, library, monkeypatch):
    """The carrier's connection, holding nothing at the start; its holdings
    filter built afresh for each read, as a changed version builds it."""
    c = _connect(carrier_dsn)
    monkeypatch.setattr(sync_queries, "_holdings",
                        {"checked_at": 0.0, "version": None, "payload": None,
                         "tracks_n": 0, "instruments_n": 0})
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", -1)
    yield c
    with c.cursor() as cur:
        cur.execute("TRUNCATE signing_batches, analysis_sources, embeddings, track_mbids CASCADE")
    c.close()


def _hold(carrier, tracks) -> None:
    """The carrier holds another author's sealed analysis of `tracks`."""
    with carrier.cursor() as cur:
        for track, recording in tracks:
            cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (track,))
            seal_track(cur, AUTHOR, track, MODEL, recording=recording)


class _Carrier:
    """The carrier as the pusher's peer client reaches it: the offer answered
    by its own wanted_tracks, its holdings by its own get_holdings; a push
    is recorded, not imported."""

    base_url = "https://198.51.100.7:8801"
    peer_pubkey = "c" * 64
    session_deadline = None

    def __init__(self, conn):
        self.conn = conn
        self.offers, self.pushes = [], []

    def sync_holdings(self, have=None):
        return sync_queries.get_holdings(self.conn, have)

    def carry_offer(self, recordings):
        self.offers.append(set(recordings))
        return {"wanted": sync_queries.wanted_tracks(self.conn, recordings, budget=10 * TRACKS)}

    def carry_push(self, category, part):
        self.pushes.append(category)
        return {"imported": len(part.get("items") or [])}


def _walk(scratch_dsn):
    return sync_walk.SyncWalk(scratch_dsn, identity=lambda: None, sharing_enabled=lambda: True)


@contextmanager
def _pusher(scratch_dsn):
    c = _connect(scratch_dsn)
    try:
        yield c
    finally:
        c.close()


def _recordings(tracks) -> set:
    return {recording for _track, recording in tracks}


def _not_shown(carrier, library) -> list:
    """The library, rarest first, less what the carrier's published filter
    names — a false positive (1 %) among them included, as the pusher reads
    it. Every track it holds is named: a Bloom filter has no false negative."""
    shown = sync_client.holdings_filters(sync_queries.get_holdings(carrier))["tracks"]
    return [(t, r) for t, r in library if t not in shown]


def test_a_carrier_holding_the_rarest_is_offered_the_next_rarest(scratch_dsn, library, carrier):
    walk, peer = _walk(scratch_dsn), _Carrier(carrier)
    _hold(carrier, library[:CAP])
    expected = _not_shown(carrier, library)[:CAP]
    assert len(expected) == CAP and not _recordings(library[:CAP]) & _recordings(expected)
    walk._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
    assert peer.offers == [_recordings(expected)]
    assert peer.pushes                                  # and it takes them

    # The next round, the carrier holding those too: the rest, rarest first —
    # its filter asked again, what it holds having moved with the push
    _hold(carrier, expected)
    expected = _not_shown(carrier, library)[:CAP]
    assert expected and set(expected) <= set(library[2 * CAP:] + library[CAP:2 * CAP])
    walk._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
    assert peer.offers[1] == _recordings(expected)


def test_a_carrier_holding_nothing_is_offered_the_rarest_as_before(scratch_dsn, library, carrier):
    with _pusher(scratch_dsn) as pusher:
        unfiltered = sync_queries.get_pushable_tracks(pusher, CAP)
    assert [r["track_uuid"] for r in unfiltered] == [t for t, _r in library[:CAP]]
    for capabilities in ({"carry", "holdings"}, {"carry"}):
        peer = _Carrier(carrier)
        _walk(scratch_dsn)._push_to_carrier(peer, capabilities, lambda msg: None)
        assert peer.offers == [_recordings(library[:CAP])]


def test_with_no_cut_the_carrier_s_filter_is_never_asked(scratch_dsn, library, carrier, monkeypatch):
    """A node with no more to offer than one offer takes: what the carrier
    holds changes nothing offered, so its filter is not fetched."""
    monkeypatch.setattr(sync_queries, "CARRY_MAX_TRACKS", TRACKS)
    _hold(carrier, library[:CAP])
    peer = _Carrier(carrier)
    peer.sync_holdings = lambda have=None: pytest.fail("the filter was asked for")
    _walk(scratch_dsn)._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
    assert peer.offers == [_recordings(library)]


def test_a_carrier_lacking_only_instruments_this_node_holds_is_still_offered_them(
        scratch_dsn, library, carrier):
    """Its tracks filter shows the analysis, its instruments filter not the
    instruments the pusher could give: the track stays in the offer."""
    rarest = library[0][0]
    _hold(carrier, library[:CAP])
    with _pusher(scratch_dsn) as pusher, pusher.cursor() as cur:
        cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                      analysis_version, author_pubkey, signature,
                                                      batch_root, merkle_proof)
                       SELECT a.track_id, '{"piano": 0.9}', a.analysis_source_id, 2,
                              a.author_pubkey, a.signature, a.batch_root, a.merkle_proof
                         FROM audio_features a WHERE a.track_id = %s""", (rarest,))
    try:
        filters = sync_client.holdings_filters(sync_queries.get_holdings(carrier))
        with _pusher(scratch_dsn) as pusher:
            offered = [r["track_uuid"] for r in
                       sync_queries.get_pushable_tracks(pusher, CAP, filters)]
        assert offered == [rarest] + [t for t, _r in _not_shown(carrier, library)[:CAP - 1]]
    finally:
        with _pusher(scratch_dsn) as pusher, pusher.cursor() as cur:
            cur.execute("DELETE FROM track_instruments WHERE track_id = %s", (rarest,))


def test_an_offer_writes_nothing_on_the_pusher_and_remembers_nothing(scratch_dsn, library, carrier):
    """The pusher's database is read-only to the walk here: a write of any
    offer state would raise. Two rounds to the same carrier offer the same."""
    _hold(carrier, library[:CAP])
    expected = _recordings(_not_shown(carrier, library)[:CAP])
    walk = _walk(scratch_dsn + "?options=-c%20default_transaction_read_only%3Don")
    for _round in range(2):
        peer = _Carrier(carrier)
        walk._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
        assert peer.offers == [expected] and peer.pushes
    # what the walk keeps of the carrier is its published filter, as a pull keeps it
    assert list(walk._holdings_cache) == [(_Carrier.peer_pubkey, _Carrier.base_url)]
    assert set(walk._holdings_cache[(_Carrier.peer_pubkey, _Carrier.base_url)]) == {
        "version", "fetched_at", "tracks", "instruments"}


@pytest.mark.parametrize("answer", [None, {"detail": "HTTP 429", "retry_after": 30},
                                    {"version": "1.0.0.0.0", "tracks": {"m": 0}}])
def test_a_carrier_that_gives_no_readable_word_on_its_holdings_is_offered_nothing(
        scratch_dsn, library, carrier, answer):
    peer = _Carrier(carrier)
    peer.sync_holdings = lambda have=None: answer
    said = []
    assert _walk(scratch_dsn)._push_to_carrier(peer, {"carry", "holdings"}, said.append) == 0
    assert peer.offers == [] and any("no readable word on its holdings" in m for m in said)


def test_a_fresh_cached_filter_is_not_asked_again(scratch_dsn, library, carrier):
    """...while no push moved what the carrier holds."""
    walk, peer = _walk(scratch_dsn), _Carrier(carrier)
    peer.carry_push = lambda category, part: {"imported": 0}
    asked = []
    holdings = peer.sync_holdings
    peer.sync_holdings = lambda have=None: asked.append(have) or holdings(have)
    walk._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
    walk._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
    assert asked == [None]
    # once stale, asked with the version it holds: an unchanged one is a stub
    walk._holdings_cache[(peer.peer_pubkey, peer.base_url)]["fetched_at"] -= \
        sync_client.HOLDINGS_MAX_AGE_S + 1
    walk._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
    assert len(asked) == 2 and asked[1] is not None
    assert peer.offers[0] == peer.offers[1] == peer.offers[2]
