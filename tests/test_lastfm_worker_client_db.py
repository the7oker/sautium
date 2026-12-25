"""The node's own client against the REAL Worker (LASTFM-WORKER-1): the
connection (lastfm_auth), the lookups, the history walk (lastfm_history),
the scrobbles and the now-playing (lastfm_scrobbles), each through
backend/lastfm.py's one road, to worker/lastfm.js served in Node by
tests/p2p/lastfm_worker_harness.mjs --serve — Last.fm faked at the Worker's
fetch with a throwaway key, the node's key real and its birth certificate
signed by the harness's authority. What the node sends is what the Worker
reads; what the Worker answers is what the node keeps: the fakes the other
tests use (tests/lastfm_fakes.py) are held to the same contract here.

On a real PostgreSQL (conftest.scratch_dsn); skipped without Node.
"""

import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
httpx = pytest.importorskip("httpx")

import api_cooldown  # noqa: E402
import lastfm  # noqa: E402
import lastfm_auth  # noqa: E402
import lastfm_history  # noqa: E402
import lastfm_scrobbles  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

# The node's own reader of its identity, before a fixture stands in for it
_OWN_IDENTITY = lastfm._identity

HARNESS = Path(__file__).resolve().parent / "p2p" / "lastfm_worker_harness.mjs"
ORIGIN = "http://127.0.0.1:18000"
USER = "Alice-LFM"                  # the fake Last.fm's account (the harness's USER)
LOOKUP = "lookup: { cap: 20_000, min: 60, max: 5_000, waitMs: 10_000 },"


class Harness:
    def __init__(self, url: str, authority_pub: str):
        self.url = url
        self.authority_pub = authority_pub

    def _post(self, path: str, obj) -> dict:
        return httpx.post(self.url + path, json=obj, timeout=10).json()

    def certify(self, pubkey: str) -> dict:
        return self._post("/__harness/certify", {"pubkey": pubkey})

    def token(self) -> str:
        return self._post("/__harness/token", {})["token"]

    def vars(self, **values) -> None:
        self._post("/__harness/vars", values)

    def calls(self, method: str) -> list:
        """The parameters of every request of `method` that reached Last.fm."""
        return [c["params"] for c in httpx.get(self.url + "/__harness/upstream", timeout=10).json()
                if c["params"].get("method") == method]


@contextlib.contextmanager
def _serve(*flags: str):
    proc = subprocess.Popen(["node", str(HARNESS), os.urandom(32).hex(), "--serve", *flags],
                            stdout=subprocess.PIPE, text=True)
    try:
        served = json.loads(proc.stdout.readline())
        yield Harness(served["url"], served["authority_pub"])
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture(scope="module")
def harness():
    with _serve() as served:
        yield served


def _key():
    key = Ed25519PrivateKey.generate()
    return key, key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


@pytest.fixture
def node(harness, scratch_dsn, monkeypatch):
    """A node with a key of its own and its certificate, its road pointed
    at the harness — nothing connected yet, nothing kept."""
    import db_pool
    key, pubkey = _key()
    cert = harness.certify(pubkey)
    monkeypatch.setattr(lastfm, "WORKER_URL", harness.url)
    monkeypatch.setattr(lastfm, "_identity", lambda: (cert, key.sign))
    monkeypatch.setattr(lastfm, "_PACE_S", 0.0)
    monkeypatch.setattr(lastfm, "_last_call", 0.0)
    monkeypatch.setattr(lastfm, "_busy_until", {})
    monkeypatch.setattr(lastfm, "_waiting", [0, 0, 0])
    monkeypatch.setattr(lastfm, "_skew", 0.0)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(api_cooldown, "_cache", {})
    monkeypatch.setattr(lastfm_auth, "_account", {"username": None, "sk": None, "ticket": None})
    monkeypatch.setattr(lastfm_auth, "_flow", None)
    monkeypatch.setattr(lastfm_auth, "_last_error", None)
    monkeypatch.setattr(lastfm_auth, "_notify", lambda: None)
    monkeypatch.setattr(lastfm_history, "_notify", lambda: None)
    started = []
    monkeypatch.setattr(lastfm_history, "start", lambda reason: started.append(reason) or True)
    monkeypatch.setattr(lastfm_scrobbles, "_held_until", 0.0)
    monkeypatch.setattr(lastfm_scrobbles, "_backoff", 0.0)
    monkeypatch.setattr(lastfm_scrobbles, "_flushes", 0)
    monkeypatch.setattr(lastfm_scrobbles, "_flushes_seen", 0)
    monkeypatch.setattr(lastfm_scrobbles, "_wake", threading.Event())
    lastfm_history._cancel.clear()
    conn = psycopg2.connect(scratch_dsn, options="-c timezone=UTC")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE lastfm_import, pending_scrobble_artists, pending_scrobbles, lastfm_calls, "
                    "lastfm_shares, lastfm_outbox, external_api_cooldown, user_settings, tracks CASCADE")
    yield SimpleNamespace(conn=conn, started=started)
    conn.close()
    pool.closeall()


