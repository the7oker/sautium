"""The files a scan found and did not add, and why (SCAN-LEFT-1, 2026-12-23,
B-572, B-573). Until then a file with no title tag, or one the reader could
not take, was a line of the log and nothing else; and until 2026-12-27
(SCAN-ORDER-1, B-589, B-698) a folder a scan could not go into was a count,
and a link to a folder nothing at all.

THE LIST (`library_left_out`) is the walk's word, as the pictures' is
(folder_pictures): a file a walk met that no `media_files` row holds, with
the reason. A file that is in the library is never on it, whatever its last
read said. A row goes once a file of its path is in the library, once a walk
of its folder no longer meets it, and with its folder; a round cut short, a
folder that does not answer and one that could not be read take none away.

A FOLDER NO SCAN WENT INTO is on it by itself, its parent as `folder`: one the
system does not open to the node, one that answered no more or with an error,
each until a walk lists it, and a link to a folder outside the library's own
(inside them the folder is met under its own name). No scan follows such a
link: it may lead anywhere, and round in a circle. A folder of the library
itself is never on the list: it has its state, and words of its own.

A FILE STILL ARRIVING IS NOT SAID. Half a file reads as a damaged one, and a
WavPack or an APE keeps its tags at its end. No scan says a file a writer is
known to hold (library_watch, file_stat.writer_holds) or one that changed
since the walk met it. And a round the folder watcher asked for says nothing
by itself — it runs because something is being written there: what its burst
left out is said once the burst is over, with nothing in the library still
being written (Landed), at the step that starts the canon over the same
files. So an album copied in is one word at its end, not one a file.

THE PATH is kept as media_files spells it, folder and name apart. A name that
is no Unicode (a disk written under another encoding) fits no text column:
each such byte is written `//xE9` (`storable`). No name and no folder's path
past its first characters holds `//`, so two files never share a row.

The owner's file names: local only — never synced, sealed, shared, seeded or
in a support bundle, which gets the counts alone; and not in his backup, for
a scan makes the list again.
"""

import codecs
import errno
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

import file_stat
from db_pool import db_query, id_batches

logger = logging.getLogger(__name__)

NO_TITLE, NO_ARTIST, TOO_LONG, UNREADABLE = "no_title", "no_artist", "too_long", "unreadable"
# A cue sheet that could not be read, and one that opens and names no track
SHEET, SHEET_EMPTY = "sheet", "sheet_empty"
FORMAT, NAME, FAILED = "format", "name", "failed"
# A folder the walk could not list, and a link to one it does not follow
FOLDER_CLOSED, FOLDER_GONE, FOLDER_FAILED = "folder_closed", "folder_gone", "folder_failed"
FOLDER_LINK = "folder_link"
NOT_LISTED = (FOLDER_CLOSED, FOLDER_GONE, FOLDER_FAILED)
FOLDERS = frozenset((*NOT_LISTED, FOLDER_LINK))

# Audio in a format the scan does not take: said, where any other file of a
# music folder (a log, a booklet, a video, a playlist) is passed over. A
# suffix video files wear as well (`.mp4`, `.webm`) and a disc image's
# (`.iso`) name no audio file by themselves. A `.fla` is taken by what it
# holds, and is one of these where that is no FLAC (scanner.not_flac).
OTHER_AUDIO = frozenset({
    ".aac", ".ac3", ".aifc", ".amr", ".au", ".caf", ".dts", ".eac3", ".la", ".m4b", ".m4p",
    ".mka", ".mp1", ".mp2", ".mp+", ".mpc", ".mpp", ".ofr", ".ofs", ".oga", ".opus", ".ra", ".rf64",
    ".shn", ".snd", ".spx", ".tak", ".thd", ".w64", ".wave", ".wma"})

_NO_ANSWER = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ENOTCONN, errno.ESTALE, errno.ENODEV, errno.EHOSTDOWN})


def why_not_listed(err: OSError) -> str:
    """The reason of a folder whose listing failed with `err`."""
    if err.errno in (errno.EACCES, errno.EPERM):
        return FOLDER_CLOSED
    return FOLDER_GONE if err.errno in _NO_ANSWER else FOLDER_FAILED


_A_FILE_S_NAME = re.compile(r"\.(?=[0-9]*[A-Za-z])[A-Za-z0-9]{1,5}$")


