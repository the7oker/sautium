"""A restore cut at its swap (OWNER-DATA-1, E6), its room (E8), and what a
restore must not destroy unasked (E10).

The swap is the one part of a restore a power cut can catch between two whole
databases: the live one renamed away, the restored one not yet in its place.
Until 0.3.19 the next start found no database, a launcher made an empty one,
and the restore after that dropped the only copy left. Each cut point is tried
on a real PostgreSQL: the server's connection goes as the statement before it
returns, and what the next start (node_backup.settle_swap) does is read off
the server. Two restores of one database at once (B-634) are begun here too,
every way one begins."""

import ast
import dataclasses
import logging
import re
import subprocess
import sys
import threading
import types
from contextlib import closing
from pathlib import Path

import pytest

from desktop import node_backup as nb

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.sql  # noqa: E402

from tests.test_restore_fit import PG, SEED, _exec, _one, _target as _of  # noqa: E402

TEMPLATE, SOURCE, NODE = "sautium_swap_template", "sautium_swap_source", "sautium_swap_node"
STAGING, PREVIOUS = f"{NODE}__restore", f"{NODE}__previous"
WHOLE = "The last restore was cut off. It was finished: the backup is in place"
KEPT = f", and the database of before it is kept as {PREVIOUS}."
FINISHED = nb.Settled(True, WHOLE + ".")
UNDONE = nb.Settled(False, "The last restore was cut off and was undone: this node's database is as it was before it.")


@pytest.fixture(scope="module")
def admin():
    try:
        conn = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the restore test: {e}")
    conn.autocommit = True
    from desktop import db_init
    nb._drop_database(conn, TEMPLATE)
    with conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE {TEMPLATE}")
    made = psycopg2.connect(dbname=TEMPLATE, **PG)
    db_init.apply_migrations(made)
    made.commit()
    made.close()
    yield conn
    for name in (TEMPLATE, SOURCE, NODE, STAGING, PREVIOUS, f"{NODE}_pre_update", f"{NODE}_failed_update"):
        nb._drop_database(conn, name)
    conn.close()


def _made(admin, name: str, says: str, own: bool = False) -> None:
    """A node's database that says which one it is."""
    nb._drop_database(admin, name)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {name} TEMPLATE {TEMPLATE}")
    _exec(name, [("INSERT INTO genres (id, name) VALUES (gen_random_uuid(), %s)", (says,)),
                 *([("INSERT INTO lastfm_import (username) VALUES ('me')", None)] if own else [])])


def _says(admin) -> dict:
    """{database: which one it is} of what stands under the node's names."""
    with admin.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database WHERE datname = ANY(%s) ORDER BY 1",
                    ([NODE, STAGING, PREVIOUS],))
        held = [r[0] for r in cur.fetchall()]
    return {name: _one(name, "SELECT name FROM genres")[0][0] for name in held}


@pytest.fixture(scope="module")
def backup(admin, tmp_path_factory):
    _made(admin, SOURCE, "restored")
    return nb.create_backup(tmp_path_factory.mktemp("sbk"), target=_of(SOURCE), seed=SEED, username="me")["path"]


def _restore(path, **kw) -> dict:
    with open(path, "rb") as fp:
        reader = nb.BackupReader(fp)
        reader.unlock_with_seeds([SEED])
        return nb.restore_database(reader, _of(NODE), manifest=reader.read_manifest(), replace=True,
                                   file_size=path.stat().st_size, **kw)


def _cut_after(monkeypatch, step: int) -> list:
    """The restore's connection to the server gone as the swap's `step`-th
    statement returns (the mark first, then each drop and rename): the
    process hears it, and can do nothing more."""
    done, swapping = [], []

    def cutting(real):
        def run(admin_conn, *args):
            out = real(admin_conn, *args)
            if swapping:
                done.append((real.__name__, *args))
                if len(done) == step:
                    admin_conn.close()
                    raise psycopg2.OperationalError("server closed the connection unexpectedly")
            return out
        return run
    for name in ("_say_whole", "_drop_database", "_rename_database"):
        monkeypatch.setattr(nb, name, cutting(getattr(nb, name)))
    return swapping


def _cut_restore(path, monkeypatch, step: int) -> None:
    with monkeypatch.context() as m:
        swapping = _cut_after(m, step)
        with pytest.raises(psycopg2.OperationalError, match="closed the connection"):
            _restore(path, before_swap=lambda: swapping.append(True))


HAD, OLDER = "before", "before that"


