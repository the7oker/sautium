"""album_titles_v1 (KEY-SCRIPT-2, B-547): the one-time step that takes apart
what the album key of before joined, and gives an album named after another its
own title back.

Until 2026-12-22 an album title was compared by its letters a-z and digits
alone, so every Cyrillic, Greek or Japanese title had one empty key. Three
things came of it, and each has its part here, in the order they are undone:

  siblings  copies in sibling folders joined one album as if they were its
            discs: each goes to the album its own tag names;
  folders   the albums of one folder were one copy: its files part by the
            folder rule of today;
  names     an album MusicBrainz does not know took the release group, and with
            it the name, of another album of its artist (canon.content's
            attach): it drops the group and takes its own title back, unless
            another card has that title (leaving_in_turn).

The step reads the stored tags and no file, and moves rows through the one
mover (scanner.move_albums) and the one settle (canon.occurrence.
settle_copies): a file keeps its row and its track, so its listens, its
analysis, its places in playlists and history go with it. An album's rating
stays on the card that keeps the album; the others are new cards. It undoes
the key alone: what an older rule left otherwise (a copy credited to its first
file's artist) is each folder's next re-read's. Idempotent: what it moved the
key of today finds in place.

The key of before is frozen below; nothing else reads it.
"""

import logging
import os
import re
import unicodedata
from collections import defaultdict
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

from sqlalchemy import text

from album_identity import LOOSE, _album_key, assign_dir_albums, group_key
from canon.identity import AUTHORED_ELSEWHERE, ORPHAN_TRACK_SQL
from credits import lock_credits
from database import get_db_context
from db_pool import db_query, id_batches
from discography import release_match_key
from models import Album
from release_groups import names_edition
from scanner import (LOCAL_FILES, FileSink, _albums_of, _disc_names_due, _own_assignment, bound_files,
                     derive_filetag_genres, move_albums, name_by_discs, read_again)
from uuid_utils import album_uuid, normalize

logger = logging.getLogger(__name__)


# ── the key of before ────────────────────────────────────────────────────────

_WORDS = ("deluxe|remaster|remastered|anniversary|expanded|super deluxe|bonus|reissue|collector|collectors|"
          "edition|mono|stereo|redux")
_EDITION_BRACKET = re.compile(r"\s*[\(\[][^\)\]]*\b(?:" + _WORDS + r")\b[^\)\]]*[\)\]]", re.I)
_EDITION_SUFFIX = re.compile(r"\s*[-–—:]\s*[^-–—:]*\b(?:" + _WORDS + r")\b.*$", re.I)
_DISC = re.compile(r"\s*[\(\[]?\s*\b(?:disc|disk|cd|lp)\s*\.?\s*\d+\s*[\)\]]?", re.I)
_ARTICLE = re.compile(r"^(?:the|a|an)\s+")
_NOT_ASCII_WORD = re.compile(r"[^a-z0-9]+")
_DISC_TAIL = re.compile(r"[\s\-–—/.,:]*[\(\[]?\s*\b(?:cd|disc|disk|lp|pt|part)\s*\.?\s*"
                        r"(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b.*$", re.I)
_DVD_TAIL = re.compile(r"[\s\-–—/.,:]*[\(\[]\s*(?:dvd|blu-?ray|bonus\s+dvd)\s*[\)\]]\s*$", re.I)
_TRAIL_MARKERS = (re.compile(r"\s*[\(\[]([^\)\]]+)[\)\]]\s*$"), re.compile(r"\s*[-–—:]\s+(.+?)\s*$"))


def old_title_key(title: Optional[str]) -> str:
    s = unicodedata.normalize("NFC", (title or "").strip().lower())
    s = _DISC.sub(" ", _EDITION_SUFFIX.sub("", _EDITION_BRACKET.sub("", s)))
    return _NOT_ASCII_WORD.sub(" ", _ARTICLE.sub("", s.replace("&", " and "))).strip()


def old_album_key(title: Optional[str]) -> str:
    return old_title_key(_DISC_TAIL.sub("", _DVD_TAIL.sub("", (title or "").strip())))


def old_group_key(title: Optional[str], credit: Optional[str]) -> Tuple[str, str]:
    return LOOSE if title == LOOSE else old_album_key(title), normalize((credit or "").strip())


def _old_plain(title: Optional[str]) -> str:
    return _NOT_ASCII_WORD.sub(" ", unicodedata.normalize("NFC", (title or "").strip().lower())).strip()


def old_names_edition(title: str, group_name: str) -> bool:
    """The attach's gate as it stood: two empty keys were one name."""
    base, key = old_title_key(group_name), old_title_key(title)
    if key == base or key.startswith(base + " "):
        return True
    d, name = (title or "").strip(), _old_plain(group_name)
    return bool(d) and _old_plain(d) != name and any(
        rx.search(d) and _old_plain(rx.sub("", d)) == name for rx in _TRAIL_MARKERS)


