"""The carry's offer moves past what the carrier's answer would never name
(CARRY-OFFER-1, B-311), on two real PostgreSQL databases built from the
migrations — a pusher's and a carrier's, skipped without a cluster. The
carrier publishes its carry filters (what it knows by id, what it holds per
category); the pusher leaves out what they say would not be named before it
cuts the rarest. The filters are drawn from the answer's own fragments, and
a test holds the two together."""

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
    """The carrier's connection, holding nothing at the start; its carry
    filters read afresh for each request."""
    c = _connect(carrier_dsn)
    monkeypatch.setattr(sync_queries, "_carry_filters",
                        {part: {"checked_at": 0.0, "version": None, "payload": None}
                         for part in ("known", "held")})
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", -1)
    yield c
    with c.cursor() as cur:
        cur.execute("TRUNCATE signing_batches, analysis_sources, embeddings, track_mbids CASCADE")
    c.close()


def _hold(carrier, tracks) -> None:
    """The carrier holds another author's sealed analysis of `tracks`, and
    their bindings: everything the pusher can give of them."""
    with carrier.cursor() as cur:
        for track, recording in tracks:
            seal_track(cur, AUTHOR, track, MODEL, recording=recording)


BUDGET = 10 * TRACKS


class _Carrier:
    """The carrier as the pusher's peer client reaches it: its filters and
    its answer made by its own get_carry_filters and wanted_tracks; a push
    is recorded, not imported."""

    base_url = "https://198.51.100.7:8801"
    peer_pubkey = "c" * 64
    session_deadline = None

    def __init__(self, conn):
        self.conn = conn
        self.offers, self.pushes, self.asked = [], [], []

    def carry_filters(self, known=None, held=None):
        self.asked.append((known, held))
        return sync_queries.get_carry_filters(self.conn, BUDGET, known, held)

    def carry_offer(self, recordings):
        self.offers.append(set(recordings))
        return {"wanted": sync_queries.wanted_tracks(self.conn, recordings, BUDGET)}

    def carry_push(self, category, part):
        self.pushes.append(category)
        return {"imported": len(part.get("items") or [])}


CAPS = {"carry", "holdings", "carry-filters"}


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


def _filters(carrier) -> dict:
    read = sync_queries.read_carry_filters(sync_queries.get_carry_filters(carrier, BUDGET), None)
    return {"known": read["known"]["filter"], "held": read["held"]["filters"]}


def _expected(carrier, library, instruments=()) -> list:
    """The library, rarest first, less what the carrier's published filters
    say its answer would not name — their false positives (1 %) included, as
    the pusher reads them. The pusher gives segments, features and a binding
    of every track, and instruments of those named."""
    f = _filters(carrier)
    return [(t, r) for t, r in library
            if sync_queries._carrier_wants(f, {"track_uuid": t, "gives_features": True,
                                               "gives_binding": True,
                                               "gives_instruments": t in instruments})][:CAP]


def test_a_carrier_holding_the_rarest_is_offered_the_next_rarest(scratch_dsn, library, carrier):
    walk, peer = _walk(scratch_dsn), _Carrier(carrier)
    _hold(carrier, library[:CAP])
    expected = _expected(carrier, library)
    assert len(expected) == CAP and not _recordings(library[:CAP]) & _recordings(expected)
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    assert peer.offers == [_recordings(expected)]
    assert peer.pushes                                  # and it takes them

    # The next round, the carrier holding those too: the rest, rarest first —
    # its held part asked again, what it holds having moved with the push
    _hold(carrier, expected)
    expected = _expected(carrier, library)
    assert expected and not _recordings(library[:CAP]) & _recordings(expected)
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    assert peer.offers[1] == _recordings(expected)


def test_a_carrier_knowing_few_of_the_tracks_is_offered_those_it_knows(scratch_dsn, library,
                                                                       carrier_dsn, monkeypatch):
    """B-311's open part: the carrier has a slot for one track in seven. The
    rarest it knows are offered, past the unknown ones that held the window."""
    monkeypatch.setattr(sync_queries, "_carry_filters",
                        {part: {"checked_at": 0.0, "version": None, "payload": None}
                         for part in ("known", "held")})
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", -1)
    sparse = psycopg2.connect(carrier_dsn)          # one transaction, rolled back
    try:
        known = library[::7]
        with sparse.cursor() as cur:
            cur.execute("DELETE FROM album_tracks WHERE NOT (track_id = ANY(%s::uuid[]))",
                        ([t for t, _r in known],))
        expected = _expected(sparse, library)
        assert set(known) <= set(expected) and len(expected) < len(known) + 20
        peer = _Carrier(sparse)
        _walk(scratch_dsn)._push_to_carrier(peer, CAPS, lambda msg: None)
        assert peer.offers == [_recordings(expected)]
        answered = set(sum(sync_queries.wanted_tracks(sparse, sorted(peer.offers[0]), BUDGET).values(), []))
        assert answered == {t for t, _r in known}      # every one it knows is named
    finally:
        sparse.rollback()
        sparse.close()