@pytest.mark.parametrize("step, left, said, settled", [
    # marked whole: nothing was moved, and the node starts as it was; the copy goes
    (1, {NODE: HAD, STAGING: "restored", PREVIOUS: OLDER}, None, {NODE: HAD, PREVIOUS: OLDER}),
    # the older copy gone, as every restore drops it
    (2, {NODE: HAD, STAGING: "restored"}, None, {NODE: HAD}),
    # the live one renamed away and nothing in its place
    (3, {STAGING: "restored", PREVIOUS: HAD}, nb.Settled(True, WHOLE + KEPT), {NODE: "restored", PREVIOUS: HAD}),
    # in its place: only the answer was lost
    (4, {NODE: "restored", PREVIOUS: HAD}, None, None),
], ids=["marked", "older dropped", "live renamed away", "in place"])
def test_a_swap_over_the_owners_data_cut_at_each_statement(admin, backup, monkeypatch, step, left, said, settled):
    nb._drop_database(admin, STAGING)
    _made(admin, NODE, HAD, own=True)
    _made(admin, PREVIOUS, OLDER, own=True)
    _cut_restore(backup, monkeypatch, step)
    assert _says(admin) == left
    assert nb.settle_swap(_of(NODE)) == said
    assert _says(admin) == (settled or left)
    assert nb.settle_swap(_of(NODE)) is None
    assert _says(admin) == (settled or left)


@pytest.mark.parametrize("step, left, said, settled", [
    (1, {NODE: "fresh", STAGING: "restored", PREVIOUS: OLDER}, None, {NODE: "fresh", PREVIOUS: OLDER}),
    (2, {STAGING: "restored", PREVIOUS: OLDER}, FINISHED, {NODE: "restored", PREVIOUS: OLDER}),
    (3, {NODE: "restored", PREVIOUS: OLDER}, None, None),
], ids=["marked", "fresh one dropped", "in place"])
def test_a_swap_over_a_fresh_node_cut_at_each_statement(admin, backup, monkeypatch, step, left, said, settled):
    """A database with nothing of the owner's is dropped, not kept; a copy an
    earlier restore kept is not this one's, stays, and is not named."""
    nb._drop_database(admin, STAGING)
    _made(admin, NODE, "fresh")
    _made(admin, PREVIOUS, OLDER, own=True)
    _cut_restore(backup, monkeypatch, step)
    assert _says(admin) == left
    assert nb.settle_swap(_of(NODE)) == said
    assert _says(admin) == (settled or left)
    assert nb.settle_swap(_of(NODE)) is None


def test_with_no_whole_copy_to_put_in_place_the_one_renamed_away_goes_back(admin):
    """The way back of a failed restore cut in its turn: a half-loaded copy
    is never a node's database. One that says it is a restore's goes; one
    that says nothing (a restore's of before 0.3.22) stays for the next
    restore to drop."""
    nb._drop_database(admin, NODE)
    _made(admin, PREVIOUS, HAD, own=True)
    _made(admin, STAGING, "half")
    assert nb.settle_swap(_of(NODE)) == UNDONE
    assert _says(admin) == {NODE: HAD, STAGING: "half"}
    nb._rename_database(admin, NODE, PREVIOUS)
    nb._say_of(admin, STAGING, nb._FILLING)
    assert nb.settle_swap(_of(NODE)) == UNDONE
    assert _says(admin) == {NODE: HAD}


# ─── The copy a cut leaves beside a database that stands (NODE-LOWS-1, B-596) ──

def _fill_cut(path, monkeypatch) -> None:
    """The process gone while pg_restore fills the copy: the connections
    close, and nothing of the restore's own cleaning up runs."""
    real, held = nb.PgTarget.connect, []

    def connect(self, *a, **kw):
        held.append(real(self, *a, **kw))
        return held[-1]
    with monkeypatch.context() as m:
        m.setattr(nb.PgTarget, "connect", connect)
        m.setattr(nb, "_build_session", lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt))
        m.setattr(nb, "_drop_database", lambda conn, name: None)
        with pytest.raises(KeyboardInterrupt):
            _restore(path)
    for conn in held:
        conn.close()


def test_the_copy_of_a_restore_cut_while_it_was_filled_goes_at_the_next_start(admin, backup, monkeypatch, caplog):
    """A whole database's bytes, held until somebody restored again."""
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    _fill_cut(backup, monkeypatch)
    assert _names(admin) == {NODE, STAGING}
    caplog.set_level("INFO")
    assert nb.settle_swap(_of(NODE)) is None
    assert _says(admin) == {NODE: HAD}
    assert f"{STAGING}, left by a restore that was cut, is removed" in caplog.text