# A title the two keys may read otherwise: one with a character outside ASCII,
# or with no letter and no digit of ASCII (tests/test_album_titles_db.py holds
# every other title's key to what it was)
_REREAD = """(coalesce({c}, '') COLLATE "C" ~ '[^\\x01-\\x7F]' OR coalesce({c}, '') COLLATE "C" !~ '[A-Za-z0-9]')"""


# ── the three parts ──────────────────────────────────────────────────────────

TITLE_MAX = Album.__table__.c.title.type.length
Moves = Dict[int, List[Tuple[int, str, str, Optional[int]]]]


def _sinks() -> List[FileSink]:
    return [LOCAL_FILES] + [FileSink("hqplayer", r["e"]) for r in db_query(
        "SELECT DISTINCT hqp_endpoint_id AS e FROM album_variants WHERE location = 'hqplayer' "
        "AND hqp_endpoint_id IS NOT NULL ORDER BY 1")]


def _minted(title: str, credit: str) -> str:
    return str(album_uuid(title, credit, loose=title == LOOSE))


def _on_group(sink: FileSink, variants: List[int]) -> Dict[int, bool]:
    """{file: whether it is a recording of its album's release group}, for the
    copies' files — nothing said of an album whose group, or its tracks, the
    node holds no MusicBrainz rows of."""
    return {r["id"]: r["on_group"] for r in db_query(f"""
        SELECT f.id, EXISTS (
                   SELECT 1 FROM mb_track mt JOIN mb_medium md ON md.id = mt.medium
                     JOIN mb_release rl ON rl.id = md.release
                    WHERE rl.release_group = rg.id AND mt.recording = coalesce(
                          (SELECT r.id FROM mb_recording r WHERE r.gid = f.recording_mbid),
                          (SELECT g.new_id FROM mb_recording_gid_redirect g WHERE g.gid = f.recording_mbid))
               ) AS on_group
          FROM album_variants av JOIN albums al ON al.id = av.album_id
          JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
          JOIN {sink.files_table} f ON f.album_variant_id = av.id
         WHERE av.id = ANY(%(v)s)
           AND EXISTS (SELECT 1 FROM mb_release rl JOIN mb_medium md ON md.release = rl.id
                         JOIN mb_track mt ON mt.medium = md.id WHERE rl.release_group = rg.id)""", {"v": variants})}


def _mostly(on: Dict[int, bool], files: List[int]) -> bool:
    return bool(files) and sum(on.get(f, False) for f in files) * 2 >= len(files)


def _copy_files(sink: FileSink, variants: List[int]) -> Dict[int, List[Tuple[int, Optional[int]]]]:
    out: Dict[int, list] = defaultdict(list)
    for r in db_query(f"SELECT id, album_variant_id AS v, disc_number AS d FROM {sink.files_table} "
                      "WHERE album_variant_id = ANY(%(v)s) ORDER BY id", {"v": variants}):
        out[r["v"]].append((r["id"], r["d"]))
    return out


def _part_siblings(sink: FileSink, st: dict) -> None:
    """Copies of one album that only the key of before joined: the album stays
    with the group it is named by — else the one its release group's
    recordings are in, else the largest — and every other group's copies
    leave, but for those that are the album by their content: one edition with
    it (canon.content's rule of two rows of one edition), or on its group."""
    from canon.content import _row_fingerprint, _rows_one_edition, _variant_fingerprints
    copies = db_query(f"""
        SELECT av.id, av.album_id::text AS album, av.raw_title AS title, av.raw_artist AS credit
          FROM album_variants av
         WHERE av.album_id IN (SELECT album_id FROM album_variants WHERE {_REREAD.format(c='raw_title')})
           AND av.hqp_endpoint_id IS NOT DISTINCT FROM %(e)s
           AND av.raw_title IS NOT NULL AND av.raw_artist IS NOT NULL
         ORDER BY av.album_id, av.id""", {"e": sink.hqp_endpoint_id})
    albums: Dict[str, Dict[tuple, list]] = defaultdict(lambda: defaultdict(list))
    for c in copies:
        albums[c["album"]][group_key(c["title"], c["credit"])].append(c)
    leaving = []
    for album, parts in albums.items():
        if len(parts) < 2 or len({old_group_key(c["title"], c["credit"])
                                  for cs in parts.values() for c in cs}) == len(parts):
            continue
        files = _copy_files(sink, [c["id"] for cs in parts.values() for c in cs])
        on = _on_group(sink, list(files))
        grouped = {c: _mostly(on, [f for f, _d in fs]) for c, fs in files.items()}
        size = {k: sum(len(files[c["id"]]) for c in cs) for k, cs in parts.items()}
        own = max(parts, key=lambda k: (any(_minted(c["title"], c["credit"]) == album for c in parts[k]),
                                        any(grouped.get(c["id"]) for c in parts[k]), size[k]))
        joined = {old_group_key(c["title"], c["credit"]) for c in parts[own]}
        prints = {v["vid"]: v for v in _variant_fingerprints(album)}

        def content(k):
            return _row_fingerprint([prints[c["id"]] for c in parts[k] if c["id"] in prints])
        for k, cs in parts.items():
            if (k == own or not joined & {old_group_key(c["title"], c["credit"]) for c in cs}
                    or any(grouped.get(c["id"]) for c in cs)
                    or any(c["id"] in prints for c in cs) and any(c["id"] in prints for c in parts[own])
                    and _rows_one_edition(content(own), content(k))):
                continue
            leaving += cs
    if leaving:
        files = _copy_files(sink, [c["id"] for c in leaving])
        _move(sink, {c["id"]: [(f, c["title"], c["credit"], d) for f, d in files[c["id"]]]
                     for c in leaving if files[c["id"]]}, st, apart=[c["id"] for c in leaving])
        st["copies_parted"] += len(leaving)


