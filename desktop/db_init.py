"""
Database initialization for desktop (standalone) mode.

Handles:
- PostgreSQL cluster initialization (initdb)
- Database and role creation
- pgvector extension
- Schema migrations (numbered SQL files)
"""

import hashlib
import hmac
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Optional, Callable

import psycopg2
import psycopg2.extras
from psycopg2 import sql

from desktop.config_manager import LOOPBACK
from desktop.downloads import Refused, fetch

logger = logging.getLogger(__name__)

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
    "lb_recording", "library_stats", "listening_history", "listening_sessions",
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
        "NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 32 PASSWORD %s").format(role),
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

# Portable PostgreSQL (Windows), Homebrew formula (macOS) and the Docker image
# tag (docker-compose*.yml) all track the SAME major — bump them together.
# A datadir is bound to its major: new binaries refuse a mismatched cluster.
EXPECTED_PG_MAJOR = 18

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"


def _binary_pg_major(pg_bin: Path) -> Optional[int]:
    """PG major of an installed binary set, via `pg_ctl --version`
    ('pg_ctl (PostgreSQL) 18.4' → 18). None if it can't be determined."""
    import re
    pg_ctl = pg_bin / ("pg_ctl.exe" if IS_WINDOWS else "pg_ctl")
    if not pg_ctl.exists():
        return None
    kwargs = {"capture_output": True, "text": True, "timeout": 10}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        out = subprocess.run([str(pg_ctl), "--version"], **kwargs).stdout or ""
    except Exception:
        return None
    m = re.search(r"\)\s+(\d+)", out)
    return int(m.group(1)) if m else None


def get_pg_bin_dir() -> Path:
    """Get the PostgreSQL bin directory (portable install or Homebrew)."""
    from desktop.utils import get_project_root
    project_root = get_project_root()
    pg_dir = project_root / "pgsql" / "bin"
    if pg_dir.exists():
        return pg_dir

    # macOS: check Homebrew paths
    if IS_MACOS:
        brew_pg = _get_homebrew_pg_bin()
        if brew_pg:
            return brew_pg

    # Fallback: check PATH
    pg_ctl = _which("pg_ctl")
    if pg_ctl:
        return Path(pg_ctl).parent

    raise FileNotFoundError(
        "PostgreSQL not found. Expected at pgsql/bin/ or in PATH."
    )


# What the node runs of EDB's zip: the server, its libraries and its share.
# pgAdmin 4 alone is 704 MB in 17.6 k files of the zip's 900 MB in 20.5 k
# (FIRST-RUN-1 § 1.1, measured on Windows with Defender scanning each file).
PG_ZIP_PARTS = ("pgsql/bin/", "pgsql/lib/", "pgsql/share/")