def leads_to_a_folder(link: str) -> bool:
    """Whether a link is one to a folder — of a link that leads nowhere here,
    by all there is to tell, its name: a container sees nothing outside its
    mounts, so a link that leaves them hangs there. `song.flac` was one to a
    file, `Vol. 2` was not."""
    return os.path.isdir(link) or not os.path.exists(link) and _A_FILE_S_NAME.search(link) is None


def lies_in(link: str, folders: Iterable[str]) -> bool:
    """Whether a link leads inside one of the folders, wherever they lie."""
    real = os.path.join(os.path.realpath(link), "")
    return any(real.startswith(os.path.join(os.path.realpath(folder), "")) for folder in folders)


_ESCAPED = re.compile("//x[0-9A-F]{2}")


def _bytes_said(error: UnicodeDecodeError) -> Tuple[str, int]:
    return "".join(f"//x{b:02X}" for b in error.object[error.start:error.end]), error.end


codecs.register_error("sautium.bytes_said", _bytes_said)


def storable(path: str) -> str:
    """`path` as a text column takes it: itself, or with each byte that is no
    UTF-8 as `//xE9`."""
    return os.fsencode(path).decode("utf-8", "sautium.bytes_said")


def _parts(path: str) -> Tuple[str, str]:
    folder, _, name = path.rpartition("/")
    return storable(folder), storable(name)


# The folder whose listing speaks for a row: the one a file or a link lies in,
# and of a folder that could not be listed itself
_BY = (f"({{0}}.folder || '/' || CASE WHEN {{0}}.reason IN ({', '.join(map(repr, NOT_LISTED))}) "
       "THEN {0}.name || '/' ELSE '' END)")
_IN_SCOPE = f"""(EXISTS (SELECT 1 FROM unnest(CAST(:deep AS text[])) f WHERE starts_with({_BY}, f))
                OR {_BY} = ANY(CAST(:alone AS text[])))"""


def _by(host: str, reason: str) -> str:
    """_BY of a path met."""
    return (host if reason in NOT_LISTED else host.rpartition("/")[0]) + "/"


def record(db: Session, met: Dict[str, str], *, scopes: Sequence[Tuple[str, bool]],
           unread: Sequence[str], held: Iterable[str], library: Sequence[str],
           says: bool, arriving: Callable[[str], bool]) -> Dict[str, int]:
    """What a whole round leaves on the list. `met`: each file it met and did
    not add, by stored path, with the reason; `scopes`: what it walked, of
    the folders that answer still; `unread`: the folders in them it could not
    list; `held`: the files it left to a writer, judged by no round;
    `library`: the library's folders. `says`: the round may add a row —
    but for a file `arriving` says is still being written. Returns how many
    of `met` the list holds now, by reason. The caller commits."""
    _name_met(db, met, held)
    params = {**_scoped(scopes),
              "unread": [storable(u).rstrip("/") + "/" for u in unread],
              "library": [f.rstrip("/") + "/" for f in library]}
    taken(db)
    moved = db.execute(text("""
        DELETE FROM library_left_out lo
         WHERE NOT EXISTS (SELECT 1 FROM unnest(CAST(:library AS text[])) f WHERE starts_with(lo.folder || '/', f))"""),
                       params).rowcount
    moved += db.execute(text(f"""
        DELETE FROM library_left_out lo
         WHERE {_IN_SCOPE.format("lo")}
           AND NOT EXISTS (SELECT 1 FROM unnest(CAST(:unread AS text[])) f WHERE starts_with(lo.folder || '/', f))
           AND NOT EXISTS (SELECT 1 FROM left_out_met m WHERE m.folder = lo.folder AND m.name = lo.name)"""),
                        params).rowcount
    moved += db.execute(text(f"""
        UPDATE library_left_out lo SET reason = m.reason FROM left_out_met m
         WHERE m.folder = lo.folder AND m.name = lo.name AND m.reason <> lo.reason
           AND {_IN_SCOPE.format("m")}"""), params).rowcount
    if says:
        moved += _add(db, met, scopes, arriving)
    if moved:
        _wake(db)
    return {r.said: r.n for r in db.execute(text(f"""
        SELECT x.reason::text AS said, count(*) AS n
          FROM (SELECT {_AS_SAID.format("lo")} AS reason FROM library_left_out lo
                  JOIN left_out_met m ON m.folder = lo.folder AND m.name = lo.name AND m.reason IS NOT NULL) x
         GROUP BY x.reason ORDER BY x.reason"""))}


