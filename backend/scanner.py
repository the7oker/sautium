"""
Music library scanner for extracting metadata from audio files.

Creates canonical entities (Artist, Track, Album) with deterministic UUIDs
and physical entities (AlbumVariant, MediaFile) per file on disk.
"""

import json
import logging
import os
import re
import sys
import threading
import time
import zlib
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import (Any, Callable, Collection, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence,
                    Set, Tuple)
from uuid import uuid4

import mutagen
from mutagen.apev2 import APEBinaryValue, APETextValue, APEv2, error as APETagError
from mutagen.flac import FLAC
from mutagen.id3 import ID3, BitPaddedInt
from mutagen.mp4 import MP4Tags
from mutagen import MutagenError
from sqlalchemy import text
from sqlalchemy.orm import Session
from tqdm import tqdm

import library_counts
from config import settings
from desktop.machine_tier import usable_cores
from models import (
    Artist, Album, Track, TrackArtist, AlbumArtist,
    AlbumVariant, MediaFile, HqpLibraryFile, Genre,
)
from database import get_db_context
from db_pool import db_execute, db_query, db_query_one, get_conn, id_batches
from sql_queries import ARTIST_UNCREDITED
from uuid_utils import artist_uuid, track_uuid, album_uuid, genre_uuid, normalize, is_lossless as check_lossless
from desktop.p2p import material
import covers
import file_stat
import folder_pictures
import left_out
import not_analysed
import provenance
from album_identity import (LOOSE, LOOSE_NAME, assign_dir_albums, dir_disc, disc_names, folder_title, group_key,
                            shared_title, tag_left)
from canon.identity import ORPHAN_TRACK_SQL, elect_analysis_source, keep_marks
from canon.occurrence import batch_places, copy_root, places_of, settle_copies
from credits import derive_composers, derive_featured, derive_left, lock_credits, split_names
from provenance import ANALYSIS_KINDS, relink_returned_files
from system_folders import is_system_folder, lies_in_one
from wavpack import WavPack
import cue_sheet

logger = logging.getLogger(__name__)

# Genre is album-grain: each imported media file adds +1 to its album's count
# for every distinct genre in its file tag. A file is imported at most once
# (skip_existing + the (file_path, cue_start_seconds) UNIQUE) and the whole
# file's writes share one savepoint, so this never double-counts on re-scan.
_ALBUM_GENRE_UPSERT = text("""
    INSERT INTO album_genres (album_id, genre_id, source, count)
    VALUES (:album_id, :genre_id, 'filetag', 1)
    ON CONFLICT (album_id, genre_id, source)
    DO UPDATE SET count = album_genres.count + 1
""")

# Supported audio extensions
AUDIO_EXTENSIONS = {'.flac', '.fla', '.ape', '.wav', '.aiff', '.aif', '.wv', '.tta', '.dsf', '.dff', '.mp3', '.ogg', '.m4a'}


def audio_format(suffix: str) -> str:
    """A file's format as the catalogue names it (audio_file_format), by its
    suffix: `.aif` and `.fla` are short spellings of `.aiff` and `.flac`."""
    name = suffix.lstrip(".").upper()
    return {"AIF": "AIFF", "FLA": "FLAC"}.get(name, name)


def not_flac(path: str) -> bool:
    """Whether a `.fla` is something else, a Flash project first of all: the
    suffix alone names no format here, FLAC's own mark does, behind an ID3v2
    some old tool wrote before it. A file that cannot be opened now, or is cut
    off before the mark, is not judged: it stays a file of the library, and
    its read says what is wrong."""
    try:
        with open(path, "rb") as f:
            head = f.read(10)
            if head[:3] == b"ID3":
                f.seek(10 + BitPaddedInt(head[6:10]))
                head = f.read(4)
    except OSError:
        return False
    return len(head) >= 4 and head[:4] != b"fLaC"


def is_audio(path: Path) -> bool:
    """Whether a file is one the scan takes, by its name and, where that is no
    word of what it holds, by its content (a link out of the library is not
    opened for it)."""
    suffix = path.suffix.lower()
    return suffix in AUDIO_EXTENSIONS and (
        suffix != ".fla" or link_admitted(str(path)) and not not_flac(str(path)))


def hidden_name(name: str) -> bool:
    """A name that is never music, whatever its extension: the AppleDouble
    file macOS leaves beside every file it writes to a FAT or exFAT disk
    (`._Track.flac` — resource-fork bytes under an audio extension, tried and
    failed as audio at every scan before this rule). The walk, the picker's
    count and the folder watcher share it."""
    return name.startswith("._")


def link_admitted(path: str) -> bool:
    """Whether a link to a file is followed. Everywhere but on a node that
    reads its music under roots (library_root): there a link that resolves
    outside them is left where it lies — on a disk a stranger made, a name
    ending in .flac may point at any file the node can read."""
    import library_root
    return not library_root.picks() or library_root.within(path) is not None


def scope_admitted(scope: str, folders: Optional[Sequence[str]] = None) -> Optional[str]:
    """The folder of the library (one of `folders`, every folder by default)
    a scan's scope lies in — a stored path, as media_files spells it — when
    it names a folder inside one: no `..` on its way anywhere, no folder the
    disk keeps for itself (system_folders), and — on a node that reads its
    music under roots — no link that leaves them. None
    otherwise. The walk judges the entries inside a scope (link_admitted);
    this judges the scope's own folder, which a request names."""
    import library_root
    scope = scope.replace("\\", "/")
    if ".." in scope.split("/"):
        return None
    scope = library_root._norm(scope)
    folder = library_root.folder_of(scope, folders)
    if folder is None or lies_in_one(scope, folder):
        return None
    if library_root.picks() and library_root.within(settings.translate_to_local_path(scope)) is None:
        return None
    return folder


# What a refused scan says, by the way the node is given its music folder —
# what brings the folder back differs with it. Under roots (library_root:
# the owner picks the folder under folders bound `rslave`) a disk put back
# is seen as it arrives, and the wake scans it. A Docker node whose folder
# is its .env line's bind sees what was there when its container started:
# a drive reconnected under it stays invisible until the restart
# (PI-NODE-2D-DESIGN §9.2). A launcher reads the folder itself.
UNREACHABLE = {
    "pick": ("The music folder is not connected, so nothing was scanned. "
             "Connect its disk — Sautium scans it by itself."),
    "setup": ("The music folder is empty or not mounted, so nothing was scanned. "
              "Reconnect it and restart Sautium: this node sees a disk only as it "
              "was at its start."),
    "launcher": ("The music folder is empty or not connected, so nothing was scanned. "
                 "Reconnect it and scan again."),
}


# A folder that is there and that the system does not let this node read: a
# folder of another account, a share with rights of its own, macOS' refused
# permission. Nothing is reconnected there, so the sentence is its own.
NOT_ALLOWED = ("The system does not let Sautium read the music folder ({reason}), so nothing was scanned. "
               "Allow it to read the folder, then scan again.")


def unreachable_words(refused: str = "") -> str:
    """A refused scan's sentence on this node: UNREACHABLE, or NOT_ALLOWED
    with the system's word."""
    if refused:
        return NOT_ALLOWED.format(reason=refused)
    import library_root
    from claude_code import is_launcher_mode
    return UNREACHABLE["pick" if library_root.picks()
                       else "launcher" if is_launcher_mode() else "setup"]


# A removal refused because the folder its files lie in does not answer —
# the Away rows' Remove, the yes of a removal's question, the removal itself:
# a removal's own sentence, not a scan's (the owner, FOLDER-AWAY-1 Q5)
REMOVAL_UNREACHABLE = "The folder is not connected, so nothing was removed. Connect it, then remove them."
REMOVAL_NOT_ALLOWED = ("The system does not let Sautium read the folder ({reason}), so nothing was removed. "
                       "Allow it to read the folder, then remove them.")


def removal_words(refused: str = "") -> str:
    return REMOVAL_NOT_ALLOWED.format(reason=refused) if refused else REMOVAL_UNREACHABLE


# Each folder of the library has its state, two ways (LIBRARY-FOLDERS-1: a
# look per folder; before it, one music folder): the last answer recorded
# (looks and observations, ordered by when they started) — what gone_prefixes
# reads, and a change of it is the queue's event (playback.manager.
# reach_changed) — and what the notices were last given. The notices derive on
# every wake of every stream, so they share one look per folder, run by that
# folder's worker thread, and wait for them a few seconds at most — a look that
# takes longer reads as a dead mount; a dead mount stalls its own folder's look,
# never another's. Their look never wakes the channel: on a share that flaps it
# would wake itself without end, so a change only a request's derivation saw
# reaches the tabs already open with the next wake. Producers do wake it, when
# their answer differs from what the notices show: a scan's refusal, the prune,
# Library opened, a library file served or found missing, the folder watcher's
# loss, the first file of a new queue missing, the mount table's change. And a
# look the readers gave up on wakes them if the folder answered after all: a
# disk spinning up is not a dead mount.
LOOK_PATIENCE_S = 3.0


class _Look:
    """One folder's state and its worker (the comment above)."""

    def __init__(self, path: str):
        self.path = path
        self.cond = threading.Condition()
        self.unreachable = False
        self.refused = ""             # the system's word, of a folder it does not let us read
        self.shown = (False, "")      # (unreachable, refused), as the notices last had them
        self.ticket = 0
        self.recorded = 0             # the ticket the recorded answer is from
        self.wanted = False           # the worker's queue of one,
        self.wakes_wanted = False     # asked for by a producer
        self.looking = False          # the worker's look under way:
        self.look_ticket = 0          #   its ticket,
        self.look_started = 0.0       #   its start (monotonic),
        self.look_wakes = False       #   a producer's,
        self.given_up = False         #   a reader read "unreachable" rather than wait longer
        self.done = 0
        self.dropped = False          # the folder left the library: its worker ends
        self.worker: Optional[threading.Thread] = None


_looks: Dict[str, "_Look"] = {}
_looks_lock = threading.Lock()


def _look_of(path: str) -> "_Look":
    with _looks_lock:
        look = _looks.get(path)
        if look is None:
            look = _looks[path] = _Look(path)
        return look


def drop_look(path: str) -> None:
    """A folder left the library (forgotten): its state goes with it — a
    folder that did not answer no longer narrows what opens."""
    with _looks_lock:
        look = _looks.pop(path, None)
    if look is None:
        return
    with look.cond:
        look.dropped = True
        look.cond.notify_all()
    if look.unreachable:
        _reach_moved()


def _holds(path: str) -> bool:
    """Whether the catalogue holds a file under the folder: what tells a
    folder that lost its music from one with nothing in it yet."""
    return bool(db_query_one("SELECT EXISTS (SELECT 1 FROM media_files WHERE starts_with(file_path, %s)) AS x",
                             (path.rstrip("/") + "/",))["x"])


def _answer(path: str) -> Tuple[bool, Optional[OSError]]:
    """The look itself, whether the folder is unreachable and the system's
    reason: the folder is not there (a disk pulled, its mount point gone with
    it; a folder removed), it is there and may not be read (_refusal), or it
    is there and holds nothing while the catalogue knows files under it — a
    drvfs mount that dropped under a running node, a Docker bind that came up
    on an empty directory. A walk over such a folder finds nothing and reads
    as a scan, or as every file deleted. An empty folder the catalogue holds
    nothing of is a folder with nothing in it yet."""
    try:
        with os.scandir(settings.translate_to_local_path(path)) as it:
            empty = next(it, None) is None
    except OSError as e:
        return True, e
    return empty and _holds(path), None


def _refusal(reason: Optional[OSError]) -> str:
    """The system's word where it keeps this node from a folder that is
    there, "" for any other reason: such a folder is never "reconnected".
    Windows says a share's wrong password by a number of its own, which
    Python gives no class."""
    ERROR_LOGON_FAILURE = 1326
    if isinstance(reason, PermissionError) or getattr(reason, "winerror", None) == ERROR_LOGON_FAILURE:
        return reason.strerror
    return ""


def _next_ticket(look: "_Look") -> int:
    with look.cond:
        look.ticket += 1
        return look.ticket


def _reach_moved() -> None:
    # What opens here changed (gone_prefixes): the queue reads its slots'
    # ways in again — in a process that holds one, off this thread — and the
    # Library's folder list is drawn again
    playback = sys.modules.get("playback.manager")
    if playback is not None:
        threading.Thread(target=playback.reach_changed, daemon=True, name="queue-reach").start()
    router = sys.modules.get("routers.settings")
    if router is not None:
        router.notify_library_subscribers()


def _record(look: "_Look", unreachable: bool, ticket: int, wake: bool, reason: Optional[OSError] = None) -> None:
    refused = _refusal(reason)
    with look.cond:
        if ticket < look.recorded:
            return
        look.recorded = ticket
        back = look.unreachable and not unreachable
        moved = (look.unreachable, look.refused) != (unreachable, refused)
        look.unreachable, look.refused = unreachable, refused
        wake = wake and (unreachable, refused) != look.shown
        if wake:
            look.shown = (unreachable, refused)
    if moved and unreachable:
        logger.warning("Music folder %s does not answer: %s", look.path,
                       reason or "it is empty, and the library holds files under it")
    if wake:
        db_execute("NOTIFY sautium_notices")
    if back:
        # The folder answers again: a watch it lost is placed again
        import library_watch
        threading.Thread(target=library_watch.folder_back, args=(look.path,), daemon=True,
                         name="library-watch-rearm").start()
    if moved:
        _reach_moved()


def folder_unreachable(path: str, wake: bool = True) -> bool:
    """A look at one folder, taken where it is called (a scan's refusal,
    the prune): its answer is recorded unless a look that started later
    recorded first, and `wake` wakes the notices when it differs from what
    they show."""
    look = _look_of(path)
    ticket = _next_ticket(look)          # ordered by when it started, not when it ended
    answer, reason = _answer(path)
    _record(look, answer, ticket, wake, reason)
    return answer


def folder_refused(path: str) -> str:
    """The system's word where the last look found the folder there and not
    to be read; "" for a folder that answers, or is not connected."""
    return _look_of(path).refused


def look_all(wake: bool = True) -> Dict[str, bool]:
    """A look at every folder of the library: {path: unreachable}."""
    import library_root
    return {path: folder_unreachable(path, wake) for path in library_root.paths()}


def folder_of(local_path: str) -> Optional[str]:
    """The folder of the library a file, by the path this process opens it
    at, lies in: only such a file speaks for its folder — a row of no folder
    (one forgotten since) served or found missing says nothing of any."""
    import library_root
    return library_root.folder_of(settings.translate_to_host_path(str(local_path)).replace("\\", "/"))


def folder_seen(path: str, unreachable: bool) -> None:
    """A producer's observation that needs no look (a library file served:
    its folder answers), recorded like a look that started now."""
    look = _look_of(path)
    _record(look, unreachable, _next_ticket(look), wake=True)


def gone_prefixes() -> List[str]:
    """The stored-path prefixes (as media_files.file_path spells them) of
    the folders this node knows unreachable now — one entry a folder. A
    file under one opens nowhere here (sql_queries.HERE): it is no way in
    for a queue slot, and its album says so.

    The list is this process's recorded observation (_record), never a look
    at the disk — a reader on the play path does not wait on a dead mount —
    and never stored: it is made again at each start, by a look taken
    before the first queue is read (PlaybackManager.init_from_settings),
    and kept by the events that record each folder's state after it."""
    with _looks_lock:
        looks = list(_looks.values())
    return sorted(look.path.rstrip("/") + "/" for look in looks if look.unreachable)


def refused_prefixes() -> Dict[str, str]:
    """Of gone_prefixes(), those of the folders that are there and that the
    system does not let this node read, each with its word (folder_refused)."""
    with _looks_lock:
        looks = list(_looks.values())
    return {look.path.rstrip("/") + "/": look.refused for look in looks if look.unreachable and look.refused}


def check_folder(path: Optional[str] = None, wait: bool = False) -> None:
    """A producer's look (Library opened, a library file found missing, the
    folder watcher's loss): the folder's worker — every folder's, with no
    `path` — looks and wakes the notices if the answer differs from what
    they show. Nobody waits for it but the play path (`wait`): the file a
    new queue starts with is missing, and what opens instead is read once
    its folder has answered — waited for no longer than LOOK_PATIENCE_S; a
    slower answer is recorded when it comes, and that record is the queue's
    event."""
    import library_root
    for folder in ([path] if path is not None else library_root.paths()):
        look = _look_of(folder)
        _ensure_worker(look)
        with look.cond:
            look.wanted = look.wakes_wanted = True
            look.cond.notify_all()
            if wait:
                # a look under way began before this miss: the one after it
                after = look.done + (1 if look.looking else 0)
                look.cond.wait_for(lambda: look.done > after or look.dropped, timeout=LOOK_PATIENCE_S)


def folders_unreachable_now() -> Dict[str, bool]:
    """Each folder's state for the notices: they share the workers' looks
    and wait for them no longer than LOOK_PATIENCE_S from their start — all
    at once, so one bound covers every folder. A look that takes longer
    reads as a dead mount, unless a word newer than it says the folder
    answers (a library file served)."""
    import library_root
    looks = [_look_of(path) for path in library_root.paths()]
    asked = []
    for look in looks:
        _ensure_worker(look)
        with look.cond:
            if not look.looking and not look.wanted:
                look.wanted = True
                look.cond.notify_all()
            asked.append((look, look.done, look.look_started if look.looking else time.monotonic()))
    answers = {}
    for look, done, started in asked:
        with look.cond:
            remaining = started + LOOK_PATIENCE_S - time.monotonic()
            if look.dropped:
                answer = False      # it left the library meanwhile: nothing of it to say
            elif remaining > 0 and look.cond.wait_for(lambda: look.done != done or look.dropped, timeout=remaining):
                answer = look.unreachable and not look.dropped
            elif look.recorded > look.look_ticket:
                answer = look.unreachable
            else:
                look.given_up = True
                answer = True
            look.shown = (answer, look.refused if answer else "")
        answers[look.path] = answer
    return answers


def _ensure_worker(look: "_Look") -> None:
    with look.cond:
        if look.dropped:
            return              # the folder left the library: nobody looks for it again
        if look.worker is None or not look.worker.is_alive():
            look.worker = threading.Thread(target=_look_worker, args=(look,), daemon=True,
                                           name="music-folder-look")
            look.worker.start()


def _look_worker(look: "_Look") -> None:
    while True:
        with look.cond:
            look.cond.wait_for(lambda: look.wanted or look.dropped)
            if look.dropped:
                return
            look.wanted = False
            look.look_wakes, look.wakes_wanted = look.wakes_wanted, False
            look.given_up = False
            look.ticket += 1
            look.looking, look.look_ticket, look.look_started = True, look.ticket, time.monotonic()
        try:
            answer, reason = _answer(look.path)
            _record(look, answer, look.look_ticket, wake=False, reason=reason)
        except Exception as e:
            logger.error(f"Music folder look failed: {e}", exc_info=True)
            answer = None
        with look.cond:
            wake = (answer is not None and look.recorded == look.look_ticket
                    and (answer, look.refused) != look.shown
                    and (look.look_wakes or (look.given_up and not answer)))
            if wake:
                look.shown = (answer, look.refused)
            look.looking = False
            look.done += 1
            look.cond.notify_all()
        if wake:
            db_execute("NOTIFY sautium_notices")


class LibraryUnreachable(RuntimeError):
    """A scan refused: no folder of its scope answers (folder_unreachable).
    An expected condition, not a failure of the scan. `refused`: the system's
    word where it keeps this node from one of them."""

    def __init__(self, refused: str = ""):
        super().__init__(unreachable_words(refused))
        self.refused = refused


def refuse_if_unreachable(folders: Optional[Sequence[str]] = None) -> List[str]:
    """Every scan's refusal, whoever starts it (the Library button, the
    launcher, cli.py, a walk that came back empty): of `folders` (every
    folder of the library by default) those that answer now — refused only
    when none does. Its looks wake the notices when an answer changed, so
    every open tab learns."""
    import library_root
    folders = list(library_root.paths() if folders is None else folders)
    answering = [path for path in folders if not folder_unreachable(path)]
    if folders and not answering:
        raise LibraryUnreachable(next(filter(None, map(folder_refused, folders)), ""))
    return answering


@dataclass(frozen=True)
class FileSink:
    """Where an import run's file rows land. Local files become media_files
    under variants located here; an HQPlayer's library (hqp_library.sync)
    becomes hqp_library_files under variants located at that endpoint. The
    canonical entities are the same either way, so a copy at the HQPlayer
    lands on the tracks a local scan minted — one album, one more variant."""
    location: str = "local"
    hqp_endpoint_id: Optional[int] = None

    @property
    def files_table(self) -> str:
        return "media_files" if self.location == "local" else "hqp_library_files"


LOCAL_FILES = FileSink()


def _own_assignment(album: Optional[str], title: Optional[str], album_artist: Optional[str],
                    artist: Optional[str]) -> Tuple[str, str]:
    """A file's album as its own tags name it: the album tag, else the title
    (a single); the album artist, else the track artist."""
    return (album or title), (album_artist or artist)


# A copy's album the canon bound to a release on the files' own evidence —
# the cascade's group (a loose copy it lifted too), the positional tier's, the
# person's: the folder rule's input (album_identity.assign_dir_albums'
# `bound`). Neither the AI canon's judgment nor the group a minted tracklist
# holds (no confidence) is such a verdict (SINGLES-1 §9). `{al}` aliases albums.
CANON_BOUND = ("(NOT {al}.loose AND {al}.musicbrainz_id IS NOT NULL"
               " AND {al}.mb_match_confidence IN ('overlap_verified', 'positional', 'user'))")


def bound_files(dirs: List[str], sink: FileSink) -> Dict[str, Dict[str, Tuple[str, str]]]:
    """Per folder, its files that sit in a copy whose album the canon bound
    (CANON_BOUND), each with that copy's raw group: the verdict is on the
    copy, so a copy an older scan credited otherwise than the rule now
    would is still the one the canon bound."""
    local = sink.location == "local"
    path_col = "file_path" if local else "hqp_path"
    out: Dict[str, Dict[str, Tuple[str, str]]] = defaultdict(dict)
    for part in id_batches(list(dirs)):
        for r in db_query(f"""
            SELECT av.directory_path AS d, av.raw_title, av.raw_artist, f.{path_col} AS path
              FROM album_variants av JOIN albums al ON al.id = av.album_id
              JOIN {sink.files_table} f ON f.album_variant_id = av.id
             WHERE av.directory_path = ANY(%(d)s)
               AND av.hqp_endpoint_id IS NOT DISTINCT FROM %(e)s
               AND av.raw_title IS NOT NULL AND av.raw_artist IS NOT NULL
               AND {CANON_BOUND.format(al='al')}""", {"d": part, "e": sink.hqp_endpoint_id}):
            out[r["d"]][r["path"]] = (r["raw_title"], r["raw_artist"])
    return out


# What the folder rule reads of the canon (bound_files) and the lift that
# changes it (canon.content._lift), serialised by copy: an import reads the
# verdict on a folder's copies, then writes what it decided in transactions of
# its own, while a lift moves a copy and writes the verdict in one — between
# the two, the import's new file of a copy just lifted would land in the
# loose tracks it left. A stripe of the two-key advisory space per copy root,
# FOLDER_STRIPES of them per sink: an importer holds its folders' from its
# first classification to its last write, a lift its copy's for its
# transaction. One per folder would be thousands held through a first scan's
# import, against the server's shared lock table (B-447); on a stripe, two
# folders that share it wait for each other, never longer than an import.
FOLDER_LOCK_CLASS = 0x666C6472   # "fldr"
FOLDER_STRIPES = 256


def folder_stripe(sink: FileSink, directory_path: str) -> int:
    """The stripe, under FOLDER_LOCK_CLASS, that a copy's import and its lift
    take: its root (canon.occurrence.copy_root, a disc folder's parent — its
    siblings are one copy) on one of FOLDER_STRIPES, in its sink's own range:
    a local scan and an HQPlayer library's sync hold no copy in common, and
    never wait for each other."""
    root = copy_root(directory_path).encode()
    return (sink.hqp_endpoint_id or 0) * FOLDER_STRIPES + zlib.crc32(root) % FOLDER_STRIPES


@contextmanager
def folder_stripes(sink: FileSink, dirs: Iterable[str]) -> Iterator[None]:
    """The block holds the stripes of `dirs`' copies (folder_stripe): session
    locks on a pooled connection of their own, held across the commits of
    the block's sessions, and released on every way out of it, a failure's
    too. All are taken before the block starts, in ascending order, and none
    after: an importer waiting for a stripe holds only lower ones, and the
    one holding it waits for none of those, so two importers can never wait
    for each other."""
    keys = sorted({folder_stripe(sink, d) for d in dirs})
    if not keys:
        yield
        return
    with get_conn() as conn:
        try:
            with conn.cursor() as cur:
                for key in keys:
                    cur.execute("SELECT pg_advisory_lock(%s, %s)", (FOLDER_LOCK_CLASS, key))
            yield
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock_all()")


