"""The pictures in the library's folders: an artist's photos among the owner's
own (PHOTO-FREE-2, B-560), and the sleeves beside his albums, whose covers
follow them (`saw`, DOORS-1).

THE RULE. A picture is an artist's photo by its FILE'S NAME and by where the
artist's own files lie; the folder's name, its depth and how the library is
laid out decide nothing, so it holds for any structure:

- a file named as an artist — by his name, or by an alias of his
  (MusicBrainz's, our Latin spelling) — is his photo where files of his that
  the owner has lie in that folder or below it. A composer's too, by the
  credits of what he wrote.
- `artist.*` (the name other players use) is the photo of the one primary
  artist of every file in and below its folder; where there are two, nobody's.
- `cover.*`, `folder.*`, `front.*` are an album's sleeve and never a photo
  (covers.SLEEVE_NAMES).

THE SLEEVE NAMED AS THE ARTIST. "Yello.jpg" may be the sleeve of the album
"Yello". Beside the tracks of ONE real album, with no folder of music below, a
picture named as an artist is that album's (an album's editions and discs are
one: release_groups). Beside the tracks of two it can be neither's sleeve, and
beside an artist's loose tracks the folder is his: it counts, as it does in a
folder with music below. And wherever it lies the picture itself is asked: one
that is the same image as a cover of his is a sleeve (artist_photo_choices).

THE SLEEVES (since 2026-12-23, DOORS-1). A look for an album's cover reads the
best sleeve of the files' folder (covers.look_on_disk) and never looks again;
so where a walk meets a sleeve that is new, changed or gone, the files of its
folder are to be looked for again, at their next showing.

HOW IT IS KEPT. The scan's walk hands in the pictures it met (`saw`): their
paths, sizes and times, never a byte. Whose they are is derived from that
list and the library as it is now (`settle`) at every word that the library
changed — a scan's end, files removed, the canon's end, a MusicBrainz load,
the start — so a picture that came before its artist's files, or an alias
that came after both, needs no walk. A picture is read when a page first
shows its artist (artist_photo.read), as an album's sleeve is.

Local only: whose these pictures are is the owner's to know, not ours.
"""

import logging
import os
import threading
from collections import defaultdict
from typing import Dict, List, NamedTuple, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

from covers import SLEEVE_NAMES, let_go, sleeve_order, sleeve_rank
from name_key import name_key
from release_groups import collapse_to_groups

logger = logging.getLogger(__name__)

SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
ARTIST_NAME = "artist"          # `artist.*`, in every player's spelling

# The walk every library owes once (library_watch.start): none has handed in
# its pictures under this rule yet. 2: the sleeves too.
SEEN_KEY = "library.pictures_seen_rev"
SEEN_REV = 2


# The artists whose picture went or changed at a walk since the last settle:
# their rows went with the file, so the settle finds nothing moved. In memory
# alone — it is only which open pages are told.
_stirred: set = set()
_stirred_lock = threading.Lock()


def candidate(name: str) -> bool:
    """A file name the walk hands in: a picture that may be an artist's photo,
    or an album's sleeve."""
    return _may_name(name) or sleeve_rank(name) > 0


def _may_name(name: str) -> bool:
    """A file name an artist's photo may have: a picture's, and no sleeve's."""
    stem, suffix = os.path.splitext(name)
    return suffix.lower() in SUFFIXES and stem.casefold() not in SLEEVE_NAMES


def _storable(path: str) -> bool:
    """A name that is no Unicode (a disk written under another encoding)
    names nobody, and no text column holds it."""
    try:
        path.encode()
    except UnicodeEncodeError:
        return False
    return True


class Seen(NamedTuple):
    bytes: int
    mtime_ns: int


# One hand at the list and what is derived from it: a scan's end, the canon's
# and a MusicBrainz load's each derive on a thread of their own, and a walk may
# hand in pictures meanwhile. Whoever comes second waits and reads what the
# first wrote; held to its transaction's end. A look for a cover does not wait:
# it keeps what it found only while nobody holds this (covers._keep).
_ONE_HAND = text("SELECT pg_advisory_xact_lock(hashtext('sautium.library_pictures'))")


