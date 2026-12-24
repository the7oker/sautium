"""The Last.fm authorization flow (backend/lastfm_auth.py): Last.fm's web
flow — the page names this node as the callback, the redirect is the
completion event, the nonce is the admission, the page's deadline an event
of its own. The page and the session are the network's Worker's
(LASTFM-WORKER-1): the node holds no key, and what it earns is the session
with the Worker's ticket for it. The Worker's two routes, the database, the
history walk, the scrobbles and the deadline's timer are stubbed — the page
and the exchange are one call each, the persistence one upsert per key."""

import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import auth_hmac
import lastfm
import lastfm_auth
import lastfm_history
import lastfm_scrobbles

ORIGIN = "http://127.0.0.1:18000"
_JAN_9 = datetime(2027, 1, 9, tzinfo=timezone.utc)
PHONE = "http://192.168.1.5:18000"


class FakeTimer:
    """The deadline, fired by the test instead of the clock."""
    armed: list = []

    def __init__(self, interval, function, args=()):
        self.interval, self.function, self.args = interval, function, args
        self.cancelled = False
        FakeTimer.armed.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.function(*self.args)


class FakeService:
    """The Worker's connection routes as lastfm.LastFmService asks them: the
    authorisation page for a callback (its key in it, not ours), and
    auth.getSession — a session and its ticket for every token, unless the
    token is refused (Last.fm's verdict) or the source stays silent."""
    refused: set = set()
    silent = 0                       # exchanges that get no answer
    during = None                    # runs inside the exchange
    unborn = False                   # no birth certificate: nothing can ask
    unreachable = False
    spent = None                     # the Worker's refusal of the exchange (BudgetSpent)
    held_back = None                 # the refusal its last word holds the connections by
    exchanged: list = []
    pages: list = []
    lanes: list = []

    def __init__(self, lane):
        FakeService.lanes.append(lane)

    def auth_url(self, callback):
        if FakeService.unborn:
            raise lastfm.Unborn("this node has no birth certificate yet")
        if FakeService.unreachable:
            raise lastfm.Unreachable("the Last.fm proxy cannot be reached (ConnectError)")
        FakeService.pages.append(callback)
        return "https://www.last.fm/api/auth/?" + urlencode({"api_key": "the-workers-key", "cb": callback})

    def auth_session(self, token):
        FakeService.exchanged.append(token)
        if FakeService.during:
            FakeService.during()
        if FakeService.spent:
            raise FakeService.spent
        if FakeService.silent:
            FakeService.silent -= 1
            raise lastfm.SourceUnavailable("Last.fm is offline")
        if token in FakeService.refused:
            raise lastfm.LastFmError(14, "Unauthorized Token - This token has not been authorized")
        return {"username": "listener", "sk": "sk-" + token, "ticket": "v1.ticket-" + token}


@pytest.fixture(autouse=True)
def flow(monkeypatch):
    """A fresh module: no flow, no session, the Worker, the database, the
    history walk, the scrobbles and the timer replaced, every wake counted."""
    persisted, wakes, walks = [], [], []
    FakeTimer.armed = []
    FakeService.refused, FakeService.silent, FakeService.during = set(), 0, None
    FakeService.unborn = FakeService.unreachable = False
    FakeService.spent = FakeService.held_back = None
    FakeService.exchanged, FakeService.pages, FakeService.lanes = [], [], []
    monkeypatch.setattr(lastfm, "LastFmService", FakeService)
    monkeypatch.setattr(lastfm, "held_back", lambda lane: FakeService.held_back if lane is lastfm.CONNECT else None)
    monkeypatch.setattr(lastfm_auth, "threading", SimpleNamespace(Timer=FakeTimer))
    monkeypatch.setattr(lastfm_auth, "_upsert", lambda key, value: persisted.append((key, value)))
    monkeypatch.setattr(lastfm_auth, "_notify", lambda: wakes.append(1))
    monkeypatch.setattr(lastfm_history, "start", walks.append)
    monkeypatch.setattr(lastfm_scrobbles, "connected", lambda: walks.append("scrobbles"))
    monkeypatch.setattr(auth_hmac, "host_allowed",
                        lambda host: host in ("127.0.0.1:18000", "192.168.1.5:18000"))
    monkeypatch.setattr(lastfm_auth, "_flow", None)
    monkeypatch.setattr(lastfm_auth, "_last_error", None)
    monkeypatch.setattr(lastfm_auth, "_account", {"username": None, "sk": None, "ticket": None})
    return persisted, wakes, walks


