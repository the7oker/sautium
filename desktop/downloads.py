"""What a launcher's first run downloads, and the one way it downloads it:
each archive at a versioned URL, checked against the SHA-256 this release
pins before anything is extracted from it or run. A file that does not
match is deleted and the step fails; nothing in it is used.

A version moves with its digest, in one commit. Where the publisher prints
its own sums they were checked against it at the pin — python.org's MD5,
PyPI, nodejs.org's SHASUMS256 (its signature checked for the macOS
tarballs), GitHub's asset digests, gyan.dev's .sha256, deno's .sha256sum,
the SHA-256 in the path of Microsoft's own download address —
and the rest (EDB's PostgreSQL, fpcalc) were taken from the file as served
then: from that day on a changed file is refused. Sautium's own macOS tools
are pinned at the digest of the archive build.sh made (scripts/macos-tools).
The macOS PostgreSQL is Sautium's own asset, one per architecture, its pins
in macos_pg.json (scripts/macos-pg-publish.sh writes it, as the seed's
digest is written).
"""

import errno
import hashlib
import http.client
import json
import logging
import os
import ssl
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable, List, NamedTuple, Optional

from desktop import tls_trust
from desktop.config_manager import cut_tail, sync_file

logger = logging.getLogger(__name__)


class Artifact(NamedTuple):
    url: str
    sha256: str


_DENO = "https://github.com/denoland/deno/releases/download/v2.9.8/"
_NODE = "https://nodejs.org/dist/v22.23.2/"
_MACOS_TOOLS = "https://github.com/the7oker/sautium/releases/download/macos-tools-1/"