def _classify_dirs(entries, sink: FileSink, missed: Callable[[str], bool] = lambda path: False):
    """How each directory's files map to albums (album_identity.
    assign_dir_albums), over the WHOLE folder: this batch's files and the
    rows its folders already hold. ``entries`` = ``(dir_path, metadata)``
    pairs, the directory in DB form (the variant key).

    Returns ``(batch, existing)``:
    - ``batch``: ``{file_path: (album_title, album_artist, track_override,
      disc_override)}`` for this batch's files — a box set or singles
      collection is one album per release group, a mix or a loose per-track
      dump one folder album; a plain single album is each file's own tags.
      A ``None`` track/disc override keeps the file's own value;
    - ``existing``: ``{file id: (album_title, album_artist)}`` for the rows of
      the same folders that are not in the batch — what the folder now makes
      of them. A folder's shape can change as its files arrive (a compilation
      whose first file alone read as its artist's album), so the scan moves a
      row whose assignment changed (LIBRARY-WATCH-DESIGN §3.4 b).

    Cue slices take their sheet's album and are left out: the sheet is the
    album authority for its image, and the renumber-fold is keyed by path.
    The canon's verdict on the folders' copies (bound_files) is the rule's
    input: an artist's loose tracks leave a copy it bound alone. A file that
    is away, or that this very scan's walk ``missed`` (marked only once the
    scan is over), says nothing of its folder's shape: the tags put right and
    the files renamed at once, an album of one artist was a compilation of the
    old credit and the new, called by its folder. It goes where its copy goes
    (_with_the_gone)."""
    by_dir = defaultdict(list)
    batch: Dict[str, Tuple] = {}
    for dir_path, md in entries:
        title, credit = _own_assignment(md.get("album"), md.get("title"),
                                        md.get("album_artist"), md.get("artist"))
        batch[md.get("file_path")] = (title, credit, None, None)
        if md.get("cue_start_seconds") is not None:
            continue
        by_dir[dir_path].append(md)
    existing_rows = defaultdict(list)
    bound = bound_files(by_dir, sink) if by_dir else {}
    if by_dir:
        local = sink.location == "local"
        path_col = "file_path" if local else "hqp_path"
        cue_filter = "AND f.cue_start_seconds IS NULL" if local else ""
        gone_col = "COALESCE(f.absent_since, av.absent_since)" if local else "NULL::timestamptz"
        came_col = "f.created_at" if local else "NULL::timestamptz"
        # a folder's rows are its own: the folders a part at a time
        # (db_pool.ID_BATCH, MEM-BOUND-1)
        for part in id_batches(list(by_dir)):
            for r in db_query(f"""
                SELECT f.id, av.directory_path AS d, f.raw_album, f.disc_number, f.track_number,
                       f.raw_album_artist, f.raw_artist, f.raw_track_name, f.{path_col} AS file_path,
                       av.id AS copy, av.raw_title AS of_title, av.raw_artist AS of_artist,
                       f.duration_seconds::float8 AS seconds,
                       extract(epoch FROM {gone_col})::float8 AS gone, extract(epoch FROM {came_col})::float8 AS came
                FROM album_variants av JOIN {sink.files_table} f ON f.album_variant_id = av.id
                WHERE av.directory_path = ANY(%(d)s)
                  AND av.hqp_endpoint_id IS NOT DISTINCT FROM %(e)s {cue_filter}
            """, {"d": part, "e": sink.hqp_endpoint_id}):
                existing_rows[r["d"]].append(r)
    existing: Dict[int, Tuple[str, str]] = {}
    for hd, mds in by_dir.items():
        batch_paths = {md.get("file_path") for md in mds}
        gone, others = [], []
        for e in existing_rows[hd]:
            if e["file_path"] not in batch_paths:
                (gone if e["gone"] or missed(e["file_path"]) else others).append(e)
        files = [{"album": md.get("album"), "disc": md.get("disc_number"),
                  "track": md.get("track_number"),
                  "artist_key": md.get("album_artist") or md.get("artist"),
                  "artist": md.get("artist"), "path": md.get("file_path")} for md in mds]
        files += [{"album": e["raw_album"], "disc": e["disc_number"],
                   "track": e["track_number"],
                   "artist_key": e["raw_album_artist"] or e["raw_artist"],
                   "artist": e["raw_artist"], "path": e["file_path"]} for e in others]
        assignment = assign_dir_albums(hd, files, bound.get(hd))
        for e in others:
            if assignment is None:
                existing[e["id"]] = _own_assignment(e["raw_album"], e["raw_track_name"],
                                                    e["raw_album_artist"], e["raw_artist"])
            else:
                existing[e["id"]] = assignment[e["file_path"]][:2]
        if assignment is not None:
            for p in batch_paths:
                batch[p] = assignment[p]
        if gone:
            held = {e["file_path"]: e for e in existing_rows[hd]}
            existing.update(_with_the_gone(gone, [(e, existing[e["id"]]) for e in others] + [
                ({"copy": None, "came": None, **held.get(md.get("file_path"), {}),
                  "raw_track_name": md.get("title"), "seconds": md.get("duration_seconds"),
                  "disc_number": disc or md.get("disc_number"), "track_number": track or md.get("track_number")},
                 (title, credit))
                for md in mds for title, credit, track, disc in (batch[md.get("file_path")],)]))
    return batch, existing


# One or two songs at their places, as long: a compilation has them as well, and
# the album of the single they were
_MORE_THAN_A_SINGLE = 3


def _with_the_gone(gone: Sequence[dict], here: Sequence[Tuple[dict, Tuple[str, str]]]) -> Dict[int, Tuple[str, str]]:
    """Of a folder's files that are ``gone``, those whose copy leaves its album
    for another of the folder's, {file id: that album (title, credit)}: they go
    with it, so the copy goes whole, and with it the evening, the rating and
    the "Not this one" of its album. Left behind they held the old card, and
    at their removal all of that went with it, the songs there still.
    ``here``: the folder's files that are here, each with the album the folder
    makes of it.

    A copy leaves where no file of the folder is its album's any more, and it
    goes where its songs are: its files that are here, and those that came in
    the place of its gone ones (canon.card_names.in_its_place, by their titles
    too where the copy is a single). That is half of the copy at least, and
    more than a song or two of an album that has others. One whose songs are
    nowhere here stays as it is."""
    from canon.card_names import Song, in_its_place
    now = time.time()

    def song(e: dict) -> Song:
        return Song(e["disc_number"] or 1, e["track_number"], normalize(e["raw_track_name"] or ""),
                    float(e["seconds"] or 0), None, gone=e.get("gone") or now, came=e["came"] or now)
    albums: Dict[Tuple[str, str], Tuple[str, str]] = {}
    holds: Counter = Counter()
    kept: Dict[int, Counter] = defaultdict(Counter)     # {copy: {album: its files here}}
    discs: Dict[Tuple[str, str], Dict[int, Dict[int, Song]]] = defaultdict(lambda: defaultdict(dict))
    for e, album in here:
        key = group_key(*album)
        albums.setdefault(key, album)
        holds[key] += 1
        kept[e["copy"]][key] += 1
        s = song(e)
        discs[key][s.disc][s.number] = s
    of: Dict[int, List[dict]] = defaultdict(list)
    for e in gone:
        of[e["copy"]].append(e)
    out: Dict[int, Tuple[str, str]] = {}
    for copy, rows in of.items():
        title, credit = rows[0]["of_title"], rows[0]["of_artist"]
        if title is None or credit is None or group_key(title, credit) in albums:
            continue
        whole = len(rows) + sum(kept[copy].values())
        lost: Dict[int, List[Song]] = defaultdict(list)
        for s in map(song, rows):
            lost[s.disc].append(s)

        def replaced(songs: List[Song], there: Dict[int, Song]) -> int:
            return sum(in_its_place(s, there) and (whole >= _MORE_THAN_A_SINGLE or s.title == there[s.number].title)
                       for s in songs)
        has = {key: kept[copy][key] + sum(max(replaced(songs, there) for there in its.values())
                                          for songs in lost.values()) for key, its in discs.items()}
        to = max(has, key=lambda key: (has[key], key))
        if 2 * has[to] >= whole and (has[to] >= _MORE_THAN_A_SINGLE or 2 * has[to] >= holds[to]):
            out.update((r["id"], albums[to]) for r in rows)
    return out


class _Albums:
    """Which album a file's assignment (title, credit) belongs to — the
    folder rule (LIBRARY-WATCH-DESIGN §3.4 a, §15.1). The folder, not the
    file, is the unit of album identity: a file joins the copy its folder
    already holds for its raw group (album_identity.group_key), wherever the
    canon has moved that copy's album since (an edition renamed or split, a
    twin folded); a file of a disc folder joins the album a sibling disc
    folder under the same parent holds for its group — a folder name of a
    disc's shape, or a disc number the sibling does not hold. Only when
    neither holds one is the album minted from the tags. Without it, a canon
    move of an album's first files sent the later ones to a new album row in
    the same folder, and the edition rules never folded the two halves."""

    def __init__(self, db: Session, sink: FileSink):
        self.db, self.sink = db, sink
        self._held: Dict[str, list] = {}
        # Copies on their way to their own group's album (move_albums'
        # `apart`): what they sit in now is not where the group lives
        self.apart: Set[int] = set()

    def _variants_in(self, dirs: List[str]) -> None:
        want = [d for d in dirs if d not in self._held]
        if not want:
            return
        for d in want:
            self._held[d] = []
        rows = self.db.execute(text(f"""
            SELECT av.id, av.album_id::text AS album_id, av.directory_path, av.raw_title,
                   av.raw_artist, count(f.id) AS files,
                   array_remove(array_agg(DISTINCT COALESCE(f.disc_number, 1)), NULL) AS discs
              FROM album_variants av LEFT JOIN {self.sink.files_table} f ON f.album_variant_id = av.id
             WHERE av.directory_path = ANY(:d)
               AND av.hqp_endpoint_id IS NOT DISTINCT FROM :e
             GROUP BY av.id"""), {"d": want, "e": self.sink.hqp_endpoint_id}).fetchall()
        for r in rows:
            self._held[r.directory_path].append(r)

    def _siblings(self, dir_path: str) -> List:
        parent = dir_path.rstrip("/").rpartition("/")[0]
        if not parent:
            return []
        key = "sib:" + parent
        if key not in self._held:
            rows = self.db.execute(text(f"""
                SELECT av.id, av.album_id::text AS album_id, av.directory_path, av.raw_title,
                       av.raw_artist, count(f.id) AS files,
                       array_remove(array_agg(DISTINCT COALESCE(f.disc_number, 1)), NULL) AS discs
                  FROM album_variants av LEFT JOIN {self.sink.files_table} f ON f.album_variant_id = av.id
                 WHERE starts_with(av.directory_path, :p)
                   AND av.hqp_endpoint_id IS NOT DISTINCT FROM :e
                 GROUP BY av.id"""), {"p": parent + "/", "e": self.sink.hqp_endpoint_id}).fetchall()
            self._held[key] = [r for r in rows if "/" not in r.directory_path[len(parent) + 1:]]
        return [r for r in self._held[key] if r.directory_path != dir_path]

    def forget(self, dir_path: str) -> None:
        """What the folder holds changed (a copy made or moved): read again."""
        self._held.pop(dir_path, None)
        parent = dir_path.rstrip("/").rpartition("/")[0]
        self._held.pop("sib:" + parent, None)

    def resolve(self, dir_path: str, title: str, credit: str, discs: Set[int],
                exclude_variant: Optional[int] = None) -> Tuple[str, bool]:
        """(album id, minted): the album of a copy this folder or a sibling
        disc folder holds for the group, else the one the tags mint. A
        sibling is a disc of the same album when a folder name says so, or
        when this folder's discs — `discs`, the files at hand, with every
        copy the folder already holds — share none with it: another edition
        beside it (one disc against a deluxe two) is no disc of it. An
        artist's loose group (album_identity.LOOSE) mints the artist's one
        album of loose tracks, whatever folder it sits in. A group whose tag
        names no album (the key "": "CD 1") is a sibling's disc by a folder
        name alone: two such tags with two disc numbers are no album."""
        key = group_key(title, credit)
        leaving = self.apart | {exclude_variant}
        self._variants_in([dir_path])
        here = [v for v in self._held[dir_path]
                if v.id not in leaving and v.raw_artist is not None
                and group_key(v.raw_title, v.raw_artist) == key]
        if here:
            return max(here, key=lambda v: (v.files, -v.id)).album_id, False
        folder_discs = set(discs or {1})
        for v in self._held[dir_path]:
            folder_discs.update(v.discs or [])
        for v in sorted(self._siblings(dir_path), key=lambda v: -v.files):
            if (v.id not in leaving and v.raw_artist is not None
                    and group_key(v.raw_title, v.raw_artist) == key
                    and (dir_disc(dir_path) or dir_disc(v.directory_path)
                         or key[0] and folder_discs.isdisjoint(v.discs or []))):
                return v.album_id, False
        return str(album_uuid(title, credit, loose=title == LOOSE)), True


def _ensure_album(db: Session, album_id: str, title: str, credit: str,
                  md: Optional[Dict[str, Any]] = None) -> None:
    """The album row a minted id names, with the credit it was minted under.
    An artist's loose tracks (`title` LOOSE) are called LOOSE_NAME, with no
    year, label or number of a release; a row of that id already here — a
    share's from before the kind travelled — takes the kind."""
    from canon.identity import _ensure_artist
    from transliterate import latinize
    if title == LOOSE:
        db.execute(text("""
            INSERT INTO albums (id, title, title_latin, loose) VALUES (:id, :t, :tl, TRUE)
            ON CONFLICT (id) DO UPDATE SET loose = TRUE, musicbrainz_id = NULL, mb_match_confidence = NULL
             WHERE NOT albums.loose"""),
            {"id": album_id, "t": LOOSE_NAME, "tl": latinize(LOOSE_NAME)})
    else:
        db.execute(text("""
            INSERT INTO albums (id, title, title_latin, release_year, label, catalog_number)
            VALUES (:id, :t, :tl, :y, :l, :c) ON CONFLICT (id) DO NOTHING"""),
            {"id": album_id, "t": title, "tl": latinize(title),
             "y": (md or {}).get("release_year"), "l": (md or {}).get("label"),
             "c": (md or {}).get("catalog_number")})
    artist = str(_ensure_artist(db, credit))
    db.execute(text("""INSERT INTO album_artists (album_id, artist_id, role)
                       VALUES (:a, :r, 'primary') ON CONFLICT DO NOTHING"""),
               {"a": album_id, "r": artist})


def _fill_albums(db: Session, rereads: List[Tuple[str, Dict[str, Any], Any]]) -> None:
    """What an album has none of — its year, its label, its catalogue number —
    from its files read again, its first that says one, as import_metadata
    gives them to an album it makes. A value that stands stays, whoever wrote
    it: another file, or MusicBrainz, whose year an album had before its files
    came. None for an artist's loose tracks, nor on a row whose author gave it
    with its group (AUTHORED_ELSEWHERE)."""
    from canon.identity import AUTHORED_ELSEWHERE
    said = [(row.id, md.get("release_year"), md.get("label"), md.get("catalog_number")) for _d, md, row in rereads
            if md.get("release_year") or md.get("label") or md.get("catalog_number")]
    for part in id_batches(said):
        ids, years, labels, numbers = map(list, zip(*part))
        db.execute(text(f"""
            WITH said AS (
                SELECT av.album_id,
                       (array_agg(s.year ORDER BY f.disc_number, f.track_number, f.id)
                            FILTER (WHERE s.year IS NOT NULL))[1] AS year,
                       (array_agg(s.label ORDER BY f.disc_number, f.track_number, f.id)
                            FILTER (WHERE s.label IS NOT NULL))[1] AS label,
                       (array_agg(s.number ORDER BY f.disc_number, f.track_number, f.id)
                            FILTER (WHERE s.number IS NOT NULL))[1] AS number
                  FROM unnest(CAST(:ids AS int[]), CAST(:years AS int[]), CAST(:labels AS text[]),
                              CAST(:numbers AS text[])) AS s(id, year, label, number)
                  JOIN media_files f ON f.id = s.id
                  JOIN album_variants av ON av.id = f.album_variant_id
                 GROUP BY av.album_id)
            UPDATE albums al SET release_year = COALESCE(al.release_year, s.year),
                                 label = COALESCE(al.label, s.label),
                                 catalog_number = COALESCE(al.catalog_number, s.number)
              FROM said s
             WHERE al.id = s.album_id AND NOT al.loose AND NOT {AUTHORED_ELSEWHERE.format(a="al")}
               AND (al.release_year IS NULL AND s.year IS NOT NULL OR al.label IS NULL AND s.label IS NOT NULL
                    OR al.catalog_number IS NULL AND s.number IS NOT NULL)"""),
                   {"ids": ids, "years": years, "labels": labels, "numbers": numbers})


def import_metadata(entries: List[Tuple[str, Dict[str, Any]]], *, sink: FileSink,
                    stats: Dict[str, int], progress_cb: Optional[callable] = None,
                    cancel_check: Optional[callable] = None,
                    entered_at: Optional[datetime] = None,
                    not_taken: Optional[Dict[str, str]] = None,
                    missed: Callable[[str], bool] = lambda path: False) -> None:
    """Phase 2 of a scan: canonical entities and file rows from extracted
    metadata. ``entries`` = ``(dir_path, metadata)`` — the directory in DB
    form (the variant key) and the metadata as extract_metadata returns it
    (an HQPlayer library entry is shaped the same way by hqp_library).
    Single-threaded with entity caches, one savepoint per file, a commit
    every 100 files; counts into ``stats`` (added, errors, unique_tracks).
    cancel_check stops after the current file, keeping what was committed.

    ``entered_at`` is the start of the round this import belongs to (a scan
    round, an HQPlayer library's sync): every copy the round makes carries
    that one instant (album_variants.entered_at), written at the copy's
    insert and never after. An import called on its own is a round of its
    own.

    ``not_taken``: filled with the path of each entry no row was made of and
    the reason (left_out). ``missed``: whether the walk this import follows
    did not find a file the library has (_classify_dirs).
    """
    not_taken = {} if not_taken is None else not_taken
    for key in ("added", "errors", "unique_tracks"):
        stats.setdefault(key, 0)
    entered_at = entered_at or datetime.now(timezone.utc)

    def _report(msg: str):
        if progress_cb:
            progress_cb(msg, stats)

    # Entity caches — populated on demand, survive across files.
    # Key = deterministic UUID (or (dir_path, album_id) for variants).
    caches: Dict[str, dict] = {
        "artist": {},
        "track": {},
        "album": {},
        "genre": {},
        "variant": {},
    }
    # Association caches — avoid repeated DB existence checks.
    assoc_ta: set = set()   # (track_id, artist_id, role)
    assoc_aa: set = set()   # (album_id, artist_id, role)
    seen_track_ids = set()
    # the tracks whose credits derive from the files of the batch committed
    # next: with the file rows, so no commit leaves a read file underived
    derive_due: Set[str] = set()
    copies: Set[int] = set()    # the copies this import put files in
    filled: Set[int] = set()    # those of the batch committed next: their albums are named with it
    local_albums: Dict[Any, bool] = {}   # album_id -> has a local variant (HQP sink only)
    # The folder → albums pre-pass over each whole folder (box sets,
    # singles, mixes); the moves it asks of rows already held are the
    # caller's (LibraryScanner.scan_and_import → move_albums).
    dir_albums, _existing = _classify_dirs(entries, sink, missed)
    batch_discs: Dict[str, Set[int]] = defaultdict(set)
    for dir_path, md in entries:
        ov = dir_albums.get(md.get("file_path"), (None, None, None, None))[3]
        batch_discs[dir_path].add(ov if ov is not None else (md.get("disc_number") or 1))
    # Two positions of one copy are two tracks (canon.occurrence): each file
    # is minted at its title's place among the batch's files of its copy;
    # settle_copies, at the end, puts right what the batch could not see.
    places = batch_places(entries, dir_albums)
    fresh: Set[tuple] = set()   # the file rows this import writes (settle_copies)

    with get_db_context() as db:
        lock_credits(db)
        albums = _Albums(db, sink)
        for dir_path, metadata in tqdm(entries, desc="Importing", unit="file"):
            if cancel_check and cancel_check():
                logger.info("Import cancelled by user")
                break
            file_path = metadata.get("file_path")
            try:
                # Validate required fields
                too_long = metadata.get("too_long") or ()
                if not metadata.get("title"):
                    logger.warning(f"Missing title for {file_path}, skipping")
                    stats["errors"] += 1
                    not_taken[file_path] = left_out.TOO_LONG if "title" in too_long else left_out.NO_TITLE
                    continue
                # Per-track artist owns the TRACK identity — compilation cuts
                # belong to their real artists, not 'Various Artists'; the
                # album_artist owns the ALBUM identity, so the compilation
                # still groups as one album (Album has no artist_id — both
                # credits coexist via track_artists/album_artists).
                track_artist_name = metadata.get("artist") or metadata.get("album_artist")
                if not track_artist_name:
                    logger.warning(f"Missing artist for {file_path}, skipping")
                    stats["errors"] += 1
                    not_taken[file_path] = (left_out.TOO_LONG if {"artist", "album_artist"} & set(too_long)
                                            else left_out.NO_ARTIST)
                    continue
                if not metadata.get("album"):
                    logger.info(f"No album tag, using title as album: {metadata['title']}")
                # The folder's assignment (box set / singles / mix folder →
                # per-group title + credit). The per-track artist is untouched,
                # so track identity stands. Cue slices keep their sheet's.
                album_title, album_artist_name, track_override, disc_override = \
                    dir_albums[file_path]
                disc_number = (disc_override if disc_override is not None
                               else metadata.get("disc_number", 1))
                # Collect cache entries created inside the savepoint;
                # only commit them to the long-lived caches after the
                # savepoint succeeds (rollback safety).
                pending_cache: List[Tuple[str, Any, Any]] = []
                savepoint = db.begin_nested()
                try:
                    # ── Artist (track credit) ──
                    a_uid = artist_uuid(track_artist_name)
                    if a_uid in caches["artist"]:
                        artist = caches["artist"][a_uid]
                    else:
                        artist = db.query(Artist).filter(Artist.id == a_uid).first()
                        if not artist:
                            artist = Artist(id=a_uid, name=track_artist_name)
                            db.add(artist)
                            db.flush()
                        pending_cache.append(("artist", a_uid, artist))
                    # ── Track ──
                    cue_start = metadata.get("cue_start_seconds")
                    occurrence = places.get(
                        (file_path, float(cue_start) if cue_start is not None else -1.0), 1)
                    t_uid = track_uuid(metadata["title"], track_artist_name, occurrence)
                    if t_uid in caches["track"]:
                        track = caches["track"][t_uid]
                    else:
                        track = db.query(Track).filter(Track.id == t_uid).first()
                        if not track:
                            track = Track(id=t_uid, title=metadata["title"], occurrence=occurrence)
                            db.add(track)
                            db.flush()
                        pending_cache.append(("track", t_uid, track))
                    # ── Album: the folder rule, else minted from the tags ──
                    vkey = (dir_path, group_key(album_title, album_artist_name))
                    if vkey in caches["variant"]:
                        variant = caches["variant"][vkey]
                        album = variant.album
                    else:
                        al_id, minted = albums.resolve(dir_path, album_title, album_artist_name,
                                                       batch_discs[dir_path])
                        if minted and album_title == LOOSE:
                            _ensure_album(db, al_id, album_title, album_artist_name)
                        album = db.query(Album).filter(Album.id == al_id).first()
                        if not album:
                            album = Album(
                                id=al_id,
                                title=album_title,
                                release_year=metadata.get("release_year"),
                                label=metadata.get("label"),
                                catalog_number=metadata.get("catalog_number"),
                            )
                            db.add(album)
                            db.flush()
                        if minted:
                            # The credit the id was minted from. A copy that
                            # joined an album keeps that album's credits: the
                            # canon may have renamed them.
                            aa_uid = artist_uuid(album_artist_name)
                            if aa_uid == a_uid:
                                album_artist = artist
                            elif aa_uid in caches["artist"]:
                                album_artist = caches["artist"][aa_uid]
                            else:
                                album_artist = db.query(Artist).filter(Artist.id == aa_uid).first()
                                if not album_artist:
                                    album_artist = Artist(id=aa_uid, name=album_artist_name)
                                    db.add(album_artist)
                                    db.flush()
                                pending_cache.append(("artist", aa_uid, album_artist))
                            aa_key = (album.id, album_artist.id, "primary")
                            if aa_key not in assoc_aa:
                                if not db.query(AlbumArtist).filter(
                                        AlbumArtist.album_id == album.id,
                                        AlbumArtist.artist_id == album_artist.id,
                                        AlbumArtist.role == "primary").first():
                                    db.add(AlbumArtist(album_id=album.id,
                                                       artist_id=album_artist.id, role="primary"))
                                assoc_aa.add(aa_key)
                        # ── Album variant: one physical copy per (dir, album)
                        # at the sink's location — a box set is several albums
                        # in one folder ──
                        variant = db.query(AlbumVariant).filter(
                            AlbumVariant.directory_path == dir_path,
                            AlbumVariant.album_id == album.id,
                            AlbumVariant.hqp_endpoint_id == sink.hqp_endpoint_id,
                        ).first()
                        if not variant:
                            variant = AlbumVariant(
                                album_id=album.id,
                                directory_path=dir_path,
                                raw_title=album_title,
                                raw_artist=album_artist_name,
                                sample_rate=metadata.get("sample_rate"),
                                bit_depth=metadata.get("bit_depth"),
                                is_lossless=metadata.get("is_lossless", True),
                                location=sink.location,
                                hqp_endpoint_id=sink.hqp_endpoint_id,
                                entered_at=entered_at,
                            )
                            db.add(variant)
                            db.flush()
                            albums.forget(dir_path)
                        elif variant.raw_artist is None:
                            variant.raw_artist = album_artist_name
                        pending_cache.append(("variant", vkey, variant))
                    # A file read here makes its copy present: the walk's own
                    # look (_mark_present) knows only the rows it had before.
                    if variant.absent_since is not None:
                        _elect_again(db, _copies_back(db, [variant.id]))
                        variant.absent_since = None
                    # ── Track-Artist association ──
                    ta_key = (track.id, artist.id, "primary")
                    if ta_key not in assoc_ta:
                        existing_ta = db.query(TrackArtist).filter(
                            TrackArtist.track_id == track.id,
                            TrackArtist.artist_id == artist.id,
                            TrackArtist.role == "primary",
                        ).first()
                        if not existing_ta:
                            db.add(TrackArtist(
                                track_id=track.id,
                                artist_id=artist.id,
                                role="primary",
                            ))
                        assoc_ta.add(ta_key)
                    # ── Album-Genre associations (album grain) ──
                    # A copy at the HQPlayer of an album whose files are here
                    # adds no genre information: its tags are the same tags,
                    # counted already. Only an HQP-only album's files count.
                    genre_name = metadata.get("genre")
                    if genre_name and genre_name.strip() and sink.location != "local":
                        if album.id not in local_albums:
                            local_albums[album.id] = bool(db.execute(text(
                                "SELECT 1 FROM album_variants WHERE album_id = :a AND location = 'local' LIMIT 1"
                            ), {"a": str(album.id)}).fetchone())
                        if local_albums[album.id]:
                            genre_name = None
                    if genre_name and genre_name.strip():
                        for g in _genres_of(genre_name, caches, pending_cache, db):
                            db.execute(_ALBUM_GENRE_UPSERT, {
                                "album_id": album.id,
                                "genre_id": g.id,
                            })
                    # ── File row ──
                    track_number = (track_override if track_override is not None
                                    else metadata.get("track_number"))
                    if sink.location == "local":
                        st = metadata.get("stat")
                        row = MediaFile(
                            track_id=track.id,
                            album_variant_id=variant.id,
                            file_path=metadata["file_path"],
                            file_format=metadata.get("file_format", "FLAC"),
                            is_lossless=metadata.get("is_lossless", True),
                            file_size_bytes=metadata.get("file_size_bytes"),
                            file_modified_at=metadata.get("file_modified_at"),
                            stat_mtime_ns=st.mtime_ns if st else None,
                            stat_ctime_ns=st.ctime_ns if st else None,
                            cue_stat=metadata.get("cue_stat"),
                            sample_rate=metadata.get("sample_rate"),
                            bit_depth=metadata.get("bit_depth"),
                            bitrate=metadata.get("bitrate"),
                            channels=metadata.get("channels"),
                            duration_seconds=metadata.get("duration_seconds"),
                            cue_start_seconds=metadata.get("cue_start_seconds"),
                            cue_end_seconds=metadata.get("cue_end_seconds"),
                            track_number=track_number,
                            disc_number=disc_number,
                            track_total=metadata.get("track_total"),
                            disc_total=metadata.get("disc_total"),
                            isrc=metadata.get("isrc"),
                            barcode=metadata.get("barcode"),
                            tags_read_rev=TAGS_READ_REV,
                            # Original tags — ground truth for re-normalization / correction
                            raw_track_name=metadata.get("title"),
                            raw_artist=metadata.get("artist"),
                            raw_album_artist=metadata.get("album_artist"),
                            raw_album=metadata.get("album"),
                            raw_year=metadata.get("date"),
                            raw_genre=metadata.get("genre"),
                            raw_composers=metadata.get("composers"),
                        )
                        if metadata.get("arrived_at") is not None:
                            row.arrived_at = metadata["arrived_at"]
                        db.add(row)
                        db.flush()
                        fresh.add(("media_files", row.id))
                        elect_analysis_source(db, track.id)
                    else:
                        # No bytes here: nothing to elect as an analysis source.
                        hf = HqpLibraryFile(
                            track_id=track.id,
                            album_variant_id=variant.id,
                            hqp_path=metadata["file_path"],
                            hqp_file_hash=metadata.get("hqp_file_hash"),
                            hqp_dir_hash=metadata.get("hqp_dir_hash"),
                            file_format=metadata.get("file_format", "FLAC"),
                            is_lossless=metadata.get("is_lossless", True),
                            sample_rate=metadata.get("sample_rate"),
                            bit_depth=metadata.get("bit_depth"),
                            bitrate=metadata.get("bitrate"),
                            channels=metadata.get("channels"),
                            duration_seconds=metadata.get("duration_seconds"),
                            track_number=track_number,
                            disc_number=disc_number,
                            raw_track_name=metadata.get("title"),
                            raw_artist=metadata.get("artist"),
                            raw_album_artist=metadata.get("album_artist"),
                            raw_album=metadata.get("album"),
                            raw_year=metadata.get("date"),
                            raw_composers=metadata.get("composers"),
                        )
                        db.add(hf)
                        db.flush()
                        fresh.add(("hqp_library_files", hf.id))
                    savepoint.commit()
                except Exception:
                    savepoint.rollback()
                    raise
                # Promote pending entries to long-lived caches
                for cache_name, key, obj in pending_cache:
                    caches[cache_name][key] = obj
                stats["added"] += 1
                derive_due.add(str(track.id))
                filled.add(variant.id)
                if track.id not in seen_track_ids:
                    seen_track_ids.add(track.id)
                    stats["unique_tracks"] += 1
                if stats["added"] % 100 == 0:
                    derive_composers(db, derive_due)
                    derive_due.clear()
                    renamed = name_by_discs(db, _albums_of(db, filled))
                    copies |= filled
                    filled.clear()
                    saves = stats["added"] // 100
                    if saves & (saves - 1) == 0:        # the first save, then each time they doubled
                        db.execute(text(f"NOTIFY {library_counts.FILES_ADDED}"))
                    db.commit()
                    if renamed:
                        # what was read of the albums is of the ids before
                        db.expunge_all()
                        for cache in (*caches.values(), assoc_ta, assoc_aa, local_albums):
                            cache.clear()
                        albums = _Albums(db, sink)
                    library_counts.moved()
                    lock_credits(db)
                    _report(f"Importing: {stats['added']}/{len(entries)}")
                    logger.info(f"Progress: {stats['added']} files added")
            except Exception as e:
                logger.error(f"Error processing {file_path}: {e}")
                stats["errors"] += 1
                not_taken[file_path] = left_out.FAILED
        derive_composers(db, derive_due)
        name_by_discs(db, _albums_of(db, filled))
        settle_copies(db, sorted(copies | filled), fresh=frozenset(fresh))
        db.commit()


