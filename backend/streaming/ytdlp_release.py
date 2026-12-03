"""The yt-dlp this node runs: the latest release of yt-dlp's STABLE channel,
upstream's own self-contained build for this platform — its Python, its
dependencies and the yt-dlp-ejs challenge solver inside — checked before it
is unpacked, and run from the node's cache as the node's user. Nothing of it
enters the backend's own interpreter.

The check: the release's SHA2-256SUMS must carry a signature of yt-dlp's
release key, pinned here, and the archive the digest that file names. The
sums alone come from the same release as the archive; the signature is what
ties them to yt-dlp's release process. A release that fails either is never
unpacked, and the build in place stays.

How often: a pass at the backend's start, then once a day, and sooner when a
download fails the way an outdated build fails (service.ytdlp_refresh_loop).
A pass asks GitHub for the latest stable release and fetches it only when it
is not the one in place — a build is in place when it starts and names its
own release; a release older than a working build is refused (an older
release is validly signed too). A release whose install failed is not
fetched again for a day, unless a newer one is out.

Checked again before each process runs it: the cache is a folder the node
writes, so a node that was controlled once could have changed the program
there, and a mark of its own beside it would prove nothing. A build keeps
its release as fetched — the signed sums, their signature, the archive —
and a process runs it only from a folder it unpacked itself after checking
that release again against the pinned key (PI-NODE-2A).
"""

import base64
import hashlib
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Optional

import httpx

from desktop import tls_trust

logger = logging.getLogger(__name__)

_LATEST = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
_ASSET_URL = "https://github.com/yt-dlp/yt-dlp/releases/download/{tag}/{name}"
# A release tag is a date (2026.10.26, a hotfix 2026.10.26.1): it names a
# folder, so nothing else is taken.
_TAG = re.compile(r"\d{4}\.\d{2}\.\d{2}(?:\.\d+)?")

# yt-dlp's release key: its public-key packet alone (RFC 4880 §5.5.2 — v4,
# RSA 4096, made 2023-02-26), as published in yt-dlp's repository
# (public.key), and the fingerprint that packet must hash to.
SIGNER_FINGERPRINT = "AC0CBBE6848D6A873464AF4E57CF65933B5A7581"
SIGNER_PACKET = base64.b64decode(
    "BGP78C4BEAD0rF9zjGPAt0thlt5C1ebzccAVX7Nb1v+eqQjk+WEZdTETVCg3WAM5ngArlHdm/fZq"
    "zUgO+pAYrB60GKeg7ffUDf+S0XFKEZdeRLYeAaqqKhSibValDjvOBOztu3W607HLETQAqA7wTPuI"
    "t2WqmpL60NIcyr27LxqmgdN3mNvZ2iLO+bP0nKR/C+PgE9H4ytywDa12zMx6PmZCnVOOOu6XZEFm"
    "dUxxdQ9fFDqd9LcBKY2LDOcSYo1saY0YWiZWHtzVoZu1kOzjnS5Fjq/yBHJLImDH7pNxHm7s/Pna"
    "urpmQFtDFrukt+2lhDnpKUmGr/I/3IHqH/X+9nPoS4uiqQ5HpblB8BK+4WfpaiEg75LnvuOPfZIP"
    "KYyXa/0A7QojMwgOrD88ozT+VCkKkkJ+ijXZ7gHNjmcBaUdKK7fDIEOYI63Lyc6QWkGQTigFffSU"
    "XWHDCO9aXNhP3ejqFWgGMtCUsrbkcJkWuWY7q5ARy/05HbSM3K4DU9eqtnxmiV1WQ8nXuI9JgJQR"
    "vh5PTkny5LtxqzcmqvWO9TjHBbrs14BPEO9fcXxKL/CFBbzXDSvvAgArdqqlMoncQ/yicTlfL6qz"
    "J8EKFiqW14QMTdAn6SuuZTodXCTiInwoT7WjjuFPKKdvfH1GP4bnqdzTnzLxCSDIEtfyfPsIX+9G"
    "I7Jkk/zZjQARAQAB")

