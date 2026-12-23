"""The carry's offer moves past what the carrier's answer would never name
(CARRY-OFFER-1, B-311), on two real PostgreSQL databases built from the
migrations — a pusher's and a carrier's, skipped without a cluster. The
carrier publishes its carry filters (the (track, recording) pairs it would
answer for, what it holds per category); the pusher leaves out what they say
would not be named before it cuts the rarest recordings. The filters are
drawn from the answer's own fragments, and a test holds the two together."""

import gzip
import json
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

from desktop.p2p import record_sig as rs, sync_queries, sync_walk, wire  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
AUTHOR = Ed25519PrivateKey.generate()
CAP = sync_queries.CARRY_MAX_TRACKS
TRACKS = 2 * CAP + 37
BUDGET = 10 * TRACKS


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
            cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                        (MODEL, rs.SEGMENT_MODEL_NAME))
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
    with carrier.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('sync.carry_limit', %s)",
                    (json.dumps(BUDGET),))
    pusher.close()
    carrier.close()
    return tracks


def _no_pass_left() -> None:
    """The carry filters' upkeep a test started (a first request, a landed
    push's carry_filters_moved) reads the carrier's tables on a thread of its
    own: its passes end before the test does. A TRUNCATE beside one
    deadlocked — it locks its tables one by one — and left the test's rows to
    the next test (UniqueViolation in its seeding, 2026-12-13)."""
    thread = sync_queries._carry_filters["thread"]
    if thread is not None:
        thread.join(60)
        assert not thread.is_alive(), "the carry filters' upkeep did not end"


@pytest.fixture
def fresh_filters(monkeypatch):
    """The carrier's carry filters rebuilt on each pass, whatever moved."""
    monkeypatch.setattr(sync_queries, "_carry_filters", sync_queries._carry_filters_state())
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", -1)
    monkeypatch.setattr(sync_queries, "_KNOWN_REBUILD_MIN_S", -1)
    yield
    _no_pass_left()


@pytest.fixture
def carrier(carrier_dsn, library, fresh_filters):
    """The carrier's connection, holding nothing at the start; its carry
    filters read afresh for each request."""
    c = _connect(carrier_dsn)
    yield c
    _no_pass_left()
    with c.cursor() as cur:
        cur.execute("TRUNCATE signing_batches, analysis_sources, embeddings, track_mbids CASCADE")
    c.close()


def _hold(carrier, tracks) -> None:
    """The carrier holds another author's sealed analysis of `tracks`, and
    their bindings: everything the pusher can give of them."""
    with carrier.cursor() as cur:
        for track, recording in tracks:
            seal_track(cur, AUTHOR, track, MODEL, recording=recording)


def _published(conn, known=None, held=None) -> dict:
    """The carrier's carry filters as a request is answered, after a pass
    of their upkeep on `conn`."""
    sync_queries.build_carry_filters(conn)
    return json.loads(wire.render(sync_queries.carry_filters_payload(known, held), False)[0])


class _Carrier:
    """The carrier as the pusher's peer client reaches it: its filters and
    its answer made by its own build_carry_filters and wanted_tracks; a push
    is recorded, not imported."""

    base_url = "https://198.51.100.7:8801"
    peer_pubkey = "c" * 64
    session_deadline = None

    def __init__(self, conn):
        self.conn = conn
        self.offers, self.pushes, self.asked, self.sent = [], [], [], []

    def carry_filters(self, known=None, held=None):
        self.asked.append((known, held))
        return _published(self.conn, known, held)

    def carry_offer(self, recordings):
        self.sent.append(list(recordings))
        self.offers.append(set(recordings))
        return {"wanted": sync_queries.wanted_tracks(self.conn, recordings,
                                                     sync_queries.carry_budget(self.conn))}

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
    read = sync_queries.read_carry_filters(_published(carrier), None)
    return {"known": read["known"]["filter"], "held": read["held"]["filters"]}