def _part_folders(sink: FileSink, st: dict) -> None:
    """Files the key of before kept in a copy whose group the folder rule of
    today does not give them: they part by it, and the card stays with the
    files of its release group where the copy's own are not. Where the rule
    would now only fold the leaving files (into an album named by the folder,
    or the artist's loose tracks), a card that two of its files name stays as
    it is: the step takes albums apart, and one mistyped tag or one lost song
    is no reason to take a card away. A card one song named is a pile's, and
    goes where a first scan would put it."""
    local = sink.location == "local"
    path_col, cue = ("file_path", "f.cue_start_seconds") if local else ("hqp_path", "NULL")
    dirs = [r["d"] for r in db_query(f"""
        SELECT DISTINCT av.directory_path AS d
          FROM album_variants av JOIN {sink.files_table} f ON f.album_variant_id = av.id
         WHERE av.hqp_endpoint_id IS NOT DISTINCT FROM %(e)s
           AND ({_REREAD.format(c='f.raw_album')} OR {_REREAD.format(c='av.raw_title')})
         ORDER BY 1""", {"e": sink.hqp_endpoint_id})]
    for part in id_batches(dirs):
        by_dir: Dict[str, list] = defaultdict(list)
        for r in db_query(f"""
            SELECT f.id, av.id AS v, av.album_id::text AS album, av.directory_path AS d, av.raw_title AS title,
                   av.raw_artist AS credit, f.raw_album, f.raw_track_name, f.raw_album_artist, f.raw_artist,
                   f.disc_number AS disc, f.track_number AS track, f.{path_col} AS path, {cue} AS cue
              FROM album_variants av JOIN {sink.files_table} f ON f.album_variant_id = av.id
             WHERE av.directory_path = ANY(%(d)s) AND av.hqp_endpoint_id IS NOT DISTINCT FROM %(e)s
               AND av.raw_title IS NOT NULL AND av.raw_artist IS NOT NULL
             ORDER BY av.id, f.id""", {"d": part, "e": sink.hqp_endpoint_id}):
            by_dir[r["d"]].append(r)
        bound = bound_files(list(by_dir), sink)
        moves: Moves = {}
        numbers: List[Tuple[int, Optional[int], Optional[int]]] = []   # (file, track, disc) the rule gives
        retitled: Dict[int, Tuple[str, str]] = {}
        for d, rows in by_dir.items():
            files = [{"album": r["raw_album"], "disc": r["disc"], "track": r["track"],
                      "artist_key": r["raw_album_artist"] or r["raw_artist"], "artist": r["raw_artist"],
                      "path": r["path"]} for r in rows if r["cue"] is None]
            was = assign_dir_albums(d, files, bound.get(d), key=old_album_key) if files else None
            now = assign_dir_albums(d, files, bound.get(d)) if files else None

            def placed(r, by):
                if r["cue"] is not None or by is None:
                    return _own_assignment(r["raw_album"], r["raw_track_name"],
                                           r["raw_album_artist"], r["raw_artist"]) + (None, None)
                return by[r["path"]]
            folder = os.path.basename(d.rstrip("/"))

            def by_folder(r):
                title = placed(r, now)[0]
                return title == LOOSE or title == folder and _album_key(title) != _album_key(r["raw_album"])
            held: Dict[int, list] = defaultdict(list)
            for r in rows:
                held[r["v"]].append(r)
            for v, rs in held.items():
                raw = (rs[0]["title"], rs[0]["credit"])
                gone = [r for r in rs if group_key(*placed(r, now)[:2]) != group_key(*raw)
                        and old_group_key(*placed(r, was)[:2]) == old_group_key(*raw)]
                if not gone:
                    _reread_if_renumbered(sink, folder, raw, rs, st)
                    continue
                if all(map(by_folder, gone)) and sum(
                        _album_key(r["raw_album"]) == _album_key(raw[0]) for r in rs) > 1:
                    st["cards_kept"] += 1
                    continue
                going = {r["id"]: placed(r, now) for r in gone}
                groups = {(t, c) for t, c, *_ in going.values()}
                if any(_minted(t, c) == rs[0]["album"] for t, c in groups):
                    # the album is another group's by its id: that group keeps
                    # it, and the copy's own files leave as well
                    going.update({r["id"]: (*raw, None, None) for r in rs if r["id"] not in going})
                elif (kept := _the_groups_part(sink, v, rs, going)) is not None:
                    retitled[v] = kept
                    going = {**{r["id"]: (*raw, None, None) for r in rs if r["id"] not in going},
                             **{f: g for f, g in going.items() if g[:2] != kept}}
                moves[v] = [(r["id"], *going[r["id"]][:2], placed(r, now)[3] or r["disc"])
                            for r in rs if r["id"] in going]
                numbers += [(r["id"], *placed(r, now)[2:]) for r in rs if any(placed(r, now)[2:])]
        if moves:
            _move(sink, moves, st, numbers=numbers, retitled=retitled)
            st["folders_parted"] += len(moves)


