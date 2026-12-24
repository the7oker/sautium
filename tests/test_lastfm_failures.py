"""What an answer of the network's Last.fm Worker means to the node
(backend/lastfm._ask_worker, LASTFM-WORKER-1) — each its own handling — and
the drain rule that depends on them (backend/background_enrichment.py):

  - a 200: Last.fm's data, or its verdict on what was asked (LastFmError);
  - Last.fm's own failure (the Worker's 502), or an answer lost after the
    request left: retried once, then SourceUnavailable, nothing armed;
  - no connection opened: retried once, then Unreachable, the cooldown
    armed for its first window, never escalated;
  - the Worker's word to come back later (429): waited out within the
    lane's patience, else WorkerBusy;
  - the node's share or the network's spent: BudgetSpent, with when it frees;
  - a stop, or a refusal of this node: SourceRefused, the cooldown armed;
  - the session's ticket refused: TicketRefused;
  - a request the Worker holds malformed: our own bug, RuntimeError.

And the envelope: the request's text, signed by the node's key with its
path, its second and a nonce, as the Worker reads it. Pure logic: the road
is scripted at its door (`_send`), the share and the statistics recorded,
the cooldown's arm and clear recorded; no network, no database, no wall
time."""

import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import background_enrichment as loop
import lastfm


class _Clock:
    """`lastfm.time` for a test: a sleep moves the clock and is noted."""

    def __init__(self):
        self.now = 1_000.0
        self.slept = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_800_000_000.0 + self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def road(monkeypatch):
    """The Worker's answers, scripted in `answers` — (status, body), or an
    exception the door raises; what was sent, (path, envelope); the shares
    and charges heard, the spent shares, the cooldown's arms and clears."""
    key = Ed25519PrivateKey.generate()
    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    state = SimpleNamespace(answers=[], sent=[], heard=[], spent=[], armed=[], cleared=[], key=key,
                            cert={"v": 4, "pubkey": pub}, clock=_Clock())

    def send(path, envelope, person):
        state.sent.append((path, envelope))
        answer = state.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def spent(lane, body, key):
        state.spent.append((lane.worker, body.get("error")))
        return lastfm.BudgetSpent("spent", lastfm._when(body.get("frees_at")),
                                  own=body.get("error") == "share_spent")
    monkeypatch.setattr(lastfm, "_identity", lambda: (state.cert, key.sign))
    monkeypatch.setattr(lastfm, "_send", send)
    monkeypatch.setattr(lastfm, "_heard",
                        lambda lane, body, key: state.heard.append((lane.ledger, body.get("charged"))))
    monkeypatch.setattr(lastfm, "_spent", spent)
    monkeypatch.setattr(lastfm.api_cooldown, "arm",
                        lambda source, reason="", escalate=True: state.armed.append((source, reason, escalate)))
    monkeypatch.setattr(lastfm.api_cooldown, "clear", lambda source: state.cleared.append(source))
    monkeypatch.setattr(lastfm, "time", state.clock)
    monkeypatch.setattr(lastfm, "_skew", 0.0)
    monkeypatch.setattr(lastfm, "_busy_until", {})
    monkeypatch.setattr(lastfm, "_last_call", 0.0)
    monkeypatch.setattr(lastfm, "_waiting", [0, 0, 0])
    return state


def _ok(data=None, charged=True):
    return 200, {"ok": True, "data": data or {}, "charged": charged,
                 "share": {"lane": "lookup", "spent": 1, "share": 100}}


def _ask(lane=lastfm.PERSON, path="/v1/artist/info", req=None, **kw):
    return lastfm._ask_worker(lane, path, req or {"artist": "Sade"}, **kw)


# -- answers ------------------------------------------------------------------------

def test_an_answer_is_lastfms_data_and_a_reads_answer_clears_the_cooldown(road):
    road.answers = [_ok({"name": "Sade"})]
    assert _ask()["data"] == {"name": "Sade"}
    assert road.heard == [("person", True)] and road.cleared == ["lastfm"] and road.armed == []


def test_a_scrobbles_answer_clears_nothing(road):
    """Last.fm's error 33 stops the reads alone: the scrobbles' answers say
    nothing of them."""
    road.answers = [_ok({"accepted": 1})]
    _ask(lastfm.SCROBBLE, "/v1/scrobble", {"session": {}, "scrobbles": []})
    assert road.heard == [("scrobble", True)] and road.cleared == []


def test_a_verdict_is_raised_at_once_and_counted(road):
    road.answers = [(200, {"ok": False, "lastfm": {"error": 6, "message": "not found"}, "charged": True})]
    with pytest.raises(lastfm.LastFmError) as raised:
        _ask()
    assert raised.value.code == 6 and str(raised.value) == "not found"
    assert len(road.sent) == 1 and road.heard == [("person", True)]


