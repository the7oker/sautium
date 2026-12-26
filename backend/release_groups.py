"""What one tile of a shelf stands for: a record, and its editions.

After MB canonicalization, one logical album (a MusicBrainz **release group**)
is spread across several `albums` rows — one per *edition* (a distinct
tracklist: Standard / Deluxe / Trilogy / orchestral re-recording). True rips
(CD/Vinyl of the *same* tracklist) stay folded as `album_variants` inside one
edition row; editions do not — they are separate rows so a 12-track soundtrack
and a 36-track box set are never presented as interchangeable variants.

THE RULE (`_records`; TILE-GROUP-1, B-657). Albums of one release group are one
record. A title alone makes no two albums one: it only asks the question
(`_titles_meet`), and the songs answer it. Two albums of one primary artist, one
of which is by its title an edition of the other, are one record where

- MusicBrainz has no group for one of them, and half of the songs of each are
  the other's, or their titles differ by a disc's number alone;
- it has two groups, and four fifths of the songs of each are the other's: a
  reissue or a remaster entered as a group of its own.

Anything less is two tiles: a record that is seen twice is found, one inside
another's tile is not. An album with no group never makes two groups one. The
two thresholds are MusicBrainz's own word (docs/DATABASE_ARCHITECTURE.md
§ "What one tile is").

The canon reads the titles alone (`edition_clusters`, `release_group_cluster`):
which group a neighbour's album may take. It weighs the songs itself, against
MusicBrainz's releases, before it gives one.

The record's id is its **primary edition's album id** — a real row, always
resolvable, no synthetic identifiers.
"""

import logging
from collections import defaultdict
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from album_identity import _unmarked
from compare_key import compare_key
from db_pool import db_query, db_query_one
from discography import _TRAIL_MARKER_RES, release_match_key, split_edition, title_residual
from sql_queries import NOT_HERE
from uuid_utils import artist_uuid, normalize

logger = logging.getLogger(__name__)

# Compilations credited to "Various Artists" share no logical album — group them
# by RG MBID only, never by the (meaningless) shared artist.
_VARIOUS_ARTISTS_ID = str(artist_uuid("Various Artists"))

# Of an artist with more albums than this (mis-attribution) the canon reads no
# title: his albums are grouped by RG MBID alone.
_TITLES_CAP = 600

# How much of EACH of two albums is the other's before they are one record:
# where MusicBrainz has no group for one of them, and where it has two groups
_HALF = 0.5
_WHOLE = 0.8


def names_edition(title: str, group_name: str) -> bool:
    """Whether an album's title says by itself that the album is of the
    release group of that name: the same base title, one that goes on after
    it, or it with an edition's mark. A name that keys to nothing says it of
    no album."""
    base, key = release_match_key(group_name), release_match_key(title)
    return bool(base and (key == base or key.startswith(base + " "))) or bool(title_residual(title, group_name))


def simplify_edition_name(name: str, group_base: str) -> Optional[str]:
    """The part of an edition title that distinguishes it from the group base.

    Returns ``None`` for the bare base (the primary edition — the caller labels
    it). Prefers the clean MB release name when the caller has one.

        ("Blade Runner Trilogy, 25th Anniversary", "Blade Runner") -> "Trilogy, 25th Anniversary"
        ("Blade Runner: The Complete Score", "Blade Runner")       -> "The Complete Score"
        ("Blade Runner", "Blade Runner")                           -> None
    """
    name = (name or "").strip()
    base = (group_base or "").strip()
    # Bare base = the primary edition (compare without edition-stripping, so an
    # "Esper Definitive Edition" qualifier isn't mistaken for the base itself).
    if not name or compare_key(name) == compare_key(base):
        return None
    bk = release_match_key(base)
    # Peel the base off the front, repeatedly — MB sometimes doubles it
    # ("Blade Runner: Blade Runner Trilogy, 25th Anniversary"). Each step removes
    # a trailing marker that leaves exactly the base, or a leading base prefix.
    cur = name
    while bk:
        r = title_residual(cur, base)            # " : <rest>" / " - <rest>" / "(<rest>)"
        if r and compare_key(r) != compare_key(cur):
            cur = r
        elif release_match_key(cur).startswith(bk + " "):
            cur = " ".join(cur.split()[len(base.split()):]).strip(" -–—:,([")
        else:
            break
        if compare_key(cur) == compare_key(base):
            return None
    if compare_key(cur) != compare_key(name):
        return cur or split_edition(name)[1] or name
    # Nothing peeled: a bracket/suffix edition marker on its own ("… (Deluxe Edition)").
    return split_edition(name)[1] or name


