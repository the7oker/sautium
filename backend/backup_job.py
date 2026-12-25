"""A backup made from the Web UI (PI-NODE-2B §4.2): the making only.

The file stays on the node — `data/backup`, its own bind — and leaves by a
disk the person plugs in or, later, a share; no route serves it. What runs is
the one implementation of "make a backup": `python -m backup create
--progress-json --cancel-on-stdin` (backend/backup.py), a child of this
process, as the launcher runs it (desktop/backup_task.py). Nothing is typed:
the file is keyed on the node's own seed (SEC-S5), so the route asks no
password and no step-up (§14 Q9) — the file stays on the node.

The child gets back what the lifespan dropped from this process's
environment (serving.hold_secrets) and a backup needs — the database's login,
and nothing else of config.SECRET_ENV; it drops it again and makes itself
undumpable as it starts (backup.main). The key it opens the identity folder's
node_ed25519.key for itself.

One job at a time. Its progress is process memory, said on the Library
stream; a cancel closes the child's stdin, which the child reads as the
parent's word (backup.watch_stdin_for_cancel): it ends its pg_dump and their
sessions in the database and removes its part file. The node's stop cancels
it so too, and waits for it (_end_with_the_node); a process that is killed
takes the pipe's other end along, which is the same word.
"""

import atexit
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from config import settings
from desktop import node_backup as nb

logger = logging.getLogger(__name__)

# How many of the newest backups "Keep the newest" leaves
KEEP_NEWEST = 3
# What a cancelled job gets to end in, at the node's stop
END_S = 10.0

_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None
_state: Dict[str, Any] = {"running": False, "phase": None, "bytes": None, "total": None,
                          "cancel_requested": False, "error": None, "done": None}


def _wake() -> None:
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()


def _child_env() -> Dict[str, str]:
    """This process's environment and what a backup needs of the credentials
    the lifespan dropped from it."""
    env = dict(os.environ)
    env["POSTGRES_USER"] = settings.postgres_user
    env["POSTGRES_PASSWORD"] = settings.postgres_password
    return env


def _command() -> list:
    # a person's "Back up now": made at once, beside the music (B-214)
    return [sys.executable, "-m", "backup", "create", "--now", "--progress-json", "--cancel-on-stdin"]


def start() -> bool:
    """Start the job; False when one is running. A node with no key yet is
    the job's own first refusal, said as its error."""
    global _proc
    with _lock:
        if _state["running"]:
            return False
        proc = subprocess.Popen(
            _command(), cwd=str(Path(__file__).resolve().parent), env=_child_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,      # stderr: the node's own log
            text=True, encoding="utf-8", errors="replace")
        _proc = proc
        _state.update(running=True, phase="starting", bytes=None, total=None,
                      cancel_requested=False, error=None, done=None)
    threading.Thread(target=_follow, args=(proc,), name="backup-job", daemon=True).start()
    logger.info("backup started from the Web UI")
    _wake()
    return True


def _follow(proc: subprocess.Popen) -> None:
    """The child's progress lines into the state, until it ends."""
    global _proc
    last: Dict[str, Any] = {}
    try:
        for line in proc.stdout:
            try:
                last = json.loads(line)
            except ValueError:
                continue
            if not isinstance(last, dict):
                continue
            phase = last.get("phase")
            if phase in ("done", "error", "cancelled"):
                continue                        # said once the process has ended, below
            with _lock:
                _state.update(phase=phase, bytes=last.get("bytes"), total=last.get("total"))
            _wake()
    finally:
        code = proc.wait()
        with _lock:
            _proc = None
            phase = last.get("phase") if isinstance(last, dict) else None
            if code == 0 and phase == "done":
                # took_place: it was made in the place of the weekly backup,
                # which waited for the music (B-244), and says so
                _state.update(done={"name": str(last.get("name", ""))[:200], "size": last.get("size"),
                                    "took_place": bool(last.get("took_place"))},
                              error=None)
                logger.info("backup written: %s", last.get("name"))
            elif phase == "cancelled" or _state["cancel_requested"]:
                _state.update(error=None)
                logger.info("backup cancelled")
            else:
                message = str(last.get("message") or "the backup did not finish")[:500] \
                    if phase == "error" else "the backup did not finish"
                _state.update(error=message)
                logger.warning("backup failed: %s", message)
            _state.update(running=False, phase=None, bytes=None, total=None)
        _wake()
        # A child killed before it said its end (backup.MAKING_CHANNEL) let
        # the making's lock go with its process: This machine reads again
        from routers.settings import _tell_library_streams
        _tell_library_streams("backup")