ARTIFACTS = {
    # The backend's interpreter on Windows (python_env), and the pip it installs into it
    "python": Artifact(
        "https://www.python.org/ftp/python/3.12.9/python-3.12.9-embed-amd64.zip",
        "615861fb801e8b04c847598db4e1e46e4b046295017caa37cb5486dde72b5865"),
    "pip": Artifact(
        "https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330"
        "e3e66b3a2e3c4cca579f/pip-26.2.2-py3-none-any.whl",
        "fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70"),
    # Windows' portable PostgreSQL and its pgvector (db_init)
    "postgresql": Artifact(
        "https://get.enterprisedb.com/postgresql/postgresql-18.7-1-windows-x64-binaries.zip",
        "ead0bbc27fb678fa24dcf86b738981323042abd073c744103bf7f3aed23f9a33"),
    "pgvector": Artifact(
        "https://github.com/andreiramani/pgvector_pgsql_windows/releases/download/0.8.3_18.4/"
        "vector.v0.8.3-pg18.zip",
        "861e2b4cfe2b041065c22047a875adcc1c9257f41b53bc84ce5f813a9154e6df"),
    # Microsoft's C++ runtime for PostgreSQL and the two interpreters on
    # Windows, unpacked, never run (vc_runtime): the v14 redistributable,
    # 14.52.37025.0, the file aka.ms/vc14/vc_redist.x64.exe named on
    # 2026-12-21; its address carries its SHA-256
    "vc-redist": Artifact(
        "https://download.visualstudio.microsoft.com/download/pr/c5d455ba-0384-409f-a5c4-c8faba4b0205/"
        "7ACA0477C32519E54D888102ECF02495C8C05F83D61858A73BF75958DDC29835/VC_redist.x64.exe",
        "7aca0477c32519e54d888102ecf02495c8c05f83d61858a73bf75958ddc29835"),
    # The media tools (db_init._MEDIA_TOOLS)
    "ffmpeg": Artifact(
        "https://github.com/GyanD/codexffmpeg/releases/download/9.0.2/"
        "ffmpeg-9.0.2-essentials_build.zip",
        "60f467265b1e312373dbcd92200c2618a74850f98d3d078e94296bb3fa2047ba"),
    # The content address: Chromaprint's own 1.5.1 builds, the release
    # image's version (MAC-TOOLS-1, on one Mac: x86_64 printed 338 files of
    # 338 as the amd64 image does, arm64 337 and the one mp3 as the arm64
    # packages print it)
    "fpcalc": Artifact(
        "https://github.com/acoustid/chromaprint/releases/download/v1.5.1/"
        "chromaprint-fpcalc-1.5.1-windows-x86_64.zip",
        "36b478e16aa69f757f376645db0d436073a42c0097b6bb2677109e7835b59bbc"),
    "fpcalc-macos": Artifact(
        "https://github.com/acoustid/chromaprint/releases/download/v1.5.1/"
        "chromaprint-fpcalc-1.5.1-macos-universal.tar.gz",
        "d4d8faff4b5f7c558d9be053da47804f9501eaa6c2f87906a9f040f38d61c860"),
    # Sautium's own ffmpeg, ffprobe and git for macOS (desktop/macos_tools)
    "macos-tools-arm64": Artifact(
        _MACOS_TOOLS + "sautium-macos-tools-1-arm64.tar.xz",
        "88c16f25a8464d4d0f1e11348a3832fadd6303a85cd7073e317f52e40b6c0cb5"),
    "macos-tools-x86_64": Artifact(
        _MACOS_TOOLS + "sautium-macos-tools-1-x86_64.tar.xz",
        "bec9a3827401bce895f8b9597aac0a251ab8e272b7ced7f7e71668b8d81998cd"),
    # Never fetched by a node: the upstream tarballs and the scripts the two
    # archives are built from (their licences' sources), pinned here so the
    # asset is checked against the signed tree like the archives
    # (scripts/macos-tools-publish.sh)
    "macos-tools-sources": Artifact(
        _MACOS_TOOLS + "sautium-macos-tools-1-sources.tar",
        "1eea45fb1dab3b57717c21b2634dfa4d8d7b4c984092f6a9c4ef22fb0696e865"),
    "deno-windows": Artifact(
        _DENO + "deno-x86_64-pc-windows-msvc.zip",
        "cba84b26e0df5ae7f74fc66b86a95b866872a86292ebd84fa1e959927edd93bf"),
    "deno-macos-aarch64": Artifact(
        _DENO + "deno-aarch64-apple-darwin.zip",
        "9f0bf660393da2eaff044cdc7444cb08c73f235849b61d224d825a194ce7c98e"),
    "deno-macos-x86_64": Artifact(
        _DENO + "deno-x86_64-apple-darwin.zip",
        "4b2f5edd2639b7470f034238b321d7002d8dfb4726d8558f52c17afac370eb2c"),
    # Node for the AI agents' npm installs (db_init.install_node)
    "node": Artifact(
        _NODE + "node-v22.23.2-win-x64.zip",
        "1177b4137ba5adaa56354ae40f1080c7450e8ae09cecb47da459d1c52ac99f97"),
    "node-macos-arm64": Artifact(
        _NODE + "node-v22.23.2-darwin-arm64.tar.xz",
        "5eff7a9011895aae3f29d06f167b84a62b028a591370c7cafb59103559fd26e1"),
    "node-macos-x86_64": Artifact(
        _NODE + "node-v22.23.2-darwin-x64.tar.xz",
        "96dff79f4e19a78715da559ec7cac2028f4985a175ea0c3454625a269c21deb7"),
}

# The macOS PostgreSQL (db_init.ensure_postgres): EDB's universal build cut
# to what a node runs, with pgvector, one archive per architecture
# (scripts/macos-pg), published as the release macos-pg-<N>
MACOS_PG = json.loads(Path(__file__).with_name("macos_pg.json").read_text(encoding="utf-8"))
for _arch, _asset in MACOS_PG["assets"].items():
    ARTIFACTS[f"postgresql-macos-{_arch}"] = Artifact(_asset["url"], _asset["sha256"])

# Bytes between two progress reports, and the silence after which a stalled
# connection fails instead of holding the step for ever.
_CHUNK = 1 << 20
_TIMEOUT_S = 60


