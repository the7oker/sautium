"""Mechanics shared by the dump loaders (``mb_dump_load`` for the MusicBrainz
subset, ``lb_dump_load`` for the ListenBrainz statistics): the resumable
mirror download, the progress-counting file wrapper, checksum verification,
the room on the disk and the index drop/rebuild helpers. One copy — a
Range/resume or watcher fix lands in both loaders at once.
"""

import glob
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import ssl
import tarfile
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from config import running_version
from desktop import machine_tier, node_backup, tls_trust
from desktop.config_manager import write_whole
from desktop.dump_sizes import GROWTH, Dump, gb_asked, gb_free

logger = logging.getLogger("dump_common")

# A file Docker mounts into every container from its data root, where the
# database's volume lies too: its device is the database's disk
_ON_DOCKERS_DISK = "/etc/hostname"


def obstacle() -> Optional[Dict]:
    """Why this machine cannot carry a database of tens of GB, or None where
    it can: the one rule for whether the offline databases are offered here,
    beside a dump already held (routers/settings._dumps_offered). The owner's
    of 2026-12-22 (B-556): the machine's own facts alone — the memory fitted
    in it (what Windows may use of it is less), under the setup's own floor, and the medium under the database, a memory card or
    a USB stick —, never the hardware profile, the AI models, their switch or
    the image: a strong machine with its models off carries them. The free
    disk is no part of it, because it changes: the job's budget answers
    (disk_budget). Both facts are read live: the memory everywhere, the medium
    in a container on Linux; one that cannot be read — a launcher's, a Docker
    Desktop's virtual disk — is no obstacle."""
    from claude_code_runner import IN_DOCKER
    fitted = machine_tier.installed_memory_gib()
    if fitted is not None and fitted < machine_tier.NANO_BELOW_RAM_GIB:
        return {"kind": "memory", "ram_gb": round(fitted, 1)}
    medium = machine_tier.medium_of(_ON_DOCKERS_DISK) if IN_DOCKER else "unknown"
    if medium in machine_tier.CARD_MEDIA:
        return {"kind": "medium", "medium": machine_tier.MEDIA[medium]}
    return None

# progress_cb(update: dict) — every loader speaks the same phase vocabulary
# (checking | downloading | verifying | loading | indexing |
# analyzing | genres | done); the job runner turns it into a status line.
# {"backup_first": bool}, with no phase, begins and ends a wait for a backup
# (change_place).
ProgressCb = Callable[[Dict], None]


def noop(_: Dict) -> None: ...


# Two places read one right after the other whose free bytes differ by less
# than this are on one disk: what is written at the one is gone at the other.
# Their device numbers would not say it — the subvolumes of one btrfs and the
# volumes of one APFS container have each its own
_ONE_DISK = 1 << 28


def free_beside(folder: str) -> Optional[int]:
    """The bytes free on the disk of `folder`, or of the nearest folder above
    it that is there: a loader's own is made as it downloads, and an installed
    launcher has none above it but the application's (0.3.0 to 0.3.21 read
    that as a full disk). None: the disk does not say."""
    try:
        there = Path(folder).absolute()
        while not there.is_dir() and there != there.parent:
            there = there.parent
        return shutil.disk_usage(there).free
    except OSError as e:
        logger.warning("the free space beside %s is not known: %s", folder, e)
        return None


class NoDatabase(RuntimeError):
    """The server gave no connection to ask it by."""


def free_in_database() -> Optional[int]:
    """The bytes free where PostgreSQL keeps its data, asked as a restore asks
    it (node_backup.free_where_kept): in Docker it is a volume, on another
    disk than the checkout's folders may be. None: a server that answers does
    not say. One that gives no connection says nothing of its disk, and is an
    error: read as a disk that does not say, it would let a load onto a full
    one."""
    import backup
    import psycopg2
    target = backup.pg_target()
    try:
        conn = target.connect(target.maintenance_db, admin=True)
    except psycopg2.Error as e:
        logger.warning("the database gives no connection to ask its disk by: %s", str(e).strip().splitlines()[0])
        raise NoDatabase("Sautium could not reach its own database. Try again in a minute.") from e
    try:
        return node_backup.free_where_kept(conn)
    finally:
        conn.close()


def _one_disk(a: Optional[int], b: Optional[int]) -> bool:
    return a is not None and b is not None and abs(a - b) < _ONE_DISK


def _models_to_write(free: int) -> int:
    """What a launcher's model stack on its way in has still to write on the
    disk that has `free` bytes (ml_stack.to_write)."""
    import ml_stack
    from desktop.python_env import ml_dir
    rest = ml_stack.to_write()
    return rest if rest and _one_disk(free, free_beside(ml_dir())) else 0


def to_write(sizes: Dump, data_dir: str, files: Tuple[str, ...], in_database: int) -> Tuple[int, int]:
    """What a load of the whole dump has still to add to the disk for good,
    beside its archive and in the database: what its tables take in the end
    less what of its own is there now, `in_database` and its `files`, which go
    as it ends. Less than nothing where it gives back more than it adds."""
    return (-sum(bytes_of(data_dir, pattern) for pattern in files),
            int(sizes.tables * GROWTH * 10 ** 9) - in_database)