def test_a_carrier_holding_a_track_in_part_is_offered_the_rest(scratch_dsn, library, carrier):
    """Its segments without features, its analysis without the binding, or
    all but instruments this node holds: each is offered; one held whole
    (instruments neither side has) is not."""
    features_gone, binding_gone, whole, wants_instruments = (t for t, _r in library[:4])
    _hold(carrier, library[:CAP])
    with carrier.cursor() as cur:
        cur.execute("DELETE FROM audio_features WHERE track_id = %s", (features_gone,))
        cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (binding_gone,))
    with _pusher(scratch_dsn) as pusher, pusher.cursor() as cur:
        cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                      analysis_version, author_pubkey, signature,
                                                      batch_root, merkle_proof)
                       SELECT a.track_id, '{"piano": 0.9}', a.analysis_source_id, 2,
                              a.author_pubkey, a.signature, a.batch_root, a.merkle_proof
                         FROM audio_features a WHERE a.track_id = %s""", (wants_instruments,))
    try:
        expected = _expected(carrier, library, instruments={wants_instruments})
        assert [t for t, _r in expected[:3]] == [features_gone, binding_gone, wants_instruments]
        assert whole not in {t for t, _r in expected}
        peer = _Carrier(carrier)
        _walk(scratch_dsn)._push_to_carrier(peer, CAPS, lambda msg: None)
        assert peer.offers == [_recordings(expected)]
        wanted = sync_queries.wanted_tracks(carrier, [r for _t, r in library[:4]], BUDGET)
        assert wanted["audio_features"] == [features_gone]
        assert wanted["track_mbids"] == [binding_gone]
        assert set(wanted["instruments"]) == {features_gone, binding_gone, whole, wants_instruments}
    finally:
        with _pusher(scratch_dsn) as pusher, pusher.cursor() as cur:
            cur.execute("DELETE FROM track_instruments WHERE track_id = %s", (wants_instruments,))


def test_a_carrier_holding_nothing_is_offered_the_rarest_as_before(scratch_dsn, library, carrier):
    with _pusher(scratch_dsn) as pusher:
        unfiltered = sync_queries.get_pushable_tracks(pusher, CAP)
    assert [r["track_uuid"] for r in unfiltered] == [t for t, _r in library[:CAP]]
    for capabilities in (CAPS, {"carry", "holdings"}):
        peer = _Carrier(carrier)
        _walk(scratch_dsn)._push_to_carrier(peer, capabilities, lambda msg: None)
        assert peer.offers == [_recordings(library[:CAP])]
        assert peer.asked == ([(None, None)] if "carry-filters" in capabilities else [])


def test_a_carrier_without_carry_filters_is_offered_the_rarest_whatever_it_holds(
        scratch_dsn, library, carrier):
    """An older carrier: today's base behaviour, unchanged."""
    _hold(carrier, library[:CAP])
    peer = _Carrier(carrier)
    _walk(scratch_dsn)._push_to_carrier(peer, {"carry", "holdings"}, lambda msg: None)
    assert peer.offers == [_recordings(library[:CAP])] and peer.asked == []


def test_with_no_cut_the_carrier_s_filters_are_never_asked(scratch_dsn, library, carrier, monkeypatch):
    """A node with no more to offer than one offer takes: what the carrier
    knows and holds changes nothing offered, so its filters are not fetched."""
    monkeypatch.setattr(sync_queries, "CARRY_MAX_TRACKS", TRACKS)
    _hold(carrier, library[:CAP])
    peer = _Carrier(carrier)
    _walk(scratch_dsn)._push_to_carrier(peer, CAPS, lambda msg: None)
    assert peer.offers == [_recordings(library)] and peer.asked == []


def test_an_offer_writes_nothing_on_the_pusher_and_remembers_nothing(scratch_dsn, library, carrier):
    """The pusher's database is read-only to the walk here: a write of any
    offer state would raise. Two rounds to the same carrier offer the same."""
    _hold(carrier, library[:CAP])
    expected = _recordings(_expected(carrier, library))
    walk = _walk(scratch_dsn + "?options=-c%20default_transaction_read_only%3Don")
    for _round in range(2):
        peer = _Carrier(carrier)
        walk._push_to_carrier(peer, CAPS, lambda msg: None)
        assert peer.offers == [expected] and peer.pushes
    # what the walk keeps of the carrier is its published filters
    assert list(walk._carry_filters) == [(_Carrier.peer_pubkey, _Carrier.base_url)]
    assert set(walk._carry_filters[(_Carrier.peer_pubkey, _Carrier.base_url)]) == {"known", "held"}


@pytest.mark.parametrize("answer", [
    None,
    {"detail": "HTTP 429", "retry_after": 30},
    {"known": {"version": "1", "tracks": {"m": 0}}, "held": {"version": "1", "unchanged": True}},
    {"known": {"version": "1", "unchanged": True}, "held": {"version": "2", "unchanged": True}},
])
def test_a_carrier_that_gives_no_readable_word_on_its_filters_is_offered_nothing(
        scratch_dsn, library, carrier, answer):
    peer = _Carrier(carrier)
    peer.carry_filters = lambda known=None, held=None: answer
    said = []
    assert _walk(scratch_dsn)._push_to_carrier(peer, CAPS, said.append) == 0
    assert peer.offers == [] and any("no readable word on its carry filters" in m for m in said)