def _genres_of(genre_tag: str, caches, pending_cache, db: Session) -> List[Genre]:
    """The distinct genres a file's genre tag names (one +1 per genre per
    file: a tag may normalize two parts to the same genre)."""
    from normalize_genres import parse_genre_string, normalize_genre_name
    out: Dict[Any, Genre] = {}
    for gn in parse_genre_string(genre_tag):
        gn = normalize_genre_name(gn)
        if len(gn) > Genre.name.type.length:
            continue                # a sentence, no genre's name (fit_tags)
        g_uid = genre_uuid(gn)
        genre = caches["genre"].get(g_uid)
        if genre is None:
            genre = db.query(Genre).filter(Genre.id == g_uid).first()
            if not genre:
                genre = Genre(id=g_uid, name=gn)
                db.add(genre)
                db.flush()
            pending_cache.append(("genre", g_uid, genre))
        out[genre.id] = genre
    return list(out.values())


def derive_filetag_genres(db: Session, album_ids) -> None:
    """An album's filetag genre counts as its local files' genre tags make
    them — one per genre per file, derived, never incremented in place (the
    local_play_stats pattern): a file read again with another genre moves
    its album's counts, a file moved to another album moves them between the
    two. An album some of whose files were never read by a release that
    keeps the tag (raw_genre) keeps the counts its imports added: its first
    read by such a release, which every such row gets once, derives them."""
    caches: Dict[str, dict] = {"genre": {}}
    for album in {str(a) for a in album_ids}:
        rows = db.execute(text("""
            SELECT mf.raw_genre, mf.stat_mtime_ns FROM media_files mf
              JOIN album_variants av ON av.id = mf.album_variant_id
             WHERE av.album_id = :a"""), {"a": album}).fetchall()
        if not rows or any(r.stat_mtime_ns is None for r in rows):
            continue
        counts: Dict[Any, int] = defaultdict(int)
        for r in rows:
            if r.raw_genre and r.raw_genre.strip():
                for g in _genres_of(r.raw_genre, caches, [], db):
                    counts[g.id] += 1
        db.execute(text("DELETE FROM album_genres WHERE album_id = :a AND source = 'filetag'"),
                   {"a": album})
        for genre_id, n in counts.items():
            db.execute(text("""INSERT INTO album_genres (album_id, genre_id, source, count)
                               VALUES (:a, :g, 'filetag', :n)"""),
                       {"a": album, "g": str(genre_id), "n": n})


# The rows an older reader read less of than today's does (TAGS_READ_REV): one
# under 3 whatever its format; one under 4 only where an APEv2 may name what it
# lacks — an MP3's is asked for its number —, and no other file is opened again.
_READ_BY_OLDER = """(mf.tags_read_rev < 3 OR mf.tags_read_rev < 4 AND (
    mf.file_format IN ('APE', 'WV', 'TTA') OR mf.file_format = 'MP3' AND mf.track_number IS NULL))"""

_HELD_SQL = text(f"""
    WITH w(path, size, mtime, ctime) AS (
        SELECT * FROM unnest(CAST(:paths AS text[]), CAST(:sizes AS bigint[]),
                             CAST(:mtimes AS bigint[]), CAST(:ctimes AS bigint[])))
    SELECT w.path, array_agg(mf.cue_start_seconds) AS starts,
           bool_or(mf.stat_mtime_ns IS NULL OR mf.file_size_bytes IS DISTINCT FROM w.size
                   OR mf.stat_mtime_ns <> w.mtime OR mf.stat_ctime_ns IS DISTINCT FROM w.ctime
                   OR mf.unread IS NOT DISTINCT FROM '{not_analysed.CHANGED}' OR {_READ_BY_OLDER})
               AS changed,
           min(mf.cue_stat) AS cue_stat        -- one sheet stat for all of an image's slices
      FROM w JOIN media_files mf ON mf.file_path = w.path
     GROUP BY w.path
""")

_REREAD_ROWS_SQL = text("""
    SELECT mf.id, mf.track_id::text AS track_id, mf.album_variant_id, mf.file_path,
           mf.cue_start_seconds, mf.raw_track_name, mf.raw_artist, mf.raw_album_artist,
           mf.raw_album, mf.raw_genre, mf.raw_composers, mf.duration_seconds, mf.sample_rate,
           mf.bit_depth, mf.is_lossless, mf.stat_mtime_ns, mf.file_size_bytes, mf.tags_read_rev, mf.unread,
           av.raw_title AS v_title, av.raw_artist AS v_artist, av.album_id::text AS album_id
      FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
     WHERE mf.file_path = ANY(CAST(:paths AS text[]))
""")

# the old row's stat (the right-hand columns) is the one this read took
_SAME_STAT = """stat_mtime_ns IS NOT DISTINCT FROM CAST(:stat_mtime_ns AS bigint)
             AND stat_ctime_ns IS NOT DISTINCT FROM CAST(:stat_ctime_ns AS bigint)
             AND file_size_bytes IS NOT DISTINCT FROM CAST(:file_size_bytes AS bigint)"""

# What it wears is the picture this read found embedded in it, or it has none and
# wears none of a file's: its folder's sleeve, which the walk follows
# (folder_pictures.saw), "none", or the archive's front of its album — while its
# tags name that album still (the bare columns are the old row's)
_SAME_PICTURE = """CASE WHEN CAST(:picture AS uuid) IS NOT NULL THEN cover_id = CAST(:picture AS uuid)
             ELSE EXISTS (SELECT 1 FROM covers c WHERE c.id = media_files.cover_id AND c.source_type <> 'embedded'
                           AND (c.source_type = 'sentinel'
                                OR starts_with(c.source_path, 'caa:')
                                   AND media_files.raw_album IS NOT DISTINCT FROM CAST(:raw_album AS text)
                                   AND media_files.raw_album_artist IS NOT DISTINCT FROM CAST(:raw_album_artist AS text)
                                   AND media_files.raw_artist IS NOT DISTINCT FROM CAST(:raw_artist AS text)
                                OR regexp_replace(c.source_path, '[^/]+$', '')
                                   = regexp_replace(media_files.file_path, '[^/]+$', ''))) END"""

# Why it has no analysis (not_analysed.py) is said of the bytes last read; "it changed"
# is answered by this read, whatever the stat says
_STILL_UNREAD = f"unread <> '{not_analysed.CHANGED}' AND {_SAME_STAT}"

_REREAD_SQL = text(f"""
    UPDATE media_files SET
        file_format = :file_format, is_lossless = :is_lossless,
        file_size_bytes = :file_size_bytes, file_modified_at = :file_modified_at,
        arrived_at = CASE WHEN stat_mtime_ns IS NULL AND CAST(:arrived_at AS timestamptz) IS NOT NULL
                          THEN CAST(:arrived_at AS timestamptz) ELSE arrived_at END,
        stat_mtime_ns = :stat_mtime_ns, stat_ctime_ns = :stat_ctime_ns, cue_stat = :cue_stat,
        sample_rate = :sample_rate, bit_depth = :bit_depth, bitrate = :bitrate,
        channels = :channels, duration_seconds = :duration_seconds,
        cue_end_seconds = :cue_end_seconds, track_number = :track_number,
        disc_number = :disc_number, track_total = :track_total, disc_total = :disc_total,
        isrc = :isrc, barcode = :barcode, tags_read_rev = :tags_read_rev,
        raw_track_name = :raw_track_name, raw_artist = :raw_artist,
        raw_album_artist = :raw_album_artist, raw_album = :raw_album, raw_year = :raw_year,
        raw_genre = :raw_genre, raw_composers = CAST(:raw_composers AS text[]),
        -- a file that changed is analysed again, and its cover looked for again
        -- where the picture in it did too; a file read again only because the
        -- reader sees more (tags_read_rev) keeps both
        unread = CASE WHEN {_STILL_UNREAD} THEN unread END,
        unread_rev = CASE WHEN {_STILL_UNREAD} THEN unread_rev END,
        cover_id = CASE WHEN {_SAME_STAT} OR {_SAME_PICTURE} THEN cover_id END,
        -- the canon reads the file again when what it decides on moved: a
        -- name, a number, a total (the right-hand columns are the old row's)
        content_at = CASE WHEN stat_mtime_ns IS NOT NULL AND (
                -- the bytes (a rip replaced in place: the length the canon
                -- matches recordings by), or a name, a number, a total
                stat_mtime_ns IS DISTINCT FROM CAST(:stat_mtime_ns AS bigint)
             OR file_size_bytes IS DISTINCT FROM CAST(:file_size_bytes AS bigint)
             OR raw_track_name IS DISTINCT FROM CAST(:raw_track_name AS text)
             OR raw_artist IS DISTINCT FROM CAST(:raw_artist AS text)
             OR raw_album_artist IS DISTINCT FROM CAST(:raw_album_artist AS text)
             OR raw_album IS DISTINCT FROM CAST(:raw_album AS text)
             OR raw_year IS DISTINCT FROM CAST(:raw_year AS text)
             OR track_number IS DISTINCT FROM CAST(:track_number AS integer)
             OR disc_number IS DISTINCT FROM CAST(:disc_number AS integer)
             OR track_total IS DISTINCT FROM CAST(:track_total AS integer)
             OR disc_total IS DISTINCT FROM CAST(:disc_total AS integer))
            THEN now() ELSE content_at END
     WHERE id = :id
    RETURNING CASE WHEN new.cover_id IS NULL THEN old.cover_id END::text AS outworn
""")

# A file replaced at its path by other material (another rip, a re-encode)
# declares another length or format: the analysis made from the old bytes
# no longer describes it — unlinked, the track is pending and is analysed
# again or relinked by its fingerprint. The same length and format is a
# re-tag, and the analysis stays.
_MATERIAL_LENGTH_TOLERANCE = 0.5

# What a file is by its samples: as the tags' reader says it, and as its row does
_MATERIAL = ("file_format", "sample_rate", "bit_depth", "channels")


def _follow_renames(entries: Sequence[Tuple[str, Dict[str, Any]]], met: Collection[str],
                    progress_cb: Optional[callable] = None,
                    cancel_check: Optional[callable] = None) -> Tuple[List[str], Set[str]]:
    """A file renamed where it lies keeps its row: of `entries`, names the
    library does not hold, each that is a file the walk no longer meets in
    that folder (`met`: every name it met) takes its row — the listens, the
    sessions, the queue and the analysis name it. Only the path is written;
    the re-read in place, which follows, does the rest. Returns the names
    that took one, and those a Cancel left undecided: the caller leaves them
    for the next scan, or a file imported as new could take no row after.

    One file is: the same folder, neither a slice of an image; the same
    format, rate, depth and channels, of one length; the same title and
    artist, or else — a tagger rewrote them — the same disc and track number
    and the fingerprint of the row's own analysis (material.same_material):
    a place alone is any song's that is put there. A row this walk was the
    first to miss goes before one that is away already, which is asked only
    where none of those fits. No second candidate on either side, or neither
    is taken. Another take of the song put in under a new name passes for it,
    as one put in under the old name does, and is told by its fingerprint
    (reread_metadata). Length alone tells nothing: in a real library 2,290
    pairs of files of one folder agree to half a second."""
    new = [(folder, md) for folder, md in entries if md.get("cue_start_seconds") is None]
    if not new:
        return [], set()
    lost = []
    with get_db_context() as db:
        for part in id_batches(sorted({folder for folder, _md in new})):
            lost += [r for r in db.execute(text("""
                SELECT mf.id, mf.file_path, av.directory_path AS folder, mf.file_format::text AS file_format,
                       mf.sample_rate, mf.bit_depth, mf.channels, mf.duration_seconds,
                       mf.raw_track_name AS title, mf.raw_artist, mf.raw_album_artist,
                       mf.disc_number, mf.track_number,
                       COALESCE(mf.absent_since, av.absent_since) IS NOT NULL AS away
                  FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
                 WHERE av.directory_path = ANY(CAST(:d AS text[])) AND av.location = 'local'
                   AND mf.cue_start_seconds IS NULL"""), {"d": part}) if r.file_path not in met]
        analysed = {r.id: r for part in id_batches([r.id for r in lost]) for r in db.execute(text("""
            SELECT DISTINCT ON (media_file_id) media_file_id AS id, chromaprint, duration_seconds
              FROM analysis_sources WHERE media_file_id = ANY(CAST(:ids AS int[]))
             ORDER BY media_file_id, id DESC"""), {"ids": part})}
    folders = {r.folder for r in lost}
    new = {md["file_path"]: (folder, md) for folder, md in new if folder in folders}

    named, placed = defaultdict(list), defaultdict(list)
    for r in lost:
        what = (r.folder, *(getattr(r, k) for k in _MATERIAL))
        artist = r.raw_artist or r.raw_album_artist
        if r.title and artist:
            named[(what, track_uuid(r.title, artist))].append(r)
        if r.track_number is not None and r.id in analysed:
            placed[(what, r.disc_number or 1, r.track_number)].append(r)

    def stopped() -> bool:
        return bool(cancel_check and cancel_check())

    fitting: Dict[str, List[Tuple[bool, list]]] = {}      # {the new name: (told by its print, the rows), the best first}
    for path, (folder, md) in new.items():
        if stopped():
            return [], set(new)
        what = (folder, *(md.get(k) for k in _MATERIAL))
        artist = md.get("artist") or md.get("album_artist")
        by_name = named.get((what, track_uuid(md["title"], artist)), ()) if md.get("title") and artist else ()
        by_place = placed.get((what, md.get("disc_number") or 1, md.get("track_number")), ())
        of = [(by_print, [r for r in rows if r.away == away and _one_length(md, r)])
              for away in (False, True) for by_print, rows in ((False, by_name), (True, by_place))]
        fitting[path] = [(by_print, rows) for by_print, rows in of if rows]

    # a print is made only where the best that fits is told by it
    due = [path for path, of in fitting.items() if of and of[0][0]]
    prints: Dict[str, Optional[str]] = {}
    with ThreadPoolExecutor(max_workers=min(4, usable_cores())) as pool:
        for path, fingerprint in zip(due, pool.map(
                lambda path: None if stopped() else provenance.chromaprint_file(settings.translate_to_local_path(path)),
                due)):
            prints[path] = fingerprint
            if progress_cb:
                progress_cb(f"Comparing files under new names: {len(prints)}/{len(due)}")
    if stopped():
        return [], set(new)

    def one_material(path: str, row) -> bool:
        its = analysed[row.id]
        return prints[path] is not None and material.same_material(
            prints[path], int(round(float(new[path][1]["duration_seconds"]))), its.chromaprint, its.duration_seconds)

    wanted: Dict[int, List[str]] = defaultdict(list)        # {the row: the names that would take it}
    for path, of in fitting.items():
        fit = next(filter(None, ([r for r in rows if not by_print or one_material(path, r)]
                                 for by_print, rows in of)), [])
        for row in fit:
            wanted[row.id].append(path if len(fit) == 1 else "")
    taken = {row: names[0] for row, names in wanted.items() if len(names) == 1 and names[0]}
    if not taken:
        return [], set()
    with get_db_context() as db:
        for part in id_batches(sorted(taken)):
            db.execute(text("""
                UPDATE media_files mf SET file_path = n.path
                  FROM unnest(CAST(:ids AS int[]), CAST(:paths AS text[])) AS n(id, path) WHERE mf.id = n.id"""),
                       {"ids": part, "paths": [taken[i] for i in part]})
        _bring_back(db, sorted(taken))
        # a queue's slot opens the file at its row's path
        db.execute(text("SELECT pg_notify('sautium_files_removed', '')"))
    logger.info(f"{len(taken)} renamed file(s) keep their place in the library")
    return sorted(taken.values()), set()


def _one_length(md: Dict[str, Any], row) -> bool:
    return (md.get("duration_seconds") is not None and row.duration_seconds is not None
            and abs(float(md["duration_seconds"]) - float(row.duration_seconds)) <= _MATERIAL_LENGTH_TOLERANCE)


def _split_tracks(db, entries, places: Dict[int, int]) -> Set[str]:
    """The tracks this re-read splits: every file of the track (here and at
    an HQPlayer) is in the batch and moves, and they move to two or more
    track identities — a merged work's movements, once TITLE's values are
    joined (CANON-CLASSICAL-DESIGN §1.4). Decided before any file moves, so
    no walk order changes it. All of a track's files moving to one identity
    is a rename, which the track follows. A file's identity is at its place
    in its copy (`places`, canon.occurrence.places_of)."""
    moving: Dict[str, Set[str]] = defaultdict(set)
    files: Dict[str, int] = defaultdict(int)
    for _dir, md, row in entries:
        if not md.get("title") or not (md.get("artist") or md.get("album_artist")):
            continue
        artist = md.get("artist") or md.get("album_artist")
        new = str(track_uuid(md["title"], artist))
        old = (str(track_uuid(row.raw_track_name, row.raw_artist or row.raw_album_artist))
               if row.raw_track_name else None)
        if old != new:
            moving[row.track_id].add(str(track_uuid(md["title"], artist, places.get(row.id, 1))))
            files[row.track_id] += 1
    candidates = [t for t, keys in moving.items() if len(keys) >= 2]
    if not candidates:
        return set()
    held = db.execute(text("""
        SELECT t.id::text AS track,
               (SELECT count(*) FROM media_files f WHERE f.track_id = t.id)
             + (SELECT count(*) FROM hqp_library_files f WHERE f.track_id = t.id) AS n
          FROM tracks t WHERE t.id = ANY(CAST(:t AS uuid[]))"""), {"t": candidates})
    return {r.track for r in held if r.n == files[r.track]}


def reread_metadata(entries: List[Tuple[str, Dict[str, Any], Any]], assignments: Dict[str, Tuple],
                    stats: Dict[str, int], moves: Dict[int, List[Tuple[int, str, str, Optional[int]]]],
                    touched_albums: Set[str]) -> None:
    """Rows read again in place — `media_files.id` kept: listens, sessions,
    the queue and the analysis link name it (LIBRARY-WATCH-DESIGN §6.2).
    ``entries`` = ``(dir_path, metadata, row)``. A changed title or artist
    moves the file to the track the tags name (canon.identity.
    rehome_file_track); a changed album or credit is recorded in ``moves``
    ({variant id: [(file id, title, credit, disc)]}) for move_albums, which
    moves a copy whole when all its files go. Identity is compared raw
    against raw — the key the tags mint now against the one the row's stored
    tags minted — so whatever the canon renamed since is no change."""
    from canon.identity import rehome_file_track
    stats.setdefault("reread", 0)
    derive_due: Set[str] = set()
    retagged: Dict[int, str] = {}   # the copies a file of which has another album tag: the title it gives them
    # {file: the name its album shares with others}, where its album tag changed. Such albums take names from one
    # another: a commit waits for every file of a name begun, so a name's files are read one after another, wherever
    # they lie
    shared = {row.id: group_key(*assignments[md["file_path"]][:2]) for _d, md, row in entries
              if (row.raw_album or None) != (md.get("album") or None)}
    entries = sorted(entries, key=lambda e: (e[2].id not in shared, shared.get(e[2].id, ())))
    coming = Counter(shared.values())           # {name: its files still to be read}
    between: Set[Tuple[str, str]] = set()       # those of the retagged
    written = stats["reread"] % 100     # the rows read since the last commit
    vacated: Set[str] = set()       # the tracks a file left
    outworn: Set[str] = set()       # the pictures a file wears no more

    def name_retagged(db: Session) -> None:
        for copy, title in retagged.items():
            # the copy's own title is a tag none of its files carries now
            db.execute(text("""UPDATE album_variants av SET raw_title = :t WHERE av.id = :v AND NOT EXISTS (
                                   SELECT 1 FROM media_files f
                                    WHERE f.album_variant_id = av.id AND f.raw_album = av.raw_title)"""),
                       {"t": title, "v": copy})
        name_by_discs(db, _albums_of(db, retagged), touched_albums)
        retagged.clear()
        between.clear()

    with get_db_context() as db:
        lock_credits(db)
        # each file's place in its copy as it now reads (canon.occurrence): a
        # second movement whose tags changed goes to its own track, never
        # through the first's
        read = {}
        for _d, md, row in entries:
            _t, _c, track_ov, disc_ov = assignments[md["file_path"]]
            number = track_ov if track_ov is not None else md.get("track_number")
            # a file whose number is gone keeps the place it was read at
            if md.get("title") and (md.get("artist") or md.get("album_artist")) and number is not None:
                read[row.id] = (disc_ov if disc_ov is not None else md.get("disc_number", 1),
                                number, md["title"], md.get("artist") or md.get("album_artist"))
        places = places_of(db, [row.album_variant_id for _d, _md, row in entries], read)
        splits = _split_tracks(db, entries, places)
        if splits:
            # one recording for every movement of a work, signed: wrong for
            # all of them but one, and arbitrary for that one — each new track
            # is bound on its own evidence by the canon (§1.4)
            for sql in ("DELETE FROM track_mbids WHERE track_id = ANY(CAST(:t AS uuid[]))",
                        # and off the files, or a pass that binds from the files
                        # (bind_owned_recordings) would bind it back
                        "UPDATE media_files SET recording_mbid = NULL WHERE track_id = ANY(CAST(:t AS uuid[]))",
                        "UPDATE hqp_library_files SET recording_mbid = NULL "
                        "WHERE track_id = ANY(CAST(:t AS uuid[]))",
                        # a copy the positional pass bound is its to bind again:
                        # each position's recording onto the movement's new track
                        "UPDATE album_variants av SET positional_bound = FALSE, release_mbid = NULL, "
                        "positional_asked = NULL WHERE av.positional_bound AND EXISTS ("
                        "SELECT 1 FROM owned_files f WHERE f.album_variant_id = av.id "
                        "AND f.track_id = ANY(CAST(:t AS uuid[])))"):
                db.execute(text(sql), {"t": sorted(splits)})
            stats["split"] = stats.get("split", 0) + len(splits)
        for dir_path, md, row in entries:
            title, credit, track_ov, disc_ov = assignments[md["file_path"]]
            if row.id in shared:
                coming[shared[row.id]] -= 1
            if not md.get("title") or not (md.get("artist") or md.get("album_artist")):
                logger.warning(f"Missing title or artist for {md['file_path']}, its row kept as it was")
                stats["errors"] += 1
                continue
            disc = disc_ov if disc_ov is not None else md.get("disc_number", 1)
            st = md.get("stat")
            try:
                with db.begin_nested():
                    took_off = db.execute(_REREAD_SQL, {
                        "id": row.id, "file_format": md.get("file_format", "FLAC"),
                        "is_lossless": md.get("is_lossless", True),
                        "file_size_bytes": md.get("file_size_bytes"),
                        "file_modified_at": md.get("file_modified_at"),
                        "arrived_at": md.get("arrived_at"),
                        "stat_mtime_ns": st.mtime_ns if st else None,
                        "stat_ctime_ns": st.ctime_ns if st else None,
                        "cue_stat": md.get("cue_stat"),
                        "sample_rate": md.get("sample_rate"), "bit_depth": md.get("bit_depth"),
                        "bitrate": md.get("bitrate"), "channels": md.get("channels"),
                        "duration_seconds": md.get("duration_seconds"),
                        "cue_end_seconds": md.get("cue_end_seconds"),
                        "track_number": track_ov if track_ov is not None else md.get("track_number"),
                        "disc_number": disc, "track_total": md.get("track_total"),
                        "disc_total": md.get("disc_total"), "isrc": md.get("isrc"),
                        "barcode": md.get("barcode"), "tags_read_rev": TAGS_READ_REV,
                        "raw_track_name": md.get("title"), "raw_artist": md.get("artist"),
                        "raw_album_artist": md.get("album_artist"), "raw_album": md.get("album"),
                        "raw_year": md.get("date"), "raw_genre": md.get("genre"),
                        "raw_composers": md.get("composers"), "picture": md.get("picture")}).scalar()
                    track_artist = md.get("artist") or md.get("album_artist")
                    old_key = (track_uuid(row.raw_track_name, row.raw_artist or row.raw_album_artist)
                               if row.raw_track_name else None)
                    track = row.track_id
                    if old_key != track_uuid(md["title"], track_artist):
                        # first: the analysis of the file's material moves with it
                        track = rehome_file_track(db, row.id, row.track_id, md["title"],
                                                  track_artist, split=row.track_id in splits,
                                                  occurrence=places.get(row.id, 1))
                        db.execute(text("UPDATE media_files SET content_at = now() WHERE id = :id"),
                                   {"id": row.id})
                        stats["moved"] = stats.get("moved", 0) + (track != row.track_id)
                    if row.stat_mtime_ns is not None and (
                            row.stat_mtime_ns != (st.mtime_ns if st else None)
                            or row.file_size_bytes != md.get("file_size_bytes")):
                        # The bytes changed since the last read (a ctime alone —
                        # a chmod, a hard-link backup, an archive bit — is no
                        # write): what was registered of the file (a print
                        # taken mid-copy, an analysis of its old bytes) no
                        # longer names it. A source holding no record goes;
                        # one holding records is unlinked, and the fingerprint
                        # relinks it if the material is the same.
                        db.execute(text("""
                            DELETE FROM analysis_sources s WHERE s.media_file_id = :id
                               AND NOT EXISTS (SELECT 1 FROM embeddings x WHERE x.analysis_source_id = s.id)
                               AND NOT EXISTS (SELECT 1 FROM audio_features x WHERE x.analysis_source_id = s.id)
                               AND NOT EXISTS (SELECT 1 FROM track_instruments x WHERE x.analysis_source_id = s.id)
                               AND NOT EXISTS (SELECT 1 FROM analysis_sources m WHERE m.material_of = s.id)"""),
                                   {"id": row.id})
                        db.execute(text("UPDATE analysis_sources SET media_file_id = NULL "
                                        "WHERE media_file_id = :id"), {"id": row.id})
                        elect_analysis_source(db, track)
                    old_dur = float(row.duration_seconds) if row.duration_seconds is not None else None
                    new_dur = md.get("duration_seconds")
                    if ((old_dur is None) != (new_dur is None)
                            or (old_dur is not None and abs(old_dur - float(new_dur)) > _MATERIAL_LENGTH_TOLERANCE)
                            or row.sample_rate != md.get("sample_rate")
                            or row.bit_depth != md.get("bit_depth")):
                        db.execute(text("UPDATE analysis_sources SET media_file_id = NULL "
                                        "WHERE media_file_id = :id"), {"id": row.id})
                        elect_analysis_source(db, track)
                    if row.unread is not None:
                        elect_analysis_source(db, track)    # it may be read now
                    if row.v_title is None or row.v_artist is None:
                        # a copy from before its group was kept: filled, never
                        # moved — the canon may have re-keyed its album since
                        db.execute(text("""UPDATE album_variants
                                              SET raw_title = COALESCE(raw_title, :t),
                                                  raw_artist = COALESCE(raw_artist, :c)
                                            WHERE id = :v"""),
                                   {"t": title, "c": credit, "v": row.album_variant_id})
                    elif group_key(row.v_title, row.v_artist) != group_key(title, credit):
                        moves.setdefault(row.album_variant_id, []).append((row.id, title, credit, disc))
                    elif row.id in shared and disc_names(title) & disc_names(row.v_title):
                        retagged[row.album_variant_id] = title
                        between.add(shared[row.id])
                    if (row.raw_genre or None) != (md.get("genre") or None):
                        touched_albums.add(row.album_id)
                # the file's composers changed, it moved (a re-home: both tracks
                # name what their files say now), its rank among the track's
                # copies did (the best copy's order leads), or it was read
                # under an older reader — whose composers may read the same
                # and stand for others now (rev 3: a comma list's writers)
                if (track != row.track_id or row.raw_composers != md.get("composers")
                        or row.tags_read_rev < TAGS_READ_REV
                        or (row.is_lossless, row.sample_rate, row.bit_depth)
                        != (md.get("is_lossless", True), md.get("sample_rate"), md.get("bit_depth"))):
                    derive_due.update({row.track_id, track})
                if track != row.track_id:
                    vacated.add(row.track_id)
                if took_off:
                    outworn.add(took_off)
                stats["reread"] += 1
                written += 1
                if written >= 100 and not any(coming[name] for name in between):
                    derive_composers(db, derive_due)
                    # a stop after this commit never comes to the settle below
                    derive_featured(db, derive_due)
                    derive_due.clear()
                    covers.let_go(db, outworn)
                    outworn.clear()
                    name_retagged(db)
                    db.commit()         # the rows read so far: their locks go
                    written = 0
                    lock_credits(db)
            except Exception as e:
                logger.error(f"Error reading {md['file_path']} again: {e}", exc_info=True)
                stats["errors"] += 1
        derive_composers(db, derive_due)
        # a title or a track number changed may leave two positions of one
        # copy on one track (canon.occurrence); a changed artist, featured
        # credits the tags no longer name (rehome_file_track carries them), on
        # a track other copies keep too
        settle_copies(db, [row.album_variant_id for _d, _md, row in entries], recredit=True, vacated=vacated)
        covers.let_go(db, outworn)
        name_retagged(db)
        db.commit()