def test_lastfms_failure_is_retried_once_then_unavailable_and_arms_nothing(road):
    road.answers = [(502, {"error": "upstream", "charged": True})] * 2
    with pytest.raises(lastfm.SourceUnavailable) as raised:
        _ask()
    assert type(raised.value) is lastfm.SourceUnavailable and "HTTP 502" in str(raised.value)
    assert len(road.sent) == 2 and road.heard == [("person", True)] * 2
    assert road.armed == [] and road.clock.slept == [2.0]


def test_a_failure_then_an_answer_returns_the_answer(road):
    road.answers = [(502, {"error": "upstream"}), _ok({"name": "Sade"})]
    assert _ask()["data"] == {"name": "Sade"} and len(road.sent) == 2


def test_a_connection_that_never_opened_is_unreachable_and_arms_the_first_window(road):
    road.answers = [lastfm._NotSent("ConnectError"), lastfm._NotSent("ConnectError")]
    with pytest.raises(lastfm.Unreachable):
        _ask()
    assert road.armed == [("lastfm", "Last.fm unreachable: the Last.fm proxy cannot be reached "
                                     "(ConnectError)", False)]
    assert road.heard == []


def test_a_route_back_by_the_retry_arms_nothing(road):
    road.answers = [lastfm._NotSent("ConnectError"), _ok()]
    _ask()
    assert road.armed == []


def test_an_answer_lost_after_the_request_left_is_no_outage(road):
    road.answers = [lastfm._NotSent("ConnectError"), httpx.ReadTimeout("read")]
    with pytest.raises(lastfm.SourceUnavailable) as raised:
        _ask()
    assert not isinstance(raised.value, lastfm.Unreachable) and road.armed == []


def test_the_workers_word_to_come_back_is_waited_within_the_lanes_patience(road):
    road.answers = [(429, {"error": "busy", "retry_after": 5}), _ok()]
    _ask()
    assert len(road.sent) == 2 and road.clock.slept == [5.0]


def test_past_the_lanes_patience_the_word_to_come_back_ends_it(road):
    road.answers = [(429, {"error": "busy", "retry_after": 30})]
    with pytest.raises(lastfm.WorkerBusy) as raised:
        _ask()                                         # a person waits at most 20 s
    assert raised.value.retry_after == 30 and len(road.sent) == 1


def test_a_networks_own_bound_is_told_with_the_end_of_its_day(road):
    """The Worker's 429 to a session exchange says whose wait it is: this
    network's day (`why`), or the lane's. The node keeps it with the wait,
    for the next start of a connection."""
    ends = "2126-01-01T00:00:00Z"
    road.answers = [(429, {"error": "busy", "retry_after": 3600, "why": "network", "frees_at": ends})]
    for _ in range(2):
        with pytest.raises(lastfm.WorkerBusy) as raised:
            _ask(lastfm.CONNECT, "/v1/auth/session", {"token": "t"})
        assert raised.value.day_ends == datetime(2126, 1, 1, tzinfo=timezone.utc)
    assert len(road.sent) == 1 and road.armed == []
    lastfm._busy_until.clear()
    road.answers = [(429, {"error": "busy", "retry_after": 3600})]
    with pytest.raises(lastfm.WorkerBusy) as raised:
        _ask(lastfm.CONNECT, "/v1/auth/session", {"token": "t"})
    assert raised.value.day_ends is None


def test_a_scrobble_never_waits_and_the_next_asks_nothing_until_the_time_named(road):
    road.answers = [(429, {"error": "busy", "retry_after": 3})]
    for _ in range(2):
        with pytest.raises(lastfm.WorkerBusy):
            _ask(lastfm.SCROBBLE, "/v1/scrobble", {"session": {}, "scrobbles": []})
    assert len(road.sent) == 1 and road.clock.slept == []
    road.answers = [_ok()]
    _ask()                                             # the lookups' lane was never told to wait
    assert len(road.sent) == 2


@pytest.mark.parametrize("status, error", [(403, "share_spent"), (503, "spent")])
def test_a_spent_share_is_budget_spent_with_the_time_it_frees(road, status, error):
    road.answers = [(status, {"error": error, "frees_at": "2026-12-20T06:00:00Z",
                              "share": {"lane": "lookup", "spent": 100, "share": 100}})]
    with pytest.raises(lastfm.BudgetSpent) as raised:
        _ask()
    assert raised.value.frees_at == datetime(2026, 12, 20, 6, tzinfo=timezone.utc)
    assert road.spent == [("lookup", error)] and road.heard == [] and road.armed == []
    assert len(road.sent) == 1