def _expected(carrier, library, instruments=(), bindings=None) -> list:
    """The library, rarest first, less what the carrier's published filters
    say its answer would not name — their false positives (1 %) included, as
    the pusher reads them. The pusher gives segments, features and a binding
    of every track (to its slot's recording, or to `bindings`' where named),
    and instruments of those named; cut as the offer is, by its recordings."""
    f, bindings = _filters(carrier), bindings or {}
    taken, named = [], 0
    for t, r in library:
        offered = sync_queries._carrier_takes(f, {
            "track_uuid": t, "recordings": [r] + ([bindings[t]] if t in bindings else []),
            "binding_recordings": [bindings.get(t, r)], "gives_features": True,
            "gives_instruments": t in instruments})
        if offered and named + len(offered) <= CAP:
            taken.append((t, r))
            named += len(offered)
    return taken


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
                                                                       carrier_dsn, fresh_filters):
    """B-311's open part: the carrier has a slot for one track in seven. The
    rarest it knows are offered, past the unknown ones that held the window."""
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


@pytest.mark.parametrize("named, takes", [
    (set(), 2), ({"carry"}, 2), ({"features-3"}, 3), ({"features-3", "features-12"}, 12),
    ({"features-", "features-x", "features-3.5", "features-99999", "my-features-9"}, 2)])
def test_the_features_a_carrier_takes_are_the_method_its_health_names(named, takes):
    assert sync_queries.features_taken(named) == takes


def test_this_node_names_the_method_its_gate_takes_on_both_surfaces():
    from desktop import sync_client
    from routers import sync
    newest = sync_client._NEWEST_ANALYSIS["features"]
    for listed in (sync_queries.CAPABILITIES, sync.SYNC_CAPABILITIES):
        assert sync_queries.features_taken(listed) == newest
        assert f"features-{newest}" in listed


def test_a_carrier_a_release_behind_is_offered_past_the_features_it_refuses(scratch_dsn, library, carrier):
    """KEY-TEMPO-2: the carrier's release takes the features method before the
    one the pusher's records are of (its /health says so). It holds
    everything else of the rarest and will never hold their features: they
    fill no offer of its, and no part of a push brings it features. The
    carrier that takes them is offered the same tracks and sent them."""
    _hold(carrier, library[:CAP])
    with carrier.cursor() as cur:
        cur.execute("DELETE FROM audio_features")
    behind, abreast = _Carrier(carrier), _Carrier(carrier)
    _walk(scratch_dsn)._push_to_carrier(behind, CAPS | {"features-1"}, lambda msg: None)
    # (the filters' own false positives aside: _expected's 1 %)
    assert len(behind.offers[0]) == CAP and not behind.offers[0] & _recordings(library[:CAP])
    assert set(behind.pushes) == {"segments", "track-mbids"}
    _walk(scratch_dsn)._push_to_carrier(abreast, CAPS | {"features-2"}, lambda msg: None)
    assert abreast.offers == [_recordings(library[:CAP])]
    assert set(abreast.pushes) == {"audio-features"}


def test_a_carrier_offered_with_no_filters_is_sent_no_features_it_refuses(scratch_dsn, library, carrier):
    """Offered the rarest as they stand, it asks for their features: what it
    would refuse is not sent it."""
    peer = _Carrier(carrier)
    _walk(scratch_dsn)._push_to_carrier(peer, {"carry", "holdings", "features-1"}, lambda msg: None)
    assert peer.offers == [_recordings(library[:CAP])]
    assert set(peer.pushes) == {"segments", "track-mbids"}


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
    {"known": {"version": "1", "pairs": {"m": 0}}, "held": {"version": "1", "unchanged": True}},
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


def test_the_carriers_kept_are_the_last_few_that_fit(scratch_dsn, library, carrier, monkeypatch):
    monkeypatch.setattr(sync_walk, "CARRY_FILTERS_KEPT_BYTES",
                        2 * sync_walk._kept_bytes(sync_queries.read_carry_filters(_published(carrier), None)))
    walk = _walk(scratch_dsn)
    for n in range(3):
        peer = _Carrier(carrier)
        peer.base_url = f"https://198.51.100.{n + 10}:8801"
        walk._push_to_carrier(peer, CAPS, lambda msg: None)
    assert [url for _key, url in walk._carry_filters] == [
        "https://198.51.100.11:8801", "https://198.51.100.12:8801"]