def _nonce() -> str:
    return lastfm_auth._flow.nonce


def test_start_opens_the_web_flow_with_this_node_as_the_callback():
    url = lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://www.last.fm/api/auth/"
    # Exactly the Worker's key and the callback: a `token` would make the
    # page the desktop flow, which ends on Last.fm's own page and never
    # redirects.
    assert parse_qs(parts.query) == {
        "api_key": ["the-workers-key"],
        "cb": ["http://127.0.0.1:18000/lastfm/auth/callback/" + nonce],
    }
    assert FakeService.pages == ["http://127.0.0.1:18000/lastfm/auth/callback/" + nonce]
    assert FakeService.lanes == [lastfm.CONNECT]
    assert len(nonce) >= 21          # 16 random bytes, urlsafe
    assert [t.interval for t in FakeTimer.armed] == [lastfm_auth.FLOW_TTL_SECONDS]
    assert FakeService.exchanged == []
    # The redirect cannot sign: the callback path is admitted unsigned, the
    # rest of the flow is not.
    assert auth_hmac._is_whitelisted(lastfm_auth.CALLBACK_PREFIX + nonce)
    assert not auth_hmac._is_whitelisted("/lastfm/auth/start")
    assert not auth_hmac._is_whitelisted("/lastfm/auth/status")
    # The page names the nonce: the starter's alone, never a reader's of /status
    assert lastfm_auth.status() == {
        "authorized": False, "username": "", "pending": True, "error": None}


def test_a_live_flow_is_handed_back_to_the_address_that_started_it():
    first = lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    assert lastfm_auth.start(ORIGIN) == first
    assert _nonce() == nonce and len(FakeTimer.armed) == 1
    assert len(FakeService.pages) == 1               # the Worker asked once


def test_a_node_with_no_account_is_told_to_create_it_first(monkeypatch):
    """Every request to the Worker is signed by the node's born key: a node
    with no birth certificate cannot ask for the page."""
    import p2p_identity
    monkeypatch.setattr(p2p_identity, "resolve_identity", lambda settings: None)
    FakeService.unborn = True
    with pytest.raises(lastfm_auth.FlowError, match="create it first"):
        lastfm_auth.start(ORIGIN)
    assert lastfm_auth._flow is None and FakeTimer.armed == []


def test_an_account_whose_certificate_is_on_its_way_is_told_to_wait_for_it(monkeypatch):
    """The account made, its key or its birth certificate not here yet (the
    key still being derived, the network's authority not reached): nothing
    to create — the words say it is on its way."""
    import p2p_identity
    monkeypatch.setattr(p2p_identity, "resolve_identity", lambda settings: {"username": "vale"})
    FakeService.unborn = True
    with pytest.raises(lastfm_auth.FlowError, match="still on its way to the network"):
        lastfm_auth.start(ORIGIN)
    assert lastfm_auth._flow is None


def test_a_worker_out_of_reach_opens_no_flow():
    FakeService.unreachable = True
    with pytest.raises(lastfm_auth.FlowError, match="cannot be reached now"):
        lastfm_auth.start(ORIGIN)
    assert lastfm_auth._flow is None and FakeTimer.armed == []


def test_another_address_gets_a_flow_of_its_own():
    # The launcher's page names 127.0.0.1: a phone handed it would be sent
    # back to itself once access is granted.
    lastfm_auth.start(ORIGIN)
    launcher = _nonce()
    url = lastfm_auth.start(PHONE)
    assert parse_qs(urlsplit(url).query)["cb"] == [
        "http://192.168.1.5:18000/lastfm/auth/callback/" + _nonce()]
    assert _nonce() != launcher
    assert FakeTimer.armed[0].cancelled and not FakeTimer.armed[1].cancelled
    # The newest flow wins: the launcher's page lands on "expired".
    with pytest.raises(lastfm_auth.FlowError, match="expired"):
        lastfm_auth.callback(launcher, "granted")
    assert lastfm_auth.callback(_nonce(), "granted") == "listener"