# What a yt-dlp child inherits: enough to find its JS runtime and ffmpeg, a
# proxy and its own caches, and what Windows needs to open a socket — none of
# the node's credentials.
_CHILD_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ",
              "TMPDIR", "TMP", "TEMP", "XDG_CACHE_HOME", "DENO_DIR",
              "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
              "SSL_CERT_FILE", "SSL_CERT_DIR",
              "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE",
              "APPDATA", "LOCALAPPDATA", "PROGRAMDATA")


# A release whose install failed — refused, or a build that would not start
# where this node keeps it (a noexec mount, application control) — waits this
# long before its next download
_RETRY_FAILED_S = 24 * 3600
# A build's folder: its release's tag and when it was unpacked. An install
# never takes the folder of the build in place, which stays until its
# replacement runs (`current` names the folder in place).
_BUILD_FOLDER = re.compile(r"(\d{4}\.\d{2}\.\d{2}(?:\.\d+)?)-\d+")


class Refused(Exception):
    """A release that is not what yt-dlp's release key and its sums say."""


def _tag_key(tag: str) -> tuple:
    return tuple(int(part) for part in tag.split("."))


def _is_64bit() -> bool:
    return sys.maxsize > 2 ** 32


def _musl() -> bool:
    try:
        return not os.confstr("CS_GNU_LIBC_VERSION")
    except (ValueError, OSError):
        return True


def _asset() -> tuple:
    """(the release's archive for this platform, the executable in it).
    Windows on ARM reports its own CPU to an emulated x64 Python too."""
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in ("amd64", "x86_64"):
        return "yt-dlp_win.zip", "yt-dlp.exe"
    if sys.platform == "win32" and machine == "arm64":
        return "yt-dlp_win_arm64.zip", "yt-dlp_arm64.exe"
    if sys.platform == "darwin":
        return "yt-dlp_macos.zip", "yt-dlp_macos"
    if sys.platform == "linux":
        libc = "musllinux" if _musl() else "linux"
        if machine == "x86_64":
            return f"yt-dlp_{libc}.zip", f"yt-dlp_{libc}"
        # The kernel names the CPU: a 32-bit userland on a 64-bit ARM kernel
        # says aarch64, and its programs are the 32-bit build's
        if machine in ("aarch64", "arm64", "armv8l", "armv7l"):
            if _is_64bit():
                return f"yt-dlp_{libc}_aarch64.zip", f"yt-dlp_{libc}_aarch64"
            if libc == "linux":
                return "yt-dlp_linux_armv7l.zip", "yt-dlp_linux_armv7l"
    raise Refused(f"yt-dlp publishes no build this node runs ({sys.platform} {machine})")


def supported() -> bool:
    try:
        _asset()
    except Refused:
        return False
    return True


def root() -> Path:
    """Beside the node's model caches: a folder of the node's user."""
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "sautium" / "yt-dlp"


def _build_folder() -> Optional[str]:
    try:
        name = (root() / "current").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    return name if _BUILD_FOLDER.fullmatch(name) else None


def installed_tag() -> Optional[str]:
    name = _build_folder()
    return _BUILD_FOLDER.fullmatch(name).group(1) if name else None


# The folder each build in place was unpacked into by THIS process, after
# its release was checked again: nothing an earlier process left is run.
# One check and unpack at a time: the resolve workers and the refresh pass
# ask together at a start.
_ready: dict = {}
_ready_lock = threading.Lock()
_RUN = re.compile(r"run-(\d+)-\d+(?:\.part)?")