def _name_met(db: Session, met: Dict[str, str], held: Iterable[str] = ()) -> None:
    """`met` as a table of this transaction, `held` with them under no
    reason. A library with no tags may bring tens of thousands: named in the
    statements themselves they took 200 MB of the server's memory
    (db_pool.ID_BATCH)."""
    db.execute(text("""CREATE TEMP TABLE left_out_met (folder text, name text, reason left_out_reason)
                       ON COMMIT DROP"""))
    for part in id_batches([*met.items(), *((path, None) for path in held)]):
        parts = [_parts(path) for path, _reason in part]
        db.execute(text("""INSERT INTO left_out_met SELECT * FROM unnest(
                               CAST(:folders AS text[]), CAST(:names AS text[]), CAST(:reasons AS left_out_reason[]))"""),
                   {"folders": [f for f, _n in parts], "names": [n for _f, n in parts],
                    "reasons": [reason for _path, reason in part]})
    db.execute(text("ANALYZE left_out_met"))


def _scoped(scopes: Sequence[Tuple[str, bool]]) -> Dict[str, List[str]]:
    return {"deep": [s.rstrip("/") + "/" for s, recursive in scopes if recursive],
            "alone": [s.rstrip("/") + "/" for s, recursive in scopes if not recursive]}


def _add(db: Session, met: Dict[str, str], scopes: Sequence[Tuple[str, bool]],
         arriving: Callable[[str], bool]) -> int:
    """The files of `met` (_name_met) in `scopes` that neither the list nor
    the library holds, put on the list — but for one still `arriving`."""
    new = db.execute(text(f"""
        SELECT m.folder, m.name, m.reason::text AS reason FROM left_out_met m
         WHERE m.reason IS NOT NULL AND {_IN_SCOPE.format("m")}
           AND NOT EXISTS (SELECT 1 FROM library_left_out lo WHERE lo.folder = m.folder AND lo.name = m.name)
           AND NOT EXISTS (SELECT 1 FROM media_files mf WHERE mf.file_path = m.folder || '/' || m.name)"""),
                     _scoped(scopes)).fetchall()
    path_of = {_parts(path): path for path in met}
    new = [r for r in new if not arriving(path_of[(r.folder, r.name)])]
    for part in id_batches(new):
        # one word, one instant — the transaction's: what its toast counts (standing)
        db.execute(text("""
            INSERT INTO library_left_out (folder, name, reason, since)
            SELECT m.*, now() FROM unnest(
                CAST(:folders AS text[]), CAST(:names AS text[]), CAST(:reasons AS left_out_reason[])) m"""),
            {"folders": [r.folder for r in part], "names": [r.name for r in part],
             "reasons": [r.reason for r in part]})
    return len(new)


def moves(path: Path, met: file_stat.FileStat, written: Set[str]) -> bool:
    """A writer is known to hold the file, or it changed since a walk met it
    as `met`; `written` as library_watch.being_written says."""
    if str(path) in written or file_stat.writer_holds(str(path)):
        return True
    try:
        return file_stat.stat_of(str(path)) != met
    except OSError:
        return True


