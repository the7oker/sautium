"""Claude Code on a node whose image does not carry it: a published image
(`SAUTIUM_CLAUDE_CODE=on-demand`, Dockerfile.mac's `CLAUDE_CODE=0`) carries
Codex and no Claude Code, whose terms do not let Sautium redistribute it. The
node fetches it from npm at the version this release's lockfile pins, the
first time the person picks it, into a folder of its own, and runs it only
after checking it against that lockfile (AGENT-PIN-1 § 5).

What is fetched: the platform package the lockfile names for this machine
(`@anthropic-ai/claude-code-linux-<arch>`, glibc — the image is Ubuntu), by
its `resolved` URL on npm's registry, its sha512 the lockfile's `integrity`;
from it the one member `package/claude`, the native binary. The main
package's `bin/claude.exe` is a placeholder its postinstall script replaces
with that binary; no script of the vendor's runs here.

Where: `~/.cache/sautium/claude-code/<version>-<arch>/` — `release/<the
tarball as fetched>` and `claude` — beside yt-dlp's builds, in the node's own
cache (a compose file's `./data/cache`), never `/app` or `/opt`. Two versions
are kept: the release's and the one before it, for the host agent's way back.

The check — the folder is the node's to write, so a node that was controlled
once could have changed the program there, and nothing written beside it
would prove otherwise: the kept tarball's sha512 against the lockfile in
`/app` (the signed tree's, which the node cannot write) and the binary equal,
byte for byte, to the tarball's member, the first time a process runs a
version; and before every run the binary's (device, inode, size, mtime,
ctime) against what that check saw. A write moves the ctime and a
replacement the inode, and nobody in the container can set a ctime, so any
difference is the full check again, and a failed one is no run, an error,
and the version fetched again. The kernel stamps a ctime from its coarse
clock (a tick of a few ms), so a write within the tick of the ctime a check
saw could leave it as it was: a check that sees a ctime the coarse clock has
not passed yet records nothing, and the next run checks in full again. What the check closes is persistence: a
process of the node's user at the instant between the check and the exec
could still win the race, and the same process can already read the agent's
own sign-in.

When: the person's pick or its Install, and each start of the backend while
Claude Code is the pick or a version of it is here (a release that moved the
pin) — events, never a timer. Offline, the install fails and is tried again
at the person's next action or the next start; a download that does not match
the lockfile is not fetched again on its own for a day.
"""

import base64
import functools
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

import httpx

from desktop import tls_trust

logger = logging.getLogger(__name__)

MEMBER = "package/claude"
REGISTRY = "https://registry.npmjs.org/"
KEEP = 2
_RETRY_REFUSED_S = 24 * 3600
_PROGRESS_STEP = 1 << 20
_VERSION_TIMEOUT_S = 30
# <linux/time.h>'s CLOCK_REALTIME_COARSE, the clock the kernel stamps a
# file's times from; Python names no constant for it
CLOCK_REALTIME_COARSE = 5


class Refused(Exception):
    """The download or the copy here is not the one the lockfile names."""


class Offline(Exception):
    """npm's registry did not answer."""


def mode() -> Optional[str]:
    """How the image carries Claude Code (`baked`, `on-demand`, `none`), as
    the image says; None outside an image that says (the launcher, an image
    built before AGENT-PIN-1, which baked it)."""
    return os.environ.get("SAUTIUM_CLAUDE_CODE")


def on_demand() -> bool:
    return mode() == "on-demand"


def lockfile() -> Path:
    from claude_code import AGENTS_DIR
    return AGENTS_DIR / "claude-code" / "package-lock.json"


def _arch() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}[machine]


@functools.lru_cache(maxsize=1)
def entry() -> dict:
    """The lockfile's record of this machine's platform package: name,
    version, url, integrity."""
    name = f"@anthropic-ai/claude-code-linux-{_arch()}"
    record = json.loads(lockfile().read_text(encoding="utf-8"))["packages"][f"node_modules/{name}"]
    url, integrity = record["resolved"], record["integrity"]
    if not url.startswith(REGISTRY) or not integrity.startswith("sha512-"):
        raise Refused(f"the lockfile's record of {name} is not a sha512 on npm's registry")
    return {"name": name, "version": record["version"], "url": url,
            "integrity": base64.b64decode(integrity[len("sha512-"):])}


def root() -> Path:
    """Beside yt-dlp's builds: a folder of the node's user."""
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "sautium" / "claude-code"


def _folder_name(version: str) -> str:
    return f"{version}-{_arch()}"


_FOLDER = re.compile(r"(\d+\.\d+\.\d+)-(x64|arm64)")


def _remove(path: Path) -> None:
    """A folder of the cache gone — a link in its place unlinked, never followed."""
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


