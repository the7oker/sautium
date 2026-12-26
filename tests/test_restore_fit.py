"""A backup restored on another machine reads as that machine (RESTORE-FIT-1,
desktop/node_backup.fit_to_machine).

The classes of the settings are pure: every key of the backend's _DEFAULTS
is the machine's or the person's, never both, and the merge's allowlist is
the person's. The rest runs on a real PostgreSQL (the suite's cluster): a
dump node's database built from the migrations, backed up into a throwaway
`.sbk` under a throwaway key, restored onto an empty node, onto another
machine's node and onto the same machine — skipped without a cluster.
"""

import ast
import logging
import os
import re
import sys
from pathlib import Path
from typing import Optional

import pytest

from desktop import node_backup as nb
from desktop.machine_tier import restore_build as the_machines_build     # conftest gives every test none

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
TEMPLATE, SOURCE, TARGET = "sautium_fit_template", "sautium_fit_source", "sautium_fit_target"
SEED = bytes(range(32))                       # a throwaway identity
MACHINE_A = {"id": "a" * 32, "platform": "linux", "runtime": "docker"}
MACHINE_B = {"id": "b" * 32, "platform": "linux", "runtime": "docker"}
REFUTED = ("Refuted Artist", "00000000-0000-4000-8000-0000000000a1")


