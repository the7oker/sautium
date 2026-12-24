"""A restore cut at its swap (OWNER-DATA-1, E6), its room (E8), and what a
restore must not destroy unasked (E10).

The swap is the one part of a restore a power cut can catch between two whole
databases: the live one renamed away, the restored one not yet in its place.
Until 0.3.19 the next start found no database, a launcher made an empty one,
and the restore after that dropped the only copy left. Each cut point is tried
on a real PostgreSQL: the server's connection goes as the statement before it
returns, and what the next start (node_backup.settle_swap) does is read off
the server."""

import re
import sys
import threading
import types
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
    # marked whole: nothing was moved, and the node starts as it was
    (1, {NODE: HAD, STAGING: "restored", PREVIOUS: OLDER}, None, None),
    # the older copy gone, as every restore drops it
    (2, {NODE: HAD, STAGING: "restored"}, None, None),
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
    (1, {NODE: "fresh", STAGING: "restored", PREVIOUS: OLDER}, None, None),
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
    carries no mark, and is never a node's database."""
    nb._drop_database(admin, NODE)
    _made(admin, PREVIOUS, HAD, own=True)
    _made(admin, STAGING, "half")
    assert nb.settle_swap(_of(NODE)) == UNDONE
    assert _says(admin) == {NODE: HAD, STAGING: "half"}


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
    monkeypatch.setattr(nb, "_free_where_kept", lambda _c: 0)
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

def test_the_docker_backend_settles_it_before_anything_reads_the_node(admin, monkeypatch, caplog):
    import entrypoint
    nb._drop_database(admin, NODE)
    nb._drop_database(admin, STAGING)
    _made(admin, PREVIOUS, HAD, own=True)
    monkeypatch.setattr(entrypoint, "settings", types.SimpleNamespace(
        postgres_host=PG["host"], postgres_port=PG["port"], postgres_db=NODE,
        postgres_user=PG["user"], postgres_password=PG["password"],
        database_url=f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{NODE}"))
    monkeypatch.setattr(entrypoint.time, "sleep", lambda _s: pytest.fail("it waited"))
    entrypoint._wait_for_database()
    assert _says(admin) == {NODE: HAD}
    assert UNDONE.words in caplog.text


@pytest.mark.parametrize("settled", [FINISHED, UNDONE, None], ids=["finished", "undone", "a new node"])
def test_the_launcher_makes_an_empty_database_only_where_no_restore_left_one(monkeypatch, settled):
    from desktop import db_init
    ran, there = [], []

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
        there.extend([True] if settled else [])
        return settled
    monkeypatch.setattr(nb, "settle_swap", settle)
    notes, restored = [], []
    db_init.create_database("pw", port=15432, notes=notes, restored=lambda: restored.append(list(ran)))
    assert any("CREATE DATABASE" in q for q in ran) is (settled is None)
    assert notes == ([settled.words] if settled else [])
    # said at once: a step after it may stop this start, and the next finds nothing to finish
    assert restored == ([ran[:ran.index(restored[0][-1]) + 1]] if settled is FINISHED else [])


# ─── Room (E8) ────────────────────────────────────────────────────────────

GB = 1024 ** 3


def test_a_restore_with_no_room_is_refused_before_anything_is_made(admin, backup, monkeypatch):
    nb._drop_database(admin, PREVIOUS)
    nb._drop_database(admin, STAGING)
    _made(admin, NODE, HAD, own=True)
    monkeypatch.setattr(nb, "_free_where_kept", lambda _c: GB // 2)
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
    monkeypatch.setattr(nb, "_free_where_kept", lambda _c: free)
    monkeypatch.setattr(nb, "_db_exists", lambda _c, _name: False)
    if fits:
        nb._room_to_restore(None, {"database": database}, file_size, STAGING)
    else:
        with pytest.raises(nb.Refused):
            nb._room_to_restore(None, {"database": database}, file_size, STAGING)
    assert ("does not say what its database takes" in caplog.text) is warned


def test_a_copy_an_earlier_restore_left_counts_as_room(admin, monkeypatch):
    nb._drop_database(admin, STAGING)
    monkeypatch.setattr(nb, "_free_where_kept", lambda _c: GB)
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
    asked = nb._free_where_kept(admin)
    assert asked > 0
    monkeypatch.setattr(nb.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=len(str(p))))

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, query, *_a): assert query == "SHOW data_directory"
        def fetchone(self): return (str(tmp_path),)
    assert nb._free_where_kept(types.SimpleNamespace(cursor=Cursor)) == len(str(tmp_path))
