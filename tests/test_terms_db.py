"""The owner's answer to the network's terms (TERMS-1, routers/settings.py
§ "The network's data terms"), through the routes themselves on a real
PostgreSQL built from the migrations — skipped without a cluster:
- the sheet asks while the newest version is neither accepted nor put off;
  Not now keeps the node as it was (no acceptance, no report) and asks
  again only for a newer version; Accept, later, writes the acceptance of
  the text shown (TERMS.md's version and sha256), says it as a change
  report and wakes the notary;
- an answer to a text the node does not hold now is refused and writes
  nothing; a node with no text it could show asks nothing;
- a new version brings the sheet back over an older acceptance and an
  older Not now;
- every answer is said on the page's stream (`terms`) and at its connect;
- with the real text's hash, a node signs its own lyric vectors only after
  the Accept — the backlog included — and serves them to an asker whose
  statement checks out, and to no other;
- version 2 beside version 1, on the release's own texts (TERMS-2): a node
  of version 1 that says Not now goes on under version 1 — signs, serves
  and takes its vectors, and takes none of version 2 by the inventory, the
  pull or its own gate; one that accepts keeps the old vectors good, signs
  new ones under version 2 and sends both statements; an older release
  finds the version 1 statement among them and answers it; a node that put
  version 1 off is asked once for version 2; and audio analysis is given
  and taken alike by all four."""

import asyncio
import hashlib
import sys
import types
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")

import psycopg2.extras  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from desktop import sync_client  # noqa: E402
from desktop.p2p import record_sig as rs  # noqa: E402
from desktop.p2p import sync_queries, terms  # noqa: E402
from tests.p2p.sealed_records import hold_lyric_set, lyric_set, lyric_vector, pub, seal_track  # noqa: E402
from tests.p2p.test_witness import AUTHORITY, ISSUER  # noqa: E402
from tests.test_request_signing import SignedNow  # noqa: E402

# The release's own texts, as the module holds them before any test
TEXTS = dict(terms.TEXTS)
NEWEST = max(TEXTS)
ADDRESS = "192.0.2.47"


@pytest.fixture
def node(scratch_dsn, tmp_path, monkeypatch):
    import db_pool
    import notary
    from config import settings
    from routers import settings as settings_router
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "p2p_identity_dir", str(tmp_path))
    db_pool.close_pool()
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE terms_accepted")
        cur.execute("DELETE FROM user_settings WHERE key IN (%s, 'change.terms', 'notice.seen')",
                    (settings_router.TERMS_NOT_NOW,))
    told, woken = [], []
    monkeypatch.setattr(settings_router, "_tell_library_streams", told.append)
    monkeypatch.setattr(settings_router, "_said_address", lambda request: ADDRESS)
    monkeypatch.setattr(settings_router, "_terms_said", None)
    monkeypatch.setattr(notary, "wake", woken.append)
    app = FastAPI()
    app.include_router(settings_router.router)
    app.add_middleware(SignedNow)            # an Accept is made under the token of now
    yield types.SimpleNamespace(client=TestClient(app), conn=conn, s=settings_router, told=told,
                                woken=woken, dsn=scratch_dsn)
    conn.close()
    db_pool.close_pool()


def _answer(node, answer, version=NEWEST, sha=None, act=""):
    return node.client.post("/api/settings/terms", json={
        "answer": answer, "version": version, "sha256": sha or terms.TEXTS[version], "act": act})


def _accepted(node):
    with node.conn.cursor() as cur:
        cur.execute("SELECT version, text_sha256 FROM terms_accepted ORDER BY version")
        return cur.fetchall()


def _said(node):
    """The `terms` words the pages were told (a report's end wakes them besides)."""
    return [w for w in node.told if w == "terms"]


def _report(node):
    items = [it for it in node.client.get("/api/settings/notices").json()["items"]
             if it["key"] == "change.terms"]
    return items[0] if items else None