def _names(admin) -> set:
    with admin.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database WHERE datname = ANY(%s)", ([NODE, STAGING, PREVIOUS],))
        return {r[0] for r in cur.fetchall()}


def test_a_copy_that_does_not_say_it_is_a_restores_stays(admin):
    """One made by hand under that name, or by a restore of before 0.3.22:
    the next restore drops it, as it did."""
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    _made(admin, STAGING, "somebody's")
    assert nb.settle_swap(_of(NODE)) is None
    nb._say_of(admin, STAGING, "mine")
    assert nb.settle_swap(_of(NODE)) is None
    assert _says(admin) == {NODE: HAD, STAGING: "somebody's"}


def test_a_restore_at_work_keeps_its_copy_through_a_start_of_the_node(admin, backup):
    """The node starts beside a restore run by hand: before its data, after
    it, and as the copy is about to take the place."""
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    met = []

    def started(phase=None, **_f):
        if phase in (None, "preparing", "migrating"):
            assert nb.settle_swap(_of(NODE)) is None
            met.append((phase, STAGING in _names(admin)))
    assert _restore(backup, progress=started, before_swap=started)["previous"] == PREVIOUS
    assert met == [("preparing", True), ("migrating", True), (None, True)]
    assert _says(admin) == {NODE: "restored", PREVIOUS: HAD}


def test_a_copy_somebody_is_connected_to_stays_and_nobody_is_cut_off(admin, caplog):
    """pg_restore outlives the process that ran it, for a while."""
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    _made(admin, STAGING, "half")
    nb._say_of(admin, STAGING, nb._FILLING)
    at_it = psycopg2.connect(dbname=STAGING, **PG)
    try:
        assert nb.settle_swap(_of(NODE)) is None
        assert f"{STAGING}, left by a restore that was cut, stays" in caplog.text
        with at_it.cursor() as cur:
            cur.execute("SELECT name FROM genres")
            assert cur.fetchone() == ("half",)
    finally:
        at_it.close()
    assert nb.settle_swap(_of(NODE)) is None
    assert _says(admin) == {NODE: HAD}


def test_an_updates_way_back_is_the_host_agents_to_finish(admin):
    """scripts/host_agent.py leaves the name free between its two renames
    too: an older restore's copy must not take the place."""
    nb._drop_database(admin, NODE)
    nb._drop_database(admin, STAGING)
    _made(admin, PREVIOUS, OLDER, own=True)
    copy, failed = f"{NODE}_pre_update", f"{NODE}_failed_update"
    _made(admin, copy, "before the update", own=True)
    _made(admin, failed, "after it", own=True)
    assert nb.settle_swap(_of(NODE)) is None
    assert _says(admin) == {PREVIOUS: OLDER}
    # a copy an update left behind is no way back under way: the restore's cut is settled beside it
    nb._drop_database(admin, failed)
    assert nb.settle_swap(_of(NODE)) == UNDONE
    assert _says(admin) == {NODE: OLDER}
    nb._drop_database(admin, copy)
    agent = (REPO / "scripts" / "host_agent.py").read_text(encoding="utf-8")
    assert 'copy = f"{name}_pre_update"' in agent and 'failed = f"{name}_failed_update"' in agent


@pytest.mark.parametrize("room", [True, False], ids=["restored", "no room"])
def test_a_restore_run_again_after_a_cut_keeps_the_owners_database_and_no_copy_of_the_backup(
        admin, backup, monkeypatch, room):
    """By hand, before any start: the one renamed away goes back first, so it
    is the one kept — and a refusal has changed nothing."""
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    _cut_restore(backup, monkeypatch, 3)
    assert _says(admin) == {STAGING: "restored", PREVIOUS: HAD}
    if room:
        assert _restore(backup)["previous"] == PREVIOUS
        assert _says(admin) == {NODE: "restored", PREVIOUS: HAD}
        return
    monkeypatch.setattr(nb, "free_where_kept", lambda _c: 0)
    with pytest.raises(nb.Refused, match="Nothing was changed"):
        _restore(backup)
    assert _says(admin) == {NODE: HAD}


