"""The node's word from the network's Last.fm Worker (LASTFM-WORKER-1). The
Worker counts every call it makes for the node and gives each answer the
node's share of the lane — the budget is its, exact, network-wide; the node
keeps that last word (`lastfm_shares`) to ask no more than the share holds,
and counts every call the Worker charged it in `lastfm_calls`, its own
statistics (the ledger of LASTFM-LEDGER-1, B-341, as figures alone). A
share spent is kept until the time the Worker named, so nothing asks before
it.

An attempt that never reached the Worker spends nothing and arms the
'lastfm' cooldown for its first window, never escalated (B-341): an outage
costs Last.fm nothing. The cooldown's own backoffs are held here too.

The road is faked at its door (tests/lastfm_fakes.py), or — for an outage —
below the node's real client, at the name's resolution: a refused
connection, a failed TLS handshake, a name that does not resolve, all on
this host. The database is real (conftest.scratch_dsn)."""

import logging
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import api_cooldown  # noqa: E402
import background_enrichment  # noqa: E402
import database  # noqa: E402
import lastfm  # noqa: E402
from tests.lastfm_fakes import NODE_KEY, SESSION, FakeWorker, artist_info  # noqa: E402

pytestmark = pytest.mark.lastfm_asks

MIGRATIONS = Path(__file__).resolve().parent.parent / "desktop" / "migrations"


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import psycopg2
    import psycopg2.pool
    import db_pool
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    pool = psycopg2.pool.ThreadedConnectionPool(1, 8, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lastfm, "_asked", {})
    monkeypatch.setattr(lastfm, "_asking", set())
    monkeypatch.setattr(api_cooldown, "_cache", {})
    # the retry's two seconds, never waited; the clocks the pace reads, real
    monkeypatch.setattr(lastfm, "time", SimpleNamespace(monotonic=time.monotonic, time=time.time,
                                                        sleep=lambda seconds: None))
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, tracks, external_metadata, lastfm_calls, lastfm_shares, "
                  "listening_history, external_api_cooldown CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def worker(monkeypatch):
    return FakeWorker(share=100).install(monkeypatch)


@pytest.fixture
def route(monkeypatch):
    """The name's resolution, the step before every connection the node's
    real client makes: `cut(kind)` makes every request to the Worker fail
    the way a node with no route out does — "no name" (it does not
    resolve), "refused" (a port of this host nobody listens on), "handshake"
    (a port that takes the connection and closes it before TLS). `asked`
    counts the resolutions: one an attempt. With a born identity faked and
    no proxy from the environment: through one, a connection closed before
    TLS would be the tunnel's answer, not a handshake's."""
    for proxy in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(proxy, raising=False)
    monkeypatch.setattr(lastfm, "_identity", lambda: ({"v": 4, "pubkey": "00" * 32}, lambda m: bytes(64)))
    monkeypatch.setattr(lastfm, "_PACE_S", 0.0)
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
    """The calls by lane in the month the test runs in — in both, where a
    UTC month turned inside it (`cur` connects as the test begins)."""
    cur.execute("SELECT lane::text, sum(calls)::int FROM lastfm_calls "
                "WHERE month IN (SELECT date_trunc('month', t AT TIME ZONE 'UTC')::date "
                "                  FROM pg_stat_activity, unnest(ARRAY[backend_start, now()]) t "
                "                 WHERE pid = pg_backend_pid()) GROUP BY lane")
    return dict(cur.fetchall())


def _shares(cur) -> dict:
    cur.execute("SELECT lane::text, spent, share, frees_at IS NOT NULL FROM lastfm_shares")
    return {lane: (spent, share, refused) for lane, spent, share, refused in cur.fetchall()}


def _cooldown(cur):
    cur.execute("SELECT strikes, cooldown_until - now(), reason FROM external_api_cooldown "
                "WHERE source = 'lastfm'")
    return cur.fetchone()