def _rows(node, sql: str) -> list:
    with node.conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def _connect(harness) -> str:
    """The person's grant, as the browser makes it: the Worker's page for
    this node's callback, then the token Last.fm sends back to it."""
    url = lastfm_auth.start(ORIGIN)
    callback = parse_qs(urlsplit(url).query)["cb"][0]
    assert callback.startswith(ORIGIN + lastfm_auth.CALLBACK_PREFIX)
    return lastfm_auth.callback(callback.rsplit("/", 1)[1], harness.token())


def _today() -> datetime:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _days_on(began: datetime, days: int) -> set:
    """The midnight `days` after the UTC day of a call made since `began` —
    two of them, where a midnight fell since."""
    return {began + timedelta(days=days), _today() + timedelta(days=days)}


# -- the connection ---------------------------------------------------------------------

def test_connecting_earns_a_session_and_a_ticket_through_the_worker(node, harness):
    assert _connect(harness) == USER
    held = lastfm_auth.held()
    assert held["username"] == USER and held["sk"] and held["ticket"].startswith("1.")
    assert _rows(node, "SELECT key FROM user_settings WHERE key LIKE 'lastfm.%' ORDER BY key") == [
        ("lastfm.session_key",), ("lastfm.ticket",), ("lastfm.username",)]
    assert node.started == ["connected"]
    asked = harness.calls("auth.getSession")[-1]
    assert asked["token"] == harness.token() and "api_sig" in asked   # exempt, signed by the Worker
    assert _rows(node, "SELECT lane::text, calls FROM lastfm_calls") == [("scrobble", 1)]
    # the exchange is counted in a lane of its own at the Worker
    assert _rows(node, "SELECT lane::text, spent FROM lastfm_shares") == [("connect", 1)]


def test_a_token_lastfm_never_granted_is_its_verdict_on_the_page(node, harness):
    url = lastfm_auth.start(ORIGIN)
    nonce = parse_qs(urlsplit(url).query)["cb"][0].rsplit("/", 1)[1]
    with pytest.raises(lastfm_auth.FlowError, match="Last.fm refused the authorisation: Unauthorized Token"):
        lastfm_auth.callback(nonce, "token-never-granted")
    assert lastfm_auth.held() is None and node.started == []


# -- the lookups ------------------------------------------------------------------------

def test_an_artist_and_a_genre_come_shaped_and_counted_in_the_nodes_share(node, harness):
    svc, began = lastfm.LastFmService(lastfm.PERSON), _today()
    artist = svc.get_artist_info("Cocteau Twins", lastfm.ARTIST_PARTS)
    assert artist["stats"] == {"listeners": 123456, "playcount": 7890123}
    assert "Read more on Last.fm" in artist["bio"]["summary"]
    assert "Creative Commons By-SA License" in artist["bio"]["content"]
    assert artist["tags"][0] == {"name": "tag 0", "count": 100} and len(artist["tags"]) == 30
    assert len(artist["similar"]) == 20 and set(artist["similar"][0]) == {"name", "match"}
    assert svc.get_tag_info("dream pop")["summary"].startswith("dream pop is a genre")
    assert svc.get_artist_info("Nobody Known", ("info",)) is None     # Last.fm's 6, its verdict

    assert _rows(node, "SELECT lane::text, calls FROM lastfm_calls") == [("person", 5)]
    ((spent, share, renews_at, frees_at),) = _rows(
        node, "SELECT spent, share, renews_at, frees_at FROM lastfm_shares WHERE lane = 'lookup'")
    # the word holds until this key's count, begun today, ends with its 32 days
    assert spent == 5 and share > spent and renews_at in _days_on(began, 32) and frees_at is None
    assert lastfm.budget_left(lastfm.PERSON) == share - 5

    asked = len(harness.calls("artist.getInfo"))
    svc.get_artist_info("Cocteau Twins", ("info",))   # the Worker's cache: not Last.fm's
    assert len(harness.calls("artist.getInfo")) == asked
    assert _rows(node, "SELECT calls FROM lastfm_calls") == [(5,)]