def _kept_from(room: int, where: Optional[str], ahead: Tuple[Tuple[str, Tuple[int, int]], ...]) -> Dict[str, int]:
    """Of the `room` free on a disk, what others on their way in are to take
    before a load begins, by whose it is: the models, and the loads that run
    before it. Less than nothing for one that gives back more, its archive.
    `where`: the disk, as disk_budget names it."""
    kept = {"models": _models_to_write(room)}
    for family, (beside, within) in ahead:
        kept[family] = {None: beside + within, "archive": beside, "database": within}[where]
    return kept


def disk_budget(sizes: Dump, data_dir: str, files: Tuple[str, ...], tables_gb: float, written: int,
                ahead: Tuple[Tuple[str, Tuple[int, int]], ...] = ()) -> Dict:
    """Is there room for a load of `tables_gb` of tables: beside its archive in
    `data_dir`, and where the database is kept. One disk takes both, or each
    its own, and then the numbers are of the one with the least to spare, which
    `where` names ("archive", "database").

    What the load has on the disk already is taken off what it asks, byte for
    byte: its `files` (globs, the archives' first), whichever version they are
    of (discard_other_versions), and `written`, what a cut one left in the
    database (its loader's stats). Nor is one that has begun asked for its
    spare again, which is there for what others wrote meanwhile. So a load
    that was let in once is let in again on the same disk, wherever it was cut.

    What others are to take before it begins is taken off what is free, and
    what they are to give back is added to it: the AI models being installed,
    and the loads `ahead` of it (a family and its loader's to_write). Each
    priced the disk alone, and the later met it full, hours in. `kept_gb` is
    what is taken, `kept_for` whom.

    Of a disk that does not say what it has free nothing is asked, as by a
    restore: `unknown` names it, and `free_gb` is None where neither says."""
    fetched, *beside = [bytes_of(data_dir, pattern) for pattern in files]
    download_gb = max(0.0, sizes.archive - fetched / 1e9)
    if fetched and download_gb < 0.3:
        # Measured on one dump; another's archive, whole on the disk, must
        # read as "nothing left", not "0.1 GB left"
        download_gb = 0.0
    in_database = free_in_database()        # first: a connection takes its time, and the two are compared
    disks, free = ["archive", "database"], [free_beside(data_dir), in_database]
    asks, held = sizes.asks(tables_gb), [fetched + sum(beside), written]
    if any(held):
        held[1] += int(sizes.spare * 10 ** 9)
    if _one_disk(*free):
        disks, free, asks, held = [None], [min(free)], [sum(asks)], [sum(held)]
    needs = [max(0, gb_asked(gb) * 10 ** 9 - has) for gb, has in zip(asks, held)]
    said = []
    for where, need, room in zip(disks, needs, free):
        if room is not None:
            kept = _kept_from(room, where, ahead)
            left = max(0, room - sum(kept.values()))
            said.append((left - need, where, need, left, {whose: rest for whose, rest in kept.items() if rest > 0}))
    _spare, where, need, room, kept = (min(said, key=lambda disk: disk[0]) if said
                                       else (0, None, sum(needs), None, {}))
    return {
        "download_gb": round(download_gb, 1),
        "required_gb": gb_asked(need / 1e9),
        "free_gb": None if room is None else gb_free(room / 1e9),
        "kept_gb": round(sum(kept.values()) / 1e9, 1),
        "kept_for": list(kept),
        "where": where,
        "unknown": [where for where, room in zip(disks, free) if room is None],
        "can_fit": room is None or room >= need,
    }


def bytes_of(folder: str, pattern: str) -> int:
    """The bytes of the files in `folder` that `pattern`, a glob, names."""
    total = 0
    for path in glob.glob(os.path.join(glob.escape(folder), pattern)):
        try:
            total += os.path.getsize(path)
        except FileNotFoundError:
            pass                        # a load ended meanwhile, and removed it
    return total


class Cancelled(Exception):
    """A person cancelled the load (dump_job.DumpJob.cancel). It ends as the
    node's end would cut it, at a boundary a Hold is asked at, and what it
    leaves is put right as the next start does it (`mend`)."""


class Hold:
    """Where a load gives way to the music (LISTEN-YIELD-1). A loader asks at
    its item boundaries only — between a download's chunks, a checksum's
    blocks, two tables, two statistics passes — never inside a transaction,
    nor while a table others read stands without its indexes: `due()` says
    HQPlayer plays here now, and calling the hold waits until it stops. This one never waits (the command line's
    loads, a checkpoint's download); the dump job passes its own, and there
    all of these raise Cancelled once a person has cancelled the load."""

    def due(self) -> bool:
        return False

    def __call__(self) -> bool:
        return False

    def cancelled(self) -> None:
        """Raises Cancelled, or returns at once: asked where a wait would keep
        a table's COPY open and an end does no harm."""

    def finishing(self) -> None:
        """From here on the load goes to its end and a Cancel is no longer
        taken: what is left makes true that it is loaded. Raises where one was
        taken before."""

    @contextmanager
    def ended_by(self, end: Callable[[], None]):
        """For the block the load may stand for minutes in what only `end`
        gets it out of, called by another thread, and nobody reads yet what it
        makes: a Cancel does not wait for it."""
        yield

    def before_commit(self) -> None:
        """The last asking of an `ended_by` block that puts in use what it
        made, inside the transaction that does: raises where a Cancel was
        taken, and from here on none ends the block. One that comes later is
        the next hold's to say, or it would leave a table in use without the
        indexes the block's caller still builds."""

    def offline(self, seconds: float) -> bool:
        """The mirror does not answer (`silent`): wait for it, `seconds` or
        until a word that the network is there, then True: it is asked again.
        False where it is waited for no longer, as nobody does here."""
        return False


