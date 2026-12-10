"""LASTFM-LEDGER-1 (B-341, 2026-12-10): a Last.fm request counts when it
reaches Last.fm. The pace still reserves each request's unit in
`lastfm_calls` at its slot, the lane's ceiling read in the same statement,
so requests in flight together cannot pass it; an attempt whose connection
never opened gives its unit back (lastfm._give_back) and, when the route is
still down after the retries, arms the 'lastfm' cooldown for its first
window, never escalated (api_cooldown.arm(escalate=False)). Before, one
failing artist spent four of the background's share at every pass, and an
outage emptied it in ~9 h (REL-038 F1). A refusal keeps a deadline of its
own (`refused_until`, delta 101), which the person's scrobbles heed alone
(tests/test_scrobble_switch.py).

The network is faked at its boundary alone: the name's resolution
(`socket.getaddrinfo` — behind it a real refused connection, a real failed
TLS handshake) or httpx2's transport call (an answer, a timeout). pylast's
own request path, the lanes, the pace and the ledger run as on a node, over
a real database (conftest.scratch_dsn)."""

import socket
import sys
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from xml.sax.saxutils import escape

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pylast = pytest.importorskip("pylast")

import api_cooldown  # noqa: E402
import background_enrichment  # noqa: E402
import database  # noqa: E402
import lastfm  # noqa: E402

pytestmark = pytest.mark.lastfm_asks

httpx = pylast.httpx

_NOT_FOUND = ('<lfm status="failed"><error code="6">The artist you supplied could not be found'
              '</error></lfm>')
_RATE_LIMIT = '<lfm status="failed"><error code="29">Rate limit exceeded</error></lfm>'
_ANSWERS = {"artist.getTopTags": '<lfm status="ok"><toptags artist="x"><tag><name>shoegaze</name>'
                                 '<count>100</count></tag></toptags></lfm>',
            "artist.getSimilar": '<lfm status="ok"><similarartists artist="x"></similarartists></lfm>'}


def _info(name: str) -> str:
    return ('<lfm status="ok"><artist>'
            f"<name>{escape(name)}</name><mbid></mbid>"
            f"<url>https://www.last.fm/music/{escape(name)}</url>"
            "<stats><listeners>12</listeners><playcount>40</playcount></stats>"
            f"<bio><summary>{escape(name)} is a band.</summary>"
            f"<content>{escape(name)} is a band from Oulu.</content></bio></artist></lfm>")


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import psycopg2
    import psycopg2.pool
    import db_pool
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    pool = psycopg2.pool.ThreadedConnectionPool(1, 24, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lastfm, "_PACE_S", 0.0)
    monkeypatch.setattr(lastfm, "_asked", set())
    monkeypatch.setattr(lastfm, "_asking", set())
    monkeypatch.setattr(lastfm, "_said_spent", set())
    monkeypatch.setattr(lastfm.settings, "lastfm_api_key", "k")
    monkeypatch.setattr(api_cooldown, "_cache", {})
    monkeypatch.setattr(api_cooldown, "_refused", {})
    # the product's retries — 1 + 3 — without their backoff's seconds
    monkeypatch.setattr(lastfm.LastFmService._with_retry, "__defaults__", (3, 0.0))
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, tracks, external_metadata, lastfm_calls, listening_history, "
                  "external_api_cooldown CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def net(monkeypatch):
    """Last.fm behind httpx2's transport: every request pylast sends reaches
    its `handle_request`. `hold(name)`, when set, runs first; `fail(name)`,
    when set, names the exception the transport raises instead of an answer
    (ConnectError: the connection never opened; ReadTimeout: the request
    went out, no answer came back). Otherwise the answer is `answer` when
    set, else Last.fm's: the artist's getInfo, a tag, no similar artists.
    `served` lists every request answered, (method, name)."""
    state = SimpleNamespace(served=[], hold=None, fail=None, answer=None)

    def handle_request(transport, request):
        params = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        method, name = params["method"], params.get("artist")
        if state.hold:
            state.hold(name)
        raised = state.fail and state.fail(name)
        if raised:
            raise raised("faked at the transport", request=request)
        state.served.append((method, name))
        status, body = state.answer or (200, _ANSWERS.get(method) or _info(name))
        return httpx.Response(status, content=body.encode(), request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    return state


@pytest.fixture
def route(monkeypatch):
    """The name's resolution, the step before every connection: `cut(kind)`
    makes every Last.fm request fail the way a node with no route out does —
    "no name" (it does not resolve), "refused" (a port of this host nobody
    listens on), "handshake" (a port that takes the connection and closes it
    before TLS). `asked` counts the resolutions: one an attempt. With no
    proxy from the environment: through one, a connection closed before TLS
    would be the tunnel's answer (RemoteProtocolError), not a handshake's."""
    for proxy in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(proxy, raising=False)
    real = socket.getaddrinfo
    state = SimpleNamespace(asked=0)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.2)
    stop = threading.Event()

    def close_each():
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            conn.close()
    closer = threading.Thread(target=close_each, daemon=True)
    closer.start()
    # bound, never listening: a connection to it is refused, and no other
    # socket of this host can take its port meanwhile
    deaf = socket.socket()
    deaf.bind(("127.0.0.1", 0))

    def cut(kind):
        port = None
        if kind == "refused":
            port = deaf.getsockname()[1]
        elif kind == "handshake":
            port = listener.getsockname()[1]

        def resolve(host, p, *args, **kwargs):
            state.asked += 1
            if port is None:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return real("127.0.0.1", port, *args, **kwargs)
        monkeypatch.setattr(socket, "getaddrinfo", resolve)

    state.cut = cut
    yield state
    stop.set()
    closer.join(timeout=5)
    listener.close()
    deaf.close()