def test_a_persons_lookup_is_a_persons_at_the_worker_and_kept_until_its_word(node, harness):
    """LASTFM-WORKER-2: an opened page's lookups (lastfm.PAGE) reach the desk
    as a person's (X-Sautium-Ask), the background's as background; the node keeps
    an answer until the Worker's expires_at, a UTC midnight 30 days from its
    fetch day."""
    def classes() -> list:
        return httpx.get(harness.url + "/__harness/classes", timeout=10).json()

    before, began = len(classes()), _today()
    person = lastfm.LastFmService(lastfm.PAGE).get_artist_info("Slowdive", ("info",))
    background = lastfm.LastFmService(lastfm.BACKGROUND).get_artist_info("Ride", ("info",))
    assert classes()[before:] == ["person", "background"]
    assert {person["expires"]["info"], background["expires"]["info"]} <= _days_on(began, 30)


def test_a_node_whose_certificate_the_worker_does_not_trust_is_refused(node, harness, monkeypatch):
    key, pubkey = _key()
    cert = dict(harness.certify(pubkey), sig="00" * 64)
    monkeypatch.setattr(lastfm, "_identity", lambda: (cert, key.sign))
    asked = len(harness.calls("artist.getInfo"))
    with pytest.raises(lastfm.SourceRefused, match="unborn"):
        lastfm.LastFmService(lastfm.PERSON).get_artist_info("Slowdive", ("info",))
    assert len(harness.calls("artist.getInfo")) == asked
    assert api_cooldown.cooling_down("lastfm")


def test_a_spent_share_is_kept_until_the_time_the_worker_named(node, monkeypatch):
    """The Worker's refusal as the node reads it: what it spent, its share,
    and when it frees — here, when the key's 32 days end, the word's own
    renewal."""
    with _serve("--patch", json.dumps({LOOKUP: "lookup: { cap: 20_000, min: 2, max: 2, waitMs: 10_000 },"})) as small:
        key, pubkey = _key()
        cert = small.certify(pubkey)
        monkeypatch.setattr(lastfm, "WORKER_URL", small.url)
        monkeypatch.setattr(lastfm, "_identity", lambda: (cert, key.sign))
        svc, began = lastfm.LastFmService(lastfm.PERSON), _today()
        svc.get_artist_info("Lush", ("info",))
        svc.get_artist_info("Ride", ("info",))
        with pytest.raises(lastfm.BudgetSpent) as refused:
            svc.get_artist_info("Chapterhouse", ("info",))
        frees_at = refused.value.frees_at
        assert frees_at in _days_on(began, 32)
        assert [c["artist"] for c in small.calls("artist.getInfo")] == ["Lush", "Ride"]
    assert _rows(node, "SELECT spent, share, renews_at, frees_at FROM lastfm_shares WHERE lane = 'lookup'") == [
        (2, 2, frees_at, frees_at)]
    assert lastfm.budget_left(lastfm.PERSON) == 0 and lastfm.budget_left(lastfm.BACKGROUND) == 0
    assert lastfm.share() == {"spent": 2, "share": 2, "background_share": 1, "frees_at": frees_at.isoformat(),
                              "refusal": "share", "renews_at": frees_at.isoformat(), "moves_at": None,
                              "background_spent": True, "spent_all": True}


def test_a_node_whose_clock_is_off_signs_again_by_the_workers_time(node, harness, monkeypatch):
    """An hour ahead: the Worker refuses the request as out of its minute
    and names its own time; the node signs it again by that time — Last.fm
    asked once — and every request after."""
    monkeypatch.setattr(lastfm, "time", SimpleNamespace(time=lambda: time.time() + 3600,
                                                        monotonic=time.monotonic, sleep=time.sleep))
    asked = len(harness.calls("tag.getInfo"))
    svc = lastfm.LastFmService(lastfm.PERSON)
    assert svc.get_tag_info("shoegaze")["summary"].startswith("shoegaze is a genre")
    assert len(harness.calls("tag.getInfo")) == asked + 1
    assert -3602 < lastfm._skew < -3598
    assert svc.get_tag_info("slowcore")["summary"].startswith("slowcore is a genre")
    assert not api_cooldown.cooling_down("lastfm")