def _under(folders: str, path: str = "path") -> str:
    return f"EXISTS (SELECT 1 FROM unnest(CAST(:{folders} AS text[])) f WHERE starts_with({path}, f))"


# The files beside a sleeve that changed or went are to be looked for again,
# whatever they wear: theirs may be a picture another folder gave first
_LOOK_AGAIN = text("""
    WITH held AS MATERIALIZED (
        SELECT id FROM media_files mf
         WHERE cover_id IS NOT NULL AND regexp_replace(file_path, '[^/]+$', '') = ANY(CAST(:folders AS text[]))
         ORDER BY id FOR NO KEY UPDATE)
    UPDATE media_files mf SET cover_id = NULL FROM held WHERE held.id = mf.id
    RETURNING old.cover_id""")

# Beside one the list did not hold (:folders, with the best sleeve of each) what
# they wear is asked: they keep a picture embedded in a file of that folder, and
# the best sleeve as it stands. The first walk to hand in sleeves finds every
# one of them new, and a library of 40 000 files is not read again for it. That
# walk (:first) meets sleeves gone before it too: a file that wears one of a
# folder that has none.
_LOOK_AGAIN_BESIDE_NEW = text(f"""
    WITH best AS (
        SELECT * FROM unnest(CAST(:folders AS text[]), CAST(:paths AS text[]), CAST(:mtimes AS bigint[]))
                      AS b(dir, path, mtime_ns)
    ), held AS MATERIALIZED (
        SELECT mf.id FROM media_files mf JOIN covers c ON c.id = mf.cover_id
          LEFT JOIN best b ON b.dir = regexp_replace(mf.file_path, '[^/]+$', '')
         WHERE CASE WHEN b.path IS NULL
                    THEN :first AND c.source_type = 'external' AND NOT starts_with(c.source_path, 'caa:')
                         AND {_under("deep", "mf.file_path")} AND NOT {_under("unread", "mf.file_path")}
                    WHEN c.source_type = 'embedded'
                    THEN NOT starts_with(substr(c.source_path, strpos(c.source_path, ':') + 1), b.dir)
                    ELSE c.source_path <> b.path OR c.source_mtime IS NULL
                         OR abs(extract(epoch FROM c.source_mtime) - b.mtime_ns / 1e9) > 0.001 END
         ORDER BY mf.id FOR NO KEY UPDATE OF mf)
    UPDATE media_files mf SET cover_id = NULL FROM held WHERE held.id = mf.id
    RETURNING old.cover_id""")


def _folder(path: str) -> str:
    return path.rpartition("/")[0] + "/"


def _name(path: str) -> str:
    return path.rpartition("/")[2]