# The button a start that failed is tried again with (the wizard's last step,
# the window of a node that is down), named by the errors shown beside it
TRY_AGAIN = "Try Again"
THEN_TRY_AGAIN = f"then press {TRY_AGAIN}."


class Refused(RuntimeError):
    """A download that is not the file this release pins."""


def advice(e: Optional[BaseException]) -> str:
    """What the owner can do about a download that failed with `e`: the end of
    the line that says what did not download. A full disk and a file that is
    not the pinned one are no trouble with the connection."""
    while e is not None:
        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
            return f"the disk is full. Free some space, {THEN_TRY_AGAIN}"
        if isinstance(e, Refused):
            return (f"what came is not the file this release names, and it was not used. Press {TRY_AGAIN}; "
                    "if this comes back, save a report for support.")
        e = e.__cause__
    return f"check the internet connection, {THEN_TRY_AGAIN}"


_NO_ROUTE = (errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTUNREACH)


def met_no_network(e: BaseException) -> bool:
    """Whether a fetch failed for want of a network: no name, no route, no
    answer, a cut or timed-out transfer — never the server's own refusal, nor
    this machine's disk. A word that the internet answers tries such a one
    again (seed_import.internet_answers)."""
    return (isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError, ssl.SSLError))
            or isinstance(e, OSError) and e.errno in _NO_ROUTE) and not isinstance(e, urllib.error.HTTPError)