NO_HOLD = Hold()


def ending(conn) -> Callable[[], None]:
    """Hold.ended_by's `end` for what the session of `conn` does or waits for
    in the server."""
    from db_pool import end_session
    pid = conn.info.backend_pid
    return lambda: end_session(pid)


class ProgressReader:
    """Wraps a file object, reporting bytes-read (throttled) as a consumer
    drains it — so a multi-GB COPY or decompression shows intra-step
    progress instead of a 60s stall."""

    def __init__(self, fh, on_bytes: Callable[[int], None]):
        self._fh = fh
        self._on = on_bytes
        self._read = 0
        self._last = 0.0

    def _count(self, n: int) -> None:
        if n:
            self._read += n
            now = time.monotonic()
            if now - self._last > 0.3:
                self._last = now
                self._on(self._read)

    def read(self, size: int = -1) -> bytes:
        chunk = self._fh.read(size)
        self._count(len(chunk))
        return chunk

    def readline(self, size: int = -1) -> bytes:
        line = self._fh.readline(size)
        self._count(len(line))
        return line

    def __getattr__(self, name):  # forward close/etc. to the real file
        return getattr(self._fh, name)


# ── download (resumable) ─────────────────────────────────────────────────────

# A connection's pace is judged over this many seconds at a time, against half
# of what the line has given: this many bytes a second until it is known, then
# its own best, a quarter less at each window that does not reach it
PACE_WINDOW_S = 45.0
PACE_AT_FIRST = 1_200_000
# The wait before the first try after one that brought nothing; doubled at
# each such try in a row, up to the most
RETRY_WAIT_S, RETRY_MOST_S = 3.0, 300.0
# What reaches the disk at once: a connection that drops loses what it brought
# since the last of these
_CHUNK = 1 << 18
# What a power cut may leave as zeros at a partial's end, whose size reaches
# the disk before its bytes do: cut back where another process wrote it
_TAIL = 64 << 20
_written_here: set = set()


def silent(e: Optional[BaseException]) -> bool:
    """Whether `e` is a mirror that does not answer: the line or the name
    service gone, a 5xx of the server's own, or a 429, its word to ask later.
    A certificate that is not the mirror's is an answer, and not from it."""
    import httpx
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code >= 500 or e.response.status_code == 429
    silence = isinstance(e, (httpx.TransportError, ConnectionError))
    while e is not None and not isinstance(e, ssl.SSLCertVerificationError):
        e = e.__cause__ or e.__context__
    return silence and e is None


def absent(e: BaseException) -> bool:
    """Whether `e` is a server's word that it has no such file."""
    import httpx
    return isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (404, 410)


def _pause(tries: int) -> float:
    return min(RETRY_WAIT_S * 2 ** min(tries, 10), RETRY_MOST_S)


def _hang_up(response) -> None:
    """The line of a transfer another thread reads is ended: a mirror that
    stalls keeps that thread to its timeout, two minutes. The socket's own
    shutdown, not the TLS layer's, which takes itself away from the reader."""
    with suppress(OSError):             # the line dropped by itself meanwhile
        socket.socket.shutdown(response.extensions["network_stream"].get_extra_info("socket"), socket.SHUT_RDWR)


def answered(ask: Callable, hold: Hold):
    """What the mirror answers to `ask`, waited for while it does not
    (Hold.offline): `ask` raises then, or has no answer to give. A Cancel is
    heard before each asking: between two of them there may be no wait."""
    import httpx
    tries = 0
    while True:
        hold.cancelled()
        try:
            got, silence = ask(), None
        except httpx.HTTPError as e:
            if not silent(e):
                raise
            got, silence = None, e
        if got or not hold.offline(_pause(tries)):
            if silence:
                raise silence
            return got
        tries += 1