def _row(cur):
    cur.execute("SELECT cooldown_until, strikes FROM external_api_cooldown WHERE source = 'lastfm'")
    return cur.fetchone()


def _onset() -> datetime:
    """The 'lastfm' notice's onset, as the notices channel says it."""
    from routers import settings as settings_router
    return datetime.fromisoformat(next(n["since"] for n in settings_router._notice_items()
                                       if n["key"] == "cooldown.lastfm"))


def _age(cur, minutes: int) -> None:
    """The 'lastfm' row's deadline `minutes` nearer than armed, as a restart
    would find it (load_from_db)."""
    cur.execute("UPDATE external_api_cooldown SET cooldown_until = cooldown_until - %(m)s "
                "WHERE source = 'lastfm'", {"m": timedelta(minutes=minutes)})
    api_cooldown.load_from_db()


def _marked(cur, artist: str) -> bool:
    cur.execute("SELECT 1 FROM external_metadata WHERE entity_id = %s", (artist,))
    return cur.fetchone() is not None


_WINDOW = timedelta(seconds=api_cooldown._BASE_SEC)


# -- what the Worker said -------------------------------------------------------------

def test_every_call_the_worker_charged_is_counted_in_its_lane_and_the_share_kept(cur, worker):
    worker.artists["Heard Most"] = artist_info("Heard Most")
    svc = lastfm.LastFmService(lastfm.PERSON)
    assert svc.get_artist_info("Heard Most", ("info", "tags"))["bio"]["summary"] == "Heard Most is a band."
    assert svc.get_artist_info("Nobody Known", ("info",)) is None        # a verdict, charged too
    lastfm.LastFmService(lastfm.BACKGROUND).get_artist_info("Heard Most", ("similar",))
    # a cached answer, then Last.fm's own failure twice, as the Worker gives them
    worker.next = [(200, {"ok": True, "data": artist_info("Heard Most"), "cached": True, "charged": False,
                          "share": {"lane": "lookup", "spent": 4, "share": 100}}),
                   (502, {"error": "upstream", "charged": True,
                          "share": {"lane": "lookup", "spent": 5, "share": 100}}),
                   (502, {"error": "upstream", "charged": True,
                          "share": {"lane": "lookup", "spent": 6, "share": 100}})]
    svc.get_artist_info("Heard Most", ("info",))
    with pytest.raises(lastfm.SourceUnavailable) as raised:
        svc.get_artist_info("Heard Most", ("info",))
    assert type(raised.value) is lastfm.SourceUnavailable          # after its one retry

    assert _ledger(cur) == {"person": 5, "background": 1}
    assert lastfm.month_spent() == 6
    assert _shares(cur) == {"lookup": (6, 100, False)}
    assert lastfm.budget_left(lastfm.PERSON) == 94
    assert lastfm.budget_left(lastfm.BACKGROUND) == 70 - 6
    assert lastfm.share() == {"spent": 6, "share": 100, "background_share": 70, "frees_at": None,
                              "refusal": None, "renews_at": None, "moves_at": None,
                              "background_spent": False, "spent_all": False}