def test_the_deadline_ends_the_flow_and_wakes_the_clients(flow):
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    old = _nonce()

    FakeTimer.armed[0].fire()

    # The window waiting on the page hears that it can no longer finish.
    assert wakes == [1]
    status = lastfm_auth.status()
    assert status["pending"] is False and status["error"] == "The Last.fm page expired."
    with pytest.raises(lastfm_auth.FlowError, match="expired"):
        lastfm_auth.callback(old, "granted")
    lastfm_auth.start(ORIGIN)
    assert _nonce() != old and lastfm_auth.status()["error"] is None


@pytest.mark.parametrize("origin", [
    "http://evil.example",           # not one of this node's addresses
    "127.0.0.1:18000",               # no scheme
    "http://127.0.0.1:18000/profile", # a path, not an origin
    "ftp://127.0.0.1:18000",
    "",
])
def test_an_origin_that_is_not_this_node_is_refused(origin):
    with pytest.raises(lastfm_auth.FlowError):
        lastfm_auth.start(origin)
    assert lastfm_auth._flow is None


def test_the_callback_finishes_the_flow(flow):
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    nonce = _nonce()

    assert lastfm_auth.callback(nonce, "granted") == "listener"

    assert FakeService.exchanged == ["granted"]
    # In its own lane at the Worker (a spent scrobble share never keeps the
    # account from connecting), a person's patience here
    assert FakeService.lanes == [lastfm.CONNECT, lastfm.CONNECT]
    assert lastfm.CONNECT.worker == "connect" and lastfm.CONNECT.rank == 0
    assert persisted == [("lastfm.username", "listener"), ("lastfm.session_key", "sk-granted"),
                         ("lastfm.ticket", "v1.ticket-granted")]
    assert lastfm_auth.held() == {"username": "listener", "sk": "sk-granted", "ticket": "v1.ticket-granted"}
    assert lastfm_auth.status() == {
        "authorized": True, "username": "listener", "pending": False, "error": None}
    # the history's walk begins, and the scrobbles that waited go
    assert wakes == [1] and walks == ["connected", "scrobbles"]
    assert FakeTimer.armed[0].cancelled
    # One connection per flow: the same link a second time earns nothing.
    with pytest.raises(lastfm_auth.FlowError, match="expired"):
        lastfm_auth.callback(nonce, "granted")
    assert FakeService.exchanged == ["granted"]


def test_a_foreign_nonce_changes_nothing(flow):
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    with pytest.raises(lastfm_auth.FlowError, match="expired"):
        lastfm_auth.callback("not-the-nonce", "granted")
    with pytest.raises(lastfm_auth.FlowError, match="expired"):
        lastfm_auth.callback("é", "granted")            # the path is anyone's to type
    with pytest.raises(lastfm_auth.FlowError, match="without a token"):
        lastfm_auth.callback(nonce, "")
    assert FakeService.exchanged == [] and persisted == [] and wakes == [] and walks == []
    assert _nonce() == nonce and lastfm_auth.status()["pending"] is True


def test_a_second_callback_during_the_exchange_is_refused(flow):
    persisted, wakes, walks = flow
    url = lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    started_meanwhile = []

    def meanwhile():
        # A doubled redirect, and a start from the same address, while the
        # first callback is still talking to Last.fm.
        with pytest.raises(lastfm_auth.FlowError, match="already finishing"):
            lastfm_auth.callback(nonce, "granted")
        started_meanwhile.append(lastfm_auth.start(ORIGIN))
    FakeService.during = meanwhile

    assert lastfm_auth.callback(nonce, "granted") == "listener"

    assert started_meanwhile == [url] and len(FakeTimer.armed) == 1
    assert FakeService.exchanged == ["granted"] and wakes == [1]
    assert lastfm_auth.status()["pending"] is False


def test_another_address_mid_exchange_gets_its_own_flow(flow):
    # The launcher's flow is exchanging slowly and a phone taps Connect:
    # handed the launcher's page, the phone would be sent back to 127.0.0.1
    # — itself — should that exchange get no answer and the flow stay.
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    phone = []
    FakeService.during = lambda: phone.append(lastfm_auth.start(PHONE))
    FakeService.refused = {"granted"}

    with pytest.raises(lastfm_auth.FlowError, match="Unauthorized Token"):
        lastfm_auth.callback(nonce, "granted")

    assert parse_qs(urlsplit(phone[0]).query)["cb"] == [
        "http://192.168.1.5:18000/lastfm/auth/callback/" + _nonce()]
    # The launcher's refusal is not the phone's: its flow is still open.
    status = lastfm_auth.status()
    assert status["pending"] is True and lastfm_auth._flow.auth_url == phone[0]
    assert status["error"] is None


