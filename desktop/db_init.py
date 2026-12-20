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
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Optional, Callable

import psycopg2
import psycopg2.extras
from psycopg2 import sql

from desktop.config_manager import LOOPBACK
from desktop.downloads import ARTIFACTS, MACOS_PG, Refused, fetch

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

# The PostgreSQL major the launcher runs: the archives pgsql/ is made from
# (pg_artifact — EDB's zip on Windows, Sautium's asset on macOS) and the
# Docker image's digest (docker-compose*.yml) all carry it; bump them
# together. A data folder is bound to its major: a server of another refuses
# it, and initialize_cluster says so and leaves it as it is.
EXPECTED_PG_MAJOR = 18

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"


def get_pg_bin_dir() -> Path:
    """The launcher's own pgsql/bin, else the PostgreSQL on PATH (a
    checkout run on Linux, where the machine provides PostgreSQL)."""
    from desktop.utils import get_project_root
    pg_dir = get_project_root() / "pgsql" / "bin"
    if pg_dir.exists():
        return pg_dir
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
# in it — the server's, and on Windows pgvector's (ensure_pgvector_windows).
# A tree without the line of this release's pin is made again.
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
    return dict(line.split(" ", 1) for line in lines if line)


def _write_tree_record(pgsql: Path, record: dict) -> None:
    (pgsql / TREE_RECORD).write_text(
        "".join(f"{name} {sha}\n" for name, sha in sorted(record.items())), encoding="utf-8")


def moving_from_homebrew() -> bool:
    """A Mac node that ran Homebrew's PostgreSQL until this release: a data
    folder and no pgsql/ of the launcher's own (ensure_postgres moves it)."""
    from desktop.utils import get_project_root
    return (IS_MACOS and not (get_project_root() / "pgsql").exists()
            and (get_pg_data_dir() / "PG_VERSION").exists())


def ensure_postgres(progress_cb: Optional[Callable] = None) -> Optional[str]:
    """PostgreSQL's binaries in <project root>/pgsql, made from the archive
    this release pins (pg_artifact): None once they are, otherwise the line
    that says why not.

    One path on both platforms, keyed by the pin (pgsql/ARTIFACT): a tree
    made from another — an earlier release's minor, a tree from before the
    record, none at all on a Mac that ran Homebrew's — is made again at this
    start (MAC-PG-1 D7). The archive is fetched and checked (downloads.fetch),
    unpacked beside the tree and swapped in whole, so a start never runs half
    of one. The server on the node's data folder runs from the binaries that
    go: one still running there (after a crash — stop_all stops it at quit;
    on a Mac moving, Homebrew's) is stopped first, by the old tree's pg_ctl
    or the new one's: any build of the major stops it. The data folder is
    never touched here (initialize_cluster's), nor Homebrew's packages: they
    may serve the person's own databases."""
    from desktop.utils import get_project_root
    root = get_project_root()
    pgsql, staging, retired = root / "pgsql", root / "pgsql.new", root / "pgsql.old"
    name = pg_artifact()
    artifact = ARTIFACTS[name]
    # What a start cut short left beside the tree
    for leftover in (staging, retired):
        if leftover.exists():
            shutil.rmtree(leftover)
    if _tree_record(pgsql).get(name) == artifact.sha256:
        return None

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
    logger.info("Installing PostgreSQL from %s (pgsql/ holds %s)", artifact.url,
                _tree_record(pgsql).get(name) or ("another build" if pgsql.exists() else "nothing"))
    try:
        fetch(name, archive, _progress)
        if progress_cb:
            progress_cb("Unpacking PostgreSQL…")
        staging.mkdir()
        if artifact.url.endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(staging, [m for m in zf.namelist() if m.startswith(PG_ZIP_PARTS)])
        else:
            with tarfile.open(archive, "r:xz") as tf:
                tf.extractall(staging, [m for m in tf.getmembers() if m.name.split("/")[0] == "pgsql"],
                              filter="data")
        _write_tree_record(staging / "pgsql", {name: artifact.sha256})
    except (OSError, zipfile.BadZipFile, tarfile.TarError, Refused) as e:
        # What was unpacked stays until the next start removes it
        logger.error("PostgreSQL was not installed: %s", e)
        return (f"PostgreSQL, the database, did not download ({e}). Sautium cannot start without it: "
                "check the internet connection, then start Sautium again.")
    finally:
        archive.unlink(missing_ok=True)

    failure = _stop_on_data_dir((pgsql if (pgsql / "bin").exists() else staging / "pgsql") / "bin")
    if failure is not None:
        return failure
    try:
        if pgsql.exists():
            os.replace(pgsql, retired)
        os.replace(staging / "pgsql", pgsql)
    except OSError as e:
        # A file of the old tree held open (Windows): the next start tries again
        logger.error("PostgreSQL's new binaries were not swapped in: %s", e)
        return f"PostgreSQL could not be updated: {e}. Close what uses it, then start Sautium again."
    staging.rmdir()
    if retired.exists():
        try:
            shutil.rmtree(retired)
        except OSError as e:
            logger.warning("The previous PostgreSQL stays in %s until the next start: %s", retired, e)
    logger.info("PostgreSQL installed from %s", name)
    return None