def _the_groups_part(sink: FileSink, v: int, rs: list, going: dict) -> Optional[Tuple[str, str]]:
    """The leaving group (title, credit) the copy's album is by its release
    group: most of its files are the group's recordings, of the copy's own
    fewer than half. It keeps the album, its rating and its name; the copy's
    own files leave."""
    on = _on_group(sink, [v])
    if not on or _mostly(on, [r["id"] for r in rs if r["id"] not in going]):
        return None
    parts: Dict[Tuple[str, str], List[int]] = defaultdict(list)
    for f, (t, c, *_n) in going.items():
        if t != LOOSE:
            parts[(t, c)].append(f)
    best = max(parts, key=lambda k: sum(on.get(f, False) for f in parts[k]), default=None)
    return best if best is not None and _mostly(on, parts[best]) else None


def _reread_if_renumbered(sink: FileSink, folder: str, raw: tuple, rs: list, st: dict) -> None:
    """A folder the key of before made one album named after the folder, its
    files numbered anew by their names, holds no number of its albums' own any
    more: its files are read again by the next walk, which finds the folder's
    albums as a first scan would. A file at an HQPlayer keeps its number."""
    if sink.location != "local" or normalize(raw[0] or "") != normalize(folder):
        return
    tags = {r["raw_album"] for r in rs if r["cue"] is None}
    if len({_album_key(t) for t in tags}) > max(1, len({old_album_key(t) for t in tags})):
        st["reread"] += [r["id"] for r in rs]


# The group an album holds by the attach alone is none of its own: what came
# with it — the group's genres and tracklist, its cover's address, the
# release its copies were matched to — goes with it. The slots' tracks go
# where nothing else refers to them.
_UNGROUP_SQL = (
    """DELETE FROM album_tracks WHERE album_id = :a RETURNING track_id::text""",
    "DELETE FROM album_genres WHERE album_id = :a AND source <> 'filetag'",
    """UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL, release_year = NULL,
              cover_url = CASE WHEN cover_url LIKE '%' || musicbrainz_id::text || '%' THEN NULL ELSE cover_url END
        WHERE id = :a""",
    "UPDATE album_variants SET release_mbid = NULL, edition = NULL WHERE album_id = :a",
)


def _give_names_back(st: dict) -> None:
    """The albums that took a release group through the key of before: every
    copy's title names an edition of the group by that key and by today's none
    does, and fewer than half the files are the group's. The cards of one
    title are asked together (an album whose discs each took the group). Never
    a group a copy's own positions, a person or another author gave (a copy
    the editions step parted from such a one shows its confidence and is not
    bound by it), nor a pick of the seed's."""
    rows = db_query(f"""
        SELECT al.id::text AS album, rg.gid::text AS rg, rg.name, array_agg(av.id ORDER BY av.id) AS copies,
               array_agg(av.raw_title ORDER BY av.id) AS titles, array_agg(av.raw_artist ORDER BY av.id) AS credits
          FROM albums al JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
          JOIN album_variants av ON av.album_id = al.id
         WHERE al.mb_match_confidence IN ('overlap_verified', 'positional')
           AND NOT {AUTHORED_ELSEWHERE.format(a='al')}
           AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id)
         GROUP BY al.id, rg.id
        HAVING bool_or({_REREAD.format(c='av.raw_title')}) AND NOT bool_or(av.positional_bound)
           AND bool_and(av.raw_title IS NOT NULL AND av.raw_artist IS NOT NULL)
         ORDER BY al.id""")
    together: Dict[tuple, List[dict]] = defaultdict(list)
    for r in rows:
        if all(old_names_edition(t, r["name"]) and not names_edition(t, r["name"]) for t in r["titles"]):
            together[(r["rg"], group_key(r["titles"][0], r["credits"][0]))].append(r)
    given = []
    for albums in together.values():
        said = [s for r in albums for sink, mine, _files in _copies_of(r["album"])
                for s in _on_group(sink, [c["id"] for c in mine]).values()]
        if sum(said) * 2 >= len(said):
            st["groups_kept"] += len(albums)
            continue
        given += [{"album": r["album"], "rg": r["rg"], "v": v, "title": t, "credit": c}
                  for r in albums for v, t, c in zip(r["copies"], r["titles"], r["credits"])]
    for leaving in leaving_in_turn(given):
        leave(leaving, st)
        st["names_given_back"] += len(leaving)


