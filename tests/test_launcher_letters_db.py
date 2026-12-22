"""The letters of a launcher's database (desktop/db_init, LAUNCHER-LOCALE-1),
on a real PostgreSQL: pg_trgm asks the C library which characters are
letters, and under the LC_CTYPE C a launcher made its database with until
0.3.18 no name outside ASCII had a trigram.

A new database is made with LETTERS; one of an earlier release is given them
in place at the start — its catalog row, then its trigram indexes, no row of
a table — and a start cut short anywhere is finished by the next one, of this
release or an earlier. A machine without the locale keeps C and says so."""

import logging
import sys
from pathlib import Path

import psycopg2
import psycopg2.extensions
import pytest
from psycopg2 import sql

from desktop import db_init
from tests import conftest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

# How create_database made it until 0.3.18
EARLIER = sql.SQL("LOCALE_PROVIDER icu ICU_LOCALE 'und' LOCALE 'C'")
TEMPLATE, NODE = "sautium_test_letters_made", "sautium_test_letters_node"
NAMES = ["Океан Ельзи", "Скрябін", "椎名林檎", "宇多田ヒカル", "Sade", "Björk"]


class Killed(Exception):
    """The process ended before a statement."""


def _dsn(name: str) -> str:
    return psycopg2.extensions.make_dsn(dbname=name, **conftest.PG)


def _run(name: str, statement, params=None) -> list:
    conn = psycopg2.connect(_dsn(name))
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall() if cur.description else []
    finally:
        conn.close()


def _drop(admin, name: str) -> None:
    admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="module")
def admin():
    """The cluster administrator's cursor, TEMPLATE beside it: a node's
    database as an earlier release made it, with a few names."""
    conn = conftest._admin()
    if conn is None:
        pytest.skip("no PostgreSQL for a scratch database")
    with conn.cursor() as cur:
        cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if not cur.fetchone()[0]:
            pytest.skip("the step is a superuser's")
        _drop(cur, TEMPLATE)
        cur.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING UTF8 {}").format(
            sql.Identifier(TEMPLATE), EARLIER))
        made = psycopg2.connect(_dsn(TEMPLATE))
        db_init.apply_migrations(made)
        with made.cursor() as c:
            c.executemany("INSERT INTO artists (id, name) VALUES (gen_random_uuid(), %s)", [(n,) for n in NAMES])
        made.commit()
        made.close()
        yield cur
        _drop(cur, NODE)
        _drop(cur, TEMPLATE)
    conn.close()


@pytest.fixture
def node(admin) -> str:
    _new_node(admin)
    return NODE


def _new_node(admin) -> None:
    _drop(admin, NODE)
    admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(NODE), sql.Identifier(TEMPLATE)))


def _start(monkeypatch, cut_before: int = 0, **kw) -> tuple:
    """The step as a launcher's start takes it (settle_engine) on NODE: what
    it says and the statements it ran. `cut_before`: the process ends before
    its n-th statement."""
    real, ran = psycopg2.connect, []

    class Cursor(psycopg2.extensions.cursor):
        def execute(self, query, vars=None):
            text = query.as_string(self) if isinstance(query, sql.Composable) else query
            if len(ran) + 1 == cut_before:
                raise Killed(text)
            ran.append(" ".join(text.split()))
            return super().execute(query, vars)

    with monkeypatch.context() as m:
        m.setattr(db_init.psycopg2, "connect", lambda **_k: real(_dsn(NODE), cursor_factory=Cursor))
        said = db_init.settle_engine("unused", **kw)
    return said, ran


def _state() -> tuple:
    """Its LC_CTYPE, whether its indexes fit the server, and whether its
    canon has to decide again (LETTERS_GIVEN)."""
    return _run(NODE, """SELECT datctype, datcollversion = pg_database_collation_actual_version(oid),
                                EXISTS (SELECT 1 FROM _schema_migrations WHERE filename = %s)
                           FROM pg_database WHERE datname = current_database()""", (db_init.LETTERS_GIVEN,))[0]


BEFORE, CUT, SETTLED = ("C", True, False), (db_init.LETTERS, False, True), (db_init.LETTERS, True, True)