def test_last_fm_not_answering_keeps_the_flow_for_a_reload(flow):
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    FakeService.silent = 1

    with pytest.raises(lastfm_auth.FlowError, match="Reload this page"):
        lastfm_auth.callback(nonce, "granted")

    # The token Last.fm sent is still good: nothing ended, nobody was woken,
    # and the same redirect, reloaded, finishes the flow.
    assert _nonce() == nonce and lastfm_auth.status()["pending"] is True
    assert lastfm_auth.status()["error"] is None and wakes == [] and persisted == []
    assert lastfm_auth.callback(nonce, "granted") == "listener"
    assert FakeService.exchanged == ["granted", "granted"] and wakes == [1]


def test_a_spent_share_of_connections_ends_the_flow_and_names_when_it_frees(flow):
    """The connect lane's share, the Worker's word: nothing asked of
    Last.fm, and the token's hour ends long before the share frees."""
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    FakeService.spent = lastfm.BudgetSpent("spent", _JAN_9, own=True)
    with pytest.raises(lastfm_auth.FlowError, match="connect it again after 9 January"):
        lastfm_auth.callback(_nonce(), "granted")
    assert persisted == [] and walks == [] and wakes == [1]
    assert lastfm_auth.status()["pending"] is False
    assert "too often for now" in lastfm_auth.status()["error"]


def test_the_networks_connect_lane_full_is_said_as_the_networks_not_this_nodes(flow):
    lastfm_auth.start(ORIGIN)
    FakeService.spent = lastfm.BudgetSpent("spent", _JAN_9, own=False)
    with pytest.raises(lastfm_auth.FlowError) as raised:
        lastfm_auth.callback(_nonce(), "granted")
    assert str(raised.value) == ("Sautium's connections to Last.fm are used up across the network for now — "
                                 "connect it again after 9 January. Return to Sautium.")
    assert "too often" not in lastfm_auth.status()["error"]


@pytest.mark.parametrize("own, said", [(True, "This node has connected Last.fm too often for now"),
                                       (False, "Sautium's connections to Last.fm are used up across the network")])
def test_connections_the_last_word_holds_back_are_said_before_last_fms_page(flow, own, said):
    """The Worker's last word holds the connect lane: the button says so and
    when, instead of sending the person through Last.fm's page for a
    refusal at its end — and once it frees, the page opens."""
    persisted, wakes, walks = flow
    FakeService.held_back = lastfm.BudgetSpent("spent", _JAN_9, own=own)
    with pytest.raises(lastfm_auth.FlowError, match="connect it again after 9 January") as raised:
        lastfm_auth.start(ORIGIN)
    assert str(raised.value).startswith(said)
    assert FakeService.pages == [] and lastfm_auth.status()["pending"] is False and wakes == []
    FakeService.held_back = None
    assert lastfm_auth.start(ORIGIN).startswith("https://www.last.fm/api/auth/")


_WAIT = "Last.fm cannot be connected right now — connect it again "
_NETWORK = "Too many Last.fm connections came from your network today — connect it again "


@pytest.mark.parametrize("wait, day_left, said", [
    (3600, None, _WAIT + "in about an hour."), (1500, None, _WAIT + "in about 25 minutes."),
    (75, None, _WAIT + "in a minute."), (3600, 5 * 3600 + 60, _NETWORK + "in about 5 hours."),
    (1800, 1800, _NETWORK + "in about 30 minutes.")])
def test_a_connection_put_off_ends_the_flow_and_says_when_to_connect_again(flow, wait, day_left, said):
    """The Worker's connect lane has no turn for this exchange: a reload
    would hear the same, and Last.fm's token may not live as long — so the
    flow ends, the page and the sheet that waits both say when."""
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    day_ends = datetime.now(timezone.utc) + timedelta(seconds=day_left) if day_left else None
    FakeService.spent = lastfm.WorkerBusy(wait, day_ends)
    with pytest.raises(lastfm_auth.FlowError) as raised:
        lastfm_auth.callback(nonce, "granted")
    assert str(raised.value) == f"{said} Return to Sautium."
    assert lastfm_auth.status()["error"] == said and lastfm_auth.status()["pending"] is False
    assert persisted == [] and walks == [] and wakes == [1]