def _defaults() -> set:
    """The keys of routers/settings.py's _DEFAULTS, read off the source (the
    module's import would start the backend's settings machinery)."""
    tree = ast.parse((BACKEND / "routers" / "settings.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "_DEFAULTS":
            return {k.value for k in node.value.keys}
    raise AssertionError("no _DEFAULTS in routers/settings.py")


def test_every_default_setting_is_the_machines_or_the_persons():
    defaults = _defaults()
    assert not nb.MACHINE_SETTINGS & nb.PERSON_SETTINGS
    assert defaults - nb.MACHINE_SETTINGS - nb.PERSON_SETTINGS == set(), "a new setting needs its class"
    # the prompt's machine settings (MASTER-PI F4)
    assert {"compute.models", "enrichment.reanalyze_imported", "hqplayer.host", "hqplayer.port",
            "output.type", "output.local_device", "output.dlna_renderer", "p2p.load"} <= nb.MACHINE_SETTINGS
    # the person's choices travel: the library's taste, sharing, the switches
    assert {"discovery.phantom_layer", "sync.pass_on", "sync.p2p_enabled", "p2p.relay_enabled",
            "ui.language"} <= nb.PERSON_SETTINGS


def test_the_merges_allowlist_is_the_persons():
    life_merge = pytest.importorskip("life_merge")
    assert life_merge.SETTINGS_ALLOWLIST <= nb.PERSON_SETTINGS


def test_a_machine_is_named_by_a_file_of_its_own(tmp_path):
    first = nb.machine_facts(tmp_path)
    assert first == nb.machine_facts(tmp_path) and len(first["id"]) == 32
    assert (tmp_path / nb.MACHINE_FILE).exists() and list(tmp_path.iterdir()) == [tmp_path / nb.MACHINE_FILE]
    other = tmp_path / "other"
    assert nb.machine_facts(other)["id"] != first["id"]
    assert nb.machine_facts(None) is None
    (tmp_path / nb.MACHINE_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(nb.BackupError, match="damaged"):
        nb.machine_facts(tmp_path)


# ---------------------------------------------------------------------------
# On a real cluster
# ---------------------------------------------------------------------------

def _target(dbname: str) -> nb.PgTarget:
    return nb.PgTarget(dbname=dbname, pg_bin=Path(os.environ["PG_BIN"]) if os.environ.get("PG_BIN") else None,
                       **PG)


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
    t = psycopg2.connect(dbname=TEMPLATE, **PG)
    db_init.apply_migrations(t)
    t.commit()
    t.close()
    yield conn
    for name in (TEMPLATE, SOURCE, TARGET, TARGET + "__previous", TARGET + "__restore"):
        nb._drop_database(conn, name)
    conn.close()


def _fresh(admin, name: str) -> None:
    nb._drop_database(admin, name)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {name} TEMPLATE {TEMPLATE}")


def _exec(dbname: str, statements) -> None:
    conn = psycopg2.connect(dbname=dbname, **PG)
    try:
        with conn.cursor() as cur:
            for stmt, params in statements:
                cur.execute(stmt, params)
        conn.commit()
    finally:
        conn.close()


def _one(dbname: str, query: str, params=None):
    conn = psycopg2.connect(dbname=dbname, **PG)
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall()
    finally:
        conn.close()


def _setting(dbname: str, key: str):
    rows = _one(dbname, "SELECT value FROM user_settings WHERE key = %s", (key,))
    return rows[0][0] if rows else "absent"


def _setting_rows(pairs):
    return [("INSERT INTO user_settings (key, value) VALUES (%s, to_jsonb(%s::json)) "
             "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, v)) for k, v in pairs]


def _dump_node(admin) -> None:
    """A dump node: both dumps loaded, its slices taken, a binding
    MusicBrainz refuted, its machine's settings (an HQPlayer on the machine
    itself, analysis re-derived), the birth step run, the host agent's last
    answer; three HQPlayers registered — the machine's own Desktop at the
    Docker host's name, one at a LAN address, a box elsewhere on the LAN."""
    _fresh(admin, SOURCE)
    _exec(SOURCE, [
        *_setting_rows([("musicbrainz.db_version", '"20261101-001001"'),
                        # an update of it under way as the backup is made
                        ("musicbrainz.load_under_way", '{"version": "20261108-001001", "sha256": {}}'),
                        ("listenbrainz.db_version", '"20261101-000000"'),
                        ("listenbrainz.load_under_way", '{"version": "20261115-000000", "sha256": ""}'),
                        ("musicbrainz.dump_refused", '"20261104-001001"'), ("listenbrainz.dump_refused", '"20261104-000000"'),
                        # the account's, whose token rides
                        ("musicbrainz.dump_wished", "true"), ("listenbrainz.dump_wished", "true"),
                        ("musicbrainz.dump_stopped", "true"), ("listenbrainz.dump_stopped", "true"),
                        ("listenbrainz.refused", '"2026-11-04T10:00:00+00:00"'),
                        ("musicbrainz.auto_update", "true"),
                        ("compute.models", "true"), ("enrichment.reanalyze_imported", "true"),
                        ("output.type", '"hqplayer"'), ("hqplayer.host", '"host.docker.internal"'),
                        ("hqplayer.port", "4321"), ("p2p.load", '{"profile": "full"}'),
                        ("sync.pass_on", "false"), ("discovery.phantom_layer", "false"),
                        ("ui.language", '"uk"')]),
        ("INSERT INTO artists (id, name) VALUES (gen_random_uuid(), %s)", (REFUTED[0],)),
        ("INSERT INTO mb_refuted_bindings (artist_id, mbid) SELECT id, %s FROM artists WHERE name = %s",
         (REFUTED[1], REFUTED[0])),
        ("INSERT INTO mb_artist (id, name) VALUES (1, 'Dump Artist')", None),
        ("INSERT INTO lb_artist (artist_mbid, listen_count, user_count, dump_version) "
         "VALUES (gen_random_uuid(), 10, 2, '20261101-000000')", None),
        ("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES ('dump artist', 1)", None),
        ("INSERT INTO hqp_endpoints (id, name, host, port, hqp_name, product) VALUES "
         "(1, 'Studio', 'host.docker.internal', 4321, 'Studio', 'Signalyst HQPlayer 5 Desktop'), "
         "(2, 'Living room', '192.168.0.30', 4321, 'HQPlayerEmbedded', 'Signalyst HQPlayer Embedded'), "
         "(3, 'Desk', '192.168.0.20', 4321, NULL, NULL)", None),
        ("INSERT INTO host_requests (verb, asked_at, release) VALUES ('check', now(), 'v0.3.1')", None),
        ("INSERT INTO _schema_migrations (filename) VALUES (%s) ON CONFLICT DO NOTHING",
         (nb.BIRTH_PRESET_STEP,)),
    ])


def _backup(tmp_path, machine) -> Path:
    created = nb.create_backup(tmp_path, target=_target(SOURCE), seed=SEED, username="master",
                               machine=machine)
    return created["path"]


def _restore(path: Path, **kw) -> dict:
    with open(path, "rb") as fp:
        reader = nb.BackupReader(fp)
        reader.unlock_with_seeds([SEED])
        return nb.restore_database(reader, _target(TARGET), manifest=reader.read_manifest(),
                                   replace=True, **kw)


@pytest.fixture
def pool_at(monkeypatch):
    """The backend's pool pointed at a restored database."""
    pytest.importorskip("sqlalchemy")
    import db_pool
    import psycopg2.pool

    pools = []

    def point(dbname: str):
        pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dbname=dbname, options="-c timezone=UTC", **PG)
        pools.append(pool)
        monkeypatch.setattr(db_pool, "_pool", pool)
    yield point
    for pool in pools:
        pool.closeall()


def test_a_restored_node_reads_the_vocal_tree_back(admin, tmp_path):
    """001 alone writes the vocal attribute tree, and a restore runs no
    migration again: the backup carries its rows (VOICE-BUILD)."""
    _dump_node(admin)
    _exec(SOURCE, [("INSERT INTO mb_link (id, link_type) VALUES (1, 149)", None)])
    path = _backup(tmp_path, MACHINE_A)
    nb._drop_database(admin, TARGET)
    _restore(path, machine=MACHINE_A)
    assert _one(TARGET, "SELECT count(*), count(*) FILTER (WHERE parent = 4) FROM mb_link_attribute_type "
                        "WHERE root = 3") == [(18, 11)]
    assert _one(TARGET, "SELECT name FROM mb_link_attribute_type WHERE id = 12") == [("background vocals",)]
    assert _one(TARGET, "SELECT count(*) FROM mb_link") == [(0,)]          # a dump's rows do not ride


def _dump_indexes(dbname: str) -> dict:
    """{table: {name: DDL}} of the dumps' tables, keys included."""
    from dump_common import live_index_ddl
    conn = psycopg2.connect(dbname=dbname, **PG)
    try:
        tables = [t for t in nb.own_tables(conn) + nb.excluded_tables(conn) if t.startswith(("mb_", "lb_"))]
        return live_index_ddl(conn, tables)
    finally:
        conn.close()


@pytest.mark.parametrize("down", ["secondary", "everything"])
def test_a_backup_made_while_a_dump_loads_comes_back_with_every_index(admin, tmp_path, caplog, down):
    """A load takes a table's indexes down and builds them again one by one,
    and before 2026-12-25 its keys (B-619): whatever of them was down as the
    backup was made, on either dump's tables, the restored database has them
    all, and nothing of what a load fills beside its tables."""
    whole = _dump_indexes(TEMPLATE)
    assert {t.split("_")[0] for t in whole} == {"mb", "lb"} and all(whole.values())
    _dump_node(admin)
    conn = psycopg2.connect(dbname=SOURCE, **PG)
    with conn, conn.cursor() as cur:
        for table, ddl in whole.items():
            for name, statement in ddl.items():
                key = "ADD CONSTRAINT" in statement
                if down == "everything" or not key:
                    cur.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}" if key else f"DROP INDEX {name}")
        # What ListenBrainz's load builds beside its table, under way
        cur.execute("CREATE TABLE lb_recording_new (LIKE lb_recording)")
    conn.close()
    lost = {name for ddl in whole.values() for name in ddl} - {
        name for ddl in _dump_indexes(SOURCE).values() for name in ddl}
    assert {"uq_mb_track_id", "idx_lb_recording_artists"} <= lost and ("mb_artist_pkey" in lost) == (down == "everything")
    path = _backup(tmp_path, MACHINE_A)
    nb._drop_database(admin, TARGET)
    with caplog.at_level("INFO", logger="desktop.db_init"):
        _restore(path, machine=MACHINE_A)
    came = _dump_indexes(TARGET)
    assert came == whole
    said = next(r.getMessage() for r in caplog.records if "a dump was loading" in r.getMessage())
    assert set(said[said.index("(") + 1:-1].split(", ")) == lost
    # A slice's rows land, and the vocal tree that rides is as it was
    _exec(TARGET, [("INSERT INTO mb_track (id) VALUES (1) ON CONFLICT DO NOTHING", None),
                   ("INSERT INTO mb_artist (id, name) VALUES (1, 'a') ON CONFLICT (id) DO NOTHING", None)])
    assert _one(TARGET, "SELECT count(*) FROM mb_link_attribute_type WHERE root = 3") == [(18,)]
    assert _one(TARGET, "SELECT count(*) FROM pg_namespace WHERE nspname = 'sautium_baseline'") == [(0,)]


def test_a_backup_of_whole_tables_has_nothing_built(admin, tmp_path, caplog):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    with caplog.at_level("INFO", logger="desktop.db_init"):
        _restore(path, machine=MACHINE_A)
    assert _dump_indexes(TARGET) == _dump_indexes(TEMPLATE)
    assert not [r for r in caplog.records if "a dump was loading" in r.getMessage()]


GIVEN, DECIDED = "letters_given", "trigram_letters_v1"
_ICU = "LOCALE_PROVIDER icu ICU_LOCALE 'und' LC_COLLATE 'C' LC_CTYPE "


@pytest.mark.parametrize("made_as, marks, left", [
    (_ICU + "'C'", [], [GIVEN]),
    ("", [], []),
    (_ICU + "'en_US.UTF-8'", [], []),
    (_ICU + "'en_US.UTF-8'", [GIVEN], [GIVEN]),
    (_ICU + "'en_US.UTF-8'", [GIVEN, DECIDED], [GIVEN, DECIDED])],
    ids=["a launcher of before 0.3.19", "Docker", "a launcher made since", "given letters, not decided again yet",
         "given letters, decided again"])
@pytest.mark.parametrize("node", ["Docker", "launcher"])
def test_a_restored_database_reads_letters_as_this_machine_does(admin, tmp_path, monkeypatch, made_as, marks,
                                                                left, node):
    """The locale is the machine's, never the backup's: a launcher's old
    backup brought its LC_CTYPE C to a Docker node, and no name outside ASCII
    had a trigram there. What such a database's canon decided is due to be
    decided again, and nobody else's."""
    from desktop import db_init
    nb._drop_database(admin, SOURCE)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {SOURCE} TEMPLATE template0 ENCODING UTF8 {made_as}")
        cur.execute("SELECT datlocprovider, datcollate, datctype, datlocale FROM pg_database "
                    "WHERE datname = 'template0'")
        here = cur.fetchone()
    made = psycopg2.connect(dbname=SOURCE, **PG)
    db_init.apply_migrations(made)
    made.commit()
    made.close()
    _exec(SOURCE, [("INSERT INTO artists (id, name) VALUES (gen_random_uuid(), 'Океан Ельзи')", None),
                   *[("INSERT INTO _schema_migrations (filename) VALUES (%s)", (m,)) for m in marks]])
    path = _backup(tmp_path, MACHINE_A)
    nb._drop_database(admin, TARGET)
    if node == "launcher":                  # by its cluster: test_launcher_letters_db
        monkeypatch.setattr(db_init, "node_locale", db_init.launcher_locale)
    _restore(path, machine=MACHINE_B)
    assert _one(TARGET, "SELECT datlocprovider, datcollate, datctype, datlocale FROM pg_database "
                        "WHERE datname = current_database()") == [
        here if node == "Docker" else ("i", "C", db_init.LETTERS, "und")]
    assert _one(TARGET, "SELECT name FROM artists WHERE name % 'океан елзи'") == [("Океан Ельзи",)]
    assert [m for (m,) in _one(TARGET, "SELECT filename FROM _schema_migrations WHERE filename = ANY(%s) "
                                       "ORDER BY id", ([GIVEN, DECIDED],))] == left


def test_a_dump_nodes_backup_on_an_empty_node_says_the_dumps_are_not_here(admin, tmp_path, pool_at,
                                                                          monkeypatch):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    nb._drop_database(admin, TARGET)                        # a node with no database yet
    result = _restore(path, machine=MACHINE_B)
    assert _setting(TARGET, "musicbrainz.db_version") == "absent"
    assert _setting(TARGET, "musicbrainz.load_under_way") == "absent"      # else the next start would load it
    assert _setting(TARGET, "listenbrainz.db_version") == "absent"
    assert _setting(TARGET, "listenbrainz.load_under_way") == "absent"
    assert {_setting(TARGET, f"{family}.dump_{said}") for family in ("musicbrainz", "listenbrainz")
            for said in ("refused", "wished", "stopped")} == {"absent"}
    assert _setting(TARGET, "listenbrainz.refused") != "absent"
    # the node's own verdict rides; the dump's rows and the slices' ledger do not
    assert _one(TARGET, "SELECT a.name, r.mbid::text FROM mb_refuted_bindings r "
                        "JOIN artists a ON a.id = r.artist_id") == [REFUTED]
    assert _one(TARGET, "SELECT (SELECT count(*) FROM mb_artist) + (SELECT count(*) FROM lb_artist) "
                        "+ (SELECT count(*) FROM mb_slice_fetches)") == [(0,)]
    fit = result["fit"]
    assert fit["markers"] == ["listenbrainz.db_version", "musicbrainz.db_version"]
    assert "The MusicBrainz dump was not in the backup; load it again here." in fit["notes"]
    assert "The ListenBrainz dump was not in the backup; load it again here." in fit["notes"]
    # a dump node's slices are its own builds: the dump's line says it, no second one
    assert fit["slices"] == []

    # One slice lands: its artist is covered, and only its artist — no other
    # shelf reads as answered and is stripped
    _exec(TARGET, [("INSERT INTO mb_artist (id, name) VALUES (2, 'Slice Artist')", None),
                   ("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES ('slice artist', 1)", None)])
    pool_at(TARGET)
    import discography
    import mb_backend
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", mb_backend._dump_loaded())
    assert mb_backend.LOCAL_DUMP
    assert discography._mb_source_covers("Slice Artist")
    assert not discography._mb_source_covers("Dump Artist")


def test_a_slice_nodes_backup_says_its_slices_are_asked_again(admin, tmp_path):
    _dump_node(admin)
    _exec(SOURCE, [("DELETE FROM user_settings WHERE key LIKE '%%.db_version'", None)])
    path = _backup(tmp_path, MACHINE_A)
    result = _restore(path, machine=MACHINE_A)
    assert _one(TARGET, "SELECT count(*) FROM mb_slice_fetches") == [(0,)]
    fit = result["fit"]
    assert fit["markers"] == [] and fit["slices"] == ["mb_slice_fetches"]
    assert ("The MusicBrainz slices this node had taken were not in the backup; "
            "it asks the network for them again.") in fit["notes"]


def test_onto_another_machine_its_own_settings_stay_and_the_persons_travel(admin, tmp_path, pool_at,
                                                                           monkeypatch):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    # the new machine's node, born Nano, started once before the restore
    _fresh(admin, TARGET)
    _exec(TARGET, [*_setting_rows([("compute.models", "false"), ("output.type", '"local"'),
                                   ("node.birth_preset", '"nano"'), ("discovery.phantom_layer", "true")]),
                   ("INSERT INTO _schema_migrations (filename) VALUES (%s) ON CONFLICT DO NOTHING",
                    (nb.BIRTH_PRESET_STEP,))])
    result = _restore(path, machine=MACHINE_B)
    assert (_setting(TARGET, "compute.models"), _setting(TARGET, "output.type"),
            _setting(TARGET, "node.birth_preset")) == (False, "local", "nano")
    for key in ("enrichment.reanalyze_imported", "hqplayer.host", "hqplayer.port", "p2p.load",
                "musicbrainz.auto_update"):
        assert _setting(TARGET, key) == "absent", key          # this machine's defaults answer
    assert (_setting(TARGET, "sync.pass_on"), _setting(TARGET, "discovery.phantom_layer"),
            _setting(TARGET, "ui.language")) == (False, False, "uk")
    assert _one(TARGET, "SELECT count(*) FROM _schema_migrations WHERE filename = %s",
                (nb.BIRTH_PRESET_STEP,)) == [(1,)]
    # The backup's machine's own HQPlayer is kept, with no address; a LAN
    # address names the same box from here, and keeps it
    assert _one(TARGET, "SELECT id, name, host FROM hqp_endpoints ORDER BY id") == [
        (1, "Studio", None), (2, "Living room", "192.168.0.30"), (3, "Desk", "192.168.0.20")]
    # the host agent's answers were the other machine's; this one had none
    assert _one(TARGET, "SELECT count(*) FROM host_requests") == [(0,)]
    fit = result["fit"]
    assert fit["machine"] == "another"
    assert fit["settings_kept"] == ["compute.models", "node.birth_preset", "output.type"]
    assert [u["id"] for u in fit["hqp_unaddressed"]] == [1]
    assert ("The HQPlayer on the machine the backup was made on (Studio) is not dialled here; "
            "pick an HQPlayer again in Audio output.") in fit["notes"]
    # ...so nothing dials the old pick: no address is chosen, and the registry
    # holds no row at the machine's own names (HqpLink._may_dial's two ways in)
    pool_at(TARGET)
    hqp_library = pytest.importorskip("hqp_library")
    import auth_hmac
    monkeypatch.setattr(auth_hmac, "is_own_address", lambda h: h in ("host.docker.internal", "localhost"))
    assert hqp_library.endpoint_by_address("host.docker.internal", 4321) is None
    assert hqp_library.endpoint_by_address("192.168.0.30", 4321)["name"] == "Living room"


def test_onto_a_machine_with_no_database_its_birth_preset_applies_at_the_next_start(admin, tmp_path):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    nb._drop_database(admin, TARGET)
    result = _restore(path, machine=MACHINE_B)
    assert _setting(TARGET, "compute.models") == "absent" and _setting(TARGET, "output.type") == "absent"
    assert _one(TARGET, "SELECT count(*) FROM _schema_migrations WHERE filename = %s",
                (nb.BIRTH_PRESET_STEP,)) == [(0,)]
    fit = result["fit"]
    assert fit["settings_kept"] == [] and "compute.models" in fit["settings_reset"]


def test_onto_the_same_machine_its_settings_come_back_as_backed_up(admin, tmp_path):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fresh(admin, TARGET)
    _exec(TARGET, _setting_rows([("compute.models", "false"), ("output.type", '"local"')]))
    result = _restore(path, machine=MACHINE_A)
    assert (_setting(TARGET, "compute.models"), _setting(TARGET, "output.type"),
            _setting(TARGET, "hqplayer.host"), _setting(TARGET, "enrichment.reanalyze_imported")) == (
        True, "hqplayer", "host.docker.internal", True)
    assert _one(TARGET, "SELECT count(*) FROM hqp_endpoints WHERE host IS NOT NULL") == [(3,)]
    assert _one(TARGET, "SELECT release FROM host_requests") == [("v0.3.1",)]
    # the dumps are not here on the same machine either
    assert _setting(TARGET, "musicbrainz.db_version") == "absent"
    fit = result["fit"]
    assert fit["machine"] == "same" and fit["settings_kept"] == fit["settings_reset"] == []


def test_a_backup_that_names_no_machine_is_restored_as_onto_another(admin, tmp_path):
    _dump_node(admin)
    path = _backup(tmp_path, None)                       # made before machines were named
    _fresh(admin, TARGET)
    result = _restore(path, machine=MACHINE_A)
    assert _setting(TARGET, "hqplayer.host") == "absent"
    # with no list of its own, the names of any machine's own HQPlayer still go
    assert _one(TARGET, "SELECT id FROM hqp_endpoints WHERE host IS NULL") == [(1,)]
    fit = result["fit"]
    assert fit["machine"] == "unknown"
    assert any(n.startswith("This backup does not say which machine made it") for n in fit["notes"])


def test_this_machines_own_hqplayer_stays_and_anothers_of_its_name_does_not(admin, tmp_path):
    """A backup that names no machine, restored on the machine that made it:
    its database met the Desktop at the Docker host's name, with the same
    name, product and hardware — that row keeps its address, its pick and
    its measurements. The same name on other hardware is another machine's."""
    _dump_node(admin)
    hw = ("UPDATE hqp_endpoints SET host_cpu = %s, host_cores = 16, host_gpu = 'RTX' WHERE id = 1")
    _exec(SOURCE, [(hw, ("Ryzen 9",))])
    path = _backup(tmp_path, None)
    _fresh(admin, TARGET)
    _exec(TARGET, [*_setting_rows([("output.type", '"hqplayer"'), ("hqplayer.host", '"host.docker.internal"'),
                                   ("hqplayer.port", "4321")]),
                   ("INSERT INTO hqp_endpoints (id, name, host, port, hqp_name, product, host_cpu, host_cores, "
                    "host_gpu) VALUES (1, 'Studio', 'host.docker.internal', 4321, 'Studio', "
                    "'Signalyst HQPlayer 5 Desktop', 'Ryzen 9', 16, 'RTX')", None)])
    fit = _restore(path, machine=MACHINE_A)["fit"]
    assert _one(TARGET, "SELECT host FROM hqp_endpoints WHERE id = 1") == [("host.docker.internal",)]
    assert fit["settings_kept"] == ["hqplayer.host", "hqplayer.port", "output.type"]
    assert fit["hqp_unaddressed"] == [] and not any("not dialled here" in n for n in fit["notes"])

    _fresh(admin, TARGET)
    _exec(TARGET, [("INSERT INTO hqp_endpoints (id, name, host, port, hqp_name, product, host_cpu, host_cores, "
                    "host_gpu) VALUES (1, 'Studio', 'host.docker.internal', 4321, 'Studio', "
                    "'Signalyst HQPlayer 5 Desktop', 'Cortex-A76', 4, NULL)", None)])
    fit = _restore(path, machine=MACHINE_B)["fit"]
    assert _one(TARGET, "SELECT host FROM hqp_endpoints WHERE id = 1") == [(None,)]
    assert [u["name"] for u in fit["hqp_unaddressed"]] == ["Studio"]


def test_the_host_agents_answers_are_the_machines(admin, tmp_path):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fresh(admin, TARGET)
    _exec(TARGET, [("INSERT INTO host_requests (verb, asked_at, release) VALUES ('check', now(), 'v0.3.2')", None),
                   # what the last update measured on this machine (UPDATE-STAGES-1): its next one's length
                   ("INSERT INTO host_requests (verb, answered_at, outcome, copied_bytes, copy_seconds, "
                    "restart_seconds) VALUES ('update', now(), 'updated', 32000000000, 185.5, 81)", None)])
    _restore(path, machine=MACHINE_B)
    assert _one(TARGET, "SELECT verb::text, release, copied_bytes, copy_seconds, restart_seconds FROM host_requests "
                        "ORDER BY verb") == [("check", "v0.3.2", None, None, None),
                                             ("update", None, 32000000000, 185.5, 81.0)]


def _before_host_root(dbname: str) -> None:
    """The schema a node had before delta 095 (host_requests.root)."""
    _exec(dbname, [("ALTER TABLE host_requests DROP COLUMN root", None),
                   ("DELETE FROM _schema_migrations WHERE filename = '095_host_root.sql'", None)])


@pytest.mark.parametrize("machine", [MACHINE_A, MACHINE_B], ids=["same", "another"])
def test_a_backup_and_a_database_from_before_a_delta_restore_whole(admin, tmp_path, machine):
    # The code updated, the node not started since: the replaced database
    # lacks the column a later delta adds, and so does the backup
    _dump_node(admin)
    _before_host_root(SOURCE)
    path = _backup(tmp_path, MACHINE_A)
    _fresh(admin, TARGET)
    _exec(TARGET, [*_setting_rows([("compute.models", "false"), ("output.type", '"local"')]),
                   ("INSERT INTO host_requests (verb, asked_at, release) VALUES ('check', now(), 'v0.3.6')", None)])
    _before_host_root(TARGET)
    result = _restore(path, machine=machine)
    assert _one(TARGET, "SELECT count(*) FROM _schema_migrations WHERE filename = '095_host_root.sql'") == [(1,)]
    assert _setting(TARGET, "ui.language") == "uk"                         # the person's
    assert _one(TARGET, "SELECT count(*) FROM artists") == [(1,)]
    if machine is MACHINE_A:
        assert result["fit"]["machine"] == "same"
        assert _setting(TARGET, "output.type") == "hqplayer"
        assert _one(TARGET, "SELECT release, root FROM host_requests") == [("v0.3.1", None)]
    else:
        assert result["fit"]["machine"] == "another"
        assert _setting(TARGET, "output.type") == "local"                 # the machine's
        assert _one(TARGET, "SELECT release, root FROM host_requests") == [("v0.3.6", None)]


def test_a_fit_that_fails_leaves_the_nodes_database_as_it_was(admin, tmp_path, monkeypatch):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fresh(admin, TARGET)
    _exec(TARGET, _setting_rows([("output.type", '"local"')]))

    def broken(*_a, **_k):
        raise RuntimeError("the fit failed")
    monkeypatch.setattr(nb, "fit_to_machine", broken)
    with pytest.raises(RuntimeError, match="the fit failed"):
        _restore(path, machine=MACHINE_B)
    assert _setting(TARGET, "output.type") == "local"
    assert _one("postgres", "SELECT count(*) FROM pg_database WHERE datname = %s", (TARGET + "__restore",)) == [(0,)]


def test_a_restore_names_each_step_after_the_data_as_pg_restore_begins_it(admin, tmp_path):
    """B-207 (MASTER-PI §23.5): the restore's one counter was the bytes handed
    to pg_restore, which end in its first minutes; the index builds after
    them — the longest part on a Pi — said nothing. Every phase is heard as
    it begins: what it may take here first, the data's end once, then every
    item pg_restore starts after the data, numbered among the items of its
    kind in the dump's own table of contents — the counts the restored
    database's own — then the migrations and the swap, each with the time
    since the start."""
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    heard = []
    result = _restore(path, machine=MACHINE_A, file_size=path.stat().st_size,
                      progress=lambda phase, **f: heard.append((phase, f)))
    phases = [phase for phase, _ in heard]
    assert phases[0] == "preparing" and heard[0][1]["up_to_minutes"] >= 5
    ends = [i for i, (phase, f) in enumerate(heard) if phase == "restoring" and f.get("done")]
    assert len(ends) == 1 and "restoring" not in phases[ends[0] + 1:]
    assert heard[ends[0]][1]["bytes"] <= heard[ends[0]][1]["total"] == path.stat().st_size
    items = [f for phase, f in heard if phase == "building"]
    assert phases.index("building") == ends[0] + 1
    kinds = list(dict.fromkeys(f["kind"] for f in items))
    assert kinds == ["CONSTRAINT", "INDEX", "TRIGGER", "FK CONSTRAINT"]       # pg_dump's order
    for kind in kinds:
        its = [f for f in items if f["kind"] == kind]
        assert [f["n"] for f in its] == list(range(1, len(its) + 1)) and {f["of"] for f in its} == {len(its)}
    indexes = _one(TARGET, "SELECT count(*) FROM pg_indexes i WHERE schemaname = 'public' AND NOT EXISTS "
                           "(SELECT 1 FROM pg_constraint c WHERE c.conindid = "
                           "format('%I.%I', i.schemaname, i.indexname)::regclass)")[0][0]
    assert sum(f["kind"] == "INDEX" for f in items) == indexes
    assert "idx_embedding_segments_vector" in {f["name"] for f in items}
    assert phases[-2:] == ["migrating", "swapping"]
    elapsed = [f["elapsed"] for _, f in heard if "elapsed" in f]
    assert elapsed == sorted(elapsed) and result["elapsed"] >= elapsed[-1]


def test_a_restore_that_fails_says_pg_restores_error_not_its_steps(admin, tmp_path, monkeypatch):
    """pg_restore --verbose says every item it starts; a failure still
    reads as pg_restore's own error, and leaves the node's database as it
    was."""
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fresh(admin, TARGET)
    _exec(TARGET, _setting_rows([("output.type", '"local"')]))
    monkeypatch.setattr(nb, "_build_session", lambda target, dbname: {"maintenance_work_mem": "no-such-size"})
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")                      # a person's language: pg_restore's words stay its own
    monkeypatch.setenv("LANGUAGE", "de")
    with pytest.raises(nb.BackupError) as failed:
        _restore(path, machine=MACHINE_A, file_size=path.stat().st_size)
    said = str(failed.value)
    assert said.startswith("pg_restore failed (exit 1):") and "maintenance_work_mem" in said
    assert "creating" not in said and "processing data" not in said
    assert _setting(TARGET, "output.type") == "local"
    assert _one("postgres", "SELECT count(*) FROM pg_database WHERE datname = %s", (TARGET + "__restore",)) == [(0,)]


def _fake_pg_restore(tmp_path, monkeypatch, items: int, error: Optional[str]) -> None:
    """pg_restore as the restore drives it, its lines written by a script:
    the listing for `-l`; for the restore, the dump read whole, the data's
    lines, then `items` index builds said — far more than a pipe holds — and
    `error` with exit 1, or exit 0."""
    script = tmp_path / "bin" / "pg_restore"
    script.parent.mkdir()
    script.write_text(f"""#!/bin/sh
case " $* " in *" -l "*) cat >/dev/null; echo "1; 1259 1 INDEX public idx_0 o"; exit 0;; esac
cat >/dev/null
echo 'pg_restore: processing data for table "public.t"' >&2
i=0; while [ $i -lt {items} ]; do echo "pg_restore: creating INDEX \\"public.idx_$i\\"" >&2; i=$((i+1)); done
{f"echo 'pg_restore: error: {error}' >&2; exit 1" if error else "exit 0"}
""")
    script.chmod(0o755)
    real = nb.PgTarget.tool
    monkeypatch.setattr(nb.PgTarget, "tool", lambda self, name: str(script) if name == "pg_restore" else real(self, name))


def test_a_restore_that_fails_in_its_index_builds_says_pg_restores_error(admin, tmp_path, monkeypatch):
    """Review round 1 (L9): B-207's failure is one in the index builds, after
    hundreds of pg_restore's lines: its error is its own last words, never
    its steps."""
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fake_pg_restore(tmp_path, monkeypatch, 3000, "could not resize shared memory segment: No space left on device")
    heard = []
    with pytest.raises(nb.BackupError) as failed:
        _restore(path, machine=MACHINE_A, file_size=path.stat().st_size,
                 progress=lambda phase, **f: heard.append((phase, f)))
    assert str(failed.value) == ("pg_restore failed (exit 1): pg_restore: error: could not resize shared memory "
                                 "segment: No space left on device")
    assert sum(phase == "building" for phase, _ in heard) == 3000


def test_a_step_that_cannot_be_said_ends_the_restore_and_never_hangs_it(admin, tmp_path, monkeypatch):
    """Review round 1 (M1): the reader of pg_restore's lines says each step;
    a saying that raises (a terminal piped to a reader that left) must not
    leave pg_restore's lines undrained — it would stop mid-write, and the
    restore with it, for good. The error ends the restore, as its own."""
    import threading
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fake_pg_restore(tmp_path, monkeypatch, 3000, None)

    def progress(phase, **f):
        if phase == "building":
            raise BrokenPipeError(32, "the terminal's reader left")
    outcome = []

    def run():
        try:
            _restore(path, machine=MACHINE_A, file_size=path.stat().st_size, progress=progress)
        except BaseException as e:
            outcome.append(e)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(120)
    assert not worker.is_alive(), "the restore hung"
    assert isinstance(outcome[0], BrokenPipeError)
    assert _one("postgres", "SELECT count(*) FROM pg_database WHERE datname = %s", (TARGET + "__restore",)) == [(0,)]


def test_a_count_that_cannot_be_said_ends_the_restore_and_never_hangs_it(admin, tmp_path, monkeypatch):
    """Review round 2 (M-a): the bytes are said on the restore's own thread,
    between its writes; a saying that raises a broken pipe (`… | tee` whose
    reader left) is no pipe of pg_restore's — taken for one, pg_restore's
    input stayed open and the restore waited on it for good. It ends the
    restore, pg_restore with it."""
    import threading
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    monkeypatch.setattr(nb, "SAY_BYTES_EVERY", 0)
    counts = []

    def progress(phase, **f):
        if phase == "restoring":
            counts.append(f["bytes"])
            if len(counts) == 3:
                raise BrokenPipeError(32, "the terminal's reader left")

    class Sliced:
        """The file's chunks handed over in 64 KB pieces: many counts."""

        def __init__(self, reader):
            self._reader = reader

        def __getattr__(self, name):
            return getattr(self._reader, name)

        def remaining_members(self):
            for member in self._reader.remaining_members():
                if member.name == nb.DB_MEMBER:
                    chunks = member.chunks
                    member = type("Member", (), {"name": member.name, "chunks": staticmethod(
                        lambda: (c[i:i + 65536] for c in chunks() for i in range(0, len(c), 65536)))})()
                yield member
    outcome = []

    def run():
        with open(path, "rb") as fp:
            reader = nb.BackupReader(fp)
            reader.unlock_with_seeds([SEED])
            try:
                nb.restore_database(Sliced(reader), _target(TARGET), manifest=reader.read_manifest(), replace=True,
                                    progress=progress, file_size=path.stat().st_size, machine=MACHINE_A)
            except BaseException as e:
                outcome.append(e)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(120)
    assert not worker.is_alive(), "the restore hung"
    assert isinstance(outcome[0], BrokenPipeError) and len(counts) == 3
    assert _one("postgres", "SELECT count(*) FROM pg_database WHERE datname = %s", (TARGET + "__restore",)) == [(0,)]


def test_pg_restores_error_comes_first_whatever_it_quotes_after_it():
    """Review round 2 (L-d): pg_restore quotes the failed statement after its
    error (`Command was: …`), a whole function's body; the error leads."""
    import time
    report = nb._RestoreReport(lambda *_a, **_k: None, None, None, time.monotonic())
    report.line("pg_restore: error: could not execute query: ERROR:  syntax error at or near \"x\"")
    for i in range(40):
        report.line(f"    body line {i};")
    said = report.said_error()
    assert said.startswith('pg_restore: error: could not execute query: ERROR:  syntax error at or near "x"\n…\n')
    assert said.endswith("body line 39;")


def test_the_restore_report_keeps_one_order():
    """The bytes are counted by the restore's thread, the items said by the
    reader of pg_restore's lines (here both from one, in the order the two
    can meet): the data's end is said once, before the first item after it,
    and no count of bytes after it; an item before the data (pg_restore's
    tables and types) is no step after it, nor a kind pg_dump puts in the
    data (statistics); INDEX ATTACH is no index in the count."""
    import time
    heard = []
    reader = type("Reader", (), {"bytes_read": 10})()
    report = nb._RestoreReport(lambda phase, **f: heard.append((phase, f)), reader, 100, time.monotonic())
    report.listed(["; Archive created at …", "7; 1259 18734 INDEX public idx_a postgres",
                   "10; 0 0 INDEX ATTACH public idx_a_child postgres",
                   "8; 2606 17242 FK CONSTRAINT public t t_fkey postgres",
                   "9; 2606 17243 CONSTRAINT public t t_pkey postgres"])
    report.data()
    report.line('pg_restore: creating TABLE "public.t"')
    report.line('pg_restore: processing data for table "public.t"')
    report.line('pg_restore: creating STATISTICS DATA "public.t"')
    report.line('pg_restore: creating CONSTRAINT "public.t t_pkey"')
    report.data()
    report.line('pg_restore: creating INDEX "public.idx_a"')
    report.line("pg_restore: error: could not execute query: ERROR:  out of memory")
    report.data_end()
    assert [phase for phase, _ in heard] == ["restoring", "restoring", "building", "building"]
    assert heard[1][1]["done"] and heard[1][1]["bytes"] == 10
    assert {k: v for k, v in heard[2][1].items() if k != "elapsed"} == {"kind": "CONSTRAINT", "name": "t_pkey",
                                                                        "n": 1, "of": 1}
    assert heard[3][1]["name"] == "idx_a" and heard[3][1]["of"] == 1
    assert report.tail == ["pg_restore: error: could not execute query: ERROR:  out of memory"]
    # a listing that failed costs the counts alone
    heard.clear()
    report = nb._RestoreReport(lambda phase, **f: heard.append((phase, f)), reader, 100, time.monotonic())
    report.listed(None)
    report.line('pg_restore: executing SEQUENCE SET t_id_seq')
    report.line('pg_restore: creating INDEX "public.idx_a"')
    assert heard[-1][1]["of"] is None and heard[-1][1]["n"] == 1


def test_a_restore_may_take_more_where_the_machine_has_less(monkeypatch):
    """What a person reads before the first byte: an upper bound, by the
    machine's row and the file's size — the master's 3.56 GB in 12 minutes
    on a 16 GB Pi 5 is under the bound said there."""
    from desktop import machine_tier
    assert machine_tier.restore_minutes(15.8, 3_560_136_217) == 20 >= 12
    assert machine_tier.restore_minutes(7.6, 3_560_136_217) == 45
    assert machine_tier.restore_minutes(3.7, 3_560_136_217) == 60
    assert machine_tier.restore_minutes(1.8, 3_560_136_217) == 90
    assert machine_tier.restore_minutes(15.8, 80_000_000) == 5
    # a server that took no build of the row's size builds at its own: the row below's minutes (review M4)
    assert machine_tier.restore_minutes(15.8, 3_560_136_217, refused=True) == 45
    assert machine_tier.restore_minutes(1.8, 3_560_136_217, refused=True) == 90
    monkeypatch.setattr(machine_tier, "machine_memory_kib", lambda: None)
    assert nb.restore_up_to(3_560_136_217) is None


def test_a_filesystem_without_hard_links_still_names_the_machine(tmp_path, monkeypatch):
    def no_links(*_a, **_k):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "link", no_links)
    facts = nb.machine_facts(tmp_path)
    assert facts == nb.machine_facts(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [nb.MACHINE_FILE]


def test_the_launchers_machine_is_kept_in_its_local_data_folder(tmp_path, monkeypatch):
    """Under the launcher the backend's CLI and the launcher's restore read
    one file: the local data folder's, never the roaming config folder's."""
    backup = pytest.importorskip("backup")
    from desktop import config_manager
    real_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda p: False if str(p) in ("/.dockerenv", "/run/.containerenv")
                        else real_exists(p))
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: tmp_path)
    assert backup.this_machine()["id"] == nb.machine_facts(tmp_path)["id"]
    restore_py = (REPO / "desktop" / "restore.py").read_text(encoding="utf-8")
    assert "machine=nb.machine_facts(get_data_dir())" in restore_py


# -- the index builds' own session (MOVE-PREP-1, B-188) --

COMPOSE_FILES = ("docker-compose.yml", "docker-compose.wsl.yml", "docker-compose.mac.yml", "docker-compose.pi.yml")
_UNIT = {"kb": 1 << 10, "mb": 1 << 20, "gb": 1 << 30}


def _bytes(size: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([kmg]b)", size.lower()).groups()
    return int(number) * _UNIT[unit]


def test_each_machines_shared_memory_holds_the_build_its_restore_asks_for():
    """A parallel HNSW build takes maintenance_work_mem of /dev/shm at its
    start (2 GB in a 1 GB /dev/shm was refused at once, MASTER-PI E0): each
    row of the table holds its restore's build with room beside it for what
    queries take, and the restore asks more than the server gives."""
    from desktop import machine_tier
    for name in COMPOSE_FILES:                                         # every file's size is the line of .env
        compose = (REPO / name).read_text(encoding="utf-8")
        assert re.findall(r"^\s*shm_size: (.*)$", compose, re.M) == ["${PG_SHM_SIZE:-1gb}"], name
    server_default = _bytes(re.search(r"maintenance_work_mem=\$\{PG_MAINTENANCE_WORK_MEM:-(\w+)\}",
                                      (REPO / "docker-compose.pi.yml").read_text(encoding="utf-8")).group(1))
    for ram in (0.9, 1.8, 3.7, 7.6, 11.9, 12, 15.5, 64):
        lines, build = machine_tier.pg_settings(ram), the_machines_build(ram)
        shm = _bytes(lines["PG_SHM_SIZE"] or "1gb")
        server = _bytes(lines["PG_MAINTENANCE_WORK_MEM"]) if lines["PG_MAINTENANCE_WORK_MEM"] else server_default
        assert shm >= server * 1.25, ram                               # the server's own builds fit at every size
        if build is None:
            continue
        memory, workers = build
        assert _bytes(memory) > server and workers >= 1, ram
        assert shm >= _bytes(memory) * 1.25, ram
        assert _bytes(memory) <= ram * (1 << 30) / 6, ram              # a build is never the machine's memory
    assert the_machines_build(15.5) == ("2GB", 3)                      # the one measured on a 16 GB Pi 5
    assert the_machines_build(1.8) is None and machine_tier.pg_settings(15.5)["PG_SHM_SIZE"] == "3gb"


def test_a_machine_too_small_for_more_keeps_the_servers_settings(monkeypatch):
    from desktop import machine_tier
    monkeypatch.setattr(machine_tier, "restore_build", the_machines_build)
    monkeypatch.setattr(machine_tier, "machine_memory_kib", lambda: int(1.8 * 1024 ** 2))
    assert nb._build_session(None, "unused") == {}                     # nobody is asked
    monkeypatch.setattr(machine_tier, "machine_memory_kib", lambda: None)
    assert nb._build_session(None, "unused") == {}


@pytest.fixture
def servers_own(admin):
    """The server's own index-build settings for the test: its role's
    defaults, which a database made during the restore starts with too."""
    def reset():
        with admin.cursor() as cur:
            for name in nb._BUILD_SETTINGS:
                cur.execute(f"ALTER ROLE {PG['user']} RESET {name}")

    def give(**settings):
        with admin.cursor() as cur:
            for name, value in settings.items():
                cur.execute(f"ALTER ROLE {PG['user']} SET {name} = %s", (value,))
    reset()                                     # what a run killed in the middle of such a test left
    yield give
    reset()


def _restore_seeing_pg_restore(monkeypatch, path, build):
    """A restore on a machine whose table gives `build`; pg_restore's
    environment as the restore started it."""
    from desktop import machine_tier
    monkeypatch.setattr(machine_tier, "restore_build", lambda ram_gib: build)
    monkeypatch.setattr(machine_tier, "machine_cores", lambda: 8)
    seen, popen = [], nb.subprocess.Popen

    def spy(cmd, **kw):
        if "pg_restore" in Path(cmd[0]).name and "-l" not in cmd:     # not the listing of its contents
            seen.append(kw["env"])
        return popen(cmd, **kw)
    monkeypatch.setattr(nb.subprocess, "Popen", spy)
    _restore(path, machine=MACHINE_A)
    assert len(seen) == 1
    return seen[0]


def test_the_index_builds_take_the_machines_session_where_such_a_build_starts(admin, tmp_path, monkeypatch, caplog,
                                                                              servers_own):
    """The restore's longest step, in pg_restore's own session: more memory
    and more workers than the server gives every session, asked of the
    server first by a build of that size on an empty table."""
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fresh(admin, TARGET)
    servers_own(maintenance_work_mem="16MB", max_parallel_maintenance_workers="2")
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=0")          # what the environment had is kept
    monkeypatch.setenv("LC_ALL", "uk_UA.UTF-8")
    with caplog.at_level(logging.INFO, logger=nb.logger.name):
        env = _restore_seeing_pg_restore(monkeypatch, path, ("24MB", 3))
    # pg_restore's lines in its own words, whatever language the person reads (review M2)
    assert env["LC_MESSAGES"] == "C" and env["LANGUAGE"] == "" and "LC_ALL" not in env
    assert env["PGOPTIONS"] == ("-c statement_timeout=0 -c maintenance_work_mem=24576kB "
                                "-c max_parallel_maintenance_workers=3")
    # the words are the ones a session takes
    conn = psycopg2.connect(dbname=TARGET, options=env["PGOPTIONS"], **PG)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('maintenance_work_mem'), "
                        "current_setting('max_parallel_maintenance_workers')")
            assert cur.fetchone() == ("24MB", "3")
    finally:
        conn.close()
    assert ("index builds run at maintenance_work_mem 24576kB, max_parallel_maintenance_workers 3"
            in caplog.text)
    # the server's own settings are as they were, and the question left nothing behind
    assert _one(TARGET, "SELECT current_setting('maintenance_work_mem'), "
                        f"to_regclass('{nb._BUILD_PROBE}') IS NULL") == [("16MB", True)]
    assert _one(TARGET, "SELECT count(*) FROM pg_indexes WHERE indexdef LIKE '%USING hnsw%'")[0][0] > 0


def test_a_server_with_no_room_for_the_build_restores_at_its_own_settings(admin, tmp_path, monkeypatch, caplog):
    """A database container whose /dev/shm is smaller than the build (a node
    set up by hand, a compose file's 1 GB): the server's refusal is heard
    before pg_restore starts — which would have stopped at that index, the
    dump half read — and the restore runs as it did before, said once."""
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    _fresh(admin, TARGET)
    monkeypatch.delenv("PGOPTIONS", raising=False)
    with caplog.at_level(logging.INFO, logger=nb.logger.name):
        env = _restore_seeing_pg_restore(monkeypatch, path, ("1024GB", 3))
    assert "PGOPTIONS" not in env
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "index build" in r.getMessage()]
    assert len(said) == 1 and "maintenance_work_mem 1073741824kB" in said[0]
    assert "PG_SHM_SIZE" in said[0] and "index builds run at" not in caplog.text
    assert _setting(TARGET, "ui.language") == "uk"                     # restored all the same
    assert _one(TARGET, f"SELECT to_regclass('{nb._BUILD_PROBE}') IS NULL") == [(True,)]