def _stop_on_data_dir(pg_bin: Path) -> Optional[str]:
    """Stop the server running on the node's data folder, with `pg_bin`'s
    pg_ctl: None once none runs there, else why it still does."""
    data_dir = get_pg_data_dir()
    pg_ctl = str(pg_bin / "pg_ctl")
    if _run_pg_cmd([pg_ctl, "status", "-D", str(data_dir)]).returncode != 0:
        return None
    logger.warning("A PostgreSQL server still runs on %s, from binaries about to be replaced: stopping it",
                   data_dir)
    result = _run_pg_cmd([pg_ctl, "stop", "-D", str(data_dir), "-m", "fast", "-w", "-t", "60"], timeout=90)
    if result.returncode != 0:
        said = (result.stderr or result.stdout).strip()
        logger.error("pg_ctl stop: %s", said)
        return f"PostgreSQL could not be updated: the database's server did not stop ({said[:200]})"
    return None


def ensure_pgvector_windows(progress_cb: Optional[Callable] = None) -> Optional[str]:
    """pgvector in Windows' portable PostgreSQL: None once it is there,
    otherwise the line that says why the node cannot start. Not optional:
    the schema (migration 001) creates the extension on every node. Asked at
    every start, so a download that failed once is tried again; installed
    again when the release pins another build, and into every new tree
    (ensure_postgres makes pgsql/ without it)."""
    from desktop.utils import get_project_root
    pgsql_dir = get_project_root() / "pgsql"
    ext_dir = pgsql_dir / "share" / "extension"
    record = _tree_record(pgsql_dir)
    if record.get("pgvector") == ARTIFACTS["pgvector"].sha256 and (ext_dir / "vector.control").exists():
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
        _write_tree_record(pgsql_dir, {**record, "pgvector": ARTIFACTS["pgvector"].sha256})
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

