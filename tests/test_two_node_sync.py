"""Two real nodes syncing — BIRTH-SYNC slice 2's gate scenario, kept as a
regression test of the sync's hottest path: the launcher's SyncServer
(`build_app`, every route) served over TLS bound to its key, and the Docker
peer surface (`p2p_app.app`) served over TLS bound to its key by the peer
protocol, each on a PostgreSQL of its own built from the migrations. Each
node's walk (`SyncWalk._sync_from_peer`, the runtimes' own) pulls its gaps
from the other, then pushes its own first-hand analysis back (carry); a
push of a third author's records goes over each carrier's route too. The
records are sealed by their authors under the test authority
(tests/p2p/sealed_records.py) and verified by the import gate end to end.

Checked: each kind of record — segments, features, instruments, bindings —
moves both ways, pulled and carried, over both surfaces' routes; each node
witnesses the other by its probe and by its introduction; an author whose analysis the other node carried is witnessed
`carried`, delivered by that node — pulled (its certificate alone when that
node only witnessed it, with its proof when it verified it) or pushed — and
the pusher of its own analysis never is; the sync writes no identity row for
a carried author and evaluates no proof; the Docker node's own pull
endpoints serve the same `authors` map the shared handlers build.

One process holds both nodes, so what is process-wide is shared:
- config.settings and db_pool are the Docker node's alone; the launcher
  reads through its SyncServer's own pool and the walk's own connections,
  so neither node reads the other's database;
- the two witness records are separate objects (SyncServer.witness,
  p2p_identity.witness_recorder), each with its own memo;
- the proof evaluator's permit and its rejected-nonce memory
  (identity_registry._EVALUATION, _REJECTED) are never reached: the
  evaluation is counted, and the test fails on any;
- no load meter runs, for either node, and no assertion reads a price: the
  pricer and the similarity index are one per process too (pricing._current,
  similarity._current, so the second surface's pricer would read the first
  node's database), and with no meter a price is 0 before either is asked;
- the holdings filter is one per process (sync_queries._holdings), built by
  whichever node is first asked for it and served by both: it is emptied
  before each walk, so the node a walk asks builds and serves its own.
Skipped without a cluster."""

import asyncio
import json
import math
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.extras  # noqa: E402
pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

import birth_authority  # noqa: E402
import db_pool  # noqa: E402
import p2p_identity  # noqa: E402
from config import settings  # noqa: E402
from desktop import node_identity, sync_client  # noqa: E402
from desktop.api_client import BackendAPIClient  # noqa: E402
from desktop.p2p import (birth_cert, identity_proof, identity_registry,  # noqa: E402
                         sync_queries, sync_walk, witness)
from desktop.p2p.sync_server import SyncServer  # noqa: E402
from desktop.p2p import terms  # noqa: E402
from tests.p2p.sealed_records import (TERMS_TEXT, hold_lyric_set, lyric_set, pub,  # noqa: E402
                                      seal_track, vector)
from tests.p2p.test_witness import ISSUER, certificate  # noqa: E402
from tests.p2p.pinned_peer import DockerSurface, Served, tls_context  # noqa: E402
from tests.walk_plans import fixed_plan  # noqa: E402

MODEL = sync_client.model_uuid("clap")     # the id the importer takes for that name
INSTRUMENTS = {"piano": 0.62, "drum kit": 0.45, "violin, fiddle": 0.011}


class _Node:
    def __init__(self, name: str):
        self.name, self.key = name, Ed25519PrivateKey.generate()
        self.pub = pub(self.key)
        self.cert = certificate(self.pub)
        self.proof = {"v": identity_proof.PROOF_VERSION, "pubkey": self.pub,
                      "cert_sig": self.cert["sig"], "nonce": "5a" * 16, "difficulty": 32,
                      "params_version": 1, "mined_at": "2026-11-09T08:00:00Z"}
        self.info = {"node_id": self.pub, "public_key_hex": self.pub, "username": name,
                     "invite_code": node_identity.make_invite_code(name, bytes.fromhex(self.pub))}

    @property
    def travels(self) -> tuple:
        """Its certificate and proof as an entry of its own build carries them."""
        return self.cert, {k: v for k, v in self.proof.items() if k != "mined_at"}