def test_the_nodes_own_identity_files_are_what_the_worker_takes(node, harness, tmp_path, monkeypatch):
    """No stand-in for the node's identity: its key and its birth
    certificate as the identity folder holds them, read by the backend's
    own readers (p2p_identity), are what the Worker admits."""
    import birth_authority
    import p2p_identity
    from config import settings
    key, pubkey = _key()
    (tmp_path / "node_ed25519.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (tmp_path / "node_info.json").write_text(json.dumps({
        "node_id": pubkey[:16], "public_key_hex": pubkey, "username": "vale",
        "invite_code": p2p_identity.make_invite_code("vale", bytes.fromhex(pubkey))}), encoding="utf-8")
    (tmp_path / "birth_certificate.json").write_text(json.dumps(harness.certify(pubkey)), encoding="utf-8")
    monkeypatch.setattr(settings, "p2p_identity_dir", str(tmp_path))
    monkeypatch.setattr(birth_authority, "TRUSTED_AUTHORITIES", [harness.authority_pub])
    monkeypatch.setattr(p2p_identity, "_served", (None, None))
    monkeypatch.setattr(lastfm, "_identity", _OWN_IDENTITY)
    p2p_identity.forget_cached()
    try:
        assert lastfm.available()
        assert lastfm.LastFmService(lastfm.PERSON).get_tag_info("dream pop")["summary"].startswith("dream pop")
    finally:
        p2p_identity.forget_cached()


# -- the history ------------------------------------------------------------------------

def test_the_walk_reads_the_workers_bound_and_counts_what_stays_on_lastfm(node, harness):
    """1,200 listens on the fake account, a bound of 400: the walk reads the
    newest 400 through the Worker's pages, unsigned, and the rest stay."""
    _connect(harness)
    harness.vars(HISTORY_BOUND="400")
    try:
        lastfm_history._run(USER.lower(), "connected")
    finally:
        harness.vars(HISTORY_BOUND=None)
    ((older_left, last_error),) = _rows(node, "SELECT older_left, last_error FROM lastfm_import")
    assert last_error is None and older_left == 800
    assert _rows(node, "SELECT count(*), count(DISTINCT played_at) FROM pending_scrobbles") == [(400, 400)]
    pages = harness.calls("user.getRecentTracks")
    assert pages and all("sk" not in p and "api_sig" not in p for p in pages)
    assert {p["user"] for p in pages} == {USER} and {p["limit"] for p in pages} == {"200"}
    assert _rows(node, "SELECT calls FROM lastfm_calls WHERE lane = 'history'") == [(len(pages),)]


# -- the scrobbles and the now-playing --------------------------------------------------

def test_the_outbox_and_the_now_playing_go_signed_for_the_connected_account(node, harness):
    _connect(harness)
    held = lastfm_auth.held()
    at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    for i in range(3):
        assert lastfm_scrobbles.queue(started_at=at + timedelta(minutes=4 * i), artist="Slowdive",
                                      title=f"Song {i}", album="Souvlaki" if i else None, duration=240.0)
    lastfm_scrobbles.flush()
    lastfm_scrobbles.drain()

    (batch,) = harness.calls("track.scrobble")[-1:]
    assert batch["sk"] == held["sk"] and "api_sig" in batch
    assert [batch[f"track[{i}]"] for i in range(3)] == ["Song 0", "Song 1", "Song 2"]
    assert batch["timestamp[0]"] == str(int(at.timestamp())) and "album[0]" not in batch
    assert batch["album[1]"] == "Souvlaki" and batch["duration[2]"] == "240"
    assert _rows(node, "SELECT count(*) FROM lastfm_outbox") == [(0,)]

    lastfm.now_playing(held, {"artist": "Slowdive", "track": "Alison", "duration": 240})
    (playing,) = harness.calls("track.updateNowPlaying")[-1:]
    assert playing["sk"] == held["sk"] and playing["track"] == "Alison" and playing["duration"] == "240"
    assert dict(_rows(node, "SELECT lane::text, calls FROM lastfm_calls")) == {"scrobble": 2, "nowplaying": 1}


def test_a_session_earned_by_another_key_is_refused_and_nothing_is_signed(node, harness, monkeypatch):
    _connect(harness)
    session = lastfm_auth.held()
    key, pubkey = _key()
    cert = harness.certify(pubkey)
    monkeypatch.setattr(lastfm, "_identity", lambda: (cert, key.sign))
    signed = len(harness.calls("track.scrobble"))
    with pytest.raises(lastfm.TicketRefused) as refused:
        lastfm.scrobble(session, [{"artist": "Slowdive", "track": "Alison",
                                   "timestamp": int(datetime.now(timezone.utc).timestamp()) - 600}])
    assert lastfm_auth.rejects_session(refused.value)
    assert len(harness.calls("track.scrobble")) == signed