def _copies_of(album: str) -> list:
    """The album's copies by who holds their files: (sink, copies, files)."""
    copies: Dict[Optional[int], list] = defaultdict(list)
    for c in db_query("""SELECT id, raw_title AS title, raw_artist AS credit, directory_path AS dir, hqp_endpoint_id AS e
                           FROM album_variants WHERE album_id = CAST(%(a)s AS uuid)
                          ORDER BY directory_path, id""", {"a": album}):
        copies[c["e"]].append(c)
    held = []
    for e in sorted(copies, key=lambda e: (e is not None, e or 0)):
        sink = LOCAL_FILES if e is None else FileSink("hqplayer", e)
        files = _copy_files(sink, [c["id"] for c in copies[e]])
        held.append((sink, [c for c in copies[e] if files[c["id"]]], files))
    return held


# An album some of whose copies go to the album their own tags name: its id,
# its copies (_copies_of), whether it goes whole, and those that are to go. It
# goes whole where none of its copies is the group's, or the row is by its id
# the one of a copy that goes: one of the group's own finds its group again.
Leaving = Tuple[str, list, bool, List[dict]]


def _standing(db, albums: Set[str]) -> Set[str]:
    """Those of the ids a card has: an album he owns, one the discography
    lists, one another node sent."""
    return set(db.execute(text("SELECT id::text FROM albums WHERE id = ANY(CAST(:a AS uuid[]))"),
                          {"a": sorted(albums)}).scalars())


def _movers(leaving: List[Leaving]) -> Dict[str, Set[int]]:
    """{album: its copies that move}"""
    return {album: {c["id"] for _sink, mine, _files in held for c in mine} if whole else {r["v"] for r in going}
            for album, held, whole, going in leaving}


def _set_free(db, leaving: List[Leaving]) -> Dict[FileSink, Moves]:
    """The albums that go whole without their group, and the copies that leave
    another without its release; what is to move of each library."""
    moves: Dict[FileSink, Moves] = defaultdict(dict)
    movers = _movers(leaving)
    for album, held, whole, _going in leaving:
        if whole:
            _ungroup(db, album)
        else:
            db.execute(text("UPDATE album_variants SET release_mbid = NULL, edition = NULL WHERE id = ANY(:v)"),
                       {"v": sorted(movers[album])})
        for sink, mine, files in held:
            going = {c["id"]: [(f, c["title"], c["credit"], d) for f, d in files[c["id"]]]
                     for c in mine if c["id"] in movers[album]}
            if going:
                moves[sink].update(going)
    return moves


def _unnameable(moves: Moves) -> Set[int]:
    """Those no album can be made of: they could only join one another title named."""
    return {v for v, files in moves.items() if any(len(t) > TITLE_MAX for _f, t, *_r in files)}


def _with_no_card_to_go_to(db, leaving: List[Leaving]) -> Dict[int, Set[str]]:
    """Those of the copies that go at once whom the move would put on a card
    that stands, and the card: another record's of the same name, or by the
    folder rule one that holds a disc of theirs. Nothing says the two are one,
    and the card has its own group, cover and tracks. A card that is itself
    given up whole stands no more.

    Where a copy comes to is the move's to say, so the move is made and taken
    back: by the title of the copy, then by the one the discs it is with there
    share (scanner.name_by_discs)."""
    of = {v: album for album, copies in _movers(leaving).items() for v in copies}
    untitled = {c["id"] for _album, held, _whole, _going in leaving for _sink, mine, _files in held for c in mine
                if c["id"] in of and not (c["title"] and c["credit"])}
    comes_to: Dict[int, Set[str]] = {}
    with db.begin_nested() as trial:
        for sink, going in _set_free(db, leaving).items():
            going = {v: files for v, files in going.items() if v not in untitled}
            for v in _unnameable(going):
                del going[v]
            _moved, _copies, touched = _to_their_albums(db, sink, going, sorted(going))
            # by a file: the copy itself may be one with another of its folder now
            now = {r.id: r for r in db.execute(text(f"""
                SELECT f.id, av.id AS copy, av.album_id::text AS album FROM {sink.files_table} f
                  JOIN album_variants av ON av.id = f.album_variant_id WHERE f.id = ANY(:f)"""),
                {"f": [files[0][0] for files in going.values()]})}
            called = {copy: album for renaming in _disc_names_due(db, touched).values()
                      for album, _title, copies in renaming.to for copy in copies}
            for v, files in going.items():
                at = now[files[0][0]]
                comes_to[v] = {at.album, called.get(at.copy, at.album)}
        trial.rollback()
    given_up = {album for album, _held, whole, _going in leaving if whole}
    stand = _standing(db, set().union(*comes_to.values()) - given_up)
    met = {v: cards & stand - {of[v]} for v, cards in comes_to.items()}
    return {**dict.fromkeys(untitled, set()), **{v: cards for v, cards in met.items() if cards}}


