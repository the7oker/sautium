"""
Database initialization for desktop (standalone) mode.

Handles:
- PostgreSQL cluster initialization (initdb)
- Database and role creation
- pgvector extension
- Schema migrations (numbered SQL files)
"""

import contextlib
import hashlib
import hmac
import http.client
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable, List, Optional

import psycopg2
import psycopg2.extras
from psycopg2 import sql

from desktop import vc_runtime
from desktop.config_manager import (LOOPBACK, START_NOTES, SettingsError, flush_tree, get_config_path,
                                    last_start_env, save_config, write_whole)
from desktop.downloads import ARTIFACTS, MACOS_PG, THEN_TRY_AGAIN, Refused, advice, fetch
from desktop.pg_path import NoName, for_postgres

logger = logging.getLogger(__name__)

# How an error ends whose cause is a file another program holds
_CLOSE_IT = f"Close what uses it, {THEN_TRY_AGAIN}"

# Migration tracking table
MIGRATIONS_TABLE = "_schema_migrations"

# The login every agent-facing SQL path uses — the assistant's MCP servers
# and the API providers' query tool. Its privileges bound it: it reads the
# tables below and nothing else, writes no table and creates nothing — no
# object in the schema, no temporary one, no large object. Its session
# defaults (read-only, 30 s statements) are only defaults, a session may
# change them, so the backend ends whatever session of it is still open
# when the agents' turns are over (claude_code_runner.library_turn) and at
# every start (apply_migrations: end_assistant_sessions), and cancels the
# query tool's statement at its deadline. The role and its
# login are the cluster administrator's (the launcher's setup, the Docker
# backend's bootstrap superuser: ensure_assistant_role,
# revoke_large_object_creation); the grants are re-stated from
# ASSISTANT_READS by the migration runner (apply_migrations →
# grant_assistant_reads), because a restore (pg_restore --no-privileges)
# and the LB loader's table swap both drop them.
ASSISTANT_ROLE = "sautium_assistant"
ASSISTANT_CONNECTIONS = 32

# What the assistant may read: the catalogue, its analysis and enrichment,
# the owner's listening, gear and HQPlayer measurements. Everything else is
# private to it — settings and stored keys, conversations, friends and
# messages, invites, support and diagnostics, the P2P ledgers, the Last.fm
# import's state, provenance and seals, cover bytes, the owner's profile.
# A new table is a decision: it goes here or stays private, and
# tests/test_assistant_role.py fails until it is one or the other.
ASSISTANT_READS = (
    "album_artists", "album_credits", "album_descriptions", "album_genres", "album_tracks",
    "album_variants", "albums", "artist_bio_embeddings", "artist_bios",
    "artist_kin", "artist_mbids", "artist_members", "artist_name_aliases", "artist_tags",
    "artists", "assistant_settings", "audio_features", "demo_plays", "embedding_models",
    "embedding_segments", "embeddings", "external_metadata",
    "gear_brands", "gear_measured_caveats", "gear_model_technologies",
    "gear_models", "gear_pair_notes", "gear_registry_entries",
    "gear_sentiment_terms", "gear_spec_attributes", "gear_specs",
    "gear_technologies", "genre_desc_embeddings", "genre_descriptions",
    "genres", "hqp_ab_slow_starts", "hqp_benchmark_points", "hqp_benchmark_runs", "hqp_dsp_samples",
    "hqp_dsp_speed", "hqp_endpoints", "hqp_library_files", "lb_artist",
    "lb_recording", "library_left_out", "library_stats", "listening_history", "listening_sessions",
    "local_play_stats", "lyrics_embeddings", "mb_area", "mb_artist",
    "mb_artist_alias", "mb_artist_credit", "mb_artist_credit_name",
    "mb_artist_tag", "mb_genre", "mb_l_artist_artist", "mb_l_artist_recording",
    "mb_l_artist_url", "mb_l_release_url", "mb_link", "mb_link_attribute", "mb_link_attribute_type",
    "mb_medium", "mb_medium_format", "mb_recording", "mb_recording_gid_redirect", "mb_release",
    "mb_release_country", "mb_release_group", "mb_release_group_primary_type",
    "mb_release_group_secondary_type", "mb_release_group_secondary_type_join",
    "mb_release_group_tag", "mb_release_label", "mb_release_unknown_country",
    "mb_tag", "mb_track", "mb_url", "media_files", "owned_files", "seed_picks",
    "session_tracks", "similar_artists", "tags", "text_embeddings",
    "track_artists", "track_credits", "track_instruments", "track_lyrics", "track_mbids",
    "track_zero_shot", "tracks", "user_gear", "zero_shot_labels", "zero_shot_scores",
)


def assistant_password(owner_password: str) -> str:
    """The assistant role's password, derived from the owner's database
    password: the launcher, which writes the MCP configuration, and the
    backend, which builds its own, reach the same one without storing it,
    and it reveals nothing of the owner's."""
    return hmac.new(owner_password.encode("utf-8"), b"sautium-assistant-role",
                    hashlib.sha256).hexdigest()


def ensure_assistant_role(cur, owner_password: str) -> None:
    """The assistant role with its login, on a cursor of a role that may
    administer roles. Idempotent; run at every start, so a changed owner
    password moves the derived one along — and whatever a session of the
    role changed of itself is taken back: PostgreSQL lets a role set its own
    password and session defaults, role-wide and per database. The defaults
    hold a session read-only and short; the grants are what bounds it."""
    role = sql.Identifier(ASSISTANT_ROLE)
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ASSISTANT_ROLE,))
    if cur.fetchone() is None:
        cur.execute(sql.SQL("CREATE ROLE {}").format(role))
    cur.execute(sql.SQL(
        "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT "
        "NOREPLICATION NOBYPASSRLS CONNECTION LIMIT {} PASSWORD %s").format(
            role, sql.Literal(ASSISTANT_CONNECTIONS)),
        (assistant_password(owner_password),))
    cur.execute("""SELECT d.datname FROM pg_db_role_setting s
                     JOIN pg_database d ON d.oid = s.setdatabase
                    WHERE s.setrole = %s::regrole""", (ASSISTANT_ROLE,))
    for (database,) in cur.fetchall():
        cur.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} RESET ALL").format(
            role, sql.Identifier(database)))
    cur.execute(sql.SQL("ALTER ROLE {} RESET ALL").format(role))
    for setting, value in (("default_transaction_read_only", "on"),
                           ("statement_timeout", "30s"),
                           ("idle_in_transaction_session_timeout", "60s")):
        cur.execute(sql.SQL("ALTER ROLE {} SET {} = %s").format(role, sql.SQL(setting)),
                    (value,))


def grant_assistant_reads(cur) -> None:
    """The assistant role's grants in this database, exactly ASSISTANT_READS:
    whatever it held before is revoked first, so a table moved to private
    stops being readable. Run by the database owner (or a superuser), from
    the migration runner. Without the role there is nothing to grant: the
    cluster administrator's step has not run here (a launcher whose setup
    failed) — logged, and the node runs without the assistant's SQL until a
    start makes the role."""
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ASSISTANT_ROLE,))
    if cur.fetchone() is None:
        logger.error("the assistant's login %s does not exist: its SQL fails until the "
                     "cluster administrator's setup makes it (the launcher's start, the "
                     "Docker backend's start)", ASSISTANT_ROLE)
        return
    role = sql.Identifier(ASSISTANT_ROLE)
    cur.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(role))
    # PostgreSQL 15's default; a database restored from an older cluster
    # can still carry the old one, under which any role may create here.
    cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    # Temporary tables and functions are PUBLIC's by default, in every
    # database; the owner keeps its own TEMP.
    cur.execute("SELECT current_database()")
    cur.execute(sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(
        sql.Identifier(cur.fetchone()[0])))
    cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
    # A database whose schema drifted from 001 (the master's predates the
    # unified file) may lack a relation the list names: that costs the
    # assistant the relation, not the node its start.
    cur.execute("SELECT name FROM unnest(%s::text[]) AS name "
                "WHERE to_regclass(format('public.%%I', name)) IS NULL", (list(ASSISTANT_READS),))
    missing = {name for (name,) in cur.fetchall()}
    if missing:
        logger.error("the assistant's reads name relations this database lacks: %s",
                     ", ".join(sorted(missing)))
    cur.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
        sql.SQL(", ").join(sql.Identifier(t) for t in ASSISTANT_READS if t not in missing), role))


def grant_assistant_read(cur, table: str) -> None:
    """The assistant's read of one table made anew in an old one's place,
    which took the grant with it, in the caller's transaction."""
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ASSISTANT_ROLE,))
    if table in ASSISTANT_READS and cur.fetchone():
        cur.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(table),
                                                                sql.Identifier(ASSISTANT_ROLE)))


def end_assistant_sessions(cur, keep: Optional[int] = None) -> int:
    """End every session of the assistant's login in this database but the
    one whose server pid is `keep`. Its session defaults are its own to
    change, so a statement of it can run on with no client — after a turn,
    after the backend that spawned it stopped — holding what it locked. On
    a cursor of a superuser or of a member of the login's role (the
    launcher's sautium: create_database). Returns how many were running a
    statement."""
    cur.execute("SELECT state, pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE usename = %s AND datname = current_database() "
                "AND pid IS DISTINCT FROM %s", (ASSISTANT_ROLE, keep))
    return sum(1 for state, ended in cur.fetchall() if ended and state == "active")


def revoke_large_object_creation(cur) -> None:
    """Creating a large object is PUBLIC's by default, and one outlives the
    session that made it — the one write left to a role that holds no table.
    Nothing of the node uses large objects. Only the cluster administrator
    may take them from PUBLIC, database by database: the launcher's setup,
    the Docker backend's start and a restore run this."""
    cur.execute("REVOKE EXECUTE ON FUNCTION lo_creat(integer), lo_create(oid), "
                "lo_from_bytea(oid, bytea) FROM PUBLIC")

# The PostgreSQL major the launcher runs: the archives pgsql/ is made from
# (pg_artifact — EDB's zip on Windows, Sautium's asset on macOS) and the
# Docker image's digest (docker-compose*.yml) all carry it; bump them
# together. A data folder is bound to its major: a server of another refuses
# it, and initialize_cluster says so and leaves it as it is.
EXPECTED_PG_MAJOR = 18

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"


def get_pg_bin_dir() -> Path:
    """The launcher's own pgsql/bin, by the name its programs can take
    (pg_path), else the PostgreSQL on PATH (a checkout run on Linux, where
    the machine provides PostgreSQL)."""
    from desktop.utils import get_project_root
    pg_dir = get_project_root() / "pgsql" / "bin"
    if pg_dir.exists():
        return for_postgres(pg_dir)
    pg_ctl = _which("pg_ctl")
    if pg_ctl:
        return Path(pg_ctl).parent
    raise FileNotFoundError(
        "PostgreSQL not found. Expected at pgsql/bin/ or in PATH."
    )


# What the node runs of EDB's Windows zip: the server, its libraries and its share.
# pgAdmin 4 alone is 704 MB in 17.6 k files of the zip's 900 MB in 20.5 k
# (FIRST-RUN-1 § 1.1, measured on Windows with Defender scanning each file).
# The macOS asset holds only what the node runs (scripts/macos-pg/pack.py).
PG_ZIP_PARTS = ("pgsql/bin/", "pgsql/lib/", "pgsql/share/")

# What pgsql/ was made from: a line `<artifact> <sha256>` for each archive
# in it — the server's, and on Windows pgvector's. A tree without the line of
# this release's pin is made again.
TREE_RECORD = "ARTIFACT"