@pytest.fixture(scope="module")
def launcher_dsn(scratch_dsn):
    """The launcher node's own database (the module's is the Docker node's)."""
    from desktop import db_init
    from tests.conftest import PG, _recreate
    name = "sautium_test_two_node_sync_launcher"
    assert _recreate(name, create=True)
    conn = psycopg2.connect(dbname=name, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{name}"
    _recreate(name, create=False)


def _connect(dsn):
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    return conn


def _snapshot(cur, node: _Node, track: str, recording: str, *, slot: bool) -> None:
    """The canon a node's own first-hand analysis is pushed under: its
    primary artist anchored in MusicBrainz, or (`slot`) the track on
    MusicBrainz's own place of the recording under an album anchored in it —
    either vouches for the track's identity (CARRY-BY-ID-1: no album needed,
    nothing of the album sealed)."""
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, f"by {node.name}"))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    if not slot:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                    (str(uuid.uuid4()), artist))
        return
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s)",
                (album, str(uuid.uuid4())))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                "VALUES (%s, %s, 1, %s)", (album, track, recording))


def _wanted(cur, track: str, recording: str) -> None:
    """A phantom slot of this node's catalogue for `track`: a carrier wants it."""
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'wanted')", (album,))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid) "
                "VALUES (%s, %s, 1, %s)", (album, track, recording))


def _rows(conn, subject) -> list:
    with conn.cursor() as cur:
        cur.execute("SELECT channel::text, via FROM p2p_witness WHERE subject = %s ORDER BY id",
                    (subject,))
        return [(r[0], r[1]) for r in cur.fetchall()]


def _registered(conn, subject) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM p2p_identities WHERE pubkey = %s", (subject,))
        return cur.fetchone() is not None


# Two zero-shot labels for the test's model, in values float32 keeps exactly.
SCALE = 4.0
LABELS = {"low": [2 / 1024] * 512, "high": [v / 1024 for v in vector(7)]}


def _label(cur) -> None:
    """The model's labels on a node: from here on the segments' trigger
    scores every bundle that lands, whoever wrote it."""
    cur.execute("UPDATE embedding_models SET logit_scale = %s WHERE id = %s", (SCALE, MODEL))
    for key, values in LABELS.items():
        cur.execute("""INSERT INTO zero_shot_labels (model_id, label_set, key, prompt, vector)
                       VALUES (%s, 'vocal', %s, %s, %s::vector)""",
                    (MODEL, key, f"This is {key}", str(values)))


def _scored(conn, track) -> dict:
    with conn.cursor() as cur:
        cur.execute("""SELECT l.key, s.score FROM embeddings e
                       JOIN zero_shot_scores s ON s.embedding_id = e.id
                       JOIN zero_shot_labels l ON l.id = s.label_id WHERE e.track_id = %s""", (track,))
        return dict(cur.fetchall())


def _sealed_scores() -> dict:
    """What a sealed track's three segments (seal_track) derive to."""
    shares = []
    for i in range(3):
        weights = {key: math.exp(SCALE * math.fsum(a * b for a, b in zip(vector(i), values)))
                   for key, values in LABELS.items()}
        shares.append({key: w / math.fsum(weights.values()) for key, w in weights.items()})
    return {key: math.fsum(s[key] for s in shares) / 3 for key in LABELS}


def _holds(conn, track) -> dict:
    with conn.cursor() as cur:
        cur.execute("""SELECT (SELECT count(*) FROM embeddings e JOIN embedding_segments es
                                  ON es.embedding_id = e.id WHERE e.track_id = %(t)s),
                              (SELECT count(*) FROM audio_features WHERE track_id = %(t)s),
                              (SELECT count(*) FROM track_instruments
                                WHERE track_id = %(t)s AND instruments = %(i)s),
                              (SELECT count(*) FROM track_mbids WHERE track_id = %(t)s)""",
                    {"t": track, "i": psycopg2.extras.Json(INSTRUMENTS)})
        segments, features, instruments, bindings = cur.fetchone()
    return {"segments": segments, "features": features, "instruments": instruments,
            "bindings": bindings}