def _who_leaves(albums: Dict[str, List[dict]]) -> Tuple[List[Leaving], List[dict], Set[str]]:
    """Of the copies ({album: copies}) that are not of their albums' one
    group, those that leave, at once, those a card of their title keeps, and
    the cards that do. A disc of bonus tracks, or another copy, is of the
    album its tag names, whichever of that album's copies the songs are on."""
    held = {album: _copies_of(album) for album in albums}
    mine = {album: {c["id"]: c for _sink, cs, _files in parts for c in cs} for album, parts in held.items()}
    kept: Set[int] = set()
    cards: Set[str] = set()
    with get_db_context() as db:
        lock_credits(db)                    # the move is tried here
        while True:
            leaving: List[Leaving] = []
            for album, copies in albums.items():
                going = {r["v"]: r for r in copies if r["v"] in mine[album] and r["v"] not in kept}
                theirs = {group_key(c["title"], c["credit"]) for v, c in mine[album].items()
                          if v not in going and c["title"] and c["credit"]}
                going = {v: r for v, r in going.items() if group_key(r["title"], r["credit"]) not in theirs}
                if not going:
                    continue
                whole = len(going) == len(mine[album]) or any(
                    _minted(r["title"], r["credit"]) == album for r in going.values())
                leaving.append((album, held[album], whole, list(going.values())))
            lost = _with_no_card_to_go_to(db, leaving)
            if not lost:
                return leaving, [r for copies in albums.values() for r in copies if r["v"] in kept], cards
            cards.update(*lost.values())
            movers = _movers(leaving)
            for album, _held, _whole, going in leaving:
                own = {r["v"] for r in going}
                # where one of the group's own would have none, all of the album stays
                kept |= own if lost.keys() & movers[album] - own else lost.keys() & own


def leaving_in_turn(copies: List[dict]) -> Iterator[List[Leaving]]:
    """The copies (`album`, its group `rg`, `v`, `title`, `credit`) that leave
    their albums for those their own tags name, for the caller to move (leave)
    before the next are asked for. The albums of one group go at once: two
    cards of one record, by two spellings of its artist, may each be the other
    copy's by its id. The groups go in turn, always the first that can: a card
    a move made or took away decides the rest anew, so of two records that
    would have one title the first has it, and a run cut short ends as a whole
    one. What stays because a card stands is asked again when that card has
    gone, and said once, at the end."""
    waiting: Dict[str, Dict[str, List[dict]]] = defaultdict(lambda: defaultdict(list))
    for r in copies:
        waiting[r["rg"]][r["album"]].append(r)
    stay: Dict[str, Tuple[List[dict], Set[str]]] = {}       # {group: its copies a card keeps, the cards}
    while True:
        with get_db_context() as db:
            standing = _standing(db, set().union(*(cards for _kept, cards in stay.values())))
        for group in sorted(waiting):
            if group in stay and stay[group][1] <= standing:
                continue
            leaving, kept, cards = _who_leaves(waiting[group])
            if leaving:
                stay.pop(group, None)
                break
            stay[group] = kept, cards
        else:
            for group in sorted(stay):
                for r in stay[group][0]:
                    logger.info("%s: %r stays in the album %s, not of its title: a card of that title, or of one that "
                                "would go with it, stands already", r["credit"], r["title"], r["album"])
            return
        gone = {r["v"] for _album, _held, _whole, going in leaving for r in going}
        waiting[group] = {album: left for album, rs in waiting[group].items()
                          if (left := [r for r in rs if r["v"] not in gone])}
        if not waiting[group]:
            del waiting[group]
        yield leaving


# An album's credit to an artist none of whose files, and no copy of whose
# credit, it holds
_STRAY_CREDITS = """
    DELETE FROM album_artists aa USING artists ar
     WHERE ar.id = aa.artist_id AND aa.album_id = CAST(:a AS uuid) AND aa.role = 'primary'
       AND ar.id = ANY(CAST(:artists AS uuid[]))
       AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = aa.album_id)
       AND NOT EXISTS (SELECT 1 FROM album_variants av
                        WHERE av.album_id = aa.album_id AND lower(av.raw_artist) = lower(ar.name))
       AND NOT EXISTS (SELECT 1 FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
                         JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                        WHERE av.album_id = aa.album_id AND ta.artist_id = ar.id)"""