def _gone(pid: int) -> bool:
    """Whether the process that unpacked a folder has ended. On Windows
    os.kill(pid, 0) would send that process a Ctrl+C: there no other
    process's folder is ever taken."""
    if pid == os.getpid() or sys.platform == "win32":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _checked_unpack(build: Path) -> Optional[Path]:
    """The build's release checked again — the sums' signature by the pinned
    key, the archive's digest by the sums — and unpacked into a folder of
    this process's own: the program in it, or None when the release does not
    check (the next pass installs one that does)."""
    name, exe = _asset()
    release = build / "release"
    try:
        sums = (release / "SHA2-256SUMS").read_bytes()
        verify_signature(sums, (release / "SHA2-256SUMS.sig").read_bytes())
        digest = hashlib.sha256()
        with open(release / name, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest() != _digest(sums, name):
            raise Refused(f"the archive kept in {build.name} is not the one its signed sums name")
        run = build / f"run-{os.getpid()}-{time.time_ns()}"
        part = build / f"{run.name}.part"
        try:
            _unpack(release / name, part)
            if not (part / exe).is_file():
                raise Refused(f"the archive kept in {build.name} holds no {exe}")
            os.replace(part, run)
        finally:
            shutil.rmtree(part, ignore_errors=True)
    except (OSError, Refused, zipfile.BadZipFile) as e:
        logger.error("the yt-dlp build %s does not check again: %s", build.name, e)
        return None
    for old in build.iterdir():
        owner = _RUN.fullmatch(old.name)
        if owner and old != run and (int(owner.group(1)) == os.getpid() or _gone(int(owner.group(1)))):
            # Another live process's folder stays: it may be running from it.
            # A program still running on Windows cannot go yet: a later pass takes it
            shutil.rmtree(old, ignore_errors=True)
    return run / exe


def executable() -> Optional[Path]:
    """The build in place, as this process unpacked and checked it; None
    before the first one lands, when it does not check, or on a platform
    yt-dlp publishes no build for."""
    name = _build_folder()
    if name is None:
        return None
    try:
        _asset()
    except Refused:
        return None
    with _ready_lock:
        if name not in _ready or not _ready[name].is_file():
            exe = _checked_unpack(root() / name)
            if exe is None:
                _ready.pop(name, None)
                return None
            _ready[name] = exe
        return _ready[name]


def child_env() -> dict:
    return {k: v for k, v in os.environ.items() if k in _CHILD_ENV}


def failed_tag() -> Optional[str]:
    """The release whose install failed within the last _RETRY_FAILED_S."""
    try:
        tag, at, _ = (root() / "failed").read_text(encoding="utf-8").split(" ", 2)
        stale = not 0 <= time.time() - float(at) < _RETRY_FAILED_S     # a clock set back too
    except (FileNotFoundError, ValueError):
        return None
    return None if stale or not _TAG.fullmatch(tag) else tag


def _record_failure(tag: str, reason: Exception) -> None:
    folder = root()
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / "failed.part"
    part.write_text(f"{tag} {int(time.time())} {reason}", encoding="utf-8")
    os.replace(part, folder / "failed")


# -- the signature (RFC 4880, as much of it as one v4 RSA signature needs) ----

def _packets(data: bytes):
    """(tag, body) of each OpenPGP packet in `data`."""

    def take(i: int, width: int) -> int:
        if i + width > len(data):
            raise Refused("a truncated packet header")
        return int.from_bytes(data[i:i + width], "big")

    i = 0
    while i < len(data):
        first = data[i]
        i += 1
        if not first & 0x80:
            raise Refused("not an OpenPGP packet")
        if first & 0x40:                            # new format
            tag, octet = first & 0x3F, take(i, 1)
            i += 1
            if octet < 192:
                length = octet
            elif octet < 224:
                length = ((octet - 192) << 8) + take(i, 1) + 192
                i += 1
            elif octet == 255:
                length = take(i, 4)
                i += 4
            else:
                raise Refused("a partial-length packet")
        else:                                       # old format
            tag, kind = (first >> 2) & 0x0F, first & 3
            if kind == 3:
                raise Refused("an indeterminate-length packet")
            width = (1, 2, 4)[kind]
            length = take(i, width)
            i += width
        if i + length > len(data):
            raise Refused("a truncated packet")
        yield tag, data[i:i + length]
        i += length


def _mpi(body: bytes, i: int) -> tuple:
    bits = int.from_bytes(body[i:i + 2], "big")
    end = i + 2 + (bits + 7) // 8
    if end > len(body):
        raise Refused("a truncated number")
    return int.from_bytes(body[i + 2:end], "big"), end


def _release_key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    body = SIGNER_PACKET
    fingerprint = hashlib.sha1(b"\x99" + len(body).to_bytes(2, "big") + body).hexdigest().upper()
    if fingerprint != SIGNER_FINGERPRINT or body[0] != 4 or body[5] not in (1, 2, 3):
        raise Refused("the pinned release key is not the key its fingerprint names")
    n, i = _mpi(body, 6)
    e, _ = _mpi(body, i)
    return rsa.RSAPublicNumbers(e, n).public_key()


def verify_signature(document: bytes, signature: bytes) -> None:
    """Raises Refused unless `signature` is a v4 signature of `document`, as
    a binary document, by yt-dlp's release key."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    packets = list(_packets(signature))
    if len(packets) != 1 or packets[0][0] != 2:
        raise Refused("not one signature packet")
    body = packets[0][1]
    digests = {8: hashes.SHA256, 10: hashes.SHA512}
    if len(body) < 6 or body[0] != 4 or body[1] != 0 or body[2] != 1 or body[3] not in digests:
        raise Refused("not a v4 RSA signature of a binary document")
    hashed = body[:6 + int.from_bytes(body[4:6], "big")]
    at = len(hashed)
    at += 2 + int.from_bytes(body[at:at + 2], "big") + 2      # unhashed subpackets, hash prefix
    value, _ = _mpi(body, at)
    key = _release_key()
    if not 0 < value < key.public_numbers().n:
        raise Refused("a signature number outside the release key's range")
    trailer = b"\x04\xff" + len(hashed).to_bytes(4, "big")
    try:
        key.verify(value.to_bytes((key.key_size + 7) // 8, "big"), document + hashed + trailer,
                   padding.PKCS1v15(), digests[body[3]]())
    except InvalidSignature:
        raise Refused("the sums carry no valid signature of yt-dlp's release key") from None


def _digest(sums: bytes, name: str) -> str:
    for line in sums.decode("ascii", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == name and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]
    raise Refused(f"the signed sums name no {name}")


# -- a pass ----------------------------------------------------------------------

def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=True,
                        headers={"User-Agent": "Sautium"}, verify=tls_trust.context())


def _unpack(archive: Path, into: Path) -> None:
    """Every member under `into`, with the mode the archive recorded."""
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            name = member.filename
            if name.startswith(("/", "\\")) or ":" in name or ".." in re.split(r"[/\\]", name):
                raise Refused(f"the archive names a path outside its folder: {name!r}")
            path = Path(zf.extract(member, into))
            mode = (member.external_attr >> 16) & 0o777
            if mode and not member.is_dir():
                os.chmod(path, mode)


def _install(client: httpx.Client, tag: str) -> None:
    name, exe = _asset()
    sums = client.get(_ASSET_URL.format(tag=tag, name="SHA2-256SUMS"))
    sums.raise_for_status()
    signature = client.get(_ASSET_URL.format(tag=tag, name="SHA2-256SUMS.sig"))
    signature.raise_for_status()
    verify_signature(sums.content, signature.content)
    expected = _digest(sums.content, name)

    folder = root()
    folder.mkdir(parents=True, exist_ok=True)
    build = folder / f"{tag}-{time.time_ns()}"
    staging = folder / f"{build.name}.part"
    release = staging / "release"
    run = f"run-{os.getpid()}-{time.time_ns()}"
    digest = hashlib.sha256()
    try:
        release.mkdir(parents=True)
        # The release kept as fetched: each later process checks it again
        # before it runs the program (_checked_unpack)
        (release / "SHA2-256SUMS").write_bytes(sums.content)
        (release / "SHA2-256SUMS.sig").write_bytes(signature.content)
        with client.stream("GET", _ASSET_URL.format(tag=tag, name=name)) as r:
            r.raise_for_status()
            with open(release / name, "wb") as out:
                for chunk in r.iter_bytes(1 << 20):
                    out.write(chunk)
                    digest.update(chunk)
        if digest.hexdigest() != expected:
            raise Refused(f"{name} of {tag} is not the archive its signed sums name")
        _unpack(release / name, staging / run)
        if not (staging / run / exe).is_file():
            raise Refused(f"{name} of {tag} holds no {exe}")
        # Named before it first runs: a folder whose program has just run may
        # stay locked on Windows a while (a scan on first run)
        os.replace(staging, build)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    program = build / run / exe
    said = _version(program)
    if said != tag:
        shutil.rmtree(build, ignore_errors=True)
        raise Refused(f"the build of {tag} says it is {said!r}")
    previous = _build_folder()
    current = folder / "current.part"
    current.write_text(build.name, encoding="ascii")
    os.replace(current, folder / "current")
    with _ready_lock:
        _ready[build.name] = program
    for old in folder.iterdir():
        if old.is_dir() and old.name not in (build.name, previous):
            # A build still running on Windows cannot go yet: the next pass takes it
            shutil.rmtree(old, ignore_errors=True)


def _version(exe: Path) -> Optional[str]:
    """What the build says it is; None when it does not start."""
    try:
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=120, env=child_env(),
                             check=True)
    except (OSError, subprocess.SubprocessError) as e:
        logger.error("the yt-dlp build at %s does not start: %s", exe, e)
        return None
    return out.stdout.strip()


def in_place() -> Optional[str]:
    """The tag of the build in place when it starts and names that tag."""
    tag, exe = installed_tag(), executable()
    return tag if exe is not None and _version(exe) == tag else None


def refresh() -> Optional[str]:
    """One pass: the latest stable release in place, fetched and checked when
    it is not there yet, or when the build there no longer starts. The tag in
    place after the pass, None when nothing works. A release refused, or a
    network that failed, leaves the build in place and says why in the log;
    a release refused, its build's start included, is recorded (failed_tag)."""
    good = in_place()
    try:
        with _client() as client:
            latest = client.get(_LATEST, headers={"Accept": "application/vnd.github+json"})
            latest.raise_for_status()
            body = latest.json()
            tag = body.get("tag_name") if isinstance(body, dict) else None
            if not isinstance(tag, str) or not _TAG.fullmatch(tag):
                raise Refused(f"the latest release is named {tag!r}")
            if good is not None and _tag_key(tag) < _tag_key(good):
                raise Refused(f"the latest release, {tag}, is older than {good} in place")
            if tag != good:
                if tag == failed_tag():
                    logger.warning("yt-dlp %s failed to install within the last day; "
                                   "it is fetched again once a day has passed", tag)
                else:
                    try:
                        _install(client, tag)
                    except (Refused, zipfile.BadZipFile) as e:
                        # The release's own outcome; an OSError here (a full
                        # disk, a folder held a moment) is the node's, and
                        # the next pass tries again
                        _record_failure(tag, e)
                        raise
                    (root() / "failed").unlink(missing_ok=True)
                    good = tag
    except Refused as e:
        logger.error("yt-dlp release refused, the build in place stays: %s", e)
    except (httpx.HTTPError, OSError, ValueError, zipfile.BadZipFile) as e:
        logger.warning("yt-dlp refresh skipped (%s); the build in place stays", e)
    if good is None:
        logger.warning("yt-dlp is not in place")
    else:
        logger.info("yt-dlp %s (stable, %s)", good, executable())
    return good