def _give_up_names(db: Session, moves: Dict[int, List[Tuple[int, str, str, Optional[int]]]],
                   sink: FileSink) -> Tuple[Set[int], Dict[str, Optional[int]]]:
    """Before the copies of a walk move one by one, what becomes of the albums
    whose names other copies take. One that every copy leaves goes with them:
    it waits under an id nobody asks for, as canon.identity.rename_albums has
    it wait, so whoever goes first, no card is met that is about to go itself,
    and the rating, the evenings and the picks of each stay with its files.
    One stands that is a record without them (ALBUM_STANDS), or holds another
    copy or the rest of a copy's files, or that the seed picked and that comes
    apart.

    Where one of a trade stands, it is a trade of copies: the album that goes
    to that name would be merged into the card, one of two ratings gone, and
    its own name left to files no row comes with. So it stands too, and so
    does the next of the ring: each keeps its name with what hangs on it, as a
    card known elsewhere by its id does (canon.card_names), and the files
    move. An album whose own name nobody's files take so has no card to stay:
    it joins the one that stands.

    Returns the copies that leave their group with every file, none of which
    is what the group's album is found by (_Albums.apart), and the albums that
    trade copies: each that stands for the trade with a file that is to take
    its name, and those that stood and gave it files."""
    from canon.identity import _update_album_uuid
    holds: Dict[int, int] = {}
    for part in id_batches(sorted(moves)):
        holds.update(db.execute(text(f"SELECT album_variant_id, count(*) FROM {sink.files_table} "
                                     "WHERE album_variant_id = ANY(:v) GROUP BY 1"), {"v": part}).all())
    leaving = {v for v, n in holds.items() if n == len({f for f, *_ in moves[v]})}
    named: Dict[int, Counter] = {v: Counter() for v in moves if v in holds}
    comes: Dict[str, int] = {}
    for v in named:
        for f, title, credit, _disc in moves[v]:
            name = str(album_uuid(title, credit, loose=title == LOOSE))
            named[v][name] += 1
            comes[name] = f
    left = _albums_of(db, named)
    if left.isdisjoint(comes):
        return leaving, {}
    going, standing, album_of = set(), set(), {}
    for part in id_batches(sorted(left | comes.keys())):
        for album, copies, listed, picked in db.execute(text(f"""
                SELECT a.id::text, coalesce(array_agg(av.id) FILTER (WHERE av.id IS NOT NULL), '{{}}'),
                       {ALBUM_STANDS.format(al='a')},
                       EXISTS (SELECT 1 FROM seed_picks p WHERE p.album_id = a.id)
                  FROM albums a LEFT JOIN album_variants av ON av.album_id = a.id
                 WHERE a.id = ANY(CAST(:a AS uuid[]))
                 GROUP BY a.id HAVING count(av.id) > 0 OR a.user_rating IS NOT NULL"""), {"a": part}):
            album_of.update(dict.fromkeys(copies, album))
            # a copy of several groups leaves a picked album file by file, and the row stays
            stands = listed or not copies or not leaving.issuperset(copies) or any(
                album in named[v] or picked and len(named[v]) > 1 for v in copies)
            (standing if stands else going).add(album)
    # The canon renames beside a walk: a copy it had since `left` was read goes
    # as it stands when its turn comes
    named = {v: names for v, names in named.items() if v in album_of}
    # a row goes with its last copy, and that with its larger part
    row_to = {album_of[v]: names.most_common(1)[0][0] for v, names in named.items()}
    # the names files take that no row goes to with them, and so on from those
    due = [name for v, names in named.items() for name in names
           if album_of[v] in standing or name != row_to[album_of[v]]]
    given: Set[str] = set()
    while due:
        name = due.pop()
        if name in going and name not in given:
            given.add(name)
            due.append(row_to[name])
    between: Set[str] = set()
    while more := {a for a in given - between if row_to[a] in standing or row_to[a] in between}:
        between |= more
    for album in sorted(going & comes.keys() - between):
        _update_album_uuid(db, album, str(uuid4()))
    gave = {album_of[v] for v, names in named.items() if not between.isdisjoint(names)}
    return leaving, {**dict.fromkeys(gave & standing), **{a: comes[a] for a in between}}


def move_albums(moves: Dict[int, List[Tuple[int, str, str, Optional[int]]]], sink: FileSink,
                touched_albums: Set[str], db: Optional[Session] = None,
                apart: Iterable[int] = (), standing: Collection[str] = ()) -> int:
    """Rows whose folder now assigns them another album (a tag changed, or
    the folder's shape did) move to the album of their new group, by the
    folder rule (_Albums.resolve). A copy all of whose files move to one
    group moves whole (_merge_album_variants), and an album left with no
    other copy follows it (_update_album_uuid: sessions' album origins,
    descriptions, genres with it), but for a record that stands without one
    (ALBUM_STANDS) — so a title fixed in all an album's files renames the
    album rather than leaving an empty one. A copy
    all of whose files leave for several groups goes itself with one of them —
    the group the album is already named by, else the largest — and the others
    leave first, file by file: the owner's rating and the sessions started from
    the album stay with a card he sees (an album the seed picked keeps its row,
    so there every file leaves). A copy or an album left holding nothing goes,
    as the CUE supersede drops what it leaves: nothing the owner sees is
    removed — the files are there under their new album. Returns how many
    files moved.

    An album that goes whole into an artist's loose tracks brings no
    judgment of a release there: its group, year, cover and the group's
    genres go with its row (albums.loose holds no group). `db` is the caller's
    transaction — the canon's lift writes the group it bound a copy to in the
    same one, so no read sees the lifted copy without it; with none the moves
    commit on their own, and are one answer: albums that trade their titles
    stay two, whichever copy goes first (_give_up_names). `apart` names copies
    among `moves` that sit in an album their own group does not name
    (canon.album_titles): none is what a group's album is found by before it
    has moved. An album of `standing` follows no copy."""
    if db is None:
        from canon.album_titles import _sessions_follow
        from canon.identity import _update_album_uuid
        with get_db_context() as db:
            leaving, standing = _give_up_names(db, moves, sink)
            moved = move_albums(moves, sink, touched_albums, db, leaving, standing)
            if standing:
                _sessions_follow(db, sink, [f for files in moves.values() for f, *_ in files], sorted(standing))
                # a name a disc was to take, had the disc before it not made their album under its own
                for album, theirs in db.execute(text(f"""
                        SELECT s.album, av.album_id::text
                          FROM unnest(CAST(:a AS text[]), CAST(:f AS int[])) s(album, file)
                          JOIN {sink.files_table} f ON f.id = s.file
                          JOIN album_variants av ON av.id = f.album_variant_id
                         WHERE NOT EXISTS (SELECT 1 FROM album_variants x WHERE x.album_id = CAST(s.album AS uuid))"""),
                        {"a": list(standing), "f": list(standing.values())}).all():
                    _update_album_uuid(db, album, theirs, retagged=True)
            name_by_discs(db, touched_albums | _albums_of(db, moves), touched_albums)
            db.commit()
        return moved
    from canon.identity import _merge_album_variants, _update_album_uuid
    table = sink.files_table
    moved = 0
    albums = _Albums(db, sink)
    albums.apart = set(apart)
    due = deque(moves.items())
    while due:
        vid, files = due.popleft()
        v = db.execute(text("SELECT id, album_id::text AS album_id, directory_path "
                            "FROM album_variants WHERE id = :v"), {"v": vid}).first()
        if v is None:
            continue
        held = set(db.execute(text(f"SELECT id FROM {table} WHERE album_variant_id = :v"),
                              {"v": vid}).scalars())
        groups: Dict[Tuple[str, str], list] = defaultdict(list)
        for f in files:
            groups[group_key(f[1], f[2])].append(f)
        if len(groups) > 1 and held <= {f for f, *_ in files}:
            own = next((k for k, ((_f, t, c, _d), *_r) in groups.items()
                        if str(album_uuid(t, c, loose=t == LOOSE)) == v.album_id), None)
            if own is None and not db.execute(text("SELECT EXISTS (SELECT 1 FROM seed_picks WHERE album_id = :a)"),
                                              {"a": v.album_id}).scalar():
                own = max(groups, key=lambda k: len(groups[k]))
            if own is not None:
                due.appendleft((vid, groups.pop(own)))
                files = [f for part in groups.values() for f in part]
        _f0, title, credit, _disc = files[0]
        with db.begin_nested():
            if held <= {f for f, *_ in files} and len(groups) == 1:
                target, minted = albums.resolve(v.directory_path, title, credit,
                                                {d or 1 for *_x, d in files}, exclude_variant=vid)
                if minted:
                    _ensure_album(db, target, title, credit)
                if target != v.album_id:
                    # A record that stands without its copy stays behind it
                    # when it is re-tagged; an album that held only the copy
                    # goes into the target whole.
                    alone = v.album_id not in standing and not db.execute(text(f"""
                        SELECT EXISTS (SELECT 1 FROM album_variants WHERE album_id = al.id AND id <> :v)
                            OR {ALBUM_STANDS.format(al='al')} FROM albums al WHERE al.id = :a"""),
                        {"a": v.album_id, "v": vid}).scalar()
                    if alone:
                        # the old album's credits are its raw tags' (or the
                        # canon's of them), its slots nobody's tracklist: the
                        # target keeps its own
                        for t in ("album_artists", "album_tracks"):
                            db.execute(text(f"DELETE FROM {t} WHERE album_id = :a"), {"a": v.album_id})
                        if title == LOOSE:
                            db.execute(text("""UPDATE albums SET musicbrainz_id = NULL,
                                                      mb_match_confidence = NULL,
                                                      release_year = NULL, cover_url = NULL
                                                WHERE id = :a"""), {"a": v.album_id})
                            db.execute(text("DELETE FROM album_genres WHERE album_id = :a "
                                            "AND source <> 'filetag'"), {"a": v.album_id})
                            # written of that release, picked as one: not of his loose tracks
                            for t in ("album_descriptions", "seed_picks"):
                                db.execute(text(f"DELETE FROM {t} WHERE album_id = :a"), {"a": v.album_id})
                        _update_album_uuid(db, v.album_id, target, retagged=True)
                    else:
                        _merge_album_variants(db, target, variant_ids=[vid])
                    if minted:
                        # minted from (title, credit): its credit is that one, not
                        # the one the merge brought along from the old album
                        from canon.identity import _ensure_artist
                        db.execute(text("""DELETE FROM album_artists
                                            WHERE album_id = :a AND role = 'primary'
                                              AND artist_id <> :r"""),
                                   {"a": target, "r": str(_ensure_artist(db, credit))})
                    touched_albums.update({v.album_id, target})
                # a copy of an artist's loose tracks is no edition of a
                # release: what bound it to one stays behind with its album
                db.execute(text("""UPDATE album_variants SET raw_title = :t, raw_artist = :c,
                                          release_mbid = CASE WHEN :loose THEN NULL ELSE release_mbid END,
                                          edition = CASE WHEN :loose THEN NULL ELSE edition END,
                                          positional_bound = positional_bound AND NOT :loose
                                    WHERE album_id = :a AND directory_path = :d
                                      AND hqp_endpoint_id IS NOT DISTINCT FROM :e"""),
                           {"t": title, "c": credit, "a": target, "d": v.directory_path,
                            "e": sink.hqp_endpoint_id, "loose": title == LOOSE})
            else:
                for fid, t, c, d in files:
                    target, minted = albums.resolve(v.directory_path, t, c,
                                                    {d or 1 for *_x, d in files}, exclude_variant=vid)
                    if minted:
                        _ensure_album(db, target, t, c)
                    dest = db.execute(text("""
                        SELECT id FROM album_variants
                         WHERE directory_path = :d AND album_id = :a
                           AND hqp_endpoint_id IS NOT DISTINCT FROM :e"""),
                        {"d": v.directory_path, "a": target, "e": sink.hqp_endpoint_id}).scalar()
                    if dest is None:
                        dest = db.execute(text("""
                            INSERT INTO album_variants (album_id, directory_path, raw_title, raw_artist,
                                                        location, hqp_endpoint_id, sample_rate,
                                                        bit_depth, is_lossless, entered_at)
                            SELECT :a, :d, :t, :c, location, hqp_endpoint_id, sample_rate,
                                   bit_depth, is_lossless, entered_at
                              FROM album_variants WHERE id = :v RETURNING id"""),
                            {"a": target, "d": v.directory_path, "t": t, "c": c, "v": vid}).scalar()
                        albums.forget(v.directory_path)
                    keep_marks(db, dest, vid)
                    db.execute(text(f"UPDATE {table} SET album_variant_id = :dest WHERE id = :f"),
                               {"dest": dest, "f": fid})
                    touched_albums.update({v.album_id, target})
                db.execute(text("""DELETE FROM album_variants av WHERE av.id = :v
                                     AND NOT EXISTS (SELECT 1 FROM media_files WHERE album_variant_id = :v)
                                     AND NOT EXISTS (SELECT 1 FROM hqp_library_files
                                                      WHERE album_variant_id = :v)"""), {"v": vid})
                db.execute(text(f"""DELETE FROM albums a WHERE a.id = :a
                                      AND {ALBUM_HELD_BY_NOTHING.format(al='a')}"""),
                           {"a": v.album_id})
            if table == "media_files":
                db.execute(text("UPDATE media_files SET content_at = now() WHERE id = ANY(:f)"),
                           {"f": [f for f, *_ in files]})
        albums.forget(v.directory_path)
        if not due or due[0][0] != vid:
            albums.apart.discard(vid)
        moved += len(files)
    return moved


# The copies that hold files, with the album tags those carry
_COPY_TAGS_SQL = """
    SELECT al.id::text AS album, al.title, av.id AS copy, av.directory_path, av.hqp_endpoint_id,
           av.raw_title, av.raw_artist, f.tags, f.files
      FROM albums al JOIN album_variants av ON av.album_id = al.id
      JOIN LATERAL (
           SELECT array_agg(DISTINCT raw_album) FILTER (WHERE raw_album <> '') AS tags, count(*) AS files
             FROM (SELECT raw_album FROM media_files WHERE album_variant_id = av.id
                   UNION ALL
                   SELECT raw_album FROM hqp_library_files WHERE album_variant_id = av.id) t) f ON f.files > 0
     WHERE NOT al.loose AND av.raw_title IS NOT NULL AND av.raw_artist IS NOT NULL {those}
     ORDER BY al.id, av.id"""

# Those of the albums their files' tags name: with no release group, or with
# one the AI canon gave, which leaves the title
_TAG_NAMED_SQL = _COPY_TAGS_SQL.format(those="""AND al.id = ANY(CAST(:a AS uuid[]))
       AND (al.musicbrainz_id IS NULL OR al.mb_match_confidence = 'ai')""")

# A folder of these copies holds a copy of that album already. The folder rule
# keeps the two apart, and would part them again at every re-read
_BESIDE_SQL = """
    SELECT 1 FROM album_variants mine JOIN album_variants av ON av.directory_path = mine.directory_path
       AND av.hqp_endpoint_id IS NOT DISTINCT FROM mine.hqp_endpoint_id
     WHERE mine.id = ANY(:v) AND av.album_id = :a LIMIT 1"""


def _inside_library(path: str) -> bool:
    import library_root
    folder = library_root.folder_of(path)
    return folder is not None and folder != path


class _DiscSet(NamedTuple):
    """A folder's copy with its siblings', as the folder rule joins them."""
    copies: List[int]
    files: int
    title: str          # what their files' tags call the album
    shared: bool        # ... each of them, or their folder; else it is the first of the discs' titles
    marked: bool        # shared by tags that differ: spelled as the first of them, not as the disc that came first
    told_by: Set[str]   # what those tags call it disc by disc (disc_names)


def _disc_sets(copies: Sequence[Any]) -> List[_DiscSet]:
    """Copies (_COPY_TAGS_SQL) by the set they are discs of, with the title
    their files' album tags give it (album_identity.shared_title). A copy
    titled by its folder and not by a tag stands with that title. Tags that
    name no album leave the name to the folder the discs lie in, and tags that
    differ by more than a disc's mark to the first of the discs' titles: never
    to the disc that came first."""
    sets: Dict[tuple, list] = defaultdict(list)
    for c in copies:
        parent = c.directory_path.rstrip("/").rpartition("/")[0]
        sets[(c.hqp_endpoint_id, parent, group_key(c.raw_title, c.raw_artist))].append(c)
    out = []
    for (endpoint, _parent, (key, _credit)), discs in sets.items():
        tags: Set[str] = set()
        for c in discs:
            own = [t for t in c.tags or () if group_key(t, None)[0] == key]
            by_tag = normalize(c.raw_title) in {normalize(t) for t in own}
            tags.update(own if by_tag else [c.raw_title])
        told_by = set().union(*map(disc_names, tags))
        named = shared_title(tags)
        if "" in told_by:
            root = min((copy_root(c.directory_path) for c in discs), key=len)
            # an HQPlayer's library tells no folder of its own as its root
            folder = folder_title(root, discs[0].raw_artist,
                                  _inside_library if endpoint is None else lambda _path: True)
            if folder is not None:
                told_by.add(normalize(folder))
                named = folder if named == "" else named
        out.append(_DiscSet([c.copy for c in discs], sum(c.files for c in discs),
                            named or min(c.raw_title for c in discs), bool(named),
                            bool(named) and len(tags) > 1, told_by))
    return out


def disc_titles(db: Session) -> Dict[int, str]:
    """{copy: what its files' tags, with its other discs', call its album},
    for every copy that holds files."""
    return {copy: s.title for s in _disc_sets(db.execute(text(_COPY_TAGS_SQL.format(those=""))).all())
            for copy in s.copies}


class _Renaming(NamedTuple):
    title: str                              # what the album is called
    to: List[Tuple[str, str, List[int]]]    # (album id, title, copies) it is to be, the largest part first


def _disc_names_due(db: Session, album_ids: Iterable[str], shared_only: bool = False) -> Dict[str, _Renaming]:
    """The albums of ``album_ids`` whose files' tags name them otherwise than
    they are called. One called something no disc of it says has that name
    from the canon, and keeps it. The title is part of the id, made with the
    credit the album's own id was made with: its artist's name, else the
    tags'. ``shared_only`` is name_by_discs's."""
    due: Dict[str, _Renaming] = {}
    taken: Set[str] = set()     # the free names given here, to the first album by its id
    for part in id_batches(sorted({str(a) for a in album_ids})):
        rows = defaultdict(list)
        for r in db.execute(text(_TAG_NAMED_SQL), {"a": part}):
            rows[r.album].append(r)
        artists = defaultdict(list)
        for r in db.execute(text("""
                SELECT aa.album_id::text AS album, ar.name FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id
                 WHERE aa.album_id = ANY(CAST(:a AS uuid[])) AND aa.role = 'primary'
                 ORDER BY aa.album_id, ar.id"""), {"a": list(rows)}):
            artists[r.album].append(r.name)
        for album, copies in rows.items():
            title = copies[0].title
            credits = artists[album] + sorted({c.raw_artist for c in copies})
            credit = next((c for c in credits if str(album_uuid(title, c)) == album), credits[0])
            names: Dict[str, str] = {}
            to: Dict[str, List[int]] = defaultdict(list)
            size: Counter = Counter()
            for s in _disc_sets(copies):
                asked = s.told_by & disc_names(title) and (s.shared or not shared_only)
                target = named = str(album_uuid(s.title, credit)) if asked else album
                if target != album and db.execute(text(_BESIDE_SQL), {"v": s.copies, "a": target}).scalar():
                    target = album
                if target != album or (asked and named == album and s.marked and not shared_only):
                    names[target] = min(s.title, names.get(target, s.title))
                to[target] += s.copies
                size[target] += s.files
            names.setdefault(album, title)
            if set(to) == {album} and names[album] == title:
                continue
            order = sorted(to, key=lambda a: (-size[a], a != album, a))
            if shared_only:
                stands = order[0] in taken or db.execute(
                    text("SELECT 1 FROM albums WHERE id = :a"), {"a": order[0]}).scalar()
                if stands or len(order) > 1:
                    logger.info("album %r stays called so, not %s: %s", title,
                                " and ".join(repr(names[a]) for a in order if a != album),
                                "its copies would be two albums" if len(order) > 1 else "a card has that name")
                    continue
                taken.add(order[0])
            due[album] = _Renaming(title, [(a, names[a], to[a]) for a in order])
    return due


def _albums_of(db: Session, copies: Iterable[int]) -> Set[str]:
    """The albums the copies are of now."""
    out: Set[str] = set()
    for part in id_batches(sorted(copies)):
        out.update(db.execute(text("SELECT DISTINCT album_id::text FROM album_variants WHERE id = ANY(:v)"),
                              {"v": part}).scalars())
    return out


def name_by_discs(db: Session, album_ids: Iterable[str], touched_albums: Optional[Set[str]] = None,
                  shared_only: bool = False) -> int:
    """The albums whose files changed, each under the title its files' tags
    give it (DISC-NAME-1, B-648): the first disc read made the album under its
    own tag, "X (CD2)", and the disc that joined it left the name as it was.
    The title is a function of the files an album holds — whichever disc came
    first, or alone and the other a day later, the album is the same; with a
    single disc left it is that disc's album again, as a first scan would make
    it. So whatever changes which files an album holds, or their album tags,
    asks here in the transaction that changes them.

    The album is re-keyed, and everything that names it follows
    (canon.identity.rename_albums: the names of a round are one answer, so two
    that trade their marks stay two); where another card has that name already
    the two are one album in two copies, as two folders of one tag are. Where
    the copies of an album belong in two, it goes with the larger part, and the
    others get their own with the sessions played from their files.
    ``touched_albums`` takes the ids they have now. An album of a release group
    is called what MusicBrainz calls it, and is not asked.
    Tags that spell the shared name two ways give one id: it is spelled as the
    first of them by the alphabet.
    A card those files make a leftover goes first (canon.identity.
    fold_left_cards), so it is met by no name.
    ``shared_only`` is the one-time step's, which changes a name and nothing
    more: an album is renamed only where its discs' tags share another name
    than it has, for all its copies, and no card has that name — anyone's,
    owned or only listed, for it may stand for another record, and what it
    took in would not be parted from it again. The first of titles that share
    none is no better a name, and a spelling is no other name. Returns how many
    albums were renamed."""
    from canon.album_titles import _sessions_follow
    from canon.identity import _merge_album_variants, fold_left_cards, rename_albums
    from transliterate import latinize
    if not shared_only:
        fold_left_cards(db, files_of=album_ids)
    due = _disc_names_due(db, album_ids, shared_only)
    # the cards that stood under the name already
    met = rename_albums(db, {album: to[0][:2] for album, (_title, to) in due.items()}, retagged=True)
    for title, to in due.values():
        (main, _called, _copies), *others = to
        for own, its_title, copies in others:
            met.update(db.execute(text("SELECT id::text FROM albums WHERE id = :a"), {"a": own}).scalars())
            db.execute(text("""
                INSERT INTO albums (id, title, title_latin, release_year, label, catalog_number)
                SELECT :a, :t, :tl, release_year, label, catalog_number FROM albums WHERE id = :m
                ON CONFLICT (id) DO NOTHING"""), {"a": own, "t": its_title, "tl": latinize(its_title), "m": main})
            db.execute(text("""INSERT INTO album_artists (album_id, artist_id, role)
                               SELECT :a, artist_id, role FROM album_artists WHERE album_id = :m
                               ON CONFLICT DO NOTHING"""), {"a": own, "m": main})
            _merge_album_variants(db, own, variant_ids=copies)
            for sink in (LOCAL_FILES, FileSink("hqplayer")):
                files = db.execute(text(f"SELECT id FROM {sink.files_table} WHERE album_variant_id = ANY(:v)"),
                                   {"v": copies}).scalars().all()
                _sessions_follow(db, sink, files, [main])
        now = {a for a, _title, _copies in to}
        derive_filetag_genres(db, now)
        if touched_albums is not None:
            touched_albums.update(now)
        logger.info("album %r is called %s now, by its discs' tags", title,
                    " and ".join(repr(name) for _a, name, _copies in to))
    if met:                     # spelled by all the discs it has now
        name_by_discs(db, met, touched_albums)
    return len(due)