def leave(leaving: List[Leaving], st: dict) -> None:
    """The copies leaving_in_turn named go to the albums their files' tags
    name, in one transaction: an album that goes whole drops its release group
    first, and what came with it."""
    movers = _movers(leaving)
    with get_db_context() as db:
        lock_credits(db)
        artists = {album: list(db.execute(text("""
            SELECT DISTINCT ta.artist_id::text FROM owned_files f
              JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
             WHERE f.album_variant_id = ANY(:v)"""), {"v": sorted(movers[album])}).scalars())
            for album, _held, whole, _going in leaving if not whole}
        for sink, going in _set_free(db, leaving).items():
            _move(sink, going, st, apart=sorted(going), db=db)
        for album, theirs in artists.items():
            db.execute(text(_STRAY_CREDITS), {"a": album, "artists": theirs})
        db.commit()


def _ungroup(db, album: str) -> None:
    slots, *rest = _UNGROUP_SQL
    tracks = list(db.execute(text(slots), {"a": album}).scalars())
    for sql in rest:
        db.execute(text(sql), {"a": album})
    db.execute(text("DELETE FROM tracks t WHERE t.id = ANY(CAST(:t AS uuid[])) "
                    f"AND {ORPHAN_TRACK_SQL.format(t='t')}"), {"t": tracks})


# ── moving ───────────────────────────────────────────────────────────────────

# A slot of a listening session names the album it was queued from, and a
# session begun at a track the album it was clicked on: they follow the file
# they were played from, or, with none named, the track where that album holds
# it no longer.
_BY_FILE = ("m.id = s.{file}", "TRUE")
_BY_TRACK = ("s.{file} IS NULL AND m.track_id = s.{track}", """NOT EXISTS (
        SELECT 1 FROM owned_files o JOIN album_variants x ON x.id = o.album_variant_id
         WHERE o.track_id = s.{track} AND x.album_id = s.{album})""")
_SESSIONS_SQL = """
    UPDATE {t} s SET {album} = m.album_id
      FROM (SELECT DISTINCT ON ({one}) f.id, f.track_id, av.album_id
              FROM {files} f JOIN album_variants av ON av.id = f.album_variant_id
             WHERE f.id = ANY(:f) ORDER BY {one}, av.album_id) m
     WHERE {of} AND s.{album} = ANY(CAST(:a AS uuid[])) AND s.{album} <> m.album_id AND {left}"""


def _sessions_follow(db, sink: FileSink, files: List[int], albums: List[str]) -> None:
    for t, cols, only in (
            ("session_tracks", {"album": "album_id", "track": "track_id", "file": "media_file_id"}, ""),
            ("listening_sessions", {"album": "origin_album_id", "track": "seed_track_id",
                                    "file": "seed_media_file_id"}, " AND s.origin = 'track'")):
        for one, (of, left) in (("f.id", _BY_FILE), ("f.track_id", _BY_TRACK)):
            if one == "f.id" and sink.location != "local":
                continue
            db.execute(text(_SESSIONS_SQL.format(t=t, one=one, files=sink.files_table, of=of.format(**cols),
                                                 left=left.format(**cols), album=cols["album"]) + only),
                       {"f": files, "a": albums})


# An album's year is its first files' (scanner.import_metadata): an album made
# here has none yet, and one that stood for two may have the other's.
_YEARS_SQL = """
    WITH y AS (SELECT av.album_id, CAST(substring(f.raw_year FROM '[0-9]{{4}}') AS int) AS year
                 FROM album_variants av JOIN {files} f ON f.album_variant_id = av.id
                WHERE av.album_id = ANY(CAST(:a AS uuid[])))
    UPDATE albums al SET release_year = (SELECT min(year) FROM y WHERE y.album_id = al.id)
     WHERE al.id = ANY(CAST(:a AS uuid[])) AND NOT al.loose
       AND EXISTS (SELECT 1 FROM y WHERE y.album_id = al.id AND y.year IS NOT NULL)
       AND (al.release_year IS NULL
            OR al.release_year NOT IN (SELECT year FROM y WHERE y.album_id = al.id AND y.year IS NOT NULL)
               AND al.release_year IN (SELECT year FROM y WHERE y.album_id <> al.id AND y.year IS NOT NULL))"""


def _to_their_albums(db, sink: FileSink, moves: Moves, apart: Iterable[int]) -> Tuple[int, Set[int], Set[str]]:
    """The copies to the albums of their titles (scanner.move_albums), for the
    move and for its trial (_with_no_card_to_go_to): how many files moved, the
    copies they are in now, and the albums whose names scanner.name_by_discs is
    to be asked. One that had its copy's title already is of them: nothing
    moves there, and its discs may share another name."""
    touched = _albums_of(db, moves)
    moved = move_albums(moves, sink, touched, db, apart)
    copies = set(db.execute(text(f"SELECT DISTINCT album_variant_id FROM {sink.files_table} WHERE id = ANY(:f)"),
                            {"f": [f for files in moves.values() for f, *_ in files]}).scalars()) | set(moves)
    return moved, copies, touched | _albums_of(db, copies)