def test_the_sheet_asks_until_answered_and_not_now_keeps_the_node_as_it_was(node):
    shown = node.client.get("/api/settings/terms").json()
    assert shown["version"] == NEWEST and shown["sha256"] == TEXTS[NEWEST]
    assert shown["title"] == f"Sautium network data terms — version {NEWEST}" and "**12. " in shown["body"]
    assert shown["ask"] is True and shown["accepted"] == [] and shown["not_now"] is None

    state = _answer(node, "not_now").json()
    assert state == {"version": NEWEST, "accepted": [], "not_now": NEWEST, "ask": False}
    assert _accepted(node) == [] and _report(node) is None and node.woken == []
    with psycopg2.connect(node.dsn) as c:
        assert terms.accepted_version(c) is None
    assert _said(node) == ["terms"] and node.s._terms_said == state

    # later, from Network's row: the same sheet, the same route
    state = _answer(node, "accept", act="page-1").json()
    assert state["ask"] is False and [a["version"] for a in state["accepted"]] == [NEWEST]
    assert _accepted(node) == [(NEWEST, TEXTS[NEWEST])]
    assert node.woken == ["terms accepted"] and _said(node) == ["terms", "terms"]
    report = _report(node)
    assert report["domain"] == "account" and report["data"]["version"] == NEWEST
    assert report["data"]["address"] == ADDRESS
    assert report["data"]["act"] == hashlib.sha256(b"page-1").hexdigest()

    # accepting again changes nothing and says nothing new
    _answer(node, "accept")
    assert _accepted(node) == [(NEWEST, TEXTS[NEWEST])] and _report(node)["data"]["count"] == 1
    assert node.woken == ["terms accepted"]


def test_an_acceptance_whose_report_did_not_land_is_said_at_the_next_accept(node):
    with psycopg2.connect(node.dsn) as c:
        assert terms.accept(c, NEWEST, TEXTS[NEWEST])   # the row, and then no report
    assert _report(node) is None
    _answer(node, "accept")
    assert _report(node)["data"]["version"] == NEWEST and _report(node)["data"]["count"] == 1
    assert node.woken == ["terms accepted"]
    _answer(node, "accept")
    assert _report(node)["data"]["count"] == 1 and node.woken == ["terms accepted"]


def test_an_answer_to_another_text_is_refused_and_writes_nothing(node):
    assert _answer(node, "accept", sha="00" * 32).status_code == 409
    assert _answer(node, "accept", version=NEWEST + 1, sha=TEXTS[NEWEST]).status_code == 409
    assert _answer(node, "not_now", sha="00" * 32).status_code == 409
    assert _answer(node, "accept", sha="00" * 64).status_code == 422
    assert node.client.post("/api/settings/terms", json={"answer": "maybe", "version": NEWEST,
                                                          "sha256": TEXTS[NEWEST]}).status_code == 422
    assert _accepted(node) == [] and _report(node) is None and _said(node) == []
    assert node.s.terms_state()["ask"] is True


def test_a_node_with_no_text_it_could_show_asks_nothing(node, tmp_path, monkeypatch):
    monkeypatch.setattr(terms, "path", lambda: tmp_path / "TERMS.md")
    assert node.client.get("/api/settings/terms").status_code == 404
    assert node.s.terms_state() == {"version": None, "accepted": [], "not_now": None, "ask": False}
    assert _answer(node, "accept").status_code == 409
    assert _accepted(node) == []


def test_a_new_version_brings_the_sheet_back(node, tmp_path, monkeypatch):
    _answer(node, "not_now")
    _answer(node, "accept")
    following = NEWEST + 1
    newer = terms.path().read_bytes().replace(b"version %d" % NEWEST, b"version %d" % following)
    (tmp_path / "TERMS.md").write_bytes(newer)
    monkeypatch.setattr(terms, "path", lambda: tmp_path / "TERMS.md")
    monkeypatch.setattr(terms, "TEXTS", {**TEXTS, following: hashlib.sha256(newer).hexdigest()})
    state = node.s.terms_state()
    assert state["version"] == following and state["ask"] is True and state["not_now"] == NEWEST
    assert [a["version"] for a in state["accepted"]] == [NEWEST]
    assert node.client.get("/api/settings/terms").json()["title"].endswith(f"version {following}")
    assert _answer(node, "accept", version=following).json()["ask"] is False
    assert [v for v, _sha in _accepted(node)] == [NEWEST, following]


