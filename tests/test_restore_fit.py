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
import os
import sys
from pathlib import Path

import pytest

from desktop import node_backup as nb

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
                        ("listenbrainz.db_version", '"20261101-000000"'),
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


def test_a_dump_nodes_backup_on_an_empty_node_says_the_dumps_are_not_here(admin, tmp_path, pool_at,
                                                                          monkeypatch):
    _dump_node(admin)
    path = _backup(tmp_path, MACHINE_A)
    nb._drop_database(admin, TARGET)                        # a node with no database yet
    result = _restore(path, machine=MACHINE_B)
    assert _setting(TARGET, "musicbrainz.db_version") == "absent"
    assert _setting(TARGET, "listenbrainz.db_version") == "absent"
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
    _exec(TARGET, [("INSERT INTO host_requests (verb, asked_at, release) VALUES ('check', now(), 'v0.3.2')", None)])
    _restore(path, machine=MACHINE_B)
    assert _one(TARGET, "SELECT verb::text, release FROM host_requests") == [("check", "v0.3.2")]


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