def _files() -> dict:
    """{table or index: its file}: a rewritten one has a new one."""
    return dict(_run(NODE, """SELECT c.relname, c.relfilenode FROM pg_class c
                                JOIN pg_namespace n ON n.oid = c.relnamespace
                               WHERE n.nspname = 'public' AND c.relkind IN ('r', 'i')"""))


def _found(name: str, by_index: bool = True) -> list:
    """The name each misspelt one finds: by the trigram index — a bitmap scan
    alone, so by no other index — or by reading every row."""
    conn = psycopg2.connect(_dsn(name))
    try:
        with conn.cursor() as cur:
            for path in ("indexscan", "indexonlyscan", "seqscan" if by_index else "bitmapscan"):
                cur.execute(f"SET enable_{path} = off")
            found = []
            for q in ("океан елзи", "Скрябин", "椎名 林檎", "sad", "Bjork"):
                cur.execute("SELECT max(name) FROM artists WHERE name %% %s", (q,))
                found.append(cur.fetchone()[0])
            return found
    finally:
        conn.close()


FOUND = ["Океан Ельзи", "Скрябін", "椎名林檎", "Sade", "Björk"]
BLIND = [None, None, None, "Sade", "Björk"]
TRIGRAMS = "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND indexdef LIKE '%_trgm_ops%'"


def test_a_new_database_reads_the_letters_of_every_script_and_keeps_the_order_of_text(admin):
    _drop(admin, NODE)
    admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING UTF8 {}").format(
        sql.Identifier(NODE), db_init.launcher_locale(admin)))
    for name in (TEMPLATE, NODE):
        _run(name, "CREATE EXTENSION IF NOT EXISTS pg_trgm")
    same = "SELECT similarity('модель', 'модель'), similarity('モデル', 'モデル'), similarity('model', 'model')"
    assert _run(TEMPLATE, same) == [(0, 0, 1)] and _run(NODE, same) == [(1, 1, 1)]
    assert _run(NODE, """SELECT datlocprovider, datcollate, datctype, datlocale FROM pg_database
                          WHERE datname = current_database()""") == [("i", "C", db_init.LETTERS, "und")]
    order = "SELECT string_agg(x, ' ' ORDER BY x) FROM unnest('{b,B,a,é,z,я,Ё,А,ї,日,_,1}'::text[]) x"
    assert _run(NODE, order) == _run(TEMPLATE, order)


def test_nothing_but_a_trigram_depends_on_the_letters(admin, node, monkeypatch):
    """What an index of the schema is built by, over every character of the
    basic plane: the trigram indexes alone are rebuilt because the rest
    answers the same."""
    reads = """SELECT md5(string_agg(lower(c), '' ORDER BY i)), md5(string_agg(upper(c), '' ORDER BY i)),
                      md5(string_agg(f_unaccent(c), '' ORDER BY i)),
                      md5(string_agg((c ~ '\\w')::text || (c ~ '[[:alnum:]]')::text || (c ~ '\\s')::text, ''
                                     ORDER BY i))
                 FROM (SELECT i, chr(i) AS c FROM generate_series(1, 65535) i
                        WHERE i NOT BETWEEN 55296 AND 57343) x"""
    before = _run(NODE, reads)
    assert _start(monkeypatch)[0] is None
    assert _state() == SETTLED
    assert _run(NODE, reads) == before


def test_an_earlier_releases_database_is_given_its_letters_in_place_once(admin, node, monkeypatch, caplog):
    assert _state() == BEFORE and _found(NODE) == BLIND
    trigrams = {name for (name,) in _run(NODE, TRIGRAMS)}
    assert len(trigrams) > 5 and "idx_artists_name_trgm" in trigrams
    before = _files()

    caplog.set_level(logging.INFO, logger="desktop.db_init")
    said, swept = [], []
    failure, _ = _start(monkeypatch, progress_cb=said.append, before_rebuild=lambda: swept.append(said[:]))
    assert failure is None and _state() == SETTLED
    assert _found(NODE) == _found(NODE, by_index=False) == FOUND
    # The trigram indexes and nothing else: no table, no other index
    after = _files()
    assert {name for name in before if after[name] != before[name]} == trigrams
    # What could write goes first; no new engine is spoken of where none came
    assert swept == [[]]
    assert said == [f"Rebuilding text indexes — once ({n} of {len(trigrams)})…"
                    for n in range(1, len(trigrams) + 1)]

    said.clear()
    failure, ran = _start(monkeypatch, progress_cb=said.append,
                          before_rebuild=lambda: pytest.fail("swept with nothing to rebuild"))
    assert failure is None and said == [] and _files() == after
    assert len(ran) == 2                     # its letters, what it was made under