def backfill_variant_groups(cur) -> int:
    """The raw group every copy was minted under — its title
    (album_variants.raw_title, not written before 2026-09-28) and its album
    credit (raw_artist, new) — for copies made before they were kept: what
    the folder rule makes of each folder's rows by their stored tags (the
    classification an import runs), the most common among a copy's files.
    Without it a copy the canon has moved since would not be found by its
    group, and the next file of its folder would mint a second album beside
    it — or its first re-read would move it back to the raw key. Idempotent:
    only a missing title or credit is written. Returns how many copies."""
    out = 0
    for table, path_col, cue in (("media_files", "file_path", "f.cue_start_seconds"),
                                 ("hqp_library_files", "hqp_path", "NULL::float")):
        cur.execute(f"""
            SELECT av.id, av.directory_path, f.{path_col}, f.raw_album, f.disc_number,
                   f.track_number, f.raw_album_artist, f.raw_artist, f.raw_track_name, {cue},
                   av.hqp_endpoint_id
              FROM album_variants av JOIN {table} f ON f.album_variant_id = av.id
             WHERE av.raw_artist IS NULL OR av.raw_title IS NULL
             ORDER BY av.directory_path""")
        # one folder of one library: two HQPlayers' alike layouts are two
        by_dir: Dict[Tuple[str, Optional[int]], list] = defaultdict(list)
        for row in cur.fetchall():
            by_dir[(row[1], row[10])].append(row)
        groups: Dict[int, Dict[Tuple[str, str], int]] = defaultdict(lambda: defaultdict(int))
        for (d, _endpoint), rows in by_dir.items():
            plain = [r for r in rows if r[9] is None]
            files = [{"album": r[3], "disc": r[4], "track": r[5], "artist_key": r[6] or r[7],
                      "path": r[2]} for r in plain]
            # what the copy was minted under: the rule before SINGLES-1,
            # whose step (loose_tracks_v1) moves what the rule makes loose
            assignment = assign_dir_albums(d, files, nominate=False) if files else None
            for r in rows:
                if r[9] is None and assignment is not None:
                    title, credit = assignment[r[2]][:2]
                else:
                    title, credit = _own_assignment(r[3], r[8], r[6], r[7])
                if title and credit:
                    groups[r[0]][(title, credit)] += 1
        for vid, counted in groups.items():
            title, credit = sorted(counted.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            cur.execute("""UPDATE album_variants SET raw_title = COALESCE(raw_title, %s),
                                                     raw_artist = COALESCE(raw_artist, %s)
                            WHERE id = %s AND (raw_title IS NULL OR raw_artist IS NULL)""",
                        (title, credit, vid))
            out += cur.rowcount
    return out


def move_loose_tracks() -> Dict[str, int]:
    """The rows the folder rule makes an artist's loose tracks since
    SINGLES-1 (2026-12-14), moved there once through move_albums, the one
    mover, as a scan's re-read of their folders would move them (the data
    step loose_tracks_v1). The rule runs over each whole folder from the
    rows' stored tags, as _classify_dirs runs it — no file is read — with the
    canon's verdict on the folder's copies (bound_files). Only the rows it
    makes loose move: an older scan's other differences (a copy credited to
    its first file's artist) are each folder's next re-read's. The folders a
    part at a time (db_pool.ID_BATCH, MEM-BOUND-1), each part's moves and the
    filetag genres of the albums they touched in one transaction, so a run
    cut short leaves no album whose genres its files no longer make.
    Idempotent: a second run finds every loose row in its artist's loose
    tracks."""
    stats = {"copies": 0, "files": 0}
    sinks = [LOCAL_FILES] + [FileSink("hqplayer", r["e"]) for r in db_query(
        "SELECT DISTINCT hqp_endpoint_id AS e FROM album_variants WHERE location = 'hqplayer'"
        " AND hqp_endpoint_id IS NOT NULL")]
    touched_all: Set[str] = set()
    for sink in sinks:
        local = sink.location == "local"
        path_col = "file_path" if local else "hqp_path"
        cue_filter = "AND f.cue_start_seconds IS NULL AND f.absent_since IS NULL" if local else ""
        dirs = [r["d"] for r in db_query(
            "SELECT DISTINCT directory_path AS d FROM album_variants"
            " WHERE hqp_endpoint_id IS NOT DISTINCT FROM %(e)s ORDER BY 1", {"e": sink.hqp_endpoint_id})]
        for part in id_batches(dirs):
            by_dir: Dict[str, list] = defaultdict(list)
            for r in db_query(f"""
                SELECT f.id, av.id AS vid, av.directory_path AS d, av.raw_title, av.raw_artist,
                       f.raw_album, f.disc_number, f.track_number, f.raw_album_artist,
                       f.raw_artist AS artist, f.{path_col} AS file_path
                  FROM album_variants av JOIN {sink.files_table} f ON f.album_variant_id = av.id
                 WHERE av.directory_path = ANY(%(d)s)
                   AND av.hqp_endpoint_id IS NOT DISTINCT FROM %(e)s {cue_filter}""",
                              {"d": part, "e": sink.hqp_endpoint_id}):
                by_dir[r["d"]].append(r)
            bound = bound_files(by_dir, sink)
            moves: Dict[int, List[Tuple[int, str, str, Optional[int]]]] = {}
            for d, rows in by_dir.items():
                files = [{"album": r["raw_album"], "disc": r["disc_number"], "track": r["track_number"],
                          "artist_key": r["raw_album_artist"] or r["artist"], "artist": r["artist"],
                          "path": r["file_path"]} for r in rows]
                assignment = assign_dir_albums(d, files, bound.get(d))
                if assignment is None:
                    continue
                for r in rows:
                    title, credit = assignment[r["file_path"]][:2]
                    if (title == LOOSE and r["raw_title"] is not None and r["raw_artist"] is not None
                            and group_key(r["raw_title"], r["raw_artist"]) != group_key(title, credit)):
                        moves.setdefault(r["vid"], []).append((r["id"], title, credit, r["disc_number"]))
            if not moves:
                continue
            touched: Set[str] = set()
            with get_db_context() as db:
                stats["files"] += move_albums(moves, sink, touched, db)
                derive_filetag_genres(db, touched)
                db.commit()
            stats["copies"] += len(moves)
            touched_all |= touched
    stats["albums_touched"] = len(touched_all)
    return stats


def _int_or_none(value) -> Optional[int]:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


# The revision of what the reader takes from a file's tags. A file read
# under an older one is read again by the next scan, in place, as a changed
# file is: a reader that sees more (TITLE's values joined, the barcode)
# reaches every file once (CANON-CLASSICAL-DESIGN §1). Rev 1: 2026-11-18;
# rev 2, 2026-11-21: the composers (CREDITS-1-DESIGN §5); rev 3, 2026-11-22:
# a placeholder composer is none, a comma list its writers (§12.6); rev 4,
# 2026-12-24: an APEv2's track, disc and year (B-587). Which rows a revision has
# read again is _READ_BY_OLDER's to say.
TAGS_READ_REV = 4


def reread_due(folder: str) -> bool:
    """No walk of the whole folder (its stored path) has read it under this
    reader, or handed in its pictures (folder_pictures), yet — and one under
    this reader has something to read there: a row an older one read less of,
    or a file left out for what this one may take. A folder no walk has read
    under any has everything. Each folder's word is its own row's: one that is
    away stays due, and asks for no walk of the others. One with no row is no
    folder of the library's (the start writes a setup node's before its watch:
    library_root.apply)."""
    with get_db_context() as db:
        return bool(db.execute(text(f"""
            SELECT coalesce(f.pictures_seen_rev, 0) < :seen OR f.tags_read_rev IS NULL
                OR f.tags_read_rev < :rev AND (
                   EXISTS (SELECT 1 FROM media_files mf
                            WHERE starts_with(mf.file_path, rtrim(f.path, '/') || '/') AND {_READ_BY_OLDER})
                OR EXISTS (SELECT 1 FROM library_left_out l
                            WHERE starts_with(l.folder || '/', rtrim(f.path, '/') || '/')))
              FROM library_folders f WHERE f.path = :f"""),
            {"f": folder, "rev": TAGS_READ_REV, "seen": folder_pictures.SEEN_REV}).scalar())


def read_again(db: Session) -> None:
    """Every folder is due (reread_due): rows are marked to be read again that
    a walk of their folder has read already. The caller commits."""
    db.execute(text("UPDATE library_folders SET tags_read_rev = NULL"))


def _utf8_or_nothing(value: APETextValue, data: bytes) -> None:
    try:
        value.value = data.decode("utf-8")
    except UnicodeDecodeError:
        value.value = ""


# APEv2's text is UTF-8, and mutagen refuses the whole file for one item that
# is not (a genre an old tagger wrote in cp1251): such an item says nothing,
# and the file keeps the rest of its tags.
APETextValue._parse = _utf8_or_nothing

# What a tag's column holds of it, in characters; a composer waits for its
# derive as written (credits._names_of), in an index entry of 2 712 bytes.
_TAG_WIDTHS = {"title": Track.title.type.length, "artist": Artist.name.type.length,
               "album": Album.title.type.length, "album_artist": Artist.name.type.length,
               "label": Album.label.type.length, "catalog_number": Album.catalog_number.type.length,
               "isrc": MediaFile.isrc.type.length}
_COMPOSER_BYTES = 2600
# No album numbers so far: what is past it is a barcode or a broken tag. The
# canon counts the positions a copy lacks up to the count its files declare.
_NUMBER_MAX = 9999


def fit_tags(md: Dict[str, Any]) -> Dict[str, Any]:
    """A file's tags as their columns take them: a value that does not fit is
    left out whole, as if the file did not have it, so an odd tag costs that
    tag and never the file; a track, a disc or a total past _NUMBER_MAX is no
    number. Nothing is cut: of a title, an artist or an album
    a cut value would mint the identity of a name nobody wrote, and of the
    others it would say what the file does not. A list is split before it is
    measured, a genre tag at its genres (_genres_of). A title, or the last of
    the artists, left out is what keeps a file out: ``too_long`` names what
    went for its length, and the file is said with that reason (left_out).
    Every reader hands its metadata through here: the scan's and the
    HQPlayer library's."""
    long = set()
    for key, value in md.items():
        if isinstance(value, str) and key in _TAG_WIDTHS and len(value) > _TAG_WIDTHS[key]:
            long.add(key)
    # a cue sheet's text may hold a NUL, which no text column takes
    out = long | {key for key in (*_TAG_WIDTHS, "date", "genre") if "\x00" in (md.get(key) or "")}
    out |= {key for key in ("track_number", "track_total", "disc_total")
            if not 0 <= (md.get(key) or 0) <= _NUMBER_MAX}
    fitting = {**md, **dict.fromkeys(out), "too_long": long}
    if "title" in out and md.get("cue_start_seconds") is not None:
        fitting["title"] = cue_sheet.numbered(md["track_number"])
    if not 0 <= (md.get("disc_number") or 0) <= _NUMBER_MAX:
        fitting["disc_number"] = 1              # as a disc number that is no number
    fitting["composers"] = [c for c in md.get("composers") or []
                            if len(c.encode()) <= _COMPOSER_BYTES and "\x00" not in c]
    if out:
        logger.info("Tags left out of %s, which do not fit: %s", md.get("file_path"), ", ".join(sorted(out)))
    return fitting


class TagNames(NamedTuple):
    """What a tag is called in each kind of container."""
    vorbis: Tuple[str, ...]             # FLAC, Ogg
    id3: Tuple[str, ...]                # MP3, WAV, AIFF, DSF, DFF, TTA
    mp4: Tuple[str, ...]                # M4A
    ape: Tuple[str, ...]                # APE, WavPack; beside ID3's in an MP3, a TTA


# Every tag the scan reads, by its names, the first that says something taken.
# APEv2's own are the format's list (Track, Year, Catalog, EAN/UPC) and its
# taggers' (Disc, Album Artist, Label), upper and lower case alike; until
# 2026-12-24 it was asked for the Vorbis names alone, and no APE or WavPack
# file had a number, a disc or a date (B-587). An ID3 with no TIT2 may say its
# title in a text frame of the user's (TXXX, since 2026-12-24, B-594).
TAG_NAMES = {
    "title": TagNames(("title",), ("TIT2", "TXXX:TITLE"), ("\xa9nam",), ("title",)),
    "artist": TagNames(("artist",), ("TPE1",), ("\xa9ART",), ("artist",)),
    "album": TagNames(("album",), ("TALB",), ("\xa9alb",), ("album",)),
    "album_artist": TagNames(("albumartist", "album artist"), ("TPE2",), ("aART",),
                             ("albumartist", "album artist")),
    "genre": TagNames(("genre",), ("TCON",), ("\xa9gen",), ("genre",)),
    "date": TagNames(("date",), ("TDRC",), ("\xa9day",), ("date", "year")),
    "track_number": TagNames(("tracknumber",), ("TRCK",), ("trkn",), ("tracknumber", "track")),
    "track_total": TagNames(("tracktotal", "totaltracks"), (), (), ("tracktotal", "totaltracks")),
    "disc_number": TagNames(("discnumber",), ("TPOS",), ("disk",), ("discnumber", "disc")),
    "disc_total": TagNames(("disctotal", "totaldiscs"), (), (), ("disctotal", "totaldiscs")),
    "label": TagNames(("label", "publisher"), ("TPUB",), (), ("label", "publisher")),
    "catalog_number": TagNames(("catalognumber",), (), (), ("catalognumber", "catalog")),
    "isrc": TagNames(("isrc",), ("TSRC",), (), ("isrc",)),
    "barcode": TagNames(("barcode", "upc", "ean"), (), (), ("barcode", "upc", "ean", "ean/upc")),
    "composers": TagNames(("composer",), ("TCOM",), ("\xa9wrt",), ("composer",)),
}

# The formats mutagen reads the ID3 of alone, and taggers write an APEv2 to too.
_APE_BESIDE_ID3 = {".mp3", ".tta"}
_ID3_OUGHT_TO_NAME = ("title", "artist", "album", "track_number")


def _names_in(tags, field: str) -> Tuple[str, ...]:
    names = TAG_NAMES[field]
    if isinstance(tags, APEv2):
        return names.ape
    if isinstance(tags, ID3):
        return names.id3
    if isinstance(tags, MP4Tags):
        return names.mp4
    return names.vorbis


def _said_in(tags, name: str):
    """The value under a name; a user's text frame (TXXX) by its own, in any
    case: taggers write TITLE, title and Title."""
    if name.startswith("TXXX:"):
        return next((f for f in tags.getall("TXXX") if f"TXXX:{f.desc.upper()}" == name), None)
    return tags.get(name)


def file_tags(path: Path, audio) -> list:
    """A file's tags, in the order they are asked: its container's own, then
    the APEv2 an MP3 or a TTA carries beside its ID3 — read (one more look at
    the file's end) only where the ID3 leaves out what the file is known by.
    A damaged one says nothing, and the file keeps its ID3."""
    tags = [audio.tags] if audio.tags is not None else []
    if path.suffix.lower() in _APE_BESIDE_ID3 and not all(tag_values(tags, f) for f in _ID3_OUGHT_TO_NAME):
        try:
            tags.append(APEv2(path))
        except APETagError:
            pass
    return tags


def _values_by_name(tags: list, field: str) -> Iterator[List[str]]:
    """A tag's values under each of its names that has any, in the names'
    order, as the container keeps them, empty ones dropped: a Vorbis field
    list, an ID3 frame's text list (a v2.4 multi-value frame — its `str()`
    joins with NUL, which PostgreSQL refuses; v2.3's `/` is never split), an
    MP4 atom list (a trkn/disk pair keeps its first number), an APE item's
    NUL-separated values (a binary item is no text)."""
    for container in tags:
        for name in _names_in(container, field):
            val = _said_in(container, name)
            if not val or isinstance(val, APEBinaryValue):
                continue
            if hasattr(val, "text"):
                items = val.text
            elif isinstance(val, str) or not isinstance(val, Sequence):
                items = [val]
            else:
                items = val
            out = []
            for item in items:
                if isinstance(item, tuple):
                    item = item[0]
                out += [v for v in str(item).split("\x00") if v.strip()]
            if out:
                yield out


def tag_values(tags: list, field: str) -> List[str]:
    """A tag's values: the first of file_tags' list that has the tag, by the
    first of its names there, gives all of them."""
    return next(_values_by_name(tags, field), [])


def composer_names(tags: list) -> List[str]:
    """The composers a file's tags name (CREDITS-1-DESIGN §2.1–§2.3): every
    COMPOSER field (Vorbis, APE), every TCOM value (ID3v2.4's list — v2.3
    has none, and its spec separates the composers of one string with `/`),
    every ©wrt; a publishing credit read away as from an artist
    (without_rights_societies); split on `;` and a spaced ` / `, no
    placeholder among them (credits.split_names)."""
    for container in tags:
        values = [v for v in map(without_rights_societies, tag_values([container], "composers")) if v]
        if values:
            version = getattr(container, "version", None)
            if isinstance(version, tuple) and version[:2] < (2, 4):
                values = [part for v in values for part in v.split("/")]
            return split_names(values)
    return []


def joined_title(values: List[str]) -> Optional[str]:
    """TITLE's values as one title, `Work: Movement` — MusicBrainz's form of
    a classical title, which the matcher compares recording names with
    (CANON-CLASSICAL-DESIGN §1.1). A value equal to the one before it is
    skipped; one that starts with the one before it and a separator
    replaces it (`["Work", "Work: Movement"]`). One value stays as it is."""
    parts: List[str] = []
    for v in values:
        if parts:
            prev = normalize(parts[-1])
            if normalize(v) == prev:
                continue
            head = v[:len(parts[-1])]
            if normalize(head) == prev and re.match(r"\s*[:\-–—/,;.]", v[len(parts[-1]):]):
                parts[-1] = v
                continue
        parts.append(v)
    return ": ".join(parts) if parts else None


# Rights societies (TONO, GEMA, JASRAC, …): MusicBrainz's labels of that
# type with their aliases, folded, less the labels it types so that are not
# (scripts/make_rights_societies.py; every node has the list, dump or not). A
# publishing credit is no artist (CANON-CLASSICAL-DESIGN §4.2, §12.9, D4).
_RIGHTS_SOCIETIES = frozenset(json.loads(
    (Path(__file__).resolve().parent / "rights_societies" / "rights_societies.json")
    .read_text(encoding="utf-8"))["names"])


def without_rights_societies(value: Optional[str]) -> Optional[str]:
    """An ARTIST or ALBUMARTIST value as the artist it names. The rule reads
    the publishing-credit form alone, parts joined by ` / ` ("TONO /
    Manuscript": the society, then the publication status): a value whose
    part before ` / ` is a rights society reads as absent, and a society after
    one is dropped. No other separator voids or drops anything — "Cash,
    Johnny" and "Cash & Carry" are artists (CASH is Hong Kong's society) — and
    a whole value that is only a society's name ("Tono" is an artist too)
    stays (§12.9, Q17)."""
    if not value:
        return value
    pieces = value.split(" / ")
    if len(pieces) == 1:
        return value
    if normalize(pieces[0]) in _RIGHTS_SOCIETIES:
        return None
    return " / ".join([pieces[0]] + [p for p in pieces[1:] if normalize(p) not in _RIGHTS_SOCIETIES]).strip()


def _barcode(value: Optional[str]) -> Optional[str]:
    """The barcode's digits (BARCODE, else UPC, else EAN): taggers write it
    spaced, dashed or with a leading apostrophe."""
    digits = re.sub(r"\D", "", value or "")
    return digits or None


def _declared_totals(tags: list) -> Tuple[Optional[int], Optional[int]]:
    """The track and disc totals the file's own tags declare — "n/N" in the
    number tags (Vorbis, ID3 TRCK/TPOS, MP4 trkn/disk, APE), or TRACKTOTAL /
    TOTALTRACKS and DISCTOTAL / TOTALDISCS. None where nothing declares one:
    an album whose files declare nothing is complete as soon as it is read
    (few tracks is no incomplete album)."""
    def total_of(number_field, total_field):
        for values in _values_by_name(tags, total_field):
            if n := _int_or_none(values[0]):
                return n
        for container in tags:
            if isinstance(container, MP4Tags):
                pair = container.get(TAG_NAMES[number_field].mp4[0])
                if pair and isinstance(pair[0], tuple) and len(pair[0]) > 1:
                    return _int_or_none(pair[0][1])
            for number in tag_values([container], number_field)[:1]:
                if "/" in number:
                    return _int_or_none(number.split("/", 1)[1])
        return None
    return total_of("track_number", "track_total"), total_of("disc_number", "disc_total")


class LibraryScanner:
    """Scanner for music library audio files."""

    def __init__(self, library_path: Optional[str] = None):
        """A scanner of the library's folders — or of the one folder
        `library_path` names, walked alone (a stored or a local path)."""
        import library_root
        self.folders = [library_root.stored(library_path)] if library_path else library_root.paths()
        if not self.folders:
            # no folder at all: nothing to walk — never the working directory
            raise ValueError("No music folder is chosen")
        # Host paths of the last FULL discovery and the folders it could not
        # read, for the prune that closes a scan run (see scan_and_import).
        self.last_disk_paths: Optional[Set[str]] = None
        self.last_unread: List[str] = []
        # The scopes whose folder was gone at the last walk (find_audio_files).
        self.last_gone: List[str] = []
        # The scopes the last scan walked and when it began, and the folders of
        # its scope that did not answer — not walked, named in its outcome
        self.last_scopes: List[Tuple[str, bool]] = []
        self.last_began: Optional[datetime] = None
        self.last_out: List[str] = []
        # The files the last scan met and did not add, by host path with the
        # reason (left_out), and those it left to a writer; its walk: the
        # audio files' walk paths by host path, and their stats by walk path
        self.last_not_taken: Dict[str, str] = {}
        self.last_held: Set[str] = set()
        # The images it met whose slices the catalogue holds and whose cue
        # sheet gives no track any more, by stored path: left as they are,
        # for a Rescan's question (plan_prune)
        self.last_uncut: Set[str] = set()
        self._walked: Dict[str, Path] = {}
        self._walked_folders: Set[str] = set()
        self._walk_stats: Dict[str, file_stat.FileStat] = {}

    @staticmethod
    def extract_metadata(file_path: Path) -> Optional[Dict[str, Any]]:
        """
        Extract metadata from audio file.

        Returns:
            Dictionary with extracted metadata or None if failed.
        """
        try:
            # The stat before the read: a write during the read moves the
            # file's stat away from the one recorded, so the next comparison
            # reads it again — taken after, it could name a version the tags
            # were not read from (LIBRARY-WATCH-DESIGN §6.1).
            stat = file_stat.stat_of(str(file_path))
            birth_ns = file_stat.birth_ns(str(file_path))
            suffix = file_path.suffix.lower()
            audio = (WavPack(file_path) if suffix == ".wv" else FLAC(file_path) if suffix == ".fla"
                     else mutagen.File(file_path))
            if audio is None:
                logger.warning(f"Unsupported format: {file_path}")
                return None

            file_format = audio_format(suffix)

            # Audio properties — not all formats expose all fields
            info = audio.info if hasattr(audio, 'info') and audio.info else None
            bit_depth = None
            if info and hasattr(info, 'bits_per_sample'):
                bit_depth = info.bits_per_sample

            tags = file_tags(file_path, audio)

            def get_tag(field: str) -> Optional[str]:
                return next(iter(tag_values(tags, field)), None)

            metadata = {
                # File information — translate to native OS path for DB storage
                "file_path": settings.translate_to_host_path(str(file_path.absolute())),
                "file_size_bytes": stat.size,
                "stat": stat,
                # when the file came onto this disk; None where the disk keeps
                # no birth (a 9p or drvfs bind): the first read stands in
                "arrived_at": (datetime.fromtimestamp(birth_ns / 1e9, tz=timezone.utc)
                               if birth_ns is not None else None),
                "file_format": file_format,
                "file_modified_at": datetime.fromtimestamp(stat.mtime_ns / 1e9, tz=timezone.utc),
                "is_lossless": check_lossless(file_format),

                # Audio properties
                "duration_seconds": round(info.length, 2) if info else None,
                "sample_rate": info.sample_rate if info and hasattr(info, 'sample_rate') else None,
                "bit_depth": bit_depth,
                "channels": info.channels if info and hasattr(info, 'channels') else None,
                "bitrate": int(info.bitrate / 1000) if info and hasattr(info, 'bitrate') and info.bitrate else None,

                # Metadata tags — universal across formats
                "title": joined_title(tag_values(tags, "title")),
                "artist": without_rights_societies(get_tag("artist")),
                "album": get_tag("album"),
                "album_artist": without_rights_societies(get_tag("album_artist")),
                "genre": get_tag("genre"),
                "date": get_tag("date"),
                "track_number": get_tag("track_number"),
                "disc_number": get_tag("disc_number") or "1",
                "label": get_tag("label"),
                "catalog_number": get_tag("catalog_number"),
                "isrc": get_tag("isrc"),
                "barcode": _barcode(get_tag("barcode")),
                "composers": composer_names(tags),
                "picture": covers.embedded_id(audio),
            }

            metadata["track_total"], metadata["disc_total"] = _declared_totals(tags)

            # Parse track number (handle "1/12" format and vinyl "A1"/"B02")
            if metadata["track_number"]:
                track_num = str(metadata["track_number"]).split("/")[0]
                try:
                    metadata["track_number"] = int(track_num)
                except ValueError:
                    # Vinyl side notation: A=side1, B=side2, C=side3, D=side4, ...
                    # e.g. A1->track 1 disc 1, B02->track 2 disc 2, C03->track 3 disc 3
                    vinyl_match = re.match(r'^([A-Za-z])0*(\d+)$', track_num)
                    if vinyl_match:
                        side = vinyl_match.group(1).upper()
                        metadata["track_number"] = int(vinyl_match.group(2))
                        metadata["disc_number"] = ord(side) - ord('A') + 1
                    else:
                        metadata["track_number"] = None

            # Parse disc number (skip if already set by vinyl notation above)
            if metadata["disc_number"] and not isinstance(metadata["disc_number"], int):
                disc_num = str(metadata["disc_number"]).split("/")[0]
                try:
                    metadata["disc_number"] = int(disc_num)
                except ValueError:
                    metadata["disc_number"] = 1

            # Parse year from date
            if metadata["date"]:
                year_match = re.search(r'\d{4}', str(metadata["date"]))
                if year_match:
                    metadata["release_year"] = int(year_match.group())
                else:
                    metadata["release_year"] = None
            else:
                metadata["release_year"] = None

            return metadata

        except MutagenError as e:
            logger.error(f"Failed to read {file_path}: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error reading {file_path}: {e}")
            return None

    def find_audio_files(
        self,
        limit: Optional[int] = None,
        cancel_check: Optional[callable] = None,
        scopes: Optional[Sequence[Tuple[str, bool]]] = None,
        stats: Optional[Dict[str, "file_stat.FileStat"]] = None,
        gone: Optional[List[str]] = None,
        pictures: Optional[Dict[str, "folder_pictures.Seen"]] = None,
        not_taken: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[Path], List[Path], List[str]]:
        """
        Recursively find all audio files (and cue sheets) in the scanner's
        folders, or in `scopes`.

        Args:
            limit: Maximum number of audio files to return (for testing).
            cancel_check: Optional callable returning True if the
                          enclosing scan was cancelled. Discovery can
                          take minutes on a large library over drvfs;
                          checking per folder lets a Cancel tap take
                          effect immediately instead of waiting until
                          extraction phase.
            scopes: (folder, recursive) pairs to walk — stored paths, each
                    inside a folder of the scanner (a folder a watcher
                    found changed, a folder of the library); a folder not
                    recursive is listed alone. None: every folder, whole.
            stats: filled with each audio file's and cue sheet's stat by
                   its walk path (file_stat: from the listing on POSIX, the
                   one handle Windows needs for the change time).
            gone: filled with the scopes whose folder no longer exists —
                  every file the catalogue holds under it is missing.
            pictures: filled with the size and time of each picture that may
                  be an artist's photo or is an album's sleeve
                  (folder_pictures.candidate), by its walk path. None is
                  opened.
            not_taken: filled with what the walk passed over, by its walk
                  path, and why: an audio file in a format this node does not
                  read, or of a path that is no Unicode, which no text column
                  holds; a folder it could not list (not the library's own,
                  which has its state) and a link to one outside the library.

        Returns:
            (audio file Paths, .cue file Paths, folders that could not be
            read) — one walk collects all three. A folder it could not list
            whole (no permission, an entry whose type it could not read, a
            nested mount gone, removed mid-walk) is reported, never skipped
            in silence: nothing beneath it is in the lists, and a prune must
            not read it as deleted.
        """
        if scopes is None:
            scopes = [(folder, True) for folder in self.folders]

        audio_files: List[Path] = []
        cue_files: List[Path] = []
        unread: List[str] = []

        def stat_entry(entry, path: str) -> bool:
            if stats is None:
                return True
            try:
                stats[path] = (file_stat.stat_of(path) if sys.platform == "win32"
                               else file_stat.from_posix(entry.stat()))
            except FileNotFoundError:
                return False        # gone between the listing and its stat
            return True

        # A scandir walk of its own: Path.rglob drops a folder it may not list
        # without a word, and os.walk files a folder whose type it could not
        # read (a stale nested mount) as a plain name. Entry types come from
        # the directory listing, so a regular file costs no stat; a symlink is
        # followed to its file (rglob's is_file did the same; link_admitted
        # says where not) but never into a folder (left_out: said, where its
        # music is met nowhere else). A folder the disk keeps for itself is
        # passed over (system_folders). Absolute from the root, as every path
        # the prune compares.
        roots = {str(Path(settings.translate_to_local_path(f)).absolute()) for f in self.folders}
        folders = []
        for scope, recursive in scopes:
            if scope_admitted(scope, self.folders) is None:
                logger.warning("scan scope %s is not inside the library — not walked", scope)
                continue
            root = Path(settings.translate_to_local_path(scope))
            if not root.is_dir():
                if gone is not None:
                    gone.append(scope)
                continue
            logger.info(f"Searching for audio files in {left_out.storable(str(root))}")
            folders.append((str(root.absolute()), recursive))
        while folders:
            if cancel_check and cancel_check():
                logger.info("Discovery cancelled by user")
                break
            folder, recursive = folders.pop()
            here_audio: List[Path] = []
            here_cues: List[Path] = []
            here_pictures: Dict[str, folder_pictures.Seen] = {}
            here_not_taken: Dict[str, str] = {}
            subfolders: List[str] = []
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        if hidden_name(entry.name):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if not is_system_folder(entry.name):
                                subfolders.append(file_stat.openable(entry.path))
                        elif entry.is_symlink() and left_out.leads_to_a_folder(entry.path):
                            if not is_system_folder(entry.name) and not left_out.lies_in(entry.path, roots):
                                here_not_taken[file_stat.openable(entry.path)] = left_out.FOLDER_LINK
                        elif entry.is_file():    # not a FIFO, a socket, a dangling link
                            suffix = os.path.splitext(entry.name)[1].lower()
                            picture = pictures is not None and folder_pictures.candidate(entry.name)
                            other = suffix in left_out.OTHER_AUDIO
                            if (suffix not in AUDIO_EXTENSIONS and suffix != ".cue" and not picture
                                    and not other):
                                continue
                            path = file_stat.openable(entry.path)
                            if entry.is_symlink() and not link_admitted(path):
                                logger.warning(f"Not scanned: {left_out.storable(path)} is a link that "
                                               "leaves the folders this node reads")
                                continue
                            if other:
                                here_not_taken[path] = left_out.FORMAT
                            elif suffix == ".fla" and not_flac(path):
                                # judged by its content: one still being
                                # copied is told by its stat (keep_left_out)
                                if stat_entry(entry, path):
                                    here_not_taken[path] = left_out.FORMAT
                            elif suffix in AUDIO_EXTENSIONS:
                                if left_out.storable(path) != path:
                                    here_not_taken[path] = left_out.NAME
                                elif stat_entry(entry, path):
                                    here_audio.append(Path(path))
                            elif suffix == ".cue":
                                if stat_entry(entry, path):
                                    here_cues.append(Path(path))
                            else:
                                try:
                                    st = entry.stat()
                                except FileNotFoundError:
                                    continue
                                here_pictures[path] = folder_pictures.Seen(st.st_size, st.st_mtime_ns)
            except OSError as err:
                # A folder known in part is left out whole, with all beneath
                # it: the cue it could not see would turn its image into one
                # track and supersede the slices, and the prune keeps what
                # lies under it.
                # In a text column's words: nothing the catalogue holds lies
                # under a folder whose name is no Unicode
                unread.append(left_out.storable(folder))
                logger.warning(f"Could not read {unread[-1]}: {err}")
                if not_taken is not None and folder not in roots:
                    not_taken[folder] = left_out.why_not_listed(err)
                continue
            audio_files.extend(here_audio)
            cue_files.extend(here_cues)
            if pictures is not None:
                pictures.update(here_pictures)
            if not_taken is not None:
                not_taken.update(here_not_taken)
            if recursive:
                folders.extend((f, True) for f in subfolders)
            if limit and len(audio_files) >= limit:
                del audio_files[limit:]
                break

        logger.info(f"Found {len(audio_files)} audio files, {len(cue_files)} cue sheets"
                    + (f", {len(unread)} folders unread" if unread else ""))
        return audio_files, cue_files, unread

    def _missed(self, path: str) -> bool:
        """Whether a file the library has is not where the walk met others of
        its folder: gone, though its mark comes with the scan's end
        (_set_aside). Nothing a limited walk does not show is; of a folder it
        could not read whole it has no file (find_audio_files)."""
        return (self.last_disk_paths is not None and path not in self._walked
                and path.rpartition("/")[0] in self._walked_folders)

    def _hand_in_pictures(self, pictures: Dict[str, "folder_pictures.Seen"], unread: List[str]) -> None:
        """The walk's pictures, to be matched with the library as this round
        leaves it (artist_photo.recheck, at the scan's end). A folder that
        left during the walk handed in a part of its own: nothing of it is
        read as gone."""
        def stored(path: str) -> str:
            return settings.translate_to_host_path(path)
        judged = _still_answering(self.last_scopes)
        with get_db_context() as db:
            met = folder_pictures.saw(
                db, {stored(path): seen for path, seen in pictures.items()}, judged,
                [stored(u) for u in unread], whole=self._walked_whole(judged))
            db.commit()
        if met["changed"] or met["gone"]:
            logger.info("Pictures in the library's folders, artists' photos and sleeves: %s", met)

    def keep_left_out(self, says: bool) -> Dict[str, int]:
        """The last scan's word on the files it did not add, kept
        (left_out.record): after a whole round, once its files are in the
        library. `says`: a person's or the start's round, which may put a
        file on the list; a watcher's hands its own to the burst's end
        (left_out.Landed). Returns the counts by reason, for the outcome."""
        import library_root
        import library_watch
        scopes = _still_answering(self.last_scopes)
        unread = [settings.translate_to_host_path(u) for u in self.last_unread]
        written = library_watch.being_written()

        def arriving(host: str) -> bool:
            fp = self._walked.get(host)
            # none: its name decided, not its contents
            return fp is not None and left_out.moves(fp, self._walk_stats[str(fp)], written)

        left_out.landed.round(
            {} if says else {host: (why, fp, self._walk_stats[str(fp)] if fp is not None else None)
                             for host, why in self.last_not_taken.items() for fp in [self._walked.get(host)]},
            {host: self._walked[host] for host in self.last_held}, scopes, unread)
        with get_db_context() as db:
            counts = left_out.record(
                db, self.last_not_taken, scopes=scopes, unread=unread, held=self.last_held, library=library_root.paths(), says=says, arriving=arriving)
            db.commit()
        return counts

    @staticmethod
    def get_or_create_genre(db: Session, genre_name: str) -> Genre:
        """Get existing genre or create new one (deterministic UUID PK)."""
        name = genre_name.strip()
        gid = genre_uuid(name)
        genre = db.query(Genre).filter(Genre.id == gid).first()

        if not genre:
            genre = Genre(id=gid, name=name)
            db.add(genre)
            db.flush()
            logger.debug(f"Created genre: {name}")

        return genre

    @staticmethod
    def get_or_create_artist(db: Session, artist_name: str) -> Artist:
        """Get existing artist or create new one (deterministic name-UUID).

        Non-pure variants ("H. Mancini" → "Henry Mancini") may fragment on
        ingestion; the idempotent MB canon pass re-merges them (MB aliases +
        merge-on-MBID-collision), so no per-ingestion alias lookup is kept."""
        uid = artist_uuid(artist_name)
        artist = db.query(Artist).filter(Artist.id == uid).first()

        if not artist:
            artist = Artist(id=uid, name=artist_name)
            db.add(artist)
            db.flush()
            logger.debug(f"Created artist: {artist_name} ({uid})")

        return artist

    @staticmethod
    def get_or_create_track(db: Session, title: str, artist_name: str) -> Track:
        """Get existing track or create new one. Uses deterministic UUID."""
        uid = track_uuid(title, artist_name)
        track = db.query(Track).filter(Track.id == uid).first()

        if not track:
            track = Track(id=uid, title=title)
            db.add(track)
            db.flush()
            logger.debug(f"Created track: {title} ({uid})")

        return track

    def _walked_whole(self, scopes: Sequence[Tuple[str, bool]]) -> List[str]:
        """The library's folders among a round's `scopes`, each walked whole."""
        return sorted(set(self.folders) & {s for s, recursive in scopes if recursive})

    def _read_whole(self, limit: Optional[int]) -> None:
        """At the end of a scan that ran to it: every file it met in a folder
        it walked whole is read under this reader — the re-read a start queues
        where no events come is done (library_watch.start, reread_due),
        whatever it could not read, and with nothing to read. A folder that
        left during the walk is due still."""
        if limit:
            return
        with get_db_context() as db:
            db.execute(text("UPDATE library_folders SET tags_read_rev = :rev WHERE path = ANY(:walked)"),
                       {"rev": TAGS_READ_REV, "walked": self._walked_whole(_still_answering(self.last_scopes))})
            db.commit()

    def scan_and_import(
        self,
        limit: Optional[int] = None,
        skip_existing: bool = True,
        progress_cb: Optional[callable] = None,
        cancel_check: Optional[callable] = None,
        scopes: Optional[Sequence[Tuple[str, bool]]] = None,
        leave: Set[str] = frozenset(),
        watched: bool = False,
    ) -> Dict[str, int]:
        """
        Scan library and import metadata to database.

        Two-phase pipeline:
          Phase 1 — extract metadata in parallel (ThreadPoolExecutor)
          Phase 2 — import to DB single-threaded with entity caching

        Disk reads stay roughly sequential (OS scheduler + small header
        reads), so this is safe for both SSD and HDD.

        A file the catalogue holds is read again when its stat (size,
        mtime, ctime — file_stat) differs from the one its last read
        recorded, or its cue sheet's does: a re-tagged file reaches the
        catalogue, and a file read while it was still being written is read
        once more when it is done (LIBRARY-WATCH-DESIGN §6). The row is
        updated in place.

        Args:
            limit: Maximum number of files to scan (for testing).
            skip_existing: Skip files whose stat did not move; False reads
                           every file again.
            progress_cb: Callback(msg, stats) for progress reporting.
            cancel_check: Callback() -> bool, returns True if cancel requested.
            scopes: (folder, recursive) pairs to walk, stored paths; None is
                    every folder of the scanner. A folder that does not
                    answer is not walked: its files keep their state, and
                    it is named in `last_out`; refused (LibraryUnreachable)
                    when none of the scope's folders answers.
            leave: walk paths a watcher knows a writer still holds: their
                   close brings them back.
            watched: the folder watcher's round, which runs because something
                     is being written: a sheet that names fewer tracks than its
                     image is held as is taken for one still arriving.

        A cue sheet that could not be read, or that gives no track where
        slices of its image are held, says nothing of the image: its rows
        stay as they are (`_sheet_waits`). Only a sheet that is gone, or one
        that names other tracks, replaces them.

        Returns:
            Dictionary with statistics (processed, added, skipped, reread,
            errors).
        """
        # One call is one round of the scan queue (main._scan_round): its
        # start is the instant every copy it makes enters the library at.
        round_started = self.last_began = datetime.now(timezone.utc)
        stats = {
            "processed": 0,
            "added": 0,
            "skipped": 0,
            "reread": 0,
            "moved": 0,
            "held": 0,
            "errors": 0,
            "unique_tracks": 0,
            "superseded": 0,
            "unread": 0,
            "back": 0,
        }
        def _report(msg: str = None):
            if progress_cb:
                progress_cb(msg or f"Scanned {stats['processed']}/{total_files}", stats)

        def _cancelled() -> bool:
            return cancel_check and cancel_check()

        wanted = list(scopes) if scopes is not None else [(folder, True) for folder in self.folders]
        of = {scope: scope_admitted(scope, self.folders) for scope, _r in wanted}
        answering = refuse_if_unreachable(sorted({f for f in of.values() if f is not None}))
        self.last_out = sorted({f for f in of.values() if f is not None and f not in answering})
        if self.last_out:
            logger.info("Not scanned, not connected: %s", ", ".join(self.last_out))
        walk = [(scope, r) for scope, r in wanted if of[scope] in answering]
        # what the walk says to the database is said in a text column's words:
        # a folder a watcher named may have a name that is no Unicode
        self.last_scopes = [(left_out.storable(scope), r) for scope, r in walk]

        # ── Discover files ──────────────────────────────────────────
        if progress_cb:
            progress_cb("Discovering files...", stats)
        disk_stats: Dict[str, file_stat.FileStat] = {}
        gone: List[str] = []
        pictures: Dict[str, folder_pictures.Seen] = {}
        never: Dict[str, str] = {}
        audio_files, cue_files, unread = self.find_audio_files(
            limit=limit, cancel_check=cancel_check, scopes=walk,
            stats=disk_stats, gone=gone, pictures=pictures, not_taken=never)
        self.last_not_taken = {settings.translate_to_host_path(path): why for path, why in never.items()}
        self.last_held = set()
        self.last_uncut = set()
        stats["unread"] = len(unread)
        self.last_unread = unread
        self.last_gone = [left_out.storable(scope) for scope in gone]
        if audio_files or cue_files:
            # music found in the folder: a watch waiting for it is armed — the
            # look cannot say so while the catalogue is empty (a first scan)
            import library_watch
            threading.Thread(target=library_watch.folder_back, daemon=True,
                             name="library-watch-rearm").start()
        if _cancelled():
            logger.info("Scan cancelled during discovery")
            return stats
        if not limit:
            self._hand_in_pictures(pictures, unread)

        # The prune that closes a scan run reconciles this very tree. Hand it
        # this walk, with the paths it could not read — the prune keeps what
        # lies under them. A limited scan truncates the list, so it never
        # becomes a prune input — everything outside the limit would read as
        # deleted.
        walked = {settings.translate_to_host_path(str(fp.absolute())): fp for fp in audio_files}
        self.last_disk_paths = None if limit else set(walked)
        sheets = {settings.translate_to_host_path(str(c.absolute())): c for c in cue_files}
        judged = {settings.translate_to_host_path(path): Path(path) for path in never if path in disk_stats}
        self._walked, self._walk_stats = {**walked, **sheets, **judged}, disk_stats
        self._walked_folders = {path.rpartition("/")[0] for path in self._walked}
        if not audio_files:
            logger.warning("No audio files found")
            return stats
        # A copy that was away is present again as soon as any walk sees one
        # of its files — a limited or partial one too: seeing is proof.
        stats["back"] = _mark_present(set(walked))

        total_files = len(audio_files)

        # str(walk path) -> CueSheet for every image a usable cue governs.
        cue_map, *no_word = cue_sheet.build_cue_map(cue_files, is_audio)
        sheet_waits = _sheet_waits(audio_files, *no_word)
        for cue in no_word[0]:
            self.last_not_taken[settings.translate_to_host_path(str(cue.absolute()))] = left_out.SHEET

        def written(path: Path) -> bool:
            """A writer holds it: its close notifies again, and this stat
            would be the copy's middle. A round asked for reads what the
            watcher alone saw written: a person's word is now."""
            return (watched and str(path) in leave) or file_stat.writer_holds(str(path))

        def sheet_moves(cue: Path) -> bool:
            """A sheet still being written, or changed since the walk: what
            was read of it may be its half, and no round takes tracks on that."""
            try:
                return str(cue) in leave or written(cue) or file_stat.stat_of(str(cue)) != disk_stats[str(cue)]
            except OSError:
                return True

        def sheet_stat(fp: Path) -> Optional[List[int]]:
            sheet = cue_map.get(str(fp))
            st = disk_stats.get(str(sheet.cue_path)) if sheet is not None else None
            return list(st) if st is not None else None

        # ── What the catalogue holds of the walked files ────────────
        # Per path: its rows' cue starts (a plain file's is {None}), whether
        # any row's stat differs from the walk's, and the sheet stat its
        # slices recorded. A path's rows are its own: read a part of the
        # walk at a time; a path it does not return is new.
        hosts = list(walked)
        held: Dict[str, Any] = {}
        if hosts:
            with get_db_context() as db:
                for part in id_batches(hosts):
                    for r in db.execute(_HELD_SQL, {
                            "paths": part,
                            "sizes": [disk_stats[str(walked[h])].size for h in part],
                            "mtimes": [disk_stats[str(walked[h])].mtime_ns for h in part],
                            "ctimes": [disk_stats[str(walked[h])].ctime_ns for h in part]}):
                        held[r.path] = r
        logger.info(f"Found {len(held)} of the walk's {len(hosts)} files in the database")

        files_to_process: List[Path] = []
        for host, fp in walked.items():
            sheet = cue_map.get(str(fp))
            want = ({t.start_seconds for t in sheet.tracks} if sheet is not None else {None})
            h = held.get(host)
            slices = set(h.starts) - {None} if h is not None else set()
            waits = sheet_waits(fp, bool(slices)) if sheet is None else []
            if (h is not None and skip_existing and not waits and set(h.starts) == want and not h.changed
                    and (sheet is None or list(h.cue_stat or []) == (sheet_stat(fp) or []))):
                stats["skipped"] += 1
            elif (written(fp) or any(sheet_moves(cue) for cue in waits or ([sheet.cue_path] if sheet else []))
                    or (watched and sheet is not None and len(want) < len(slices))):
                stats["held"] += 1
                self.last_held.add(host)
                self.last_held.update(settings.translate_to_host_path(str(cue.absolute())) for cue in waits)
            elif waits:
                stats["errors"] += 1
                # whole paths: a support bundle knows a path of the library, not a bare name
                logger.warning("%s: %s, waits for its cue sheet: %s",
                               "Tracks kept as they are" if slices else "Not added", host,
                               ", ".join(str(c) for c in waits))
                for cue in waits:       # the sheet is what the list names: its image is whole
                    self.last_not_taken[settings.translate_to_host_path(str(cue.absolute()))] = (
                        left_out.SHEET if cue in no_word[0] else left_out.SHEET_EMPTY)
                if slices and not any(c in no_word[0] for c in waits):
                    self.last_uncut.add(host)
            else:
                files_to_process.append(fp)

        stats["processed"] = stats["skipped"] + stats["held"] + stats["errors"]

        if not files_to_process:
            stats["processed"] = total_files
            self._read_whole(limit)
            _report(f"All {total_files} files already in database")
            logger.info("No new or changed files to process")
            return stats

        _report(f"Found {total_files} files, {len(files_to_process)} new or changed")

        # ── Phase 1: extract metadata in parallel ───────────────────
        metadata_results: List[Tuple[Path, Dict[str, Any]]] = []
        num_workers = min(4, usable_cores())
        extract_done = 0
        cancelled_in_phase1 = False

        with ThreadPoolExecutor(max_workers=num_workers) as pool:
            future_to_path = {
                pool.submit(self.extract_metadata, fp): fp
                for fp in files_to_process
            }

            for future in tqdm(
                as_completed(future_to_path),
                total=len(future_to_path),
                desc="Extracting metadata",
                unit="file",
            ):
                if _cancelled():
                    cancelled_in_phase1 = True
                    for f in future_to_path:
                        f.cancel()
                    break

                fp = future_to_path[future]
                extract_done += 1
                stats["processed"] += 1

                try:
                    meta = future.result()
                except Exception as e:
                    logger.error(f"Error extracting metadata from {fp}: {e}")
                    meta = None
                if meta:
                    metadata_results.append((fp, meta))
                else:
                    stats["errors"] += 1
                    self.last_not_taken[settings.translate_to_host_path(str(fp.absolute()))] = left_out.UNREADABLE

                if extract_done % 100 == 0:
                    _report(f"Extracting metadata: {extract_done}/{len(files_to_process)}")

        logger.info(f"Metadata extracted for {len(metadata_results)} files "
                     f"({stats['errors']} errors)")

        if not metadata_results:
            if not cancelled_in_phase1:
                self._read_whole(limit)
            _report(f"Done: {stats['added']} added, {stats['skipped']} skipped, {stats['errors']} errors")
            return stats

        # ── Cue expansion + reconciliation plan ─────────────────────
        # A cue-governed image becomes N virtual entries sharing its path;
        # recon_plans records, per path, the start-set this scan is about to
        # write so every OTHER row of that path (a legacy whole-image row, a
        # stale boundary set, slices of a deleted cue) is removed first.
        # Plans are built only from files whose metadata extraction succeeded —
        # an unreadable image must not destroy its existing DB state.
        recon_plans: Dict[str, set] = {}
        expanded: List[Tuple[Path, Dict[str, Any]]] = []
        for fp, md in metadata_results:
            sheet = cue_map.get(str(fp))
            host_path = md["file_path"]
            had = set(held[host_path].starts) if host_path in held else set()
            if sheet is None:
                expanded.append((fp, md))
                if had - {None}:
                    recon_plans[host_path] = {None}
                continue
            starts = {t.start_seconds for t in sheet.tracks}
            stat = sheet_stat(fp)
            for tr in sheet.tracks:
                slice_md = cue_sheet.synthesize_metadata(md, sheet, tr, md.get("duration_seconds"))
                slice_md["cue_stat"] = stat
                expanded.append((fp, slice_md))
            if had - starts:
                recon_plans[host_path] = starts
        metadata_results = expanded

        # ── Phase 2: the database ───────────────────────────────────
        # If cancel was pressed during Phase 1, we still import whatever
        # metadata we managed to extract — cancel means "stop extracting",
        # not "discard collected data". A second cancel during Phase 2
        # will stop the import (keeping what was already committed).
        _report(f"Importing {len(metadata_results)} files to database...")
        # The variant key is the file's directory in DB form.
        entries = [(settings.translate_to_host_path(str(fp.parent)), fit_tags(md))
                   for fp, md in metadata_results]
        # ── Cue reconciliation pre-pass ─────────────────────────────
        # Deletes committed before the import starts: if the scan dies in
        # between, the next scan's start-set inequality re-processes the
        # image, so the two passes stay idempotent as a pair. -1 encodes the
        # NULL start (chk_mf_cue_span keeps real starts >= 0).
        superseded_tracks: set = set()
        superseded_variants: set = set()
        if recon_plans:
            outworn: set = set()        # the pictures these rows wore
            with get_db_context() as db:
                for host_path, keep in recon_plans.items():
                    keep_arr = [-1.0 if s is None else s for s in keep]
                    rows = db.execute(text("""
                        DELETE FROM media_files
                         WHERE file_path = :path
                           AND COALESCE(cue_start_seconds, -1.0) <> ALL(:keep)
                        RETURNING track_id, album_variant_id, cover_id::text
                    """), {"path": host_path, "keep": keep_arr}).fetchall()
                    for track_id, variant_id, cover_id in rows:
                        superseded_tracks.add(str(track_id))
                        superseded_variants.add(variant_id)
                        outworn.add(cover_id)
                        stats["superseded"] += 1
                covers.let_go(db, filter(None, outworn))
                db.commit()
            if stats["superseded"]:
                logger.info(f"Cue reconciliation: removed {stats['superseded']} "
                            f"superseded media_files rows across {len(recon_plans)} paths")

        # Each entry: a row the catalogue holds at its (path, cue start) is
        # read again in place; one it does not is imported. The folder's
        # assignment covers both, and the rows of the same folders that are
        # neither (§3.4 b).
        held_rows: Dict[Tuple[str, Any], Any] = {}
        reread_paths = [md["file_path"] for _d, md in entries if md["file_path"] in held]
        if not limit:       # a walk cut at a number of files met less than its folders hold
            followed, undecided = _follow_renames([(d, md) for d, md in entries if md["file_path"] not in held],
                                                  {*walked, *self.last_not_taken}, _report, _cancelled)
            reread_paths += followed
            entries = [(d, md) for d, md in entries if md["file_path"] not in undecided]
        if reread_paths:
            with get_db_context() as db:
                for part in id_batches(sorted(set(reread_paths))):
                    for r in db.execute(_REREAD_ROWS_SQL, {"paths": part}):
                        held_rows[(r.file_path, r.cue_start_seconds)] = r
        # From the folders' classification to the last write it decided, no
        # lift of their copies (folder_stripes)
        with folder_stripes(LOCAL_FILES, (d for d, _md in entries)):
            assignments, existing = _classify_dirs(entries, LOCAL_FILES, self._missed)
            rereads, new_entries = [], []
            for dir_path, md in entries:
                row = held_rows.get((md["file_path"], md.get("cue_start_seconds")))
                if row is None:
                    new_entries.append((dir_path, md))
                else:
                    rereads.append((dir_path, md, row))
            moves: Dict[int, List[Tuple[int, str, str, Optional[int]]]] = {}
            touched_albums: Set[str] = set()
            if rereads:
                reread_metadata(rereads, assignments, stats, moves, touched_albums)
            import_metadata(new_entries, sink=LOCAL_FILES, stats=stats, progress_cb=progress_cb,
                            cancel_check=None if cancelled_in_phase1 else cancel_check,
                            entered_at=round_started, not_taken=self.last_not_taken, missed=self._missed)
            # The rows of the same folders whose folder now makes another album
            # of them: the shape changed as files arrived or were re-tagged.
            if existing:
                with get_db_context() as db:
                    for part in id_batches(sorted(existing)):
                        for r in db.execute(text("""
                            SELECT mf.id, mf.album_variant_id, mf.disc_number, av.raw_title, av.raw_artist
                              FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                             WHERE mf.id = ANY(:ids)"""), {"ids": part}):
                            title, credit = existing[r.id]
                            if (r.raw_title is not None and r.raw_artist is not None
                                    and group_key(r.raw_title, r.raw_artist) != group_key(title, credit)):
                                moves.setdefault(r.album_variant_id, []).append(
                                    (r.id, title, credit, r.disc_number))
            if moves:
                stats["moved"] += move_albums(moves, LOCAL_FILES, touched_albums)
            if touched_albums or rereads:
                with get_db_context() as db:
                    _fill_albums(db, rereads)
                    derive_filetag_genres(db, touched_albums)
                    db.commit()
        # A slot queued on a file that is away moves to another file of its
        # track as soon as one is here: the queue's rebind looks again.
        if stats["added"]:
            with get_db_context() as db:
                db.execute(text("""
                    SELECT pg_notify('sautium_files_removed', '')
                    WHERE EXISTS (SELECT 1 FROM album_variants WHERE absent_since IS NOT NULL)
                       OR EXISTS (SELECT 1 FROM media_files WHERE absent_since IS NOT NULL)"""))
        # ── Cue supersede post-pass ─────────────────────────────
        # Runs after the re-import so a track whose slices merely moved
        # keeps its row (and listening history). A track left with no
        # files loses its analysis: the cue replaces the material, a
        # whole-image embedding must not survive as a spare (contrast
        # prune_missing_files, which spares vanished-but-real rips). The
        # row itself then goes only as an orphan (ORPHAN_TRACK_SQL) — a
        # listen of the whole image is still the owner's listen.
        # Orphan cleanup is SCOPED to the affected ids — the global
        # LEFT JOIN sweeps prune uses would take phantom albums with them.
        if superseded_tracks:
            with get_db_context() as db:
                lock_credits(db)
                tids = list(superseded_tracks)
                for table in (*ANALYSIS_KINDS, "analysis_sources"):
                    db.execute(text(f"""
                        DELETE FROM {table} x WHERE x.track_id = ANY(CAST(:tids AS uuid[]))
                          AND NOT EXISTS (SELECT 1 FROM media_files mf
                                          WHERE mf.track_id = x.track_id)
                    """), {"tids": tids})
                vids = list(superseded_variants)
                affected_albums = list(db.execute(text("""
                    SELECT DISTINCT album_id FROM album_variants
                    WHERE id = ANY(:vids)
                """), {"vids": vids}).scalars())
                r = db.execute(text(f"""
                    DELETE FROM tracks t WHERE t.id = ANY(CAST(:tids AS uuid[]))
                      AND {ORPHAN_TRACK_SQL.format(t='t')}
                """), {"tids": tids})
                logger.info(f"Cue supersede: removed {r.rowcount} whole-image tracks")

                for tid in db.execute(text("""
                    SELECT id FROM tracks WHERE id = ANY(CAST(:tids AS uuid[]))
                """), {"tids": tids}).scalars():
                    elect_analysis_source(db, tid)
                # a track a slice of the image still holds takes its credits
                # from what is left; one left with no file keeps its composers
                derive_left(db, tids)

                db.execute(text("""
                    DELETE FROM album_variants WHERE id = ANY(:vids)
                      AND NOT EXISTS (SELECT 1 FROM media_files mf
                                      WHERE mf.album_variant_id = album_variants.id)
                """), {"vids": vids})
                if affected_albums:
                    db.execute(text(f"""
                        DELETE FROM albums al WHERE al.id = ANY(CAST(:aids AS uuid[]))
                          AND {ALBUM_HELD_BY_NOTHING.format(al='al')}
                    """), {"aids": [str(a) for a in affected_albums]})
                    name_by_discs(db, affected_albums)

                db.commit()

        if _cancelled():
            _report(f"Cancelled: {stats['added']} added before cancel")
            logger.info(f"Scan cancelled: {stats['added']} added, "
                        f"{stats['skipped']} skipped, {stats['errors']} errors")
        else:
            stats["processed"] = total_files
            self._read_whole(limit)
            _report(f"Done: {stats['added']} added, {stats['skipped']} skipped, {stats['errors']} errors")
            logger.info(
                f"Scan complete: {stats['processed']} processed, "
                f"{stats['added']} added, {stats['skipped']} skipped, "
                f"{stats['errors']} errors"
            )

        return stats


def _sheet_waits(audio_files: Sequence[Path], unread: Sequence[Path],
                 empty: Sequence[Path]) -> Callable[[Path, bool], List[Path]]:
    """What an image no usable sheet cuts waits for. An image held as slices
    was cut by a sheet of its folder: every one there that could not be read
    or gives no track may be the one, and until one says otherwise its tracks
    stay (PRECHECK-1 E4: a sheet that did not open for one scan took the
    album's tracks and their analysis). One held as no slices waits for an
    unread sheet that is named after it, or that it stands alone with. No
    sheet of either kind in the folder: it waits for none."""
    def folder(path: Path) -> str:
        """Its folder as the library spells it: of two files in one, the
        longer name alone may be walked in Windows' extended form."""
        return settings.translate_to_host_path(str(path.parent))

    unread_in: Dict[str, List[Path]] = {}
    empty_in: Dict[str, List[Path]] = {}
    for cues, by_folder in ((unread, unread_in), (empty, empty_in)):
        for cue in cues:
            by_folder.setdefault(folder(cue), []).append(cue)
    beside = Counter(f for f in map(folder, audio_files) if f in unread_in) if unread_in else Counter()

    def waits(fp: Path, sliced: bool) -> List[Path]:
        if not unread_in and not empty_in:
            return []
        here = unread_in.get(folder(fp), [])
        if sliced:
            return here + empty_in.get(folder(fp), [])
        return [cue for cue in here if beside[folder(fp)] == 1 or cue_sheet.named_after(cue, fp)]
    return waits


def prune_counts(stats: Dict[str, Any]) -> Dict[str, int]:
    """What a plan asks about, from a prune's stats: the files that go
    (`files`, a copy found again elsewhere counted apart as `copies`, the
    images whose sheet gives no track any more as `uncut`), what only they
    held (tracks, albums, artists), and the copies a Rescan just set aside as
    away (`away`, nothing removed)."""
    return {"files": stats["pruned"] - stats["copy_files"] - stats["uncut_slices"],
            "copies": stats["copies"], "uncut": stats["uncut"],
            "tracks": stats["orphan_tracks"], "albums": stats["orphan_albums"],
            "artists": stats["orphan_artists"], "away": stats["away"]}


# What a yes is held to: no more of what only the removed files held than the
# question named. Files and copies cannot grow — the yes takes a subset of the
# plan's files.
_BOUND = ("tracks", "albums", "artists")


def _mark_present(paths: Set[str]) -> int:
    """Mark present again what a walk saw: each file that was away, and the
    copy it is of (_bring_back). Returns how many copies came back."""
    with get_db_context() as db:
        if not db.execute(text("""SELECT EXISTS (SELECT 1 FROM album_variants WHERE absent_since IS NOT NULL)
                                      OR EXISTS (SELECT 1 FROM media_files WHERE absent_since IS NOT NULL)""")).scalar():
            return 0
        # the walk a part at a time (db_pool.ID_BATCH, MEM-BOUND-1)
        met = [r for part in id_batches(sorted(paths)) for r in db.execute(text("""
            SELECT mf.id FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
             WHERE mf.file_path = ANY(CAST(:p AS text[]))
               AND (mf.absent_since IS NOT NULL OR av.absent_since IS NOT NULL)"""), {"p": part}).scalars()]
        back = _bring_back(db, met)
    if back["copies"] or back["files"]:
        logger.info(f"{back['copies']} cop(ies) and {back['files']} file(s) away are present again: "
                    "the walk saw them")
    return back["copies"]


def _bring_back(db: Session, met: List[int]) -> Dict[str, int]:
    """The files `met` are here again, and so is each copy of theirs that was
    away (_copies_back). The tracks of the files whose word changed are
    elected again, and no other: a better rip back is an upgrade, as a better
    rip added is — the passes re-analyse from it; an equal one leaves the
    analysis where it is."""
    copies = sorted({vid for part in id_batches(met) for vid in db.execute(text("""
        SELECT DISTINCT av.id FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
         WHERE mf.id = ANY(CAST(:ids AS int[])) AND av.absent_since IS NOT NULL"""), {"ids": part}).scalars()})
    left = _copies_back(db, copies)
    files = 0
    for part in id_batches(met):
        files += db.execute(text("""UPDATE media_files SET absent_since = NULL
                                     WHERE id = ANY(CAST(:ids AS int[])) AND absent_since IS NOT NULL"""),
                            {"ids": part}).rowcount
    _elect_again(db, {*met, *left})
    return {"copies": len(copies), "files": files}


def _copies_back(db: Session, copies: List[int]) -> List[int]:
    """Copies that were away are here: their files stay away, each by its own
    mark now, until a walk meets them. Returns the files so marked."""
    left = []
    for part in id_batches(copies):
        left += db.execute(text("""
            UPDATE media_files mf SET absent_since = av.absent_since FROM album_variants av
             WHERE av.id = mf.album_variant_id AND av.id = ANY(CAST(:v AS int[])) AND mf.absent_since IS NULL
            RETURNING mf.id"""), {"v": part}).scalars()
        db.execute(text("UPDATE album_variants SET absent_since = NULL WHERE id = ANY(CAST(:v AS int[]))"),
                   {"v": part})
    return left


def _elect_again(db: Session, files: Iterable[int]) -> List[str]:
    """The analysis source of each of these files' tracks chosen again by the
    rule, where the track has another file to choose. Returns those tracks."""
    tracks = sorted({str(t) for part in id_batches(sorted(files)) for t in db.execute(text("""
        SELECT DISTINCT mf.track_id FROM media_files mf
         WHERE mf.id = ANY(CAST(:ids AS int[]))
           AND EXISTS (SELECT 1 FROM media_files o WHERE o.track_id = mf.track_id AND o.id <> mf.id)"""),
        {"ids": part}).scalars()})
    for tid in tracks:
        elect_analysis_source(db, tid)
    return tracks


def _prune_stats() -> Dict[str, Any]:
    return {"checked": 0, "pruned": 0, "kept_unread": 0, "orphan_tracks": 0,
            "orphan_variants": 0, "orphan_albums": 0, "orphan_artists": 0,
            "copies": 0, "copy_files": 0, "uncut": 0, "uncut_slices": 0, "away": 0, "set_aside": 0,
            "files_away": 0, "back": 0, "relinked": 0}


# The local copies whose files are ALL among a walk's missing ones, and
# whether ONE other present copy of the same album holds every one of their
# tracks — a folder moved within the library, re-ripped elsewhere, the card's
# copy away while the disk holds the album, the disk moved to the HQPlayer's
# box. Present means a copy that is not away, through a file that is not and
# that this walk did not find missing: inside the walk's scope that file was
# seen; outside it (a scoped Rescan, a watcher's folder) or under a folder it
# could not read,
# the database's word is taken, as an HQPlayer's library is taken on its own
# sync's (LIBRARY-FIXES-1 §2.2, B-128). A copy wrongly found loses nothing by
# it: a Rescan asks, and the removal is the person's. One statement over the
# missing set.
_GONE_COPIES_SQL = text("""
    WITH missing AS (SELECT unnest(CAST(:ids AS int[])) AS id),
    gone AS (
        SELECT mf.album_variant_id AS vid
        FROM media_files mf LEFT JOIN missing m ON m.id = mf.id
        WHERE mf.album_variant_id IN (SELECT f.album_variant_id FROM media_files f
                                      JOIN missing USING (id))
        GROUP BY mf.album_variant_id
        HAVING count(m.id) = count(*)
    )
    SELECT g.vid, av.absent_since IS NOT NULL AS away,
           EXISTS (
               SELECT 1 FROM album_variants ov
               WHERE ov.album_id = av.album_id AND ov.id <> g.vid AND ov.absent_since IS NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM media_files mf WHERE mf.album_variant_id = g.vid
                       AND NOT EXISTS (SELECT 1 FROM media_files o
                                       WHERE o.album_variant_id = ov.id
                                         AND o.track_id = mf.track_id AND o.absent_since IS NULL
                                         AND NOT EXISTS (SELECT 1 FROM missing x
                                                         WHERE x.id = o.id))
                       AND NOT EXISTS (SELECT 1 FROM hqp_library_files h
                                       WHERE h.album_variant_id = ov.id
                                         AND h.track_id = mf.track_id))
           ) AS found_elsewhere
    FROM gone g JOIN album_variants av ON av.id = g.vid
""")


def _set_aside(missing_ids: List[int], stats: Dict[str, Any], began: datetime,
               progress_cb: Optional[callable] = None, cancel_check: Optional[callable] = None) -> List[int]:
    """What a walk of its folder did not find is away, not gone: marked
    absent, nothing removed and nothing asked, until a walk that sees it marks
    it present again. A copy whose files are all missing is marked itself, a
    file of a copy that has others by itself (a tagger renamed it, a duplicate
    was deleted). A copy away leaves the removal; one found again elsewhere,
    marked too — nothing can read it while the question waits, or after a
    Keep — stays in it, a copy to remove, and so does a file. A file that is
    there after all is none of them (_looked_again). The mark is the time the
    walk `began`: what the same walk added came after it, and never lay beside
    what is gone (canon.card_names._replaced). Returns the files the removal
    is left with."""
    missing_ids = _looked_again(missing_ids)
    if not missing_ids:
        return missing_ids
    with get_db_context() as db:
        copies = db.execute(_GONE_COPIES_SQL, {"ids": missing_ids}).fetchall()
        away = [c.vid for c in copies if not c.found_elsewhere]
        newly = [c.vid for c in copies if not c.away]
        marked = []
        if newly:
            marked += db.execute(text("""
                WITH set_aside AS (UPDATE album_variants SET absent_since = :began
                                    WHERE id = ANY(CAST(:v AS int[])) RETURNING id)
                SELECT mf.id FROM media_files mf JOIN set_aside s ON s.id = mf.album_variant_id"""),
                                 {"v": newly, "began": began}).scalars().all()
        files = [i for part in id_batches(missing_ids) for i in db.execute(text("""
            UPDATE media_files SET absent_since = :began
             WHERE id = ANY(CAST(:ids AS int[])) AND absent_since IS NULL
               AND NOT album_variant_id = ANY(CAST(:gone AS int[]))
            RETURNING id"""), {"ids": part, "gone": [c.vid for c in copies], "began": began}).scalars()]
        marked += files
        elected = []
        if marked:
            # The queue moves a slot on such a file to a present copy of its
            # track (playback.queue.rebind_origins), as when files go.
            db.execute(text("SELECT pg_notify('sautium_files_removed', '')"))
            # A track another file here also holds (a renamed file's new name,
            # a compilation, a second rip) is elected again by the rule, and no
            # other track (canon.identity.ANALYSIS_SOURCE_ORDER)
            elected = _elect_again(db, marked)
        kept = set(db.execute(text(
            "SELECT id FROM media_files WHERE album_variant_id = ANY(CAST(:v AS int[]))"),
            {"v": away}).scalars()) if away else set()
    stats["away"] = sum(1 for c in copies if not c.away and not c.found_elsewhere)
    stats["set_aside"] = len(newly)
    stats["files_away"] = len(files)
    if marked:
        logger.info(f"The walk set {len(newly)} cop(ies) and {len(files)} file(s) of other copies aside as away: "
                    "it did not find them")
    stats["relinked"] = _relink(elected, progress_cb, cancel_check)
    return [i for i in missing_ids if i not in kept]


def _looked_again(missing_ids: List[int]) -> List[int]:
    """The files a walk did not find, without those it is about to be the
    first to say so of that are there now: a tagger writes a file anew, a copy
    ends, while the walk goes on. Such a file keeps its state, and so does its
    copy; one whose folder cannot be asked now keeps its state too."""
    with get_db_context() as db:
        rows = [r for part in id_batches(missing_ids) for r in db.execute(text("""
            SELECT mf.id, mf.file_path FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
             WHERE mf.id = ANY(CAST(:ids AS int[])) AND mf.absent_since IS NULL AND av.absent_since IS NULL"""),
            {"ids": part})]
    disk = _DiskNow()
    there = {r.id for r in rows if disk.holds(r.file_path) is not False}
    if there:
        logger.info(f"{len(there)} file(s) the walk did not find are there now, or cannot be asked: left as they were")
    return [i for i in missing_ids if i not in there]


def _relink(tracks: List[str], progress_cb: Optional[callable], cancel_check: Optional[callable]) -> int:
    """The elected file may be the analysed material at another path (a
    renamed file, a folder the same walk found moved): its analysis follows
    it. What elected it is committed by now, so a failure here is the
    re-link's alone — the next import or analysis pass looks again."""
    def progress(done, total):
        if progress_cb:
            progress_cb(f"Linking returned files to their analysis: {done}/{total}")
    try:
        return relink_returned_files(tracks, cancel_check, progress)
    except Exception as e:
        logger.error(f"The re-link of the files elected anew failed: {e}", exc_info=True)
        return 0


def _judged_prefixes(scopes: Sequence[Tuple[str, bool]]) -> List[str]:
    return [scope.rstrip("/") + "/" for scope, _r in scopes]


def _still_answering(scopes: Sequence[Tuple[str, bool]]) -> List[Tuple[str, bool]]:
    """The walked scopes whose folder answers still: a folder that left
    during the walk handed in a part, and nothing of it is judged."""
    import library_root
    out = {}
    kept = []
    for scope, recursive in scopes:
        folder = library_root.folder_of(scope)
        if folder is None:
            continue
        if folder not in out:
            out[folder] = folder_unreachable(folder)
        if not out[folder]:
            kept.append((scope, recursive))
    return kept


def set_aside_missing(scopes: Sequence[Tuple[str, bool]], walked: Set[str], unread: Sequence[str],
                      gone: Sequence[str], began: datetime, progress_cb: Optional[callable] = None,
                      cancel_check: Optional[callable] = None) -> Tuple[int, int]:
    """After a walk that asks no question ("Scan for new", a watcher's
    folders): a copy none of whose files it found in the folders it walked
    is away, and so is a file of a copy that has others — the Rescan's own
    rule (_set_aside), reversible, nothing removed and nothing asked; the
    Rescan's question and the Away row stay the only removals. Only what the
    walk walked is judged (`scopes`, the scanner's last_scopes): a folder of
    the library that was not walked, or does not answer, keeps every copy's
    state — its albums are never away for it (LIBRARY-FOLDERS-1: away is a
    file not found where its folder answers). A folder walked alone judges only its own files; a folder that
    is gone judges everything under it; what lies under a folder the walk
    could not read keeps its state. Returns how many copies were set
    aside, and how many files of other copies."""
    scopes = _still_answering(scopes)
    if not scopes:
        return 0, 0
    unverified = {settings.translate_to_host_path(p) for p in unread}

    def judged(path: str) -> bool:
        folder = path.rpartition("/")[0]
        while folder:
            if folder in unverified:
                return False
            folder = folder.rpartition("/")[0]
        for base, recursive in scopes:
            base = base.rstrip("/")
            if (recursive or base in gone) and path.startswith(base + "/"):
                return True
            if path.rpartition("/")[0] == base:
                return True
        return False

    with get_db_context() as db:
        rows = db.execute(text("""SELECT id, file_path FROM media_files
                                   WHERE file_path ^@ ANY(CAST(:p AS text[]))"""),
                          {"p": _judged_prefixes(scopes)}).fetchall()
    missing = [r.id for r in rows if r.file_path not in walked and judged(r.file_path)]
    stats = _prune_stats()
    _set_aside(missing, stats, began, progress_cb, cancel_check)
    # no question follows: a copy found again elsewhere is set aside as well
    return stats["set_aside"], stats["files_away"]


def plan_prune(
    progress_cb: Optional[callable] = None,
    scopes: Optional[Sequence[Tuple[str, bool]]] = None,
    cancel_check: Optional[callable] = None,
    disk_paths: Optional[Set[str]] = None,
    unread: Sequence[str] = (),
    uncut: Set[str] = frozenset(),
    began: Optional[datetime] = None,
) -> Dict[str, Any]:
    """What removing the DB records of files no longer on disk would delete.

    Removing them deletes rows the owner sees, which goes only at the owner's
    yes (CLAUDE.md), so the walk never deletes: it takes every step of the
    removal in a transaction it rolls back and returns the counts with the
    files it would remove (`file_ids`) — the plan a person says yes to, its
    counts read off the very statements that would delete. The yes is
    prune_missing_files(file_ids).

    Only what the walk walked is judged (`scopes`: the walk's scopes, every
    folder that answers by default): a folder of the library that does not
    answer keeps every file — its albums are not connected, never missing.

    Uses a single directory scan + set difference instead of per-file exists()
    calls, which is orders of magnitude faster on WSL2/network mounts.

    disk_paths lets a caller that has just walked the tree hand its result in
    (see LibraryScanner.scan_and_import) instead of paying for a second walk,
    with `unread`, the paths that walk could not read: whatever lies under
    them keeps its rows, whoever walked the tree; and when it `began`.

    uncut: the images that walk found held as slices whose cue sheet gives no
    track any more (LibraryScanner.last_uncut). They are on the disk, so they
    are neither missing nor away; whether their slices go is asked here, and
    nowhere else.

    cancel_check is forwarded to find_audio_files so a Cancel tap takes
    effect during the slow disk-discovery phase.
    """
    stats = _prune_stats()
    stats["file_ids"], stats["uncut_ids"] = [], []

    if scopes is None:
        import library_root
        scopes = [(folder, True) for folder in library_root.paths()]
    if disk_paths is None:
        if progress_cb:
            progress_cb("Discovering files on disk...")

        scanner = LibraryScanner()
        began = datetime.now(timezone.utc)
        disk_files, _cues, unread = scanner.find_audio_files(scopes=scopes, cancel_check=cancel_check)
        if cancel_check and cancel_check():
            logger.info("Prune cancelled during discovery")
            return stats
        disk_paths = {settings.translate_to_host_path(str(fp.absolute())) for fp in disk_files}
        stats["back"] = _mark_present(disk_paths)

    # What the walk could not read keeps its rows: a folder it could not list
    # is missing its files here, and they would read as deleted. The rest of
    # the tree is pruned as usual — a folder nobody may read must not stop the
    # prune for good.
    unverified = {settings.translate_to_host_path(p) for p in unread}
    if unverified:
        logger.warning(f"Prune keeps what {len(unverified)} unread folder(s) hold, "
                       f"e.g. {settings.translate_to_host_path(unread[0])}")

    def under_unverified(path: str) -> bool:
        folder = path.rpartition("/")[0]
        while folder:
            if folder in unverified:
                return True
            folder = folder.rpartition("/")[0]
        return False

    # An empty tree is an unmounted folder, never a folder the owner emptied
    # — every DB record under it would read as missing. Each folder is asked
    # again right before the plan: a drive that left during the walk handed
    # in a part, and nothing of it is judged.
    judged = []
    for scope, recursive in _still_answering(scopes):
        prefix = scope.rstrip("/") + "/"
        if not any(p.startswith(prefix) for p in disk_paths):
            logger.error(f"Prune skips {scope}: no audio files under it — not mounted?")
            continue
        judged.append((scope, recursive))
    if not judged:
        if progress_cb:
            progress_cb("Prune skipped: no files found on disk")
        return stats

    with get_db_context() as db:
        all_files = db.execute(text("""SELECT id, file_path FROM media_files
                                         WHERE file_path ^@ ANY(CAST(:p AS text[]))"""),
                               {"p": _judged_prefixes(judged)}).fetchall()
        stats["checked"] = len(all_files)

        if progress_cb:
            progress_cb(f"Comparing {len(all_files)} DB records against {len(disk_paths)} files on disk...")

        missing_ids, slices = [], []
        for mf_id, file_path in all_files:
            if file_path in disk_paths:
                if file_path in uncut:
                    slices.append(mf_id)
                continue
            if under_unverified(file_path):
                stats["kept_unread"] += 1
                continue
            missing_ids.append(mf_id)
            logger.info(f"Missing: {file_path}")

    left = _set_aside(missing_ids, stats, began or datetime.now(timezone.utc), progress_cb, cancel_check)
    # A Rescan's canon ran before the marks, and dealt the gone files as here
    with get_db_context() as db:
        copies, lost = _with_a_disc_gone(db), _with_files_gone(db)
    if not _deal_again(copies, lost):
        _due_again(sorted({*copies, *lost}))
    return _prune_files(left, stats, dry_run=True, uncut=slices, progress_cb=progress_cb, cancel_check=cancel_check)


def _with_a_disc_gone(db: Session) -> List[int]:
    """The copies a disc is gone from — whole, or an album tag and its files'
    own number — while their album is here."""
    return db.execute(text("""
        SELECT DISTINCT av.id
          FROM album_variants av JOIN media_files f ON f.album_variant_id = av.id
         WHERE EXISTS (SELECT 1 FROM album_variants o WHERE o.album_id = av.album_id AND o.absent_since IS NULL)
           AND (av.absent_since IS NOT NULL OR f.absent_since IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM media_files o WHERE o.album_variant_id = av.id AND o.absent_since IS NULL
                                   AND o.raw_album IS NOT DISTINCT FROM f.raw_album
                                   AND coalesce(o.disc_number, 1) = coalesce(f.disc_number, 1)))""")).scalars().all()


def _with_files_gone(db: Session) -> List[int]:
    """The copies that are here and lack a file they had."""
    return db.execute(text("""
        SELECT DISTINCT av.id FROM album_variants av JOIN media_files f ON f.album_variant_id = av.id
         WHERE av.absent_since IS NULL AND f.absent_since IS NOT NULL""")).scalars().all()


def _deal_again(copies: List[int], lost: List[int]) -> bool:
    """The names and discs of these copies' albums as their files now are
    (canon.card_names), and first the recordings of those, and of the copies
    that `lost` files, that stand whole at an edition without them
    (canon.whole_copies): which files are gone is the scan's word and the
    removal's, and the canon's pass takes only artists with a file that is
    new. False where that is the next pass's to do: another runs now, the dump
    loads, MusicBrainz is to be asked, or it failed."""
    import mb_backend
    from canon import algo_canon, card_names, confirm, whole_copies
    if not (copies or lost) or not (mb_backend.LOCAL_DUMP or mb_backend.refresh()):
        return True
    waiting: Set[str] = set()
    try:
        with get_db_context() as db:
            artists = {a for part in id_batches(copies) for a in db.execute(text("""
                SELECT DISTINCT aa.artist_id::text FROM album_variants v
                  JOIN album_artists aa ON aa.album_id = v.album_id AND aa.role = 'primary'
                 WHERE v.id = ANY(CAST(:v AS int[]))"""), {"v": part}).scalars()}
        with algo_canon(stop=lambda: True) as may:
            if not may:
                return False
            _st, written = whole_copies.settle(sorted({*copies, *lost}))
            st = card_names.run(artists | written, waiting)
            confirm.unstamp(written)        # their editions read the recordings before it
    except Exception as e:
        logger.error(f"The albums with files gone were not dealt again: {e}", exc_info=True)
        return False
    return not (waiting or st["failed"] or st["regrouped"])


def _due_again(copies: List[int]) -> None:
    """The artists of the files of these copies' albums are the next canon
    pass's: what it reads of the files changed (media_files.content_at). In a
    transaction of its own, with no artist's mark: a pass holds those to its
    commit and may want the files a removal has, and one that runs now would
    set the mark behind this."""
    for part in id_batches(copies):
        with get_db_context() as db:
            db.execute(text("""UPDATE media_files f SET content_at = now()
                                 FROM album_variants v JOIN album_variants c ON c.album_id = v.album_id
                                WHERE f.album_variant_id = v.id AND c.id = ANY(CAST(:v AS int[]))"""), {"v": part})
            db.commit()


def _away_by_place(folders: Optional[Sequence[str]], elsewhere: bool) -> Dict[Optional[str], Dict[str, Any]]:
    """What is away, by the place that holds it: each of `folders` (every
    folder of the library by default) that holds any, and — with `elsewhere`
    — None for what lies under no folder. {place: {ids (every file of the
    copies away and each file away by itself), copies, files (these last)}}.
    A file lies in a folder by its stored path's prefix, the rule the
    Library's counts read (routers.settings._folders_state) and a folder's own
    files are (_files_of): a folder's count, its plan and its button agree by
    one rule. Folders never nest (library_root)."""
    import library_root
    every = library_root.paths()
    asked = every if folders is None else list(folders)
    prefix = {f.rstrip("/") + "/": f for f in asked}
    rows = db_query("""
        SELECT f.p AS place, array_agg(mf.id ORDER BY mf.id) AS ids,
               count(DISTINCT av.id) FILTER (WHERE av.absent_since IS NOT NULL) AS copies,
               count(*) FILTER (WHERE av.absent_since IS NULL) AS files
          FROM unnest(%(asked)s::text[]) AS f(p)
          JOIN media_files mf ON starts_with(mf.file_path, f.p)
          JOIN album_variants av ON av.id = mf.album_variant_id
         WHERE av.absent_since IS NOT NULL OR mf.absent_since IS NOT NULL
         GROUP BY f.p
        UNION ALL
        SELECT NULL, array_agg(mf.id ORDER BY mf.id), count(DISTINCT av.id) FILTER (WHERE av.absent_since IS NOT NULL),
               count(*) FILTER (WHERE av.absent_since IS NULL)
          FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
         WHERE %(elsewhere)s AND (av.absent_since IS NOT NULL OR mf.absent_since IS NOT NULL)
           AND NOT mf.file_path ^@ ANY(%(every)s::text[])
        HAVING count(*) > 0""",
                    {"asked": list(prefix), "elsewhere": elsewhere,
                     "every": [f.rstrip("/") + "/" for f in every]})
    return {(prefix[r["place"]] if r["place"] is not None else None):
            {"ids": list(r["ids"]), "copies": int(r["copies"]), "files": int(r["files"])} for r in rows}


def away_places(folders: Optional[Sequence[str]] = None, elsewhere: bool = True) -> List[Optional[str]]:
    """The places that hold a copy or a file away, of `folders` (every folder
    of the library by default) and — with `elsewhere` — None for those under
    no folder: what a removal's refusal looks at."""
    held = _away_by_place(folders, elsewhere)
    return sorted((p for p in held if p is not None)) + ([None] if None in held else [])


def plan_away_removal(folders: Optional[Sequence[str]] = None, elsewhere: bool = True) -> Dict[str, Any]:
    """The owner's removal of the copies and the files that are away — those
    under `folders` (every folder of the library by default: the Away row;
    one, a folder's row) and, with `elsewhere`, under no folder
    ("Elsewhere"): every such file whose folder answers now, planned as a
    Rescan's removal is (rolled back, its counts) and removed only at the
    yes — as the prune removed them before copies could be away: the files,
    the tracks only they held, the copy, the album and its own rows when
    nothing else holds it. Those whose folder does not answer wait for it
    (`waiting`, copies and files): the yes could not see they are still
    missing. A copy under no folder waits for none."""
    stats = _prune_stats()
    file_ids, waiting = [], 0
    for place, held in _away_by_place(folders, elsewhere).items():
        if place is not None and folder_unreachable(place):
            waiting += held["copies"] + held["files"]
        else:
            file_ids += held["ids"]
            stats["files_away"] += held["files"]
    file_ids.sort()
    stats["checked"] = len(file_ids)
    stats["waiting"] = waiting
    return _prune_files(file_ids, stats, dry_run=True, progress_cb=None, cancel_check=None)


def _files_of(folder: Optional[str]) -> List[int]:
    """The files a folder of the library holds — or, with None, the local
    files under no folder of it ("Elsewhere": a folder replaced before the
    library had several)."""
    import library_root
    if folder is not None:
        # its own files: never those of a folder that lies in it (no row does;
        # the rule is the deepest folder's, as folder_of's)
        inner = [p.rstrip("/") + "/" for p in library_root.paths()
                 if p != folder and library_root._under(p, folder)]
        return list(db_query_one("""SELECT coalesce(array_agg(id ORDER BY id), '{}') AS ids FROM media_files
                                     WHERE starts_with(file_path, %s) AND NOT file_path ^@ ANY(%s::text[])""",
                                 (folder.rstrip("/") + "/", inner))["ids"])
    return list(db_query_one("""SELECT coalesce(array_agg(id ORDER BY id), '{}') AS ids FROM media_files
                                 WHERE NOT file_path ^@ ANY(%s::text[])""",
                             ([p.rstrip("/") + "/" for p in library_root.paths()],))["ids"])


def plan_folder_removal(folder: Optional[str]) -> Dict[str, Any]:
    """"Forget this disk (folder) and its albums": what it alone holds,
    planned as every removal is — rolled back, its counts — and removed
    only at the owner's yes (remove_folder). Its files whether its folder
    answers or not: the files stay where they are, the library stops
    holding them (LIBRARY-FOLDERS-1 §4). None: the copies under no folder."""
    stats = _prune_stats()
    ids = _files_of(folder)
    stats["checked"] = len(ids)
    return _prune_files(ids, stats, dry_run=True, progress_cb=None, cancel_check=None)


def remove_folder(folder: Optional[Dict[str, Any]], counts: Dict[str, int],
                  progress_cb: Optional[callable] = None,
                  cancel_check: Optional[callable] = None) -> Dict[str, Any]:
    """The owner's yes to a folder's removal: its files as they are now (a
    file added since is the folder's too), and the folder's row in the same
    transaction. Held to what the question named: when it would now take
    more tracks, albums or artists, nothing goes and the stats come back
    with `grew`, a plan to ask again (prune_missing_files' rule). None: the
    copies under no folder, no row."""
    stats = _prune_stats()
    ids = _files_of(folder["path"] if folder else None)
    stats["checked"] = len(ids)
    def drop_row(db):
        db.execute(text("DELETE FROM library_folders WHERE id = :id"), {"id": folder["id"]})
        folder_pictures.forget(db, folder["path"])
        left_out.forget(db, folder["path"])
    import library_root
    out = _prune_files(ids, stats, dry_run=False, bound=counts,
                       then=drop_row if folder is not None and folder.get("id") is not None else None,
                       committed=library_root.invalidate,
                       progress_cb=progress_cb, cancel_check=cancel_check)
    if not out.get("grew"):
        logger.info("music folder %s forgotten: %s", folder["path"] if folder else "(elsewhere)",
                    {k: v for k, v in out.items() if k != "file_ids"})
    return out


def prune_missing_files(file_ids: Sequence[int], counts: Dict[str, int], uncut_ids: Collection[int] = (),
                        progress_cb: Optional[callable] = None,
                        cancel_check: Optional[callable] = None,
                        read_again: Optional[Callable[[Set[str]], Any]] = None) -> Dict[str, Any]:
    """Remove the DB records of a plan's files (plan_prune) — of them only
    those still missing: a file that came back since keeps its rows.
    `uncut_ids`: those of them whose image is there and no sheet cuts, as the
    question said (plan_prune) — they stay when a sheet names tracks again.

    `read_again(folders)`: called with the commit of a removal that took an
    image's slices — its file is there, held by nothing now, and the scan of
    its folder takes it whole.

    The yes covers what the question named (`counts`, the plan's). When the
    removal would now take more tracks, albums or artists — the catalogue
    changed while the question waited (an HQPlayer library forgotten, a
    phantom slot dropped) — nothing is removed: the stats come back with
    `grew` and the new `file_ids`, a plan to ask again.

    Deletion order: MediaFile → Track → AlbumVariant → Album → Artist, each
    step scoped to the rows the removed files justified — the phantom layer
    is not this function's business. DB-level ON DELETE CASCADE handles child
    tables (embeddings, stats, etc)."""
    stats = _prune_stats()
    missing, uncut = _still_missing(file_ids, set(uncut_ids), stats)
    folders = {path.rpartition("/")[0] for path in uncut.values()}
    return _prune_files(missing, stats, dry_run=False, bound=counts, uncut=list(uncut),
                        committed=(lambda: read_again(folders)) if folders and read_again else None,
                        progress_cb=progress_cb, cancel_check=cancel_check)


class _DiskNow:
    """The disk asked again, file by file, as a walk would find it: from its
    folder of the library down, every folder of the path listed by its exact
    name as a folder (not a link to one, nor one the disk keeps for itself:
    the walk enters neither) and the
    file by its exact name. A path under no folder of the library is missing;
    a case-only rename on a case-insensitive disk, or a folder swapped for a
    link, leaves the old spelling openable but not walked, so it is missing
    too. A folder of the library is asked first, once, whether it answers;
    each folder below is listed once."""

    def __init__(self):
        import library_root
        self._folders = library_root.paths()
        self.out: Dict[str, bool] = {}          # {a folder of the library asked about: it does not answer}
        self._listings: Dict[Tuple[str, ...], Optional[Dict[str, str]]] = {}

    def folder_of(self, path: str) -> Optional[str]:
        """The folder of the library the file lies in, asked whether it answers."""
        import library_root
        folder = library_root.folder_of(path, self._folders)
        if folder is not None and folder not in self.out:
            self.out[folder] = folder_unreachable(folder)
        return folder

    def listing(self, parts: Tuple[str, ...]) -> Optional[Dict[str, str]]:
        """{name: "dir", "file" or "other"} of a folder; None where it cannot be listed."""
        if parts not in self._listings:
            kinds: Optional[Dict[str, str]] = {}
            try:
                with os.scandir(file_stat.openable(os.path.join(*parts))) as it:
                    for entry in it:
                        kinds[entry.name] = (
                            "dir" if entry.is_dir(follow_symlinks=False) and not is_system_folder(entry.name)
                            else "file" if entry.is_file() else "other")
            except (FileNotFoundError, NotADirectoryError):
                kinds = {}
            except OSError as e:
                logger.warning(f"What {os.path.join(*parts)} holds is kept, it cannot be listed: {e}")
                kinds = None
            self._listings[parts] = kinds
        return self._listings[parts]

    def holds(self, path: str) -> Optional[bool]:
        """Whether the file is there; None where that cannot be asked."""
        folder = self.folder_of(path)
        if folder is None:
            return False
        if self.out[folder]:
            return None
        top = str(Path(settings.translate_to_local_path(folder)).absolute())
        *names, name = path[len(folder.rstrip("/")) + 1:].split("/")
        for depth in range(len(names) + 1):
            kinds = self.listing((top, *names[:depth]))
            if kinds is None:
                return None
            want = names[depth] if depth < len(names) else name
            if kinds.get(want) != ("dir" if depth < len(names) else "file"):
                return False
        return True


def _still_missing(file_ids: Sequence[int], asked_uncut: Set[int],
                   stats: Dict[str, Any]) -> Tuple[List[int], Dict[int, str]]:
    """Of a plan's files, those still in the catalog and still missing now,
    judged as the plan's walk judged them (_DiskNow). A folder that cannot be
    listed keeps what lies under it, as the walk keeps unread folders. Each
    folder of the library is asked first: one that does not answer keeps
    every file of it — and where no file's folder answers, nothing goes and
    the refusal is said (`refused`).

    Apart from them, by id with its path: the slices of an image that is
    there, whose folder's cue sheets are read now and give it no track."""
    with get_db_context() as db:
        rows = [r for part in id_batches(list(file_ids)) for r in db.execute(text(
            "SELECT id, file_path, cue_start_seconds IS NOT NULL FROM media_files "
            "WHERE id = ANY(CAST(:ids AS int[]))"), {"ids": part})]
    stats["checked"] = len(rows)
    disk = _DiskNow()
    for _id, path, _slice in rows:
        disk.folder_of(path)
    if disk.out and all(disk.out.values()):
        # the yes's route refused this already (main.scan_prune): only a
        # folder gone since then reaches here — an expected state
        logger.warning("Prune aborted at the yes: no folder of its files answers")
        stats["refused"] = removal_words(next(filter(None, map(folder_refused, disk.out)), ""))
        return [], {}

    import library_watch
    written = library_watch.being_written()
    sheets: Dict[Path, cue_sheet.CueMap] = {}

    def cuts_nothing(image: Path) -> bool:
        """The sheets beside it, as the walk that asked read them: one or
        more, each readable, none that names its tracks or is being written."""
        if image.parent not in sheets:
            kinds = disk.listing(image.parent.parts) or {}
            sheets[image.parent] = cue_sheet.build_cue_map(
                [Path(file_stat.openable(str(image.parent / name))) for name, kind in kinds.items()
                 if kind == "file" and name.lower().endswith(".cue") and not hidden_name(name)], is_audio)
        said = sheets[image.parent]
        return (bool(said.empty) and not said.unread and str(image) not in said.images
                and not any(str(cue) in written or file_stat.writer_holds(str(cue)) for cue in said.empty))

    missing: List[int] = []
    uncut: Dict[int, str] = {}
    for mf_id, path, is_slice in rows:
        there = disk.holds(path)
        if there is None:
            stats["kept_unread"] += 1
        elif not there:
            missing.append(mf_id)
        elif mf_id in asked_uncut and is_slice and cuts_nothing(Path(settings.translate_to_local_path(path)).absolute()):
            uncut[mf_id] = path
    left = len(file_ids) - len(missing) - len(uncut)
    if left:
        logger.info(f"Prune at the yes: {left} of the plan's "
                    f"{len(file_ids)} files are back, unread, not connected or already gone, and are left")
    return missing, uncut


# An album a removal of its copy leaves held by nothing — no copy, no
# tracklist slot, not a pick of the seed's — goes with that copy, correlated
# against an `albums` row aliased {al}. Every removal of a copy reads this one
# rule: the Rescan's prune, a move of files out of an album, the CUE
# supersede, an HQPlayer library's forget. A pick stays even with no slot at
# all (owned before the seed, never bound, then removed), as it stays
# everywhere else.
ALBUM_HELD_BY_NOTHING = """NOT EXISTS (SELECT 1 FROM album_variants h_av WHERE h_av.album_id = {al}.id)
           AND NOT EXISTS (SELECT 1 FROM album_tracks h_at WHERE h_at.album_id = {al}.id)
           AND NOT EXISTS (SELECT 1 FROM seed_picks h_sp WHERE h_sp.album_id = {al}.id)"""

# An album that stays a card when its last copy moves to another, correlated as
# above: a record listed with its tracklist whoever owns it — of a release
# group, another node's, a pick of the seed's — or one that keeps a song no
# file here has and somebody heard or analysed (a stream's). Any other is no
# record: a tracklist is MusicBrainz's and comes with a group, and its slots an
# earlier release wrote of its files' tags. Left behind, it was offered as
# missing with the owner's own songs on it (B-727).
ALBUM_STANDS = """(EXISTS (SELECT 1 FROM album_tracks s_at WHERE s_at.album_id = {al}.id)
           AND ({al}.musicbrainz_id IS NOT NULL OR {al}.imported
                OR EXISTS (SELECT 1 FROM seed_picks s_sp WHERE s_sp.album_id = {al}.id)
                OR EXISTS (SELECT 1 FROM album_tracks s_at WHERE s_at.album_id = {al}.id
                              AND NOT EXISTS (SELECT 1 FROM owned_files s_f WHERE s_f.track_id = s_at.track_id)
                              AND (EXISTS (SELECT 1 FROM embeddings s_e WHERE s_e.track_id = s_at.track_id)
                                   OR EXISTS (SELECT 1 FROM listening_history s_l WHERE s_l.track_id = s_at.track_id)
                                   OR EXISTS (SELECT 1 FROM demo_plays s_d WHERE s_d.track_id = s_at.track_id)))))"""


class _DiscOf(NamedTuple):
    """A disc of a copy: an album tag and its files' own number."""
    album: Optional[str]
    copy: int
    title: Optional[str]    # the copy's own (raw_title)
    tag: Optional[str]
    own: int


def _discs_of(db: Session, copies: List[int]) -> Set[_DiscOf]:
    return {_DiscOf(*r) for part in id_batches(copies) for r in db.execute(text("""
        SELECT DISTINCT av.album_id::text, av.id, av.raw_title, btrim(f.raw_album), coalesce(f.disc_number, 1)
          FROM album_variants av JOIN media_files f ON f.album_variant_id = av.id
         WHERE av.id = ANY(CAST(:v AS int[]))"""), {"v": part})}


def _retitle(db: Session, went: Set[_DiscOf], left: Set[_DiscOf]) -> None:
    """The copies a disc went from are called by the files they have left
    (album_identity.tag_left)."""
    gone, tags = defaultdict(set), defaultdict(set)
    for d in went:
        gone[d.copy, d.title].add(d.tag)
    for d in left:
        tags[d.copy].add(d.tag)
    for (copy, title), its in gone.items():
        new = tag_left(title, its, tags[copy])
        if new != title:
            db.execute(text("UPDATE album_variants SET raw_title = :t WHERE id = :v"), {"t": new, "v": copy})


def _prune_files(missing_ids: List[int], stats: Dict[str, Any], *, dry_run: bool,
                 progress_cb: Optional[callable], cancel_check: Optional[callable],
                 bound: Optional[Dict[str, int]] = None,
                 uncut: Collection[int] = (),
                 then: Optional[callable] = None,
                 committed: Optional[callable] = None) -> Dict[str, Any]:
    """`uncut`: the slices that go with `missing_ids` though their image is on
    the disk (plan_prune). `then(db)`: a last statement of the removal's own transaction (a
    folder's row, which goes with its files or not at all); `committed()`,
    what follows its commit at once (the folders' rows read again)."""
    missing_ids = [*missing_ids, *uncut]
    if dry_run:
        stats["file_ids"], stats["uncut_ids"] = missing_ids, list(uncut)
    if not missing_ids:
        logger.info("Prune: no missing files found")
        if then is not None and not dry_run:
            with get_db_context() as db:
                then(db)
                db.commit()
            if committed is not None:
                committed()
        return stats

    stats["pruned"] = len(missing_ids)
    with get_db_context() as db:
        lock_credits(db)
        logger.info(f"{'Planning the removal of' if dry_run else 'Pruning'} "
                    f"{len(missing_ids)} missing media files")

        if progress_cb and not dry_run:
            progress_cb(f"Removing {len(missing_ids)} missing files...")

        # Everything below is scoped to the rows THESE files justified. The
        # prune reconciles the file layer; a global "delete what nothing
        # references" sweep reads the whole phantom layer as orphans — a track
        # with no media_file IS a phantom, an album with no variant IS a
        # phantom album, an artist with no tracks IS a minted similar. On
        # 2026-09-01 such a sweep deleted 2.97M tracks, 282k albums and 311k
        # artists (with their bios, tags and similars) on a 12-file prune.
        # Each statement names the set a part at a time (db_pool.ID_BATCH:
        # PostgreSQL plans an id array element by element, MEM-BOUND-1) and
        # runs over every part before the next statement: each row's rule
        # reads what the whole step before it left, as one statement would.
        track_ids: set = set()
        variant_ids: set = set()
        files_of: Dict[int, int] = {}
        for part in id_batches(missing_ids):
            for vid, tracks, n in db.execute(text("""
                SELECT album_variant_id, array_agg(DISTINCT track_id), count(*) FROM media_files
                 WHERE id = ANY(CAST(:ids AS int[])) GROUP BY album_variant_id
            """), {"ids": part}):
                track_ids.update(t for t in tracks if t is not None)
                variant_ids.add(vid)
                files_of[vid] = files_of.get(vid, 0) + n
        tracks_named = sorted(str(t) for t in track_ids)
        variants_named = sorted(v for v in variant_ids if v is not None)
        # an image's slices are no copy that went: its file is there
        images: set = set()
        uncut_variants: set = set()
        for part in id_batches(list(uncut)):
            for path, vid in db.execute(text("""
                SELECT DISTINCT file_path, album_variant_id FROM media_files WHERE id = ANY(CAST(:ids AS int[]))
            """), {"ids": part}):
                images.add(path)
                uncut_variants.add(vid)
        stats["uncut"], stats["uncut_slices"] = len(images), len(uncut)

        album_ids: set = set()
        for part in id_batches(variants_named):
            album_ids.update(str(r[0]) for r in db.execute(text("""
                SELECT DISTINCT album_id FROM album_variants
                WHERE id = ANY(CAST(:ids AS int[])) AND album_id IS NOT NULL
            """), {"ids": part}))
        albums_named = sorted(album_ids)

        # Artist links and credits cascade with the track/album rows, so the
        # candidates have to be read before the deletes, not after.
        artist_ids: set = set()
        for part in id_batches(tracks_named):
            artist_ids.update(str(r[0]) for r in db.execute(text("""
                SELECT artist_id FROM track_artists WHERE track_id = ANY(CAST(:t AS uuid[]))
                UNION
                SELECT artist_id FROM track_credits WHERE track_id = ANY(CAST(:t AS uuid[]))
            """), {"t": part}))
        for part in id_batches(albums_named):
            artist_ids.update(str(r[0]) for r in db.execute(text(
                "SELECT artist_id FROM album_artists WHERE album_id = ANY(CAST(:a AS uuid[]))"),
                {"a": part}))

        discs = _discs_of(db, variants_named)
        outworn: set = set()
        for part in id_batches(missing_ids):
            outworn.update(filter(None, db.execute(text(
                "DELETE FROM media_files WHERE id = ANY(CAST(:ids AS int[])) RETURNING cover_id::text"),
                {"ids": part}).scalars()))

        # Only true orphans go (canon.identity.ORPHAN_TRACK_SQL): embeddings +
        # analysis_sources cascade with the track, and neither the node's own
        # streamed enrichment nor rows a CGNAT peer push-seeded here (carry)
        # can be re-derived without the audio. The file is gone; the analysis
        # of it is still real. A listen is the same kind of fact, and a track
        # that is also a phantom album's slot stays that album's track.
        stats["orphan_tracks"] = 0
        for part in id_batches(tracks_named):
            stats["orphan_tracks"] += db.execute(text(f"""
                DELETE FROM tracks t WHERE t.id = ANY(CAST(:ids AS uuid[]))
                  AND {ORPHAN_TRACK_SQL.format(t='t')}
            """), {"ids": part}).rowcount

        gone_variants = []
        for part in id_batches(variants_named):
            gone_variants += db.execute(text("""
                DELETE FROM album_variants av WHERE av.id = ANY(CAST(:ids AS int[]))
                  AND NOT EXISTS (SELECT 1 FROM media_files mf WHERE mf.album_variant_id = av.id)
                RETURNING av.id, av.album_id
            """), {"ids": part}).fetchall()
        stats["orphan_variants"] = len(gone_variants)

        gone_albums: set = set()
        for part in id_batches(albums_named):
            gone_albums.update(db.execute(text(f"""
                DELETE FROM albums a WHERE a.id = ANY(CAST(:ids AS uuid[]))
                  AND {ALBUM_HELD_BY_NOTHING.format(al='a')}
                RETURNING a.id
            """), {"ids": part}).scalars())
        stats["orphan_albums"] = len(gone_albums)
        # A copy that goes while its album stays is a copy, not music: the
        # question names it apart from the files.
        copies = [vid for vid, album in gone_variants if album not in gone_albums and vid not in uncut_variants]
        stats["copies"] = len(copies)
        stats["copy_files"] = sum(files_of.get(v, 0) for v in copies)

        # the files left of these tracks name their composers and their guests
        # again (a copy gone takes its tags' names with it); the sweep below
        # counts the artists that leaves uncredited
        derive_left(db, tracks_named, sweep=False, ask=not dry_run)
        stats["orphan_artists"] = 0
        for part in id_batches(sorted(artist_ids)):
            stats["orphan_artists"] += db.execute(text(f"""
                DELETE FROM artists ar WHERE ar.id = ANY(CAST(:ids AS uuid[]))
                  AND {ARTIST_UNCREDITED.format(a='ar')}
            """), {"ids": part}).rowcount

        if dry_run:
            db.rollback()
            logger.info("Prune plan: %s", {k: v for k, v in stats.items() if k not in ("file_ids", "uncut_ids")})
            return stats
        if bound is not None and any(prune_counts(stats)[k] > bound[k] for k in _BOUND):
            db.rollback()
            stats["grew"], stats["file_ids"], stats["uncut_ids"] = True, missing_ids, list(uncut)
            logger.info("Prune at the yes would remove more than it asked about "
                        f"({prune_counts(stats)} > {bound}): nothing removed, asked again")
            return stats

        # A track whose analysis-source file was among the removed keeps its
        # other files with none of them elected: elect again, or no pending
        # query would ever see the track.
        still_held = [str(t) for part in id_batches(tracks_named) for t in db.execute(text("""
            SELECT DISTINCT track_id FROM media_files WHERE track_id = ANY(CAST(:ids AS uuid[]))
        """), {"ids": part}).scalars()]
        for tid in still_held:
            elect_analysis_source(db, tid)
        left = _discs_of(db, variants_named)
        _retitle(db, discs - left, left)
        short: List[int] = [vid for part in id_batches(sorted({d.album for d in discs - left}))
                            for vid in db.execute(text("""
            SELECT id FROM album_variants WHERE album_id = ANY(CAST(:a AS uuid[])) AND absent_since IS NULL
        """), {"a": part}).scalars()]
        lost = [vid for part in id_batches(variants_named) for vid in db.execute(text("""
            SELECT id FROM album_variants WHERE id = ANY(CAST(:v AS int[])) AND absent_since IS NULL
        """), {"v": part}).scalars()]
        name_by_discs(db, albums_named)
        if then is not None:
            then(db)
        for part in id_batches(sorted(outworn)):
            covers.let_go(db, part)
        db.commit()
    if committed is not None:
        committed()

    _due_again(short)
    if not _deal_again(short, lost):
        _due_again(lost)
    stats["relinked"] = _relink(still_held, progress_cb, cancel_check)
    logger.info(f"Prune complete: {stats}")
    return stats