def test_a_swap_at_work_is_waited_for_and_never_taken_for_a_cut_one(admin):
    nb._drop_database(admin, NODE)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, STAGING, "restored")
    swapping = psycopg2.connect(dbname="postgres", **PG)
    swapping.autocommit = True
    said = []
    with swapping.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (nb.SWAP_LOCK_KEY,))
    nb._say_whole(swapping, STAGING, True)
    start = threading.Thread(target=lambda: said.append(nb.settle_swap(_of(NODE))))
    start.start()
    with admin.cursor() as cur:         # until the start waits for the lock: PostgreSQL tells it no other way
        for _ in range(2000):
            cur.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                        "AND objid = %s", (nb.SWAP_LOCK_KEY,))
            if cur.fetchone()[0]:
                break
        else:
            raise AssertionError("the start did not wait for the swap")
    nb._rename_database(swapping, STAGING, NODE)
    swapping.close()
    start.join(30)
    assert said == [None] and _says(admin) == {NODE: "restored"}


@pytest.mark.parametrize("own", [True, False], ids=["the owner's data", "a fresh node"])
def test_a_swap_that_fails_while_the_server_answers(admin, backup, monkeypatch, own):
    """The restored copy cannot be renamed into place: a database that was
    kept goes back under its name at once; a fresh one was dropped, so the
    restored copy stays, and the next start puts it in place."""
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=own)
    real = nb._rename_database

    def refused(conn, old, new):
        if (old, new) == (STAGING, NODE):
            raise psycopg2.errors.ObjectInUse("being accessed by other users")
        real(conn, old, new)
    with monkeypatch.context() as m:
        m.setattr(nb, "_rename_database", refused)
        with pytest.raises(psycopg2.errors.ObjectInUse):
            _restore(backup)
    if own:
        assert _says(admin) == {NODE: HAD} and nb.settle_swap(_of(NODE)) is None
    else:
        assert _says(admin) == {STAGING: "restored"}
        assert nb.settle_swap(_of(NODE)) == FINISHED
        assert _says(admin) == {NODE: "restored"}


def test_what_else_a_backup_fills_in_is_done_before_the_swap(admin, backup):
    """So a swap a later start finishes left nothing out; and where it fails,
    the database is untouched."""
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    seen = []

    def refused():
        seen.append(_says(admin))
        raise OSError(13, "Permission denied")
    with pytest.raises(OSError):
        _restore(backup, before_swap=refused)
    assert seen == [{NODE: HAD, STAGING: "restored"}] and _says(admin) == {NODE: HAD}


# ─── The starts ───────────────────────────────────────────────────────────