def test_the_settings_row_hears_when_room_comes_back_and_never_a_time_gone(cur, worker):
    """This machine's row says when the share has room again (BG-ROWS-1),
    each time while it is ahead: the count's start over; for a word at the
    share, the instant the others' 32 days ending would carry it further,
    and that the whole of it is used — a page asks no more either — though
    no refusal named a time. Its 32 days over, the count is 0, as the
    Worker counts it from then."""
    worker.artists["Heard Most"] = artist_info("Heard Most")
    lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    said = lastfm.share()
    assert said["frees_at"] is None and said["spent"] == 1 and said["moves_at"] is None
    assert abs(datetime.fromisoformat(said["renews_at"]) - worker.frees_at) < timedelta(seconds=1)
    assert said["spent_all"] is False

    moves = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
    cur.execute("UPDATE lastfm_shares SET spent = share, moves_at = %s", (moves,))
    said = lastfm.share()
    assert said["frees_at"] is None and said["spent"] == said["share"]
    assert said["spent_all"] is True and said["background_spent"] is True
    assert datetime.fromisoformat(said["moves_at"]) == moves
    assert abs(datetime.fromisoformat(said["renews_at"]) - worker.frees_at) < timedelta(seconds=1)

    # the others' requests aged out: a page's ask learns by how much
    cur.execute("UPDATE lastfm_shares SET moves_at = now() - interval '1 second'")
    said = lastfm.share()
    assert said["moves_at"] is None and said["spent_all"] is False and said["background_spent"] is False
    assert said["renews_at"] is not None

    cur.execute("UPDATE lastfm_shares SET renews_at = now() - interval '1 second'")
    said = lastfm.share()
    assert said["spent"] == 0 and said["renews_at"] is None and said["spent_all"] is False


def test_a_scrobble_is_counted_in_its_own_lane_and_spends_nothing_of_the_lookups(cur, worker):
    lastfm.scrobble(dict(SESSION), [{"artist": "A", "track": "B", "timestamp": 1_700_000_000}])
    lastfm.now_playing(dict(SESSION), {"artist": "A", "track": "B"})

    assert _ledger(cur) == {"scrobble": 1, "nowplaying": 1}
    assert _shares(cur) == {"scrobble": (1, 100, False), "nowplaying": (1, 100, False)}
    assert lastfm.budget_left(lastfm.PERSON) is None and lastfm.share() is None


def test_a_spent_share_is_kept_until_the_time_the_worker_named_and_said_once(cur, worker, caplog):
    worker.shares["lookup"] = {"spent": 100, "share": 100}
    with caplog.at_level(logging.DEBUG, logger=lastfm.logger.name):
        for lane in (lastfm.PERSON, lastfm.BACKGROUND, lastfm.PERSON):
            with pytest.raises(lastfm.BudgetSpent) as raised:
                lastfm.LastFmService(lane).get_artist_info("Heard Most", ("info",))
            assert raised.value.frees_at == worker.frees_at

    assert worker.log == [] and _ledger(cur) == {}
    assert _shares(cur) == {"lookup": (100, 100, True)}
    assert lastfm.budget_left(lastfm.PERSON) == 0 and lastfm.budget_left(lastfm.BACKGROUND) == 0
    said = lastfm.share()
    assert said["background_spent"] is True and datetime.fromisoformat(said["frees_at"]) == worker.frees_at
    assert said["refusal"] == "share" and said["spent_all"] is True
    said_by_lastfm = [r for r in caplog.records if r.name == lastfm.logger.name]
    assert [r.levelname for r in said_by_lastfm] == ["INFO"]
    assert "this node's share of the lookup lane is spent until" in said_by_lastfm[0].getMessage()

    # its time passed — the node's 32 days over and its count started again,
    # the word with it: the next ask learns the new one
    cur.execute("UPDATE lastfm_shares SET frees_at = now() - interval '1 second', "
                "renews_at = now() - interval '1 second'")
    assert lastfm.budget_left(lastfm.PERSON) is None and lastfm.share()["frees_at"] is None
    worker.shares["lookup"] = {"spent": 20, "share": 120}
    worker.artists["Heard Most"] = artist_info("Heard Most")
    lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert _shares(cur) == {"lookup": (21, 120, False)} and lastfm.budget_left(lastfm.PERSON) == 99