def _mk(row: dict) -> dict:
    """Normalize a candidate album row into the internal grouping shape."""
    arts = {a for a in (row.get("arts") or []) if a and a != _VARIOUS_ARTISTS_ID}
    title = row.get("title") or ""
    return {"id": row["id"], "title": title, "mbid": row.get("mbid"),
            "arts": arts, "key": release_match_key(title),
            "loose": bool(row.get("loose") or row.get("loose_artist_id"))}


def _titles_meet(albums: List[dict]) -> List[Tuple[dict, dict]]:
    """The pairs of these albums one of whose titles says that it is an edition
    of the other: they have one base title, or one is the other's title and a
    marker after it in brackets or behind a dash. Read by key, for a shelf of a
    hundred albums is five thousand pairs."""
    by_key, by_title = defaultdict(list), defaultdict(list)
    for a in albums:
        by_title[compare_key(a["title"])].append(a)
        if a["key"]:
            by_key[a["key"]].append(a)
    pairs = {(a["id"], b["id"]): (a, b) for same in by_key.values()
             for n, a in enumerate(same) for b in same[n + 1:]}
    for a in albums:
        for marker in _TRAIL_MARKER_RES:
            for b in by_title.get(compare_key(marker.sub("", a["title"].strip())), ()):
                if (a["id"], b["id"]) not in pairs and (b["id"], a["id"]) not in pairs \
                        and title_residual(a["title"], b["title"]):
                    pairs[a["id"], b["id"]] = (a, b)
    # An artist's loose tracks are no release: never an edition of one,
    # whatever its title (SINGLES-1)
    return [(a, b) for a, b in pairs.values() if not (a["loose"] or b["loose"])]


class _Parts:
    """Albums joined into parts, those of one release group from the start."""

    def __init__(self, albums: List[dict]):
        self._albums = albums
        self._of = {a["id"]: [a] for a in albums}
        first: Dict[str, dict] = {}
        for a in albums:
            if a["mbid"]:
                self.join(first.setdefault(a["mbid"], a), a)

    def join(self, a: dict, b: dict) -> None:
        mine, other = self._of[a["id"]], self._of[b["id"]]
        if mine is other:
            return
        mine += other
        for x in other:
            self._of[x["id"]] = mine

    def grouped(self, a: dict) -> bool:
        """Whether an album of its part has a release group."""
        return any(x["mbid"] for x in self._of[a["id"]])

    def all(self) -> List[List[dict]]:
        out: Dict[int, List[dict]] = {}
        for a in self._albums:
            out.setdefault(id(self._of[a["id"]]), []).append(a)
        return list(out.values())


def _components(albums: List[dict]) -> List[List[dict]]:
    """The canon's reading: albums of one group, or of one primary artist by
    their titles, directly or through others."""
    parts = _Parts(albums)
    if len(albums) > _TITLES_CAP:
        logger.warning("release_group: %d albums of one artist — grouped by RG MBID alone", len(albums))
        return parts.all()
    for a, b in _titles_meet(albums):
        if a["arts"] & b["arts"]:
            parts.join(a, b)
    return parts.all()


# How much of each of two albums is the other's, for the pairs of one primary
# artist. A song is the other's where both files are one recording of
# MusicBrainz's, or one title of the artist's (a track) where one of them has
# none, and their lengths agree to two seconds: a concert's take is another
# song, though the canon read its title alone and gave it the album's recording.
_SHARED_SQL = """
    WITH pair AS (
        SELECT p.a, p.b
          FROM unnest(%(a)s::uuid[], %(b)s::uuid[]) AS p(a, b)
         WHERE EXISTS (SELECT 1 FROM album_artists x
                         JOIN album_artists y ON y.artist_id = x.artist_id AND y.role = 'primary'
                        WHERE x.album_id = p.a AND y.album_id = p.b AND x.role = 'primary'
                          AND x.artist_id <> %(nobody)s::uuid)
    ), song AS MATERIALIZED (
        SELECT DISTINCT v.album_id, f.track_id, f.recording_mbid, f.duration_seconds AS seconds
          FROM album_variants v JOIN owned_files f ON f.album_variant_id = v.id
         WHERE v.album_id IN (SELECT a FROM pair UNION SELECT b FROM pair)
    ), held AS (SELECT album_id, count(DISTINCT track_id) AS songs FROM song GROUP BY album_id)
    SELECT p.a::text AS a, p.b::text AS b,
           LEAST(m.of_a::float / a.songs, m.of_b::float / b.songs) AS shared
      FROM pair p
      JOIN held a ON a.album_id = p.a
      JOIN held b ON b.album_id = p.b
     CROSS JOIN LATERAL (
        SELECT count(DISTINCT x.track_id) AS of_a, count(DISTINCT y.track_id) AS of_b
          FROM song x JOIN song y ON y.album_id = p.b
           AND (x.recording_mbid = y.recording_mbid
                OR x.track_id = y.track_id AND (x.recording_mbid IS NULL OR y.recording_mbid IS NULL))
           AND coalesce(abs(x.seconds - y.seconds) <= 2, x.recording_mbid = y.recording_mbid)
         WHERE x.album_id = p.a) m"""