def pg_artifact() -> str:
    """The archive pgsql/ is made from, by its name in
    desktop/downloads.ARTIFACTS: EDB's zip on Windows, and on macOS
    Sautium's asset for the interpreter's architecture (a launcher run under
    Rosetta takes the x86_64 build, as with deno)."""
    if IS_WINDOWS:
        return "postgresql"
    return "postgresql-macos-" + ("arm64" if platform.machine() == "arm64" else "x86_64")


def _tree_record(pgsql: Path) -> dict:
    """{artifact: sha256} of what `pgsql` was made from ({} for none)."""
    try:
        lines = (pgsql / TREE_RECORD).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    return {name: sha for name, _, sha in (line.partition(" ") for line in lines) if sha}


def _write_tree_record(pgsql: Path, record: dict) -> None:
    """Written whole or not at all: every start reads it, and none looks
    behind it, so what it names is on the disk before it (flush_tree)."""
    write_whole(pgsql / TREE_RECORD,
                "".join(f"{name} {sha}\n" for name, sha in sorted(record.items())).encode("utf-8"), mode=0o644)


def _tree_major(pgsql: Path) -> Optional[int]:
    """The PostgreSQL major of the binaries in `pgsql`, None where there are none."""
    pg_ctl = pgsql / "bin" / ("pg_ctl.exe" if IS_WINDOWS else "pg_ctl")
    if not pg_ctl.exists():
        return None
    try:
        said = _run_pg_cmd([str(pg_ctl), "--version"]).stdout       # "pg_ctl (PostgreSQL) 18.4"
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("%s --version: %s", pg_ctl, e)
        return None
    version = said.strip().rsplit(" ", 1)[-1]
    return int(version.split(".")[0]) if version.split(".")[0].isdigit() else None


def moving_from_homebrew() -> bool:
    """A Mac node that ran Homebrew's PostgreSQL until this release: a data
    folder and no tree of the launcher's own, not even one a start cut short
    left aside (ensure_postgres moves it)."""
    from desktop.utils import get_project_root
    root = get_project_root()
    return (IS_MACOS and not (root / "pgsql").exists() and not (root / "pgsql.old").exists()
            and (get_pg_data_dir() / "PG_VERSION").exists())


def data_folder_refusal() -> Optional[str]:
    """Why the node's data folder cannot run on this release's PostgreSQL,
    or None. Its folders first: one PostgreSQL has no name for (pg_path)
    would stop initdb after the downloads. A folder is a cluster once it has global/pg_control (initdb
    writes PG_VERSION first, so a PG_VERSION alone is an initdb cut short:
    initialize_cluster's to move aside). A cluster of another major, or one
    whose major cannot be read, is refused and left as it is — asked before
    the binaries are touched, so a node refused keeps the binaries that ran
    it (B-513): the move to another major is a named step with the owner's
    yes (pg_upgrade with both majors' binaries, or a dump and a restore)."""
    from desktop.utils import get_project_root
    data_dir = get_pg_data_dir()
    for folder in (data_dir, get_project_root() / "pgsql"):
        try:
            for_postgres(folder)
        except NoName as e:
            logger.error("%s", e)
            return (f"The database can't run in {folder}: PostgreSQL takes only folder names in plain Latin "
                    f"letters, and Windows couldn't give this one another name ({e.__cause__}). Nothing was "
                    "downloaded. Sautium will run under a Windows account whose folder has a plain Latin name.")
    if not (data_dir / "global" / "pg_control").exists():
        return None
    major = _datadir_pg_major(data_dir)
    if major == EXPECTED_PG_MAJOR:
        return None
    logger.error("The data folder %s is PostgreSQL %s's and this release runs %s: not started, "
                 "the folder left as it is", data_dir, major, EXPECTED_PG_MAJOR)
    if major is None:
        return ("The database didn't start: the PostgreSQL version of its folder could not be read. "
                f"Nothing was changed: the folder ({data_dir}) is kept as it is.")
    return (f"The database didn't start: its folder is from PostgreSQL {major}, and this Sautium runs "
            f"PostgreSQL {EXPECTED_PG_MAJOR}. Nothing was changed: the folder ({data_dir}) is kept as it is.")


def ensure_postgres(progress_cb: Optional[Callable] = None) -> Optional[str]:
    """PostgreSQL's binaries in <project root>/pgsql, made from the archive
    this release pins (pg_artifact): None once the node can start on them,
    otherwise the line that says why not.

    One path on both platforms, keyed by the pin (pgsql/ARTIFACT): a tree
    made from another — an earlier release's minor, a tree from before the
    record, none at all on a Mac that ran Homebrew's — is made again at this
    start (MAC-PG-1 D7). The new tree is made whole beside the old one
    (pgsql.new, its record written last, so a staged tree with the pin's
    record is complete and a later start takes it as it is), the server on
    the data folder stopped (_stop_on_data_dir), and the two swapped by
    rename. A start cut short between the renames finds pgsql.old alone and
    puts it back first.

    A new tree that cannot be made or swapped in — offline, the server not
    stopping, a file of the new tree held by a scanner — leaves the node on
    the tree it has when that one is of this major: said in the log, and
    tried again at the next start with what was staged. Only a node with no
    such tree (a new install, a Mac moving from Homebrew) is stopped, with
    the reason. The data folder is never touched here (initialize_cluster's),
    nor Homebrew's packages: they may serve the person's own databases.

    On Windows the tree holds Microsoft's C++ runtime beside its programs
    (vc_runtime: EDB's zip carries none beside them): put into a new tree
    before it runs, and into the tree in place at every start. A tree in
    place that cannot have it this start (offline, a release before
    WIN-VCRT-1 installed it) runs on the machine's own while its programs
    load that."""
    from desktop.utils import get_project_root
    failure = _settle_tree(progress_cb)
    if failure is None and IS_WINDOWS:
        failure = _place_runtime(get_project_root() / "pgsql" / "bin", progress_cb, in_place=True)
    return failure


def _settle_tree(progress_cb: Optional[Callable]) -> Optional[str]:
    """ensure_postgres's tree of the pin in pgsql/, or the one of the
    major the node runs on while the pin's cannot be had: None, otherwise
    why the node cannot start."""
    from desktop.utils import get_project_root
    refusal = data_folder_refusal()
    if refusal is not None:
        return refusal
    root = get_project_root()
    pgsql, staging, retired = root / "pgsql", root / "pgsql.new", root / "pgsql.old"
    name = pg_artifact()
    artifact = ARTIFACTS[name]
    if not pgsql.exists() and retired.exists():
        try:
            os.replace(retired, pgsql)
        except OSError as e:
            logger.error("The previous PostgreSQL could not be put back from %s: %s", retired, e)
            return f"PostgreSQL could not be updated: {e}. {_CLOSE_IT}"
        logger.warning("A start cut short left PostgreSQL in %s: put back", retired)
    if _tree_record(pgsql).get(name) == artifact.sha256:
        _remove_leftover(staging)
        _remove_leftover(retired)
        return None

    usable = _tree_major(pgsql) == EXPECTED_PG_MAJOR
    logger.info("Installing PostgreSQL from %s (pgsql/ holds %s)", artifact.url,
                "another build of this major" if usable else "nothing that runs this release's data")
    failure = _stage(name, artifact, root, staging, progress_cb)
    if failure is None:
        failure = _stop_on_data_dir((pgsql if usable else staging / "pgsql") / "bin")
    if failure is None:
        failure = _swap(pgsql, staging, retired)
    if failure is None:
        logger.info("PostgreSQL installed from %s", name)
        return None
    if usable and _tree_major(pgsql) == EXPECTED_PG_MAJOR:
        logger.warning("This release's PostgreSQL was not installed (%s): this start runs the one in %s, "
                       "and the next start tries again", failure, pgsql)
        return None
    return failure


def _remove_leftover(path: Path) -> None:
    """A tree no start runs from: removed, or left for a later start when a
    file of it is still held (Windows)."""
    if path.exists():
        try:
            shutil.rmtree(path)
        except OSError as e:
            logger.warning("%s stays until a later start: %s", path, e)


def _stage(name: str, artifact, root: Path, staging: Path, progress_cb: Optional[Callable]) -> Optional[str]:
    """The pin's tree, complete, in staging/pgsql — kept from a start that
    did not swap it in, otherwise fetched (downloads.fetch: checked against
    the pin) and unpacked, on Windows with pgvector in it: None once it is
    there, otherwise why not."""
    record = _tree_record(staging / "pgsql")
    if record.get(name) == artifact.sha256:
        logger.info("PostgreSQL's new tree is staged already in %s", staging)
    else:
        failure = _fetch_tree(name, artifact, root, staging, progress_cb)
        if failure is not None:
            return failure
        record = {name: artifact.sha256}
    if IS_WINDOWS and record.get("pgvector") != ARTIFACTS["pgvector"].sha256:
        # Windows' zip has no pgvector: in the new tree before it runs, so a
        # swap never leaves a node without it
        failure = _install_pgvector_windows(staging / "pgsql", progress_cb)
        if failure is not None:
            return failure
        try:
            _write_tree_record(staging / "pgsql", {**record, "pgvector": ARTIFACTS["pgvector"].sha256})
        except OSError as e:
            return f"PostgreSQL could not be updated: {e}. {_CLOSE_IT}"
    if IS_WINDOWS:
        # The runtime too, so a swap never leaves the node a tree whose
        # programs cannot load
        return _place_runtime(staging / "pgsql" / "bin", progress_cb, in_place=False)
    return None


def _not_downloaded(e: Exception) -> str:
    return f"PostgreSQL, the database, did not download ({e}). Sautium cannot start without it: {advice(e)}"


def _not_unpacked(e: Exception) -> str:
    return (f"PostgreSQL could not be unpacked ({e}). Sautium cannot start without it: check the free "
            f"disk space, {THEN_TRY_AGAIN}")


def _place_runtime(bin_dir: Path, progress_cb: Optional[Callable], in_place: bool) -> Optional[str]:
    """Microsoft's C++ runtime beside the programs in `bin_dir`: None once
    it is, or, `in_place`, while those programs load the machine's own;
    otherwise why the node cannot start. A staged tree is never judged by
    its programs: _get_pg_env's PATH names the tree in place, where the
    loader would find that tree's copies and pass a tree that, swapped in,
    has none."""
    try:
        vc_runtime.place(bin_dir, vc_runtime.POSTGRESQL, progress_cb)
        return None
    except vc_runtime.Unavailable as e:
        failure = _not_downloaded(e)
    except OSError as e:
        failure = _not_unpacked(e)
    if in_place and _programs_load(bin_dir):
        logger.warning("PostgreSQL's C++ runtime is not in %s (%s): this start runs on the machine's own, and the "
                       "next start places it", bin_dir, failure)
        return None
    logger.error("PostgreSQL's C++ runtime is not in %s: %s", bin_dir, failure)
    return failure


def _programs_load(bin_dir: Path) -> bool:
    """Whether the server in `bin_dir` starts on the DLLs the loader finds:
    postgres imports the whole runtime (vcruntime140 itself, msvcp140 and
    vcruntime140_1 through ICU), and the loader resolves every import before
    main runs, so `--version` ends with 0 only when each was found; a missing
    one ends it with DLL_NOT_FOUND, no dialog under the launcher's error
    mode."""
    postgres = bin_dir / "postgres.exe"
    if not postgres.exists():
        return False
    try:
        return _run_pg_cmd([str(postgres), "--version"]).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("%s --version: %s", postgres, e)
        return False