def download_resumable(url: str, path: str, progress_cb: ProgressCb = noop, *,
                       label: str, behind: Sequence[str] = (), attempts: int = 5,
                       headers: Optional[Dict[str, str]] = None,
                       hold: Hold = NO_HOLD) -> None:
    """Resumable streaming download of ``url`` into ``path``. Retries while
    the mirror is `silent`, RESUMING from the bytes already on disk (Range)
    — the MetaBrainz mirror intermittently drops the TLS handshake or stalls
    mid-stream, and a multi-GB transfer must survive a blip instead of
    restarting. ``attempts`` bounds the tries in a row that brought nothing,
    where ``hold`` does not wait the silence out (Hold.offline): one that took
    the file further than it ever was starts the count anew, so a line that
    drops every hour still ends with the whole file. A 416 means the file on
    disk is already complete.

    A connection whose data trickles never meets the read timeout, and a
    fresh one is often fast (mirror throughput is variable), so one under
    half of the line's pace is left for another. But a slow line is no
    fault: the pace expected follows what the line gives, so a line of
    0.3 MB/s changes its connection three times and is then left to its work.
    None of that counts as a try.

    While the music plays (``hold``) the connection is closed at a chunk's
    end and the transfer resumes by Range at the stop — an idle connection
    held open for a listen would be dropped by the mirror — and that costs no
    attempt.

    ``behind``: where the same bytes are, for the caller's checksum to say so.
    A connection that brings nothing is followed at once by one to the next of
    them, from the byte the file ends at, and each new one asks ``url`` first
    again. A try has then brought nothing where none of them has; and where
    one of them answers that it has no such file (`absent`) the network is
    there, so the silence of the others is waited out for ``attempts`` such
    tries and no longer. Two connections in a row to the one asked first that
    trickle, under half of PACE_AT_FIRST whatever the line gave before, are a
    poor road to it: it is the last one asked from then on."""
    import httpx
    sources = [url, *behind]
    said: List[httpx.HTTPError] = []        # by the sources asked in this try, in their order
    trickles = left_behind = 0
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    t0 = time.monotonic()
    fruitless = missed = 0                  # tries in a row, and those of them in which a source had no such file
    if path not in _written_here:
        _written_here.add(path)
        if os.path.exists(path):
            os.truncate(path, max(0, os.path.getsize(path) - _TAIL))
    furthest = os.path.getsize(path) if os.path.exists(path) else 0
    expected = float(PACE_AT_FIRST)
    while True:
        hold()
        if trickles >= 2 and not said and left_behind < len(behind):
            sources.append(sources.pop(0))
            trickles, left_behind = 0, left_behind + 1
            logger.info("%s download: %s is asked first from here on", label, sources[0])
        have = os.path.getsize(path) if os.path.exists(path) else 0
        hdrs = dict(headers or {})
        if have:
            hdrs["Range"] = f"bytes={have}-"
        left = ""
        done = have
        window, in_window = time.monotonic(), 0
        try:
            with httpx.stream("GET", sources[len(said)], headers=hdrs,
                              timeout=httpx.Timeout(120.0, connect=30.0, read=120.0),
                              follow_redirects=True, verify=tls_trust.context()) as r, \
                    hold.ended_by(lambda: _hang_up(r)):
                if r.status_code == 416 and have:
                    if os.path.exists(path):    # already fully downloaded
                        return
                    continue                    # gone since it was measured: from the beginning
                resuming = r.status_code == 206
                r.raise_for_status()
                total = (have if resuming else 0) + int(r.headers.get("Content-Length", 0))
                done = have if resuming else 0
                window, in_window = time.monotonic(), 0
                with open(path, "ab" if resuming else "wb") as fh:
                    last = 0.0
                    for chunk in r.iter_bytes(_CHUNK):
                        fh.write(chunk)
                        done += len(chunk)
                        in_window += len(chunk)
                        now = time.monotonic()
                        if now - last > 0.5:  # throttle progress emits
                            last = now
                            pct = round(done / total * 100, 1) if total else 0
                            progress_cb({"phase": "downloading", "pct": pct,
                                         "downloaded_mb": round(done / 1e6),
                                         "total_mb": round(total / 1e6)})
                        if hold.due():
                            left = "gives way to the music"
                            break
                        if now - window > PACE_WINDOW_S:
                            pace = in_window / (now - window)
                            slow = pace < expected / 2
                            expected = max(pace, expected * 0.75)
                            window, in_window = now, 0
                            if not said:
                                trickles = trickles + slow if pace < PACE_AT_FIRST / 2 else 0
                            if slow and done != total:
                                left = f"takes another connection (this one gave {pace / 1e6:.2f} MB/s)"
                                break
            if left:
                logger.info("%s download %s at %d bytes", label, left, done)
                furthest, fruitless, missed, said = max(furthest, done), 0, 0, []
                continue
            logger.info("%s download done in %.0fs (%.2f GB)", label,
                        time.monotonic() - t0, os.path.getsize(path) / 1e9)
            return
        except httpx.HTTPError as e:
            stood = time.monotonic() - window
            if not said and in_window and stood > PACE_WINDOW_S:        # a few bytes, and then a stall
                trickles += in_window / stood < PACE_AT_FIRST / 2
            said.append(e)
            if done > furthest:
                furthest, fruitless, missed = done, 0, 0
            elif len(said) < len(sources):
                logger.warning("%s download: %s gives nothing at %d bytes (%s), %s is asked", label,
                               sources[len(said) - 1], done, e, sources[len(said)])
                continue
            else:
                fruitless += 1
                missed += any(map(absent, said))
            if not any(map(silent, said)):
                raise
            if missed >= attempts:
                raise next(filter(absent, said))
            said = []
            logger.warning("%s download interrupted at %d bytes (%d of %d tries in a row brought "
                           "nothing): %s", label, done, fruitless, attempts, e)
            pause = _pause(max(0, fruitless - 1))
            if not hold.offline(pause):
                if fruitless >= attempts:
                    raise
                time.sleep(pause)