@pytest.fixture()
def docker_start(monkeypatch):
    """The Docker backend's start as far as the database (entrypoint)."""
    import entrypoint
    monkeypatch.setattr(entrypoint, "settings", types.SimpleNamespace(
        postgres_host=PG["host"], postgres_port=PG["port"], postgres_db=NODE,
        postgres_user=PG["user"], postgres_password=PG["password"],
        database_url=f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{NODE}"))
    monkeypatch.setattr(entrypoint.time, "sleep", lambda _s: pytest.fail("it waited"))
    return entrypoint._wait_for_database


def _report() -> list:
    """What the page is told of a cut restore (routers/settings.py), without its moment."""
    return [{k: v for k, v in value.items() if k != "at"}
            for value, in _one(NODE, "SELECT value FROM user_settings WHERE key = 'restore.settled'")]


def test_the_docker_backend_settles_it_before_anything_reads_the_node(admin, docker_start, caplog):
    """And keeps the words for the page: until 2026-12-25 the log alone had them."""
    nb._drop_database(admin, NODE)
    nb._drop_database(admin, STAGING)
    _made(admin, PREVIOUS, HAD, own=True)
    docker_start()
    assert _says(admin) == {NODE: HAD}
    assert UNDONE.words in caplog.text
    assert _report() == [{"finished": False, "words": UNDONE.words}]
    # a later one is told anew, in its own words
    nb._rename_database(admin, NODE, STAGING)
    nb._say_whole(admin, STAGING, False)
    docker_start()
    assert _report() == [{"finished": True, "words": FINISHED.words}]
    docker_start()
    assert _report() == [{"finished": True, "words": FINISHED.words}]


def test_the_docker_backend_has_a_copy_left_beside_its_database_go_and_says_nothing(admin, docker_start):
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    _made(admin, STAGING, "half")
    nb._say_of(admin, STAGING, nb._FILLING)
    docker_start()
    assert _says(admin) == {NODE: HAD} and _report() == []


def test_a_node_whose_own_database_answers_starts_whatever_the_maintenance_one_does(
        admin, docker_start, monkeypatch, caplog):
    _made(admin, NODE, HAD, own=True)

    def away(_target):
        raise psycopg2.OperationalError('FATAL:  database "postgres" does not exist')
    monkeypatch.setattr(nb, "settle_swap", away)
    docker_start()
    assert 'database "postgres" does not exist' in caplog.text


def test_a_backup_never_brings_an_earlier_restores_report(admin, backup, tmp_path):
    """Its moment is another one than any the page was told, so it would be told again as news."""
    _exec(SOURCE, [("INSERT INTO user_settings (key, value) VALUES ('restore.settled', '{}')", None)])
    path = nb.create_backup(tmp_path, target=_of(SOURCE), seed=SEED, username="me")["path"]
    _exec(SOURCE, [("DELETE FROM user_settings WHERE key = 'restore.settled'", None)])
    _made(admin, NODE, "fresh")
    _restore(path)
    assert _report() == []


@pytest.mark.parametrize("settled, stands", [(FINISHED, False), (UNDONE, False), (None, False), (None, True)],
                         ids=["finished", "undone", "a new node", "every other start"])
def test_the_launcher_makes_an_empty_database_only_where_no_restore_left_one(monkeypatch, settled, stands):
    """And asks what a restore left at every start: a copy beside the node's database goes then."""
    from desktop import db_init
    ran, there, asked = [], [True] if stands else [], []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, query, _vars=None):
            self.query = query if isinstance(query, str) else repr(query)
            ran.append(self.query)
        def fetchone(self):
            return (1,) if "pg_roles" in self.query or ("pg_database" in self.query and there) else None

    class Conn:
        cursor = Cursor
        def close(self): pass
    monkeypatch.setattr(db_init.psycopg2, "connect", lambda **_k: Conn())
    monkeypatch.setattr(db_init, "launcher_locale", lambda _cur: psycopg2.sql.SQL(""))
    for name in ("ensure_assistant_role", "revoke_large_object_creation"):
        monkeypatch.setattr(db_init, name, lambda *_a: None)

    def settle(target):
        assert (target.dbname, target.admin_user, target.port) == ("sautium", "postgres", 15432)
        asked.append(True)
        there.extend([True] if settled else [])
        return settled
    monkeypatch.setattr(nb, "settle_swap", settle)
    notes, restored = [], []
    db_init.create_database("pw", port=15432, notes=notes, restored=lambda: restored.append(list(ran)))
    assert any("CREATE DATABASE" in q for q in ran) is (settled is None and not stands) and asked == [True]
    assert notes == ([settled.words] if settled else [])
    # said at once: a step after it may stop this start, and the next finds nothing to finish
    assert restored == ([ran[:ran.index(restored[0][-1]) + 1]] if settled is FINISHED else [])


# ─── Room (E8) ────────────────────────────────────────────────────────────

GB = 1024 ** 3


def test_a_restore_with_no_room_is_refused_before_anything_is_made(admin, backup, monkeypatch):
    nb._drop_database(admin, PREVIOUS)
    nb._drop_database(admin, STAGING)
    _made(admin, NODE, HAD, own=True)
    monkeypatch.setattr(nb, "free_where_kept", lambda _c: GB // 2)
    with pytest.raises(nb.Refused) as said:
        _restore(backup)
    assert re.fullmatch(r"Not enough free space to restore: the backup needs about 1\.\d GB, and 0\.5 GB is free "
                        r"where the database is kept\. Nothing was changed\.", str(said.value)), said.value
    assert _says(admin) == {NODE: HAD}


@pytest.mark.parametrize("database, file_size, free, fits, warned", [
    ({"bytes": 10 * GB}, GB, 13 * GB, True, False), ({"bytes": 10 * GB}, GB, 12.9 * GB, False, False),
    # a backup of before the size was named: refused where its own bytes would
    # not fit, and what it is likely to take is only said
    ({}, 3 * GB, 13.3 * GB, True, False), ({}, 3 * GB, 13 * GB, True, True), ({}, 3 * GB, 4.5 * GB, False, False),
    ({}, None, 0, True, False),                   # nothing to judge it by
    ({"bytes": 10 * GB}, GB, None, True, False),  # the server did not say
])
def test_the_room_a_restore_asks(monkeypatch, caplog, database, file_size, free, fits, warned):
    monkeypatch.setattr(nb, "free_where_kept", lambda _c: free)
    monkeypatch.setattr(nb, "_db_exists", lambda _c, _name: False)
    if fits:
        nb._room_to_restore(None, {"database": database}, file_size, STAGING)
    else:
        with pytest.raises(nb.Refused):
            nb._room_to_restore(None, {"database": database}, file_size, STAGING)
    assert ("does not say what its database takes" in caplog.text) is warned


def test_a_copy_an_earlier_restore_left_counts_as_room(admin, monkeypatch):
    nb._drop_database(admin, STAGING)
    monkeypatch.setattr(nb, "free_where_kept", lambda _c: GB)
    need = {"database": {"bytes": 1000}}
    with pytest.raises(nb.Refused):
        nb._room_to_restore(admin, need, None, STAGING)
    _made(admin, STAGING, "half")
    nb._room_to_restore(admin, need, None, STAGING)


def test_a_backup_names_the_size_of_what_it_carries(admin, backup):
    with open(backup, "rb") as fp:
        reader = nb.BackupReader(fp)
        reader.unlock_with_seeds([SEED])
        size = reader.read_manifest()["database"]["bytes"]
    assert 0 < size <= _one(SOURCE, "SELECT pg_database_size(current_database())")[0][0]


def test_the_server_says_what_is_free_where_it_keeps_its_databases(admin, tmp_path, monkeypatch):
    """Its folder is not this machine's where the server is a container of
    its own; where it is — the launcher's — the folder is read directly."""
    asked = nb.free_where_kept(admin)
    assert asked > 0
    monkeypatch.setattr(nb.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=len(str(p))))

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, query, *_a): assert query == "SHOW data_directory"
        def fetchone(self): return (str(tmp_path),)
    assert nb.free_where_kept(types.SimpleNamespace(cursor=Cursor)) == len(str(tmp_path))