def _fetch_tree(name: str, artifact, root: Path, staging: Path, progress_cb: Optional[Callable]) -> Optional[str]:
    """The pin's archive unpacked into staging/pgsql, its record written
    last: None once it is, otherwise why not."""
    if staging.exists():
        try:
            shutil.rmtree(staging)
        except OSError as e:
            return f"PostgreSQL could not be updated: {e}. {_CLOSE_IT}"

    if moving_from_homebrew():
        what = f"Moving the database to Sautium's own PostgreSQL {MACOS_PG['postgresql'].split('-')[0]} (once)"
    else:
        what = "Downloading PostgreSQL"
    said = [-1]

    def _progress(done: int, total: int) -> None:
        mb = done // 1_000_000
        if progress_cb and mb != said[0]:
            said[0] = mb
            progress_cb(f"{what} — {mb} of {total // 1_000_000} MB" if total else f"{what} — {mb} MB")

    archive = root / ("_postgresql_download" + (".zip" if artifact.url.endswith(".zip") else ".tar.xz"))
    try:
        try:
            fetch(name, archive, _progress)
        except (OSError, http.client.HTTPException, Refused) as e:
            logger.error("PostgreSQL did not download: %s", e)
            return _not_downloaded(e)
        if progress_cb:
            progress_cb("Unpacking PostgreSQL…")
        try:
            staging.mkdir()
            if artifact.url.endswith(".zip"):
                with zipfile.ZipFile(archive) as zf:
                    zf.extractall(staging, [m for m in zf.namelist() if m.startswith(PG_ZIP_PARTS)])
            else:
                with tarfile.open(archive, "r:xz") as tf:
                    tf.extractall(staging, [m for m in tf.getmembers() if m.name.split("/")[0] == "pgsql"],
                                  filter="data")
            flush_tree(staging)
            _write_tree_record(staging / "pgsql", {name: artifact.sha256})
        except (OSError, zipfile.BadZipFile, tarfile.TarError) as e:
            logger.error("PostgreSQL was not unpacked: %s", e)
            return _not_unpacked(e)
    finally:
        _remove_file(archive)
    return None


def _remove_file(path: Path) -> None:
    """A download no start reads again: removed, or left to the next start's
    download, which writes over it, while a scanner still holds it."""
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("%s stays: %s", path, e)


def _swap(pgsql: Path, staging: Path, retired: Path) -> Optional[str]:
    """staging/pgsql in pgsql's place, the old tree aside and then removed:
    None once it is. A second rename that fails puts the old tree back."""
    try:
        if retired.exists():
            shutil.rmtree(retired)
        if pgsql.exists():
            os.replace(pgsql, retired)
    except OSError as e:
        logger.error("The previous PostgreSQL could not be moved aside: %s", e)
        return f"PostgreSQL could not be updated: {e}. {_CLOSE_IT}"
    try:
        os.replace(staging / "pgsql", pgsql)
    except OSError as e:
        # A file of the new tree still held — a scanner reading what was just
        # unpacked (Windows); the next start takes the staged tree again
        logger.error("PostgreSQL's new tree was not swapped in: %s", e)
        if retired.exists():
            try:
                os.replace(retired, pgsql)
            except OSError as back:
                logger.error("The previous PostgreSQL stays in %s until the next start puts it back: %s",
                             retired, back)
        return f"PostgreSQL could not be updated: {e}. {_CLOSE_IT}"
    _remove_leftover(staging)
    _remove_leftover(retired)
    return None


def _running_postmaster(data_dir: Path):
    """The PostgreSQL server postmaster.pid names while it runs, as a
    psutil.Process — the one rule for "our PostgreSQL runs": pg_ctl status
    asks only whether the number is somebody's, so on macOS a file a power
    cut left was a running server for as long as another program held it
    (until 2026-12-23). None for no file, or a pid file a crash left whose
    number is gone or another process's now — another program's, another
    server's or one of its backends (all named postgres), told by the start
    time the file records (its third line, the postmaster's own, in epoch
    seconds). pg_ctl stop signals whatever the file names, so it is asked
    only for the server this is. The slack is wide (a process's start as the
    OS dates it and the time the server read moments later, a clock stepped
    since): a number taken again was taken after its first holder ended,
    long after that holder's start. A clock stepped by more is told by the
    process's own arguments."""
    import psutil
    try:
        lines = (data_dir / "postmaster.pid").read_text().split("\n")
        pid, started = int(lines[0]), int(lines[2])
    except (FileNotFoundError, ValueError, IndexError):
        return None
    try:
        process = psutil.Process(pid)
        created = process.create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
    if abs(created - started) > 60 and not _started_on(process, data_dir):
        logger.warning("postmaster.pid in %s names PID %d, a process started at %.0f, not the server's %d: "
                       "no PostgreSQL server runs there", data_dir, pid, created, started)
        return None
    return process


def _started_on(process, data_dir: Path) -> bool:
    """Whether a process was started as the server of `data_dir`."""
    import psutil
    try:
        words = process.cmdline()
    except (psutil.Error, OSError):
        return False            # another account's: no server of ours
    names = (data_dir, for_postgres(data_dir))
    return any(flag == "-D" and Path(folder) in names for flag, folder in zip(words, words[1:]))


# How long a stop may take: the server writes everything it holds to the disk
# first. Above pg_ctl's own 60 s.
_STOP_SECONDS = 90


def _pg_ctl_stop(pg_bin: Path, data_dir: Path) -> Optional[str]:
    """None once the server of `data_dir` ended, else pg_ctl's word."""
    try:
        result = _run_pg_cmd([str(pg_bin / "pg_ctl"), "stop", "-D", str(for_postgres(data_dir)), "-m", "fast",
                              "-w", "-t", str(_STOP_SECONDS)], timeout=_STOP_SECONDS + 30)
    except subprocess.TimeoutExpired as e:
        return f"no answer in {e.timeout:.0f} s"
    except OSError as e:
        return str(e)
    return None if result.returncode == 0 else (result.stderr or result.stdout).strip()


def _stop_on_data_dir(pg_bin: Path) -> Optional[str]:
    """Stop the server running on the node's data folder, with `pg_bin`'s
    pg_ctl (any build of the major stops it, Homebrew's included): None once
    none runs there, else why it still does."""
    import psutil
    data_dir = get_pg_data_dir()
    server = _running_postmaster(data_dir)
    if server is None:
        return None
    logger.warning("A PostgreSQL server (PID %d) still runs on %s, from binaries about to be replaced: "
                   "stopping it", server.pid, data_dir)
    said = _pg_ctl_stop(pg_bin, data_dir)
    if said is None and IS_WINDOWS:
        # pg_ctl returns once the pid file is gone; Windows frees the files
        # of the binaries only at the process's end (a wait on its handle)
        try:
            server.wait(timeout=30)
        except psutil.TimeoutExpired:
            said = f"PID {server.pid} still runs"
    if said is not None:
        logger.error("pg_ctl stop: %s", said)
        return f"PostgreSQL could not be updated: the database's server did not stop ({said[:200]})"
    return None


def _install_pgvector_windows(pgsql_dir: Path, progress_cb: Optional[Callable]) -> Optional[str]:
    """The pinned pgvector build's files into `pgsql_dir`: None once they
    are, otherwise the line that says why not."""
    ext_dir = pgsql_dir / "share" / "extension"
    zip_path = pgsql_dir.parent / "_pgvector_download.zip"
    try:
        if progress_cb:
            progress_cb("Downloading pgvector extension...")
        fetch("pgvector", zip_path)
        if progress_cb:
            progress_cb("Installing pgvector...")

        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(tmp)

            lib_dir = pgsql_dir / "lib"
            ext_dir.mkdir(parents=True, exist_ok=True)
            # The control file last: its presence is what says "installed"
            for kind, folder in (("*.dll", lib_dir), ("*.sql", ext_dir), ("*.control", ext_dir)):
                laid = [shutil.copy2(f, folder / f.name) for f in tmp_path.rglob(kind)]
                flush_tree(folder, laid)
                for path in laid:
                    logger.info(f"Installed {path.name} -> {folder}")
    except (OSError, http.client.HTTPException, zipfile.BadZipFile, Refused) as e:
        logger.error(f"pgvector was not installed: {e}")
        return (f"pgvector, the database's search extension, did not download ({e}). Sautium cannot "
                f"start without it: {advice(e)}")
    finally:
        _remove_file(zip_path)
    logger.info("pgvector extension installed successfully")
    return None


def ensure_pgvector_windows(progress_cb: Optional[Callable] = None) -> Optional[str]:
    """pgvector in Windows' portable PostgreSQL: None once it is there,
    otherwise the line that says why the node cannot start. Not optional:
    the schema (migration 001) creates the extension on every node. A tree
    ensure_postgres makes has it (_stage); this installs the pin into a tree
    whose record lacks it — another pgvector pin, or a tree of an earlier
    release this start runs on while its new one waits — asked at every
    start. One whose own pgvector is there runs on it while the pin cannot
    be fetched."""
    from desktop.utils import get_project_root
    pgsql_dir = get_project_root() / "pgsql"
    record = _tree_record(pgsql_dir)
    installed = (pgsql_dir / "share" / "extension" / "vector.control").exists()
    if record.get("pgvector") == ARTIFACTS["pgvector"].sha256 and installed:
        return None
    failure = _install_pgvector_windows(pgsql_dir, progress_cb)
    if failure is None:
        try:
            _write_tree_record(pgsql_dir, {**record, "pgvector": ARTIFACTS["pgvector"].sha256})
        except OSError as e:
            logger.warning("pgvector is installed; its record waits for the next start: %s", e)
        return None
    if installed:
        logger.warning("The pinned pgvector was not installed (%s): this start runs the one in %s",
                       failure, pgsql_dir)
        return None
    return failure


# ================================================================
# Media CLI tools (audio decode / fingerprint / transcode)
# ================================================================
# The audio pipeline shells out to external binaries: ffmpeg (+ ffprobe) for
# the shared 48kHz decode path (embeddings + analysis) and every transcode
# (FLAC and Opus are ffmpeg's own encoders), fpcalc (Chromaprint) for the
# content-address fingerprint, and deno, the sandboxed JavaScript runtime
# yt-dlp solves YouTube's player challenges in. A fresh node missing any fails
# those steps silently (ffmpeg: 0 embeddings; fpcalc: no fingerprint
# provenance; deno: yt-dlp limps along on a deprecated runtime-less path that
# breaks whenever YouTube moves). The launcher installs them all at first run
# so the app is self-contained.
#
# yt-dlp itself is NOT here: the backend installs yt-dlp's own stable build
# into the node's cache, checked against its release key, and keeps it
# current itself (streaming/ytdlp_release.py).

# What a launcher downloads beside the tree, each the artifact of that name in
# desktop/downloads.ARTIFACTS (which pins its version and digest), unpacked
# into <project root>/<binary>/bin (ensure_media_tools names them per OS).
# The Windows ffmpeg zip also carries ffprobe; the extractor copies every
# .exe beside it. A Mac's ffmpeg and ffprobe are Sautium's own build, with
# its git (desktop/macos_tools).
_MEDIA_TOOLS = ("ffmpeg", "fpcalc", "deno")


def _macos_arch() -> str:
    return "aarch64" if platform.machine() == "arm64" else "x86_64"


def media_tool_dirs() -> list:
    """Dirs to prepend to a child-process PATH so the media binaries resolve,
    independent of how the launcher itself was started. A Mac's are named
    whether their tools are there yet or not (macos_tools.path_dirs): the
    launcher puts them on its own PATH at its start (utils.repair_gui_path),
    before its first run has fetched them."""
    from desktop.utils import get_project_root
    root = get_project_root()
    if IS_MACOS:
        from desktop import macos_tools
        from desktop.config_manager import get_data_dir
        return (macos_tools.path_dirs(get_data_dir())
                + [str(root / b / "bin") for b in ("fpcalc", "deno", "node")])
    if IS_WINDOWS:
        return [str(root / b / "bin") for b in _MEDIA_TOOLS if (root / b / "bin").exists()]
    return []