def test_the_answer_is_said_at_a_pages_connect(node, monkeypatch):
    stream = node.s._LibraryStream(asyncio.new_event_loop())
    stream.take()
    _answer(node, "not_now")
    stream._owe("terms")
    assert node.s.library_owed_words(stream) == [("terms", node.s.terms_state())]
    from routers import host
    monkeypatch.setattr(host, "console_place", lambda: types.SimpleNamespace(_asdict=dict))
    monkeypatch.setattr(node.s, "phantom_places", dict)
    monkeypatch.setattr(node.s, "_guidance_word", lambda stream: None)
    monkeypatch.setattr(node.s._guidance, "said", {"seq": 1})
    words = dict(asyncio.run(node.s.library_connect_words(types.SimpleNamespace(id="ab12"))))
    assert words["terms"] == {"version": NEWEST, "accepted": [], "not_now": NEWEST, "ask": False}


# -- the real text, end to end --------------------------------------------------

SIGNER = Ed25519PrivateKey.generate()


@pytest.fixture
def signing(node, monkeypatch):
    sign_audio = pytest.importorskip("sign_audio")
    import birth_authority
    monkeypatch.setattr(sign_audio, "_signer", lambda: (SIGNER, pub(SIGNER)))
    monkeypatch.setattr(sync_client, "TRUSTED_AUTHORITIES", [ISSUER])
    monkeypatch.setattr(birth_authority, "TRUSTED_AUTHORITIES", [ISSUER])

    def stamp(root, key, author):
        date, ip_hash = "2026-12-13T10:00:00Z", str(uuid.uuid4())
        return {"root": root, "date": date, "ip_hash": ip_hash, "authority": ISSUER, "v": 2,
                "sig": AUTHORITY.sign(rs.timestamp_payload(root, date, ip_hash)).hex(),
                "not_before": None}
    monkeypatch.setattr(sign_audio, "_timestamp_root", stamp)
    with node.conn.cursor() as cur:
        cur.execute("TRUNCATE tracks, signing_batches CASCADE")
        cur.execute("""INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 1024)
                       ON CONFLICT DO NOTHING""", (rs.LYRICS_MODEL_UUID, rs.LYRICS_MODEL_NAME))
    return node


def _own_lyric_set(cur, track):
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung')", (track,))
    for i in range(2):
        cur.execute("""INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, chunks,
                                                      text_source, text_sha256, text_rule, precision)
                       VALUES (%s, %s, %s::halfvec, %s, 2, 'lrclib', %s, 1, 'bf16')""",
                    (track, rs.LYRICS_MODEL_UUID, "[" + ",".join(map(repr, lyric_vector(i + 1))) + "]",
                     i, "cd" * 32))


def _seal(dsn) -> int:
    import sign_audio
    stage = psycopg2.connect(dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        signed = sign_audio.sign(stage).signed
        sign_audio.stamp(stage)
        return signed
    finally:
        stage.close()


def test_the_real_text_gates_signing_and_serving_end_to_end(signing):
    node = signing
    track = str(uuid.uuid4())
    with node.conn.cursor() as cur:
        _own_lyric_set(cur, track)                # computed before any acceptance
    asker = Ed25519PrivateKey.generate()
    statement = terms.header_value(asker.sign, [(NEWEST, TEXTS[NEWEST], 1765600000)])
    assert terms.verified_version(statement, pub(asker)) == NEWEST

    assert _seal(node.dsn) == 0
    assert sync_queries.pull_lyrics_vectors(node.conn, [track], terms_version=NEWEST)["items"] == []
    assert sync_queries.get_inventory(node.conn, [track])["lyrics"] == []

    _answer(node, "accept")
    assert _seal(node.dsn) == 2                    # the backlog, at the notary's wake
    with node.conn.cursor() as cur:
        cur.execute("SELECT DISTINCT terms_version FROM lyrics_embeddings WHERE batch_root IS NOT NULL")
        assert cur.fetchall() == [(NEWEST,)]
    version = terms.verified_version(statement, pub(asker))
    [item] = sync_queries.pull_lyrics_vectors(node.conn, [track], terms_version=version)["items"]
    assert item["terms_version"] == NEWEST

    # an asker without a statement, with another key's, or of a text this
    # release does not hold: no version, and the routes answer 403
    unknown = terms.header_value(asker.sign, [(NEWEST, "12" * 32, 1765600000)])
    other = Ed25519PrivateKey.generate()
    for value, key in ((None, asker), (statement, other), (unknown, asker)):
        assert terms.verified_version(value, pub(key)) is None


# -- version 2 beside version 1 ------------------------------------------------

AUTHOR = Ed25519PrivateKey.generate()               # another node's owner


def _accepted_before(node, *versions):
    """Versions accepted under the releases that brought them."""
    with psycopg2.connect(node.dsn) as c:
        for version in versions:
            assert terms.accept(c, version, TEXTS[version])


def _signed_under(node, track) -> list:
    """The terms versions this node's own vectors of `track` name, sealed now."""
    with node.conn.cursor() as cur:
        _own_lyric_set(cur, track)
    assert _seal(node.dsn) == 2
    with node.conn.cursor() as cur:
        cur.execute("SELECT DISTINCT terms_version FROM lyrics_embeddings WHERE track_id = %s "
                    "AND batch_root IS NOT NULL", (track,))
        return [v for (v,) in cur.fetchall()]


def _header(node) -> str:
    """The statements this node's lyric pull carries."""
    client = sync_client.SyncClient(types.SimpleNamespace(peer=types.SimpleNamespace(sign=SIGNER.sign)), node.dsn)
    try:
        return client._terms_headers()[terms.HEADER]
    finally:
        client._close_conn()


def _peers_sets(node) -> dict:
    """{version: (track, item, batches, the row a peer's inventory names it by)}:
    another author's sealed set under each version, of a track this node knows."""
    sets = {}
    for version in TEXTS:
        track = str(uuid.uuid4())
        item, batches = lyric_set(AUTHOR, track, terms_version=version)
        with node.conn.cursor() as cur:
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'a peer sang')", (track,))
        sets[version] = (track, item, batches, [track, item["author_pubkey"], 1_800_000_000, version])
    return sets