# ── checksums ────────────────────────────────────────────────────────────────

def sha256_file(path: str, on_bytes: Optional[Callable[[int], None]] = None,
                hold: Hold = NO_HOLD) -> str:
    """Hex SHA-256 of a file, 4 MiB blocks; ``on_bytes`` (throttled) carries
    the bytes hashed so far so a 20 GB verification moves a progress bar;
    ``hold`` is asked between blocks."""
    h = hashlib.sha256()
    done, last = 0, 0.0
    with open(path, "rb") as f:
        while True:
            hold()
            blk = f.read(1 << 22)
            if not blk:
                break
            h.update(blk)
            done += len(blk)
            now = time.monotonic()
            if on_bytes and now - last > 0.3:
                last = now
                on_bytes(done)
    return h.hexdigest()


def verify_sha256(path: str, expected_hex: str,
                  on_bytes: Optional[Callable[[int], None]] = None,
                  hold: Hold = NO_HOLD) -> None:
    """Fail closed: a mismatch raises, the caller decides about the file."""
    got = sha256_file(path, on_bytes, hold)
    if got != expected_hex.strip().lower():
        raise BadArchive(f"checksum mismatch for {os.path.basename(path)}: "
                           f"expected {expected_hex}, got {got}")


def verified(path: str, expected: str, progress_cb: ProgressCb, hold: Hold) -> str:
    """`path`, once its bytes are the mirror's. A mismatch deletes the file:
    the next attempt starts over instead of resuming into a corrupt archive."""
    size = os.path.getsize(path)
    progress_cb({"phase": "verifying", "pct": 0})
    try:
        verify_sha256(path, expected, on_bytes=lambda n: progress_cb(
            {"phase": "verifying", "pct": min(99, round(n / size * 100)) if size else 0}),
            hold=hold)
    except BadArchive:
        os.remove(path)
        raise
    return path


# ── an archive that is no good ───────────────────────────────────────────────

class BadArchive(RuntimeError):
    """The archive's own fault, not the machine's: its bytes are not the
    mirror's, they are no archive, it lacks a member, or its rows are none of
    the table's. A full disk, one that cannot be read and a database that went
    away are no fault of its."""


# The Sautium in memory: asked later, the checkout names the one an update has
# put there and nobody has started yet
SAUTIUM = running_version()


class NewerFormat(RuntimeError):
    """The archive's rows have not the columns of ours: MusicBrainz changed
    its schema, and this Sautium is of before it. Every version from now on
    has them so."""

    def __init__(self):
        super().__init__("The newest one needs a newer Sautium")


@contextmanager
def refusing(refused_key: str, version: str, path: str, *gone: str, checked: bool = False,
             sums: Optional[Dict[str, str]] = None, package: Optional[str] = None):
    """A bad archive of `version` is removed, for the next load to take the
    mirror's newest: kept, it would fail each load to come, and nothing but
    Delete would end that. `checked`: its bytes were the mirror's a moment
    ago, and what broke may be this machine — memory it had none of and a
    disk it could not read are said by the libraries as a broken archive — so
    the version's first failure keeps it, for a later try with nothing to
    fetch. `refused_key` keeps which version failed, when, and whether its
    archive is `kept`, for the night's check (DumpJob.nightly_check); the
    settings `gone` go with the archive. One of a NewerFormat is no bad one:
    it waits for a Sautium that is not the one `newer_than` names, which
    checks it against `sums`, the checksums of the version's archives.
    `package` is the sum that tells it from another file of the same version."""
    from db_pool import transaction
    try:
        yield
    except (BadArchive, NewerFormat) as e:
        newer = isinstance(e, NewerFormat)
        with transaction() as cur:
            cur.execute("SELECT 1 FROM user_settings WHERE key = %s AND value ->> 'version' = %s "
                        "AND value ->> 'package' IS NOT DISTINCT FROM %s", (refused_key, version, package))
            kept = newer or checked and cur.fetchone() is None
            cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        (refused_key, json.dumps({"version": version, "at": time.time(), "kept": kept,
                                                  "newer_than": SAUTIUM if newer else None,
                                                  "sha256": sums if newer else None, "package": package})))
            if not kept:
                cur.execute("DELETE FROM user_settings WHERE key = ANY(%s)", (list(gone),))
        if not kept:
            Path(path).unlink(missing_ok=True)
        raise


@contextmanager
def reading(path: str, *broken: type):
    """The archive at `path` read as one: the stream that breaks in it is its
    fault. `broken`: the errors its compression has of its own; bz2's is an
    OSError the system gave no number."""
    try:
        yield
    except (tarfile.TarError, EOFError, OSError, *broken) as e:
        if isinstance(e, OSError) and e.errno is not None:
            raise
        raise BadArchive(f"{os.path.basename(path)} cannot be read: {e}") from e


