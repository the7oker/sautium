"""The launcher's database fitted to the PostgreSQL that runs it
(desktop/db_init.fit_database, MAC-PG-1 D5/D6), on a real PostgreSQL: a
throwaway database built from the migrations, its catalog rows set to what a
database made under another build holds.

A collation version other than the server's rebuilds every index in the
database's order — and only those: an HNSW index has no collation — then
records the server's version; an index that cannot be rebuilt stops the
start with its name, the version unrecorded. A `vector` catalog newer than
the library stops the start before anything changes. An older one is
updated; a database the migrations have not made yet has none."""

import psycopg2
import pytest

from desktop import db_init
from tests import conftest


@pytest.fixture
def cur(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if not c.fetchone()[0]:
            conn.close()
            pytest.skip("setting the catalog's rows needs a superuser")
        c.execute("""SELECT pg_database_collation_actual_version(oid), datcollversion,
                            (SELECT extversion FROM pg_extension WHERE extname = 'vector')
                       FROM pg_database WHERE datname = current_database()""")
        actual, made, extversion = c.fetchone()
        if actual is None:
            conn.close()
            pytest.skip("this server's collation has no version to drift from")
        yield c
        # The module's database as the next test expects it
        c.execute("UPDATE pg_database SET datcollversion = %s WHERE datname = current_database()", (made,))
        c.execute("UPDATE pg_extension SET extversion = %s WHERE extname = 'vector'", (extversion,))
    conn.close()


def _files(cur) -> dict:
    """{index: its file}: a rebuilt index has a new one."""
    cur.execute("""SELECT c.relname, c.relfilenode FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'""")
    return dict(cur.fetchall())


def _collation_indexes(cur) -> set:
    cur.execute(db_init._COLLATION_INDEXES)
    return {name for _, name in cur.fetchall()}


def _hnsw(cur) -> set:
    cur.execute("""SELECT c.relname FROM pg_class c JOIN pg_am am ON am.oid = c.relam
                    WHERE am.amname = 'hnsw'""")
    return {name for (name,) in cur.fetchall()}


def _made(cur) -> str:
    cur.execute("SELECT datcollversion FROM pg_database WHERE datname = current_database()")
    return cur.fetchone()[0]


def test_a_database_that_fits_costs_one_query_and_changes_nothing(cur):
    before = _files(cur)
    said = []
    assert db_init.fit_database(cur, said.append) is None
    assert said == [] and _files(cur) == before


def test_another_collation_version_rebuilds_the_text_indexes_once_then_records_the_servers(cur):
    cur.execute("SELECT pg_database_collation_actual_version(oid) FROM pg_database "
                "WHERE datname = current_database()")
    actual = cur.fetchone()[0]
    text_indexes, hnsw = _collation_indexes(cur), _hnsw(cur)
    # The schema's text indexes: names, titles, keys (MAC-PG-1 § 3.2)
    assert len(text_indexes) > 50 and {"artists_pkey", "idx_artists_name_key"} & text_indexes == {"idx_artists_name_key"}
    assert hnsw and not hnsw & text_indexes
    cur.execute("UPDATE pg_database SET datcollversion = '0.1' WHERE datname = current_database()")
    before = _files(cur)

    said, swept = [], []
    assert db_init.fit_database(cur, said.append, lambda: swept.append(said[:])) is None
    assert swept == [[]]                     # the sweep before the first rebuild
    after = _files(cur)
    assert {name for name in before if after[name] != before[name]} == text_indexes
    assert said == [f"Rebuilding text indexes for the new database engine — once ({n} of {len(text_indexes)})…"
                    for n in range(1, len(text_indexes) + 1)]
    assert _made(cur) == actual

    said.clear()
    assert db_init.fit_database(cur, said.append, lambda: pytest.fail("swept with nothing to rebuild")) is None
    assert said == [] and _files(cur) == after


def test_the_rebuild_leaves_an_index_a_cut_concurrent_build_left_invalid(cur):
    """A REINDEX would make it valid and keep it for good."""
    cur.execute("CREATE INDEX zz_artists_name ON artists (name)")
    try:
        assert "zz_artists_name" in _collation_indexes(cur)
        cur.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'zz_artists_name'::regclass")
        assert "zz_artists_name" not in _collation_indexes(cur)
    finally:
        cur.execute("DROP INDEX zz_artists_name")


def test_a_vector_catalog_newer_than_the_library_stops_the_start_before_anything_changes(cur):
    cur.execute("SELECT default_version FROM pg_available_extensions WHERE name = 'vector'")
    library = cur.fetchone()[0]
    cur.execute("UPDATE pg_database SET datcollversion = '0.1' WHERE datname = current_database()")
    cur.execute("UPDATE pg_extension SET extversion = '99.0.0' WHERE extname = 'vector'")
    before = _files(cur)
    said = []
    assert db_init.fit_database(cur, said.append) == (
        f"The database didn't start: it was created with pgvector 99.0.0, newer than this release's {library}. "
        "Nothing was changed — update Sautium.")
    assert said == [] and _files(cur) == before and _made(cur) == "0.1"
    cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    assert cur.fetchone()[0] == "99.0.0"


def test_an_older_vector_catalog_is_updated_to_the_library(cur):
    cur.execute("SELECT default_version FROM pg_available_extensions WHERE name = 'vector'")
    library = cur.fetchone()[0]
    if library != "0.8.7":
        # 0.8.6 → 0.8.7's script only comments operators, so it runs over a
        # catalog that is 0.8.7's already; another pair's would create what
        # exists (the Mac's 0.8.2 → 1.0.0 is § 13's run 1, on real catalogs)
        pytest.skip(f"the update is proven here on pgvector 0.8.7's image, not {library}")
    cur.execute("UPDATE pg_extension SET extversion = '0.8.6' WHERE extname = 'vector'")
    assert db_init.fit_database(cur) is None
    cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    assert cur.fetchone()[0] == "0.8.7"


def test_an_index_that_cannot_be_rebuilt_stops_the_start_and_says_which(cur):
    """A unique index holding a key twice — what a misordered index lets in
    while a node runs under another collation library — is the owner's to
    settle: named, nothing removed, the version left to be asked again."""
    cur.execute("CREATE TABLE zz_names (name text)")
    try:
        cur.execute("INSERT INTO zz_names VALUES ('Ångström'), ('Ångström')")
        cur.execute("CREATE INDEX zz_names_name ON zz_names (name)")
        cur.execute("UPDATE pg_index SET indisunique = true WHERE indexrelid = 'zz_names_name'::regclass")
        cur.execute("UPDATE pg_database SET datcollversion = '0.1' WHERE datname = current_database()")
        assert db_init.fit_database(cur) == (
            "The database didn't start: an index could not be rebuilt for the new database engine "
            "(public.zz_names_name: could not create unique index \"zz_names_name\": Key (name)=(Ångström) is "
            "duplicated). Nothing was deleted.")
        assert _made(cur) == "0.1"
        cur.execute("SELECT count(*) FROM zz_names")
        assert cur.fetchone()[0] == 2
    finally:
        cur.execute("DROP TABLE zz_names")


def test_the_rebuild_ends_the_sessions_an_earlier_backend_left_on_the_database(cur, scratch_dsn):
    """The step runs before the launcher's backend starts, so a session on
    the database is one a backend from before left running: its locks would
    hold a REINDEX, its writes go through an index not yet rebuilt."""
    left = psycopg2.connect(scratch_dsn)
    try:
        with left.cursor() as c:
            c.execute("SELECT 1")
        cur.execute("UPDATE pg_database SET datcollversion = '0.1' WHERE datname = current_database()")
        assert db_init.fit_database(cur) is None
        with pytest.raises(psycopg2.OperationalError), left.cursor() as c:
            c.execute("SELECT 1")
    finally:
        left.close()


def test_a_new_database_before_its_first_migration_fits_as_it_is(cur):
    """No `vector` catalog yet (the first migration creates the extension):
    nothing to update."""
    name = "sautium_test_launcher_engine_new"
    assert conftest._recreate(name, create=True)
    try:
        conn = psycopg2.connect(dbname=name, **conftest.PG)
        conn.autocommit = True
        try:
            with conn.cursor() as c:
                assert db_init.fit_database(c) is None
                c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'vector'")
                assert c.fetchone()[0] == 0
        finally:
            conn.close()
    finally:
        conftest._recreate(name, create=False)


def test_the_schema_has_no_index_a_collation_orders_that_the_rebuild_leaves(cur):
    """_COLLATION_INDEXES selects by the index's collation. What it would
    miss: a btree over jsonb or a composite (their text parts compare in the
    database's collation, the index's own collation none), a predicate
    applying an ordering operator to text. The schema has none of them."""
    cur.execute(db_init._COLLATION_INDEXES)
    selected = {name for _, name in cur.fetchall()}
    cur.execute("""
        SELECT c.relname, am.amname, pg_get_expr(i.indpred, i.indrelid),
               EXISTS (SELECT 1 FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
                        WHERE a.attrelid = i.indexrelid AND a.attnum > 0
                          AND (t.typname = 'jsonb' OR t.typtype = 'c'))
          FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_am am ON am.oid = c.relam
         WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')""")
    missed = []
    for name, am, predicate, jsonb_or_composite in cur.fetchall():
        if name in selected:
            continue
        if am == "btree" and jsonb_or_composite:
            missed.append(name)
        if predicate:
            cur.execute("""SELECT count(*) FROM pg_index i, regexp_matches(i.indpred::text,
                                  ':opno (\\d+) .*?:inputcollid (\\d+)', 'g') m
                             JOIN pg_operator o ON o.oid = m[1]::oid
                            WHERE i.indexrelid = %s::regclass AND m[2]::oid <> 0
                              AND o.oprname IN ('<', '<=', '>', '>=')""", (name,))
            if cur.fetchone()[0]:
                missed.append(name)
    assert missed == []


def test_an_extension_update_that_fails_stops_the_start_and_says_why():
    """ALTER EXTENSION refused (a catalog an update script cannot follow):
    the start stops with the server's words, nothing removed."""
    error = psycopg2.errors.FeatureNotSupported("extension \"vector\" has no update path from version "
                                                "\"0.4.9\" to version \"1.0.0\"")

    class Cursor:
        def execute(self, statement, *args):
            if statement.startswith("ALTER EXTENSION"):
                raise error

        def fetchone(self):
            return ("153.128", "153.128", "0.4.9", "1.0.0", "18.7")

    said = db_init.fit_database(Cursor())
    assert said == ("The database didn't start: pgvector could not be updated from 0.4.9 to 1.0.0 "
                    f"({str(error).strip()}). Nothing was deleted.")


def test_the_launcher_fits_its_database_before_the_migrations_and_the_backend():
    import inspect

    from desktop import service_manager
    start = inspect.getsource(service_manager.ServiceManager._start_postgres)
    assert (start.index("create_database(password") < start.index("settle_engine(password")
            < start.index("run_migrations(password"))
    first_run = inspect.getsource(db_init.full_init)
    assert (first_run.index("create_database(password") < first_run.index("settle_engine(password")
            < first_run.index("run_migrations(password"))