@pytest.fixture
def world(scratch_dsn, launcher_dsn, monkeypatch, tmp_path):
    """Two nodes, served, with their data; authors C (analysis carried by
    the Docker node, which only witnessed it), E (carried by the launcher,
    which verified it), F and G (third authors pushed by hand)."""
    for mirror in (birth_cert, witness, sync_client, birth_authority):
        monkeypatch.setattr(mirror, "TRUSTED_AUTHORITIES", [ISSUER])
    # Counted, not raised: a handler on the way (the carry push's, the walk's)
    # would swallow a raise.
    evaluations = []

    def evaluate(*a, **_k):
        evaluations.append(a)
        return False
    monkeypatch.setattr(identity_proof, "verify_proof", evaluate)
    monkeypatch.setattr(identity_registry, "verify_relayed", evaluate)

    L, D = _Node("launcher"), _Node("docker")
    C, E, F, G = (_Node(n) for n in "CEFG")
    tracks = {n: str(uuid.uuid4()) for n in ("C", "E", "F", "G", "L", "D")}
    recordings = {n: str(uuid.uuid4()) for n in tracks}

    # The Docker node: config.settings and db_pool on the module's database,
    # its identity files in a folder of its own.
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                           postgres_user=url.username, postgres_password=url.password,
                           postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    db_pool.close_pool()
    docker_dir = tmp_path / "docker"
    docker_dir.mkdir()
    (docker_dir / p2p_identity.CERT_FILENAME).write_text(json.dumps(D.cert))
    (docker_dir / identity_proof.PROOF_FILENAME).write_text(json.dumps(D.proof))
    monkeypatch.setattr(settings, "p2p_identity_dir", str(docker_dir))
    monkeypatch.setattr(p2p_identity, "_served", (None, None))
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", D.key)
    monkeypatch.setattr(p2p_identity, "_witness", None)
    # As the module keeps it: the peer routes hold resolve_identity by name
    monkeypatch.setattr(p2p_identity, "_identity_cache", D.info)

    # The launcher node: its identity in its config folder, as an account
    # leaves it; its sync server and its manager's client identity.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "launcher"))
    node_identity._save_keypair(L.key, L.info)
    (node_identity._identity_dir() / "birth_certificate.json").write_text(json.dumps(L.cert))
    (node_identity._identity_dir() / identity_proof.PROOF_FILENAME).write_text(json.dumps(L.proof))
    monkeypatch.setattr(birth_cert, "_served", (None, None))
    srv = SyncServer(launcher_dsn, port=0, node_id=L.pub, account_info=L.info)
    from desktop.backend_serve import LoopsStopped
    from desktop.p2p.p2p_manager import P2PManager
    manager = P2PManager("unused", {}, LoopsStopped(lambda: "unused"))
    manager._sync_server = srv

    docker_db, launcher_db = _connect(scratch_dsn), _connect(launcher_dsn)
    for conn in (docker_db, launcher_db):
        with conn.cursor() as cur:
            cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches CASCADE")
            cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)",
                        (MODEL,))
            _label(cur)
            for n, track in tracks.items():
                cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"track {n}"))
    docker_record = p2p_identity.witness_recorder(settings)
    with docker_db.cursor() as cur:
        for author in (C, G):                       # the Docker node met them; never verified
            assert docker_record.record(author.cert, "introduced", author.pub)
            seal_track(cur, author.key, tracks[author.name], MODEL, recording=recordings[author.name],
                       instruments=INSTRUMENTS)
        seal_track(cur, D.key, tracks["D"], MODEL, recording=recordings["D"], first_hand=True,
                   instruments=INSTRUMENTS)
        _snapshot(cur, D, tracks["D"], recordings["D"], slot=True)
        for n in ("L", "F"):                         # what it would take from the launcher
            _wanted(cur, tracks[n], recordings[n])
    with launcher_db.cursor() as cur:
        identity_registry.observe(launcher_db, E.cert, proof=dict(E.proof))
        identity_registry.mark_verified(launcher_db, E.pub, E.proof["nonce"])
        assert srv.witness.record(F.cert, "introduced", F.pub)
        for author in (E, F):
            seal_track(cur, author.key, tracks[author.name], MODEL, recording=recordings[author.name],
                       instruments=INSTRUMENTS)
        seal_track(cur, L.key, tracks["L"], MODEL, recording=recordings["L"], first_hand=True,
                   instruments=INSTRUMENTS)
        _snapshot(cur, L, tracks["L"], recordings["L"], slot=False)
        for n in ("D", "G"):
            _wanted(cur, tracks[n], recordings[n])

    # The sharing switch as the backend's start reads it (main.lifespan)
    from routers import sync as sync_router
    sync_router.sharing_changed()

    import ssl
    import tls_gen
    cert, key = tls_gen.ensure_cert(tmp_path / "tls", binding=(D.pub, D.key.sign))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    docker = DockerSurface(ctx)
    launcher = Served(srv.build_app(), tls_context(L))
    try:
        yield dict(L=L, D=D, C=C, E=E, F=F, G=G, tracks=tracks, recordings=recordings,
                   srv=srv, manager=manager,
                   docker=docker, launcher=launcher, docker_db=docker_db, launcher_db=launcher_db,
                   evaluations=evaluations)
    finally:
        launcher.close()
        docker.close()
        docker_db.close()
        launcher_db.close()
        if srv._pool is not None:
            srv._pool.closeall()
        db_pool.close_pool()