def _answered(node, sets, header) -> list:
    """The versions of `sets` a holder of all of them answers `header` with,
    as SIGNER's request: the holder is this database for the moment."""
    with node.conn.cursor() as cur:
        for _track, item, batches, _row in sets.values():
            hold_lyric_set(cur, item, batches)
    version = terms.verified_version(header, pub(SIGNER))
    items = sync_queries.pull_lyrics_vectors(node.conn, [t for t, *_ in sets.values()],
                                             terms_version=version)["items"]
    with node.conn.cursor() as cur:
        cur.execute("DELETE FROM lyrics_embeddings WHERE imported")
    return sorted(i["terms_version"] for i in items)


def _planned_and_taken(node, sets) -> tuple:
    """The versions this node asks a peer's inventory of `sets` for, and those
    its own gate takes when it is handed them all."""
    version_of = {track: version for version, (track, *_rest) in sets.items()}
    batches = {root: b for _t, _i, held, _r in sets.values() for root, b in held.items()}
    client = sync_client.SyncClient(None, node.dsn)
    try:
        planned = client._needed_lyrics([row for *_rest, row in sets.values()])
        client._import_items("lyrics", {"items": [item for _t, item, *_rest in sets.values()], "batches": batches})
    finally:
        client._close_conn()
    with node.conn.cursor() as cur:
        cur.execute("SELECT DISTINCT terms_version FROM lyrics_embeddings WHERE imported ORDER BY 1")
        return sorted(version_of[t] for t in planned), [v for (v,) in cur.fetchall()]


def test_an_owner_of_version_1_who_says_not_now_goes_on_under_version_1(signing):
    node = signing
    _accepted_before(node, 1)
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    assert _signed_under(node, old) == [1]
    assert node.s.terms_state()["ask"] is True
    assert node.client.get("/api/settings/terms").json()["version"] == 2

    state = _answer(node, "not_now", version=2).json()
    assert state["ask"] is False and [a["version"] for a in state["accepted"]] == [1]
    assert node.s.terms_state()["ask"] is False          # the next page, the next start
    assert _signed_under(node, new) == [1]

    # serves both of its own sets, to an owner of version 1 alone too
    assert {row[0]: row[3] for row in sync_queries.get_inventory(node.conn, [old, new])["lyrics"]} == {old: 1, new: 1}
    assert len(sync_queries.pull_lyrics_vectors(node.conn, [old, new], terms_version=1)["items"]) == 2
    # takes version 1's, and none of version 2's: the pull, the inventory, its gate
    sets = _peers_sets(node)
    assert _answered(node, sets, _header(node)) == [1]
    assert _planned_and_taken(node, sets) == ([1], [1])


