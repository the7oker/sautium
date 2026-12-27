"""An account whose password was lost before its key was made (B-702) is
begun anew by the setup code, and the library stays. Only while that key has
never existed, read from the identity folder: `pubkey` null in account.json
and no key beside it. The two acts, a key laid beside its account and an
account put in another's place, are one step each under one lock; whichever
is second is refused, shown here by delays forced into both. On a real
database, with the real worker (desktop/identity_birth) held at the
derivation; throwaway identities only."""

import asyncio
import json
import select
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
psycopg2_pool = pytest.importorskip("psycopg2.pool")
pytest.importorskip("fastapi")
pytest.importorskip("nacl")

import db_pool  # noqa: E402
import device_auth  # noqa: E402
import p2p_identity  # noqa: E402
from config import settings  # noqa: E402
from desktop import identity_birth  # noqa: E402
from desktop import node_identity as ni  # noqa: E402
from routers import auth  # noqa: E402
from routers import p2p as p2p_router  # noqa: E402

LOST = "tangerine volcano quiet"
FOUND = "lanterns amber ford seven"


def _pubkey(username, password):
    return ni.public_hex(ni.key_from_seed(REAL_DERIVE(username, password)))


REAL_DERIVE = ni.derive_seed


class Held:
    """The derivation, held at its start until the test lets the pair's go;
    how many ran at once."""

    def __init__(self):
        self.gates = {}
        self.begun = {}
        self.ended = []
        self.now, self.most = 0, 0
        self.over = False
        self._lock = threading.Lock()

    def _event(self, table, password):
        with self._lock:
            event = table.setdefault(password, threading.Event())
            if self.over and table is self.gates:
                event.set()
            return event

    def let_all(self):
        """The test is over: whatever still runs, or begins now, ends."""
        with self._lock:
            self.over = True
        for password in list(self.gates):
            self.let(password)

    def let(self, password):
        self._event(self.gates, password).set()

    def running(self, password):
        assert self._event(self.begun, password).wait(20), "the derivation never began"

    def __call__(self, username, password):
        with self._lock:
            self.now += 1
            self.most = max(self.most, self.now)
        self._event(self.begun, password).set()
        try:
            assert self._event(self.gates, password).wait(20), "nobody let the derivation go"
            return REAL_DERIVE(username, password)
        finally:
            with self._lock:
                self.now -= 1
            self.ended.append(password)