def _artist(cur, name: str, listened_secs=None) -> str:
    """An artist with a track; a completed listen of it yesterday when
    `listened_secs` (the top set's ranking); a stub with no track when
    `listened_secs` is None."""
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    if listened_secs is not None:
        track = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"{name} song"))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (track, artist))
        cur.execute("INSERT INTO listening_history (track_id, started_at, duration_listened, "
                    "completed, skipped) VALUES (%s, now() - interval '1 day', %s, TRUE, FALSE)",
                    (track, listened_secs))
    return artist


def _ledger(cur) -> dict:
    cur.execute("SELECT lane::text, calls FROM lastfm_calls "
                "WHERE month = date_trunc('month', now() AT TIME ZONE 'UTC')::date")
    return dict(cur.fetchall())


def _spend(cur, lane: str, calls: int) -> None:
    cur.execute("INSERT INTO lastfm_calls (month, lane, calls) VALUES "
                "(date_trunc('month', now() AT TIME ZONE 'UTC')::date, %s, %s) "
                "ON CONFLICT (month, lane) DO UPDATE SET calls = EXCLUDED.calls", (lane, calls))


def _cooldown(cur):
    cur.execute("SELECT strikes, cooldown_until - now(), reason FROM external_api_cooldown "
                "WHERE source = 'lastfm'")
    return cur.fetchone()


def _row(cur):
    cur.execute("SELECT cooldown_until, refused_until, strikes FROM external_api_cooldown "
                "WHERE source = 'lastfm'")
    return cur.fetchone()


def _onset() -> datetime:
    """The 'lastfm' notice's onset, as the notices channel says it."""
    from routers import settings as settings_router
    return datetime.fromisoformat(next(n["since"] for n in settings_router._notice_items()
                                       if n["key"] == "cooldown.lastfm"))


def _age(cur, minutes: int) -> None:
    """The 'lastfm' row's deadlines `minutes` nearer than armed, as a
    restart would find them (load_from_db)."""
    cur.execute("UPDATE external_api_cooldown SET cooldown_until = cooldown_until - %(m)s, "
                "refused_until = refused_until - %(m)s WHERE source = 'lastfm'",
                {"m": timedelta(minutes=minutes)})
    api_cooldown.load_from_db()


def _marked(cur, artist: str) -> bool:
    cur.execute("SELECT 1 FROM external_metadata WHERE entity_id = %s", (artist,))
    return cur.fetchone() is not None


def _ask(lane, name):
    svc = lastfm.LastFmService(lane)
    return svc._with_retry(lambda: svc.get_artist_info(name, ("info",)))


_WINDOW = timedelta(seconds=api_cooldown._BASE_SEC)


# -- an attempt that never left -------------------------------------------------