# ─── Two at once (DATA-LOWS-2, B-634) ─────────────────────────────────────

def _cut_out(monkeypatch, file: str, window: str, name: str, **scope):
    """A window's method, cut out of its file: the test image has no
    customtkinter to import it with. desktop.restore names it too."""
    try:
        import customtkinter  # noqa: F401
    except ImportError:
        monkeypatch.setitem(sys.modules, "customtkinter", types.SimpleNamespace(CTkToplevel=object))
    of = next(n for n in ast.parse((REPO / file).read_text(encoding="utf-8")).body
              if isinstance(n, ast.ClassDef) and n.name == window)
    method = next(n for n in of.body if isinstance(n, ast.FunctionDef) and n.name == name)
    scope.update(logger=logging.getLogger("a window"), threading=threading)
    exec(compile(ast.Module([method], []), file, "exec"), scope)
    return scope[name]


@pytest.fixture()
def ways(monkeypatch, backup, tmp_path, capsys):
    """Every way a restore of the node begins: {way: what it said, None where
    it was done}. A node that runs is left as it is where it is refused."""
    from_the_window = _cut_out(monkeypatch, "desktop/launcher.py", "LauncherApp", "_restore_from_backup",
                               closing=closing)
    from_the_set_up = _cut_out(monkeypatch, "desktop/wizard.py", "SetupWizard", "_finish",
                               save_config=lambda _config: None, SettingsError=OSError)
    certificate = _cut_out(monkeypatch, "desktop/wizard.py", "SetupWizard", "_fetch_birth_certificate")
    from desktop import db_init, restore
    from desktop.p2p import birth_cert
    import backup as cli
    for name, value in {"launcher_target": lambda _config=None: _of(NODE), "held_seeds": lambda: [SEED],
                        "identity_dir": lambda: tmp_path, "get_data_dir": lambda: tmp_path}.items():
        monkeypatch.setattr(restore, name, value)
    for name, value in {"pg_target": lambda _db=None: _of(NODE), "held_seeds": lambda _to: [SEED],
                        "identity_dir": lambda: None, "this_machine": lambda: None}.items():
        monkeypatch.setattr(cli, name, value)
    monkeypatch.setattr("serving.hold_secrets", lambda: set())
    stopped_server = []
    for name, value in {"ensure_media_tools": lambda _progress: {}, "full_init": lambda *_a, **_k: None,
                        "stop_postgres": lambda: stopped_server.append(True)}.items():
        monkeypatch.setattr(db_init, name, value)
    monkeypatch.setattr(birth_cert, "ensure_certificate", lambda: object())

    def window():
        done, stopped, texts, shown, states = threading.Event(), [], [], [], {}

        def button(name):
            def configure(state):
                states[name] = state
                if name == "settings" and state == "normal":
                    done.set()
            return types.SimpleNamespace(configure=configure)
        app = types.SimpleNamespace(
            _jobs={}, config={}, _services_ready=True, ui_call=lambda fn: fn(),
            p2p_manager=types.SimpleNamespace(stop=lambda: stopped.append("p2p")),
            service_manager=types.SimpleNamespace(stop_backend=lambda: stopped.append("backend"),
                                                  start_backend=lambda progress_cb: stopped.clear()),
            _btn_open=button("open"), _btn_scan=button("scan"), _btn_settings=button("settings"),
            _set_status=lambda state, text: shown.append((state, text)), _forget_unfinished_restore=lambda: None,
            _show_notes=lambda *_a: None,
            _progress_text=types.SimpleNamespace(configure=lambda text: texts.append(text)))
        from_the_window(app, backup, {"node": {"username": "me"}, "created_at": "2026-12-26T00:00:00Z"})
        assert done.wait(60)
        if shown[-1] != ("error", "Restore failed"):
            return None
        assert stopped == [] and app.p2p_manager is not None and set(states.values()) == {"normal"}
        return texts[-1]

    def console():
        try:
            assert cli.main(["restore", str(backup), "--replace", "--yes"]) == 0
        except SystemExit as end:
            return end.code.removeprefix("error: ")

    def first_start():
        done, said = threading.Event(), []
        shown = types.SimpleNamespace(configure=lambda **_k: None, start=lambda: None)
        stopped_server.clear()
        from_the_set_up(types.SimpleNamespace(
            _account={"restore": True}, _restore={"path": backup}, _birth_preset="", config={}, start_notes=[],
            _progress_label=shown, _progress_bar=shown, btn_next=shown, btn_back=shown, _report_row=None,
            _say_error=lambda _text: None, _status=lambda *_a, **_k: None, ui_call=lambda fn: fn(),
            _first_run_told=lambda: None, _fetch_birth_certificate=certificate, _init_complete=done.set,
            _init_failed=lambda why: (said.append(why), done.set())))
        assert done.wait(60)
        # a set-up that failed stops its server, never under the restore at work on it
        assert bool(stopped_server) is (bool(said) and said != [AT_WORK])
        return said[0] if said else None
    return {"window": window, "console": console, "first start": first_start}