def test_a_word_its_own_asks_left_at_the_share_renews_when_the_worker_said(cur, worker):
    """The last ask the share held brings the word to it, and no refusal
    names a time: nothing asks on that word (a page's three asks would not
    finish, the background keeps its part) until the node's 32 days end at
    the Worker — then the next ask learns its count started again. Kept for
    good, the word would hold the lane shut: no ask could learn another."""
    worker.shares["lookup"] = {"spent": 99, "share": 100}
    worker.artists["Heard Most"] = artist_info("Heard Most")
    lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert _shares(cur) == {"lookup": (100, 100, False)}
    assert lastfm.budget_left(lastfm.PERSON) == 0 and lastfm.budget_left(lastfm.BACKGROUND) == 0
    assert lastfm.share()["background_spent"] is True

    cur.execute("UPDATE lastfm_shares SET renews_at = now() - interval '1 second'")
    assert lastfm.budget_left(lastfm.PERSON) is None and lastfm.budget_left(lastfm.BACKGROUND) is None
    assert lastfm.share()["background_spent"] is False
    worker.shares["lookup"] = {"spent": 40, "share": 100}             # its first days gone
    lastfm.LastFmService(lastfm.BACKGROUND).get_artist_info("Heard Most", ("info",))
    assert _shares(cur) == {"lookup": (41, 100, False)}
    assert lastfm.budget_left(lastfm.BACKGROUND) == 70 - 41


def test_a_word_at_the_share_renews_the_instant_the_others_ending_would_carry_it(cur, worker):
    """The Worker names, beside the word's own renewal, the first instant
    the others' 32 days ending would raise the share past what the node
    spent (`moves_at`): the word holds until then, not a month — whether
    the node's own asks brought it to the share or a refusal said it — and
    then the next ask learns the new one."""
    moves = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    worker.moves_at = moves
    worker.shares["lookup"] = {"spent": 99, "share": 100}
    worker.artists["Heard Most"] = artist_info("Heard Most")
    lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert _shares(cur) == {"lookup": (100, 100, False)} and lastfm.budget_left(lastfm.PERSON) == 0
    held = lastfm.held_back(lastfm.PERSON)
    assert held.frees_at == moves and held.own is True

    with pytest.raises(lastfm.BudgetSpent) as raised:
        lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert raised.value.frees_at == moves and raised.value.own is True
    assert lastfm.budget_left(lastfm.PERSON) == 0 and datetime.fromisoformat(lastfm.share()["frees_at"]) == moves

    # the crowd's 32 days end: the word renews, long before its own count ends
    cur.execute("UPDATE lastfm_shares SET frees_at = now() - interval '1 second', "
                "moves_at = now() - interval '1 second'")
    assert lastfm.budget_left(lastfm.PERSON) is None and lastfm.held_back(lastfm.PERSON) is None
    worker.moves_at = None
    worker.shares["lookup"] = {"spent": 100, "share": 160}
    lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert _shares(cur) == {"lookup": (101, 160, False)} and lastfm.budget_left(lastfm.PERSON) == 59


def test_a_refusal_or_a_turn_given_back_leaves_when_the_lane_last_called(cur, worker):
    """The scrobbles' pace counts from the lane's last call: an answer for a
    call the Worker made moves it; a refusal, or a turn the Worker gave
    back unasked (its 429, uncharged), keeps the word it carries and no
    call."""
    def called():
        cur.execute("SELECT called_at FROM lastfm_shares WHERE lane = 'scrobble'")
        return cur.fetchone()[0]
    play = [{"artist": "A", "track": "B", "timestamp": 1_700_000_000}]
    lastfm.scrobble(dict(SESSION), play)
    first = called()
    cur.execute("UPDATE lastfm_shares SET called_at = called_at - interval '1 hour'")
    first -= timedelta(hours=1)
    worker.next = [(429, {"error": "busy", "retry_after": 30, "charged": False,
                          "share": {"lane": "scrobble", "spent": 1, "share": 90}})]
    with pytest.raises(lastfm.WorkerBusy):
        lastfm.scrobble(dict(SESSION), play)
    assert called() == first and _shares(cur)["scrobble"] == (1, 90, False)
    lastfm._busy_until.clear()                        # its 30 s passed
    worker.shares["scrobble"] = {"spent": 90, "share": 90}
    with pytest.raises(lastfm.BudgetSpent):
        lastfm.scrobble(dict(SESSION), play)
    assert called() == first and _ledger(cur) == {"scrobble": 1}
    worker.shares["scrobble"] = {"spent": 1, "share": 90}
    lastfm.scrobble(dict(SESSION), play)
    assert called() > first and _ledger(cur) == {"scrobble": 2}