def test_a_connection_put_off_is_said_before_last_fms_page_while_the_wait_lasts(flow, monkeypatch):
    persisted, wakes, walks = flow

    def busy(self, callback):
        raise lastfm.WorkerBusy(3000)
    monkeypatch.setattr(FakeService, "auth_url", busy)
    with pytest.raises(lastfm_auth.FlowError) as raised:
        lastfm_auth.start(ORIGIN)
    assert str(raised.value) == _WAIT + "in about an hour."
    assert lastfm_auth.status()["pending"] is False and wakes == []


def test_a_refused_callback_token_ends_the_flow_and_says_why(flow):
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    FakeService.refused = {"granted"}

    with pytest.raises(lastfm_auth.FlowError, match="Unauthorized Token"):
        lastfm_auth.callback(nonce, "granted")

    assert persisted == [] and wakes == [1] and walks == []
    status = lastfm_auth.status()
    assert status["pending"] is False and "Unauthorized Token" in status["error"]
    assert FakeTimer.armed[0].cancelled
    # The next start mints a fresh flow and forgets the refusal.
    lastfm_auth.start(ORIGIN)
    assert _nonce() != nonce
    assert lastfm_auth.status()["error"] is None


def test_a_failure_of_our_own_ends_the_flow_loudly(flow, monkeypatch, caplog):
    persisted, wakes, walks = flow

    def gone(key, value):
        raise RuntimeError("the database is gone")
    monkeypatch.setattr(lastfm_auth, "_upsert", gone)
    lastfm_auth.start(ORIGIN)

    with caplog.at_level(logging.ERROR, logger="lastfm_auth"):
        with pytest.raises(lastfm_auth.FlowError, match="database is gone"):
            lastfm_auth.callback(_nonce(), "granted")

    # The waiting window hears the reason instead of waiting out the
    # deadline, and the log keeps the traceback.
    assert wakes == [1] and walks == []
    status = lastfm_auth.status()
    assert status["authorized"] is False and status["pending"] is False
    assert "database is gone" in status["error"]
    assert any(r.levelno == logging.ERROR and r.exc_info for r in caplog.records)


def test_the_deadline_does_not_undo_a_grant_mid_exchange(flow):
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    FakeService.during = FakeTimer.armed[0].fire

    assert lastfm_auth.callback(_nonce(), "granted") == "listener"

    status = lastfm_auth.status()
    assert status["authorized"] is True and status["error"] is None
    assert walks == ["connected", "scrobbles"]
    assert wakes == [1]                  # the outcome alone, no "expired" before it


def test_last_fm_silent_past_the_deadline_ends_the_flow_as_expired(flow):
    # "Reload this page" would land on a flow the deadline has ended.
    persisted, wakes, walks = flow
    lastfm_auth.start(ORIGIN)
    nonce = _nonce()
    FakeService.during = FakeTimer.armed[0].fire
    FakeService.silent = 1

    with pytest.raises(lastfm_auth.FlowError, match="expired"):
        lastfm_auth.callback(nonce, "granted")

    status = lastfm_auth.status()
    assert status["pending"] is False and status["error"] == "The Last.fm page expired."
    assert wakes == [1] and persisted == []


# -- the account the node holds -------------------------------------------------------

@pytest.mark.parametrize("rows, held, error", [
    ({"lastfm.username": "listener", "lastfm.session_key": "sk", "lastfm.ticket": "v1.t"}, True, None),
    # made with the key the releases shipped, before the Worker: its session
    # is no use to the Worker's key, and the node says so
    ({"lastfm.username": "listener", "lastfm.session_key": "sk"}, False, lastfm_auth._BEFORE_THE_WORKER),
    ({}, False, None),
], ids=["held", "before-the-worker", "never-connected"])
def test_the_account_is_held_with_the_workers_ticket_alone(monkeypatch, rows, held, error):
    import db_pool
    monkeypatch.setattr(db_pool, "db_query", lambda sql, params: [{"key": k, "value": v} for k, v in rows.items()])
    lastfm_auth.load_from_db()
    assert (lastfm_auth.held() is not None) is held
    assert lastfm_auth.username() == rows.get("lastfm.username")
    assert lastfm_auth.status()["error"] == error