def download_portable_postgres(progress_cb: Optional[Callable] = None) -> bool:
    """Download/install PostgreSQL (Windows: portable zip, macOS: Homebrew)."""
    if IS_MACOS:
        return _install_postgres_macos(progress_cb)

    # Windows: download portable binaries
    from desktop.utils import get_project_root
    project_root = get_project_root()
    pg_bin = project_root / "pgsql" / "bin"

    if (pg_bin / "pg_ctl.exe").exists():
        major = _binary_pg_major(pg_bin)
        if major == EXPECTED_PG_MAJOR or major is None:
            logger.info("PostgreSQL already present (PG%s)", major)
            return True
        # Stale major from an earlier release — swap the binaries. The datadir is
        # wiped separately by initialize_cluster (embedded PG is disposable).
        logger.warning("Portable PostgreSQL is PG%s, need PG%s — replacing binaries",
                       major, EXPECTED_PG_MAJOR)
        if progress_cb:
            progress_cb(f"Upgrading PostgreSQL {major} → {EXPECTED_PG_MAJOR}...")
        try:
            stop_postgres()
        except Exception:
            pass
        shutil.rmtree(project_root / "pgsql", ignore_errors=True)

    zip_path = project_root / "_postgresql_download.zip"

    try:
        if progress_cb:
            progress_cb("Downloading PostgreSQL (~340 MB)...")

        def _progress(done, total):
            if total > 0 and progress_cb:
                pct = min(100, done * 100 // total)
                progress_cb(f"Downloading PostgreSQL... {done // (1024 * 1024)}/"
                            f"{total // (1024 * 1024)} MB ({pct}%)")

        fetch("postgresql", zip_path, _progress)

        if progress_cb:
            progress_cb("Extracting PostgreSQL...")

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(str(project_root), [m for m in zf.namelist() if m.startswith(PG_ZIP_PARTS)])

        logger.info(f"PostgreSQL extracted to {project_root / 'pgsql'}")

        if progress_cb:
            progress_cb("PostgreSQL installed!")

        return True

    except Exception as e:
        logger.error(f"Failed to download PostgreSQL: {e}")
        if progress_cb:
            progress_cb(f"PostgreSQL download failed: {e}")
        return False

    finally:
        zip_path.unlink(missing_ok=True)


def ensure_pgvector_windows(progress_cb: Optional[Callable] = None) -> Optional[str]:
    """pgvector in Windows' portable PostgreSQL: None once it is there,
    otherwise the line that says why the node cannot start. Not optional:
    the schema (migration 001) creates the extension on every node. Asked at
    every start, so a download that failed once is tried again."""
    from desktop.utils import get_project_root
    pgsql_dir = get_project_root() / "pgsql"
    ext_dir = pgsql_dir / "share" / "extension"
    if (ext_dir / "vector.control").exists():
        return None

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

            # Copy files to correct locations
            lib_dir = pgsql_dir / "lib"
            ext_dir.mkdir(parents=True, exist_ok=True)
            for f in tmp_path.rglob("*.dll"):
                shutil.copy2(f, lib_dir / f.name)
                logger.info(f"Installed {f.name} -> {lib_dir}")
            # The control file last: its presence is what says "installed"
            for f in tmp_path.rglob("*.sql"):
                shutil.copy2(f, ext_dir / f.name)
                logger.info(f"Installed {f.name} -> {ext_dir}")
            for f in tmp_path.rglob("*.control"):
                shutil.copy2(f, ext_dir / f.name)
                logger.info(f"Installed {f.name} -> {ext_dir}")
    except (OSError, zipfile.BadZipFile, Refused) as e:
        logger.error(f"pgvector was not installed: {e}")
        return (f"pgvector, the database's search extension, did not download ({e}). Sautium cannot "
                "start without it: check the internet connection, then start Sautium again.")
    finally:
        zip_path.unlink(missing_ok=True)
    logger.info("pgvector extension installed successfully")
    return None


# ================================================================
# macOS (Homebrew) support
# ================================================================

def _get_homebrew_prefix() -> Optional[str]:
    """Get Homebrew prefix path."""
    brew = shutil.which("brew")
    if not brew:
        # Check well-known locations
        for path in ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]:
            if os.path.isfile(path):
                brew = path
                break
    if not brew:
        return None
    try:
        result = subprocess.run(
            [brew, "--prefix"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return None


def _get_homebrew_pg_bin() -> Optional[Path]:
    """Find PostgreSQL installed via Homebrew."""
    brew = shutil.which("brew")
    if not brew:
        for path in ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]:
            if os.path.isfile(path):
                brew = path
                break
    if not brew:
        return None

    # Try versioned formulae first, then unversioned
    for formula in ["postgresql@18", "postgresql@17", "postgresql@16", "postgresql@15", "postgresql"]:
        try:
            result = subprocess.run(
                [brew, "--prefix", formula],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                bin_dir = Path(result.stdout.strip()) / "bin"
                if (bin_dir / "pg_ctl").exists():
                    logger.info(f"Found Homebrew PostgreSQL: {bin_dir}")
                    return bin_dir
        except Exception:
            continue
    return None


def _find_brew() -> Optional[str]:
    """Find the brew executable."""
    brew = shutil.which("brew")
    if brew:
        return brew
    for path in ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]:
        if os.path.isfile(path):
            return path
    return None


def _install_postgres_macos(progress_cb: Optional[Callable] = None) -> bool:
    """Install PostgreSQL + pgvector via Homebrew on macOS."""
    # Skip install only if the EXPECTED major is already present. An older major
    # left over (e.g. @17) must NOT short-circuit — otherwise the bump never
    # installs @18 and initialize_cluster's wipe would just recreate the old one.
    brew_pg = _get_homebrew_pg_bin()
    if brew_pg and _binary_pg_major(brew_pg) == EXPECTED_PG_MAJOR:
        logger.info("PostgreSQL %s already installed via Homebrew", EXPECTED_PG_MAJOR)
        return _ensure_pgvector_homebrew(progress_cb)

    brew = _find_brew()
    if not brew:
        logger.error(
            "Homebrew not found. Please install Homebrew first: "
            "https://brew.sh"
        )
        if progress_cb:
            progress_cb(
                "Homebrew not found! Install it from https://brew.sh "
                "then restart Sautium."
            )
        return False

    try:
        if progress_cb:
            progress_cb("Installing PostgreSQL via Homebrew (may take a few minutes)...")

        logger.info("Installing postgresql@18 via Homebrew...")
        result = subprocess.run(
            [brew, "install", "postgresql@18"],
            capture_output=True, text=True, timeout=600,
        )
        if result.returncode != 0:
            logger.error(f"brew install postgresql@18 failed: {result.stderr}")
            if progress_cb:
                progress_cb(f"PostgreSQL install failed: {result.stderr[:200]}")
            return False

        logger.info("PostgreSQL installed via Homebrew")

        if not _ensure_pgvector_homebrew(progress_cb):
            return False

        if progress_cb:
            progress_cb("PostgreSQL installed!")

        return True

    except Exception as e:
        logger.error(f"Failed to install PostgreSQL via Homebrew: {e}")
        if progress_cb:
            progress_cb(f"PostgreSQL install failed: {e}")
        return False


def _ensure_pgvector_homebrew(progress_cb: Optional[Callable] = None) -> bool:
    """Install pgvector via Homebrew if not already present, and see that our
    PostgreSQL reaches its build. False fails the install: migration 001
    creates the extension on every node."""
    brew = _find_brew()
    if not brew:
        return False

    def listed() -> bool:
        try:
            return subprocess.run(
                [brew, "list", "pgvector"],
                capture_output=True, text=True, timeout=30,
            ).returncode == 0
        except subprocess.TimeoutExpired:
            logger.warning("brew list pgvector timed out")
            return False

    if listed():
        logger.info("pgvector already installed via Homebrew")
    else:
        if progress_cb:
            progress_cb("Installing pgvector extension...")
        logger.info("Installing pgvector via Homebrew...")
        try:
            result = subprocess.run(
                [brew, "install", "pgvector"],
                capture_output=True, text=True, timeout=300,
            )
            failure = (f"exit {result.returncode}: {result.stderr.strip()[-500:]}"
                       if result.returncode != 0 else None)
        except subprocess.TimeoutExpired:
            failure = "timed out"
        if not failure:
            logger.info("pgvector installed via Homebrew")
        elif listed():
            # A conflict at its link step fails the install with the keg in
            # place; the check below links it.
            logger.warning("brew install pgvector failed (%s), its keg installed", failure)
        else:
            logger.error("brew install pgvector failed (%s)", failure)
            if progress_cb:
                progress_cb("pgvector could not be installed — run “brew install pgvector” "
                            "in Terminal, then reopen Sautium")
            return False

    return _pgvector_reaches_pg(brew, progress_cb)


# A file of pgvector's keg by the PostgreSQL major its build is for:
# share/postgresql@18/extension/…, lib/postgresql@18/vector.dylib.
_PGVECTOR_BUILD_RE = r"(?:share|lib)/postgresql@(\d+)/"


def _pgvector_reaches_pg(brew: str, progress_cb: Optional[Callable] = None) -> bool:
    """Whether Homebrew's PostgreSQL reaches pgvector's build for its major,
    relinking pgvector once when it does not.

    That PostgreSQL reads extensions from versioned folders under Homebrew's
    prefix, never from its keg: pg_config --sharedir is share/postgresql@18
    and --pkglibdir lib/postgresql@18, which its post-install fills with
    links to its keg's files. pgvector keeps one build per major it is built
    for (share/postgresql@NN and lib/postgresql@NN in its keg; 1.0.0 has 18
    and 19) and brew's link puts each where that major reads, in real
    folders whichever formula came first. So the build is taken by our
    major's name, never the newest, and brew's link is the only one. A link
    can still be missing or wrong: pgvector unlinked, its install's link step
    stopped by a conflict, the links an earlier launcher made in the keg put
    over pgvector's by `brew postinstall postgresql@18` (_remove_keg_links).
    A link in the way at one of the build's names goes, never a file, and
    brew links pgvector again (Homebrew's formulas and brew's Keg#link as
    read on 2026-12-19, B-509)."""
    major = EXPECTED_PG_MAJOR
    build = f"postgresql@{major}"

    def refuse(why: str, shown: str = f"pgvector could not be set up for PostgreSQL {major}") -> bool:
        logger.error("pgvector: %s", why)
        if progress_cb:
            progress_cb(shown)
        return False

    def run(*cmd: str) -> Optional[str]:
        """The command's output, or None once its failure is logged."""
        try:
            result = subprocess.run(list(cmd), capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            logger.error("pgvector: %s timed out", " ".join(cmd))
            return None
        if result.returncode != 0:
            logger.error("pgvector: %s failed (exit %d): %s", " ".join(cmd),
                         result.returncode, result.stderr.strip()[-500:])
            return None
        return result.stdout

    pg_bin = _get_homebrew_pg_bin()
    if pg_bin is None:
        return refuse(f"Homebrew's {build} is not found")
    pg_dirs = run(str(pg_bin / "pg_config"), "--sharedir", "--pkglibdir")
    pv_out = run(brew, "--prefix", "pgvector")
    if pg_dirs is None or pv_out is None:
        return refuse(f"{build}'s folders or pgvector's prefix are not known")
    sharedir, pkglibdir = (Path(line) for line in pg_dirs.splitlines())
    pv_prefix = Path(pv_out.strip())

    _remove_keg_links(pg_bin.parent, pv_prefix)

    pv_ext = pv_prefix / "share" / build / "extension"
    pv_lib = pv_prefix / "lib" / build / "vector.dylib"
    if not ((pv_ext / "vector.control").is_file() and pv_lib.is_file()):
        majors = sorted(int(p.parent.name.split("@")[1])
                        for p in pv_prefix.glob("lib/postgresql@*/vector.dylib"))
        has = ", ".join(map(str, majors)) or "none"
        shown = f"pgvector from Homebrew has no build for PostgreSQL {major} (it has {has})"
        if majors and majors[-1] < major:
            shown += " — run “brew upgrade pgvector” in Terminal, then reopen Sautium"
        return refuse(f"{pv_prefix} has no build for {build} (it has: {has})", shown)

    wanted = [(sharedir / "extension" / f.name, f) for f in sorted(pv_ext.iterdir())]
    wanted.append((pkglibdir / "vector.dylib", pv_lib))

    def astray() -> list[tuple[Path, Path]]:
        return [(at, want) for at, want in wanted if at.resolve() != want.resolve()]

    if not (wrong := astray()):
        return True
    logger.warning("pgvector: PostgreSQL %s does not reach pgvector's build for it (%s); "
                   "relinking pgvector", major, _said_astray(wrong, pv_prefix))
    if progress_cb:
        progress_cb(f"Linking pgvector for PostgreSQL {major}...")
    for at, _ in wrong:
        if at.is_symlink():
            at.unlink()
    if run(brew, "unlink", "pgvector") is None or run(brew, "link", "pgvector") is None:
        return refuse("brew could not relink pgvector")
    if wrong := astray():
        return refuse(f"PostgreSQL {major} still does not reach pgvector's build for it "
                      f"after relinking ({_said_astray(wrong, pv_prefix)})")
    logger.info("pgvector relinked: PostgreSQL %s reaches its build", major)
    return True


def _said_astray(astray: list[tuple[Path, Path]], pv_prefix: Path) -> str:
    """Says which of pgvector's files (the path PostgreSQL reads, the build's
    file) its PostgreSQL does not reach, and what it reaches instead."""
    import re
    keg = pv_prefix.resolve()
    missing, elsewhere = [], []
    for at, _ in astray:
        if not at.exists():
            missing.append(at.name)
            continue
        got = at.resolve()
        other = got.is_relative_to(keg) and re.match(_PGVECTOR_BUILD_RE,
                                                     got.relative_to(keg).as_posix())
        elsewhere.append(f"{at.name} is pgvector's build for PostgreSQL {other[1]}" if other
                         else f"{at.name} is {got}")
    if missing:
        names = ", ".join(missing[:3]) + (", …" if len(missing) > 3 else "")
        elsewhere.insert(0, f"{len(missing)} missing: {names}")
    return "; ".join(elsewhere)


def _remove_keg_links(pg_prefix: Path, pv_prefix: Path) -> None:
    """Remove the links an earlier launcher made in PostgreSQL's keg, to
    pgvector's newest build. PostgreSQL never reads those folders, but
    `brew postinstall` copies their entries over the folders it does read —
    with pgvector 1.0.0, its build for 19 (B-509) — where they stop brew's
    own link of pgvector. Only a link whose target lies under pgvector's
    prefix is one of them."""
    import re
    for folder in (pg_prefix / "share" / "postgresql" / "extension",
                   pg_prefix / "lib" / "postgresql"):
        if not folder.is_dir():
            continue
        majors = set()
        for entry in folder.iterdir():
            target = Path(os.readlink(entry)) if entry.is_symlink() else None
            if target is None or not target.is_relative_to(pv_prefix):
                continue
            entry.unlink()
            build = re.match(_PGVECTOR_BUILD_RE, target.relative_to(pv_prefix).as_posix())
            majors.add(build[1] if build else "?")
        if majors:
            logger.log(logging.INFO if majors == {str(EXPECTED_PG_MAJOR)} else logging.WARNING,
                       "pgvector: removed the links an earlier launcher made in %s, to "
                       "pgvector's build for PostgreSQL %s", folder, ", ".join(sorted(majors)))


# ================================================================
# Media CLI tools (audio decode / fingerprint / transcode)
# ================================================================
# The audio pipeline shells out to external binaries: ffmpeg (+ ffprobe) for
# the shared 48kHz decode path (embeddings + analysis), fpcalc (Chromaprint)
# for the content-address fingerprint, flac for stream->FLAC transcode, and
# deno, the sandboxed JavaScript runtime yt-dlp solves YouTube's player
# challenges in. A fresh node missing any fails those steps silently (ffmpeg:
# 0 embeddings; fpcalc: no fingerprint provenance; deno: yt-dlp limps along on
# a deprecated runtime-less path that breaks whenever YouTube moves). The
# launcher installs them all at first run so the app is self-contained.
#
# yt-dlp itself is NOT here: the backend installs yt-dlp's own stable build
# into the node's cache, checked against its release key, and keeps it
# current itself (streaming/ytdlp_release.py).

# (binary, macOS brew formula, macOS zip artifact, Windows zip artifact) — the
# artifacts by their name in desktop/downloads.ARTIFACTS, which pins each one's
# version and digest. A tool with a macOS zip comes from upstream's own build
# there: deno, because
# Homebrew carries Intel Macs at Tier 3 — no bottles — and deno's formula then
# demands a full Xcode to compile, so a fresh Intel install never got it and
# paid ~40 s for the attempt on every launch (2026-10-05). {arch} is the
# interpreter's, as the runtime under Rosetta is x86_64. The ffmpeg zip also
# carries ffprobe; the Windows extractor copies every .exe beside it.
_MEDIA_TOOLS = [
    ("ffmpeg", "ffmpeg", None, "ffmpeg"),
    ("fpcalc", "chromaprint", None, "fpcalc"),
    ("flac", "flac", None, "flac"),
    ("deno", None, "deno-macos-{arch}", "deno-windows"),
]

# brew installs into these on macOS; a GUI-launched .app has a minimal PATH
# omitting them, so the backend must add them explicitly (service_manager).
_MACOS_BREW_BIN_DIRS = ["/opt/homebrew/bin", "/usr/local/bin"]


def media_tool_dirs() -> list:
    """Dirs to prepend to a child-process PATH so the media binaries resolve,
    independent of how the launcher itself was started."""
    from desktop.utils import get_project_root
    root = get_project_root()
    downloaded = [str(root / b / "bin") for b, *_ in _MEDIA_TOOLS
                  if (root / b / "bin").exists()]
    if IS_MACOS:
        return downloaded + [d for d in _MACOS_BREW_BIN_DIRS if os.path.isdir(d)]
    if IS_WINDOWS:
        return downloaded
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


def ensure_media_tools(progress_cb: Optional[Callable] = None) -> dict:
    """Ensure every media CLI binary (ffmpeg, fpcalc, flac, deno) is present.
    Idempotent per tool. Non-fatal — a failure leaves that one step degraded,
    never blocks setup. Returns {binary: present?}."""
    result = {}
    for binary, formula, mac_zip, win_zip in _MEDIA_TOOLS:
        if _which_tool(binary):
            result[binary] = True
            continue
        if IS_MACOS and mac_zip:
            arch = "aarch64" if platform.machine() == "arm64" else "x86_64"
            result[binary] = _download_tool(binary, mac_zip.format(arch=arch), progress_cb)
        elif IS_MACOS:
            result[binary] = _brew_install(binary, formula, progress_cb)
        elif IS_WINDOWS:
            result[binary] = _download_tool(binary, win_zip, progress_cb)
        else:
            logger.warning("%s not found on PATH — install it via your package manager", binary)
            result[binary] = False
    return result


# Node for the AI agents — Claude Code and Codex both ship as npm packages.
# On Windows the official zip (desktop/downloads.ARTIFACTS["node"], the
# current LTS at the time of the bump), unpacked beside the other tools as
# <project_root>/node (utils.get_bundled_node_dir looks there first).
NODE_MIN_MAJOR = 18


def install_node(progress_cb: Optional[Callable] = None) -> bool:
    """Deliberately NOT in _MEDIA_TOOLS: Node is only needed when the user
    picks an agent, and a node install is a minute the rest of setup should
    not spend on everyone. Homebrew on macOS, the official zip on Windows."""
    from desktop.utils import detect_node_version
    version = detect_node_version()
    if version and version[0] >= NODE_MIN_MAJOR:
        return True
    if IS_MACOS:
        return _brew_install("node", "node", progress_cb)
    if IS_WINDOWS:
        return _download_win_node(progress_cb)
    return False


def _download_win_node(progress_cb: Optional[Callable] = None) -> bool:
    import tempfile
    from desktop.utils import get_project_root
    root = get_project_root()
    target = root / "node"
    zip_path = root / "_node_download.zip"
    try:
        if progress_cb:
            progress_cb("Downloading Node.js (~35 MB)...")
        fetch("node", zip_path)
        # Unpacked beside its destination so the final move is a rename.
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(tmp)
            unpacked = next(Path(tmp).glob("node-v*-win-x64"), None)
            if unpacked is None:
                raise RuntimeError("node-v*-win-x64 not found in the archive")
            shutil.rmtree(target, ignore_errors=True)
            shutil.move(str(unpacked), str(target))
        logger.info("Node.js installed to %s", target)
        return (target / "node.exe").exists()
    except Exception as e:
        logger.error("Failed to download Node.js: %s", e)
        if progress_cb:
            progress_cb(f"Node.js download failed: {e}")
        return False
    finally:
        zip_path.unlink(missing_ok=True)


def _brew_install(binary: str, formula: str, progress_cb: Optional[Callable] = None) -> bool:
    brew = _find_brew()
    if not brew:
        logger.error("Homebrew not found — cannot auto-install %s", formula)
        if progress_cb:
            progress_cb("Homebrew not found — install it from https://brew.sh, then reopen Sautium")
        return False
    if progress_cb:
        progress_cb(f"Installing {binary}...")
    logger.info("Installing %s via Homebrew...", formula)
    env = os.environ.copy()
    env["HOMEBREW_NO_AUTO_UPDATE"] = "1"

    def _run() -> Optional[subprocess.CompletedProcess]:
        try:
            return subprocess.run(
                [brew, "install", formula],
                capture_output=True, text=True, timeout=1800, env=env,
            )
        except subprocess.TimeoutExpired:
            logger.error("brew install %s timed out", formula)
            return None

    result = _run()
    # HOMEBREW_NO_AUTO_UPDATE keeps a routine launch fast, but it also means
    # a stale Homebrew never repairs itself: a vendored-ruby or formula-index
    # mismatch then fails every install with a Ruby `require` traceback that
    # says nothing about the formula. `brew update` is the repair, so spend it
    # once on failure rather than on every launch. (Observed 2026-08-02: the
    # media step failed for all three tools while the PostgreSQL step — which
    # does not suppress auto-update — succeeded minutes later on the same box.)
    if result is not None and result.returncode != 0:
        logger.warning(
            "brew install %s failed, retrying after `brew update`: %s",
            formula, result.stderr[-300:],
        )
        if progress_cb:
            progress_cb("Updating Homebrew...")
        try:
            subprocess.run([brew, "update"], capture_output=True, text=True,
                           timeout=900)
        except subprocess.TimeoutExpired:
            logger.error("brew update timed out")
        result = _run()

    if result is None:
        return False
    if result.returncode != 0:
        logger.error("brew install %s failed: %s", formula, result.stderr[-500:])
        return False
    logger.info("%s installed via Homebrew", formula)
    return True


def _download_tool(binary: str, artifact: str, progress_cb: Optional[Callable] = None) -> bool:
    """Upstream's zip — `artifact` in desktop/downloads.ARTIFACTS, checked
    before it is opened — unpacked into <project root>/<binary>/bin: beside
    the tree, gitignored, one of media_tool_dirs()."""
    import tempfile
    from desktop.utils import get_project_root
    bin_dir = get_project_root() / binary / "bin"
    exe = binary + ".exe" if IS_WINDOWS else binary
    if (bin_dir / exe).exists():
        return True
    zip_path = get_project_root() / f"_{binary}_download.zip"
    try:
        if progress_cb:
            progress_cb(f"Downloading {binary}...")
        # Every backend start runs this until the tool is there: a stalled
        # connection fails after a minute of silence (fetch's timeout)
        fetch(artifact, zip_path)
        bin_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(tmp)
            hits = list(Path(tmp).rglob(exe))
            if not hits:
                logger.error("%s not found in downloaded archive", exe)
                return False
            # ffmpeg's Windows zip ships ffprobe alongside.
            sources = list(hits[0].parent.glob("*.exe")) if IS_WINDOWS else hits[:1]
            # The tool itself last: the next start asks only whether IT
            # exists, so it must not be there before its siblings are.
            sources.sort(key=lambda src: src.name == exe)
            for src in sources:
                # Renamed into place: a binary that exists is a whole one, and
                # executable (zipfile drops the archive's mode bits).
                part = bin_dir / f"{src.name}.part"
                shutil.copy2(src, part)
                part.chmod(0o755)
                os.replace(part, bin_dir / src.name)
        logger.info("%s installed to %s", binary, bin_dir)
        return (bin_dir / exe).exists()
    except Exception as e:
        logger.error("Failed to download %s: %s", binary, e)
        if progress_cb:
            progress_cb(f"{binary} download failed: {e}")
        return False
    finally:
        zip_path.unlink(missing_ok=True)


def get_pg_data_dir() -> Path:
    """Get the PostgreSQL data directory."""
    from desktop.config_manager import get_data_dir
    return get_data_dir() / "pgdata"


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
        # Prepend pgsql/bin and pgsql/lib to PATH so DLLs/dylibs are found
        env["PATH"] = f"{pg_bin}{sep}{pg_lib}{sep}{env.get('PATH', '')}"
        if IS_MACOS:
            env["DYLD_LIBRARY_PATH"] = f"{pg_lib}{sep}{env.get('DYLD_LIBRARY_PATH', '')}"
    except FileNotFoundError:
        pass
    return env


def _run_pg_cmd(cmd: list, env: Optional[dict] = None, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a PostgreSQL command with CREATE_NO_WINDOW on Windows."""
    if env is None:
        env = _get_pg_env()
    kwargs = {
        "capture_output": True,
        "text": True,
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
    A datadir is bound to its major — the new binaries refuse to start on a
    mismatched one, so a version bump must wipe & reinit. Embedded PG holds no
    irreplaceable data (it re-derives from a fresh scan + P2P sync)."""
    pv = data_dir / "PG_VERSION"
    if not pv.exists():
        return None
    try:
        return int(pv.read_text().strip().split(".")[0])
    except ValueError:
        return None


def initialize_cluster(password: str, progress_cb: Optional[Callable] = None) -> bool:
    """
    Initialize a new PostgreSQL data cluster.

    Returns True if cluster was initialized, False if already exists.
    """
    pg_bin = get_pg_bin_dir()
    data_dir = get_pg_data_dir()
    initdb = str(pg_bin / "initdb")

    # A pgdata from an older PG major won't start on the new binaries. Embedded
    # PG is a disposable test/replica store, so wipe & reinit rather than a
    # dump/restore upgrade (which would need the old binaries shipped alongside).
    existing_major = _datadir_pg_major(data_dir)
    if existing_major is not None and existing_major != EXPECTED_PG_MAJOR:
        logger.warning(
            "pgdata is PG%s but binaries are PG%s — wiping & reinitializing",
            existing_major, EXPECTED_PG_MAJOR,
        )
        if progress_cb:
            progress_cb(f"Upgrading PostgreSQL {existing_major} → {EXPECTED_PG_MAJOR} (reinitializing)...")
        try:
            stop_postgres()
        except Exception:
            pass
        shutil.rmtree(data_dir)

    # Check if already initialized
    if data_dir.exists() and (data_dir / "PG_VERSION").exists():
        logger.info(f"PostgreSQL cluster already exists at {data_dir}")
        return False

    # Clean up partially initialized pgdata (e.g. from a previous failed attempt)
    if data_dir.exists() and any(data_dir.iterdir()):
        logger.warning(f"pgdata exists but not initialized, cleaning up: {data_dir}")
        shutil.rmtree(data_dir)

    # Create fresh pgdata directory
    data_dir.mkdir(parents=True, exist_ok=True)

    if progress_cb:
        progress_cb("Initializing PostgreSQL database cluster...")

    logger.info(f"Initializing PostgreSQL cluster at {data_dir}")

    # Write password to temp file OUTSIDE pgdata (initdb requires empty dir)
    pw_file = data_dir.parent / ".pwfile"
    pw_file.write_text(password, encoding="utf-8")

    try:
        logger.info(f"Running: {initdb} -D {data_dir}")
        result = _run_pg_cmd(
            [
                initdb,
                "-D", str(data_dir),
                "-U", "postgres",
                "-E", "UTF8",
                "--locale=C",
                f"--pwfile={pw_file}",
                "-A", "md5",
            ],
            timeout=120,
        )

        if result.returncode != 0:
            err_msg = result.stderr or result.stdout or "Unknown error"
            logger.error(f"initdb failed (rc={result.returncode}): {err_msg}")
            if progress_cb:
                progress_cb(f"initdb failed: {err_msg[:200]}")
            raise RuntimeError(f"initdb failed: {err_msg}")

        logger.info("PostgreSQL cluster initialized successfully")

        # Configure for local connections
        _configure_pg_hba(data_dir)
        _configure_postgresql_conf(data_dir)

        return True
    finally:
        pw_file.unlink(missing_ok=True)


def _configure_pg_hba(data_dir: Path) -> None:
    """Configure pg_hba.conf for localhost md5 auth."""
    hba_path = data_dir / "pg_hba.conf"
    hba_content = """# Sautium - PostgreSQL HBA Configuration
# TYPE  DATABASE  USER  ADDRESS  METHOD
local   all       all            md5
host    all       all   127.0.0.1/32  md5
host    all       all   ::1/128       md5
"""
    hba_path.write_text(hba_content)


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


def _configure_postgresql_conf(data_dir: Path) -> None:
    """Configure postgresql.conf for local-only connections + tiered memory."""
    conf_path = data_dir / "postgresql.conf"

    # Read existing and append our settings
    existing = conf_path.read_text() if conf_path.exists() else ""

    additions = f"""
# Sautium settings
listen_addresses = '127.0.0.1'
timezone = 'UTC'
shared_preload_libraries = ''
log_destination = 'stderr'
logging_collector = off
# Single-node appliance, no replication/PITR: minimal WAL lets the MB-dump
# loader's TRUNCATE+COPY-in-one-txn skip WAL; 4GB keeps a 21GB dump load from
# checkpointing every ~1GB written (mirrors docker-compose.yml).
wal_level = minimal
max_wal_senders = 0
max_wal_size = '4GB'
# Index probes and small reranks: JIT compiles longer than it saves
# (mirrors docker-compose.yml).
jit = off
{_pg_memory_tier()}"""
    conf_path.write_text(existing + additions)


def _ensure_conf_settings(data_dir: Path) -> None:
    """Idempotently bring an EXISTING cluster up to the settings
    _configure_postgresql_conf writes for new ones — clusters created before
    a setting existed never re-run initdb, so without this only fresh
    installs would get the WAL-skipping dump-load path and the JIT-less
    planner."""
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
    if additions:
        conf_path.write_text(existing + additions)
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


def start_postgres(port: int = 5432) -> bool:
    """Start PostgreSQL server using pg_ctl."""
    pg_bin = get_pg_bin_dir()
    data_dir = get_pg_data_dir()
    pg_ctl = str(pg_bin / "pg_ctl")
    _ensure_conf_settings(data_dir)

    # Check if already running
    result = _run_pg_cmd([pg_ctl, "status", "-D", str(data_dir)])
    if result.returncode == 0:
        logger.info("PostgreSQL is already running")
        return True

    logger.info(f"Starting PostgreSQL on port {port}...")

    # Remove stale postmaster.pid if PostgreSQL was killed ungracefully
    pid_file = data_dir / "postmaster.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().split("\n")[0].strip())
            import psutil
            if not psutil.pid_exists(pid):
                logger.warning(f"Removing stale postmaster.pid (PID {pid} not running)")
                pid_file.unlink()
        except Exception:
            pid_file.unlink(missing_ok=True)

    # On Windows, pg_ctl start -w hangs with captured output because
    # the child postgres process inherits pipe handles. Use Popen
    # without capturing output and poll for readiness instead.
    env = _get_pg_env()
    cmd = [
        pg_ctl, "start",
        "-D", str(data_dir),
        "-l", str(data_dir / "server.log"),
        "-o", f"-p {port}",
    ]
    kwargs = {"env": env, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    proc = subprocess.Popen(cmd, **kwargs)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        logger.warning("pg_ctl start timed out, checking if server started anyway...")
        proc.kill()

    if wait_until_accepting(port):
        logger.info("PostgreSQL started successfully")
        return True

    logger.error("PostgreSQL did not become ready in time")
    _log_server_log_tail(data_dir)
    return False


def wait_until_accepting(port: int) -> bool:
    """Whether the server on `port` takes connections within 30 tries, a
    second apart. A login it refuses is a server that is up; its "not yet"
    (57P03: starting up, in recovery after a crash) and no answer are waited
    out. `pg_ctl status` alone says running for a server still recovering."""
    for _ in range(30):
        try:
            conn = psycopg2.connect(
                host=LOOPBACK, port=port,
                user="postgres", password="dummy",
                dbname="postgres", connect_timeout=1,
            )
            conn.close()
            return True
        except psycopg2.OperationalError as e:
            err = str(e)
            # Auth failure means server is up (just wrong password)
            if "password authentication failed" in err or "authentication failed" in err:
                return True
            time.sleep(1)
    return False


def stop_postgres() -> bool:
    """Stop PostgreSQL server."""
    pg_bin = get_pg_bin_dir()
    data_dir = get_pg_data_dir()
    pg_ctl = str(pg_bin / "pg_ctl")

    result = _run_pg_cmd(
        [pg_ctl, "stop", "-D", str(data_dir), "-m", "fast", "-w"],
        timeout=30,
    )

    if result.returncode != 0:
        logger.warning(f"pg_ctl stop: {result.stderr}")
        return False

    logger.info("PostgreSQL stopped")
    return True


def is_postgres_running() -> bool:
    """Check if PostgreSQL is running."""
    try:
        pg_bin = get_pg_bin_dir()
    except FileNotFoundError:
        return False

    data_dir = get_pg_data_dir()
    pg_ctl = str(pg_bin / "pg_ctl")

    result = _run_pg_cmd([pg_ctl, "status", "-D", str(data_dir)])
    return result.returncode == 0


def create_database(
    password: str,
    port: int = 5432,
    progress_cb: Optional[Callable] = None,
) -> None:
    """Create the sautium role, sautium database, and install pgvector."""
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
            cur.execute(
                "SELECT 1 FROM pg_database WHERE datname = 'sautium'"
            )
            if not cur.fetchone():
                # ICU collation (not the cluster's C locale) so lower()/sort fold
                # Unicode. Under LC_CTYPE=C, lower() only touches ASCII — Cyrillic/
                # diacritic/CJK artist names then fail MB name-matching (search_artist
                # does `lower(name) = lower(query)`), so non-ASCII artists never
                # canonicalize. ICU is per-database, so the C cluster is left as-is.
                cur.execute(
                    "CREATE DATABASE sautium OWNER sautium "
                    "LOCALE_PROVIDER icu ICU_LOCALE 'und' LOCALE 'C' "
                    "TEMPLATE template0 ENCODING UTF8"
                )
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
    backend's turn left running would hold the locks a delta waits for.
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

    ensure_migrations_table(conn)
    with conn.cursor() as cur:
        ended = end_assistant_sessions(cur)
        if ended:
            logger.warning(f"ended {ended} statement(s) of the assistant's login left running")
        # Get already applied migrations
        cur.execute(f"SELECT filename FROM {MIGRATIONS_TABLE}")
        applied = {row[0] for row in cur.fetchall()}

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
                cur.execute(sql)
                cur.execute(
                    f"INSERT INTO {MIGRATIONS_TABLE} (filename) VALUES (%s)",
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


def full_init(
    password: str,
    port: int = 5432,
    progress_cb: Optional[Callable] = None,
) -> None:
    """
    Full initialization sequence:
    0. Download PostgreSQL if not present (Windows)
    1. Initialize cluster (if needed)
    2. Start PostgreSQL
    3. Create database/role/pgvector (if needed)
    4. Run migrations
    """
    # Ensure the correct PostgreSQL major is installed. Idempotent-fast when
    # already correct; upgrades a stale major in place (download_portable_postgres
    # version-gates the binaries, initialize_cluster the datadir).
    if IS_WINDOWS or IS_MACOS:
        if not download_portable_postgres(progress_cb):
            raise RuntimeError(
                "Failed to install PostgreSQL. "
                "Check your internet connection and try again."
            )
    if IS_WINDOWS:
        failure = ensure_pgvector_windows(progress_cb)
        if failure is not None:
            raise RuntimeError(failure)

    initialize_cluster(password, progress_cb=progress_cb)
    start_postgres(port=port)

    # Wait for PostgreSQL to be ready
    if progress_cb:
        progress_cb("Waiting for PostgreSQL to be ready...")

    for i in range(30):
        try:
            conn = psycopg2.connect(
                host=LOOPBACK,
                port=port,
                user="postgres",
                password=password,
                dbname="postgres",
            )
            conn.close()
            break
        except psycopg2.OperationalError:
            time.sleep(1)
    else:
        raise RuntimeError("PostgreSQL did not start within 30 seconds")

    create_database(password, port=port, progress_cb=progress_cb)
    run_migrations(password, port=port, progress_cb=progress_cb)

    if progress_cb:
        progress_cb("Database ready!")