def saw(db: Session, pictures: Dict[str, Seen], scopes: Sequence[Tuple[str, bool]],
        unread: Sequence[str], whole: bool) -> Dict[str, int]:
    """What a walk of `scopes` met, by stored path: a picture new or changed
    is kept to be read again, one that is gone goes — but under a folder the
    walk could not read (`unread`, stored paths), where it says nothing — and
    the files beside a sleeve among them are looked for again.
    `whole`: every folder of the library was walked. The caller commits."""
    db.execute(_ONE_HAND)
    seen = {path: s for path, s in pictures.items() if _storable(path)}
    params = {"paths": list(seen), "bytes": [s.bytes for s in seen.values()],
              "mtimes": [s.mtime_ns for s in seen.values()],
              "deep": [s.rstrip("/") + "/" for s, recursive in scopes if recursive],
              "alone": [s.rstrip("/") + "/" for s, recursive in scopes if not recursive],
              "unread": [u.rstrip("/") + "/" for u in unread]}
    whose = {r.path: r.artist_id for r in db.execute(text(
        "SELECT path, artist_id::text FROM artist_photos WHERE source = 'folder'"))}
    gone = db.execute(text(f"""
        DELETE FROM library_pictures
         WHERE ({_under("deep")}
                OR regexp_replace(path, '[^/]+$', '') = ANY(CAST(:alone AS text[])))
           AND NOT {_under("unread")}
           AND path <> ALL(CAST(:paths AS text[]))
        RETURNING path, cover_id"""), params).fetchall()
    changed = db.execute(text("""
        WITH now AS (SELECT * FROM unnest(CAST(:paths AS text[]), CAST(:bytes AS bigint[]), CAST(:mtimes AS bigint[]))
                                   AS n(path, bytes, mtime_ns)),
        before AS (SELECT lp.path, lp.cover_id FROM library_pictures lp JOIN now USING (path)),
        written AS (
            INSERT INTO library_pictures (path, bytes, mtime_ns) SELECT path, bytes, mtime_ns FROM now
            ON CONFLICT (path) DO UPDATE
               SET bytes = EXCLUDED.bytes, mtime_ns = EXCLUDED.mtime_ns, cover_id = NULL, unreadable = FALSE
             WHERE (library_pictures.bytes, library_pictures.mtime_ns)
                   IS DISTINCT FROM (EXCLUDED.bytes, EXCLUDED.mtime_ns)
            RETURNING path)
        SELECT w.path, b.cover_id, b.path IS NOT NULL AS known
          FROM written w LEFT JOIN before b USING (path)"""), params).fetchall()
    let_go(db, [r.cover_id for r in (*gone, *changed) if r.cover_id])
    with _stirred_lock:
        _stirred.update(whose[r.path] for r in (*gone, *changed) if r.path in whose)
    sleeves = [r for r in changed if sleeve_rank(_name(r.path))]
    took_off = db.execute(_LOOK_AGAIN, {"folders": sorted(
        {_folder(r.path) for r in sleeves if r.known} | {_folder(r.path) for r in gone if sleeve_rank(_name(r.path))})}
    ).scalars().all()
    first, new = whole and walk_due(db), {_folder(r.path) for r in sleeves if not r.known}
    if first or new:
        best: Dict[str, str] = {}
        for path in seen:
            folder = _folder(path)
            if folder in new and sleeve_rank(_name(path)):
                best[folder] = min(path, best.get(folder, path), key=lambda p: sleeve_order(_name(p)))
        took_off += db.execute(_LOOK_AGAIN_BESIDE_NEW, {
            **params, "first": first, "folders": list(best), "paths": list(best.values()),
            "mtimes": [seen[p].mtime_ns for p in best.values()]}).scalars().all()
    if not first:
        # that walk doubts what a whole library wears, and most of it is right
        let_go(db, set(took_off))
    if whole:
        db.execute(text("""INSERT INTO user_settings (key, value) VALUES (:k, to_jsonb(CAST(:v AS int)))
                           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"""),
                   {"k": SEEN_KEY, "v": SEEN_REV})
    return {"seen": len(seen), "changed": len(changed), "gone": len(gone), "covers": len(took_off)}


def walk_due(db: Session) -> bool:
    """No whole walk has handed in this library's pictures yet."""
    rev = db.execute(text("SELECT value FROM user_settings WHERE key = :k"), {"k": SEEN_KEY}).scalar()
    return (rev or 0) < SEEN_REV


def forget(db: Session, folder: str) -> None:
    """A folder left the library: its pictures leave the list."""
    db.execute(_ONE_HAND)
    let_go(db, [c for c in db.execute(text(
        "DELETE FROM library_pictures WHERE starts_with(path, :f) RETURNING cover_id"),
        {"f": folder.rstrip("/") + "/"}).scalars() if c])


# ── whose picture ────────────────────────────────────────────────────────────

