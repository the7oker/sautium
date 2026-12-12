"""The switch across processes (LISTEN-YIELD-1): the backend holds
PLAYBACK_LOCK_KEY while HQPlayer plays on this machine and says each edge on
LISTENING_CHANNEL (backup.PlaybackSignal); a launcher's passes follow it
(load_meter.PlaybackLockFollower) and a backup child waits on it
(backup.PlaybackHold) — on a real PostgreSQL, where a session's death
releases its lock.

- the lock moves at the switch's edge, and each move is said;
- a waiter's momentary shared hold delays the take, never loses it;
- the follower reads a held lock at its first look, goes on at the release,
  and goes on when the backend's session dies;
- backups wait on it together, none waiting on another."""

import threading
import time

import psycopg2
import pytest

from desktop.p2p import load_meter

WAIT = 5.0
KEY = load_meter.PLAYBACK_LOCK_KEY


def _until(pred, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def db(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    yield conn
    conn.close()


def _holders(db) -> list:
    """Who holds the playback lock: (pid, mode) per session."""
    with db.cursor() as cur:
        cur.execute("SELECT pid, mode FROM pg_locks WHERE locktype = 'advisory' AND granted "
                    "AND classid = 0 AND objid = %s AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database())", (KEY,))
        return cur.fetchall()


@pytest.fixture
def signal(scratch_dsn):
    from backup import PlaybackSignal
    switch = load_meter.Listening()
    sig = PlaybackSignal(scratch_dsn, switch)
    sig.switch = switch
    yield sig
    sig.close()


@pytest.fixture
def heard(scratch_dsn):
    """Every payload said on LISTENING_CHANNEL from here on."""
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f"LISTEN {load_meter.LISTENING_CHANNEL}")
    said = []

    def read():
        conn.poll()
        said.extend(n.payload for n in conn.notifies)
        conn.notifies.clear()
        return said

    yield read
    conn.close()


def test_the_lock_moves_at_the_switch_s_edge_and_each_move_is_said(signal, db, heard):
    assert _holders(db) == []
    signal.switch.set(True)
    assert _until(lambda: [m for _, m in _holders(db)] == ["ExclusiveLock"])
    assert _until(lambda: heard() == ["1"])
    signal.switch.set(False)
    assert _until(lambda: _holders(db) == [])
    assert _until(lambda: heard() == ["1", "0"])


def test_a_waiter_s_momentary_hold_delays_the_take_and_never_loses_it(signal, db, scratch_dsn):
    waiter = psycopg2.connect(scratch_dsn)
    waiter.autocommit = True
    with waiter.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock_shared(%s)", (KEY,))
    signal.switch.set(True)
    time.sleep(0.2)
    assert [m for _, m in _holders(db)] == ["ShareLock"]        # the take waits in the server
    with waiter.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock_shared(%s)", (KEY,))
    assert _until(lambda: [m for _, m in _holders(db)] == ["ExclusiveLock"])
    waiter.close()


def _follower(scratch_dsn, heard=None):
    switch = load_meter.Listening()
    f = load_meter.PlaybackLockFollower(scratch_dsn, switch)
    f.start()
    f.check()                                  # the LISTEN's connect
    return f, switch


def test_the_follower_reads_a_held_lock_at_its_first_look_and_goes_on_at_the_release(signal, db,
                                                                                      scratch_dsn):
    signal.switch.set(True)
    assert _until(lambda: _holders(db))
    f, switch = _follower(scratch_dsn)
    try:
        assert _until(lambda: switch.active)
        signal.switch.set(False)
        assert _until(lambda: not switch.active)
        # The next play: the notification is what the follower is asked at
        signal.switch.set(True)
        assert _until(lambda: [m for _, m in _holders(db)] == ["ExclusiveLock"])
        f.check()
        assert _until(lambda: switch.active)
    finally:
        f.stop()


def test_the_follower_goes_on_when_the_backend_s_session_dies(signal, db, scratch_dsn):
    signal.switch.set(True)
    assert _until(lambda: _holders(db))
    f, switch = _follower(scratch_dsn)
    try:
        assert _until(lambda: switch.active)
        (pid, _), = [h for h in _holders(db) if h[1] == "ExclusiveLock"]
        with db.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
        assert _until(lambda: not switch.active)
        # The music still plays: the backend takes the lock again on a new
        # session, and the follower, asked at the notification, follows
        assert _until(lambda: [h for h in _holders(db) if h[1] == "ExclusiveLock" and h[0] != pid])
        f.check()
        assert _until(lambda: switch.active)
    finally:
        f.stop()


def test_a_follower_s_stop_ends_its_wait_in_the_server(signal, db, scratch_dsn):
    signal.switch.set(True)
    assert _until(lambda: _holders(db))
    f, switch = _follower(scratch_dsn)
    assert _until(lambda: switch.active)
    t = time.monotonic()
    f.stop()
    assert time.monotonic() - t < 2.0 and f._thread is None


def test_backups_wait_on_the_music_together_and_go_on_at_its_stop(signal, db, scratch_dsn):
    from backup import PlaybackHold
    signal.switch.set(True)
    assert _until(lambda: _holders(db))
    holds = [PlaybackHold(scratch_dsn) for _ in range(2)]
    paused, done = [], []

    def wait(hold):
        hold.wait(on_pause=lambda: paused.append(1))
        done.append(time.monotonic())

    threads = [threading.Thread(target=wait, args=(h,), daemon=True) for h in holds]
    for th in threads:
        th.start()
    assert _until(lambda: len(paused) == 2)
    time.sleep(0.1)
    assert done == []
    stopped = time.monotonic()
    signal.switch.set(False)
    for th in threads:
        th.join(WAIT)
    assert len(done) == 2 and min(done) >= stopped
    for h in holds:
        h.close()
    # Nothing plays: a backup goes on at once, saying no pause
    quiet = PlaybackHold(scratch_dsn)
    quiet.wait(on_pause=lambda: pytest.fail("paused while nothing plays"))
    quiet.close()


def test_a_pull_waits_for_the_music_in_no_transaction(scratch_dsn):
    """The inventory's reads before the first batch end before the wait: no
    connection sits idle in a transaction for a listen."""
    from desktop import sync_client as sc
    states = []
    client = sc.SyncClient(api_client=None, db_dsn=scratch_dsn,
                           hold=lambda: states.append(client._conn.get_transaction_status()))
    with client._get_conn().cursor() as cur:
        cur.execute("SELECT count(*) FROM tracks")      # a read: the transaction begins
    assert client._conn.get_transaction_status() == psycopg2.extensions.TRANSACTION_STATUS_INTRANS

    class _Api:
        def sync_pull(self, endpoint, uuids, headers=None):
            return {"items": []}

    client.api = _Api()
    client._pull_and_import_category("audio_features", "audio-features", ["t1"])
    assert states == [psycopg2.extensions.TRANSACTION_STATUS_IDLE]
    client._close_conn()