def _which_tool(binary: str) -> Optional[str]:
    """A media binary on PATH, or in the platform's known install dirs."""
    found = shutil.which(binary)
    if found:
        return found
    exe = binary + ".exe" if IS_WINDOWS else binary
    for d in media_tool_dirs():
        cand = Path(d) / exe
        if cand.exists():
            return str(cand)
    return None


def pinned_fpcalc() -> Optional[Path]:
    """The fpcalc a launcher runs, there yet or not: the release's pinned
    build, beside the tree. Its path is named to the backend (backend.env's
    FPCALC), whose fingerprinter runs it alone, never another found on PATH:
    the fingerprint is the content address, and Homebrew's fpcalc 1.6
    printed most 16-bit files otherwise (MAC-TOOLS-1). None where no build
    is pinned (a launcher on Linux runs the package manager's)."""
    if not (IS_MACOS or IS_WINDOWS):
        return None
    from desktop.utils import get_project_root
    return get_project_root() / "fpcalc" / "bin" / ("fpcalc.exe" if IS_WINDOWS else "fpcalc")


def ensure_media_tools(progress_cb: Optional[Callable] = None) -> dict:
    """Ensure every media CLI binary (ffmpeg, fpcalc, deno) is present.
    Idempotent per tool. Non-fatal — a failure leaves that one step degraded,
    never blocks setup. Returns {binary: present?}.

    fpcalc is the pinned build (pinned_fpcalc) whatever PATH holds, and a
    release that moves its pin brings the new one (_download_tool's stamp);
    a Mac's ffmpeg is Sautium's own (macos_tools). Of ffmpeg and deno, one
    the person installed serves as well."""
    if IS_MACOS:
        from desktop import macos_tools
        from desktop.config_manager import get_data_dir
        return {
            "ffmpeg": macos_tools.ensure(get_data_dir(), progress_cb),
            "fpcalc": _download_tool("fpcalc", "fpcalc-macos", progress_cb),
            "deno": bool(_which_tool("deno"))
                    or _download_tool("deno", f"deno-macos-{_macos_arch()}", progress_cb),
        }
    if IS_WINDOWS:
        return {
            "ffmpeg": bool(_which_tool("ffmpeg")) or _download_tool("ffmpeg", "ffmpeg", progress_cb),
            "fpcalc": _download_tool("fpcalc", "fpcalc", progress_cb),
            "deno": bool(_which_tool("deno")) or _download_tool("deno", "deno-windows", progress_cb),
        }
    result = {binary: bool(_which_tool(binary)) for binary in _MEDIA_TOOLS}
    for binary in (b for b, there in result.items() if not there):
        logger.warning("%s not found on PATH — install it via your package manager", binary)
    return result


# Node for the AI agents — Claude Code and Codex both ship as npm packages:
# nodejs.org's own build (desktop/downloads.ARTIFACTS, "node" on Windows,
# "node-macos-<arch>" on a Mac, the current LTS at the time of the bump),
# unpacked beside the other tools as <project_root>/node
# (utils.get_bundled_node_dir looks there first).
NODE_MIN_MAJOR = 18
# The AI screen's two installs may start together, and each would write the
# same archive and folder: one fetch, and the other finds its Node
_node_lock = threading.Lock()


def fetches_node() -> bool:
    """Sautium downloads Node itself here (install_node); a Linux launcher
    runs on the host's."""
    return IS_WINDOWS or IS_MACOS


def node_download_mb() -> int:
    """nodejs.org's archive for this OS, as said before it is fetched."""
    return 35 if IS_WINDOWS else 27


def node_serves() -> bool:
    """A Node the agents' installs can run, the bundled one first (utils)."""
    from desktop.utils import detect_node_version
    version = detect_node_version()
    return version is not None and version[0] >= NODE_MIN_MAJOR


def install_node(progress_cb: Optional[Callable] = None) -> bool:
    """Deliberately NOT in _MEDIA_TOOLS: Node is only needed when the user
    picks an agent, and a node install is a minute the rest of setup should
    not spend on everyone. The wizard's Node panel and the AI screen's
    install (routers/settings) both run it. True once a Node 18+ is there,
    False where Sautium fetches none (Linux); a failed download raises with
    its reason."""
    with _node_lock:
        if node_serves():
            return True
        if not fetches_node():
            return False
        _download_node(progress_cb)
        return True


def _download_node(progress_cb: Optional[Callable] = None) -> None:
    import tarfile
    from desktop.utils import get_project_root
    root = get_project_root()
    target, beside = root / "node", root / "_node_unpacked"
    if IS_WINDOWS:
        artifact, archive, program = "node", root / "_node_download.zip", "node.exe"
    else:
        arch = "arm64" if platform.machine() == "arm64" else "x86_64"
        artifact, archive, program = f"node-macos-{arch}", root / "_node_download.tar.xz", "bin/node"
    try:
        if progress_cb:
            progress_cb(f"Downloading Node.js (~{node_download_mb()} MB)...")
        fetch(artifact, archive)
        # Unpacked beside its destination so the final move is a rename. Never
        # in a folder of tempfile's: on Windows what is made there is its
        # owner's alone, which after a start as administrator are the
        # Administrators, and what is moved out keeps that — no later start
        # without those rights could read node/.
        shutil.rmtree(beside, ignore_errors=True)
        beside.mkdir()
        if IS_WINDOWS:
            with zipfile.ZipFile(archive, "r") as zf:
                zf.extractall(beside)
        else:
            # npm and npx are links into lib/node_modules: kept, inside the folder
            with tarfile.open(archive) as tar:
                tar.extractall(beside, filter="data")
        unpacked = next(beside.glob("node-v*"), None)
        if unpacked is None:
            raise RuntimeError("node-v* not found in the archive")
        flush_tree(unpacked)
        shutil.rmtree(target, ignore_errors=True)
        shutil.move(str(unpacked), str(target))
        if not (target / program).exists():
            raise RuntimeError(f"{program} not found in the archive")
        logger.info("Node.js installed to %s", target)
    except Exception as e:
        logger.error("Failed to download Node.js: %s", e)
        raise RuntimeError(f"Node.js download failed: {e}") from e
    finally:
        archive.unlink(missing_ok=True)
        shutil.rmtree(beside, ignore_errors=True)


def _download_tool(binary: str, artifact: str, progress_cb: Optional[Callable] = None) -> bool:
    """Upstream's archive — `artifact` in desktop/downloads.ARTIFACTS, a zip
    or a .tar.gz, checked before it is opened — unpacked into
    <project root>/<binary>/bin: beside the tree, gitignored, one of
    media_tool_dirs(). The folder holds the digest it came from (`.pinned`),
    so a release that moves the pin brings the new build."""
    import tarfile
    import tempfile
    from desktop.downloads import ARTIFACTS
    from desktop.utils import get_project_root
    bin_dir = get_project_root() / binary / "bin"
    stamp = bin_dir.parent / ".pinned"
    exe = binary + ".exe" if IS_WINDOWS else binary
    pin = ARTIFACTS[artifact].sha256
    if (bin_dir / exe).exists() and stamp.is_file() and stamp.read_text(encoding="ascii") == pin:
        return True
    tarball = ARTIFACTS[artifact].url.endswith(".tar.gz")
    archive = get_project_root() / f"_{binary}_download.{'tar.gz' if tarball else 'zip'}"
    try:
        if progress_cb:
            progress_cb(f"Downloading {binary}...")
        # Every backend start runs this until the tool is there: a stalled
        # connection fails after a minute of silence (fetch's timeout)
        fetch(artifact, archive)
        bin_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            if tarball:
                with tarfile.open(archive) as tar:
                    tar.extractall(tmp, filter="data")
            else:
                with zipfile.ZipFile(archive, "r") as zf:
                    zf.extractall(tmp)
            hits = list(Path(tmp).rglob(exe))
            if not hits:
                logger.error("%s not found in downloaded archive", exe)
                return False
            # ffmpeg's Windows zip ships ffprobe alongside.
            sources = list(hits[0].parent.glob("*.exe")) if IS_WINDOWS else hits[:1]
            # The tool itself last, then its stamp: the next start asks
            # whether they are there, so not before the siblings are.
            sources.sort(key=lambda src: src.name == exe)
            for src in sources:
                # Renamed into place: a binary that exists is a whole one, and
                # executable (zipfile drops the archive's mode bits).
                part = bin_dir / f"{src.name}.part"
                shutil.copy2(src, part)
                part.chmod(0o755)
                flush_tree(bin_dir, [part.name])
                os.replace(part, bin_dir / src.name)
        stamp.write_text(pin, encoding="ascii")
        logger.info("%s installed to %s", binary, bin_dir)
        return (bin_dir / exe).exists()
    except Exception as e:
        logger.error("Failed to download %s: %s", binary, e)
        if progress_cb:
            progress_cb(f"{binary} download failed: {e}")
        return (bin_dir / exe).exists()     # an earlier pin's build stays and runs
    finally:
        archive.unlink(missing_ok=True)


def get_pg_data_dir() -> Path:
    """Get the PostgreSQL data directory."""
    from desktop.config_manager import get_data_dir
    return get_data_dir() / "pgdata"


def cluster_made() -> bool:
    """Whether the data folder holds a cluster: pg_control is initdb's word
    that it finished."""
    return (get_pg_data_dir() / "global" / "pg_control").exists()


def _which(name: str) -> Optional[str]:
    """Find executable in PATH, with .exe suffix on Windows."""
    if IS_WINDOWS and not name.endswith(".exe"):
        name += ".exe"
    return shutil.which(name)


def _get_pg_env() -> dict:
    """Environment for the PostgreSQL binaries: its own bin/lib on PATH, and a
    locale that is definitely valid.

    PG 18 aborts at startup with "postmaster became multithreaded during
    startup" when the process has no usable locale — macOS resolves one through
    Core Foundation, which spawns a thread, and the postmaster refuses to fork
    from a multithreaded parent. Only a terminal sets LANG, so this is invisible
    until the launcher runs as a GUI app started from the Dock, where the whole
    node then fails at "Starting PostgreSQL...". C is not a fallback here but
    the right answer: initialize_cluster runs initdb with --locale=C, so the
    processes and the cluster agree (per-database collation is ICU and
    unaffected).
    """
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    sep = os.pathsep
    try:
        pg_bin = get_pg_bin_dir()
        pg_lib = pg_bin.parent / "lib"
        # pgsql/bin and pgsql/lib first on PATH, where Windows looks for the
        # DLLs; the macOS build finds its dylibs by @rpath, beside itself
        env["PATH"] = f"{pg_bin}{sep}{pg_lib}{sep}{env.get('PATH', '')}"
    except FileNotFoundError:
        pass
    return env