def known_columns(row: bytes, columns: int) -> None:
    """NewerFormat, where a table's first row has not our `columns`."""
    if row.count(b"\t") + 1 != columns:
        raise NewerFormat()


class _Rows:
    """A COPY's source that keeps its own error: psycopg2 makes one of the
    server's of it. `columns`: how many the first row must have."""

    def __init__(self, fh, columns: Optional[int]):
        self._fh, self._columns, self.failed = fh, columns, None

    def read(self, size: int = -1) -> bytes:
        try:
            chunk = self._fh.read(size)
            row, whole, _ = chunk.partition(b"\n")
            if self._columns and whole:
                known_columns(row, self._columns)
        except Exception as e:
            self.failed = e
            raise
        self._columns = None
        return chunk


def copy_rows(cur, statement: str, rows, path: str, columns: Optional[int] = None) -> None:
    """COPY from the archive at `path`, under `reading`. Rows the parser or
    the server cannot take are the archive's fault, but where the first has
    not the table's `columns` (NewerFormat): one line may be broken, and a
    schema that changed is every line's."""
    import psycopg2
    source = _Rows(rows, columns)
    try:
        cur.copy_expert(statement, source)
    except psycopg2.Error as e:
        fault = source.failed or e
        if not isinstance(fault, (ValueError, LookupError, TypeError, AttributeError,
                                  psycopg2.DataError, psycopg2.IntegrityError)):
            raise fault
        raise BadArchive(f"{os.path.basename(path)} cannot be read: {(str(fault) or repr(fault)).splitlines()[0]}") from fault


# ── a table's change of place ────────────────────────────────────────────────

@contextmanager
def change_place(conn, progress_cb: ProgressCb = noop):
    """A cursor in the transaction where a table in use is dropped, renamed,
    emptied whole or given a key, no backup under way
    (node_backup.take_tables). A backup may wait an evening for the music, and
    this for it: nobody who reads the table waits meanwhile, and `progress_cb`
    hears the wait begin and end. The node's stop ends this one, and one for
    any other who reads the table, a pg_dump by hand or a psql left open: the
    transaction takes nothing by halves. ``conn``: the shared pool's, in
    autocommit."""
    from db_pool import ends_with_node

    @contextmanager
    def waiting():
        progress_cb({"backup_first": True})
        try:
            yield
        finally:
            progress_cb({"backup_first": False})
    with ends_with_node(conn), _in_transaction(conn) as cur:
        node_backup.take_tables(cur, waiting)
        yield cur


@contextmanager
def empty_tables(conn):
    """change_place for a Delete: a person's request, refused where a load of
    the other dump or a backup has the tables, never left waiting for them."""
    from db_pool import ends_with_node
    with ends_with_node(conn), _in_transaction(conn) as cur:
        if not node_backup.try_tables(cur):
            raise RuntimeError("A backup is being made. Wait until it has finished, or cancel it, then "
                               "delete the database." if node_backup.backup_under_way(cur)
                               else "a dump load is running")
        yield cur


@contextmanager
def _in_transaction(conn):
    with conn.cursor() as cur:
        cur.execute("BEGIN")
        try:
            yield cur
        except BaseException:
            if not conn.closed:
                cur.execute("ROLLBACK")
            raise
        cur.execute("COMMIT")


# ── index drop/rebuild around a bulk load ────────────────────────────────────
# COPY into indexed tables maintains every index row-by-row; copying without
# indexes + PK/UNIQUE constraints and building them after replaces incremental
# maintenance with sorted bottom-up builds (parallel on PG18, GIN included).
# A DDL snapshot persisted next to the archive makes a crash at any point
# recoverable: the next run merges it with the live catalogs and rebuilds.

def discard_other_versions(data_dir: str, archive: "re.Pattern", keep: str) -> None:
    """Delete the archives in ``data_dir`` whose name matches ``archive``, all
    but ``keep`` — another version's interrupted download — so a stale partial
    does not lie there at gigabytes. A loader's disk budget may count what an
    archive holds as fetched already, whichever version it is of: this frees
    as much before the download asks for it."""
    for name in os.listdir(data_dir) if os.path.isdir(data_dir) else []:
        path = os.path.join(data_dir, name)
        if archive.fullmatch(name) and path != keep:
            os.remove(path)
            logger.info("removed %s: not the version being downloaded", name)