def test_the_session_is_never_below_what_the_server_gives_every_session(admin, servers_own, caplog):
    """Review round 1. A server set higher by hand, a machine of two cores
    whose table says three workers less one: the restore raises what is
    less than the machine's row and leaves the rest the server's."""
    _fresh(admin, TARGET)
    target = _target(TARGET)
    servers_own(maintenance_work_mem="32MB", max_parallel_maintenance_workers="4")
    assert nb._server_takes(target, TARGET, "24MB", 3) == {}                       # all of it is the server's own
    assert nb._server_takes(target, TARGET, "40MB", 3) == {"maintenance_work_mem": "40960kB"}
    assert nb._server_takes(target, TARGET, "40MB", 0) == {"maintenance_work_mem": "40960kB"}   # one core
    assert nb._server_takes(target, TARGET, "24MB", 6) == {"max_parallel_maintenance_workers": "6"}
    # more than the server allows a session at all is cut to that, and then asked like any other
    with caplog.at_level(logging.WARNING, logger=nb.logger.name):
        assert nb._server_takes(target, TARGET, "8000000GB", 3) is None             # refused: the server's own
    assert "maintenance_work_mem 2147483647kB" in caplog.text
    assert _one(TARGET, f"SELECT to_regclass('{nb._BUILD_PROBE}') IS NULL") == [(True,)]


def test_whatever_the_server_refuses_of_the_session_keeps_its_own_settings(admin, servers_own, caplog):
    """Review round 1: a refusal that is no shortage of memory — here a size
    the server cannot read — is no failed restore either."""
    _fresh(admin, TARGET)
    servers_own(maintenance_work_mem="16MB")
    with caplog.at_level(logging.WARNING, logger=nb.logger.name):
        assert nb._server_takes(_target(TARGET), TARGET, "a lot", 3) is None
    assert "takes no index build at maintenance_work_mem a lot" in caplog.text
    assert "PG_SHM_SIZE" not in caplog.text                            # no remedy named for what is no want of room