def _move(sink: FileSink, moves: Moves, st: dict, apart=(), numbers=(), retitled=None, db=None) -> None:
    """The moves and what follows them, in one transaction: the name of a copy
    another group's files keep (`retitled`), the numbers the
    folder rule gives the files (a disc that stands alone now is disc 1), the
    sessions, the years of the albums made, the genres their files make (an
    HQPlayer's rows keep no genre tag, so an album of its files alone has
    MusicBrainz's or none), and each copy's files at their own places."""
    if db is None:
        with get_db_context() as db:
            lock_credits(db)
            _move(sink, moves, st, apart, numbers, retitled, db)
            db.commit()
        return
    from canon.occurrence import settle_copies
    for v in sorted(_unnameable(moves)):
        logger.warning("copy %s keeps its album: its own title is over %d characters", v, TITLE_MAX)
        numbers = [n for n in numbers if n[0] not in {f for f, *_r in moves[v]}]
        moves = {k: files for k, files in moves.items() if k != v}
    retitled = {v: name for v, name in (retitled or {}).items() if v in moves}
    if numbers:
        db.execute(text(f"""UPDATE {sink.files_table} SET track_number = coalesce(CAST(:n AS int), track_number),
                                   disc_number = coalesce(CAST(:d AS int), disc_number) WHERE id = :id"""),
                   [{"id": i, "n": n, "d": d} for i, n, d in numbers])
    if retitled:
        db.execute(text("UPDATE album_variants SET raw_title = :t, raw_artist = :c WHERE id = :v"),
                   [{"v": v, "t": t, "c": c} for v, (t, c) in retitled.items()])
    moved, variants, touched = _to_their_albums(db, sink, moves, apart)
    st["files"] += moved
    _sessions_follow(db, sink, [f for files in moves.values() for f, *_ in files], sorted(touched))
    db.execute(text(_YEARS_SQL.format(files=sink.files_table)), {"a": sorted(touched)})
    derive_filetag_genres(db, touched)
    name_by_discs(db, touched, touched)
    settled = settle_copies(db, sorted(variants), complete=True, parted=frozenset(variants))
    st["tracks_settled"] += settled["moved"]
    st["albums"] |= touched


def _read_otherwise(title: Optional[str]) -> bool:
    return old_title_key(title) != release_match_key(title) or old_album_key(title) != _album_key(title)


def _wake(db, st: dict) -> None:
    """The artists who own an album whose title, the tag's or the card's, has
    another key now: their canon, whose album evidence was empty, and their
    missing albums, which counted as owned."""
    albums = sorted({r["album"] for r in db.execute(text(f"""
        SELECT al.id::text AS album, al.title, av.raw_title
          FROM albums al JOIN album_variants av ON av.album_id = al.id
         WHERE ({_REREAD.format(c='av.raw_title')} OR {_REREAD.format(c='al.title')})
           AND EXISTS (SELECT 1 FROM owned_files f WHERE f.album_variant_id = av.id)""")).mappings()
        if _read_otherwise(r["title"]) or _read_otherwise(r["raw_title"])})
    owners = """SELECT ta.artist_id FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
                  JOIN track_artists ta ON ta.track_id = f.track_id
                 WHERE av.album_id = ANY(CAST(:a AS uuid[]))"""
    st["canon_woken"] = db.execute(text(f"""UPDATE artists SET last_mb_sync = NULL
        WHERE last_mb_sync IS NOT NULL AND id IN ({owners} AND ta.role = 'primary')"""), {"a": albums}).rowcount
    st["shelves_due"] = db.execute(text(f"""UPDATE artists SET last_album_sync = NULL
        WHERE last_album_sync IS NOT NULL AND id IN ({owners})"""), {"a": albums}).rowcount
    # what the residue abstained on under the base title of before
    db.execute(text("DELETE FROM album_residue_asked WHERE album_id = ANY(CAST(:a AS uuid[]))"), {"a": albums})
    if st["reread"]:
        db.execute(text("UPDATE media_files SET tags_read_rev = 0 WHERE id = ANY(:f)"), {"f": st["reread"]})
        read_again(db)


def run() -> dict:
    """The step, once per node (db_migrate). Each part's transactions stand
    alone, so a run cut short goes on at the next start from what it left;
    the wakes are last, for every owner whatever this run moved."""
    st = {"copies_parted": 0, "folders_parted": 0, "names_given_back": 0, "groups_kept": 0, "cards_kept": 0,
          "files": 0, "tracks_settled": 0, "albums": set(), "reread": []}
    for sink in _sinks():
        _part_siblings(sink, st)
        _part_folders(sink, st)
    _give_names_back(st)
    with get_db_context() as db:
        _wake(db, st)
        db.commit()
    return {**st, "albums": len(st["albums"]), "reread": len(st["reread"])}