@pytest.fixture
def node(scratch_dsn, tmp_path, monkeypatch):
    """A Docker node with a library and no account, its setup code written;
    `start()` is its next start on the same folder and database."""
    pool = psycopg2_pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    folder = tmp_path / "node_identity"
    folder.mkdir()
    url = urlparse(scratch_dsn)
    for key, value in dict(p2p_identity_dir=str(folder), p2p_listen_port=0, sautium_master=False,
                           postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings")
        cur.execute("TRUNCATE tracks CASCADE")
        cur.execute("INSERT INTO tracks (id, title) VALUES (gen_random_uuid(), 'kept') RETURNING id")
        track = cur.fetchone()[0]
        cur.execute("INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds) "
                    "VALUES (%s, 'AQAAkept', 240)", (track,))
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('ui.language', '\"uk\"')")
    monkeypatch.setattr(auth, "_secret", lambda: b"node secret")
    held = Held()
    monkeypatch.setattr(ni, "derive_seed", held)
    arrived, heard = [], []
    monkeypatch.setattr(device_auth, "_key_arrived", lambda pubkey: (p2p_identity.forget_cached(),
                                                                     arrived.append(pubkey)))
    monkeypatch.setattr(device_auth, "_grant_listeners", [lambda: heard.append(device_auth._account_id())])

    def start():
        p2p_identity.forget_cached()
        for name, value in dict(_birth=identity_birth.Birth(), _held=None, _account_id_cache=None,
                                _epoch_cache=None, _setup_code=None, _identity_missing=False,
                                _create_lock=asyncio.Lock()).items():
            monkeypatch.setattr(device_auth, name, value)
        for name in ("login", "signed", "setup"):
            monkeypatch.setitem(device_auth._doors, name, {"failures": 0, "shut_until": 0.0, "in_flight": 0})
        device_auth.record_identity_state()
        device_auth.say_key_at_start()
        device_auth.prepare_setup()
        return device_auth._setup_code
    start()

    def library():
        with conn.cursor() as cur:
            cur.execute("SELECT t.title, s.chromaprint, (SELECT value FROM user_settings WHERE key = "
                        "'ui.language') FROM tracks t JOIN analysis_sources s ON s.track_id = t.id")
            return cur.fetchall()

    def account():
        return ni.read_account(folder)
    yield SimpleNamespace(folder=folder, conn=conn, held=held, arrived=arrived, heard=heard, start=start,
                          library=library, account=account, code_file=folder / device_auth.SETUP_CODE_FILE)
    held.let_all()
    thread = device_auth._birth._thread
    if thread is not None:
        thread.join(20)
    p2p_identity.forget_cached()
    conn.close()
    pool.closeall()


@pytest.fixture
def web(node):
    """The setup's route as a browser reaches it: `web(username, password,
    **form)` -> (status, the opened answer or the refusal's detail); `anew`
    True names the account the node holds, as a form opened now does.
    `web.sealed(path, body)` is any other boxed door."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import base64

    from nacl.public import Box, PrivateKey, PublicKey
    app = FastAPI()
    app.include_router(auth.router)
    with TestClient(app) as client:
        def create(username, password, code=None, **form):
            if form.get("anew") is True:
                form["anew"] = device_auth.begin_anew_of()
            return sealed("/api/auth/create-account", {
                "username": username, "password": password,
                "setup_code": device_auth._setup_code if code is None else code, **form})

        def sealed(path, body):
            hs = client.get("/api/auth/handshake").json()
            mine = PrivateKey.generate()
            box = Box(mine, PublicKey(base64.b64decode(hs["eph"])))
            sealed = box.encrypt(json.dumps(body).encode())
            b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
            r = client.post(path, json={
                "eph": hs["eph"], "client": b64(bytes(mine.public_key)), "nonce": b64(sealed.nonce),
                "box": b64(sealed.ciphertext)})
            body = r.json()
            if r.status_code != 200:
                return r.status_code, body["detail"]
            opened = box.decrypt(base64.b64decode(body["box"]), base64.b64decode(body["nonce"]))
            return 200, json.loads(opened.rstrip(b"\0 ").decode())
        create.status = lambda: client.get("/api/auth/status").json()
        create.client = client
        create.sealed = sealed
        yield create


def _ended(node):
    """The worker's own end, waited for: its thread's."""
    device_auth._birth._thread.join(20)
    assert not device_auth._birth._thread.is_alive()


def test_a_password_lost_while_the_key_is_made_costs_the_account_alone(node, web):
    """The library stays; the name, the password, the key being made and the
    paired browsers go; the code that began it dies with the new key."""
    library = node.library()
    code = device_auth._setup_code
    status, first = web("first", LOST)
    assert status == 200 and first["key"] == "deriving"
    node.held.running(LOST)
    assert web.status()["begin_anew"] == "code" and web.status()["onboarding"] is False
    old = node.account()
    # The same code, still on the machine; without the word for it an account is never replaced
    assert node.code_file.read_text().strip() == code
    assert web("second", FOUND)[0] == 409 and web("second", FOUND, code="AAAA-AAAA", anew=True)[0] == 403
    assert node.account() == old and web.status()["username"] == "first"
    status, second = web("second", FOUND, anew=True)
    assert status == 200 and second["key"] == "deriving"
    new = node.account()
    assert new["username"] == "second" and new["account_id"] != old["account_id"] and new["pubkey"] is None
    assert second["token"] != first["token"] == device_auth.token_of(b"node secret", (0, old["account_id"]))
    assert device_auth.current_token(b"node secret") == second["token"]
    assert node.heard[-1] == new["account_id"]             # the browsers' streams hear it at once
    node.held.let(LOST)                                    # the old derivation ends, for nobody
    node.held.let(FOUND)
    _ended(node)
    assert node.held.ended == [LOST, FOUND] and node.held.most == 1
    assert ni.pubkey_on_disk(node.folder) == _pubkey("second", FOUND) == node.account()["pubkey"]
    assert node.arrived == [_pubkey("second", FOUND)] and node.library() == library
    assert not node.code_file.exists() and web.status()["begin_anew"] is None
    status, why = web("third", FOUND, code=code, anew=True)
    assert status == 409 and "was finished" in why and node.account()["username"] == "second"


def _identity_said(node):
    """The identity line's state as the pages and the console setup are sent
    it, and whether they were told since the last ask: notifications come in
    the order of their commits, so what was sent before the mark is here when
    the mark is."""
    from routers.settings import identity_event
    with node.conn.cursor() as cur:
        cur.execute("LISTEN said_mark")
        cur.execute("NOTIFY said_mark")
    told = []
    while True:
        told += [n.channel for n in node.conn.notifies]
        node.conn.notifies.clear()
        if "said_mark" in told:
            return identity_event()["status"], "sautium_identity" in told
        assert select.select([node.conn], [], [], 20)[0], "the mark never came"
        node.conn.poll()


def test_the_keys_end_is_said_where_no_worker_says_anything(node, web, monkeypatch):
    """With P2P off no identity worker starts, and one whose certificate
    service is out of reach publishes nothing: "deriving" stood for ever, the
    page's line on it, and the setup waited for an end nobody said. The
    landing says it, and never over a state of the worker's."""
    with node.conn.cursor() as cur:
        cur.execute("LISTEN sautium_identity")
        web("first", LOST)
        node.held.running(LOST)
        assert _identity_said(node) == ("deriving", True)
        node.held.let(LOST)
        _ended(node)
        assert _identity_said(node) == ("made", True)
        for left in ("deriving", "another_identity"):      # a stop between the landing and its word
            cur.execute("UPDATE user_settings SET value = %s WHERE key = 'p2p.identity'", (json.dumps({"status": left}),))
            node.start()
            assert _identity_said(node) == ("made", True)
        for said in ("mining", "ready", "needs_email", "made"):
            cur.execute("UPDATE user_settings SET value = %s WHERE key = 'p2p.identity'", (json.dumps({"status": said}),))
            node.start()
            assert _identity_said(node) == (said, False)


def test_a_key_cut_short_by_a_restart_and_its_password_lost(node, web, caplog):
    """The start says it in the log, with a code; the password still makes
    the key, and the code begins the account anew while it does."""
    web("first", LOST)
    node.held.running(LOST)
    before = device_auth._setup_code
    with caplog.at_level("WARNING", logger="device_auth"):
        code = node.start()                                # the thread of the run before is the process's that died
    assert code and code != before and node.code_file.read_text().strip() == code
    assert "Password lost? Start over on the sign-in page: the setup code is " + code in caplog.text
    assert device_auth.key_state() == "interrupted" and web.status()["begin_anew"] == "code"
    assert web("second", FOUND, anew=True)[0] == 200
    node.held.let(FOUND)
    _ended(node)
    assert ni.pubkey_on_disk(node.folder) == _pubkey("second", FOUND)


def test_a_key_that_lands_while_the_person_begins_anew_stands(node, web, monkeypatch):
    """The key's end between the code's check and the new account's place:
    the account whose key exists stands, its browsers signed in."""
    _status, first = web("first", LOST)
    node.held.running(LOST)
    real = ni.new_account

    def slow(*a, **kw):
        made = real(*a, **kw)
        node.held.let(LOST)                                # the new password is hashed; the old key lands meanwhile
        _ended(node)
        return made
    monkeypatch.setattr(ni, "new_account", slow)
    status, why = web("second", FOUND, anew=True)
    assert status == 409 and "was finished" in why
    assert node.account()["username"] == "first" and node.account()["pubkey"] == _pubkey("first", LOST)
    assert device_auth.current_token(b"node secret") == first["token"]
    assert ni.pubkey_on_disk(node.folder) == _pubkey("first", LOST) and FOUND not in node.held.begun


def test_an_account_begun_anew_as_its_key_is_about_to_be_laid_keeps_that_key_out(node, web, monkeypatch, caplog):
    """The other order: the seed is made, nothing dropped it yet, and the
    account goes before the key is laid."""
    web("first", LOST)
    node.held.running(LOST)
    real, about, go = device_auth._place_key, threading.Event(), threading.Event()

    def late(d, key, account):
        if account["username"] == "first":
            about.set()
            assert go.wait(20)
        return real(d, key, account)
    monkeypatch.setattr(device_auth, "_place_key", late)
    node.held.let(LOST)
    assert about.wait(20)
    assert web("second", FOUND, anew=True)[0] == 200
    assert not (node.folder / "node_ed25519.key").exists()
    with caplog.at_level("INFO", logger="device_auth"):
        go.set()
        node.held.let(FOUND)
        _ended(node)
    assert device_auth.BEGUN_ANEW in caplog.text and node.account()["username"] == "second"
    assert ni.pubkey_on_disk(node.folder) == _pubkey("second", FOUND) and node.arrived == [_pubkey("second", FOUND)]


def test_no_account_takes_the_place_of_one_whose_key_is_being_laid(tmp_path, monkeypatch):
    """Inside the placement: the other act waits for its end, and is refused."""
    first, second = (ni.new_account(name, LOST, source="form") for name in ("first", "second"))
    ni.write_account(tmp_path, first)
    real, met, waited = ni.place_key, [], []

    def other():
        try:
            ni.begin_account_anew(tmp_path, second, first["account_id"])
            met.append("replaced")
        except ni.KeyExists:
            met.append("refused")
    thread = threading.Thread(target=other)

    def slow(*a, **kw):
        thread.start()
        time.sleep(0.3)                                    # the delay forced: long enough to act, had it been able to
        waited.append(list(met))
        return real(*a, **kw)
    monkeypatch.setattr(ni, "place_key", slow)
    ni.place_account_key(tmp_path, ni.key_from_seed(b"1" * 32), first)
    thread.join(20)
    assert waited == [[]] and met == ["refused"]
    assert ni.read_account(tmp_path)["username"] == "first"


class Cut(BaseException):
    """The process gone at this point: nothing of its own runs after it."""


def test_a_stop_between_the_accounts_pubkey_and_its_key_is_a_key_that_was_made(node, monkeypatch):
    """The price of writing `pubkey` first: such an account is not begun anew
    without its password, and its password lays the same key."""
    account = ni.new_account("first", LOST, source="form")
    ni.write_account(node.folder, account)
    real = ni.place_key

    def cut(*a, **kw):
        raise Cut()
    monkeypatch.setattr(ni, "place_key", cut)
    pubkey = _pubkey("first", LOST)
    with pytest.raises(Cut):
        ni.place_account_key(node.folder, ni.key_from_seed(REAL_DERIVE("first", LOST)), account)
    monkeypatch.setattr(ni, "place_key", real)
    assert node.account()["pubkey"] == pubkey and not (node.folder / "node_ed25519.key").exists()
    assert ni.key_never_existed(node.folder) is False
    assert node.start() is None and not node.code_file.exists() and device_auth.begin_anew_at() is None
    with pytest.raises(ni.KeyExists):
        asyncio.run(device_auth.create_account("second", FOUND, "", anew=device_auth.begin_anew_of()))
    assert device_auth.key_state() == "interrupted"
    node.held.let(LOST)
    assert asyncio.run(device_auth.password_tried(LOST)) is True
    _ended(node)
    assert ni.pubkey_on_disk(node.folder) == pubkey == node.account()["pubkey"]


def test_a_placement_that_fails_leaves_the_account_as_it_was(tmp_path, monkeypatch):
    account = ni.new_account("first", LOST, source="form")
    ni.write_account(tmp_path, account)

    def full(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(ni, "_link_exclusive", full)
    with pytest.raises(OSError):
        ni.place_account_key(tmp_path, ni.key_from_seed(b"1" * 32), account)
    assert ni.read_account(tmp_path) == account and ni.key_never_existed(tmp_path)


def test_a_key_an_earlier_version_laid_and_never_wrote_down_is_a_key(node):
    """Before 2026-12-27 `pubkey` came after the key: a node cut there holds
    its key and an account that does not say so. The key decides, and the
    next start writes it down: the key's file lost later is a key lost."""
    account = ni.new_account("first", LOST, source="form")
    ni.write_account(node.folder, account)
    ni.place_key(node.folder, ni.key_from_seed(b"1" * 32).private_bytes(
        ni.serialization.Encoding.PEM, ni.serialization.PrivateFormat.PKCS8, ni.serialization.NoEncryption()))
    assert node.account()["pubkey"] is None and ni.key_never_existed(node.folder) is False
    assert node.start() is None and device_auth.begin_anew_at() is None
    with pytest.raises(ni.KeyExists):
        asyncio.run(device_auth.create_account("second", FOUND, "", anew=device_auth.begin_anew_of()))
    written = {**account, "pubkey": ni.pubkey_on_disk(node.folder)}
    assert node.account() == written
    (node.folder / "node_ed25519.key").unlink()
    assert node.start() is None and device_auth.begin_anew_at() is None and node.account() == written


def test_a_key_made_and_lost_is_not_begun_anew(node):
    ni.write_account(node.folder, {**ni.new_account("first", LOST, source="form"), "pubkey": "ab" * 32})
    assert node.start() is None and device_auth.begin_anew_at() is None
    with pytest.raises(ni.KeyExists):
        asyncio.run(device_auth.create_account("second", FOUND, "", anew=device_auth.begin_anew_of()))


def test_a_full_disk_after_the_key_was_laid_leaves_the_account_beside_it(node, web, monkeypatch):
    """Its file gone, the next start held a key with no name, no password
    door and no way to begin anew."""
    def full(*a):
        raise OSError(28, "No space left on device")
    web("first", LOST)
    real = ni.write_info
    monkeypatch.setattr(ni, "write_info", full)
    node.held.let(LOST)
    _ended(node)
    monkeypatch.setattr(ni, "write_info", real)
    assert ni.pubkey_on_disk(node.folder) == _pubkey("first", LOST) == node.account()["pubkey"]
    node.start()
    status = web.status()
    assert status["key"] == "ready" and status["username"] == "first" and status["password_login"]
    assert json.loads((node.folder / "node_info.json").read_text())["username"] == "first"


def test_a_full_disk_costs_a_first_account_and_never_one_that_had_a_key(node, web, monkeypatch):
    """The key's file was lost and its password typed: a disk too full for
    the key took the account, and the next one was made by the code alone."""
    def full(*a, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(ni, "place_key", full)
    web("first", LOST)
    node.held.let(LOST)
    _ended(node)
    assert node.account() is None and web.status()["onboarding"] is True      # nothing was ever signed: set up again
    had = {**ni.new_account("first", LOST, source="form"), "pubkey": _pubkey("first", LOST)}
    ni.write_account(node.folder, had)
    node.start()
    assert asyncio.run(device_auth.password_tried(LOST)) is True
    _ended(node)
    assert node.account() == had and device_auth.key_state() == "interrupted"
    assert _identity_said(node)[0] == "interrupted"
    assert node.start() is None and web.status()["begin_anew"] is None


def test_no_to_another_identity_leaves_an_account_that_had_a_key(node, web):
    """Taken back, it would be replaced by the code alone."""
    had = {**ni.new_account("first", LOST, source="form"), "pubkey": _pubkey("first", LOST)}
    device_auth._record_signing_key(_pubkey("owner", FOUND))
    ni.write_account(node.folder, had)
    node.start()
    node.held.let(LOST)
    assert asyncio.run(device_auth.password_tried(LOST)) is True
    _ended(node)
    assert device_auth.key_state() == "another_identity"
    assert asyncio.run(device_auth.decide_new_identity(False)) == {"key": "interrupted"}
    assert node.account() == had and _identity_said(node)[0] == "interrupted"


def _in_the_middle_of_a_sign_in(web, monkeypatch, act):
    """A sign-in with LOST, its password found right, answered after `act`."""
    met = []
    monkeypatch.setattr(device_auth, "told_once", lambda password: met.append(act()))
    status, answer = web.sealed("/api/auth/login", {"password": LOST})
    assert status == 200 and len(met) == 1
    return answer["token"]


def test_a_sign_in_to_the_account_before_gives_no_token_of_the_new_one(node, web, monkeypatch):
    """Whoever knows the lost password and signs in as the account is
    started over was signed in to the new account."""
    _status, first = web("first", LOST)
    second = ni.new_account("second", FOUND, source="form")
    token = _in_the_middle_of_a_sign_in(web, monkeypatch, lambda: device_auth._replace_account(
        node.account()["account_id"], node.folder, second))
    assert token == first["token"] != device_auth.current_token(b"node secret")


def test_a_sign_in_with_the_password_before_gives_no_token_of_its_change(node, web, monkeypatch):
    _status, first = web("first", LOST)
    node.held.let(LOST)
    _ended(node)

    async def ended_browsers(_pubkey):                     # its first act; the rest restarts what speaks for the node
        await db_pool.in_grant_lane(device_auth.bump_epoch)
    monkeypatch.setattr(device_auth, "_after_rotation", ended_browsers)
    token = _in_the_middle_of_a_sign_in(web, monkeypatch, lambda: asyncio.run_coroutine_threadsafe(
        device_auth.rotate_identity("first", "", LOST), device_auth._loop).result(20))
    assert ni.pubkey_on_disk(node.folder) != _pubkey("first", LOST)
    assert token == first["token"] != device_auth.current_token(b"node secret")


def test_a_second_tab_replaces_only_the_account_it_was_opened_on(node, web):
    """Both forms were opened on "first", and the code is one: the second
    took the account the first had just made."""
    from desktop import setup_words
    web("first", LOST)
    opened_on = web.status()["begin_anew_of"]
    assert web("second", FOUND, anew=opened_on)[0] == 200
    second = node.account()
    assert web("third", LOST, anew=opened_on) == (409, setup_words.ANEW_MEANWHILE)
    assert node.account() == second and web.status()["begin_anew_of"] not in (None, opened_on)
    assert second["account_id"] not in json.dumps(web.status())
    device_auth._undo_account(second, "another_identity")
    assert web("third", LOST, anew=opened_on) == (409, setup_words.ANEW_TAKEN_BACK)
    assert node.account() is None


def test_a_sign_in_checked_against_the_account_before_makes_no_key_for_the_new_one(node, web):
    """Its password was right a moment ago; the account is another by now."""
    web("first", LOST)
    before = node.account()
    node.start()
    assert web("second", "", anew=True)[0] == 200          # with no password: its random key at once
    assert device_auth.key_state() == "ready"
    for name in ("node_ed25519.key", "node_info.json"):
        (node.folder / name).unlink()                      # … and lost, so that a key could be made
    p2p_identity.forget_cached()
    assert asyncio.run(device_auth.resume_birth(LOST, before)) is False
    assert device_auth._birth.state() is None


def test_the_records_of_a_lost_identity_are_asked_about_all_the_same(node, web):
    """The folder was lost and the database kept: beginning anew takes back
    the unfinished account alone, and another identity is still the owner's
    question."""
    lost = _pubkey("owner", LOST)
    device_auth._record_signing_key(lost)
    node.start()
    assert web.status()["identity_missing"] is True
    typo = "tangerine volcano quite"
    web("owner", typo)
    node.held.let(typo)
    _ended(node)
    assert device_auth.key_state() == "another_identity"
    status = web.status()
    assert status["begin_anew"] == "code" and status["identity_missing"] is True
    assert web("owner", LOST, anew=True)[0] == 200
    with pytest.raises(device_auth.NothingHeld):           # the typo's key went with its account
        asyncio.run(device_auth.decide_new_identity(True))
    node.held.let(LOST)
    _ended(node)
    assert ni.pubkey_on_disk(node.folder) == lost


def test_wrong_guesses_at_the_lost_password_do_not_shut_the_new_ones_door(node, web):
    web("first", LOST)
    device_auth._doors["login"].update(failures=9, shut_until=time.time() + 500)
    assert web("second", FOUND, anew=True)[0] == 200
    assert asyncio.run(device_auth.password_tried(FOUND)) is True


def test_wrong_codes_shut_the_same_door_as_at_a_first_run(node, web):
    web("first", LOST)
    for _ in range(device_auth.LOGIN_FREE_FAILURES + 1):
        assert web("second", FOUND, code="AAAA-AAAA", anew=True)[0] == 403
    assert web("second", FOUND, anew=True)[0] == 429 and node.account()["username"] == "first"


def test_a_launchers_node_is_begun_anew_in_its_window_alone(node, web, monkeypatch):
    """One process makes a node's key: a launcher's backend writes no code
    for an unfinished account, and its route replaces none."""
    ni.write_account(node.folder, ni.new_account("first", LOST, source="wizard"))
    monkeypatch.setattr(settings, "p2p_listen_port", 19000)
    assert node.start() is None and not node.code_file.exists()
    assert web.status()["begin_anew"] == "window"
    assert web("second", FOUND, code="AAAA-AAAA", anew=True) == (409, "account already exists")
    assert node.account()["username"] == "first"


def test_the_code_goes_into_no_report_and_no_kept_log(node, web, caplog):
    """The log's line that now lives as long as the unfinished account is
    scrubbed as the first run's is, wherever the machine's agent copies it."""
    from scripts import host_agent
    web("first", LOST)
    with caplog.at_level("WARNING", logger="device_auth"):
        code = node.start()
    [line] = [r.getMessage() for r in caplog.records if code in r.getMessage()]
    assert code not in host_agent._scrub(line) and host_agent.SCRUBBED in host_agent._scrub(line)
    assert code not in json.dumps(web.status())


def test_a_launchers_backend_follows_the_account_its_window_began_anew(node, monkeypatch):
    """At the launcher's word (NOTIFY sautium_identity_born) the browsers of
    the account before are signed out, not at the backend's next start."""
    ni.write_account(node.folder, ni.new_account("first", LOST, source="wizard"))
    monkeypatch.setattr(settings, "p2p_listen_port", 19000)
    node.start()
    old = device_auth.current_token(b"node secret")
    heard = threading.Event()
    monkeypatch.setattr(device_auth, "_grant_listeners", [heard.set])
    arrived = threading.Event()
    monkeypatch.setattr(device_auth, "_key_arrived", lambda pubkey: arrived.set())
    monkeypatch.setattr(device_auth, "_followed", None)
    second = ni.new_account("second", FOUND, source="wizard")

    async def scene():
        device_auth.start_born_listener()
        try:
            ni.begin_account_anew(node.folder, second, node.account()["account_id"])
            with node.conn.cursor() as cur:
                cur.execute("NOTIFY sautium_identity_born")
            assert await asyncio.to_thread(heard.wait, 20)
            with node.conn.cursor() as cur:                # its key, laid by the launcher: the page's rows go
                key = ni.key_from_seed(REAL_DERIVE("second", FOUND))
                ni.place_account_key(node.folder, key, second)
                cur.execute("LISTEN sautium_identity; NOTIFY sautium_identity_born")
            assert await asyncio.to_thread(arrived.wait, 20)
            assert _identity_said(node) == ("made", True)
        finally:
            await asyncio.to_thread(device_auth.stop_born_listener)
    asyncio.run(scene())
    assert device_auth.current_token(b"node secret") != old
    assert device_auth.current_token(b"node secret") == device_auth.token_of(b"node secret", (0, second["account_id"]))