@pytest.mark.parametrize("status, error", [(503, "stopped"), (401, "stale"), (401, "signature"),
                                           (403, "unborn"), (403, "denied")])
def test_a_stop_or_a_refusal_of_the_node_arms_the_cooldown(road, status, error):
    road.answers = [(status, {"error": error})]
    with pytest.raises(lastfm.SourceRefused):
        _ask()
    assert road.armed == [("lastfm", f"the Last.fm proxy refused: {error}", True)]
    assert len(road.sent) == 1


def test_a_stale_request_is_signed_again_once_by_the_time_the_worker_named(road):
    """This machine's clock a day behind: the Worker's refusal names its
    time, and the request goes again signed by it — once; the next request
    is signed by it from the start."""
    mine = road.clock.time()
    road.answers = [(401, {"error": "stale", "now": mine + 86_400}), _ok(), _ok()]
    _ask()
    _ask()
    stamps = [envelope["ts"] for _, envelope in road.sent]
    assert stamps[0] == int(mine) and lastfm._skew == pytest.approx(86_400)
    # the pace's sleeps move this clock between the three: the day ahead stays
    assert [s - stamps[0] - 86_400 for s in stamps[1:]] in ([0, 1], [0, 2], [1, 1], [1, 2])
    assert road.armed == []


def test_every_answer_says_the_workers_time_and_the_next_request_is_signed_by_it(road):
    """Not a stale refusal's alone: each answer's time is kept — to the
    second, which its way back blurs — the next request is signed by it, and
    a time the Worker names is read on this machine's clock by it."""
    mine = road.clock.time()
    road.answers = [(200, {**_ok()[1], "now": mine + 45.4}), _ok()]
    _ask()
    assert lastfm._skew == 45.0
    _ask()
    first, second = (envelope["ts"] for _, envelope in road.sent)
    # the pace's sleep moves this clock between the two
    assert first == int(mine) and second - first - 45 in (0, 1)
    assert lastfm._when("2026-12-13T00:00:00Z") == datetime(2026, 12, 12, 23, 59, 15, tzinfo=timezone.utc)
    assert lastfm._when("not a time") is None and lastfm._when(None) is None


_NO_CLOCK = pytest.mark.parametrize(
    "now", [float("inf"), float("nan"), 10 ** 400, True, "1800000000", -5, 5_000_000_000],
    ids=["inf", "nan", "past-floats", "bool", "text", "before-1970", "after-2100"])


@_NO_CLOCK
def test_an_answers_time_is_taken_only_as_a_clock_reads_one(road, now):
    road.answers = [(200, {**_ok()[1], "now": now})]
    _ask()
    assert lastfm._skew == 0.0


@_NO_CLOCK
def test_a_stale_answers_time_is_taken_only_as_a_clock_reads_one(road, now):
    """A time no clock reads is no time to sign by — an infinity, or a number
    no float holds, would end every signing after it: the refusal stands as
    a stale one without a time, and this machine's clock signs on."""
    mine = road.clock.time()
    road.answers = [(401, {"error": "stale", "now": now}), _ok()]
    with pytest.raises(lastfm.SourceRefused):
        _ask()
    assert lastfm._skew == 0.0
    _ask()
    first, second = (envelope["ts"] for _, envelope in road.sent)
    assert first == int(mine) and 0 <= second - first <= 1      # this clock, moved by a pace


def test_a_refused_ticket_is_the_sessions_end_not_the_roads(road):
    road.answers = [(403, {"error": "ticket"})]
    with pytest.raises(lastfm.TicketRefused):
        _ask(lastfm.SCROBBLE, "/v1/scrobble", {"session": {}, "scrobbles": []})
    assert road.armed == []


@pytest.mark.parametrize("status", sorted(lastfm._OURS))
def test_a_request_the_worker_holds_malformed_is_our_own_bug(road, status):
    road.answers = [(status, {"error": "invalid"})]
    with pytest.raises(RuntimeError):
        _ask()
    assert len(road.sent) == 1 and road.armed == []


def test_a_page_that_is_not_the_workers_answer_is_a_failure(road):
    road.answers = [(520, None), (403, None)]
    with pytest.raises(lastfm.SourceUnavailable) as raised:
        _ask()
    assert "without its answer" in str(raised.value) and road.armed == []


def test_a_node_with_no_birth_certificate_sends_nothing(road, monkeypatch):
    monkeypatch.setattr(lastfm, "_identity", lambda: None)
    with pytest.raises(lastfm.Unborn):
        _ask()
    assert road.sent == [] and lastfm.available() is False


# -- the envelope -------------------------------------------------------------------