def fetch(name: str, dest: Path,
          progress: Optional[Callable[[int, int], None]] = None) -> Path:
    """Artifact `name` at `dest`, checked: its bytes hashed as they arrive,
    the file renamed into place only when the digest is the pinned one.
    `progress(done, total)` hears the bytes so far (total 0 when the server
    did not say). Raises Refused on a mismatch, with nothing left at `dest`
    or beside it; a transport error raises as it is, a body that ends short
    of its length (http.client's read(n) says nothing of it) as one."""
    artifact = ARTIFACTS[name]
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(artifact.url, timeout=_TIMEOUT_S,
                                    context=tls_trust.context()) as resp, open(part, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            for chunk in iter(lambda: resp.read(_CHUNK), b""):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if done < total:
            raise ConnectionError(f"{name}: the download broke off at {done} of {total} bytes")
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    got = digest.hexdigest()
    if got != artifact.sha256:
        part.unlink()
        raise Refused(f"{name}: the download from {artifact.url} is not the file this release "
                      f"pins (sha256 {got}, expected {artifact.sha256})")
    os.replace(part, dest)
    logger.info("%s downloaded and verified (%s)", name, artifact.url)
    return dest


class Stopped(RuntimeError):
    """The caller's stop came: what was fetched stays, a wheel's .part too."""


def _digest_of(path: Path, digest) -> int:
    n = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            digest.update(chunk)
            n += len(chunk)
    return n


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    _digest_of(path, digest)
    return digest.hexdigest()


def _whole_size(resp) -> Optional[int]:
    """The size of the whole file a response says it is part of, when it says."""
    if resp.status == 206:
        total = (resp.headers.get("Content-Range") or "").rpartition("/")[2]
        return int(total) if total.isdigit() else None
    length = resp.headers.get("Content-Length")
    return int(length) if length and length.isdigit() else None


def fetch_wheels(items: Iterable, folder: Path,
                 progress: Optional[Callable[[int, int], None]] = None,
                 stop: Optional[threading.Event] = None, workers: int = 4) -> List[Path]:
    """The wheels of a lock's entries (desktop/locks.Entry) in `folder`, each
    checked against the lock's SHA-256 and size as its bytes arrive and
    renamed into place only then; `workers` at a time, the largest first
    (one connection is far from a home line's speed: pip's one-at-a-time
    took 31 s for 110 MB on 500 Mbit/s, FIRST-RUN-1 § 1.1).

    A break keeps the wheel's .part, a prefix of the file whose digest the
    end still checks: the next call re-reads it and asks the server for the
    rest (HTTP Range), from zero when the server answers with the whole
    file; one another process left loses its tail first, which a power cut
    may have left as zeros (config_manager.cut_tail). A wheel is on the disk
    before it has its name, for the next call takes it by its size. One that
    is not the lock's file is deleted, .part and all, and raises Refused; a
    transport error raises as it is, after the other wheels stopped at their
    next chunk. `progress(done, total)` hears the bytes, those already on the
    disk included; `stop` ends every wheel at its next chunk (Stopped)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    items = sorted(items, key=lambda e: -e.size)
    total = sum(e.size for e in items)
    done = 0
    lock = threading.Lock()
    failed = threading.Event()

    def count(n: int) -> None:
        nonlocal done
        with lock:
            done += n
            now = done
        if progress:
            progress(now, total)

    def one(entry) -> Path:
        dest = folder / entry.filename
        if dest.exists() and dest.stat().st_size == entry.size:
            count(entry.size)
            return dest
        # A wheel still queued when the stop or another's failure came
        # opens no connection and hashes no .part
        if (stop is not None and stop.is_set()) or failed.is_set():
            raise Stopped(entry.filename)
        part = dest.with_name(dest.name + ".part")
        digest = hashlib.sha256()
        cut_tail(part)
        have = part.stat().st_size if part.exists() else 0
        if have > entry.size:
            part.unlink()
            have = 0
        if have:
            _digest_of(part, digest)
            count(have)
        request = urllib.request.Request(entry.url)
        if have:
            request.add_header("Range", f"bytes={have}-")

        def refuse(said: str):
            part.unlink(missing_ok=True)
            return Refused(f"{entry.filename}: the download from {entry.url} is not the file this "
                           f"release's lock names ({said}; expected {entry.size} bytes, {entry.sha256})")

        try:
            resp = urllib.request.urlopen(request, timeout=_TIMEOUT_S, context=tls_trust.context())
        except urllib.error.HTTPError as e:
            if e.code != 416:
                raise
            if have != entry.size:
                raise refuse(f"the server's file ends before {have} bytes")
            resp = None             # the .part is whole: only its digest is left to check
        if resp is not None:
            with resp:
                whole = _whole_size(resp)
                if whole is not None and whole != entry.size:
                    raise refuse(f"the server's file is {whole} bytes")
                with open(part, "ab" if have and resp.status == 206 else "wb") as out:
                    if have and resp.status != 206:
                        count(-have)
                        digest = hashlib.sha256()
                        have = 0
                    for chunk in iter(lambda: resp.read(_CHUNK), b""):
                        if (stop is not None and stop.is_set()) or failed.is_set():
                            raise Stopped(entry.filename)
                        out.write(chunk)
                        digest.update(chunk)
                        have += len(chunk)
                        count(len(chunk))
                        if have > entry.size:
                            break
                    out.flush()
                    sync_file(out.fileno())
        if have < entry.size:
            # The body ended short of its length (http.client's read(n) says
            # nothing of it): a break, the .part still a prefix to go on from
            raise ConnectionError(f"{entry.filename}: the download broke off at {have} of "
                                  f"{entry.size} bytes")
        got = digest.hexdigest()
        if have != entry.size or got != entry.sha256:
            raise refuse(f"{have} bytes, sha256 {got}")
        os.replace(part, dest)
        return dest

    def guarded(entry) -> Path:
        try:
            return one(entry)
        except http.client.HTTPException as e:
            # A body cut short: a transport error like any other, its .part kept
            failed.set()
            raise ConnectionError(f"{entry.filename}: {e!r}") from e
        except BaseException:
            failed.set()
            raise

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="wheel-fetch") as pool:
        futures = [pool.submit(guarded, e) for e in items]
    errors = [f.exception() for f in futures if f.exception() is not None]
    real = [e for e in errors if not isinstance(e, Stopped)]
    if real or errors:
        raise (real or errors)[0]
    logger.info("%d wheels in place (%.0f MB), each checked against the lock", len(items), total / 1e6)
    return [f.result() for f in futures]