def test_the_settings_row_says_whose_refusal_holds_the_lookups(cur, worker):
    """This machine's row says whose refusal it is (BG-ROWS-1, round 2): the
    young keys' half full in a key's first week, though its own share is
    not; the network's lane full — also after the key's 32 days ended, when
    the refusal carries no new count: the count is 0 and the lookups held
    until the time it named, never a free row."""
    worker.next = [(403, {"error": "share_spent", "young": True, "frees_at": _z(worker.frees_at),
                          "share": {"lane": "lookup", "spent": 3, "share": 100}})]
    with pytest.raises(lastfm.BudgetSpent):
        lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    said = lastfm.share()
    assert (said["refusal"], said["spent"], said["spent_all"]) == ("first_week", 3, True)

    cur.execute("UPDATE lastfm_shares SET frees_at = NULL, refused_own = NULL, "
                "renews_at = now() - interval '1 second'")
    frees = (datetime.now(timezone.utc) + timedelta(days=9)).replace(microsecond=0)
    worker.next = [(503, {"error": "spent", "lane": "lookup", "frees_at": _z(frees)})]
    with pytest.raises(lastfm.BudgetSpent):
        lastfm.LastFmService(lastfm.BACKGROUND).get_artist_info("Heard Most", ("info",))
    said = lastfm.share()
    assert (said["refusal"], said["spent"], said["renews_at"]) == ("network", 0, None)
    assert datetime.fromisoformat(said["frees_at"]) == frees
    assert said["spent_all"] is True and said["background_spent"] is True
    assert lastfm.budget_left(lastfm.PERSON) == 0