# --- The check ---------------------------------------------------------------

def _open_folder(name: str) -> int:
    """The version's folder opened without following a link at any step
    under the cache (the cache itself is the node's mount)."""
    fd = os.open(root().parent.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in ("sautium", "claude-code", name):
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _signature(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _member(tar: tarfile.TarFile) -> tarfile.TarInfo:
    """The first `package/claude` of a streamed tarball, a regular file —
    the one member ever read; a tarball naming a path outside `package/`
    before it is not the vendor's."""
    for info in tar:
        name = info.name
        if name.startswith("/") or ".." in name.split("/") or not name.startswith("package/"):
            raise Refused(f"the tarball names {name!r}")
        if name == MEMBER:
            if not info.isreg():
                raise Refused(f"the tarball's {MEMBER} is not a regular file")
            return info
    raise Refused(f"the tarball holds no {MEMBER}")


def _full_check(version: str, want: bytes) -> tuple:
    """The kept tarball's sha512 is the lockfile's, and the binary is its
    member byte for byte: the binary's signature as this check opened it,
    and whether a later write would move it (the coarse clock past its
    ctime). The version's folder not there is FileNotFoundError; anything
    missing inside it, a copy that does not check."""
    dfd = _open_folder(_folder_name(version))
    tfd = None
    try:
        release = os.open("release", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
        try:
            (tgz,) = os.listdir(release)
            # O_NONBLOCK: a fifo in a file's place opens at once and is
            # refused as not regular, never waited on
            tfd = os.open(tgz, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=release)
        finally:
            os.close(release)
        bfd = os.open("claude", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except BaseException as e:
        if tfd is not None:
            os.close(tfd)
        if isinstance(e, FileNotFoundError):
            raise Refused(f"the copy is incomplete: {e.filename or e}") from e
        raise
    finally:
        os.close(dfd)
    with os.fdopen(tfd, "rb") as tf, os.fdopen(bfd, "rb") as bf:
        if not stat.S_ISREG(os.fstat(tf.fileno()).st_mode):
            raise Refused("the kept tarball is not a regular file")
        digest = hashlib.sha512()
        for chunk in iter(lambda: tf.read(1 << 20), b""):
            digest.update(chunk)
        if digest.digest() != want:
            raise Refused("the kept tarball is not the one the lockfile names")
        # A write in the coarse tick of `seen` keeps its ctime: the signature
        # stands for the bytes only where the clock had passed it already
        settled = time.clock_gettime_ns(CLOCK_REALTIME_COARSE)
        seen = os.fstat(bf.fileno())
        if not stat.S_ISREG(seen.st_mode):
            raise Refused("the binary is not a regular file")
        tf.seek(0)
        with tarfile.open(fileobj=tf, mode="r|gz") as tar:
            source = tar.extractfile(_member(tar))
            while True:
                a = source.read(1 << 20)
                b = bf.read(len(a) or 1)
                if a != b:
                    raise Refused("the binary is not the tarball's")
                if not a:
                    break
        if _signature(os.fstat(bf.fileno())) != _signature(seen):
            raise Refused("the binary changed while it was checked")
    return _signature(seen), settled > seen.st_ctime_ns


# --- The state the AI screen reads -----------------------------------------

_lock = threading.Lock()            # the state below and the checked signature
_check_lock = threading.Lock()      # one full check at a time
_listeners: List[Callable[[], None]] = []
_checked: Optional[tuple] = None    # (version, signature) this process checked
_phase = "idle"                     # idle | installing
_done = 0
_total: Optional[int] = None
_error: Optional[dict] = None       # the last install's: {"kind": offline|refused|other, "detail"}
_why: Optional[str] = None          # what started the install under way: changed (a copy
                                    # that no longer checked), else None


def on_change(listener: Callable[[], None]) -> None:
    """`listener()` runs on every change of the snapshot — a MB of the
    download among them — on the thread that made it."""
    _listeners.append(listener)


def _changed() -> None:
    for listener in list(_listeners):
        try:
            listener()
        except Exception:
            logger.exception("a Claude Code install listener failed")


def present() -> Optional[Path]:
    """The pinned version's binary when its folder is complete — not
    checked: what readers ask (is it here), never what a spawn runs."""
    path = root() / _folder_name(entry()["version"]) / "claude"
    return path if path.is_file() and not path.is_symlink() else None


def snapshot() -> dict:
    """What the AI screen shows: the version this release pins, whether it
    is here, an install under way (bytes of total, and `why` — `changed`
    where the copy here no longer checked) and the last install's failure."""
    with _lock:
        return _snapshot_locked()


def _snapshot_locked() -> dict:
    return {"version": entry()["version"], "present": present() is not None,
            "installing": _phase == "installing", "why": _why, "done": _done, "total": _total,
            "error": dict(_error) if _error else None}


def state() -> str:
    """`installing`, `install_failed` or `installable` — for get_state,
    while the pinned version is not here."""
    with _lock:
        if _phase == "installing":
            return "installing"
        return "install_failed" if _error else "installable"


def checked() -> Optional[Path]:
    """The binary a spawn may run, or None: the pinned version, its stat as
    this process's full check saw it, else checked again now. A copy that
    does not check is not run, and is fetched again."""
    global _checked
    pin = entry()
    path = root() / _folder_name(pin["version"]) / "claude"
    try:
        dfd = _open_folder(_folder_name(pin["version"]))
        try:
            now = _signature(os.stat("claude", dir_fd=dfd, follow_symlinks=False))
        finally:
            os.close(dfd)
    except FileNotFoundError:
        return None
    except OSError as e:
        return _distrust(pin["version"], f"its folder does not open as its own: {e}")
    with _lock:
        if _checked == (pin["version"], now):
            return path
    with _check_lock:
        with _lock:
            if _checked == (pin["version"], now):     # checked meanwhile, by the caller before
                return path
        try:
            seen, settled = _full_check(pin["version"], pin["integrity"])
        except FileNotFoundError:
            return None
        except (OSError, Refused, tarfile.TarError, ValueError) as e:
            return _distrust(pin["version"], str(e))
        if settled:
            with _lock:
                _checked = (pin["version"], seen)
    logger.info("Claude Code %s checked against the release's lockfile", pin["version"])
    return path


def _distrust(version: str, why: str) -> None:
    """The copy here does not check: never run, removed, fetched again."""
    global _checked
    logger.error("The copy of Claude Code %s on this machine does not check, so it will not run: %s",
                 version, why)
    for folder in (root().parent, root()):
        if folder.is_symlink():
            folder.unlink()     # its own folder again, made by the install
            break
    else:
        _remove(root() / _folder_name(version))
    with _lock:
        _checked = None
    install(asked=True, why="changed")
    return None


# --- The install --------------------------------------------------------------

def _failed_path() -> Path:
    return root() / "failed"


def _refused_lately(version: str) -> bool:
    """A download of this version that did not match the lockfile, less
    than a day ago."""
    # The node writes this folder: a fifo or a link in the record's place is
    # no record, never waited on or followed
    try:
        fd = os.open(_failed_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.error("Claude Code's failed-install record does not open as a file: %s", e)
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            logger.error("Claude Code's failed-install record is not a regular file")
            return False
        recorded, at, kind = os.read(fd, 256).decode("utf-8", "replace").split()[:3]
    except ValueError:
        return False
    finally:
        os.close(fd)
    return recorded == version and kind == "refused" and time.time() - float(at) < _RETRY_REFUSED_S


def install(asked: bool, why: Optional[str] = None) -> dict:
    """Fetch the pinned version unless it is here or being fetched: in the
    background, its progress and end said through `on_change`. `asked` — the
    person's pick or button, or a copy that no longer checks — overrides the
    day a refused download waits; a backend start does not."""
    global _phase, _done, _total, _error, _why
    pin = entry()
    refused = not asked and _refused_lately(pin["version"])
    with _lock:
        if _phase == "installing" or present() is not None:
            return _snapshot_locked()
        if refused:
            logger.info("Claude Code %s: its last download did not match the lockfile; "
                        "not fetched again on its own before a day has passed", pin["version"])
            return _snapshot_locked()
        _phase, _done, _total, _error, _why = "installing", 0, None, None, why
    threading.Thread(target=_run, args=(pin,), daemon=True, name="claude-code-install").start()
    _changed()
    return snapshot()


def _progress(done: int, total: Optional[int]) -> None:
    global _done, _total
    with _lock:
        _done, _total = done, total
    _changed()


def _run(pin: dict) -> None:
    global _phase, _error
    error = None
    try:
        _install(pin)
        logger.info("Claude Code %s installed from npm", pin["version"])
    except Offline as e:
        error = {"kind": "offline", "detail": str(e)}
    except Refused as e:
        error = {"kind": "refused", "detail": str(e)}
    except Exception as e:
        logger.exception("Claude Code %s was not installed", pin["version"])
        error = {"kind": "other", "detail": str(e)}
    if error is not None:
        logger.error("Claude Code %s was not installed (%s): %s", pin["version"], error["kind"], error["detail"])
        try:
            fd = os.open(_failed_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
                         0o644)
            try:
                os.write(fd, f"{pin['version']} {time.time():.0f} {error['kind']}\n".encode())
            finally:
                os.close(fd)
        except OSError as e:
            logger.error("Claude Code's failed install was not recorded: %s", e)
    with _lock:
        _phase, _error, _why = "idle", error, None
    _changed()


def _install(pin: dict) -> None:
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    final = base / _folder_name(pin["version"])
    part = base / f"{final.name}.part"
    _remove(part)
    (part / "release").mkdir(parents=True)
    try:
        tgz = part / "release" / pin["url"].rsplit("/", 1)[1]
        _download(pin, tgz)
        with open(tgz, "rb") as f, tarfile.open(fileobj=f, mode="r|gz") as tar:
            source = tar.extractfile(_member(tar))
            fd = os.open(part / "claude", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(source, out, 1 << 20)
        said = _version(part / "claude")
        if pin["version"] not in said:
            raise Refused(f"the binary says {said!r}, not {pin['version']}")
        _remove(final)
        os.replace(part, final)
    finally:
        _remove(part)
    _prune(pin["version"])


def _download(pin: dict, into: Path) -> None:
    digest = hashlib.sha512()
    done = 0
    try:
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=False,
                          headers={"User-Agent": "Sautium"}, verify=tls_trust.context()) as client, \
                client.stream("GET", pin["url"]) as response:
            response.raise_for_status()
            total = int(response.headers["content-length"]) if "content-length" in response.headers else None
            told = 0
            with open(into, "wb") as out:
                for chunk in response.iter_bytes(1 << 16):
                    digest.update(chunk)
                    out.write(chunk)
                    done += len(chunk)
                    if done - told >= _PROGRESS_STEP:
                        told = done
                        _progress(done, total)
    except httpx.TransportError as e:
        raise Offline(f"npm's registry did not answer: {e}") from e
    except httpx.HTTPStatusError as e:
        raise Offline(f"npm's registry answered {e.response.status_code}") from e
    _progress(done, done)
    if digest.digest() != pin["integrity"]:
        raise Refused(f"the download of {pin['name']} {pin['version']} is not the one the lockfile names")


def _version(binary: Path) -> str:
    from claude_code_runner import spawn_kwargs
    from desktop.agent_login import agent_env
    kwargs = spawn_kwargs(agent_env())
    kwargs.update(capture_output=True, text=True, encoding="utf-8", errors="replace",
                  timeout=_VERSION_TIMEOUT_S, stdin=subprocess.DEVNULL)
    return subprocess.run([str(binary), "--version"], **kwargs).stdout.strip()


def _prune(current: str) -> None:
    """Keep the release's version and the newest one before it."""
    def key(name: str) -> tuple:
        return tuple(int(p) for p in name.split("-")[0].split("."))
    arch = _arch()
    kept = sorted((p.name for p in root().iterdir()
                   if (m := _FOLDER.fullmatch(p.name)) and m.group(2) == arch and m.group(1) != current
                   and key(p.name) < key(current)), key=key)[-(KEEP - 1):]
    for p in root().iterdir():
        m = _FOLDER.fullmatch(p.name)
        if m and m.group(1) != current and p.name not in kept:
            logger.info("Claude Code %s removed: two versions are kept", p.name)
            _remove(p)


def installed_before() -> bool:
    """A version of Claude Code was installed here (this release's or
    another): a start then installs the pinned one."""
    try:
        return any(_FOLDER.fullmatch(p.name) for p in root().iterdir())
    except FileNotFoundError:
        return False


def prepare(provider: Optional[str]) -> None:
    """At the backend's start: where Claude Code is the pick or was
    installed before, the pinned version fetched if it is not here, else
    checked now (in the background) so the first turn does not wait."""
    if not on_demand() or (provider != "claude_code" and not installed_before()):
        return
    if present() is None:
        install(asked=False)
    else:
        threading.Thread(target=checked, daemon=True, name="claude-code-check").start()


def unavailable_answer() -> str:
    """The chat's answer for a turn Claude Code cannot take on such a node."""
    s = snapshot()
    if s["installing"]:
        mb = lambda n: f"{n / 1e6:.0f}"
        got = (f" ({mb(s['done'])} of {mb(s['total'])} MB)" if s["total"]
               else f" ({mb(s['done'])} MB so far)")
        return f"Claude Code is still being downloaded{got}. Send this again once it is in place."
    if s["error"] and s["error"]["kind"] == "offline":
        return ("Claude Code could not be downloaded: npm's registry (registry.npmjs.org) did not answer. "
                "Try again under More → AI assistant.")
    if s["error"]:
        return ("Claude Code is not on this machine: its download did not check against this release. "
                "More → AI assistant says more.")
    return "Claude Code is not on this machine yet — install it under More → AI assistant."