# The artists with a file of the owner's here — a performer in any role, a
# composer by his credit — under every name they are known by: his own (0)
# before an alias (1). The files are this node's own (media_files): a copy at
# an HQPlayer lies in no folder it sees.
_NAMES = """
WITH his AS (
    SELECT DISTINCT c.artist_id FROM media_files mf JOIN (
        SELECT track_id, artist_id FROM track_artists UNION ALL
        SELECT track_id, artist_id FROM track_credits) c ON c.track_id = mf.track_id)
SELECT artist_id::text, name, min(rank) AS rank FROM (
    SELECT a.id AS artist_id, a.name, 0 AS rank FROM artists a JOIN his ON his.artist_id = a.id
    UNION ALL
    SELECT a.id, a.name_latin, 1 FROM artists a JOIN his ON his.artist_id = a.id
    UNION ALL
    SELECT artist_id, alias_latin, 1 FROM artist_name_aliases JOIN his USING (artist_id)
    UNION ALL
    SELECT am.artist_id, am.name, 1 FROM artist_mbids am JOIN his USING (artist_id)
    UNION ALL
    SELECT am.artist_id, al.name, 1 FROM artist_mbids am JOIN his USING (artist_id)
      JOIN mb_artist ma ON ma.gid = am.mbid JOIN mb_artist_alias al ON al.artist = ma.id
    UNION ALL
    SELECT am.artist_id, al.name, 1 FROM artist_mbids am JOIN his USING (artist_id)
      JOIN mbws_answers ans ON ans.kind = 'artist' AND ans.mbid = am.mbid
      JOIN mbws_artist_aliases al ON al.artist = COALESCE(ans.target, ans.mbid)
) n WHERE name <> '' GROUP BY 1, 2"""

# The pictures (:paths) by the artist each is named after (:artists, :ranks;
# an empty artist: `artist.*`), held to where his files lie. A folder here is
# a path up to its last "/". `beside`: the real albums whose tracks lie beside
# a picture that has no music below, which may be one of their sleeves.
_PLACED = r"""
WITH named AS (
    SELECT path, regexp_replace(path, '[^/]+$', '') AS dir, NULLIF(artist, '')::uuid AS artist_id, rank
      FROM unnest(CAST(:paths AS text[]), CAST(:artists AS text[]), CAST(:ranks AS int[])) n(path, artist, rank)
), files AS MATERIALIZED (
    -- each folder of music: the tracks beside each other, each with its
    -- album, or none for somebody's loose ones
    SELECT DISTINCT regexp_replace(mf.file_path, '[^/]+$', '') AS dir, mf.track_id,
           CASE WHEN NOT al.loose THEN al.id END AS album_id
      FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
      JOIN albums al ON al.id = av.album_id
), dirs AS MATERIALIZED (
    SELECT dir, COALESCE(array_agg(DISTINCT album_id::text) FILTER (WHERE album_id IS NOT NULL), '{}') AS albums
      FROM files GROUP BY dir
), his AS MATERIALIZED (
    SELECT DISTINCT c.artist_id, f.dir FROM files f JOIN (
        SELECT track_id, artist_id FROM track_artists UNION ALL
        SELECT track_id, artist_id FROM track_credits) c ON c.track_id = f.track_id
     WHERE c.artist_id IN (SELECT artist_id FROM named)
), primaries AS MATERIALIZED (
    SELECT DISTINCT f.dir, ta.artist_id FROM files f
      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
     WHERE EXISTS (SELECT 1 FROM named WHERE artist_id IS NULL)
)
SELECT n.path, n.artist_id::text AS artist_id, n.rank,
       CASE WHEN NOT EXISTS (SELECT 1 FROM dirs d WHERE starts_with(d.dir, n.dir) AND d.dir <> n.dir)
            THEN (SELECT d.albums FROM dirs d WHERE d.dir = n.dir) END AS beside
  FROM named n
 WHERE n.artist_id IS NOT NULL
   AND EXISTS (SELECT 1 FROM his h WHERE h.artist_id = n.artist_id AND starts_with(h.dir, n.dir))
UNION ALL
SELECT n.path, min(p.artist_id::text), n.rank, NULL FROM named n
  JOIN primaries p ON starts_with(p.dir, n.dir)
 WHERE n.artist_id IS NULL
 GROUP BY n.path, n.rank HAVING count(DISTINCT p.artist_id) = 1"""