def test_a_rejected_session_is_forgotten_and_its_account_kept(flow, monkeypatch):
    """Last.fm's error 9, or the Worker's refusal of the ticket: the session
    and its ticket go, here and in the rows; the account's name stays — its
    history and its waiting scrobbles are its own — and Profile offers to
    connect again."""
    import db_pool
    persisted, wakes, walks = flow
    deleted = []
    monkeypatch.setattr(db_pool, "db_execute", lambda sql, params: deleted.append(params))
    lastfm_auth.persist("listener", "sk", "v1.t")
    lastfm_auth.session_rejected()
    assert deleted == [(["lastfm.session_key", "lastfm.ticket"],)]
    assert lastfm_auth.held() is None and lastfm_auth.username() == "listener"
    assert "connect it again" in lastfm_auth.status()["error"] and wakes == [1]
    assert lastfm_auth.rejects_session(lastfm.LastFmError(9, "Invalid session key"))
    assert lastfm_auth.rejects_session(lastfm.TicketRefused("not this node's ticket"))
    assert not lastfm_auth.rejects_session(lastfm.LastFmError(14, "Unauthorized Token"))


# -- the launcher asks for no Last.fm (B-550) ---------------------------------------------

def test_a_connection_has_the_guidance_trail_computed_again(monkeypatch):
    """The trail that led to Profile's block reads the account: the callback
    says it once the account is kept, whatever the history walk says."""
    from routers import settings as settings_router
    held = []
    monkeypatch.setattr(settings_router, "notify_library_subscribers",
                        lambda: held.append(lastfm_auth.username()))
    lastfm_auth.start(ORIGIN)
    assert held == []
    lastfm_auth.callback(_nonce(), "granted")
    assert held == ["listener"]


def _launcher_source(name: str) -> str:
    return (Path(__file__).resolve().parent.parent / "desktop" / name).read_text(encoding="utf-8")


def test_the_setup_has_five_steps_and_none_is_last_fm():
    """Read out of desktop/wizard.py's source: tkinter is not in the suite's
    image (tests/test_wizard_layout.py builds the steps where it is)."""
    import ast
    source = _launcher_source("wizard.py")
    [cls] = [n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == "SetupWizard"]
    methods = {f.name: f for f in cls.body if isinstance(f, ast.FunctionDef)}
    [steps] = [n.value for n in ast.walk(methods["__init__"]) if isinstance(n, ast.Assign)
               and ast.unparse(n.targets[0]) == "self.steps"]
    assert [ast.unparse(e) for e in steps.elts] == [
        "self._step_welcome", "self._step_account", "self._step_provider", "self._step_catalog",
        "self._step_summary"]
    assert {name for name in methods if name.startswith("_step_")} == {
        ast.unparse(e).removeprefix("self.") for e in steps.elts} | {"_step_name"}
    # the save names no step that is gone, and nothing of the setup asks for the account
    named = {n.value for n in ast.walk(methods["_validate_step"]) if isinstance(n, ast.Constant)
             and isinstance(n.value, str) and n.value.startswith("_step_")}
    assert named <= set(methods)
    for name in ("wizard.py", "launcher.py", "api_client.py"):
        assert not any(word in _launcher_source(name) for word in ("pending_auth", "/lastfm/auth", '"lastfm"')), name


def test_a_request_the_old_setup_left_goes_from_config_json(tmp_path, monkeypatch):
    """An install whose setup asked for Last.fm before 2026-12-22 and never
    got its page: the request, and the name the old dialog kept, are read by
    nothing now — they leave the file at the next load, everything else as it
    was, and the guidance trail is what reaches the person."""
    import json
    from desktop import config_manager
    path = tmp_path / "config.json"
    kept = {"postgres_password": "pw", "provider": "none", "first_run_complete": True,
            "p2p": {"listen_port": 20123, "docker_ports": [8801]}}
    path.write_text(json.dumps({**kept, "lastfm": {"username": None, "pending_auth": True}}), encoding="utf-8")
    monkeypatch.setattr(config_manager, "get_config_path", lambda: path)
    config = config_manager.load_config()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    for said in (config, on_disk):
        assert "lastfm" not in said and said["first_run_complete"] is True
        assert said["postgres_password"] == "pw" and said["p2p"]["listen_port"] == 20123
    written = path.stat().st_mtime_ns
    assert config_manager.load_config() == config and path.stat().st_mtime_ns == written       # once