def _z(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def test_whose_limit_holds_a_lane_is_the_last_refusals_word(cur, worker):
    """A word at this node's share holds the lane as its own; the network's
    lane full after it (the Worker's 503) holds it as the network's until the
    time it named — whatever the node's own word said — and its own share's
    refusal after that as its own again."""
    worker.shares["history"] = {"spent": 39, "share": 40}
    lastfm.LastFmService(lastfm.HISTORY).recent_tracks_page(dict(SESSION), None, None)
    held = lastfm.held_back(lastfm.HISTORY)
    assert held.own is True and held.frees_at == worker.frees_at

    frees = (datetime.now(timezone.utc) + timedelta(hours=5)).replace(microsecond=0)
    worker.next = [(503, {"error": "spent", "lane": "history", "frees_at": frees.isoformat().replace("+00:00", "Z")})]
    with pytest.raises(lastfm.BudgetSpent) as raised:
        lastfm.LastFmService(lastfm.HISTORY).recent_tracks_page(dict(SESSION), None, None)
    held = lastfm.held_back(lastfm.HISTORY)
    assert raised.value.own is False and (held.own, held.frees_at) == (False, frees)
    assert _shares(cur) == {"history": (40, 40, True)}

    with pytest.raises(lastfm.BudgetSpent) as raised:
        lastfm.LastFmService(lastfm.HISTORY).recent_tracks_page(dict(SESSION), None, None)
    held = lastfm.held_back(lastfm.HISTORY)
    assert raised.value.own is True and (held.own, held.frees_at) == (True, worker.frees_at)


def test_a_word_about_another_key_is_no_word(cur, worker, monkeypatch):
    """The Worker counts a node's shares by the key its certificate names,
    and the node keeps each word with that key: after a rotation the new key
    reads none of the old one's — a share spent, a refusal's time — and asks
    afresh in its own; the old key's word stays its own."""
    worker.shares["lookup"] = {"spent": 100, "share": 100}
    with pytest.raises(lastfm.BudgetSpent):
        lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert lastfm.budget_left(lastfm.PERSON) == 0 and lastfm.held_back(lastfm.PERSON).own is True

    rotated = "11" * 32
    monkeypatch.setattr(lastfm, "_identity", lambda: ({"v": 4, "pubkey": rotated}, lambda message: bytes(64)))
    assert lastfm.node_pubkey() == rotated
    assert lastfm.budget_left(lastfm.PERSON) is None and lastfm.held_back(lastfm.PERSON) is None
    assert lastfm.share() is None
    worker.shares["lookup"] = {"spent": 0, "share": 100}
    worker.artists["Heard Most"] = artist_info("Heard Most")
    lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert lastfm.budget_left(lastfm.PERSON) == 99 and lastfm.share()["spent"] == 1
    cur.execute("SELECT node_pubkey, spent, frees_at IS NOT NULL FROM lastfm_shares ORDER BY node_pubkey")
    assert cur.fetchall() == [(NODE_KEY, 100, True), (rotated, 1, False)]


def test_the_times_the_worker_names_are_kept_on_this_machines_clock(cur, worker):
    """This machine's clock half a minute ahead of the Worker's — inside the
    minute a request is good for, so none is refused as stale. Its answer
    says its time, and the time its refusal names is kept on this machine's
    clock: the lane waits for the instant the Worker meant, where read as
    is, it would have passed here already and the lane would ask again."""
    worker.clock_lead = -30
    worker.shares["lookup"] = {"spent": 100, "share": 100}
    worker.frees_at = datetime.now(timezone.utc) - timedelta(seconds=10)      # 20 s on, by the Worker's clock
    with pytest.raises(lastfm.BudgetSpent) as raised:
        lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    here = worker.frees_at + timedelta(seconds=30)
    assert lastfm._skew == -30 and raised.value.frees_at == here
    # read as is, the refusal's time and the word's renewal had passed: the lane open, to be refused again
    assert lastfm.budget_left(lastfm.PERSON) == 0 and lastfm.budget_left(lastfm.BACKGROUND) == 0
    assert lastfm.held_back(lastfm.PERSON).frees_at == here


def test_the_networks_full_lane_holds_the_node_until_its_window_frees(cur, worker):
    frees = (datetime.now(timezone.utc) + timedelta(hours=5)).replace(microsecond=0)
    worker.next = [(503, {"error": "spent", "lane": "history",
                          "frees_at": frees.isoformat().replace("+00:00", "Z")})]
    with pytest.raises(lastfm.BudgetSpent) as raised:
        lastfm.LastFmService(lastfm.HISTORY).recent_tracks_page(dict(SESSION), None, None)
    assert raised.value.frees_at == frees
    assert _shares(cur) == {"history": (0, None, True)} and lastfm.budget_left(lastfm.HISTORY) == 0
    assert _cooldown(cur) is None                     # a full lane is no refusal of the node


@pytest.mark.parametrize("status, error", [(503, "stopped"), (401, "signature"), (403, "denied")])
def test_a_stop_or_a_refusal_of_the_node_arms_the_cooldown_and_escalates(cur, worker, status, error):
    worker.next = [(status, {"error": error}), (status, {"error": error})]
    for _ in range(2):
        with pytest.raises(lastfm.SourceRefused):
            lastfm.LastFmService(lastfm.BACKGROUND).get_artist_info("Heard Most", ("info",))
    strikes, left, reason = _cooldown(cur)
    assert strikes == 2 and left > _WINDOW and reason == f"the Last.fm proxy refused: {error}"
    assert _ledger(cur) == {}


def test_a_read_clears_the_cooldown_and_a_scrobble_does_not(cur, worker):
    """Last.fm's error 33 stops the reads alone while the scrobbles go on:
    a scrobble's answer says nothing of the reads."""
    api_cooldown.arm("lastfm", "the Last.fm proxy refused: stopped")
    lastfm.scrobble(dict(SESSION), [{"artist": "A", "track": "B", "timestamp": 1_700_000_000}])
    assert api_cooldown.cooling_down("lastfm") is not None and _cooldown(cur) is not None
    worker.artists["Heard Most"] = artist_info("Heard Most")
    lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert api_cooldown.cooling_down("lastfm") is None and _cooldown(cur) is None


# -- an attempt that never left -------------------------------------------------

@pytest.mark.parametrize("kind", ["no name", "refused", "handshake"])
def test_an_outage_spends_nothing_and_arms_the_first_window(cur, route, kind):
    """REL-038 F1: the background's first batch on a node with no route out
    — one top-set artist, two attempts (one retry), neither reaching the
    Worker. Nothing is counted; the cooldown holds the passes for its first
    window, the artist stays unmarked for the pass after it."""
    artist = _artist(cur, "Heard Most", listened_secs=3000)
    route.cut(kind)

    out = background_enrichment._step_missing_artists(30)

    assert out == {"processed": 0, "success": 0, "not_found": 0, "errors": 0, "by_mbid": 0,
                   "unavailable": True}
    assert route.asked == 2
    assert _ledger(cur) == {} and lastfm.month_spent() == 0 and _shares(cur) == {}
    strikes, left, reason = _cooldown(cur)
    assert strikes == 0 and timedelta(0) < left <= _WINDOW
    assert reason.startswith("Last.fm unreachable") and "ConnectError" in reason
    assert api_cooldown.cooling_down("lastfm") is not None
    assert not _marked(cur, artist)


def test_an_answer_lost_after_the_request_left_arms_nothing(cur, worker, monkeypatch):
    """The request went out and no answer came back: it may have reached
    Last.fm — no outage, no window, and the batch still ends."""
    import httpx

    def lost(path, envelope, person):
        raise httpx.ReadTimeout("faked after the request left")
    monkeypatch.setattr(lastfm, "_send", lost)
    with pytest.raises(lastfm.SourceUnavailable) as raised:
        lastfm.LastFmService(lastfm.PERSON).get_artist_info("Heard Most", ("info",))
    assert not isinstance(raised.value, lastfm.Unreachable)
    assert _cooldown(cur) is None and api_cooldown.cooling_down("lastfm") is None


def test_the_pages_wait_out_an_outages_window_and_the_next_answer_clears_it(cur, worker, monkeypatch):
    from routers import artists as artists_router
    done = threading.Semaphore(0)
    monkeypatch.setattr(artists_router, "wake_artist_clients", lambda ids: done.release())
    opened, later, after = (_artist(cur, n) for n in ("Opened", "Opened Later", "Opened After"))
    worker.down = True

    assert lastfm.ask_page(opened, "Opened") == "pending"
    assert done.acquire(timeout=30)
    assert [p for p, _ in worker.requests] == ["/v1/artist/info"] * 2
    assert lastfm.ask_page(later, "Opened Later") is None       # the window holds the pages
    assert len(worker.requests) == 2 and _ledger(cur) == {}

    worker.down = False                                         # the route is back,
    api_cooldown._cache["lastfm"] = datetime.now(timezone.utc)  # the window over
    worker.artists["Opened After"] = artist_info("Opened After")
    assert lastfm.ask_page(after, "Opened After") == "pending"
    assert done.acquire(timeout=30)
    assert sorted(worker.log) == [("artist.getInfo", "Opened After"), ("artist.getSimilar", "Opened After"),
                                  ("artist.getTopTags", "Opened After")]
    assert _ledger(cur) == {"person": 3}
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
def test_an_outage_with_a_cold_cache_learns_the_tables_window(cur, left):
    """The start's warm-up failed (main says so and goes on): a refusal
    stands in the table, the cache holds nothing. An outage keeps a day's
    window, or outlasts ten minutes' — either way the cache learns the
    table's deadline, and the strikes stay."""
    cur.execute("INSERT INTO external_api_cooldown (source, cooldown_until, reason, strikes) "
                "VALUES ('lastfm', now() + %(l)s::interval, '29', 6)", {"l": left})
    deadline = api_cooldown.arm("lastfm", "Last.fm unreachable", escalate=False)
    until, strikes = _row(cur)
    assert deadline == until == api_cooldown.cooling_down("lastfm") and strikes == 6
    assert (until - datetime.now(timezone.utc) > _WINDOW) is (left == "1 day")


def test_a_clear_that_fails_leaves_the_cache_with_the_tables_row(cur, monkeypatch):
    """A success whose DELETE fails: the row stands, and so does the guard
    that reads it — the next success clears both."""
    api_cooldown.arm("lastfm", "29")
    real = api_cooldown.db_execute

    def refuse_delete(sql, params=None):
        if sql.startswith("DELETE"):
            raise RuntimeError("the database went away")
        return real(sql, params)
    monkeypatch.setattr(api_cooldown, "db_execute", refuse_delete)
    with pytest.raises(RuntimeError):
        api_cooldown.clear("lastfm")
    assert _row(cur) is not None and api_cooldown.cooling_down("lastfm")

    monkeypatch.setattr(api_cooldown, "db_execute", real)
    api_cooldown.clear("lastfm")
    assert _row(cur) is None and not api_cooldown.cooling_down("lastfm")


def test_arms_at_once_leave_the_cache_with_the_tables_deadline(cur):
    """A page's outage, the background's and two refusals at the same
    moment: what the hot-path guard reads is what the table kept."""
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
    until, strikes = _row(cur)
    assert strikes == 2 and api_cooldown._cache["lastfm"] == until


# -- the schema ----------------------------------------------------------------------

def test_the_delta_is_the_baselines_blocks_and_runs_again_as_a_no_op(cur):
    """The delta brings a node that ran the files before it to 001's: the
    Worker's lanes, the share it said, the scrobbles' outbox, the history's
    older listens — and the refusal's own deadline of 101 gone with its one
    reader. Run again, it changes nothing."""
    (delta_file,) = MIGRATIONS.glob("*_lastfm_worker.sql")
    delta = delta_file.read_text(encoding="utf-8")
    baseline = (MIGRATIONS / "001_initial.sql").read_text(encoding="utf-8")
    blocks = [b.strip() for b in delta.split("\n\n") if b.strip().startswith(("DO $$", "CREATE TABLE"))]
    assert len(blocks) == 3 and all(b in baseline for b in blocks)
    assert "older_left     INTEGER CHECK (older_left > 0)" in baseline
    assert "refused_until" not in baseline

    def shape():
        cur.execute("""SELECT table_name, column_name, data_type, is_nullable, column_default
                         FROM information_schema.columns
                        WHERE table_name IN ('lastfm_shares', 'lastfm_outbox', 'lastfm_import',
                                             'external_api_cooldown')
                        ORDER BY table_name, column_name""")
        return cur.fetchall()

    def lanes():
        cur.execute("SELECT enum_range(NULL::lastfm_lane)::text, enum_range(NULL::lastfm_share_lane)::text")
        return cur.fetchone()
    assert lanes() == ("{person,background,history,scrobble,nowplaying}",
                       "{lookup,history,scrobble,connect,nowplaying}")
    fresh = shape()
    assert not [c for c in fresh if c[1] == "refused_until"]

    # a node that ran 101
    cur.execute("ALTER TABLE external_api_cooldown ADD COLUMN refused_until TIMESTAMP WITH TIME ZONE")
    cur.execute(delta)
    assert shape() == fresh
    cur.execute(delta)
    assert shape() == fresh and lanes()[1] == "{lookup,history,scrobble,connect,nowplaying}"