def saved_index_ddl(saved_ddl_path: str) -> Dict[str, Dict[str, str]]:
    """What a load that did not end saved of its tables' indexes
    (collect_index_ddl); nothing where no such file is, or none that reads
    (one written before 2026-12-24 was not forced to the disk)."""
    try:
        with open(saved_ddl_path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError:
        logger.error("the index definitions saved in %s cannot be read", saved_ddl_path)
        return {}


def live_index_ddl(conn, tables) -> Dict[str, Dict[str, str]]:
    """{table: {name: DDL}} for every index and PK/UNIQUE constraint, from
    the live catalogs. A constraint is its index first, then the constraint on
    it: whoever reads the table waits for the second alone, a moment, where an
    ADD CONSTRAINT by itself locks the table for the whole build."""
    ddl: Dict[str, Dict[str, str]] = {}
    with conn.cursor() as cur:
        for table in tables:
            cur.execute(
                "SELECT conname, pg_get_indexdef(conindid), "
                "       CASE contype WHEN 'p' THEN 'PRIMARY KEY' ELSE 'UNIQUE' END "
                "  FROM pg_constraint WHERE conrelid = %s::regclass AND contype IN ('p', 'u')", (table,))
            live = {name: f"{idxdef}; ALTER TABLE {table} ADD CONSTRAINT {name} {kind} USING INDEX {name}"
                    for name, idxdef, kind in cur.fetchall()}
            cur.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' AND tablename = %s", (table,))
            for name, idxdef in cur.fetchall():
                # constraint-owned indexes (pkey) keep the form from above
                live.setdefault(name, idxdef)
            ddl[table] = live
    return ddl


def collect_index_ddl(conn, tables, saved_ddl_path: str) -> Dict[str, Dict[str, str]]:
    """{table: {name: DDL}} for every index and PK/UNIQUE constraint, from the
    live catalogs (the source of truth — 001 drift included). Merged with the
    crash-file from an interrupted run, where the live set is already partial;
    live definitions win on name collisions. The merged snapshot is persisted
    BEFORE anything is dropped, so a crash anywhere in the load can always
    rebuild the full original set on the next run."""
    saved = saved_index_ddl(saved_ddl_path)
    if saved:
        logger.warning("resuming with saved index DDL from %s", saved_ddl_path)
    ddl = {table: {**saved.get(table, {}), **live}
           for table, live in live_index_ddl(conn, tables).items()}
    # On the disk before the first drop commits: a power cut that keeps the
    # commit must keep this
    write_whole(Path(saved_ddl_path), json.dumps(ddl, indent=1).encode())
    return ddl


def watch_index_build(pid: int, i: int, n: int,
                      on_frac: Callable[[float], None],
                      stop: threading.Event) -> None:
    """Report intra-index progress from ``pg_stat_progress_create_index``
    while the loader connection is blocked inside CREATE INDEX. A 1s poll on
    a second pooled connection is the only source PG offers for utility-
    command progress (no push channel exists). Watcher failure must never
    fail the load — the bar just falls back to one step per index."""
    from db_pool import get_conn
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                while not stop.wait(1.0):
                    cur.execute(
                        "SELECT blocks_done, blocks_total, tuples_done, tuples_total "
                        "FROM pg_stat_progress_create_index WHERE pid = %s", (pid,))
                    row = cur.fetchone()
                    if not row:
                        continue
                    bd, bt, td, tt = row
                    intra = (bd / bt) if bt else ((td / tt) if tt else 0.0)
                    on_frac((i + min(intra, 1.0)) / n)
    except Exception as e:
        logger.warning("index-build progress watcher stopped: %s", e)


def is_key(statement: str) -> bool:
    """Whether an index's DDL is a PK/UNIQUE constraint's (live_index_ddl's
    form, and that of a file a release before 2026-12-24 saved)."""
    return "ADD CONSTRAINT" in statement


def rebuild_indexes(conn, ddl: Dict[str, str],
                    on_frac: Callable[[float], None], hold: Hold = NO_HOLD,
                    live: Optional[ProgressCb] = None) -> None:
    """Each build in its own transaction: SET LOCAL scopes the memory/parallel
    bump to the statement, and a write-free transaction is what allows the
    parallel (leader+workers) build path at all. A key (live_index_ddl's form)
    of a table nobody reads yet is attached in one of its own after its index's:
    it has its table alone to its commit, and the commit of an index puts all
    of it on the disk. ``on_frac`` gets the
    rebuild fraction [0..1], fed between indexes AND (via the watcher)
    inside each multi-minute build; ``hold`` is asked before each build,
    outside its transaction: for tables nobody reads yet alone — one in use
    is never left without its indexes for as long as an evening's listen or
    the quiet hours last. ``live``: the tables are in use, so a key, whose
    constraint wants its table alone, is built as a change of place is made,
    and this hears it wait; both in one there, for the index left alone would
    pass for the key it has the name of. ``conn`` must be in autocommit
    mode."""
    n = len(ddl)
    if not n:
        return
    with conn.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        pid = cur.fetchone()[0]
    for i, stmt in enumerate(ddl.values()):
        hold()
        on_frac(i / n)
        stop = threading.Event()
        watcher = threading.Thread(target=watch_index_build,
                                   args=(pid, i, n, on_frac, stop), daemon=True)
        watcher.start()
        try:
            for step in [stmt] if live else stmt.split("; "):
                with (change_place(conn, live) if live and is_key(step) else _in_transaction(conn)) as cur:
                    cur.execute("SET LOCAL maintenance_work_mem = '1GB'")
                    cur.execute("SET LOCAL max_parallel_maintenance_workers = 4")
                    cur.execute(step)
        finally:
            stop.set()
            watcher.join()
    on_frac(1.0)


def unlock_all(conn) -> None:
    """Release a session-level advisory lock held on a POOLED connection. A
    failed statement leaves an explicit transaction aborted — clear it first
    or the unlock itself would fail and the lock would outlive the load. A
    session that ended (the node's stop, a Cancel) let its locks go with it:
    one ended between two statements is found so by the next."""
    from psycopg2 import OperationalError
    from psycopg2.extensions import TRANSACTION_STATUS_IDLE
    if conn.closed:
        return
    try:
        with conn.cursor() as cur:
            if conn.info.transaction_status != TRANSACTION_STATUS_IDLE:
                cur.execute("ROLLBACK")
            cur.execute("SELECT pg_advisory_unlock_all()")
    except OperationalError:
        if not conn.closed:
            raise


@contextmanager
def load_lock(lock_key: int, hold: Hold = NO_HOLD):
    """`lock_key`, a loader's, held exclusive from the first COPY of a load
    until its completion marker is written: `take()` takes it, the block's end
    releases it. A rebuild of the slice catalogue that waited on it then finds
    the marker and leaves the dump alone (desktop/p2p/slice_rebuild.rebuild),
    instead of truncating it between the COPY and the marker; and another
    process's load of the same version finds it loaded. It may be waited for
    as long as another process's load lasts, or to a Cancel (`hold`)."""
    from db_pool import get_conn
    with get_conn() as conn:
        held = []

        def take() -> None:
            if not held:
                with hold.ended_by(ending(conn)), conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
                held.append(True)
        try:
            yield take
        finally:
            unlock_all(conn)


@contextmanager
def alone(lock_key: int):
    """For the block that writes a file another process may write too: a second
    one is told of it at once, never kept waiting for as long as a line or the
    music makes a download last."""
    from db_pool import get_conn
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
            if not cur.fetchone()[0]:
                raise RuntimeError("a dump load is running")
        try:
            yield
        finally:
            unlock_all(conn)


# ── a cut load ───────────────────────────────────────────────────────────────

def record_load(key: str, version: str, sums, held: int, paths) -> None:
    """A load begins, under its lock, and says so: what is found at `key`
    where none runs is a load that was cut. Not one whose archives, `paths`,
    another process's load took while this one waited for the lock: nothing
    could finish it."""
    from db_pool import db_execute
    for path in paths:
        if not os.path.exists(path):
            raise RuntimeError(f"dump not found: {path}")
    db_execute("INSERT INTO user_settings (key, value) VALUES (%(k)s, %(v)s::jsonb) "
               "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
               {"k": key, "v": json.dumps({"version": version, "sha256": sums, "held": held})})


def remove_files(folder: str, pattern: str) -> int:
    """The files of bytes_of, removed; the bytes they had."""
    freed = bytes_of(folder, pattern)
    for path in glob.glob(os.path.join(glob.escape(folder), pattern)):
        Path(path).unlink(missing_ok=True)
    return freed


def begun_with(held: int, loaded: bool, cut: Optional[Dict]) -> int:
    """The bytes a load's tables took as it began: `held`, what they take
    now, unless `cut`, the record of one that has not ended, names another.
    What they grew by since is that load's own. A record of 0.3.20 or 0.3.21
    does not say: an update found them about as large, a first load empty."""
    if cut is None:
        return held
    return cut.get("held", held if loaded else 0)


def drop_working(lock_key: int, tables, parked=()) -> None:
    """The working tables a cut load left, and the files it had `parked`,
    gone before the disk is asked for the next: gigabytes no page shows. Not
    while a load runs in another process, whose they are then: its lock,
    `lock_key`, is asked for as the readers of the tables hold it, shared, and
    never waited for. A pg_dump by hand reads these tables too: the wait for
    it ends with the node, as a change of place's does."""
    from db_pool import ends_with_node, get_conn
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock_shared(%s)", (lock_key,))
            if not cur.fetchone()[0]:
                return
        try:
            for path in parked:
                Path(path).unlink(missing_ok=True)
            left = table_stats(tables)
            if left:
                with ends_with_node(conn), conn.cursor() as cur:
                    cur.execute("DROP TABLE IF EXISTS " + ", ".join(left))
                logger.warning("dropped what a load that was cut left: %s (%.1f GB)", ", ".join(sorted(left)),
                               sum(t["bytes"] for t in left.values()) / 1e9)
        finally:
            unlock_all(conn)


def standing(tables) -> list:
    """Which of `tables` there are. By the catalog alone: a size is asked of
    the table, and waits for whoever has it to himself or stands in line to."""
    from db_pool import db_query
    return [r["relname"] for r in db_query(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = ANY(%(t)s)", {"t": list(tables)})]


def table_stats(tables) -> Dict[str, Dict[str, int]]:
    """{relname: {est_rows, bytes}} from reltuples + pg_total_relation_size —
    no count(*) scans; exact right after the loaders' ANALYZE. 0 bytes for a
    table a load replaces at that moment: its size is NULL."""
    from db_pool import db_query
    rows = db_query("""
        SELECT c.relname,
               GREATEST(c.reltuples, 0)::bigint AS est_rows,
               coalesce(pg_total_relation_size(c.oid), 0) AS bytes
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = ANY(%(t)s)
    """, {"t": list(tables)})
    return {r["relname"]: {"est_rows": int(r["est_rows"]), "bytes": int(r["bytes"])}
            for r in rows}