def _shared(pairs: Iterable[Tuple[dict, dict]]) -> List[Tuple[float, dict, dict]]:
    """(how much of each is the other's, a, b) of the pairs of one primary artist."""
    of = {(a["id"], b["id"]): (a, b) for a, b in pairs}
    if not of:
        return []
    rows = db_query(_SHARED_SQL, {"a": [a for a, _ in of], "b": [b for _, b in of], "nobody": _VARIOUS_ARTISTS_ID})
    return [(r["shared"], *of[r["a"], r["b"]]) for r in rows]


def _discs_of_one(a: dict, b: dict) -> bool:
    """Two titles are one but for a disc's number."""
    x, y = _unmarked(a["title"]), _unmarked(b["title"])
    return bool(x.disc and y.disc and x.disc != y.disc) and normalize(x.without) == normalize(y.without)


def _records(albums: List[dict]) -> List[List[dict]]:
    """The albums as the records they are: a tile each (the module's rule)."""
    parts = _Parts(albums)
    asked = [(a, b) for a, b in _titles_meet(albums) if not a["mbid"] or a["mbid"] != b["mbid"]]
    ungrouped = []
    for shared, a, b in _shared(asked):
        if a["mbid"] and b["mbid"]:
            if shared >= _WHOLE:
                parts.join(a, b)
        elif shared >= _HALF or _discs_of_one(a, b):
            ungrouped.append((-shared, *sorted((a["id"], b["id"])), a, b))
    # The likest first: an album with no group goes to one record, and never
    # makes the two it is like one
    for *_likest, a, b in sorted(ungrouped, key=lambda u: u[:3]):
        if not (parts.grouped(a) and parts.grouped(b)):
            parts.join(a, b)
    return parts.all()


def _order(comp: List[dict]) -> List[dict]:
    """Component ordered primary-first: the bare-titled edition (shortest title,
    its qualifier stripped to the RG name) leads, MB-known before NULL-rg, then
    by id for determinism."""
    return sorted(comp, key=lambda a: (len(a["title"]), 0 if a["mbid"] else 1, a["id"]))


def _seed(album_id) -> Optional[dict]:
    return db_query_one("""
        SELECT a.id::text AS id, a.title, a.musicbrainz_id::text AS mbid, a.loose,
               array(SELECT aa.artist_id::text FROM album_artists aa
                     WHERE aa.album_id = a.id AND aa.role = 'primary') AS arts
        FROM albums a WHERE a.id = %(id)s::uuid
    """, {"id": str(album_id)})


def _beside(mbids: Iterable[str], arts: Iterable[str]) -> List[dict]:
    """Every owned album of one of these release groups, or of one of these
    primary artists."""
    return db_query("""
        SELECT a.id::text AS id, a.title, a.musicbrainz_id::text AS mbid, a.loose,
               array(SELECT aa.artist_id::text FROM album_artists aa
                     WHERE aa.album_id = a.id AND aa.role = 'primary') AS arts
        FROM albums a
        WHERE a.id IN (SELECT id FROM albums WHERE musicbrainz_id = ANY(%(mbids)s::uuid[])
                       UNION
                       SELECT aa.album_id FROM album_artists aa
                        WHERE aa.role = 'primary' AND aa.artist_id = ANY(%(arts)s::uuid[]))
          AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = a.id)
    """, {"mbids": sorted(mbids), "arts": sorted(arts)})


def _part_of(seed: dict, rows: List[dict], parts: Callable[[List[dict]], List[List[dict]]]) -> List[dict]:
    """The seed's part of these albums, ordered primary-first. The seed may be
    an album with no copy here, which is none of the rows."""
    albums = {a["id"]: a for a in map(_mk, [seed, *rows])}
    return next(_order(part) for part in parts(list(albums.values())) if any(a["id"] == seed["id"] for a in part))