WAYS = ("window", "console", "first start")
AT_WORK = ("Another restore of this database is under way. Wait until it has finished. This one did not start, "
           "and nothing was changed.")


@pytest.mark.parametrize("first, second", [(a, b) for a in WAYS for b in WAYS])
def test_a_second_restore_is_refused_whichever_way_each_began(admin, ways, monkeypatch, first, second):
    """It dropped the copy the first one filled, and that one failed."""
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    filling, go, said = threading.Event(), threading.Event(), []

    def stands(*_a):
        if not filling.is_set():
            filling.set()
            assert go.wait(60)
        return {}
    monkeypatch.setattr(nb, "_build_session", stands)
    begun = threading.Thread(target=lambda: said.append(ways[first]()))
    begun.start()
    try:
        assert filling.wait(60)
        assert ways[second]() == AT_WORK
        assert _names(admin) == {NODE, STAGING} and not said
    finally:
        go.set()
        begun.join(120)
    assert said == [None] and _says(admin) == {NODE: "restored", PREVIOUS: HAD}


def test_one_begun_amid_the_firsts_swap_is_refused_at_once(admin, backup, monkeypatch):
    """The node's name is free for that moment: a second waited it out, did all
    its work, and failed at the end on the name it had taken for free."""
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    moved, go, second = threading.Event(), threading.Event(), []
    real = nb._rename_database

    def stands(conn, old, new):
        real(conn, old, new)
        if (old, new) == (NODE, PREVIOUS) and not moved.is_set():
            moved.set()
            assert go.wait(60)

    def begin():
        try:
            second.append(_restore(backup)["previous"])
        except (nb.Refused, psycopg2.Error) as e:
            second.append(str(e))
    monkeypatch.setattr(nb, "_rename_database", stands)
    runs = [threading.Thread(target=_restore, args=(backup,)), threading.Thread(target=begin)]
    runs[0].start()
    try:
        assert moved.wait(60) and NODE not in _names(admin)
        runs[1].start()
        runs[1].join(10)
    finally:
        go.set()
        for run in runs:
            run.join(120)
    assert _says(admin) == {NODE: "restored", PREVIOUS: HAD} and second == [AT_WORK]


def test_a_failed_set_up_stops_its_server_only_where_no_restore_is_at_work(admin, ways, monkeypatch):
    """Whatever it failed at: the server may be one an earlier set-up left
    running, with a console's restore at work on it. None begins as it stops."""
    from desktop import db_init, restore
    stops = []

    def stop():
        with pytest.raises(nb.RestoreAtWork):
            nb.hold_restore(_of(NODE))
        stops.append(True)
    monkeypatch.setattr(db_init, "stop_postgres", stop)
    with closing(nb.hold_restore(_of(NODE))):
        restore.stop_server({})
        assert stops == []
    _place_is_free(admin)
    restore.stop_server({})
    assert stops == [True]