class Landed:
    """What the folder watcher's rounds left out, until it is said: the
    files of the burst, each as its last round met it, and the files left to
    a writer. The scan queue's worker alone touches it (main._scan_loop)."""

    def __init__(self) -> None:
        self._met: Dict[str, Tuple[str, Optional[Path], Optional[file_stat.FileStat]]] = {}
        self._held: Set[str] = set()

    def round(self, met: Dict[str, Tuple[str, Optional[Path], Optional[file_stat.FileStat]]],
              held: Dict[str, Path], scopes: Sequence[Tuple[str, bool]], unread: Sequence[str]) -> None:
        """A whole round ended. `met`: each file it left out and did not say
        (one asked for says its own), by stored path — the reason, and the
        file as the walk met it where its contents decided; `held`: those it
        left to a writer; `scopes`, `unread`: as record takes them. The round
        is the newest word on every folder it walked: a file it took, or met
        no more, is not said by an earlier one's."""
        walked = _scoped(scopes)
        deep, alone = tuple(walked["deep"]), set(walked["alone"])
        shut = tuple(folder.rstrip("/") + "/" for folder in unread)

        def judged(host: str, reason: str) -> bool:
            folder = _by(host, reason)
            return ((folder in alone or folder.startswith(deep))
                    and host not in held and not folder.startswith(shut))

        self._met = {**{host: left for host, left in self._met.items() if not judged(host, left[0])}, **met}
        self._held.update(str(path) for path in held.values())

    def say(self) -> None:
        """The burst is over, no round waits: its files go on the list, one
        instant for all. While a file of the library is still being written
        the burst is not over — its close brings a round, and that round's
        end comes here again."""
        import library_root
        import library_watch
        from database import get_db_context
        if not self._met:
            return
        written = library_watch.being_written()
        self._held = {path for path in self._held if file_stat.writer_holds(path)}
        if written or self._held:
            return

        def arriving(host: str) -> bool:
            _why, path, stat = self._met[host]
            return path is not None and moves(path, stat, written)

        met = {host: why for host, (why, _path, _stat) in self._met.items()}
        with get_db_context() as db:
            _name_met(db, met)
            if _add(db, met, [(folder, True) for folder in library_root.paths()], arriving):
                _wake(db)
            db.commit()
        self._met = {}


landed = Landed()


def _wake(db: Session) -> None:
    db.execute(text("SELECT pg_notify('sautium_notices', '')"))


def taken(db: Session) -> None:
    """The files the library holds now leave the list — after a round cut
    short too: being held is proof."""
    if db.execute(text("""DELETE FROM library_left_out lo USING media_files mf
                           WHERE mf.file_path = lo.folder || '/' || lo.name""")).rowcount:
        _wake(db)


def forget(db: Session, folder: str) -> None:
    """A folder left the library: its files leave the list."""
    if db.execute(text("DELETE FROM library_left_out lo WHERE starts_with(lo.folder || '/', :f)"),
                  {"f": folder.rstrip("/") + "/"}).rowcount:
        _wake(db)


# ── what is said ─────────────────────────────────────────────────────────────

# A sheet that names no track is said with those that do not open: its page
# alone tells them apart (listed).
_AS_SAID = f"CASE {{0}}.reason WHEN '{SHEET_EMPTY}' THEN '{SHEET}' ELSE {{0}}.reason END"

_SAID = {NO_TITLE: ("has no title tag", "have no title tag"),
         NO_ARTIST: ("has no artist tag", "have no artist tag"),
         TOO_LONG: ("has a title or an artist that is too long", "have a title or an artist that is too long"),
         UNREADABLE: ("could not be read", "could not be read"),
         SHEET: ("is a cue sheet that could not be read", "are cue sheets that could not be read"),
         FORMAT: ("is in a format Sautium does not read", "are in a format Sautium does not read"),
         NAME: ("has a name in an unknown encoding", "have a name in an unknown encoding"),
         FAILED: ("could not be saved", "could not be saved"),
         FOLDER_CLOSED: ("is closed to Sautium", "are closed to Sautium"),
         FOLDER_GONE: ("was gone when its turn came", "were gone when their turn came"),
         FOLDER_FAILED: ("could not be read", "could not be read"),
         FOLDER_LINK: ("is a link", "are links")}


def said(counts: Dict[str, int]) -> str:
    """The counts in a progress line: "284 files were not added: 253 have no
    title tag, 31 could not be read — 1 folder was not scanned: 1 is a link";
    "" of none."""
    def of(what: str, done: str, counts: Dict[str, int]) -> str:
        n = sum(counts.values())
        return (f"{n} {what}{'' if n == 1 else 's'} {'was' if n == 1 else 'were'} not {done}: "
                + ", ".join(f"{k} {_SAID[reason][k != 1]}" for reason, k in counts.items())) if n else ""
    return " — ".join(filter(None, (
        of("file", "added", {reason: k for reason, k in counts.items() if reason not in FOLDERS}),
        of("folder", "scanned", {reason: k for reason, k in counts.items() if reason in FOLDERS}))))


def unsaid(unread: int, counts: Dict[str, int]) -> int:
    """Of the folders a round could not list, how many `said` leaves out: a
    folder of the library itself, and one a watcher's round met first."""
    return unread - sum(counts.get(reason, 0) for reason in NOT_LISTED)