@pytest.mark.parametrize("state", ["room open", "room spent", "phantom layer off", "not carrying"])
def test_the_filters_say_what_the_answer_names(carrier_dsn, library, fresh_filters, state):
    """The known part holds a (track, recording) pair iff an offer of that
    recording is answered with the track, and a held part holds an answered
    track iff the answer does not ask for that category — for a binding, the
    track or the pair (_held_sql) — whatever the carrier's room and switches.
    A track known by a recording but held whole is in neither the answer nor
    the known part — nor is one holding every record whose recording another
    track binds here: a binding is kept by its recording, and the track lacks
    none through it (B-487); one lacking a record is named for that alone,
    and one with another place whose recording is bound nowhere is asked a
    binding through that place alone — which the pusher reads off the held
    part (_carrier_takes). The pairs are read
    as the build reads them (_known_sql), exactly; the published filter
    holds each (a Bloom filter has no false negatives) and no more of them."""
    conn = psycopg2.connect(carrier_dsn)                # one transaction, rolled back
    try:
        tracks = {}
        with conn.cursor() as cur:
            album = str(uuid.uuid4())
            cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'X', %s)",
                        (album, str(uuid.uuid4())))
            for i, kind in enumerate(("owned", "owned by its binding", "phantom", "carried",
                                      "own analysis", "held whole", "unrecorded",
                                      "carried, bound elsewhere", "held whole, bound elsewhere",
                                      "carried, mixed")):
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
                if kind.startswith(("carried", "own analysis", "held whole")):
                    seal_track(cur, AUTHOR, track, MODEL, recording=recording,
                               first_hand=kind == "own analysis")
                if kind.startswith("held whole"):
                    cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                                  analysis_version, author_pubkey, signature,
                                                                  batch_root, merkle_proof)
                                   SELECT a.track_id, '{"piano": 0.9}', a.analysis_source_id, 2,
                                          a.author_pubkey, a.signature, a.batch_root, a.merkle_proof
                                     FROM audio_features a WHERE a.track_id = %s""", (track,))
                if kind.endswith(("bound elsewhere", "mixed")):
                    # the slot's recording bound to another track here
                    cur.execute("INSERT INTO tracks (id, title) VALUES (gen_random_uuid(), %s) "
                                "RETURNING id::text", (kind + "'s other",))
                    cur.execute("UPDATE track_mbids SET track_id = %s WHERE recording_mbid = %s",
                                (cur.fetchone()[0], recording))
                if kind.endswith("mixed"):
                    # and another place, its recording bound nowhere
                    unbound = str(uuid.uuid4())
                    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                                "VALUES (%s, %s, %s, %s)", (album, track, 100 + i, unbound))
            if state == "phantom layer off":
                cur.execute("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', "
                            "'false') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
            budget = {"room open": BUDGET, "room spent": sync_queries.count_carried_tracks(conn),
                      "phantom layer off": BUDGET, "not carrying": 0}[state]
            assert state != "room spent" or budget == 5
            cur.execute("UPDATE user_settings SET value = %s WHERE key = 'sync.carry_limit'",
                        (json.dumps(budget),))
        read = sync_queries.read_carry_filters(_published(conn), None)
        known, held = read["known"]["filter"], read["held"]["filters"]
        phantoms = budget > 0 and sync_queries.phantom_layer_on(conn)
        pairs = {next(iter(r.values())) for r in sync_queries.db_query(conn, *sync_queries._known_sql(
            phantoms, phantoms and budget > sync_queries.count_carried_tracks(conn)))} \
            if budget > 0 else set()
        assert known.n == len(pairs) and all(pair in known for pair in pairs)
        expected_known = {"room open": {"owned", "owned by its binding", "phantom", "carried",
                                        "own analysis", "carried, bound elsewhere", "carried, mixed"},
                          "room spent": {"owned", "owned by its binding", "carried", "own analysis",
                                         "carried, bound elsewhere", "carried, mixed"},
                          "phantom layer off": {"owned", "owned by its binding"},
                          "not carrying": set()}[state]
        for kind, (track, recording) in tracks.items():
            answer = sync_queries.wanted_tracks(conn, [recording], budget)
            named = set(sum(answer.values(), []))
            pair = sync_queries.carry_pair(track, recording)
            assert (pair in pairs) == (track in named) == (kind in expected_known), kind
            # known by its own recording only
            assert sync_queries.carry_pair(track, library[0][1]) not in pairs, kind
            if track in named:
                for category in sync_queries.CARRY_CATEGORIES:
                    holds = track in held[category] or (category == "track_mbids"
                                                        and pair in held[category])
                    assert holds == (track not in answer[category]), (kind, category)
        if state == "not carrying":
            assert all(f.n == 0 for f in held.values())
        else:
            assert all(tracks[k][0] in held["track_mbids"]
                       for k in ("carried, bound elsewhere", "held whole, bound elsewhere"))
            # the mixed track: a binding is asked through its unbound place
            # alone, and a pusher bound to the other recording offers nothing
            # it would not take — it gives no instruments
            mixed, bound_elsewhere = tracks["carried, mixed"]
            through_unbound = sync_queries.wanted_tracks(conn, [unbound], budget)
            taken = state != "phantom layer off"
            assert through_unbound["track_mbids"] == ([mixed] if taken else [])
            assert (sync_queries.carry_pair(mixed, unbound) in pairs) == taken
            assert mixed not in held["track_mbids"]
            assert sync_queries.carry_pair(mixed, unbound) not in held["track_mbids"]
            assert sync_queries.carry_pair(mixed, bound_elsewhere) in held["track_mbids"]
            filters = {"known": known, "held": held}
            row = {"track_uuid": mixed, "recordings": [bound_elsewhere, unbound],
                   "gives_features": True, "gives_instruments": False}
            assert sync_queries._carrier_takes(filters, {**row, "binding_recordings": [bound_elsewhere]}) == []
            assert sync_queries._carrier_takes(filters, {**row, "binding_recordings": [unbound]}) == \
                ([bound_elsewhere, unbound] if taken else [])
        # every phantom of the library is reached as the scenario's phantom is
        assert all((sync_queries.carry_pair(t, r) in pairs) == ("phantom" in expected_known)
                   for t, r in library[:50])
    finally:
        conn.rollback()
        conn.close()


def test_the_pair_key_is_the_same_on_both_sides(carrier):
    track, recording = str(uuid.uuid4()), str(uuid.uuid4())
    with carrier.cursor() as cur:
        cur.execute(f"SELECT {sync_queries._PAIR.format(t='%s::uuid', r='%s::uuid')}",
                    (track, recording))
        assert cur.fetchone()[0] == sync_queries.carry_pair(track, recording)


def test_a_carrier_knowing_the_rarest_by_another_recording_is_offered_past_them(
        scratch_dsn, library, carrier_dsn, fresh_filters):
    """Review H1 (a): the carrier knows the rarest tracks by their ids, but
    under a recording this node does not name them by (a live take, another
    edition): no offer reaches them there, and the window moves past them."""
    conn = psycopg2.connect(carrier_dsn)                # one transaction, rolled back
    try:
        other = library[:CAP + 100]
        with conn.cursor() as cur:
            cur.execute("UPDATE album_tracks SET recording_mbid = gen_random_uuid() "
                        "WHERE track_id = ANY(%s::uuid[])", ([t for t, _r in other],))
        expected = _expected(conn, library)
        # what reaches them is the filter's false positives (1 %) alone
        assert len({t for t, _r in other} & {t for t, _r in expected}) < 20
        assert {t for t, _r in library[CAP + 100:]} <= {t for t, _r in expected}
        peer = _Carrier(conn)
        _walk(scratch_dsn)._push_to_carrier(peer, CAPS, lambda msg: None)
        assert peer.offers == [_recordings(expected)]
        answered = set(sum(sync_queries.wanted_tracks(conn, peer.sent[0], BUDGET).values(), []))
        assert answered == {t for t, _r in library[CAP + 100:]}
    finally:
        conn.rollback()
        conn.close()


def test_a_binding_the_carrier_would_refuse_keeps_no_place_in_the_offer(scratch_dsn, library, carrier):
    """Review H1 (b): this node binds the rarest tracks to another recording
    than their slot's, the carrier holds all of them but a binding and knows
    them by their slot's only — it would refuse that binding (wanted_for_push),
    so they are not offered, and the next rarest are."""
    rarest = library[:CAP]
    bound = {t: str(uuid.uuid4()) for t, _r in rarest}
    _hold(carrier, rarest)
    with carrier.cursor() as cur:
        cur.execute("DELETE FROM track_mbids WHERE track_id = ANY(%s::uuid[])", (list(bound),))
    with _pusher(scratch_dsn) as pusher, pusher.cursor() as cur:
        for t, other in bound.items():
            cur.execute("UPDATE track_mbids SET recording_mbid = %s WHERE track_id = %s", (other, t))
    try:
        expected = _expected(carrier, library, bindings=bound)
        assert len(set(bound) & {t for t, _r in expected}) < 20       # false positives alone
        peer = _Carrier(carrier)
        _walk(scratch_dsn)._push_to_carrier(peer, CAPS, lambda msg: None)
        # one let through by a false positive offers the binding's recording too
        assert peer.offers == [_recordings(expected) | {bound[t] for t, _r in expected if t in bound}]
        assert sync_queries.wanted_for_push(
            carrier, "track_mbids",
            [{"track_uuid": t, "recording_mbid": other} for t, other in bound.items()], BUDGET) == []
    finally:
        with _pusher(scratch_dsn) as pusher, pusher.cursor() as cur:
            for t, r in rarest:
                cur.execute("UPDATE track_mbids SET recording_mbid = %s WHERE track_id = %s", (r, t))


def test_an_offer_is_cut_by_its_recordings_in_the_rarest_order(scratch_dsn, library, carrier, monkeypatch):
    """Review M1: the carrier reads no more than CARRY_MAX_TRACKS recordings
    of an offer. The rarest ten tracks name two each here: the offer holds
    CAP recordings, the rarest tracks' first, and so ten tracks fewer — to
    a carrier with filters and to one without alike."""
    second = {t: str(uuid.uuid4()) for t, _r in library[:10]}
    pusher = _connect(scratch_dsn)
    for dsn_conn in (pusher, carrier):
        with dsn_conn.cursor() as cur:
            album = str(uuid.uuid4())
            cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Live', %s)",
                        (album, str(uuid.uuid4())))
            for i, (t, r) in enumerate(second.items()):
                cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                            "VALUES (%s, %s, %s, %s)", (album, t, i + 1, r))
    try:
        for capabilities in (CAPS, {"carry", "holdings"}):
            peer = _Carrier(carrier)
            _walk(scratch_dsn)._push_to_carrier(peer, capabilities, lambda msg: None)
            sent = peer.sent[0]
            assert len(sent) == CAP == len(set(sent))
            assert set(sent) == _recordings(library[:CAP - 10]) | set(second.values())
            # rarest first: the twenty of the rarest ten lead
            assert set(sent[:20]) == _recordings(library[:10]) | set(second.values())
        monkeypatch.setattr(sync_queries, "CARRY_MAX_TRACKS", TRACKS)
        assert sync_queries.offer_is_cut(pusher)            # TRACKS + 10 recordings
    finally:
        for dsn_conn in (pusher, carrier):
            with dsn_conn.cursor() as cur:
                cur.execute("DELETE FROM albums WHERE title = 'Live'")
        pusher.close()


def test_a_version_is_its_content_and_the_known_part_waits_its_hour(carrier, monkeypatch):
    """Review H2: a rebuild that leaves a part as it was keeps its version
    (a pusher's stub stands); the known part is rebuilt for what it is drawn
    from at most every _KNOWN_REBUILD_MIN_S — at once when a switch moves."""
    first = _published(carrier)
    versions = (first["known"]["version"], first["held"]["version"])
    with carrier.cursor() as cur:                       # moves both parts' counts, not their sets
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position) "
                    "SELECT album_id, track_id, 9999 FROM album_tracks LIMIT 1")
    try:
        again = _published(carrier, *versions)
        assert again == {"known": {"version": versions[0], "unchanged": True},
                         "held": {"version": versions[1], "unchanged": True}}
        monkeypatch.setattr(sync_queries, "_KNOWN_REBUILD_MIN_S", 3600)
        # A pair the filter answers for already — 1 % of them, its rate (B-377)
        # — would say nothing of the hour: drawn until it is absent, so its
        # absence after the insert is the build that did not run.
        known = sync_queries.read_carry_filters(first, None)["known"]["filter"]
        track, recording = str(uuid.uuid4()), str(uuid.uuid4())
        while sync_queries.carry_pair(track, recording) in known:
            track, recording = str(uuid.uuid4()), str(uuid.uuid4())
        with carrier.cursor() as cur:
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'new')", (track,))
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                        "SELECT album_id, %s, 9998, %s FROM album_tracks LIMIT 1", (track, recording))
        built_at = sync_queries._carry_filters["known"]["built_at"]
        read = sync_queries.read_carry_filters(_published(carrier), None)
        assert sync_queries._carry_filters["known"]["built_at"] == built_at      # its hour holds
        assert sync_queries.carry_pair(track, recording) not in read["known"]["filter"]
        with carrier.cursor() as cur:                   # the owner turns the phantom layer off
            cur.execute("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', "
                        "'false')")
        read = sync_queries.read_carry_filters(_published(carrier), None)
        assert read["known"]["filter"].n == 0           # owns nothing: rebuilt at once
    finally:
        with carrier.cursor() as cur:
            cur.execute("DELETE FROM user_settings WHERE key = 'discovery.phantom_layer'")
            cur.execute("DELETE FROM album_tracks WHERE position IN (9998, 9999)")
            cur.execute("DELETE FROM tracks WHERE title = 'new'")


def test_a_place_minted_since_moves_the_bindings_held_part(carrier):
    """The binding's held part reads the places, by their writes alone
    (_HELD_WRITTEN): a track whose one place's recording another track binds
    here holds a binding; a place minted for it whose recording is bound
    nowhere moves the part at its next pass, though no binding or record
    moved — once the statistics show the write (forced here; they do some
    seconds later). The held tables alone did not move."""
    album, track, other, recording, unbound = (str(uuid.uuid4()) for _ in range(5))
    with carrier.cursor() as cur:
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Y')", (album,))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'slot'), (%s, 'file')", (track, other))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                    "VALUES (%s, %s, 1, %s)", (album, track, recording))
        cur.execute("INSERT INTO track_mbids (track_id, recording_mbid, confidence, matcher_version) "
                    "VALUES (%s, %s, 'overlap_verified', 3)", (other, recording))
        cur.execute("SELECT pg_stat_force_next_flush()")
    try:
        held = sync_queries.read_carry_filters(_published(carrier), None)["held"]["filters"]
        assert track in held["track_mbids"]
        held_tables = sync_queries._drawn_from(carrier, sync_queries._HELD_TABLES)
        with carrier.cursor() as cur:
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                        "VALUES (%s, %s, 2, %s)", (album, track, unbound))
            cur.execute("SELECT pg_stat_force_next_flush()")
        assert sync_queries._drawn_from(carrier, sync_queries._HELD_TABLES) == held_tables
        held = sync_queries.read_carry_filters(_published(carrier), None)["held"]["filters"]
        assert track not in held["track_mbids"]
        assert sync_queries.carry_pair(track, recording) in held["track_mbids"]
        assert sync_queries.carry_pair(track, unbound) not in held["track_mbids"]
    finally:
        with carrier.cursor() as cur:
            cur.execute("DELETE FROM album_tracks WHERE album_id = %s", (album,))
            cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (other,))
            cur.execute("DELETE FROM tracks WHERE id IN (%s, %s)", (track, other))
            cur.execute("DELETE FROM albums WHERE id = %s", (album,))


def test_a_request_is_answered_from_the_last_build_made_off_its_thread(carrier_dsn, library,
                                                                       fresh_filters, monkeypatch):
    """Review M2: no request builds. The first starts the build on its own
    thread and connection and is told to come back; later ones are answered
    from it, one render per versions and form."""
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", 3600)

    @contextmanager
    def connect():
        c = _connect(carrier_dsn)
        try:
            yield c
        finally:
            c.close()

    with pytest.raises(sync_queries.CarryFiltersPending):
        sync_queries.carry_filters_answer(connect, None, None, True)
    builder = sync_queries._carry_filters["thread"]
    builder.join()
    body, encoding = sync_queries.carry_filters_answer(connect, None, None, True)
    assert encoding == "gzip" and sync_queries._carry_filters["thread"] is builder
    again = sync_queries.carry_filters_answer(connect, None, None, True)
    assert again[0] is body                             # rendered once
    answer = json.loads(gzip.decompress(body))
    stub = sync_queries.carry_filters_answer(connect, answer["known"]["version"],
                                             answer["held"]["version"], False)
    assert json.loads(stub[0]) == {part: {"version": answer[part]["version"], "unchanged": True}
                                   for part in ("known", "held")}


def test_a_quiet_carrier_reads_a_landed_push_before_the_next_round(scratch_dsn, library, carrier_dsn,
                                                                   carrier, monkeypatch):
    """Review round 2, M1: a carrier only this node asks, answered from the
    build its last request started. A push landing there starts the next
    pass (carry_filters_moved), so the next round offers past what it took
    — not the same tracks again from a held part made before they landed."""
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", 3600)
    monkeypatch.setattr(sync_queries, "_KNOWN_REBUILD_MIN_S", 3600)
    recording_of = dict(library)

    @contextmanager
    def connect():
        c = _connect(carrier_dsn)
        try:
            yield c
        finally:
            c.close()

    peer = _Carrier(carrier)
    peer.carry_filters = lambda known=None, held=None: (
        peer.asked.append((known, held)),
        json.loads(sync_queries.carry_filters_answer(connect, known, held, False)[0]))[1]

    def land(category, part):
        tracks = {it["track_uuid"] for it in part["items"]}
        if category == "segments":
            _hold(carrier, [(t, recording_of[t]) for t in tracks])
            sync_queries.carry_filters_moved(connect)
        return {"imported": len(tracks)}
    peer.carry_push = land

    walk = _walk(scratch_dsn)
    with pytest.raises(sync_queries.CarryFiltersPending):  # the first request: being built
        peer.carry_filters()
    sync_queries._carry_filters["thread"].join()
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    assert peer.offers[0] == _recordings(library[:CAP])
    sync_queries._carry_filters["thread"].join()
    walk._push_to_carrier(peer, CAPS, lambda msg: None)
    assert peer.offers[1] and not peer.offers[1] & peer.offers[0]
    assert peer.offers[1] <= _recordings(library[CAP:])


def test_a_known_part_past_what_a_reply_carries_is_published_unbounded(scratch_dsn, library, carrier,
                                                                       monkeypatch):
    """Review round 2: a carrier's known part that would pass the pusher's
    reply bound is published as null, and the pusher reads the held part
    alone — the rarest it lacks, never nothing."""
    monkeypatch.setattr(sync_queries, "_KNOWN_MAX_BYTES", 0)
    _hold(carrier, library[:CAP])
    read = sync_queries.read_carry_filters(_published(carrier), None)
    assert read["known"]["filter"] is None
    assert sync_walk._kept_bytes(read) == sum(len(f.bits) for f in read["held"]["filters"].values())
    expected = _expected(carrier, library)
    assert len(expected) == CAP                         # the held ones out, false positives aside
    assert len({t for t, _r in expected} & {t for t, _r in library[:CAP]}) < 20
    peer = _Carrier(carrier)
    _walk(scratch_dsn)._push_to_carrier(peer, CAPS, lambda msg: None)
    assert peer.offers == [_recordings(expected)]