def _place_is_free(admin, name: str = NODE) -> None:
    """Once the server has let go of what a session that ended held."""
    with admin.cursor() as cur:
        for ask in ("pg_advisory_lock", "pg_advisory_unlock"):
            cur.execute(f"SELECT {ask}(%s, hashtext(%s))", (nb.RESTORING_LOCK_KEY, name))


@pytest.mark.parametrize("phase", ["preparing", "building", "swapping"])
def test_a_restore_that_was_killed_leaves_its_place_to_the_next(admin, backup, phase):
    """In a process of its own, killed outright: pg_restore is left at work."""
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    first = subprocess.Popen([sys.executable, "-c", (
        "import sys\n"
        "from pathlib import Path\n"
        "from tests import test_restore_swap_db as t\n"
        "def stands(phase, **_f):\n"
        "    if phase == sys.argv[2]:\n"
        "        print('at it', flush=True)\n"
        "        sys.stdin.read()\n"
        "t._restore(Path(sys.argv[1]), progress=stands)\n"), str(backup), phase],
        cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert first.stdout.readline() == "at it\n"
        with pytest.raises(nb.Refused) as said:
            _restore(backup)
        assert str(said.value) == AT_WORK and _names(admin) == {NODE, STAGING}
    finally:
        first.kill()
        first.communicate()
    _place_is_free(admin)
    assert _restore(backup)["previous"] == PREVIOUS
    assert _says(admin) == {NODE: "restored", PREVIOUS: HAD}


@pytest.fixture()
def plain(admin):
    """A login that is no superuser, as the node's own is on a launcher."""
    with admin.cursor() as cur:
        cur.execute("DROP ROLE IF EXISTS sautium_swap_plain")
        cur.execute("CREATE ROLE sautium_swap_plain LOGIN NOSUPERUSER PASSWORD 'plain'")
    yield dataclasses.replace(_of(NODE), user="sautium_swap_plain", password="plain")
    with admin.cursor() as cur:
        cur.execute("DROP ROLE sautium_swap_plain")


def test_the_place_is_one_whoever_the_login_is(admin, plain):
    for first, second in ((_of(NODE), plain), (plain, _of(NODE)), (plain, plain)):
        with closing(nb.hold_restore(first)):
            with pytest.raises(nb.Refused, match="Another restore of this database is under way"):
                nb.hold_restore(second)
            nb.hold_restore(dataclasses.replace(second, dbname=SOURCE)).close()     # another database's is its own
        _place_is_free(admin)
        nb.hold_restore(second).close()
        _place_is_free(admin)


def test_a_start_that_removes_a_cut_ones_copy_is_waited_for_and_no_reason_to_refuse(admin):
    """The node starts again and the person restores again: the start holds
    every restore off for the moment its DROP takes (_drop_left)."""
    start = psycopg2.connect(dbname="postgres", **PG)
    start.autocommit = True
    with start.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (nb.RESTORE_LOCK_KEY,))
        assert cur.fetchone() == (True,)
    places = []
    asking = threading.Thread(target=lambda: places.append(nb.hold_restore(_of(NODE))))
    asking.start()
    with admin.cursor() as cur:
        for _ in range(2000):
            cur.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                        "AND objid = %s", (nb.RESTORE_LOCK_KEY,))
            if cur.fetchone()[0]:
                break
        else:
            raise AssertionError("the restore did not wait for the start")
    assert places == []
    start.close()
    asking.join(30)
    [place] = places
    place.close()


@pytest.mark.parametrize("wrong, words", [
    ({"port": 1}, "PostgreSQL does not accept connections. Nothing was changed."),
    ({"password": "another"}, "PostgreSQL refuses the password Sautium has for it. Nothing was changed."),
], ids=["no answer", "the password"])
def test_a_server_that_does_not_let_a_restore_in_is_said_in_words(admin, ways, monkeypatch, caplog, wrong, words):
    """B-596: PostgreSQL's own text, its address and login with it. The log keeps it."""
    from desktop import restore
    import backup as cli
    nb._drop_database(admin, STAGING)
    nb._drop_database(admin, PREVIOUS)
    _made(admin, NODE, HAD, own=True)
    target = dataclasses.replace(_of(NODE), **wrong)
    monkeypatch.setattr(restore, "launcher_target", lambda _config=None: target)
    monkeypatch.setattr(cli, "pg_target", lambda _db=None: target)
    for way in WAYS:
        caplog.clear()
        assert ways[way]() == words
        assert "failed:" in caplog.text
    assert _says(admin) == {NODE: HAD}
