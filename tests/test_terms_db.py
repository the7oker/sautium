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
  statement of version 1 checks out, and to no other."""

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
from tests.p2p.sealed_records import lyric_vector, pub  # noqa: E402
from tests.p2p.test_witness import AUTHORITY, ISSUER  # noqa: E402
from tests.test_request_signing import SignedNow  # noqa: E402

# The release's own texts, as the module holds them before any test
TEXTS = dict(terms.TEXTS)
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


def _answer(node, answer, version=1, sha=None, act=""):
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
    assert shown["version"] == 1 and shown["sha256"] == TEXTS[1]
    assert shown["title"] == "Sautium network data terms — version 1" and "**12. " in shown["body"]
    assert shown["ask"] is True and shown["accepted"] == [] and shown["not_now"] is None

    state = _answer(node, "not_now").json()
    assert state == {"version": 1, "accepted": [], "not_now": 1, "ask": False}
    assert _accepted(node) == [] and _report(node) is None and node.woken == []
    with psycopg2.connect(node.dsn) as c:
        assert terms.accepted_version(c) is None
    assert _said(node) == ["terms"] and node.s._terms_said == state

    # later, from Network's row: the same sheet, the same route
    state = _answer(node, "accept", act="page-1").json()
    assert state["ask"] is False and [a["version"] for a in state["accepted"]] == [1]
    assert _accepted(node) == [(1, TEXTS[1])]
    assert node.woken == ["terms accepted"] and _said(node) == ["terms", "terms"]
    report = _report(node)
    assert report["domain"] == "account" and report["data"]["version"] == 1
    assert report["data"]["address"] == ADDRESS
    assert report["data"]["act"] == hashlib.sha256(b"page-1").hexdigest()

    # accepting again changes nothing and says nothing new
    _answer(node, "accept")
    assert _accepted(node) == [(1, TEXTS[1])] and _report(node)["data"]["count"] == 1
    assert node.woken == ["terms accepted"]


def test_an_acceptance_whose_report_did_not_land_is_said_at_the_next_accept(node):
    with psycopg2.connect(node.dsn) as c:
        assert terms.accept(c, 1, TEXTS[1])          # the row, and then no report
    assert _report(node) is None
    _answer(node, "accept")
    assert _report(node)["data"]["version"] == 1 and _report(node)["data"]["count"] == 1
    assert node.woken == ["terms accepted"]
    _answer(node, "accept")
    assert _report(node)["data"]["count"] == 1 and node.woken == ["terms accepted"]


def test_an_answer_to_another_text_is_refused_and_writes_nothing(node):
    assert _answer(node, "accept", sha="00" * 32).status_code == 409
    assert _answer(node, "accept", version=2, sha=TEXTS[1]).status_code == 409
    assert _answer(node, "not_now", sha="00" * 32).status_code == 409
    assert _answer(node, "accept", sha="00" * 64).status_code == 422
    assert node.client.post("/api/settings/terms", json={"answer": "maybe", "version": 1,
                                                          "sha256": TEXTS[1]}).status_code == 422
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
    newer = terms.path().read_bytes().replace(b"version 1", b"version 2")
    (tmp_path / "TERMS.md").write_bytes(newer)
    monkeypatch.setattr(terms, "path", lambda: tmp_path / "TERMS.md")
    monkeypatch.setattr(terms, "TEXTS", {**TEXTS, 2: hashlib.sha256(newer).hexdigest()})
    state = node.s.terms_state()
    assert state["version"] == 2 and state["ask"] is True and state["not_now"] == 1
    assert [a["version"] for a in state["accepted"]] == [1]
    assert node.client.get("/api/settings/terms").json()["title"].endswith("version 2")
    assert _answer(node, "accept", version=2).json()["ask"] is False
    assert [v for v, _sha in _accepted(node)] == [1, 2]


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
    assert words["terms"] == {"version": 1, "accepted": [], "not_now": 1, "ask": False}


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
    statement = terms.header_value(asker.sign, [(1, TEXTS[1], 1765600000)])
    assert terms.verified_version(statement, pub(asker)) == 1

    assert _seal(node.dsn) == 0
    assert sync_queries.pull_lyrics_vectors(node.conn, [track], terms_version=1)["items"] == []
    assert sync_queries.get_inventory(node.conn, [track])["lyrics"] == []

    _answer(node, "accept")
    assert _seal(node.dsn) == 2                    # the backlog, at the notary's wake
    with node.conn.cursor() as cur:
        cur.execute("SELECT DISTINCT terms_version FROM lyrics_embeddings WHERE batch_root IS NOT NULL")
        assert cur.fetchall() == [(1,)]
    version = terms.verified_version(statement, pub(asker))
    [item] = sync_queries.pull_lyrics_vectors(node.conn, [track], terms_version=version)["items"]
    assert item["terms_version"] == 1

    # an asker without a statement, with another key's, or of a text this
    # release does not hold: no version, and the routes answer 403
    unknown = terms.header_value(asker.sign, [(1, "12" * 32, 1765600000)])
    other = Ed25519PrivateKey.generate()
    for value, key in ((None, asker), (statement, other), (unknown, asker)):
        assert terms.verified_version(value, pub(key)) is None