# The newest instant a file was put on the list, as this process has seen it.
# It only grows: with the newest files gone from the list, the older ones'
# instant would else read as news a second time (window.notices._news).
_onset: Optional[datetime] = None
_onset_lock = threading.Lock()


NEWS_MAX = 40


def standing() -> Optional[Dict[str, Any]]:
    """The list as the notices channel holds it: how many files by reason,
    the same of each instant that put any there (`news`, the NEWS_MAX latest),
    and the last one's (`since`). None while the list is empty. A page counts
    from what it told last: files that land with a pause between them are
    several bursts, and one toast (window.notices.apply)."""
    global _onset
    rows = db_query(f"""
        SELECT reason, sum(n)::int AS files, max(since) AS newest,
               array_agg(since ORDER BY since) FILTER (WHERE step <= {NEWS_MAX}) AS instants,
               array_agg(n ORDER BY since) FILTER (WHERE step <= {NEWS_MAX}) AS counts
          FROM (SELECT {_AS_SAID.format("lo")} AS reason, since, count(*)::int AS n,
                       dense_rank() OVER (ORDER BY since DESC) AS step
                  FROM library_left_out lo GROUP BY 1, 2) x
         GROUP BY reason ORDER BY reason""")
    if not rows:
        return None
    newest = max(r["newest"] for r in rows)
    with _onset_lock:
        since = _onset = max(_onset, newest) if _onset else newest
    news: Dict[str, Dict[str, int]] = {}
    for r in rows:
        for at, n in zip(r["instants"] or (), r["counts"] or ()):
            news.setdefault(at.isoformat(), {})[r["reason"]] = n
    return {"since": since, "files": {r["reason"]: r["files"] for r in rows}, "news": news}


FOLDERS_MAX, NAMES_MAX = 300, 200


def _shown(part: str) -> str:
    """A name, or a folder's path inside a folder of the library, as a page
    writes it: a byte of no known letter as `\ufffd`."""
    return _ESCAPED.sub("\ufffd", part)


def listed() -> List[Dict[str, Any]]:
    """The list as its page shows it. `empty`: one of the reason's sheets
    opens and names no track."""
    return by_folder(f"""SELECT {_AS_SAID.format("lo")} AS reason, lo.reason = '{SHEET_EMPTY}' AS empty, folder, name
                           FROM library_left_out lo""")


def by_folder(files: str) -> List[Dict[str, Any]]:
    """Files (SQL: `reason`, `empty`, `folder`, `name` of each) as a page of
    them shows them: by reason, by folder — the library's folder it lies in
    (`place`) and its path there — with the names in order; of a reason
    FOLDERS_MAX folders and of a folder NAMES_MAX names, each with what it
    holds in all."""
    import library_root
    places = {f["path"]: library_root.folder_name(f) for f in library_root.given()}
    groups: Dict[str, Dict[str, Any]] = {}
    for r in db_query(f"""
        SELECT * FROM (
            SELECT reason::text AS said, reason, folder, count(*) AS files,
                   bool_or(bool_or(empty)) OVER of_reason AS empty,
                   (array_agg(name ORDER BY name))[1:%(names)s] AS names,
                   sum(count(*)) OVER of_reason AS all_files, count(*) OVER of_reason AS all_folders,
                   row_number() OVER (of_reason ORDER BY folder) AS place
              FROM ({files}) x
             GROUP BY reason, folder
            WINDOW of_reason AS (PARTITION BY reason)) g
         WHERE place <= %(folders)s ORDER BY reason, place""", {"names": NAMES_MAX, "folders": FOLDERS_MAX}):
        group = groups.setdefault(r["said"], {"reason": r["said"], "files": int(r["all_files"]), "empty": r["empty"],
                                              "more_folders": max(0, r["all_folders"] - FOLDERS_MAX), "folders": []})
        place = library_root.folder_of(r["folder"], list(places))
        inside = r["folder"] if place is None else r["folder"][len(place.rstrip("/")) + 1:]
        group["folders"].append({"place": places.get(place), "folder": _shown(inside), "files": r["files"],
                                 "names": [_shown(n) for n in r["names"]]})
    return list(groups.values())