def test_the_envelope_is_the_request_signed_as_the_worker_reads_it(road):
    road.answers = [_ok(), _ok()]
    req = {"artist": "Ólafur Arnalds"}
    _ask(req=req)
    _ask(req=req)
    nonces = set()
    for path, envelope in road.sent:
        assert set(envelope) == {"cert", "ts", "nonce", "req", "sig"} and envelope["cert"] == road.cert
        assert json.loads(envelope["req"]) == req and "Ólafur" in envelope["req"]
        assert envelope["ts"] == int(road.clock.time())
        assert len(envelope["nonce"]) == 32 and int(envelope["nonce"], 16) >= 0
        digest = hashlib.sha256(envelope["req"].encode("utf-8")).hexdigest()
        message = f"sautium-lastfm:v1:{path}:{envelope['ts']}:{envelope['nonce']}:{digest}"
        road.key.public_key().verify(bytes.fromhex(envelope["sig"]), message.encode("utf-8"))
        nonces.add(envelope["nonce"])
    assert len(nonces) == 2


def test_the_door_posts_the_envelope_and_reads_what_came_back(monkeypatch):
    """The one POST (lastfm._send): to the Worker's own address, as JSON; a
    page that is not JSON reads as None; a connection that never opened is
    told apart from an answer lost after the request left."""
    seen = []

    def handler(request):
        seen.append(request)
        return {"/v1/artist/info": httpx.Response(200, json={"ok": True}),
                "/v1/page": httpx.Response(503, text="<html>a page of the edge's own</html>")}[request.url.path]
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler),
                                                           timeout=kw["timeout"]))
    assert lastfm._send("/v1/artist/info", {"req": '{"artist":"Ólafur Arnalds"}'}, False) == (200, {"ok": True})
    assert lastfm._send("/v1/page", {}, True) == (503, None)
    assert str(seen[0].url) == lastfm.WORKER_URL + "/v1/artist/info" and seen[0].method == "POST"
    # a person's ask says so in a header, unsigned (LASTFM-WORKER-2); the background's says nothing
    assert "x-sautium-ask" not in seen[0].headers and seen[1].headers["x-sautium-ask"] == "person"
    assert json.loads(seen[0].content) == {"req": '{"artist":"Ólafur Arnalds"}'}
    assert seen[0].headers["user-agent"] == "Sautium" and seen[0].headers["content-type"] == "application/json"
    # the node's own encoding, a letter outside ASCII in its UTF-8 bytes: the
    # size a batch is measured by is the size that goes (lastfm_scrobbles._fit)
    assert "Ólafur".encode("utf-8") in seen[0].content and seen[0].content == lastfm._body(
        {"req": '{"artist":"Ólafur Arnalds"}'})

    def unreachable(request):
        raise httpx.ConnectError("no route", request=request)
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(unreachable)))
    with pytest.raises(lastfm._NotSent):
        lastfm._send("/v1/artist/info", {}, False)

    def lost(request):
        raise httpx.ReadTimeout("no answer", request=request)
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(lost)))
    with pytest.raises(httpx.ReadTimeout):
        lastfm._send("/v1/artist/info", {}, False)


# -- the background's drain -----------------------------------------------------------

def test_internal_failure_registry_is_per_entity_type():
    lastfm._internal_failures.clear()
    assert lastfm.internal_failures("artist") == []
    lastfm.note_internal_failure("artist", "0f7b0d5e-5c1e-5a1e-9d0a-000000000001")
    lastfm.note_internal_failure("artist", "0f7b0d5e-5c1e-5a1e-9d0a-000000000001")
    lastfm.note_internal_failure("genre", "0f7b0d5e-5c1e-5a1e-9d0a-000000000002")
    assert lastfm.internal_failures("artist") == ["0f7b0d5e-5c1e-5a1e-9d0a-000000000001"]
    assert lastfm.internal_failures("genre") == ["0f7b0d5e-5c1e-5a1e-9d0a-000000000002"]
    lastfm._internal_failures.clear()


def test_wants_more_reads_only_the_stuck_keys():
    # A Last.fm batch: its errors left the queue (marker or registry).
    assert loop._wants_more({"processed": 30, "errors": 3}, 30) is True
    # The lyrics step: a failed track keeps its place.
    assert loop._wants_more({"processed": 50, "errors": 1}, 50, ("errors",)) is False
    # The model steps: an unembedded track likewise.
    assert loop._wants_more({"processed": 500, "failed": 1}, 500, ("failed",)) is False
    assert loop._wants_more({"processed": 500, "failed": 0}, 500, ("failed",)) is True
    # A short batch never drains.
    assert loop._wants_more({"processed": 29}, 30) is False
    assert loop._wants_more({}, 30) is False