def test_a_start_cut_anywhere_is_finished_by_the_next(admin, monkeypatch):
    _new_node(admin)
    _, whole = _start(monkeypatch)
    assert any(s.startswith("REINDEX") for s in whole) and "REFRESH COLLATION VERSION" in whole[-1]
    given = whole.index("COMMIT") + 1
    for n in range(1, len(whole) + 1):
        _new_node(admin)
        with pytest.raises(Killed):
            _start(monkeypatch, cut_before=n)
        # The letters, the version that says the rebuild is due and the row
        # that wakes the canon: all three or none
        assert _state() == (BEFORE if n <= given else CUT), whole[n - 1]
        said, ran = _start(monkeypatch)
        assert said is None and _state() == SETTLED, whole[n - 1]
        assert sum(s.startswith("REINDEX") for s in ran) == sum(s.startswith("REINDEX") for s in whole)
        assert _found(NODE) == FOUND, whole[n - 1]


def test_an_index_that_cannot_be_rebuilt_is_named_and_asked_again_by_the_next_start(admin, node, monkeypatch):
    broken = "CREATE OR REPLACE FUNCTION zz_name(t text) RETURNS text IMMUTABLE LANGUAGE plpgsql AS $$ BEGIN {} END $$"
    _run(NODE, broken.format("RETURN t;"))
    _run(NODE, "CREATE INDEX zz_artists_name ON artists USING gin (zz_name(name) gin_trgm_ops)")
    _run(NODE, broken.format("RAISE EXCEPTION 'no name';"))
    failure, _ = _start(monkeypatch)
    assert failure == ("The database didn't start: an index could not be rebuilt "
                       "(public.zz_artists_name: no name). Nothing was deleted.")
    assert _state() == CUT
    _run(NODE, broken.format("RETURN t;"))
    assert _start(monkeypatch)[0] is None and _state() == SETTLED and _found(NODE) == FOUND


def test_an_earlier_release_after_a_cut_start_rebuilds_every_text_index(admin, node, monkeypatch):
    """0.3.15 to 0.3.18 know no pending letters: they read another version."""
    with pytest.raises(Killed):
        _start(monkeypatch, cut_before=15)
    assert _state() == CUT
    before = _files()
    conn = psycopg2.connect(_dsn(NODE))
    conn.autocommit = True
    with monkeypatch.context() as m, conn.cursor() as cur:
        m.setattr(db_init, "_LETTERS_PENDING", "+a mark it does not know")
        assert db_init.fit_database(cur) is None
        cur.execute(db_init._COLLATION_INDEXES)
        text_indexes = {name for _, name in cur.fetchall()}
    # Its runner reads the marks beside its files' names, and this one is no
    # file it lacks
    conn.autocommit = False
    assert db_init.apply_migrations(conn) == 0 and not db_init.adopt_baseline(conn)
    conn.close()
    after = _files()
    assert {name for (name,) in _run(NODE, TRIGRAMS)} < text_indexes
    assert {name for name in before if after[name] != before[name]} == text_indexes
    assert _state() == SETTLED and _found(NODE) == FOUND
    # This release's next start has nothing left to do
    assert _start(monkeypatch)[0] is None and _files() == after


def test_a_database_of_another_engine_too_is_rebuilt_whole_once(admin, node, monkeypatch):
    """A Mac that ran Homebrew's PostgreSQL: another ICU's order, and no letters."""
    admin.execute("UPDATE pg_database SET datcollversion = '0.1' WHERE datname = %s", (NODE,))
    said, ran = _start(monkeypatch)
    assert said is None and _state() == SETTLED and _found(NODE) == FOUND
    assert sum(s.startswith("REINDEX") for s in ran) > 50