def test_an_owner_of_version_1_who_accepts_version_2_keeps_the_old_vectors_and_takes_both(signing):
    node = signing
    _accepted_before(node, 1)
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    assert _signed_under(node, old) == [1]
    seals = ("SELECT chunk_index, terms_version, signature, batch_root FROM lyrics_embeddings "
             "WHERE track_id = %s ORDER BY 1")
    with node.conn.cursor() as cur:
        cur.execute(seals, (old,))
        before = cur.fetchall()

    state = _answer(node, "accept", version=2).json()
    assert state["ask"] is False and [a["version"] for a in state["accepted"]] == [2, 1]
    assert _signed_under(node, new) == [2]
    with node.conn.cursor() as cur:
        cur.execute(seals, (old,))
        assert cur.fetchall() == before                  # as sealed: not signed again
    served = sync_queries.pull_lyrics_vectors(node.conn, [old, new], terms_version=2)
    assert {i["track_uuid"]: i["terms_version"] for i in served["items"]} == {old: 1, new: 2}
    # the old one good under version 1, for an owner who accepted that alone
    [item] = sync_queries.pull_lyrics_vectors(node.conn, [old, new], terms_version=1)["items"]
    assert item["track_uuid"] == old

    header = _header(node)
    assert [part.split(":")[:2] for part in header.split(",")] == [["2", TEXTS[2]], ["1", TEXTS[1]]]
    sets = _peers_sets(node)
    assert _answered(node, sets, header) == [1, 2]
    assert _planned_and_taken(node, sets) == ([1, 2], [1, 2])


def test_an_older_release_finds_the_version_1_statement_and_answers_it(signing, monkeypatch):
    node = signing
    _accepted_before(node, 1, 2)
    header = _header(node)                               # a newer node's request
    sets = _peers_sets(node)
    with node.conn.cursor() as cur:                      # the older node: it holds version 1's hash alone
        cur.execute("DELETE FROM terms_accepted WHERE version = 2")
    monkeypatch.setattr(terms, "TEXTS", {1: TEXTS[1]})
    assert terms.verified_version(header, pub(SIGNER)) == 1
    assert _answered(node, {1: sets[1]}, header) == [1]


def test_a_node_that_put_version_1_off_is_asked_once_for_version_2(node):
    node.s._write(node.s.TERMS_NOT_NOW, 1)
    state = node.s.terms_state()
    assert state["version"] == 2 and state["ask"] is True and state["accepted"] == []
    assert _answer(node, "not_now", version=2).json()["ask"] is False
    assert node.s.terms_state()["ask"] is False and _accepted(node) == []


@pytest.mark.parametrize("accepted, texts", [
    ([1], TEXTS), ([1, 2], TEXTS), ([1], {1: TEXTS[1]}), ([], TEXTS)],
    ids=["not-now-to-2", "accepted-2", "older-release", "accepted-nothing"])
def test_audio_analysis_is_given_and_taken_whatever_the_owner_accepted(signing, monkeypatch, accepted, texts):
    node = signing
    _accepted_before(node, *accepted)
    monkeypatch.setattr(terms, "TEXTS", dict(texts))
    track = str(uuid.uuid4())
    with node.conn.cursor() as cur:
        cur.execute("""INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)
                       ON CONFLICT DO NOTHING""", (rs.SEGMENT_MODEL_UUID, rs.SEGMENT_MODEL_NAME))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'played')", (track,))
        seal_track(cur, AUTHOR, track, rs.SEGMENT_MODEL_UUID, recording=str(uuid.uuid4()),
                   instruments={"piano": 0.5})
    kinds = {"segments": "embeddings", "audio_features": "audio_features", "instruments": "track_instruments"}
    inventory = sync_queries.get_inventory(node.conn, [track])
    assert [row[0] for row in inventory["embeddings"]] == [track]
    payloads = {}
    for kind in kinds:
        payloads[kind] = sync_queries.PULL_HANDLERS[kind](node.conn, [track])
        assert [i["track_uuid"] for i in payloads[kind]["items"]] == [track], kind
    with node.conn.cursor() as cur:
        for table in (*kinds.values(), "track_mbids", "analysis_sources"):
            cur.execute(f"DELETE FROM {table} WHERE track_id = %s", (track,))
    client = sync_client.SyncClient(None, node.dsn)
    try:
        assert {kind: client._import_items(kind, payloads[kind]) for kind in kinds} == dict.fromkeys(kinds, 1)
    finally:
        client._close_conn()