def _group_names(comps: List[List[dict]]) -> List[str]:
    """Each release group's display name — the MB RG name when known, else the
    primary edition's title with any edition qualifier stripped. No edition
    need be called by it (canon.card_names)."""
    mbids = [next((a["mbid"] for a in comp if a["mbid"]), None) for comp in comps]
    named = {r["gid"]: r["name"] for r in db_query(
        "SELECT gid::text AS gid, name FROM mb_release_group WHERE gid = ANY(%(g)s::uuid[])",
        {"g": sorted({str(m) for m in mbids if m})})} if any(mbids) else {}
    return [named.get(str(mbid)) or split_edition(comp[0]["title"])[0] or comp[0]["title"]
            for mbid, comp in zip(mbids, comps)]


def edition_clusters(rows: List[dict]) -> List[List[dict]]:
    """The rows (id, title, mbid, arts, loose) of one artist's albums, those
    together whose titles say one record: the canon's question, not a tile."""
    return _components([_mk(r) for r in rows])


def release_group_cluster(album_id) -> List[str]:
    """The albums whose release group `album_id` may have by their titles, its
    own first: the canon's question, not a record. ``[album_id]`` for a
    standalone album; ``[]`` if it doesn't exist."""
    seed = _seed(album_id)
    if not seed:
        return []
    a = _mk(seed)
    return [x["id"] for x in _part_of(seed, _beside([a["mbid"]] if a["mbid"] else [], a["arts"]), _components)]


class Record(NamedTuple):
    ids: List[str]          # its editions' album ids, the primary first: the record's own id
    name: str


def record_of(album_id) -> Optional[Record]:
    """The record an album is an edition of, whichever edition is asked for;
    None if there is no such album."""
    seed = _seed(album_id)
    if not seed:
        return None
    editions = [_mk(seed)]
    mbids: set = set()
    arts: set = set()
    while True:
        # An edition of the group may be by an artist the asked one is not by,
        # and stand beside another album of his
        near = ({a["mbid"] for a in editions if a["mbid"]}, set().union(*(a["arts"] for a in editions)))
        if near[0] <= mbids and near[1] <= arts:
            return Record([a["id"] for a in editions], _group_names([editions])[0])
        mbids, arts = mbids | near[0], arts | near[1]
        editions = _part_of(seed, _beside(mbids, arts), _records)


def collapse_to_groups(rows: List[dict]) -> List[dict]:
    """Collapse a shelf of album rows to one representative per record.

    Each returned row is a copy of the record's primary edition row plus
    ``group_id`` and ``edition_count``, its ``title`` (where there are several
    editions) and its ``not_here`` (where the rows carry the tile's mark) the
    record's; input order is preserved by first
    appearance. Rows must carry ``id``, ``title`` and ``musicbrainz_id`` (or
    ``mbid``). Whose the albums are is read, not taken from the shelf: an
    artist's page lists what others made with him, and two pianists' records of
    one work are no editions of one.
    """
    albums = [_mk({"id": r["id"], "title": r.get("title"),
                   "mbid": r.get("musicbrainz_id") or r.get("mbid"),
                   "loose": r.get("loose_artist_id")})
              for r in rows]
    comp_of: Dict[str, int] = {}
    primary_of: Dict[int, str] = {}
    size_of: Dict[int, int] = {}
    several: Dict[int, List[dict]] = {}
    for i, comp in enumerate(map(_order, _records(albums))):
        primary_of[i] = comp[0]["id"]
        size_of[i] = len(comp)
        if len(comp) > 1:
            several[i] = comp
        for a in comp:
            comp_of[a["id"]] = i
    name_of = dict(zip(several, _group_names(list(several.values()))))

    by_id = {r["id"]: r for r in rows}
    marks: Dict[int, list] = {}
    for r in rows:
        marks.setdefault(comp_of[r["id"]], []).append(r.get("not_here"))
    seen: set[int] = set()
    out: List[dict] = []
    for r in rows:
        ci = comp_of[r["id"]]
        if ci in seen:
            continue
        seen.add(ci)
        prow = dict(by_id[primary_of[ci]])
        prow["group_id"] = primary_of[ci]
        prow["edition_count"] = size_of[ci]
        prow["title"] = name_of.get(ci, prow["title"])
        if "not_here" in prow:
            # The record's tile is out only when no edition of it opens here:
            # each row's mark is sql_queries.album_away of an owned album (a
            # file at least), so this is album_away of the editions' copies
            # together
            whys = marks[ci]
            prow["not_here"] = None if None in whys else min(whys, key=NOT_HERE.index)
        out.append(prow)
    return out