def _find_brew() -> Optional[str]:
    """Find the brew executable."""
    brew = shutil.which("brew")
    if brew:
        return brew
    for path in ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]:
        if os.path.isfile(path):
            return path
    return None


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
        # pgsql/bin and pgsql/lib first on PATH, where Windows looks for the
        # DLLs; the macOS build finds its dylibs by @rpath, beside itself
        env["PATH"] = f"{pg_bin}{sep}{pg_lib}{sep}{env.get('PATH', '')}"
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
    A datadir is bound to its major: a server of another refuses it."""
    pv = data_dir / "PG_VERSION"
    if not pv.exists():
        return None
    try:
        return int(pv.read_text().strip().split(".")[0])
    except ValueError:
        return None


def initialize_cluster(password: str, progress_cb: Optional[Callable] = None,
                       notes: Optional[list] = None) -> Optional[str]:
    """The node's data folder, a cluster of EXPECTED_PG_MAJOR: made when
    there is none, kept as it is when there is. None once it is ready,
    otherwise why the start stops.

    The folder is the node — its library, its listening, its friends — and
    is never deleted (B-513). A folder of another major is refused with its
    reason and left as it is: the move to another major is a step of its own
    (pg_upgrade with both majors' binaries, or a dump and a restore), with
    the owner's yes. A folder that is not empty and has no PG_VERSION, which
    no PostgreSQL opens (an initdb cut short), is moved aside under a dated
    name and said — in the log, on the way and in `notes`, the lines the
    launcher shows once the services are up — and a new cluster is made."""
    pg_bin = get_pg_bin_dir()
    data_dir = get_pg_data_dir()
    initdb = str(pg_bin / "initdb")

    existing_major = _datadir_pg_major(data_dir)
    if existing_major == EXPECTED_PG_MAJOR:
        logger.info(f"PostgreSQL cluster already exists at {data_dir}")
        return None
    if existing_major is not None:
        logger.error("The data folder %s is PostgreSQL %s's and this release runs %s: not started, "
                     "the folder left as it is", data_dir, existing_major, EXPECTED_PG_MAJOR)
        return (f"The database didn't start: its folder is from PostgreSQL {existing_major}, and this "
                f"Sautium runs PostgreSQL {EXPECTED_PG_MAJOR}. Nothing was changed: the folder "
                f"({data_dir}) is kept as it is.")
    if data_dir.exists() and any(data_dir.iterdir()):
        aside = data_dir.with_name(f"{data_dir.name}.incomplete-{time.strftime('%Y%m%d-%H%M%S')}")
        os.replace(data_dir, aside)
        line = (f"The database folder could not be opened (it has no PG_VERSION): it was moved aside "
                f"to {aside}, and a new database was made.")
        logger.warning(line)
        if progress_cb:
            progress_cb(line)
        if notes is not None:
            notes.append(line)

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
            return f"The database could not be created (initdb): {err_msg.strip()[:200]}"

        logger.info("PostgreSQL cluster initialized successfully")

        # Configure for local connections
        _configure_pg_hba(data_dir)
        _configure_postgresql_conf(data_dir)

        return None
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
{_PGVECTOR_SETTINGS}{_pg_memory_tier()}"""
    conf_path.write_text(existing + additions)


def _ensure_conf_settings(data_dir: Path) -> None:
    """Idempotently bring an EXISTING cluster up to the settings
    _configure_postgresql_conf writes for new ones — clusters created before
    a setting existed never re-run initdb, so without this only fresh
    installs would get the WAL-skipping dump-load path, the JIT-less
    planner and pgvector's settings."""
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


# The indexes in the order of the database's own collation: what a new
# collation library can leave misordered. The schema names no collation of
# its own, so these are all of them (MAC-PG-1 § 3.2: 134 in v0.3.14's).
# Each is rebuilt as it is; HNSW's order is no collation's.
_COLLATION_INDEXES = """
    SELECT n.nspname, c.relname
      FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
       AND EXISTS (SELECT 1 FROM pg_collation pc
                    WHERE pc.oid = ANY (i.indcollation::oid[]) AND pc.collprovider = 'd')
     ORDER BY 1, 2"""


def settle_engine(password: str, port: int = 5432,
                  progress_cb: Optional[Callable] = None) -> Optional[str]:
    """The node's database fitted to the PostgreSQL that runs it (fit_database),
    on the cluster administrator's connection, before the migrations and the
    backend: None once it fits, otherwise why the start stops."""
    conn = psycopg2.connect(host=LOOPBACK, port=port, user="postgres", password=password,
                            dbname="sautium")
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            return fit_database(cur, progress_cb)
    finally:
        conn.close()


def fit_database(cur, progress_cb: Optional[Callable] = None) -> Optional[str]:
    """Fit the cursor's database (autocommit, a superuser's) to the server:
    None once it fits, otherwise why the start stops. Asked at every start;
    when nothing has to change it costs one query.

    - A `vector` catalog newer than the library (a database a newer build
      made) stops the start before anything changes: the catalog can name C
      functions the library lacks.
    - A collation version other than the server's (another ICU: a Mac that
      ran Homebrew's PostgreSQL, a pinned build with a new ICU) rebuilds
      every index in the database's order, one at a time and said, then
      records the server's version (REFRESH COLLATION VERSION). Until then
      PostgreSQL warns at every connection and a text index can misplace
      rows (seen on a test Mac: PROGRESS.md, Desktop packaging). Deterministic
      collations break ties by bytes, so a rebuilt unique index cannot
      newly refuse a row; a start cut short rebuilds them all again, since
      the version moves only after the last.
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
        _rebuild_collation_indexes(cur, made, actual, progress_cb)
    if version_numbers(catalog) < version_numbers(library):
        cur.execute("ALTER EXTENSION vector UPDATE")
        logger.info("pgvector's catalog updated from %s to %s", catalog, library)
    return None


def _rebuild_collation_indexes(cur, made: str, actual: str, progress_cb: Optional[Callable]) -> None:
    cur.execute(_COLLATION_INDEXES)
    indexes = cur.fetchall()
    logger.info("The database's text indexes were built in collation version %s and this PostgreSQL "
                "sorts by %s: rebuilding %d of them", made, actual, len(indexes))
    started = time.monotonic()
    for n, (schema, index) in enumerate(indexes, 1):
        if progress_cb:
            progress_cb(f"Rebuilding text indexes for the new database engine — once ({n} of {len(indexes)})…")
        cur.execute(sql.SQL("REINDEX INDEX {}").format(sql.Identifier(schema, index)))
    cur.execute("SELECT current_database()")
    cur.execute(sql.SQL("ALTER DATABASE {} REFRESH COLLATION VERSION").format(
        sql.Identifier(cur.fetchone()[0])))
    logger.info("%d text indexes rebuilt in %.1f s; the database now records collation version %s",
                len(indexes), time.monotonic() - started, actual)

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
    Full initialization sequence (the wizard's; the launcher's start is
    service_manager._start_postgres, the same steps):
    0. PostgreSQL's binaries from this release's pin (Windows, macOS)
    1. Initialize cluster (if needed)
    2. Start PostgreSQL
    3. Create database/role/pgvector (if needed), fit it to the engine
    4. Run migrations
    """
    if IS_WINDOWS or IS_MACOS:
        failure = ensure_postgres(progress_cb)
        if failure is not None:
            raise RuntimeError(failure)
    if IS_WINDOWS:
        failure = ensure_pgvector_windows(progress_cb)
        if failure is not None:
            raise RuntimeError(failure)

    failure = initialize_cluster(password, progress_cb=progress_cb)
    if failure is not None:
        raise RuntimeError(failure)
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
    failure = settle_engine(password, port=port, progress_cb=progress_cb)
    if failure is not None:
        raise RuntimeError(failure)
    run_migrations(password, port=port, progress_cb=progress_cb)

    if progress_cb:
        progress_cb("Database ready!")