def _walk(dsn, identity, monkeypatch, searches_lyrics=False) -> sync_walk.SyncWalk:
    """A node's walk, the process's holdings filter emptied first: the node
    it asks builds its own (the module doc)."""
    monkeypatch.setattr(sync_queries, "_holdings",
                        {"checked_at": 0.0, "version": None, "payload": None, "tracks_n": 0,
                         "instruments_n": 0, "lyrics_n": 0})
    return sync_walk.SyncWalk(dsn, identity=identity, sharing_enabled=lambda: True,
                              searches_lyrics=lambda: searches_lyrics)


def _push_by_hand(api: BackendAPIClient, conn, category: str, track: str) -> int:
    """What a node holds of `track` pushed to the peer behind `api`, part by
    part, as the walk pushes — the records' author is not the pusher."""
    took = 0
    for part in sync_walk.push_parts(sync_queries.PULL_HANDLERS[category](conn, [track])):
        took += (api.carry_push(category.replace("_", "-"), part) or {}).get("imported", 0)
    return took


def test_two_nodes_witness_the_authors_of_what_they_pull_and_carry(world, scratch_dsn, launcher_dsn,
                                                                   monkeypatch):
    w = world
    L, D, C, E, F, G, t = w["L"], w["D"], w["C"], w["E"], w["F"], w["G"], w["tracks"]
    say = lambda msg: None                                      # noqa: E731

    # The launcher's walk: its gap from the Docker node, then its own carried there.
    launcher_walk = _walk(launcher_dsn, w["manager"]._peer_identity, monkeypatch)
    stats = asyncio.run(launcher_walk._sync_from_peer(w["docker"].url, fixed_plan(launcher_walk, [t["C"]], []), say, None))
    assert stats == {"segments": 1, "audio_features": 1, "instruments": 1}, stats
    # The Docker node's walk: its gap from the launcher, then its own carried there.
    docker_walk = _walk(scratch_dsn, lambda: p2p_identity.peer_identity(settings), monkeypatch)
    stats = asyncio.run(docker_walk._sync_from_peer(w["launcher"].url, fixed_plan(docker_walk, [t["E"]], []), say, None))
    assert stats == {"segments": 1, "audio_features": 1, "instruments": 1}, stats

    ldb, ddb = w["launcher_db"], w["docker_db"]
    every = {"segments": 3, "features": 1, "instruments": 1}
    assert _holds(ldb, t["C"]) == {**every, "bindings": 0}      # pulled
    assert _holds(ldb, t["D"]) == {**every, "bindings": 1}      # carried to it
    assert _holds(ddb, t["E"]) == {**every, "bindings": 0}
    assert _holds(ddb, t["L"]) == {**every, "bindings": 1}

    # A third author's records pushed by hand over each carrier's route.
    to_docker = BackendAPIClient(w["docker"].url, peer=w["manager"]._peer_identity())
    assert to_docker.get_health()["node_id"] == D.pub
    assert _push_by_hand(to_docker, ldb, "segments", t["F"]) == 1
    to_launcher = BackendAPIClient(w["launcher"].url, peer=p2p_identity.peer_identity(settings))
    assert to_launcher.get_health()["node_id"] == L.pub
    assert _push_by_hand(to_launcher, ddb, "audio_features", t["G"]) == 1
    assert _push_by_hand(to_launcher, ddb, "instruments", t["G"]) == 1
    assert _holds(ldb, t["G"]) == {"segments": 0, "features": 1, "instruments": 1, "bindings": 0}

    # Every bundle a node holds was scored by the segments' trigger — its own,
    # and what the walk pulled, the other node carried to it, a hand pushed.
    for db, held in ((ldb, "CDEFL"), (ddb, "CDEFGL")):
        for n in held:
            assert _scored(db, t[n]) == pytest.approx(_sealed_scores(), abs=1e-5), n
    assert _scored(ldb, t["G"]) == {}                           # its features alone were pushed

    # What each node witnessed: the other by its probe and its introduction.
    assert sorted(_rows(ldb, D.pub)) == [("introduced", None), ("probe", None)]
    assert sorted(_rows(ddb, L.pub)) == [("introduced", None), ("probe", None)]
    assert _rows(ldb, C.pub) == [("carried", D.pub)]            # pulled; D only witnessed C
    assert _rows(ddb, E.pub) == [("carried", L.pub)]            # pulled; L verified E
    assert _rows(ddb, F.pub) == [("carried", L.pub)]            # pushed by L
    assert _rows(ldb, G.pub) == [("carried", D.pub)]            # pushed by D
    # No identity row for an author met only through its data.
    for db, author in ((ldb, C), (ldb, G), (ddb, E), (ddb, F)):
        assert not _registered(db, author.pub), author.name

    # What each surface serves in its `authors` map: the Docker node's own
    # endpoints serve what the shared handlers build; each its own entry with
    # the proof that travels (no mined_at), a verified author with its proof,
    # a witnessed one with its certificate alone.
    served = {D.pub: {"author_cert": D.cert, "author_proof": D.travels[1]},
              C.pub: {"author_cert": C.cert, "author_proof": None}}
    for route, handler in (("segments", sync_queries.pull_segments),
                           ("audio-features", sync_queries.pull_audio_features),
                           ("instruments", sync_queries.pull_instruments)):
        from_docker = to_docker.sync_pull(route, [t["C"], t["D"]])
        assert from_docker["authors"] == handler(ddb, [t["C"], t["D"]], own=D.travels)["authors"]
        assert from_docker["authors"] == served, route
        assert "mined_at" not in json.dumps(from_docker)
    for route in ("segments", "audio-features", "instruments", "track-mbids"):
        from_launcher = to_launcher.sync_pull(route, [t["E"], t["L"]])
        assert from_launcher["authors"][L.pub] == {"author_cert": L.cert, "author_proof": L.travels[1]}
        assert from_launcher["authors"][E.pub]["author_cert"] == E.cert, route
        assert identity_proof.proof_binds(from_launcher["authors"][E.pub]["author_proof"], E.cert)
        assert "mined_at" not in json.dumps(from_launcher)
    assert w["evaluations"] == [], "the sync evaluated a proof"