@pytest.mark.parametrize("kind", ["no name", "refused", "handshake"])
def test_an_outage_spends_nothing_and_arms_the_first_window(cur, route, kind):
    """REL-038 F1: the background's first batch on a node with no route out
    — one top-set artist, four attempts (1 + 3 retries), none reaching
    Last.fm. Nothing is spent; the cooldown holds the passes for its first
    window, the artist stays unmarked for the pass after it."""
    artist = _artist(cur, "Heard Most", listened_secs=3000)
    route.cut(kind)

    out = background_enrichment._step_missing_artists(30)

    assert out == {"processed": 0, "success": 0, "not_found": 0, "errors": 0, "unavailable": True}
    assert route.asked == 4
    assert _ledger(cur) == {"background": 0} and lastfm.month_spent() == 0
    strikes, left, reason = _cooldown(cur)
    assert strikes == 0 and timedelta(0) < left <= _WINDOW
    assert reason.startswith("Last.fm unreachable") and "ConnectError" in reason
    assert api_cooldown.cooling_down("lastfm") is not None
    assert not _marked(cur, artist)


@pytest.mark.parametrize("raised", ["ConnectTimeout", "ProxyError"])
def test_a_connection_that_timed_out_or_a_tunnel_refused_spends_nothing(cur, net, raised):
    net.fail = lambda name: getattr(httpx, raised)
    with pytest.raises(lastfm.SourceUnavailable):
        _ask(lastfm.PERSON, "Heard Most")
    assert _ledger(cur) == {"person": 0}
    assert _cooldown(cur)[0] == 0 and api_cooldown.cooling_down("lastfm") is not None


def test_the_unit_goes_back_to_the_month_it_was_taken_from(cur):
    """A request reserved before midnight of the 1st and failing after it:
    the month that ended gives it back, the new one is not touched."""
    cur.execute("INSERT INTO lastfm_calls (month, lane, calls) VALUES "
                "((date_trunc('month', now() AT TIME ZONE 'UTC') - interval '1 month')::date, "
                "'background', 7)")
    _spend(cur, "background", 2)
    cur.execute("SELECT (date_trunc('month', now() AT TIME ZONE 'UTC') - interval '1 month')::date")
    lastfm._held.unit = (cur.fetchone()[0], "background")

    lastfm._give_back()

    cur.execute("SELECT calls FROM lastfm_calls ORDER BY month")
    assert [r[0] for r in cur.fetchall()] == [6, 2]
    assert lastfm._held.unit is None


def test_each_thread_gives_back_the_unit_its_own_slot_reserved(cur):
    """Two requests in flight at once, the person's slot taken after the
    background's: the background's attempt that never left gives back its
    own unit, not the last one reserved on the node."""
    took, person_took, given = threading.Event(), threading.Event(), threading.Event()

    def background():
        lastfm._take_slot(lastfm.BACKGROUND)
        took.set()
        assert person_took.wait(30)
        lastfm._give_back()
        given.set()
    t = threading.Thread(target=background)
    t.start()
    assert took.wait(30)
    lastfm._take_slot(lastfm.PERSON)
    person_took.set()
    assert given.wait(30)
    t.join(30)
    assert _ledger(cur) == {"background": 0, "person": 1}
    lastfm._give_back()
    assert _ledger(cur) == {"background": 0, "person": 0}


# -- an answer counts ---------------------------------------------------------------

@pytest.mark.parametrize("answer, fail, counted, strikes", [
    ((503, ""), None, 4, None),                             # a 5xx: served, retried, each counted
    ((200, _RATE_LIMIT), None, 4, 1),                       # error 29: a refusal, escalating
    ((200, "<html><body>Just a moment...<br></body></html>"), None, 4, 1),  # not the API's
    ((200, _NOT_FOUND), None, 1, None),                     # a verdict: once, not retried
    (None, "ReadTimeout", 4, None),                         # sent, no answer: it may have been served
    (None, "RemoteProtocolError", 4, None),                 # a reset after the request went out
], ids=["5xx", "rate-limit", "html", "not-found", "read-timeout", "reset"])
def test_a_request_that_reached_last_fm_counts_whatever_the_answer(cur, net, answer, fail, counted,
                                                                    strikes):
    net.answer = answer
    net.fail = fail and (lambda name: getattr(httpx, fail))
    try:
        _ask(lastfm.BACKGROUND, "Heard Most")
    except (lastfm.SourceUnavailable, pylast.WSError):
        pass
    assert _ledger(cur) == {"background": counted}
    assert (_cooldown(cur) or (None,))[0] == strikes