def _ask_to_end() -> Optional[subprocess.Popen]:
    """The running job, its stdin closed: the parent's word."""
    with _lock:
        if not _state["running"] or _proc is None:
            return None
        _state["cancel_requested"] = True
        try:
            _proc.stdin.close()
        except OSError:
            pass
        return _proc


def cancel() -> bool:
    """Ask the running job to stop."""
    if _ask_to_end() is None:
        return False
    _wake()
    return True


def _end_with_the_node() -> None:
    """At this process's end, which in a container is every child's, killed as
    it stands: a pg_dump that waits for a lock there would leave its session in
    the database, and the locks it has, for as long as the lock is held."""
    proc = _ask_to_end()
    if proc is not None:
        try:
            proc.wait(END_S)
        except subprocess.TimeoutExpired:
            logger.warning("the backup under way did not end in %.0f s; the node stops without it", END_S)


atexit.register(_end_with_the_node)


def _files() -> list:
    """The backups in the node's folder, newest last: real files of the
    backup's own suffix, never a link."""
    folder = Path(settings.backup_dir)
    found = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if entry.name.endswith(nb.FILE_SUFFIX) and entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    found.append((st.st_mtime, entry.name, st.st_size))
    except OSError:
        return []
    return sorted(found)


def identity_words() -> Optional[str]:
    """What the person hears beside a backup that is no way back by itself
    (console_command.way_back_words); None on a node with a password."""
    from desktop.console_command import identity_export, identity_folder, way_back_words
    from desktop.node_identity import way_back
    from routers.host import console_place
    if not settings.p2p_identity_dir:
        return None
    folder, place = settings.p2p_identity_dir, console_place()
    return way_back_words(way_back(Path(folder)), identity_export(place), identity_folder(place, folder))


def state() -> Dict[str, Any]:
    """What the Backup row and its sheet read: the job, and the folder's
    files — how many, how much, the newest."""
    files = _files()
    from datetime import datetime, timezone
    newest = files[-1] if files else None
    with _lock:
        job = dict(_state)
    return {
        "job": job,
        "count": len(files),
        "bytes": sum(size for _, _, size in files),
        "newest": ({"name": newest[1], "size": newest[2],
                    "at": datetime.fromtimestamp(newest[0], timezone.utc).isoformat()}
                   if newest else None),
        # Where the files are, as the node's own path: said to the person,
        # who copies them off the machine
        "folder": settings.backup_dir,
        "keep_newest": KEEP_NEWEST,
        "identity_words": identity_words(),
    }


def keep_newest() -> Dict[str, Any]:
    """The owner's "Keep the newest N": every older backup removed, by name
    within the folder alone. Refused while a job writes there."""
    with _lock:
        if _state["running"]:
            raise RuntimeError("a backup is running")
    folder = Path(settings.backup_dir)
    removed, freed = 0, 0
    for _, name, size in _files()[:-KEEP_NEWEST]:
        try:
            os.unlink(folder / name)
        except OSError as e:
            logger.warning("old backup %s not removed: %s", name, e)
            continue
        removed += 1
        freed += size
    logger.info("old backups removed: %d (%d bytes)", removed, freed)
    _wake()
    return {"removed": removed, "freed_bytes": freed}