def _lyric_sets(conn, track) -> list:
    with conn.cursor() as cur:
        cur.execute("""SELECT author_pubkey, imported, count(*) FROM lyrics_embeddings
                        WHERE track_id = %s GROUP BY 1, 2""", (track,))
        return cur.fetchall()


def test_lyric_vectors_travel_only_to_a_node_that_searches_them(world, scratch_dsn, launcher_dsn,
                                                                  monkeypatch):
    """LYRICS-VEC-1: both owners accepted version 1 of the network's terms —
    the release's own text (TERMS-1); the Docker node holds C's sealed lyric
    set, the launcher E's. The launcher searches lyrics: its walk takes C's
    set beside the analysis, its pull carrying its owner's signed statement.
    The Docker node is a Nano: its walk never asks for one. A pull with no
    statement, one another key signed, or one of a text this release does
    not hold, is refused by both surfaces; a set its holder withheld is
    served to no one."""
    w = world
    C, E, t = w["C"], w["E"], w["tracks"]
    say = lambda msg: None                                      # noqa: E731
    text = terms.TEXTS[1]
    ldb, ddb = w["launcher_db"], w["docker_db"]
    for conn, author in ((ddb, C), (ldb, E)):
        with conn.cursor() as cur:
            cur.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)", (text,))
            item, batches = lyric_set(author.key, t[author.name], chunks=2)
            hold_lyric_set(cur, item, batches)
    asked = []
    pull = BackendAPIClient.sync_pull

    def spy(api, category, uuids, headers=None):
        asked.append((category, bool(headers)))
        return pull(api, category, uuids, headers)
    monkeypatch.setattr(BackendAPIClient, "sync_pull", spy)

    launcher_walk = _walk(launcher_dsn, w["manager"]._peer_identity, monkeypatch, searches_lyrics=True)
    stats = asyncio.run(launcher_walk._sync_from_peer(
        w["docker"].url, fixed_plan(launcher_walk, [t["C"]], []), say, None))
    assert stats == {"segments": 1, "audio_features": 1, "instruments": 1, "lyrics": 1}, stats
    assert ("lyrics-vectors", True) in asked
    assert _lyric_sets(ldb, t["C"]) == [(C.pub, True, 2)]

    asked.clear()
    docker_walk = _walk(scratch_dsn, lambda: p2p_identity.peer_identity(settings), monkeypatch)
    stats = asyncio.run(docker_walk._sync_from_peer(
        w["launcher"].url, fixed_plan(docker_walk, [t["E"]], []), say, None))
    assert "lyrics" not in stats, stats
    assert asked and all(category != "lyrics-vectors" for category, _ in asked)
    assert _lyric_sets(ddb, t["E"]) == []

    monkeypatch.setattr(BackendAPIClient, "sync_pull", pull)
    to_docker = BackendAPIClient(w["docker"].url, peer=w["manager"]._peer_identity())
    to_launcher = BackendAPIClient(w["launcher"].url, peer=p2p_identity.peer_identity(settings))
    stranger = Ed25519PrivateKey.generate()
    forged = {terms.HEADER: terms.header_value(stranger.sign, [(1, text, 1765500000)])}
    launcher_key, docker_key = w["manager"]._peer_identity(), p2p_identity.peer_identity(settings)
    for api, track, key in ((to_docker, t["C"], launcher_key), (to_launcher, t["E"], docker_key)):
        unknown = {terms.HEADER: terms.header_value(key.sign, [(1, TERMS_TEXT, 1765500000)])}
        for headers in (None, forged, unknown):
            answer = api.sync_pull("lyrics-vectors", [track], headers)
            assert "items" not in (answer or {}), (api.base_url, headers)
    for api, track, key, holder in ((to_docker, t["C"], launcher_key, ddb),
                                    (to_launcher, t["E"], docker_key, ldb)):
        own = {terms.HEADER: terms.header_value(key.sign, [(1, text, 1765500000)])}
        assert len(api.sync_pull("lyrics-vectors", [track], own)["items"]) == 1, api.base_url
        with holder.cursor() as cur:
            cur.execute("INSERT INTO withheld_records (track_id, kind) VALUES (%s, 'lyrics_vector')", (track,))
        assert api.sync_pull("lyrics-vectors", [track], own)["items"] == [], api.base_url
        with holder.cursor() as cur:
            cur.execute("DELETE FROM withheld_records WHERE track_id = %s", (track,))