# -- the budget's guarantee -------------------------------------------------------------

def test_requests_in_flight_together_never_pass_the_ceiling(cur, net):
    """Twelve callers at once under a ceiling of five: five reserve their
    unit and go out; while they wait for their answers the other seven find
    the month spent, though nothing is answered yet. Two of the five never
    reach Last.fm and give their units back, which the next callers take —
    and the month ends at its ceiling, every unit a request Last.fm
    answered."""
    lane = lastfm.Lane("background", 2, 5)
    cond, gate = threading.Condition(), threading.Event()
    arrived, spent, results = [], [], {}

    def hold(name):
        with cond:
            arrived.append(name)
            cond.notify_all()
        assert gate.wait(30)
    net.hold = hold
    net.fail = lambda name: httpx.ConnectError if name in arrived[:2] else None

    def caller(name):
        try:
            _ask(lane, name)
            results[name] = "answered"
        except lastfm.BudgetSpent:
            with cond:
                spent.append(name)
                cond.notify_all()
            results[name] = "spent"
        except lastfm.SourceUnavailable:
            results[name] = "never left"

    threads = [threading.Thread(target=caller, args=(f"Caller {i}",)) for i in range(12)]
    for t in threads:
        t.start()
    with cond:
        assert cond.wait_for(lambda: len(arrived) + len(spent) == 12, timeout=30)
    assert len(arrived) == 5 and len(spent) == 7
    assert _ledger(cur) == {"background": 5}          # reserved while in flight
    gate.set()
    for t in threads:
        t.join(30)
    assert sorted(results.values()).count("never left") == 2
    assert sorted(results.values()).count("answered") == 3
    assert _ledger(cur) == {"background": 3}

    net.hold = None
    net.fail = None
    late = [f"Late {i}" for i in range(3)]
    for name in late:
        caller(name)
    assert [results[n] for n in late] == ["answered", "answered", "spent"]
    assert _ledger(cur) == {"background": 5}
    assert len(net.served) == 5


# -- the person lane -------------------------------------------------------------------

def test_the_person_lane_is_untouched_by_an_outage(cur, net, monkeypatch):
    """An outage with the background's share three short of its ceiling: a
    page's attempts and the background's spend nothing of either lane; the
    window holds the pages as it holds the background (the same gate as a
    refusal's); once it has passed, a page's three requests count in its
    lane as before, and the background's share is where the outage found
    it."""
    from routers import artists as artists_router
    done = threading.Semaphore(0)
    monkeypatch.setattr(artists_router, "wake_artist_clients", done.release)
    _artist(cur, "Heard Most", listened_secs=3000)
    opened, later, after = (_artist(cur, n) for n in ("Opened", "Opened Later", "Opened After"))
    _spend(cur, "background", lastfm.BACKGROUND_CEILING - 3)
    attempts = []
    net.fail = lambda name: attempts.append(name) or httpx.ConnectError

    assert lastfm.ask_page(opened, "Opened") == "pending"
    assert done.acquire(timeout=30)
    assert background_enrichment._step_missing_artists(30)["unavailable"] is True
    assert done.acquire(timeout=30)                             # its claim's end wakes the pages too
    assert attempts == ["Opened"] * 4 + ["Heard Most"] * 4
    assert _ledger(cur) == {"background": lastfm.BACKGROUND_CEILING - 3, "person": 0}
    assert lastfm.ask_page(later, "Opened Later") is None       # the window holds the pages
    assert len(attempts) == 8

    net.fail = None                                             # the route is back,
    api_cooldown._cache["lastfm"] = datetime.now(timezone.utc)  # the window over
    assert lastfm.ask_page(after, "Opened After") == "pending"
    assert done.acquire(timeout=30)
    assert sorted(net.served) == [("artist.getInfo", "Opened After"), ("artist.getSimilar", "Opened After"),
                                  ("artist.getTopTags", "Opened After")]
    assert _ledger(cur) == {"background": lastfm.BACKGROUND_CEILING - 3, "person": 3}
    assert lastfm.budget_left(lastfm.PERSON) == lastfm.MONTHLY_BUDGET - lastfm.BACKGROUND_CEILING
    assert _cooldown(cur) is None                                # the answer cleared it


# -- the cooldown's two backoffs ------------------------------------------------------