def test_a_database_the_start_stops_at_is_not_touched(admin, node, monkeypatch):
    _run(NODE, "UPDATE pg_extension SET extversion = '99.0.0' WHERE extname = 'vector'")
    said, _ = _start(monkeypatch)
    assert said.endswith("Nothing was changed — update Sautium.") and _state() == BEFORE


def test_a_machine_without_the_locale_keeps_c_says_so_and_is_mended_once_it_has_it(admin, node, monkeypatch, caplog):
    databases = "SELECT oid, datname FROM pg_database ORDER BY 1"
    before = _run("postgres", databases)
    with monkeypatch.context() as m:
        m.setattr(db_init, "LETTERS", "xx_XX.UTF-8")
        assert db_init.launcher_locale(admin).as_string(admin).endswith("LC_CTYPE 'C'")
        caplog.clear()
        assert _start(monkeypatch)[0] is None and _state() == BEFORE and _found(NODE) == BLIND
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
            'This machine has no locale xx_XX.UTF-8 (invalid LC_CTYPE locale name: "xx_XX.UTF-8"): fuzzy '
            "matching sees no letter outside ASCII"]
    assert _run("postgres", databases) == before     # the question makes nothing
    assert _start(monkeypatch)[0] is None and _state() == SETTLED and _found(NODE) == FOUND


def test_a_database_no_migration_made_yet_has_nothing_to_decide_again(admin, monkeypatch):
    """A first run cut before its migrations, on an earlier release; and one
    made with letters is never given them."""
    for locale in (EARLIER, db_init.launcher_locale(admin)):
        _drop(admin, NODE)
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING UTF8 {}").format(
            sql.Identifier(NODE), locale))
        assert _start(monkeypatch)[0] is None
        conn = psycopg2.connect(_dsn(NODE))
        db_init.apply_migrations(conn)
        conn.commit()
        conn.close()
        assert _start(monkeypatch)[0] is None and _state() == (db_init.LETTERS, True, False)


def test_a_node_makes_its_database_by_its_own_cluster(admin, monkeypatch):
    """The launcher's cluster is C's; Docker's has letters of its own."""
    admin.execute("SELECT datctype FROM pg_database WHERE datname = 'template0'")
    here = admin.fetchone()[0]
    monkeypatch.setattr(db_init, "C_LETTERS", ("another",))
    assert db_init.node_locale(admin).as_string(admin) == ""
    monkeypatch.setattr(db_init, "C_LETTERS", (here,))
    assert (db_init.node_locale(admin).as_string(admin)
            == f"LOCALE_PROVIDER icu ICU_LOCALE 'und' LC_COLLATE 'C' LC_CTYPE '{db_init.LETTERS}'")


def test_the_backend_decides_again_once_where_letters_were_given_and_nowhere_else(admin, node, monkeypatch, caplog):
    """apply_pending with every other step taken as done: a Docker node, or
    one made with letters, holds no mark and is left alone."""
    db_migrate = pytest.importorskip("db_migrate")
    import seed_import
    from canon import letters
    from config import settings
    for key, value in dict(postgres_host=conftest.PG["host"], postgres_port=conftest.PG["port"],
                           postgres_user=conftest.PG["user"], postgres_password=conftest.PG["password"],
                           postgres_db=NODE).items():
        monkeypatch.setattr(settings, key, value)
    marked = db_migrate._marked
    monkeypatch.setattr(db_migrate, "_marked", lambda c, step: (
        marked(c, step) if step in (db_init.LETTERS_GIVEN, "trigram_letters_v1") else True))
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    ran = []
    monkeypatch.setattr(letters, "run", lambda: ran.append(1) or {"artists_woken": 4})
    done = "SELECT count(*) FROM _schema_migrations WHERE filename = 'trigram_letters_v1'"

    assert "letters" not in db_migrate.apply_pending() and ran == [] and _run(NODE, done) == [(0,)]
    assert _start(monkeypatch)[0] is None
    with caplog.at_level(logging.INFO, logger="db_migrate"):
        assert db_migrate.apply_pending()["letters"] == {"artists_woken": 4}
    assert ran == [1] and _run(NODE, done) == [(1,)]
    assert "letters" not in db_migrate.apply_pending() and ran == [1]