def _run_pg_cmd(cmd: list, env: Optional[dict] = None, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a PostgreSQL command with CREATE_NO_WINDOW on Windows: the program
    by the name it can take of its own folder, a path among its words the
    caller's to name so (pg_path)."""
    cmd = [str(for_postgres(Path(cmd[0]))), *cmd[1:]]
    if env is None:
        env = _get_pg_env()
    kwargs = {
        "capture_output": True,
        "text": True,
        "errors": "replace",        # a path in it is in the machine's code page
        "timeout": timeout,
        "env": env,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    logger.debug(f"Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, **kwargs)
    if result.returncode != 0:
        logger.debug(f"stdout: {result.stdout}")
        logger.debug(f"stderr: {result.stderr}")
    return result


def _datadir_pg_major(data_dir: Path) -> Optional[int]:
    """Major version of an existing pgdata, or None if absent/unreadable.
    A datadir is bound to its major: a server of another refuses it."""
    pv = data_dir / "PG_VERSION"
    if not pv.exists():
        return None
    try:
        return int(pv.read_text().strip().split(".")[0])
    except ValueError:
        return None


# initdb's bound: a cut one leaves only its own folder (initialize_cluster)
INITDB_TIMEOUT_S = 300

# A Windows program's exit code when the loader did not find a DLL it
# imports (STATUS_DLL_NOT_FOUND): it wrote nothing, and with the launcher's
# error mode no dialog said it either (utils.fail_critical_errors)
DLL_NOT_FOUND = 0xC0000135
DLL_NOT_FOUND_SAID = "a library it needs was not found (0xC0000135)"


def initialize_cluster(password: str, progress_cb: Optional[Callable] = None,
                       notes: Optional[list] = None) -> Optional[str]:
    """The node's data folder, a cluster of EXPECTED_PG_MAJOR: made when
    there is none, kept as it is when there is. None once it is ready,
    otherwise why the start stops.

    The folder is the node — its library, its listening, its friends — and
    is never deleted (B-513). A cluster of another major is refused
    (data_folder_refusal). initdb runs into a folder of its own beside it
    (pgdata.initdb), renamed into place only once made and configured, so a
    data folder is always a whole cluster; a cut-short initdb's folder is
    initdb's alone and goes at the next start. A folder that is not empty and
    no cluster (no global/pg_control: an initdb an earlier release cut short)
    is moved aside under a dated name and said — in the log, on the way and
    in `notes`, the lines the launcher shows once the services are up."""
    pg_bin = get_pg_bin_dir()
    data_dir = get_pg_data_dir()
    staging = data_dir.with_name(data_dir.name + ".initdb")
    refusal = data_folder_refusal()
    if refusal is not None:
        return refusal
    if cluster_made():
        _remove_leftover(staging)
        logger.info(f"PostgreSQL cluster already exists at {data_dir}")
        return None
    if data_dir.exists() and any(data_dir.iterdir()):
        aside = data_dir.with_name(f"{data_dir.name}.incomplete-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            os.replace(data_dir, aside)
        except OSError as e:
            logger.error("The data folder %s holds no cluster and could not be moved aside: %s", data_dir, e)
            return (f"The database folder was incomplete and could not be moved aside ({e}). "
                    f"{_CLOSE_IT}")
        # Said now: a start that stops before the new cluster is made finds
        # no folder to move, and this line is where the old one went
        line = f"The database folder was incomplete: it was moved aside to {aside}, and a new database was made."
        logger.warning("The data folder %s held no cluster (no global/pg_control): moved aside to %s",
                       data_dir, aside)
        if progress_cb:
            progress_cb(line)
        if notes is not None:
            notes.append(line)

    try:
        if staging.exists():
            shutil.rmtree(staging)
        data_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.error("initdb's folder %s could not be made ready: %s", staging, e)
        return f"The database could not be created: {e}. {_CLOSE_IT}"

    if progress_cb:
        progress_cb("Initializing PostgreSQL database cluster...")

    logger.info(f"Initializing PostgreSQL cluster at {data_dir}")

    # The password in a file beside the folders, never in initdb's own
    pw_file = data_dir.parent / ".pwfile"
    pw_file.write_text(password, encoding="utf-8")

    try:
        initdb = str(pg_bin / "initdb")
        logger.info(f"Running: {initdb} -D {staging}")
        try:
            result = _run_pg_cmd(
                [
                    initdb,
                    "-D", str(for_postgres(staging)),
                    "-U", "postgres",
                    "-E", "UTF8",
                    "--locale=C",
                    f"--pwfile={for_postgres(pw_file)}",
                    "-A", "md5",
                ],
                timeout=INITDB_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            logger.error("initdb did not finish in %d s", INITDB_TIMEOUT_S)
            return f"The database could not be created (initdb): initdb did not finish in {INITDB_TIMEOUT_S} s"

        if result.returncode != 0:
            err_msg = (result.stderr or result.stdout
                       or (DLL_NOT_FOUND_SAID if result.returncode == DLL_NOT_FOUND else "Unknown error"))
            logger.error(f"initdb failed (rc={result.returncode}): {err_msg}")
            return f"The database could not be created (initdb): {err_msg.strip()[:200]}"

        # Configure for local connections
        _configure_pg_hba(staging)
        _configure_postgresql_conf(staging)
        try:
            if data_dir.exists():
                data_dir.rmdir()            # empty: a folder with anything in it went aside above
            os.replace(staging, data_dir)
        except OSError as e:
            # A file initdb wrote still held (a scanner, Windows): the next
            # start makes the cluster again
            logger.error("The new cluster in %s was not renamed to %s: %s", staging, data_dir, e)
            return f"The database could not be created: {e}. {_CLOSE_IT}"
        logger.info("PostgreSQL cluster initialized successfully")
    finally:
        pw_file.unlink(missing_ok=True)
    return None


def _configure_pg_hba(data_dir: Path) -> None:
    """Configure pg_hba.conf for localhost md5 auth."""
    hba_path = data_dir / "pg_hba.conf"
    hba_content = """# Sautium - PostgreSQL HBA Configuration
# TYPE  DATABASE  USER  ADDRESS  METHOD
local   all       all            md5
host    all       all   127.0.0.1/32  md5
host    all       all   ::1/128       md5
"""
    write_whole(hba_path, hba_content.encode("utf-8"))


def _pg_memory_tier() -> str:
    """RAM-tiered memory settings for the embedded PG (HARDWARE-TIERS §6.13).
    Stock initdb values (128MB/64MB) starve a big-library node — MB-slice
    ANALYZE and HNSW scans thrash the buffer pool — while a low-RAM machine
    must keep them. Tier by total RAM, mirroring the hardware-profile
    thresholds; psutil is a desktop-venv dependency so it's always present
    here."""
    import psutil
    from desktop.machine_tier import memory_limit_kib
    kib = memory_limit_kib()
    ram_gb = (kib * 1024 if kib is not None else psutil.virtual_memory().total) / 1e9
    if ram_gb >= 24:
        return ("shared_buffers = '1GB'\n"
                "effective_cache_size = '6GB'\n"
                "maintenance_work_mem = '512MB'\n"
                "work_mem = '16MB'\n")
    if ram_gb >= 15:
        return ("shared_buffers = '512MB'\n"
                "effective_cache_size = '4GB'\n"
                "maintenance_work_mem = '256MB'\n"
                "work_mem = '8MB'\n")
    return ""   # <15GB: stock defaults are the safe choice


# pgvector's query settings the node relies on, stated rather than left to
# the build: 1.0 (the Mac's) turned HNSW's iterative scan on by default,
# 0.8 (Windows', the Docker image's) has it off, and a query that walks on
# past what its filter refuses asks for it itself (db_pool, search,
# album_similarity, the discovery routes). hnsw.ef_search (40),
# max_scan_tuples (20 000) and
# scan_mem_multiplier (1) are the same in both; IVFFlat (1.0's probes =
# sqrt(lists)) serves no index of the node's. Mirrors docker-compose*.yml.
_PGVECTOR_SETTINGS = """# pgvector: the same search under 0.8 and 1.0 (db_init._PGVECTOR_SETTINGS)
hnsw.iterative_scan = off
"""


# The connections PostgreSQL takes at once, on every runtime: the compose files
# state the same number. A node's pools at their ceilings, its listeners and
# its programs come to under it — tests/test_db_connections.py is where they
# are added up, over the code, for a Docker node and for a launcher's, whose
# sum passed PostgreSQL's own 100 (B-606 a). The slots above that take 12 MB
# of shared memory at most (measured 2026-12-24); the server takes the number
# at its start.
MAX_CONNECTIONS = 250


def _connection_settings(conf: str) -> str:
    """What postgresql.conf still needs to take MAX_CONNECTIONS: its last line
    counts, initdb's own 100 where nobody wrote one since. A number raised by
    hand stays."""
    said = re.findall(r"(?im)^\s*max_connections\s*=?\s*'?(\d+)", conf)
    if said and int(said[-1]) >= MAX_CONNECTIONS:
        return ""
    return ("# Sautium: what its programs may open at once (db_init.MAX_CONNECTIONS)\n"
            f"max_connections = {MAX_CONNECTIONS}\n")


def _configure_postgresql_conf(data_dir: Path) -> None:
    """Configure postgresql.conf for local-only connections + tiered memory."""
    conf_path = data_dir / "postgresql.conf"

    # Read existing and append our settings
    existing = conf_path.read_text() if conf_path.exists() else ""
    if "\0" in existing:
        existing = ""           # a power cut's (_mend_conf): the server's own defaults stand for initdb's

    additions = f"""
# Sautium settings
listen_addresses = '127.0.0.1'
timezone = 'UTC'
shared_preload_libraries = ''
log_destination = 'stderr'
logging_collector = off
# Single-node appliance, no replication/PITR: minimal WAL lets the MB-dump
# loader's COPY into a table its own transaction made skip WAL; 4GB keeps an
# embeddings backfill from checkpointing every ~1GB written (mirrors
# docker-compose.yml).
wal_level = minimal
max_wal_senders = 0
max_wal_size = '4GB'
# Index probes and small reranks: JIT compiles longer than it saves
# (mirrors docker-compose.yml).
jit = off
{_connection_settings("")}{_PGVECTOR_SETTINGS}{_pg_memory_tier()}"""
    write_whole(conf_path, (existing + additions).encode("utf-8"))


def _mend_conf(data_dir: Path) -> None:
    """pg_hba.conf or postgresql.conf full of zeros, made again: until 2026-12-29
    a new cluster was renamed into place before the two were on the disk, a
    power cut just then left them so, and the server starts on neither."""
    for name, configure in (("pg_hba.conf", _configure_pg_hba), ("postgresql.conf", _configure_postgresql_conf)):
        path = data_dir / name
        if path.exists() and b"\0" in path.read_bytes():
            logger.warning("%s holds zeros, as a power cut leaves a file: made again", path)
            configure(data_dir)


def _ensure_conf_settings(data_dir: Path) -> None:
    """Idempotently bring an EXISTING cluster up to the settings
    _configure_postgresql_conf writes for new ones — clusters created before
    a setting existed never re-run initdb, so without this only fresh
    installs would get the WAL-skipping dump-load path, the JIT-less
    planner, pgvector's settings and the connections."""
    conf_path = data_dir / "postgresql.conf"
    if not conf_path.exists():
        return
    existing = conf_path.read_text()
    additions = ""
    if "wal_level = minimal" not in existing:
        additions += """
# Sautium bulk-load settings (mirrors _configure_postgresql_conf for new clusters)
wal_level = minimal
max_wal_senders = 0
max_wal_size = '4GB'
"""
    if "jit = off" not in existing:
        additions += """
# Sautium: no JIT (mirrors _configure_postgresql_conf for new clusters)
jit = off
"""
    if "hnsw.iterative_scan" not in existing:
        additions += "\n" + _PGVECTOR_SETTINGS
    connections = _connection_settings(existing)
    if connections:
        additions += "\n" + connections
    if additions:
        write_whole(conf_path, (existing + additions).encode("utf-8"))
        logger.info("postgresql.conf: appended missing Sautium settings")


def _log_server_log_tail(data_dir: Path, lines: int = 15) -> None:
    """Surface why a start failed. The real cause (a port bind conflict, a bad
    config line) is written to server.log, not to the connection timeout —
    without this the launcher only ever says 'did not become ready', hiding
    e.g. 'could not bind ... Address already in use'."""
    try:
        content = (data_dir / "server.log").read_text(errors="replace").splitlines()
    except OSError:
        return
    tail = [ln for ln in content[-lines:] if ln.strip()]
    if tail:
        logger.error("PostgreSQL server.log (tail):\n%s", "\n".join(tail))


def running_port() -> Optional[int]:
    """The port the node's server listens on, by its own word (the fourth line
    of postmaster.pid, there from its first write), or None where none runs."""
    data_dir = get_pg_data_dir()
    if _running_postmaster(data_dir) is None:
        return None
    try:
        return int((data_dir / "postmaster.pid").read_text().split("\n")[3])
    except (FileNotFoundError, ValueError, IndexError):
        return None             # it ended since


def start_postgres(port: int = 5432) -> bool:
    """Whether a server runs on the node's data folder at `port`, started now
    unless one does. One that runs at another port is stopped and started
    again at this: a server takes its port at its start alone, and one left
    where it was made every start after the port's change in Settings & Tools
    wait at the new one for nobody (until 2026-12-25). Running is not yet
    taking connections (wait_until_accepting)."""
    data_dir = get_pg_data_dir()
    if _running_postmaster(data_dir) is not None:
        at = running_port()
        if at == port:
            logger.info("PostgreSQL is already running")
            return True
        logger.info("PostgreSQL runs at port %s, and is to run at %d: stopping it", at, port)
        if not stop_postgres():
            return False
    _mend_conf(data_dir)
    _ensure_conf_settings(data_dir)

    pid_file = data_dir / "postmaster.pid"
    if pid_file.exists():
        # PostgreSQL would refuse to start by a number that is somebody's
        logger.warning("Removing postmaster.pid: it names no server of this data folder")
        pid_file.unlink()

    logger.info(f"Starting PostgreSQL on port {port}...")
    # Its output is never captured: on Windows the server inherits the pipe,
    # and reading it would wait for the server's end
    kwargs = {"env": _get_pg_env(), "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    # Back as soon as the server takes connections or ends; one that recovers
    # for longer is waited for by wait_until_accepting
    named = for_postgres(data_dir)
    proc = subprocess.Popen([str(get_pg_bin_dir() / "pg_ctl"), "start", "-D", str(named),
                             "-l", str(named / "server.log"), "-o", f"-p {port}", "-w", "-t", "30"], **kwargs)
    try:
        proc.wait(timeout=45)
    except subprocess.TimeoutExpired:
        logger.warning("pg_ctl start did not end; looking for the server it started")
        proc.kill()
    if _running_postmaster(data_dir) is None:
        logger.error("PostgreSQL did not start")
        _log_server_log_tail(data_dir)
        return False
    return True


RECOVERING = "The database is recovering from a sudden stop. This can take several minutes…"
CLOSING = "Waiting for the database to finish closing…"


def await_closing(progress_cb: Optional[Callable] = None) -> None:
    """A server still on its way out — asked to stop by a launcher that is
    gone — waited for to its end: no other can start beside it, and it takes
    no connection. The state is the server's own word in postmaster.pid."""
    data_dir = get_pg_data_dir()
    server = _running_postmaster(data_dir)
    if server is None:
        return
    try:
        if "stopping" not in (data_dir / "postmaster.pid").read_text():
            return
    except FileNotFoundError:           # its last act: the process ends next
        pass
    logger.info("PostgreSQL (PID %d) is still stopping: waiting for its end", server.pid)
    if progress_cb:
        progress_cb(CLOSING)
    server.wait()


def wait_until_accepting(port: int, progress_cb: Optional[Callable] = None) -> bool:
    """Whether our server, listening on `port`, takes connections. A login it
    refuses is a server that is up. One that says "not yet" (57P03: starting
    up, recovering after a crash) is waited for as long as it lives: a
    recovery reads back up to max_wal_size, minutes on a slow disk, and one
    given up on begins again from its start (until 2026-12-23 it was given
    30 tries). One that gives no answer has 30 s. Asked once a second: a
    server that admits nobody has no event to give, but its end is one."""
    import psutil
    silent, told = 0, False
    while silent < 30:
        try:
            psycopg2.connect(host=LOOPBACK, port=port, user="postgres", password="dummy", dbname="postgres",
                             connect_timeout=1).close()
            return True
        except psycopg2.OperationalError as e:
            if login_refused(e):
                return True
            # The cluster speaks English (initdb --locale=C)
            not_yet = "the database system is" in str(e)
        silent = 0 if not_yet else silent + 1
        if not_yet and not told:
            told = True
            logger.info("PostgreSQL is not ready yet: it is recovering, and is waited for")
            if progress_cb:
                progress_cb(RECOVERING)
        server = _running_postmaster(get_pg_data_dir())
        if server is None:
            break
        try:
            server.wait(timeout=1)
        except psutil.TimeoutExpired:
            continue
        break
    logger.error("PostgreSQL does not take connections")
    _log_server_log_tail(get_pg_data_dir())
    return False


def login_refused(e: psycopg2.OperationalError) -> bool:
    """The server is up and refuses the login. A failed connection carries no
    SQLSTATE; the cluster's messages are English (initdb --locale=C)."""
    return "authentication failed" in str(e)


def _takes_password(password: str, port: int) -> bool:
    try:
        psycopg2.connect(host=LOOPBACK, port=port, user="postgres", password=password,
                         dbname="postgres").close()
    except psycopg2.OperationalError as e:
        if not login_refused(e):
            raise
        return False
    return True


def settle_password(config: dict, port: int) -> Optional[str]:
    """`config`'s password held against the server on `port`, which accepts
    connections (wait_until_accepting): None once the cluster takes it,
    otherwise why the start stops. One it refuses gives way to the last
    start's (config_manager.last_start_env) where the cluster takes that:
    until 0.3.20 a settings file that did not read was written over with a
    password of its own. A server that went meanwhile is said as the wait
    before this says it, never in the driver's words."""
    try:
        return _settle_password(config, port)
    except psycopg2.OperationalError as e:
        logger.error(f"PostgreSQL went before it was asked for the password: {e}")
        return "PostgreSQL does not accept connections"


def _settle_password(config: dict, port: int) -> Optional[str]:
    if _takes_password(config["postgres_password"], port):
        return None
    if not is_postgres_running():
        return (f"Another PostgreSQL answers on port {port}, not Sautium's. Stop it, or change Sautium's "
                "database port, and start again.")
    try:
        last = last_start_env().get("POSTGRES_PASSWORD")
        if last and _takes_password(last, port):
            config["postgres_password"] = last
            config.setdefault(START_NOTES, []).append(
                "The database did not take the password in the settings file. The one from the last start "
                "fits and was put back.")
            save_config(config)
            logger.warning("PostgreSQL refused the settings' password and took the last start's: put back")
            return None
    except SettingsError as e:
        return str(e)
    return (f"PostgreSQL is running, but it refuses the password in {get_config_path()}. Your database is still "
            "there and nothing was changed. Put back an earlier copy of that file if you have one.")


def stop_postgres() -> bool:
    """Whether no server runs on the node's data folder any more."""
    data_dir = get_pg_data_dir()
    if _running_postmaster(data_dir) is None:
        return True
    said = _pg_ctl_stop(get_pg_bin_dir(), data_dir)
    if said is not None:
        logger.warning(f"pg_ctl stop: {said}")
        return False
    logger.info("PostgreSQL stopped")
    return True


def is_postgres_running() -> bool:
    return _running_postmaster(get_pg_data_dir()) is not None


# The launcher's cluster is made with --locale=C (initialize_cluster); its
# database is not: ICU's root order sorts text and folds case in every
# script. Which characters are letters pg_trgm asks the C library (LC_CTYPE),
# whatever the provider, and under C it sees none outside ASCII: a Cyrillic
# or Japanese name has no trigram. en_US.UTF-8 is the one spelling Windows'
# C runtime (since 1803), macOS and the Docker image all take — macOS refuses
# `en_US.utf8`, Windows `C.UTF-8` —, and a Windows locale that is not UTF-8
# cuts letters in half.
LETTERS = "en_US.UTF-8"
C_LETTERS = ("C", "POSIX")


def _takes_letters(cur) -> bool:
    """Whether this machine's C library has LETTERS — asked of CREATE DATABASE
    itself, which checks the locale before the name: the database this session
    is on exists, so nothing is ever made. It is asked before the locale is
    used, for a database given one the machine lacks takes no connection."""
    try:
        cur.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING UTF8 LOCALE_PROVIDER icu "
                            "ICU_LOCALE 'und' LC_COLLATE 'C' LC_CTYPE {}").format(
            sql.Identifier(cur.connection.info.dbname), sql.Literal(LETTERS)))
    except psycopg2.errors.DuplicateDatabase:
        return True
    except psycopg2.errors.WrongObjectType as e:
        logger.warning("This machine has no locale %s (%s): fuzzy matching sees no letter outside ASCII",
                       LETTERS, _pg_said(e))
    return False


def launcher_locale(cur) -> sql.Composable:
    """The locale of a database the launcher makes (`cur`: the cluster
    administrator's, autocommit), as CREATE DATABASE takes it."""
    return sql.SQL("LOCALE_PROVIDER icu ICU_LOCALE 'und' LC_COLLATE 'C' LC_CTYPE {}").format(
        sql.Literal(LETTERS if _takes_letters(cur) else "C"))


def node_locale(cur) -> sql.Composable:
    """The locale of a database made for this node, whichever runs it: the
    launcher's on its C cluster, else the cluster's own (Docker's image is
    en_US.utf8)."""
    cur.execute("SELECT datctype = ANY(%s) FROM pg_database WHERE datname = 'template0'", (list(C_LETTERS),))
    return launcher_locale(cur) if cur.fetchone()[0] else sql.SQL("")


def create_database(
    password: str,
    port: int = 5432,
    progress_cb: Optional[Callable] = None,
    notes: Optional[list] = None,
    restored: Callable[[], None] = lambda: None,
) -> None:
    """Create the sautium role, sautium database, and install pgvector. A
    database missing because a restore's swap was cut is put back, never made
    empty (node_backup.settle_swap: its words go to `notes`), and the copy a
    cut restore left beside one that stands goes. `restored` is
    called as soon as that finished the restore: no later start finds anything
    to finish, whatever stops this one."""
    from desktop import node_backup
    if progress_cb:
        progress_cb("Creating database and user...")

    # Connect as postgres superuser
    conn = psycopg2.connect(
        host=LOOPBACK,
        port=port,
        user="postgres",
        password=password,
        dbname="postgres",
    )
    conn.autocommit = True

    try:
        with conn.cursor() as cur:
            # Create role if not exists
            cur.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = 'sautium'"
            )
            if not cur.fetchone():
                cur.execute(
                    "CREATE ROLE sautium WITH LOGIN PASSWORD %s",
                    (password,),
                )
                logger.info("Created role 'sautium'")

            # Create database if not exists
            settled = node_backup.settle_swap(node_backup.PgTarget(
                host=LOOPBACK, port=port, dbname="sautium", user="sautium", password=password,
                admin_user="postgres", admin_password=password))
            if settled is not None:
                logger.warning(settled.words)
                if settled.finished:
                    restored()
                if notes is not None:
                    notes.append(settled.words)
            cur.execute("SELECT 1 FROM pg_database WHERE datname = 'sautium'")
            if not cur.fetchone():
                cur.execute(sql.SQL("CREATE DATABASE sautium OWNER sautium TEMPLATE template0 ENCODING UTF8 {}").format(
                    launcher_locale(cur)))
                logger.info("Created database 'sautium' (ICU collation)")

            # Grant privileges
            cur.execute("GRANT ALL PRIVILEGES ON DATABASE sautium TO sautium")

            # The assistant's login; run_migrations gives it its grants.
            ensure_assistant_role(cur, password)
            # The owner ends the assistant's sessions after a turn
            # (claude_code_runner.library_turn): PostgreSQL lets a role end
            # the sessions of roles it is a member of.
            cur.execute(sql.SQL("GRANT {} TO sautium WITH INHERIT TRUE, SET FALSE").format(
                sql.Identifier(ASSISTANT_ROLE)))
    finally:
        conn.close()

    # Connect to sautium as postgres to install extension and grant privileges
    conn = psycopg2.connect(
        host=LOOPBACK,
        port=port,
        user="postgres",
        password=password,
        dbname="sautium",
    )
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            # pgvector is not a trusted extension: only a superuser creates it,
            # and migration 001, run as sautium, needs it on every node.
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")

            revoke_large_object_creation(cur)

            # Grant schema privileges to sautium
            cur.execute("GRANT ALL ON SCHEMA public TO sautium")
            cur.execute(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                "GRANT ALL ON TABLES TO sautium"
            )
            cur.execute(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                "GRANT ALL ON SEQUENCES TO sautium"
            )
    finally:
        conn.close()



# What the database was made under against what runs it. PostgreSQL records
# per database the version of the C library (or ICU) whose order its text
# indexes were built in; read under another they can miss or misorder rows
# (`pgvector/pgvector:pg18` moved from bookworm's glibc 2.36 to trixie's 2.41
# on 2026-12-08; Homebrew's postgresql@18 links ICU 78 or 79, EDB's macOS
# build 77). A `vector` catalog newer than the library running it names
# functions the library may not have; an older one is that library's update,
# which serves it. The Docker node says it at every start and never mends it
# (backend/db_migrate.say_database_drift: a named step with the owner's yes,
# docs/RELEASING.md § The database's image); the launcher, whose binaries it
# swaps itself, mends it before anything else connects (settle_engine).
DRIFT_SQL = """
    SELECT d.datcollversion, pg_database_collation_actual_version(d.oid),
           (SELECT extversion FROM pg_extension WHERE extname = 'vector'),
           (SELECT default_version FROM pg_available_extensions WHERE name = 'vector'),
           current_setting('server_version')
      FROM pg_database d
     WHERE d.datname = current_database()"""


def version_numbers(text: str) -> tuple:
    """A version's numbers in order: a packager's suffix (`0.9.0-dev`) is no
    number of it."""
    import re
    return tuple(int(number) for number in re.findall(r"\d+", text))


def database_drift(made, actual, catalog, library) -> dict:
    """What of the database runs on another library than the one it was made
    under: {} where nothing does."""
    drift = {}
    if made and actual and made != actual:
        drift["collation"] = {"made": made, "actual": actual}
    if catalog and (library is None or version_numbers(catalog) > version_numbers(library)):
        drift["vector"] = {"catalog": catalog, "library": library}
    return drift


def _drift(cur) -> dict:
    cur.execute(DRIFT_SQL)
    return database_drift(*cur.fetchone()[:4])


# The indexes in the order of the database's own collation: what a new
# collation library can leave misordered. The schema names no collation of
# its own, so these are all of them (MAC-PG-1 § 3.2: 134 in v0.3.14's), but
# for kinds it has none of — a btree on jsonb or on a composite, a predicate
# ordering text — which test_launcher_engine_db holds it to. Each is rebuilt
# as it is; HNSW's order is no collation's. Not another session's temporary
# index (no session may rebuild one), nor one a cut REINDEX CONCURRENTLY left
# invalid (a REINDEX would make it valid and keep it for good).
_COLLATION_INDEXES = """
    SELECT n.nspname, c.relname
      FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
       AND c.relpersistence <> 't'
       AND i.indisvalid AND i.indislive
       AND EXISTS (SELECT 1 FROM pg_collation pc
                    WHERE pc.oid = ANY (i.indcollation::oid[]) AND pc.collprovider = 'd')
     ORDER BY 1, 2"""


# What a trigram is made of moves with LC_CTYPE, and nothing else a node's
# index holds: lower(), f_unaccent and the regular expressions go by ICU and
# answer the same under either, for every code point.
_TRIGRAM_INDEXES = """
    SELECT n.nspname, c.relname
      FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relpersistence <> 't'
       AND i.indisvalid AND i.indislive
       AND EXISTS (SELECT 1 FROM pg_depend d
                     JOIN pg_extension e ON e.oid = d.refobjid
                    WHERE d.classid = 'pg_opclass'::regclass AND d.objid = ANY (i.indclass::oid[])
                      AND d.refclassid = 'pg_extension'::regclass AND e.extname = 'pg_trgm')
     ORDER BY 1, 2"""

# Appended to the recorded collation version by the one UPDATE that gives the
# database its letters, gone when the version is recorded again after the last
# rebuild. A start cut short between them leaves it, and the next finishes the
# rebuild; an earlier release reads it as another version and rebuilds every
# text index.
_LETTERS_PENDING = "+letters"

# A row of the migrations' table: what this database's canon decided, it
# decided seeing no letter outside ASCII. Left with the letters themselves, in
# one transaction, or by a restore of a backup of such a database
# (node_backup.fit_to_machine); what the backend has to decide again it reads
# off this alone (db_migrate, trigram_letters_v1). A database that always had
# letters — a new launcher's, a Docker node's — holds none.
LETTERS_GIVEN = "letters_given"


def _give_letters(cur) -> bool:
    """Give the cursor's database (autocommit, a superuser's), if a launcher
    made it under LC_CTYPE C, the LETTERS a new one is made with: whether it
    did. ALTER DATABASE has no option for it; the catalog's row is where a
    session reads it as it connects, and pg_upgrade writes it the same way.
    No row of the library changes; LETTERS_GIVEN is left in the same
    transaction. A database fit_database will stop at — its `vector` newer
    than the library — is left as it is."""
    cur.execute("""SELECT 1 FROM pg_database WHERE datname = current_database()
                      AND datlocprovider = 'i' AND datctype = ANY(%s)""", (list(C_LETTERS),))
    if cur.fetchone() is None or "vector" in _drift(cur) or not _takes_letters(cur):
        return False
    # A database the migrations have not made yet has decided nothing
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (MIGRATIONS_TABLE,))
    migrated = cur.fetchone()[0]
    cur.execute("BEGIN")
    # A version other than the server's already asks for every index
    cur.execute("""UPDATE pg_database SET datctype = %s,
                          datcollversion = CASE WHEN datcollversion <> pg_database_collation_actual_version(oid)
                                                THEN datcollversion
                                                ELSE pg_database_collation_actual_version(oid) || %s END
                    WHERE datname = current_database()""", (LETTERS, _LETTERS_PENDING))
    if migrated:
        cur.execute(f"INSERT INTO {MIGRATIONS_TABLE} (filename) VALUES (%s) ON CONFLICT DO NOTHING",
                    (LETTERS_GIVEN,))
    cur.execute("COMMIT")
    logger.info("The database was made under LC_CTYPE C: it reads letters by %s now", LETTERS)
    return True


def settle_engine(password: str, port: int = 5432, progress_cb: Optional[Callable] = None,
                  before_rebuild: Optional[Callable] = None) -> Optional[str]:
    """The node's database given its letters (_give_letters) and fitted to the
    PostgreSQL that runs it (fit_database), on the cluster administrator's
    connection, before the migrations and the backend: None once it fits,
    otherwise why the start stops."""
    def session():
        conn = psycopg2.connect(host=LOOPBACK, port=port, user="postgres", password=password,
                                dbname="sautium")
        conn.autocommit = True
        return conn

    conn = session()
    try:
        with conn.cursor() as cur:
            given = _give_letters(cur)
        if given:
            # A session reads LC_CTYPE once, as it connects
            conn.close()
            conn = session()
        with conn.cursor() as cur:
            return fit_database(cur, progress_cb, before_rebuild)
    finally:
        conn.close()


def _pg_said(e: psycopg2.Error) -> str:
    """A server error's words, its detail with them (the duplicated key)."""
    primary = e.diag.message_primary or str(e).strip()
    return f"{primary}: {e.diag.message_detail.rstrip('.')}" if e.diag.message_detail else primary


def fit_database(cur, progress_cb: Optional[Callable] = None,
                 before_rebuild: Optional[Callable] = None) -> Optional[str]:
    """Fit the cursor's database (autocommit, a superuser's) to the server:
    None once it fits, otherwise why the start stops. Asked at every start;
    when nothing has to change it costs one query.

    - A `vector` catalog newer than the library (a database a newer build
      made) stops the start before anything changes: the catalog can name C
      functions the library lacks.
    - A collation version other than the server's (another ICU: a Mac that
      ran Homebrew's PostgreSQL, a pinned build with a new ICU) rebuilds
      every index whose order it can change, one at a time and said, then
      records the server's version (REFRESH COLLATION VERSION). Until then
      PostgreSQL warns at every connection and a text index can misplace
      rows (seen on a test Mac: PROGRESS.md, Desktop packaging). A start cut
      short rebuilds them all again: the version moves only after the last.
      An index that cannot be rebuilt stops the start with its name and the
      server's words, the version unrecorded: a unique index holding a key
      twice, which the misordered index let in while the node ran under the
      other library, is the owner's to settle, never this step's. What
      could write while it runs goes first: `before_rebuild` (the launcher's
      sweep of a backend an earlier launcher left running), then every other
      session on the database.
    - A database just given its letters (_give_letters) goes the same way,
      its trigram indexes alone.
    - An older catalog is updated to the library (ALTER EXTENSION vector
      UPDATE: the catalog's functions, no rewrite)."""
    cur.execute(DRIFT_SQL)
    made, actual, catalog, library, _ = cur.fetchone()
    drift = database_drift(made, actual, catalog, library)
    if "vector" in drift:
        logger.error("The database's vector extension is %s, this PostgreSQL's library %s: "
                     "not started, nothing changed", catalog, library)
        return (f"The database didn't start: it was created with pgvector {catalog}, newer than "
                f"this release's {library}. Nothing was changed — update Sautium.")
    if "collation" in drift:
        if before_rebuild is not None:
            before_rebuild()
        failure = _rebuild_collation_indexes(cur, made, actual, progress_cb)
        if failure is not None:
            return failure
    # No catalog before the first migration creates the extension (a new node)
    if catalog and version_numbers(catalog) < version_numbers(library):
        try:
            cur.execute("ALTER EXTENSION vector UPDATE")
        except psycopg2.Error as e:
            logger.error("ALTER EXTENSION vector UPDATE from %s to %s: %s", catalog, library, e)
            return (f"The database didn't start: pgvector could not be updated from {catalog} to {library} "
                    f"({_pg_said(e)}). Nothing was deleted.")
        logger.info("pgvector's catalog updated from %s to %s", catalog, library)
    return None


def _rebuild_collation_indexes(cur, made: str, actual: str, progress_cb: Optional[Callable]) -> Optional[str]:
    letters = made == actual + _LETTERS_PENDING
    cur.execute(_TRIGRAM_INDEXES if letters else _COLLATION_INDEXES)
    indexes = cur.fetchall()
    if letters:
        logger.info("The database's trigram indexes were built under LC_CTYPE C: rebuilding %d of them",
                    len(indexes))
    else:
        logger.info("The database's text indexes were built in collation version %s and this PostgreSQL "
                    "sorts by %s: rebuilding %d of them", made, actual, len(indexes))
    # This step runs before the launcher's backend, and after the sweep of one
    # an earlier launcher left (before_rebuild): a session on the database now
    # is a process of that backend's the sweep did not reach, whose lock a
    # REINDEX would wait on
    cur.execute("""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                    WHERE datname = current_database() AND pid <> pg_backend_pid()
                      AND backend_type = 'client backend'""")
    ended = sum(1 for (done,) in cur.fetchall() if done)
    if ended:
        logger.warning("%d other session(s) on the database ended before its rebuild", ended)
    started = time.monotonic()
    engine = "" if letters else " for the new database engine"
    for n, (schema, index) in enumerate(indexes, 1):
        if progress_cb:
            progress_cb(f"Rebuilding text indexes{engine} — once ({n} of {len(indexes)})…")
        try:
            cur.execute(sql.SQL("REINDEX INDEX {}").format(sql.Identifier(schema, index)))
        except psycopg2.Error as e:
            logger.error("REINDEX %s.%s: %s; the collation version stays %s", schema, index, e, made)
            return (f"The database didn't start: an index could not be rebuilt{engine} "
                    f"({schema}.{index}: {_pg_said(e)}). Nothing was deleted.")
    cur.execute("SELECT current_database()")
    cur.execute(sql.SQL("ALTER DATABASE {} REFRESH COLLATION VERSION").format(
        sql.Identifier(cur.fetchone()[0])))
    logger.info("%d text indexes rebuilt in %.1f s; the database now records collation version %s",
                len(indexes), time.monotonic() - started, actual)
    return None


def ensure_migrations_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} (
                id SERIAL PRIMARY KEY,
                filename VARCHAR(255) NOT NULL UNIQUE,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    conn.commit()


def adopt_baseline(conn) -> bool:
    """A database that got its schema before this surface ran the runner
    (the Docker master applied 001_initial.sql by hand) has the tables but
    no tracking table: record 001 as applied so only the deltas run. Returns
    True if it adopted. A database with neither is a fresh install — 001
    runs like any other migration."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s), to_regclass('public.tracks')",
                    (f"public.{MIGRATIONS_TABLE}",))
        has_table, has_schema = cur.fetchone()
    if has_table or not has_schema:
        return False
    ensure_migrations_table(conn)
    with conn.cursor() as cur:
        cur.execute(f"INSERT INTO {MIGRATIONS_TABLE} (filename) VALUES ('001_initial.sql')")
    conn.commit()
    logger.info("Adopted existing schema as 001_initial.sql baseline")
    return True


def apply_migrations(conn, progress_cb: Optional[Callable] = None) -> int:
    """
    Apply pending SQL migrations from desktop/migrations/ on an open,
    non-autocommit connection.

    Migrations are numbered files: 001_initial.sql (the fresh-install
    baseline, kept current) and NNN_<change>.sql deltas for databases that
    already ran earlier files. A fresh install runs 001 and then every
    delta, so a delta must be idempotent — a no-op on the schema 001 just
    created. Applied files are tracked in _schema_migrations; the same
    runner serves the launcher (service start, post-update), the backend
    (backend/db_migrate.py at startup, Docker included) and a restore.
    Before the files it ends whatever session of the assistant's login is
    left in this database (end_assistant_sessions): a statement a stopped
    backend's turn left running would hold the locks a delta waits for. A
    backup under way holds them too — a launcher's own, a console's — and is
    waited for before the file, never inside it (node_backup.take_tables).
    After the files it states the assistant's grants (grant_assistant_reads):
    a new table gets its decision, a restored database its lost grants.

    Returns the number of migrations applied.
    """
    migrations_dir = Path(__file__).parent / "migrations"
    if not migrations_dir.exists():
        logger.warning(f"Migrations directory not found: {migrations_dir}")
        return 0

    # Find all migration files
    migration_files = sorted(migrations_dir.glob("*.sql"))
    if not migration_files:
        logger.info("No migration files found")
        return 0

    from desktop import node_backup

    @contextlib.contextmanager
    def waiting():
        logger.info(node_backup.BACKUP_WAIT)
        if progress_cb:
            progress_cb(node_backup.BACKUP_WAIT)
        yield

    ensure_migrations_table(conn)
    with conn.cursor() as cur:
        ended = end_assistant_sessions(cur)
        if ended:
            logger.warning(f"ended {ended} statement(s) of the assistant's login left running")
        # Get already applied migrations
        cur.execute(f"SELECT filename FROM {MIGRATIONS_TABLE}")
        applied = {row[0] for row in cur.fetchall()}
        conn.commit()

        applied_count = 0
        for migration_file in migration_files:
            filename = migration_file.name
            if filename in applied:
                continue

            logger.info(f"Applying migration: {filename}")
            if progress_cb:
                progress_cb(f"Running migration: {filename}")

            sql = migration_file.read_text(encoding="utf-8")

            try:
                node_backup.take_tables(cur, waiting)
                cur.execute(sql)
                cur.execute(
                    f"INSERT INTO {MIGRATIONS_TABLE} (filename, applied_at) VALUES (%s, clock_timestamp())",
                    (filename,),
                )
                conn.commit()
                applied_count += 1
                logger.info(f"Migration {filename} applied successfully")
            except Exception as e:
                conn.rollback()
                logger.error(f"Migration {filename} failed: {e}")
                raise

        if applied_count == 0:
            logger.info("All migrations are up to date")
        else:
            logger.info(f"Applied {applied_count} migration(s)")

        grant_assistant_reads(cur)
        conn.commit()
        return applied_count


# The dumps' tables and their indexes as 001 states them
_DUMP_TABLES = re.compile(r"^CREATE TABLE IF NOT EXISTS (?:mb|lb)_\w+ \(.*?^\);", re.M | re.S)
_DUMP_INDEXES = re.compile(r"^CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)\s+ON (?:mb|lb)_\w+.*?;", re.M | re.S)


def complete_dump_tables(conn) -> List[str]:
    """Build what a restored database's mb_* and lb_* tables lack of 001's
    keys and indexes, in the caller's transaction; returns their names.

    A dump's load puts a table filled without its indexes in the old one's
    place — without its keys too until 2026-12-25 — and builds them one by one
    (mb_dump_load.stream_load), so a backup made meanwhile carries a schema
    without them (B-619): no slice could land there (its ON CONFLICT names a
    key or a unique index), and the next load, which builds again what it
    finds, would leave them out for good. For a schema the migrations brought up to date, and for the
    dumps' tables as a restore leaves them, empty: no row is read.

    The keys are read off empty tables 001's own statements make in a schema
    that is rolled back."""
    baseline = (Path(__file__).parent / "migrations" / "001_initial.sql").read_text(encoding="utf-8")
    built = []
    with conn.cursor() as cur:
        cur.execute("SAVEPOINT baseline_keys")
        cur.execute("CREATE SCHEMA sautium_baseline")
        cur.execute("SET LOCAL search_path = sautium_baseline, public")
        cur.execute("\n".join(_DUMP_TABLES.findall(baseline)))
        cur.execute("""SELECT t.relname, k.conname, pg_get_constraintdef(k.oid)
                         FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid
                        WHERE t.relnamespace = 'sautium_baseline'::regnamespace AND k.contype IN ('p', 'u')
                          AND NOT EXISTS (
                              SELECT 1 FROM pg_constraint h JOIN pg_class own ON own.oid = h.conrelid
                               WHERE own.relnamespace = 'public'::regnamespace AND own.relname = t.relname
                                 AND h.contype = k.contype
                                 AND pg_get_constraintdef(h.oid) = pg_get_constraintdef(k.oid))
                        ORDER BY 1, 2""")
        keys = cur.fetchall()
        cur.execute("ROLLBACK TO SAVEPOINT baseline_keys")
        for table, name, definition in keys:
            cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} {}").format(
                sql.Identifier(table), sql.Identifier(name), sql.SQL(definition)))
            built.append(name)
        cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
        held = {row[0] for row in cur.fetchall()}
        for statement in _DUMP_INDEXES.finditer(baseline):
            if statement[1] not in held:
                cur.execute(statement[0])
                built.append(statement[1])
    if built:
        logger.info("a dump was loading as the backup was made: built what its tables lacked (%s)", ", ".join(built))
    return built


def run_migrations(
    password: str,
    port: int = 5432,
    progress_cb: Optional[Callable] = None,
) -> int:
    """Launcher entry point: apply pending migrations on the launcher's
    bundled PostgreSQL (see apply_migrations)."""
    conn = psycopg2.connect(
        host=LOOPBACK,
        port=port,
        user="sautium",
        password=password,
        dbname="sautium",
    )
    conn.autocommit = False
    try:
        return apply_migrations(conn, progress_cb)
    finally:
        conn.close()


def settle_ports(config: dict) -> None:
    """A new node's ports, each one its server can listen on at this machine:
    those of the settings where they are free, else the next that are, kept
    in the settings. A second account of a computer with a Sautium of its own
    runs beside the first, and is told of no port. For the set-up, and a start
    that makes the database a set-up cut short did not; on a node that stands
    a port is its owner's to change: its phones and its firewall know it."""
    from desktop.utils import free_port
    ports = config["ports"]
    before = dict(ports)
    for name, host in (("postgres", LOOPBACK), ("web", "0.0.0.0"), ("media", "0.0.0.0"), ("gena", "0.0.0.0")):
        ports[name] = free_port(ports[name], host, {p for other, p in ports.items() if other != name})
    if ports != before:
        logger.info("Ports taken on this machine: the new node's are %s, not %s", ports, before)
        save_config(config)


def full_init(
    config: dict,
    progress_cb: Optional[Callable] = None,
    notes: Optional[list] = None,
) -> None:
    """
    Full initialization sequence (the wizard's; the launcher's start is
    service_manager._start_postgres, the same steps):
    0. PostgreSQL's binaries from this release's pin (Windows, macOS)
    1. Initialize cluster (if needed)
    2. Start PostgreSQL, at a port that is free (settle_ports)
    3. Create database/role/pgvector (if needed), fit it to the engine
    4. Run migrations
    """
    password = config["postgres_password"]
    if IS_WINDOWS or IS_MACOS:
        failure = ensure_postgres(progress_cb)
        if failure is not None:
            raise RuntimeError(failure)
    if IS_WINDOWS:
        failure = ensure_pgvector_windows(progress_cb)
        if failure is not None:
            raise RuntimeError(failure)

    failure = initialize_cluster(password, progress_cb=progress_cb, notes=notes)
    if failure is not None:
        raise RuntimeError(failure)
    await_closing(progress_cb)
    if progress_cb:
        progress_cb("Starting PostgreSQL...")
    # One of a set-up cut short runs already, at the port that one took
    if not is_postgres_running():
        settle_ports(config)
    port = config["ports"]["postgres"]
    # A port taken since it was found free is found again at the next try
    if not start_postgres(port=port):
        raise RuntimeError("PostgreSQL did not start")
    if not wait_until_accepting(port, progress_cb):
        raise RuntimeError("PostgreSQL does not accept connections")
    failure = settle_password(config, port)
    if failure is not None:
        raise RuntimeError(failure)
    password = config["postgres_password"]

    create_database(password, port=port, progress_cb=progress_cb, notes=notes)
    failure = settle_engine(password, port=port, progress_cb=progress_cb)
    if failure is not None:
        raise RuntimeError(failure)
    run_migrations(password, port=port, progress_cb=progress_cb)

    if progress_cb:
        progress_cb("Database ready!")