def test_each_surface_serves_its_carry_filters(world, monkeypatch):
    """What each node's answer to an offer would name, published on both
    surfaces through the peer client (CARRY-OFFER-1): the first request is
    told to come back while the filters are built off it; then the tracks
    it would take are known by their recordings, and a request naming the
    versions held is two stubs — until a push lands through the surface's
    route, which rebuilds the held part at once. One process holds both
    surfaces, so the module's filters are emptied for each."""
    w = world
    monkeypatch.setattr(sync_queries, "_HOLDINGS_RECHECK_S", 3600)
    to_docker = BackendAPIClient(w["docker"].url, peer=w["manager"]._peer_identity())
    to_launcher = BackendAPIClient(w["launcher"].url, peer=p2p_identity.peer_identity(settings))
    pushes = {"LF": (w["launcher_db"], "segments", "F"), "DG": (w["docker_db"], "audio_features", "G")}
    for api, wanted in ((to_docker, "LF"), (to_launcher, "DG")):
        monkeypatch.setattr(sync_queries, "_carry_filters", sync_queries._carry_filters_state())
        assert "carry-filters" in api.get_health()["capabilities"]
        assert api.carry_filters() is None
        assert (api.last_http_error, api.last_retry_after) == (503, 120)
        sync_queries._carry_filters["thread"].join()
        read = sync_queries.read_carry_filters(api.carry_filters(), None)
        for n in wanted:
            assert sync_queries.carry_pair(w["tracks"][n], w["recordings"][n]) in read["known"]["filter"], n
        again = api.carry_filters(read["known"]["version"], read["held"]["version"])
        assert again == {part: {"version": read[part]["version"], "unchanged": True}
                         for part in ("known", "held")}
        conn, category, n = pushes[wanted]
        assert _push_by_hand(api, conn, category, w["tracks"][n]) == 1
        sync_queries._carry_filters["thread"].join()
        moved = api.carry_filters(read["known"]["version"], read["held"]["version"])
        assert moved["known"] == {"version": read["known"]["version"], "unchanged": True}
        assert moved["held"]["version"] != read["held"]["version"]