def test_a_week_offline_ends_with_a_thirty_minute_wait(cur):
    """An outage's window never grows: an attempt that never reached Last.fm
    cost it nothing, so there is nothing to back off from."""
    for _ in range(7 * 48):                     # a week of half-hourly attempts
        deadline = api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    strikes, left, _ = _cooldown(cur)
    assert strikes == 0 and timedelta(0) < left <= _WINDOW
    assert deadline - datetime.now(timezone.utc) <= _WINDOW


def test_a_refusal_after_an_outage_escalates_from_where_the_refusals_left_off(cur):
    api_cooldown.arm("lastfm", "29")
    api_cooldown.arm("lastfm", "29")                        # two refusals: an hour
    longer = api_cooldown.cooling_down("lastfm")

    # an outage inside the refusal's hour keeps it, and its strikes
    assert api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False) == longer
    strikes, left, reason = _cooldown(cur)
    assert strikes == 2 and left > _WINDOW and reason == "29"

    # the hour over, an outage: its own half hour, the strikes kept
    cur.execute("UPDATE external_api_cooldown SET cooldown_until = now() - interval '1 second'")
    api_cooldown._cache["lastfm"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    strikes, left, _ = _cooldown(cur)
    assert strikes == 2 and left <= _WINDOW

    # the next refusal: the third strike, two hours
    api_cooldown.arm("lastfm", "29")
    strikes, left, _ = _cooldown(cur)
    assert strikes == 3 and timedelta(hours=1, minutes=59) < left <= timedelta(hours=2)


def test_a_first_refusal_after_an_outage_is_the_first_strike(cur):
    api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    api_cooldown.arm("lastfm", "29")
    strikes, left, _ = _cooldown(cur)
    assert strikes == 1 and timedelta(minutes=29) < left <= _WINDOW


def test_a_refusal_and_an_outage_keep_each_their_own_deadline(cur):
    """A refusal with ten minutes left, then an outage: the window runs the
    outage's half hour, the refusal still ends in ten minutes, its strike
    untouched. The other way round, an outage then a refusal: the refusal's
    window, which covers the outage's, is both deadlines."""
    api_cooldown.arm("lastfm", "29")
    _age(cur, 20)
    refused = api_cooldown.refusing("lastfm")
    assert timedelta(minutes=9) < refused - datetime.now(timezone.utc) <= timedelta(minutes=10)

    outage = api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    assert _row(cur) == (outage, refused, 1)
    assert api_cooldown.cooling_down("lastfm") == outage and api_cooldown.refusing("lastfm") == refused

    api_cooldown.clear("lastfm")
    assert _row(cur) is None and api_cooldown.refusing("lastfm") is None
    outage = api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    assert _row(cur) == (outage, None, 0) and api_cooldown.refusing("lastfm") is None
    refusal = api_cooldown.arm("lastfm", "29")
    assert refusal >= outage and _row(cur) == (refusal, refusal, 1)
    assert api_cooldown.refusing("lastfm") == refusal == api_cooldown.cooling_down("lastfm")


def test_a_refusal_that_ended_holds_nothing_though_the_outages_window_stands(cur):
    api_cooldown.arm("lastfm", "29")
    _age(cur, 31)
    api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    assert api_cooldown.cooling_down("lastfm") is not None
    assert api_cooldown.refusing("lastfm") is None
    assert _row(cur)[2] == 1


def test_an_outage_is_one_onset_however_many_windows_it_lasts(cur):
    """One notice an outage, not one every half hour: a re-arm after its
    window lapsed keeps the onset the notice carries (`since`). A success
    ends the condition — the next outage is news again — and a refusal's
    arm is news of its own."""
    api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    first = _onset()
    for _ in range(3):
        _age(cur, 31)
        api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
        assert api_cooldown.cooling_down("lastfm") is not None
    assert _onset() == first

    api_cooldown.clear("lastfm")
    api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    second = _onset()
    assert second > first
    api_cooldown.arm("lastfm", "29")
    assert _onset() > second


@pytest.mark.parametrize("left", ["1 day", "10 minutes"], ids=["kept", "outlasted"])
def test_an_outage_with_a_cold_cache_learns_the_tables_refusal(cur, left):
    """The start's warm-up failed (main says so and goes on): a refusal
    stands in the table, the caches hold nothing. An outage keeps a day's
    window, or outlasts ten minutes' — and either way the caches learn the
    table's deadlines: no KeyError, which _with_retry took for our own
    failure, and no scrobble sent to a Last.fm that asked us to stop."""
    cur.execute("INSERT INTO external_api_cooldown (source, cooldown_until, refused_until, reason, "
                "strikes) VALUES ('lastfm', now() + %(l)s::interval, now() + %(l)s::interval, '29', 6)",
                {"l": left})
    deadline = api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    until, refused, strikes = _row(cur)
    assert deadline == until == api_cooldown.cooling_down("lastfm")
    assert api_cooldown.refusing("lastfm") == refused and strikes == 6
    assert (until == refused) is (left == "1 day")


def test_a_clear_that_fails_leaves_the_caches_with_the_tables_row(cur, monkeypatch):
    """A success whose DELETE fails: the row stands, and so do the guards
    that read it — the next success clears both."""
    api_cooldown.arm("lastfm", "29")
    real = api_cooldown.db_execute

    def refuse_delete(sql, params=None):
        if sql.startswith("DELETE"):
            raise RuntimeError("the database went away")
        return real(sql, params)
    monkeypatch.setattr(api_cooldown, "db_execute", refuse_delete)
    with pytest.raises(RuntimeError):
        api_cooldown.clear("lastfm")
    assert _row(cur) is not None
    assert api_cooldown.cooling_down("lastfm") and api_cooldown.refusing("lastfm")

    monkeypatch.setattr(api_cooldown, "db_execute", real)
    api_cooldown.clear("lastfm")
    assert _row(cur) is None and not api_cooldown.cooling_down("lastfm")
    assert not api_cooldown.refusing("lastfm")


def test_arms_at_once_leave_the_cache_with_the_tables_deadlines(cur):
    """A page's outage, the background's and two refusals at the same
    moment: what the hot-path guards read is what the table kept."""
    start, raised = threading.Barrier(8), []

    def arm(i):
        start.wait(30)
        refusal = i % 4 == 0
        try:
            api_cooldown.arm("lastfm", "29" if refusal else "Last.fm unreachable", escalate=refusal)
        except Exception as e:
            raised.append(e)
    threads = [threading.Thread(target=arm, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads) and raised == []
    until, refused, strikes = _row(cur)
    assert strikes == 2 and refused == until
    assert api_cooldown._cache["lastfm"] == until and api_cooldown._refused["lastfm"] == refused


# -- the schema ----------------------------------------------------------------------

def test_the_delta_is_the_baselines_column_and_runs_again_as_a_no_op(cur):
    """A node before 101: its standing rows were every one a refusal's, and
    keep their windows as the refusal's. Run again, the file changes
    nothing; the table ends as 001 makes it."""
    migrations = Path(__file__).resolve().parent.parent / "desktop" / "migrations"
    delta = (migrations / "101_cooldown_refused_until.sql").read_text(encoding="utf-8")
    baseline = (migrations / "001_initial.sql").read_text(encoding="utf-8")
    ddl = next(line for line in delta.splitlines() if line.startswith("ALTER TABLE"))
    assert ddl in baseline

    def shape():
        cur.execute("SELECT column_name, data_type, is_nullable, column_default "
                    "FROM information_schema.columns WHERE table_name = 'external_api_cooldown' "
                    "ORDER BY column_name")
        return cur.fetchall()
    fresh = shape()
    assert ("refused_until", "timestamp with time zone", "YES", None) in fresh

    cur.execute("ALTER TABLE external_api_cooldown DROP COLUMN refused_until")
    try:
        cur.execute("INSERT INTO external_api_cooldown (source, cooldown_until, reason, strikes) VALUES "
                    "('lastfm', now() + interval '1 hour', '29', 2), "
                    "('deezer', now() - interval '1 hour', '429', 1)")
        cur.execute(delta)
        cur.execute("SELECT source, refused_until = cooldown_until FROM external_api_cooldown "
                    "ORDER BY source")
        assert cur.fetchall() == [("deezer", True), ("lastfm", True)]
        cur.execute("SELECT source, refused_until FROM external_api_cooldown ORDER BY source")
        after = cur.fetchall()
        cur.execute(delta)
        cur.execute("SELECT source, refused_until FROM external_api_cooldown ORDER BY source")
        assert cur.fetchall() == after
        assert shape() == fresh
    finally:
        cur.execute(ddl)        # the module's later tests find the column whatever failed