def _one_album_s(db: Session, folders: List[List[str]]) -> set:
    """Of these lists of albums the ones that are one album: its editions and
    its discs, whatever their titles, are not two (release_groups, the rule
    every shelf groups them by)."""
    ids = sorted({a for albums in folders for a in albums})
    rows = {r.id: dict(r._mapping) for r in db.execute(text("""
        SELECT al.id::text AS id, al.title, al.musicbrainz_id::text AS mbid,
               ARRAY(SELECT aa.artist_id::text FROM album_artists aa
                      WHERE aa.album_id = al.id AND aa.role = 'primary') AS arts
          FROM albums al WHERE al.id = ANY(CAST(:ids AS uuid[]))"""), {"ids": ids})}
    # a few first: the whole of a library in one folder is thousands, and two
    # that are not one album are found among any few of them
    return {tuple(albums) for albums in folders
            if all(len(collapse_to_groups([rows[a] for a in albums[:n]])) == 1 for n in (8, len(albums)))}


def matches(db: Session, pictures: Dict[str, int]) -> Dict[str, List[str]]:
    """Whose photos these pictures (stored path → size) are: each artist's,
    the best first — one under his own name, then under an alias, then
    `artist.*`; of two alike the larger file."""
    keys = {path: name_key(os.path.splitext(_name(path))[0]) for path in pictures if _may_name(_name(path))}
    wanted = set(keys.values())
    of: Dict[str, Dict[str, int]] = defaultdict(dict)       # key → artist → rank
    for artist_id, name, rank in db.execute(text(_NAMES)):
        key = name_key(name)
        if key in wanted:
            of[key][artist_id] = min(rank, of[key].get(artist_id, rank))
    named = [(path, artist_id, rank) for path, key in keys.items() for artist_id, rank in of[key].items()]
    named += [(path, "", 2) for path, key in keys.items() if key == ARTIST_NAME]
    if not named:
        return {}
    placed = db.execute(text(_PLACED), {"paths": [n[0] for n in named], "artists": [n[1] for n in named],
                                        "ranks": [n[2] for n in named]}).fetchall()
    sleeves = _one_album_s(db, [r.beside for r in placed if r.beside])
    by_path: Dict[str, List[Tuple[int, str]]] = defaultdict(list)
    for path, artist_id, rank, beside in placed:
        if not beside or tuple(beside) not in sleeves:
            by_path[path].append((rank, artist_id))
    his: Dict[str, List[Tuple[int, int, str]]] = defaultdict(list)
    for path, found in by_path.items():
        best = min(found)[0]
        found = [artist_id for rank, artist_id in found if rank == best]
        if best == 1 and len(found) > 1:
            continue            # an alias two artists of this folder share names neither
        for artist_id in found:
            his[artist_id].append((best, -pictures[path], path))
    return {artist_id: [path for _, _, path in sorted(rows)] for artist_id, rows in his.items()}


def settle(db: Session) -> List[str]:
    """Every artist's pictures from the owner's folders as the library is
    now. Returns the artists whose pictures are others than before, a file
    that went or changed at a walk counted. The caller commits."""
    db.execute(_ONE_HAND)
    pictures = {r.path: r.bytes for r in db.execute(text("SELECT path, bytes FROM library_pictures"))}
    now = matches(db, pictures) if pictures else {}
    before: Dict[str, List[str]] = defaultdict(list)
    for artist_id, path in db.execute(text("""SELECT artist_id::text, path FROM artist_photos
                                               WHERE source = 'folder' ORDER BY artist_id, place""")):
        before[artist_id].append(path)
    moved = [a for a in before.keys() | now.keys() if before.get(a, []) != now.get(a, [])]
    if moved:
        db.execute(text("DELETE FROM artist_photos WHERE source = 'folder' AND artist_id = ANY(CAST(:a AS uuid[]))"),
                   {"a": moved})
        rows = [(a, place, path) for a in moved for place, path in enumerate(now.get(a, []))]
        db.execute(text("""
            INSERT INTO artist_photos (artist_id, source, place, path)
            SELECT artist_id::uuid, 'folder', place, path
              FROM unnest(CAST(:a AS text[]), CAST(:n AS smallint[]), CAST(:p AS text[])) r(artist_id, place, path)"""),
            {"a": [r[0] for r in rows], "n": [r[1] for r in rows], "p": [r[2] for r in rows]})
        logger.info("artist photos from the library's folders: %d artist(s) have one, %d changed",
                    len(now), len(moved))
    with _stirred_lock:
        moved = list({*moved, *_stirred})
        _stirred.clear()
    return moved