def test_the_filters_are_kept_while_fresh_and_a_push_asks_for_the_held_part_again(
        scratch_dsn, library, carrier):
    walk, peer = _walk(scratch_dsn), _Carrier(carrier)
    pushing = [False]
    peer.carry_push = lambda category, part: {"imported": len(part["items"]) if pushing[0] else 0}
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    assert peer.asked == [(None, None)]                 # fresh: not asked again
    versions = {part: walk._carry_filters[(peer.peer_pubkey, peer.base_url)][part]["version"]
                for part in ("known", "held")}
    pushing[0] = True
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    # asked with the versions kept: what did not move answers as a stub
    assert peer.asked[1:] == [(versions["known"], versions["held"])]
    assert peer.offers[0] == peer.offers[1] == peer.offers[2] == peer.offers[3]


def test_the_carriers_kept_are_the_last_few(scratch_dsn, library, carrier, monkeypatch):
    monkeypatch.setattr(sync_walk, "CARRY_FILTERS_KEPT", 2)
    walk = _walk(scratch_dsn)
    for n in range(3):
        peer = _Carrier(carrier)
        peer.base_url = f"https://198.51.100.{n + 10}:8801"
        walk._push_to_carrier(peer, CAPS, lambda msg: None)
    assert [url for _key, url in walk._carry_filters] == [
        "https://198.51.100.11:8801", "https://198.51.100.12:8801"]


@pytest.mark.parametrize("state", ["room open", "room spent", "phantom layer off", "not carrying"])
def test_the_filters_say_what_the_answer_names(carrier_dsn, library, monkeypatch, state):
    """The known part holds a track iff an offer of its recording is answered
    with it, and a held part holds an answered track iff the answer does not
    ask for that category — whatever the carrier's room and switches."""
    monkeypatch.setattr(sync_queries, "_carry_filters",
                        {part: {"checked_at": 0.0, "version": None, "payload": None}
                         for part in ("known", "held")})
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", -1)
    conn = psycopg2.connect(carrier_dsn)                # one transaction, rolled back
    try:
        tracks = {}
        with conn.cursor() as cur:
            album = str(uuid.uuid4())
            cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'X', %s)",
                        (album, str(uuid.uuid4())))
            for i, kind in enumerate(("owned", "owned by its binding", "phantom", "carried",
                                      "own analysis", "unrecorded")):
                track, recording = str(uuid.uuid4()), str(uuid.uuid4())
                tracks[kind] = (track, recording)
                cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, kind))
                if kind not in ("owned by its binding", "unrecorded"):
                    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                                "VALUES (%s, %s, %s, %s)", (album, track, i + 1, recording))
                if kind == "unrecorded":
                    cur.execute("INSERT INTO album_tracks (album_id, track_id, position) "
                                "VALUES (%s, %s, %s)", (album, track, i + 1))
                if kind.startswith("owned"):
                    variant_album = str(uuid.uuid4())
                    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Copy')", (variant_album,))
                    cur.execute("INSERT INTO album_variants (album_id, directory_path) "
                                "VALUES (%s, '/m') RETURNING id", (variant_album,))
                    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) "
                                "VALUES (%s, %s, %s)", (track, cur.fetchone()[0], f"/m/{track}.flac"))
                if kind == "owned by its binding":
                    cur.execute("INSERT INTO track_mbids (track_id, recording_mbid, confidence, "
                                "matcher_version) VALUES (%s, %s, 'name_exact', 3)", (track, recording))
                if kind in ("carried", "own analysis"):
                    seal_track(cur, AUTHOR, track, MODEL, recording=recording,
                               first_hand=kind == "own analysis")
            if state == "phantom layer off":
                cur.execute("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', "
                            "'false') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
        budget = {"room open": BUDGET, "room spent": sync_queries.count_carried_tracks(conn),
                  "phantom layer off": BUDGET, "not carrying": 0}[state]
        assert state != "room spent" or budget == 1
        read = sync_queries.read_carry_filters(sync_queries.get_carry_filters(conn, budget), None)
        known, held = read["known"]["filter"], read["held"]["filters"]
        expected_known = {"room open": {"owned", "owned by its binding", "phantom", "carried",
                                        "own analysis"},
                          "room spent": {"owned", "owned by its binding", "carried", "own analysis"},
                          "phantom layer off": {"owned", "owned by its binding"},
                          "not carrying": set()}[state]
        for kind, (track, recording) in tracks.items():
            answer = sync_queries.wanted_tracks(conn, [recording], budget)
            named = set(sum(answer.values(), []))
            assert (track in known) == (track in named) == (kind in expected_known), kind
            if track in named:
                for category in sync_queries.CARRY_CATEGORIES:
                    assert (track in held[category]) == (track not in answer[category]), (kind, category)
        # every phantom of the library is reached as the scenario's phantom is
        assert all((t in known) == ("phantom" in expected_known) for t, _r in library[:50])
    finally:
        conn.rollback()
        conn.close()
