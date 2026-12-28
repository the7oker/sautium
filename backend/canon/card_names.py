"""What an artist's cards are called, and which copies are one card (CARD-NAME-1,
B-307, B-652, B-653).

An album's id is its title and its artist, so two records of one title want one
card. Until 2026-12-25 whoever came first had it, and the other was called by
what stood at that moment: "(Alt)" in one pass and "(Alt 1)" in the next. An
artist's owned cards are dealt here all together, as one function of his tags,
his songs and MusicBrainz; no card's present name, id or age is read, but for
one no release group vouches for, whose name has no other source.

  whose    a copy whose songs are not the group's leaves the group, and so
           does one its files call otherwise where no release of the group has
           four of five of its songs or stands whole in it (CANON-FLOOR-1);
  one card which copies are one edition, the discs of a set among them;
  title    the plain one goes to the edition whose tag is the title and says
           nothing more, else to nobody;
  words    every other is called by its own: MusicBrainz's comment, its
           release's title, the tag's words, the disc's mark, the year.

`deal` is the rule and reads no database. `run` reads, deals and writes: an
artist in one transaction, every name of it as one answer
(canon.identity.rename_albums), and what is the owner's goes with its card or
with the files it was played from. What is dealt again as it stands writes
nothing. docs/DATABASE_ARCHITECTURE.md § "Whose the plain title is".
"""
import logging
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import groupby
from operator import itemgetter
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple
from uuid import uuid4

from sqlalchemy import text

import mb_answers
from album_identity import _unmarked, dir_disc, group_key, shared_title, tag_left
from canon import confirm
from canon.content import (_another_version, _bare as _own_name, _CHANNEL_DISC_RE, _COPIES_BESIDE_SQL, _disc_base,
                           _jaccard, _title_key)
from canon.genres import derive_album_genres
from canon.identity import AUTHORED_ELSEWHERE
from db_pool import id_batches
from credits import lock_credits
from database import get_db_context
from discography import release_match_key, split_edition, title_residual
from release_groups import names_edition, simplify_edition_name
from uuid_utils import album_uuid, normalize

logger = logging.getLogger(__name__)

TITLE_MAX = 500             # albums.title
_LENGTH_FIT_S = 2           # a song of one length at one place is that song
_WHOLE = 0.8                # of the songs of either side: the whole of a record, or of one of its discs
_HALF = 0.5                 # of a copy's songs: it is the group's


# ── what is read ─────────────────────────────────────────────────────────────

class Song(NamedTuple):
    disc: int
    number: Optional[int]
    title: str                  # as an edition's tracklist is compared (canon.content._title_key)
    seconds: float              # 0 where nobody says
    recording: Optional[str]
    track: Optional[str] = None
    said: Optional[int] = None  # the disc this canon put it on (media_files.disc)
    # when the walk that did not find its file began, and when the file came (epochs)
    gone: Optional[float] = None
    came: Optional[float] = None


class _Held:
    """Songs read as one tracklist: a copy's, or several copies'."""

    def __init__(self, songs: Iterable[Song]):
        self.songs = list(songs)
        self.recordings = {s.recording for s in self.songs if s.recording}
        self.titles = {s.title for s in self.songs if s.title}
        self.tracks = {s.track for s in self.songs}
        # at least half of its songs carry a recording: they stand for its tracklist
        self.stamped = len(self.recordings) >= max(1, len(self.tracks) // 2)


class Gone(NamedTuple):
    """A disc of a copy whose files are gone, and the one whose files came in
    their place (_replaced): `tag` and `own` are each one's album tag and its
    files' own number."""
    tag: Optional[str]
    own: int
    said: FrozenSet[Optional[int]]
    by_tag: Optional[str]
    by_own: int


class Copy(_Held):
    """A copy the owner holds (album_variants), as the scanner read it."""

    def __init__(self, id: int, album: str, tag: str, credit: str, folder: str, songs: Iterable[Song],
                 year: Optional[int] = None, edition: Optional[str] = None, release: Optional[str] = None,
                 bound: bool = False, part: Optional[str] = None, away: Optional[float] = None):
        super().__init__(songs)
        self.id, self.album, self.tag, self.credit = id, album, (tag or "").strip(), credit
        self.year, self.edition, self.release, self.bound = year, edition, release, bound
        self.part = part                            # its files' tag
        self.away = away                            # since when it is not here, whole (an epoch)
        self.parts: List[Copy] = [self]
        self.gone: List[Gone] = []                  # discs of it none of `songs` is of
        self.folder = (folder or "").replace("\\", "/").rstrip("/")
        self.parent = self.folder.rpartition("/")[0]
        self.folder_disc = dir_disc(self.folder)
        self.key = group_key(self.tag, credit)
        self.base = _disc_base(self.tag)
        self.discs = {s.disc for s in self.songs}


class _Copies(_Held):
    """Copies read as one."""

    def __init__(self, copies: Iterable[Copy]):
        self.copies = list(copies)
        super().__init__(s for c in self.copies for s in c.songs)
        self.tags = {c.tag.lower() for c in self.copies if c.tag}
        self.ids = tuple(sorted(c.id for c in self.copies))


class Release(_Held):
    def __init__(self, mbid: str, name: str, songs: Iterable[Song], year: Optional[int] = None):
        super().__init__(songs)
        self.mbid, self.name, self.year = mbid, name or "", year
        self.places = {(s.disc, s.number): s.seconds for s in self.songs}
        self.mediums: Dict[int, Dict[Optional[int], Song]] = defaultdict(dict)
        for s in self.songs:
            self.mediums[s.disc][s.number] = s


@dataclass(eq=False)
class Group:
    """A release group: what MusicBrainz says of it, with its releases."""
    mbid: str
    name: str
    comment: Optional[str] = None
    kind: Optional[str] = None                  # Album, EP, Single, …
    year: Optional[int] = None                  # of its first release
    releases: List[Release] = field(default_factory=list)
    # A row of its name another node gave, or the seed's pick: known elsewhere by its id
    known: bool = False

    def __post_init__(self) -> None:
        self.releases.sort(key=lambda r: r.mbid)
        self.called(self.name, self.comment, self.kind, self.year)

    def called(self, name: str, comment: Optional[str], kind: Optional[str], year: Optional[int]) -> None:
        self.name, self.comment, self.kind, self.year = name, comment, kind, year
        self.rank = ({"Album": 0, "EP": 1, "Single": 2}.get(kind, 3), year or 9999, self.mbid)


@dataclass(eq=False)
class Card:
    """An album the owner holds files of."""
    id: str
    title: str
    group: Optional[str] = None
    tier: Optional[str] = None  # what gave it the group; None where its files landed on a listed card
    stays: bool = False         # its name and its copies are not asked: the AI canon grouped it, it is still
                                # arriving, or MusicBrainz's answers do not bear its group out
    artist: str = ""
    credit: str = ""
    # its id is known elsewhere, and the row stays under its name whatever
    # becomes of its copies: a seed pick's, or one of a row another node gave
    given: bool = False
    slots: Tuple[Song, ...] = ()    # MusicBrainz's tracklist on it
    refuted: bool = False       # neither MusicBrainz's answers nor its songs are for its group (_Answers.groups)
    weighed: bool = field(init=False)
    placed: bool = field(init=False)

    def __post_init__(self) -> None:
        self.weighed = self.tier is not None
        # its group stands whatever its files call it: a person's, or known elsewhere by the row's id
        self.placed = self.given or self.tier == "user"


@dataclass(eq=False)
class Edition:
    """One card as dealt."""
    copies: List[Copy]
    name: str
    why: str                                    # the rung its name is from
    group: Optional[str]
    words: Optional[str] = None                 # what sets it apart in its group
    release: Optional[Release] = None
    several: bool = False                       # its group has more than one
    card: Optional[Card] = None                 # the one that stays as it is


# ── what a title says ────────────────────────────────────────────────────────

# What a name does not end on, once the title is out of it
_JOINING = frozenset("of from the a an and at in on to with by for".split())
_EDGES = " -–—:,;/"


def _flat(words: Optional[str]) -> Optional[str]:
    """The words with no bracket in them, for they come to stand in one."""
    if words is None:
        return None
    words = re.sub(r"[\[\](){}]", " , ", re.sub(r"''|”|″", '"', words))
    return re.sub(r"(\s*,\s*)+", ", ", " ".join(words.split())).strip(_EDGES) or None


def _bare(title: str) -> str:
    """The title less its disc's mark; "" where the mark is all of it."""
    left = _unmarked(re.sub(r"([)\]])(?=\w)", r"\1 ", title)).without.strip()
    return left if normalize(left) else ""


def _is_title(tag: str, title: str) -> bool:
    """The tag is the title, spelt otherwise or with a disc's mark at most."""
    b = _bare(tag) or tag
    return (normalize(b) == normalize(title)
            or release_match_key(b) == release_match_key(title) and not split_edition(b)[1])


def _mark(tag: str) -> Optional[str]:
    """The disc's mark as the tag writes it: "Part 1 Orange" is "Part 1"."""
    whole, bare = " ".join(tag.split()), _bare(tag)
    if bare == whole or not _unmarked(tag).disc:
        return None
    start = end = 0
    while start < min(len(bare), len(whole)) and bare[start].lower() == whole[start].lower():
        start += 1
    while end < min(len(bare), len(whole)) - start and bare[-1 - end].lower() == whole[-1 - end].lower():
        end += 1
    return _flat(whole[start:len(whole) - end])


def _outside(words: str, inner: List[str], nothing: Optional[str]) -> Optional[str]:
    """What of the words stands outside the run `inner`; the words whole where
    it is not in them, or where what is left cannot be read by itself. Words
    that are the run alone give `nothing`."""
    parts = [(w, normalize(w).split()) for w in words.split()]
    said = [n for _w, ns in parts for n in ns]
    if not inner or said != normalize(words).split():
        return words
    if said == inner:
        return nothing
    at = [0]
    for _w, ns in parts:
        at.append(at[-1] + len(ns))
    for i in range(len(parts)):
        for j in range(i + 1, len(parts) + 1):
            if parts[i][1] and parts[j - 1][1] and said[at[i]:at[j]] == inner:
                left = [w.strip(" ,:;-–—/()[]") for w, ns in parts[:i] + parts[j:] if ns]
                left = [w for w in left if w]
                if not any(re.search(r"\w{2}", w) for w in left) or left[-1].lower() in _JOINING:
                    return words
                return " ".join(left)
    return words


def _before_title(tag: str, title: str) -> Optional[str]:
    """"Halo 11" of "Halo 11 - The Perfect Drug", with what follows the title."""
    def straight(t: str) -> str:
        return t.replace("’", "'").replace("‐", "-")
    m = re.match(r"(?i)^(.+?)\s*[:–—-]\s*" + re.escape(straight(title)) + r"\s*(.*)$", straight(tag))
    return m.group(1) + " " + m.group(2) if m else None


def _words(tag: str, title: str, artist: str) -> Optional[str]:
    """What a tag says beyond the title and its disc's mark. Nothing, where all
    of it is the title's words, the artist's name, a year or a letter alone."""
    bare = _bare(tag)
    if not bare or (release_match_key(bare) == release_match_key(title) and not split_edition(bare)[1]
                    and not title_residual(bare, title)):
        return None
    words = _flat(_before_title(bare, title))
    if words is None:
        words = simplify_edition_name(bare, title)
        if words is None or release_match_key(words) == release_match_key(title) and not split_edition(words)[1]:
            return None
        words = _flat(words)
    if words is None:
        return None
    of_title = set(normalize(title).split())
    if set(normalize(bare).split()) <= of_title:
        return None
    # "Shore. Part Two" of "Shore: Songs of the Sea": the part the title says goes
    first, *rest = re.split(r"(?<=\w)\s*[.:|]\s+|\s+[-–—]\s+", bare)
    if (rest and normalize(words) == normalize(bare) and normalize(first)
            and set(normalize(first).split()) <= of_title and set(normalize(" ".join(rest)).split()) - of_title):
        words = " ".join(rest)
    words = _outside(words, normalize(title).split(), words)
    name = normalize(artist).split()
    if name and normalize(title).split()[:len(name)] != name:
        words = _outside(words, name, None)
    if words is None or re.fullmatch(r"\W*(19|20)\d\d\W*", words) or re.fullmatch(r"\W*[^\W\d]\W*", words):
        return None
    return _flat(words)


def disc_names(title: str, artist: str, tags: Dict[int, Optional[str]]) -> Dict[int, str]:
    """What the tags of an album's discs call each of them, beyond what they
    all say, which is the album's: "Jupiter" and "Mars", or "Bonus Disc" for
    the second alone. A number is no name beside the disc's own."""
    said = {d: (_words(tag or "", title, artist) or "").split() for d, tag in tags.items()}
    most = min(map(len, said.values()), default=0)

    def shared(way: int, most: int) -> int:
        n = 0
        while n < most and len({normalize(ws[::way][n]) for ws in said.values()}) == 1:
            n += 1
        return n
    first = shared(1, most)
    while first and normalize(next(iter(said.values()))[first - 1]) in ("the", "a", "an"):
        first -= 1
    last = shared(-1, most - first)
    names = {d: _flat(" ".join(ws[first:len(ws) - last])) for d, ws in said.items()}
    return {d: name for d, name in names.items()
            if name and re.search(r"\w{2}", name) and _number(normalize(name)) is None}


# ── which copies are one card ────────────────────────────────────────────────

def _alike(a: _Held, b: _Held) -> float:
    return _jaccard(a.recordings, b.recordings) if a.stamped and b.stamped else _jaccard(a.titles, b.titles)


def _joined(items: Sequence[Any], one: Callable[[Any, Any], bool],
            near: Optional[Callable[[Any], Iterable[Any]]] = None) -> List[List[Any]]:
    """The items in the parts `one` joins them into, directly or through
    others. With `near`, only two that share a value of it are asked."""
    root = list(range(len(items)))

    def find(i: int) -> int:
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i
    where: Dict[Any, List[int]] = defaultdict(list)
    for i, x in enumerate(items):
        for value in near(x) if near else (None,):
            where[value].append(i)
    for beside in where.values():
        for n, i in enumerate(beside):
            for j in beside[:n]:
                if find(i) != find(j) and one(items[i], items[j]):
                    root[find(i)] = find(j)
    parts: Dict[int, List[Any]] = defaultdict(list)
    for i, x in enumerate(items):
        parts[find(i)].append(x)
    return list(parts.values())


def _discs_of_one(a: Copy, b: Copy) -> bool:
    """Discs of one album, as the folder rule joins them (scanner._Albums.
    resolve's sibling), or by a disc's mark in brackets and no more."""
    if not a.tag or not b.tag:
        return False
    if (a.folder != b.folder and a.parent == b.parent and a.key == b.key
            and (a.folder_disc or b.folder_disc or a.key[0] and a.discs.isdisjoint(b.discs))):
        return True
    return (a.tag.lower() != b.tag.lower() and a.base == b.base
            and bool(_CHANNEL_DISC_RE.search(a.tag) or _CHANNEL_DISC_RE.search(b.tag)))


def _discs(copies: Sequence[Copy]) -> List[List[Copy]]:
    return _joined(copies, _discs_of_one, lambda c: {("in", c.parent), ("tag", c.base)})


def _one_length_each(a: Sequence[Song], b: Sequence[Song]) -> bool:
    """The songs of two lists have the same lengths, place by place: one
    tagger cut their names short ("FFWF")."""
    return len(a) == len(b) >= 4 and all(
        x.seconds and y.seconds and abs(x.seconds - y.seconds) <= _LENGTH_FIT_S for x, y in zip(a, b))


def _is_song(x: Song, s: Song) -> bool:
    """A release's song is a copy's, as `_Weights.cover` counts them."""
    return bool(x.recording and x.recording == s.recording or x.title and x.title == s.title
                or (x.disc, x.number) == (s.disc, s.number) and x.seconds and s.seconds
                and abs(x.seconds - s.seconds) <= _LENGTH_FIT_S)


def _run(theirs: Sequence[Song], discs: Sequence[Copy]) -> int:
    """How many of a release's songs stand in its order in one copy, the
    folders of whose discs are `discs`: the longest run, whatever lies between
    them. A song whose file has no number stands nowhere."""
    discs = sorted(discs, key=lambda c: (_number(c.folder_disc) or 0, c.folder, c.id))
    places = [((n, s.disc, s.number), s) for n, c in enumerate(discs) for s in c.songs if s.number is not None]
    ends: List[Tuple[int, int, int]] = []       # the first place a run of each length can end at
    for x in sorted((x for x in theirs if x.number is not None), key=lambda x: (x.disc, x.number)):
        for place in sorted({at for at, s in places if _is_song(x, s)}, reverse=True):
            i = bisect_left(ends, place)
            ends[i:i + 1] = [place]
    return len(ends)


def _in_order(copies: Iterable[Copy]) -> List[Song]:
    return [s for c in sorted(copies, key=lambda c: (c.folder, c.id))
            for s in sorted(c.songs, key=lambda s: (s.disc, s.number or 0))]


def _one_edition(a: _Copies, b: _Copies) -> bool:
    return (a.tracks == b.tracks or len(a.tags) == 1 and a.tags == b.tags or _alike(a, b) >= _WHOLE
            or _one_length_each(_in_order(a.copies), _in_order(b.copies)))


def _one_album(a: Sequence[Copy], b: Sequence[Copy]) -> float:
    """How far the copies of one key are one album, where no group says it:
    wholly by one tag, else as their songs are one list. "Kitchen Tapes
    (Deluxe Edition)" may be another evening."""
    if any(normalize(x.tag) == normalize(y.tag) for x in a for y in b):
        return 1.0
    return _alike(_Copies(a), _Copies(b))


def _editions(copies: Sequence[Copy], group: Group, artist: str) -> List[_Copies]:
    """The copies of a group as its editions, by the owner's tags and songs:
    MusicBrainz's word on the discs of a set comes after (_by_medium)."""
    found = [_Copies(c for s in part for c in s.copies)
             for part in _joined([_Copies(s) for s in _discs(copies)], _one_edition)]
    if len(found) < 2:
        return found

    def numbered(e: _Copies) -> Set[str]:
        """The discs of an edition whose tags are the title and a disc's number"""
        discs = {_unmarked(c.tag).disc for c in e.copies}
        return set() if "" in discs or any(_words(c.tag, group.name, artist) for c in e.copies) else discs
    discs = {e.ids: numbered(e) for e in found}
    return [_Copies(c for e in part for c in e.copies) for part in _joined(
        found, lambda a, b: bool(discs[a.ids] and discs[b.ids]) and discs[a.ids].isdisjoint(discs[b.ids])
        and a.titles.isdisjoint(b.titles))]


class _Weights:
    """What MusicBrainz's releases say of an artist's copies, each asked once.
    `leaned_on` names the releases the answers rest on: on a node with no dump
    they are MusicBrainz's to confirm (`run`). Asked of the database:
    `elsewhere`, whether these recordings are a release of another group;
    `version`, whether titles name a version the group has none of;
    `titled`, the artist's other groups a title may be of. `whole`: a group's
    releases are all here. A slice holds some of them and never says which, so
    a song it lacks may be on another."""

    def __init__(self, groups: Dict[str, Group], elsewhere: Callable[[Sequence[str], int, str], bool],
                 version: Callable[[List[str], str], bool], titled: Callable[[Set[str], str], Dict[str, Group]],
                 whole: bool = True):
        self.groups, self._elsewhere, self._version, self._titled = groups, elsewhere, version, titled
        self.whole = whole
        self.leaned_on: Set[Tuple[str, str]] = set()
        self.sure: Set[Tuple[str, str]] = set()
        self._cover: Dict[tuple, Optional[float]] = {}
        self._best: Dict[tuple, Optional[Tuple[Release, Optional[int]]]] = {}
        self._mediums: Dict[Tuple[Copy, str], Dict[str, Dict[int, int]]] = {}

    def forget(self) -> None:
        for said in (self._cover, self._best, self._mediums):
            said.clear()

    def cover(self, copies: Sequence[Copy], group: str, slots: Tuple[Song, ...] = ()) -> Optional[float]:
        """The share of the copies' songs one release of the group holds, by
        recording or title, or by place and length, whichever is more. None
        where MusicBrainz's titles are not the copies' and it knows no length:
        that says nothing."""
        key = (tuple(sorted(c.id for c in copies)), group)
        if key not in self._cover:
            rels = [r for r in self.groups[group].releases if r.songs] + ([Release("", "", slots)] if slots else [])
            songs = [(s, s.disc if s.disc != 1 or not c.folder_disc else c.folder_disc) for c in copies for s in c.songs]
            best, timed = 0.0, False
            for r in rels:
                named = sum(s.recording in r.recordings or s.title in r.titles for s, _d in songs)
                timed = timed or any(r.places.values())
                there = sum(bool(s.seconds and r.places.get((s.disc, s.number)))
                            and abs(r.places[s.disc, s.number] - s.seconds) <= _LENGTH_FIT_S for s, _d in songs)
                best = max(best, named / len(songs), there / len(songs) if len(songs) > 1 else 0)
            self._cover[key] = best if best >= _HALF or timed else None
        return self._cover[key]

    def is_not(self, copies: Sequence[Copy], group: str, slots: Tuple[Song, ...] = ()) -> bool:
        cover = self.cover(copies, group, slots)
        return cover is not None and cover < _HALF

    def called_so(self, copies: Sequence[Copy], group: str) -> bool:
        """A tag of the copies is what MusicBrainz calls the group or a release
        of it, or one goes on where the other ends, the artist's name and a
        shop's or a disc's mark aside. Copies with no tag are called nothing
        else."""
        names = {n for n in (self.groups[group].name, *(r.name for r in self.groups[group].releases)) if n}
        keys = {release_match_key(n) for n in names}
        said = {(c.tag, c.credit or "") for c in copies if c.tag}
        return not said or any(
            release_match_key(f"{credit} {tag}") in keys
            or any(names_edition(x, n) or names_edition(n, x) for x in {tag, _own_name(tag, credit)} for n in names)
            for tag, credit in said)

    def stands_whole(self, copies: Sequence[Copy], group: str) -> bool:
        """A release of the group is there from its first song to its last, and
        what is beside it are bonus songs or a folder of extras: every song of
        it on the copies, half of theirs at least, and four of five of them one
        after another in one copy, as on the release. A larger best-of has a
        small one's songs too, in an order of its own; and any has the two of
        a single. Files with no number say no order."""
        songs = [s for c in copies for s in c.songs]
        return any(
            len(r.songs) > 2 and sum(any(_is_song(x, s) for x in r.songs) for s in songs) >= _HALF * len(songs)
            and all(any(_is_song(x, s) for s in songs) for x in r.songs)
            and any(_run(r.songs, c) >= _WHOLE * len(r.songs) for c in _discs(copies))
            for r in self.groups[group].releases)

    def of_another_name(self, copies: Sequence[Copy], group: str, slots: Tuple[Song, ...] = ()) -> bool:
        """The files call it otherwise than MusicBrainz calls the group, and no
        release of the group has four of every five of its songs or stands
        whole in it: the group may not name it. "The Legendary Oak Assembly"
        with seven of its fourteen songs on "Oak Assembly" is another record."""
        cover = self.cover(copies, group, slots) if self.whole else None
        return (cover is not None and cover < _WHOLE and not self.called_so(copies, group)
                and not self.stands_whole(copies, group))

    def of_another_title(self, copies: Sequence[Copy], group: str) -> bool:
        """What a tag of the copies says is the title of another of the
        artist's groups, which has more of their songs, half at least."""
        name = self.groups[group].name
        said = {words for c in copies for words in (_bare(c.tag), _words(c.tag, name, c.credit)) if words}
        others = self._titled(said, group) if said else {}
        there = max((_Weights(others, self._elsewhere, self._version, self._titled).cover(copies, g) or 0
                     for g in others), default=0)
        return there >= _HALF and there > (self.cover(copies, group) or 0)

    def is_edition(self, copies: Sequence[Copy], group: str) -> bool:
        """A tag of the copies says which edition of the group they are,
        though its songs be MusicBrainz's to list yet."""
        name = self.groups[group].name
        return (any(names_edition(c.tag, name) and _words(c.tag, name, c.credit) for c in copies)
                and not self._version([c.tag for c in copies], group) and not self.of_another_title(copies, group))

    def leave(self, copies: Sequence[Copy], group: str, slots: Tuple[Song, ...] = (), weighed: bool = False) -> bool:
        """The copies' songs are not the group's, and their tags do not say
        otherwise: what is_of_the_group would not bring back. What a tier
        weighed has its verdict, but where another group has it by its title."""
        return self.is_not(copies, group, slots) and (
            self.of_another_title(copies, group) if weighed else not self.is_edition(copies, group))

    def best(self, held: _Held, group: str, key: tuple) -> Optional[Tuple[Release, Optional[int]]]:
        """The release the songs fit best, half at least. Of equal ones the
        plainest named, then by MBID, with the first year of them all."""
        if (key, group) not in self._best:
            rels = self.groups[group].releases
            fit = {r.mbid: (_jaccard(held.recordings, r.recordings) if held.stamped else
                            _jaccard(held.titles, r.titles)) for r in rels}
            top = max(fit.values(), default=0)
            equal = sorted((r for r in rels if fit[r.mbid] == top), key=lambda r: (len(r.name), r.mbid))
            self._best[key, group] = None if top < _HALF else (
                equal[0], min((r.year for r in equal if r.year), default=None))
        return self._best[key, group]

    def best_of(self, edition: _Copies, group: str) -> Optional[Tuple[Release, Optional[int]]]:
        """The release an edition is: for a set of discs the one that holds
        them all, else the earliest its copies are."""
        whole = self.best(edition, group, edition.ids)
        if len(edition.copies) > 1 and sum(len(c.tracks) for c in edition.copies) == len(edition.tracks) and whole:
            return whole
        each = [b for b in (self.best(c, group, (c.id,)) for c in edition.copies) if b]
        return min(each, key=lambda b: (b[1] or 9999, b[0].mbid)) if each else whole

    def mediums(self, copy: Copy, group: str) -> Dict[str, Dict[int, int]]:
        """{release of several discs: {a disc of the copy: which it is there}},
        where each disc of the copy is one whole disc of the release, and no
        other's."""
        if (copy, group) not in self._mediums:
            mine: Dict[int, Dict[Optional[int], Song]] = defaultdict(dict)
            for s in copy.songs:
                mine[s.disc][s.number] = s
            out = {}
            for r in self.groups[group].releases:
                if len(r.mediums) < 2:
                    continue
                on = {disc: _whole_disc(songs, r.mediums) for disc, songs in mine.items()}
                if all(len(x) == 1 for x in on.values()) and len(set().union(*on.values())) == len(on):
                    out[r.mbid] = {disc: medium for disc, (medium,) in on.items()}
            self._mediums[copy, group] = out
        return self._mediums[copy, group]

    def of_another_group(self, edition: _Copies, group: str) -> bool:
        """Another group has a release of these recordings: a record of its own."""
        if not edition.recordings:
            return False
        places = {(c.id, s.disc, s.number, s.title) for c in edition.copies for s in c.songs}
        return self._elsewhere(sorted(edition.recordings), max(len(edition.recordings), len(places)), group)


def _whole_disc(mine: Dict[Optional[int], Song], mediums: Dict[int, Dict[Optional[int], Song]]) -> Set[int]:
    """The mediums a disc of a copy is the whole of, the fullest: by
    recording, title, or place and length."""
    hits = []
    for medium, theirs in mediums.items():
        recordings, titles = ({s.recording for s in theirs.values()}, {s.title for s in theirs.values()} - {""})
        n = sum(s.recording in recordings or s.title in titles
                or bool(number in theirs and theirs[number].seconds)
                and abs(theirs[number].seconds - s.seconds) <= _LENGTH_FIT_S for number, s in mine.items())
        if n >= _WHOLE * max(len(mine), len(theirs)):
            hits.append((n, medium))
    return {medium for n, medium in hits if n == max(hits)[0]}


def _one_recording(a: Song, b: Song) -> bool:
    """… unless their lengths say no: a concert's songs come bound to the
    album's recordings where their titles alone were read."""
    return bool(a.recording and a.recording == b.recording
                and (not a.seconds or not b.seconds or abs(a.seconds - b.seconds) <= _LENGTH_FIT_S))


def _one_take(a: Song, b: Song) -> bool:
    """One recording, or one title of one length: a concert's take of a song
    is another."""
    return _one_recording(a, b) or bool(a.title and a.title == b.title and a.seconds and b.seconds
                                        and abs(a.seconds - b.seconds) <= _LENGTH_FIT_S)


def _by_medium(editions: List[_Copies], group: str, weights: _Weights) -> List[_Copies]:
    """Editions that are different discs of one release and share no take of a
    song are one set: MusicBrainz says so where no tag does. Not a disc it has
    as a record of its own, nor a few discs of a big box: such a card would
    promise what is not here, and a disc of it is found by its name no more."""
    if len(editions) < 2:
        return editions
    on: List[Dict[str, Set[int]]] = []
    for e in editions:
        mediums: Dict[str, Set[int]] = defaultdict(set)
        said: Counter = Counter()
        for c in e.copies:
            for release, discs in weights.mediums(c, group).items():
                mediums[release] |= set(discs.values())
                said[release] += 1
        on.append({r: discs for r, discs in mediums.items() if 2 * said[r] >= len(e.copies)})
    size = {r.mbid: len(r.mediums) for r in weights.groups[group].releases}
    left = set(range(len(editions)))
    for i in sorted(left):
        beside = any(j != i and on[i].keys() & on[j].keys() for j in left)
        if beside and weights.of_another_group(editions[i], group):
            left.discard(i)

    def apart(i: int, j: int, release: str) -> bool:
        return bool(on[i][release] & on[j][release]
                    or any(_one_take(a, b) for a in editions[i].songs for b in editions[j].songs))
    sets = []
    while True:
        found = []
        for release in {r for i in left for r in on[i]}:
            at = [i for i in sorted(left) if release in on[i]]
            at = [i for i in at if not any(j != i and apart(i, j, release) for j in at)]
            if len(at) > 1:
                found.append((-len(at), size[release], release, at))
        if not found:
            break
        _n, discs, release, at = min(found)
        left -= set(at)
        weights.leaned_on.add((group, release))
        if 2 * len(set().union(*(on[i][release] for i in at))) >= discs:
            sets.append(at)
    joined = {i for at in sets for i in at}
    return ([_Copies(c for i in at for c in editions[i].copies) for at in sets]
            + [e for i, e in enumerate(editions) if i not in joined])


_WORDS = dict(one=1, two=2, three=3, four=4, five=5, six=6, seven=7, eight=8, nine=9, ten=10)
_ROMAN = dict(i=1, v=5, x=10, l=50)
_ROMAN_RE = re.compile(r"(?=.)(xl|l?x{0,3})(ix|iv|v?i{0,3})")      # "dvd" is none
_DISCS_MAX = 999            # "CD 2011" is a year


def _number(mark: Optional[str]) -> Optional[int]:
    if not mark:
        return None
    if mark.isdigit():
        n = int(mark)
    elif mark in _WORDS:
        n = _WORDS[mark]
    elif _ROMAN_RE.fullmatch(mark):
        worth = [_ROMAN[c] for c in mark]
        n = sum(-w if w < max(worth[i:]) else w for i, w in enumerate(worth))
    else:
        return None
    return n if 0 < n <= _DISCS_MAX else None


class _Disc(_Held):
    """The songs of a copy that lie on one disc by its files' own numbers."""

    def __init__(self, copy: Copy, number: int):
        super().__init__(s for s in copy.songs if s.disc == number)
        self.copy, self.number = copy, number
        self.key = (copy, number)
        self.mark = _unmarked(copy.tag).disc
        self.medium: Optional[int] = None       # on MusicBrainz's release of the set

    def shares(self, other: "_Disc", one: Callable[[Song, Song], bool]) -> float:
        """The share of the smaller one's songs that are the other's too."""
        few, more = sorted((self.songs, other.songs), key=len)
        return sum(any(one(a, b) for b in more) for a in few) / len(few)


def _told(tag: Optional[str], own: int) -> Optional[int]:
    """The disc that files say by themselves: their album tag's mark, else
    their own number where it is not every file's."""
    return _number(_unmarked(tag or "").disc) or (own if own > 1 else None)


def in_its_place(gone: Song, here: Dict[Optional[int], Song], went: Optional[float] = None) -> bool:
    """Of `gone`, a file that is not here (`went`: since when, where its whole
    copy is away): the same one is among `here`, a disc's files by their
    numbers, its tags put right and it or its folder renamed: one at its
    number with its length, that came no earlier than it went."""
    its = here.get(gone.number)
    since = went or gone.gone
    return bool(its and since and gone.seconds and abs((its.seconds or 0) - gone.seconds) <= _LENGTH_FIT_S
                and (its.came or 0) >= since)


def _in_their_place(gone: Sequence[Song], its: Sequence[Song], went: Optional[float] = None) -> bool:
    """Of `gone`, a disc with no file here: `its` files are the same ones
    (in_its_place), every one of it. A disc that is away while another is here
    lay beside it once, and keeps its number."""
    here = {s.number: s for s in its if s.gone is None}
    return bool(here) and all(in_its_place(s, here, went) for s in gone)


def _one_disc(a: _Disc, b: _Disc) -> bool:
    """Two rips of one disc: the same recordings, or the same titles where
    nothing says otherwise. The folders' numbers, the tags' and MusicBrainz's
    mediums do; and beside a DVD, or a disc its folder sets apart, the lengths
    are asked too: a concert has the same titles on each of its discs. A copy
    whose files are gone, too, and one that came in its place."""
    if a.copy.id == b.copy.id:
        return False
    if a.shares(b, _one_recording) >= _WHOLE or _one_length_each(
            *(sorted(d.songs, key=lambda s: s.number or 0) for d in (a, b))):
        return True
    if any(x and y and x != y for x, y in ((a.copy.folder_disc, b.copy.folder_disc), (a.mark, b.mark),
                                           (a.medium, b.medium))):
        return False
    if len({_told(d.copy.tag, d.number) for d in (a, b)} - {None}) < 2 and any(
            y.copy.away is None and _in_their_place(x.songs, y.songs, x.copy.away) for x, y in ((a, b), (b, a))):
        return True
    if _discs_of_one(a.copy, b.copy) or (a.mark == "dvd") != (b.mark == "dvd"):
        return a.shares(b, _one_take) >= _WHOLE
    return a.shares(b, lambda x, y: bool(x.title and x.title == y.title) or _one_take(x, y)) >= _HALF


def _with_the_whole(discs: List[List[_Disc]]) -> List[List[_Disc]]:
    """A rip of a whole set as one disc is, by its recordings, two of them at
    least: no disc beside them, and they none beside it. A vinyl's lengths are
    not the CD's; between a DVD and a CD they are asked, for the canon gives
    the songs of a concert's film the recordings of its album."""
    def within(d: _Disc, whole: _Disc) -> bool:
        one = _one_take if (d.mark == "dvd") != (whole.mark == "dvd") else (
            lambda a, b: bool(a.recording and a.recording == b.recording) or _one_take(a, b))
        return d.copy.id != whole.copy.id and len(d.songs) < len(whole.songs) and d.shares(whole, one) >= _WHOLE
    for whole in [d for disc in discs for d in disc]:
        its = [disc for disc in discs if any(within(d, whole) for d in disc)]
        if len(its) > 1:
            its += [disc for disc in discs if whole in disc and disc not in its]
            discs = [disc for disc in discs if disc not in its] + [[d for disc in its for d in disc]]
    return discs


def _most_said(numbers: Iterable[Optional[int]]) -> Optional[int]:
    said = Counter(n for n in numbers if n)
    return min(said, key=lambda n: (-said[n], n), default=None)


def disc_numbers(copies: Sequence[Copy], group: Optional[str],
                 weights: _Weights) -> Dict[Tuple[Copy, int], Optional[int]]:
    """Which disc of their album the files are on, {(a copy's part, their own
    number): the disc}; None for them all where their own numbers say it. Two
    rips of one disc have one number. The files' own numbers stand where no
    two discs have the same; else MusicBrainz's mediums, on the release most
    of them are discs of, else the folders, else the tags, where the sides of
    one folder's record are its disc. What none of them tells apart keeps the
    number its files have where that is free, a set in one copy before a disc
    by itself, and is counted on where not, a mark that is no number ("DVD")
    last."""
    parts = [p for c in copies for p in c.parts]
    mine = [_Disc(p, n) for p in parts for n in sorted(p.discs)]
    as_the_files_say: Dict[Tuple[Copy, int], Optional[int]] = {d.key: None for d in mine}
    if len(mine) < 2:
        return as_the_files_say
    if group in weights.groups:
        on = {p: weights.mediums(p, group) for p in parts}
        said = Counter(r for mediums in on.values() for r in mediums)
        release = min(said, key=lambda r: (-said[r], r), default=None)
        for d in mine:
            d.medium = on[d.copy].get(release, {}).get(d.number)
    discs = _joined(mine, _one_disc)
    if any(len({d.copy.id for d in disc}) < len(disc) for disc in discs):
        return as_the_files_say
    discs = _with_the_whole(discs)
    if len(discs) < 2:
        return as_the_files_say
    # A song on two copies' discs is one track, and a list has a track once on
    # each disc this says; one copy's own are told apart (tracks.occurrence)
    places: Dict[str, Set[Tuple[int, int]]] = defaultdict(set)
    for i, disc in enumerate(discs):
        for d in disc:
            for title in d.titles:
                places[title].add((i, d.copy.id))
    twice = any(i != j and c != e for at in places.values() for i, c in at for j, e in at)

    def by_files(disc: List[_Disc]) -> Optional[int]:
        whole = [d.number for d in disc if len(d.copy.discs) > 1]       # a copy of several numbers them itself
        return _most_said(whole or [d.number for d in disc])
    sources = [by_files, lambda disc: _most_said(d.medium for d in disc),
               lambda disc: _most_said(_number(d.copy.folder_disc) for d in disc),
               lambda disc: _most_said(_number(d.mark) for d in disc)]
    held = [{d.copy for d in disc} for disc in discs]

    def apart(numbers: Dict[int, Optional[int]], told: Dict[int, int]) -> Dict[int, int]:
        """The numbers no disc of another copy has, nor of another tag in its
        folder: the sides of one folder's record are that folder's disc, one
        after the other."""
        every = {**told, **numbers}
        return {i: n for i, n in numbers.items() if n and not any(
            m == n and held[i].isdisjoint(held[j]) for j, m in every.items() if j != i)}
    told: Dict[int, int] = {}
    for source in sources:
        told = apart({i: source(disc) for i, disc in enumerate(discs)}, {})
        if len(told) == len(discs):
            break
    else:
        told = {}
        for source in sources[1:]:
            told.update(apart({i: source(disc) for i, disc in enumerate(discs) if i not in told}, told))
        if not told and not any(d.mark for d in mine) and not twice:
            return as_the_files_say
        rest = sorted(set(range(len(discs))) - told.keys(), key=lambda i: min(
            (bool(d.mark and _number(d.mark) is None), len(d.copy.discs) == 1, d.number, d.copy.folder, d.copy.tag,
             d.copy.id) for d in discs[i]))
        for i in rest:
            n = by_files(discs[i])
            if n not in told.values():
                told[i] = n
        for i in rest:
            told.setdefault(i, max(told.values()) + 1)
    out = {d.key: told[i] for i, disc in enumerate(discs) for d in disc}
    return out if twice or any(out[d.key] != d.number for d in mine) else as_the_files_say


def _with_the_gone(copies: Sequence[Copy], numbers: Dict[Tuple[Copy, int], Optional[int]]) -> Tuple[
        Dict[Tuple[Copy, int], Optional[int]], Dict[Tuple[Copy, Gone], Optional[int]]]:
    """(disc_numbers', the same of the gone discs): each is where the one in
    its place is. A number is said of every file of a card or of none, so
    where it is said of none and a gone one's own is another, it is said of
    all, unless a song would be on two discs by it."""
    at = {(c, g): (next((p for p in c.parts if p.part == g.by_tag), c), g.by_own) for c in copies for g in c.gone}
    if any(g.own != own for (_c, g), (_p, own) in at.items()) and all(n is None for n in numbers.values()):
        own_of: Dict[Optional[str], Set[int]] = defaultdict(set)
        for c in copies:
            for s in c.songs:
                own_of[s.track].add(s.disc)
        if all(len(own) == 1 for own in own_of.values()):
            numbers = {(part, own): own for part, own in numbers}
    return numbers, {k: numbers[disc] for k, disc in at.items()}


# ── whose the title is, and what the others are called ───────────────────────

def _in_common(tags: Iterable[str]) -> str:
    """The words the tags all begin with."""
    said = [t.split() for t in sorted(tags)]
    n = 0
    while all(len(words) > n for words in said) and len({normalize(words[n]) for words in said}) == 1:
        n += 1
    return " ".join(said[0][:n]).rstrip(_EDGES + "([")


def _tag_of(copies: Sequence[Copy], weights: _Weights, group: Optional[Group] = None) -> str:
    """What the copies' tags call their album: the one tag, what the tags of
    its discs share, or the words they all begin with where those name the
    album; else the first disc's tag."""
    copies = [c for c in copies if c.tag]
    tags = {c.tag for c in copies}
    if len(tags) < 2:
        return next(iter(tags), "")
    shared, common = shared_title(tags), _in_common(tags)
    if shared:
        return shared
    if names_edition(common, group.name) if group else normalize(common) in map(normalize, tags):
        return common
    numbers = disc_numbers(copies, group.mbid if group else None, weights)
    first = min((disc or own, part.folder, part.id) for (part, own), disc in numbers.items())
    return next(c.tag for c in copies if c.id == first[-1])


@dataclass(eq=False)
class _Named:
    """An edition on its way to a name."""
    held: _Copies
    of_release: Optional[str] = None            # the words of its release's title
    of_tag: Optional[str] = None
    mark: Optional[str] = None
    release: Optional[Release] = None
    year: Optional[int] = None
    plain: Optional[int] = None                 # how good a claim to the plain title; None for none
    claim: tuple = ()                           # its place among them, where somebody must have it
    order: tuple = ()
    exact: bool = False                         # its tag is the title, letter for letter as names are compared
    card: Optional[Card] = None


@dataclass(eq=False)
class _Record:
    """A record and its editions: `lead` is the one called by the title alone."""
    rank: tuple
    title: str
    editions: List[_Named]
    lead: Optional[_Named] = None
    group: Optional[Group] = None
    year: Optional[int] = None


def _record_of(group: Group, editions: List[_Copies], artist: str, weights: _Weights) -> _Record:
    named = []
    for e in editions:
        tag = _tag_of(e.copies, weights, group)
        found = weights.best_of(e, group.mbid)
        release, year = found or (None, None)
        if release and len(editions) > 1:
            weights.leaned_on.add((group.mbid, release.mbid))
        words, mark = _words(tag, group.name, artist), _mark(tag)
        common = sum(_jaccard(e.titles, r.titles) >= _WHOLE for r in group.releases)
        order = (-common, -len(e.tracks), "|".join(sorted(e.titles)), min(e.tracks))
        spelt = 0 if normalize(_bare(tag)) == normalize(group.name) else 1
        of_release = _flat(simplify_edition_name(release.name, group.name)) if release else None
        named.append(_Named(
            e, of_release, words, mark, release, year or min((c.year for c in e.copies if c.year), default=None),
            plain=((2 if mark else spelt) if _is_title(tag, group.name) and not words
                   else 3 if not words and not of_release else None),
            claim=(3 if words else 2 if mark else spelt,) + order, order=order,
            exact=normalize(tag) == normalize(group.name)))
    # words two of his editions share tell nothing apart
    said = Counter(normalize(x.of_release) for x in named if x.of_release)
    for x in named:
        if x.of_release and x.of_tag and said[normalize(x.of_release)] > 1:
            x.of_release = None
    named.sort(key=lambda x: (9 if x.plain is None else x.plain, bool(x.of_tag and x.mark)) + x.order)
    if group.known or len(named) == 1:
        # Known elsewhere by the title's id, it would stand beside his
        # editions as a record he lacks
        lead = min(named, key=lambda x: x.claim)
        named.sort(key=lambda x: x.claim)
    else:
        lead = named[0] if named[0].plain is not None else None
    return _Record((0, *group.rank), group.name, named, lead, group, group.year)


def _given_title(title: str, tag: str) -> str:
    """The name an album MusicBrainz does not know goes by: its card's, less
    what this rule once put after its tag's."""
    m = re.fullmatch(re.escape(tag) + r" \((?:Alt(?: \d+)?|\d{4})\)", title) if tag else None
    return tag if m else title


def deal(cards: Sequence[Card], copies: Dict[str, Sequence[Copy]], weights: _Weights, artist: str,
         taken: Iterable[str] = ()) -> List[Edition]:
    """The cards of one artist as they should be: every copy on one, each with
    its name. `copies` are each card's; `taken` are titles that are not to be
    had. The order of nothing here is an input."""
    by_id = {c.id: c for c in cards}
    held = {c.id: sorted(copies.get(c.id, ()), key=lambda v: (v.tag, v.folder, v.id)) for c in cards}
    fixed = [c for c in cards if c.stays and held[c.id]]
    asked = [c for c in cards if not c.stays and held[c.id]]
    grouped = {c.id: c.group for c in asked if c.group in weights.groups}
    of_group: Dict[str, List[Copy]] = defaultdict(list)
    alone: List[Tuple[Optional[Card], List[Copy]]] = []
    settled: Set[int] = set()

    # A set of discs is asked as a whole: one disc alone may fit another record
    for discs in _discs([v for c in asked for v in held[c.id]]):
        if len({grouped.get(v.album) for v in discs}) > 1:
            discs = [v for v in discs if v.album not in grouped or not any(
                _jaccard(v.titles, r.titles) >= _WHOLE for r in weights.groups[grouped[v.album]].releases)]
        said = {grouped[v.album] for v in discs if v.album in grouped}
        if not said or len({v.album for v in discs}) < 2 or len({grouped.get(v.album) for v in discs}) < 2:
            continue
        cover = {g: weights.cover(discs, g) for g in said}
        best = min(said, key=lambda g: (-(cover[g] or 0), not _is_title(_tag_of(discs, weights, weights.groups[g]),
                                                                       weights.groups[g].name),
                                        weights.groups[g].rank))
        if cover[best] is None:
            continue
        settled |= {v.id for v in discs}
        if cover[best] >= _HALF:
            of_group[best] += discs
        else:
            alone.append((None, discs))
    for c in asked:
        mine = [v for v in held[c.id] if v.id not in settled]
        if not mine:
            continue
        if c.id not in grouped:
            alone.append((c, mine))
        elif c.refuted or weights.leave(mine, c.group, c.slots, c.weighed):
            alone.append((None, mine))
        else:
            of_group[c.group] += mine

    records = []
    for g, mine in of_group.items():
        group = weights.groups[g]
        editions = _by_medium(_editions(mine, group, artist), g, weights)
        several = len(editions) > 1
        for e in list(editions):
            its = [by_id[a] for a in sorted({v.album for v in e.copies})]
            # a card a tier weighed by itself has its verdict; what lies
            # beside another edition on one has none
            by_itself = all(c.weighed and {x.id for x in held[c.id]} <= set(e.ids) for c in its)
            slots = next((c.slots for c in its if c.slots), ())
            if (several and weights.leave(e.copies, g, slots,
                                          by_itself or bool(_mark(_tag_of(e.copies, weights, group))))
                    or not any(c.placed for c in its) and weights.of_another_name(e.copies, g, slots)):
                editions.remove(e)
                alone.append((None, e.copies))
        if editions:
            records.append(_record_of(group, editions, artist, weights))

    # What leaves a group is, by its tag and its songs, an album like any other
    # of that tag. Two cards of one title and one tag are one album under two
    # spellings of its artist: an id is made of a title and an artist
    apart: List[Tuple[Optional[Card], List[Copy]]] = []
    called: Dict[Tuple[str, str], List[Copy]] = {}
    of_tag: Dict[Tuple[str, str], List[List[Copy]]] = defaultdict(list)
    for card, mine in sorted(alone, key=lambda x: (x[0] is None, min(v.id for v in x[1]))):
        keys = sorted({v.key for v in mine if v.key[0]})
        if card is None:
            home = max((h for k in keys for h in of_tag[k]), key=lambda h: _one_album(mine, h), default=None)
            home = home if home and _one_album(mine, home) >= _HALF else None
        else:
            title = normalize(card.title)
            home = next((called[key, title] for key, _credit in keys if (key, title) in called), None)
        if home is None:
            home = []
            apart.append((card, home))
        home += mine
        for k in keys:
            if not any(h is home for h in of_tag[k]):
                of_tag[k].append(home)
            if card is not None:
                called.setdefault((k[0], title), home)
    for card, mine in apart:
        tag = _tag_of(mine, weights)[:TITLE_MAX]
        title = _given_title(card.title, tag) if card else tag or by_id[mine[0].album].title
        x = _Named(_Copies(mine), exact=normalize(tag) == normalize(title), card=card)
        records.append(_Record((1, 0, 0, min(x.held.tracks)), title, [x], x,
                               year=min((v.year for v in mine if v.year), default=None)))
    return _name(records, fixed, held, set(taken))


def _name(records: List[_Record], fixed: List[Card], held: Dict[str, List[Copy]], taken: Set[str]) -> List[Edition]:
    """Every record's title first, then what the other editions are called:
    each the first name nobody has."""
    # The one edition he has of a record is called as the record, but where its
    # tag says more and another record's tag is that title ("Mosh (Remixes)"
    # beside "Mosh")
    exact = {normalize(r.title) for r in records if r.lead and r.lead.exact}
    records.sort(key=lambda r: (bool(r.lead and r.lead.of_tag and normalize(r.title) in exact
                                     and not (r.group and r.group.known)), r.rank))
    used = {normalize(t) for t in taken} | {normalize(c.title) for c in fixed}
    out = [Edition(held[c.id], c.title, "stays", c.group, card=c) for c in fixed]
    first: Dict[str, _Record] = {}

    def called(title: str, rungs: List[Tuple[str, Optional[str]]]) -> Tuple[str, str, Optional[str]]:
        for why, words in rungs:
            if words is None:
                continue
            name = f"{title} ({words})" if words else title
            if normalize(name) not in used and len(name) <= TITLE_MAX:
                used.add(normalize(name))
                return name, why, words or None
        n = 1
        while True:
            words = "Alt" if n == 1 else f"Alt {n}"
            name = f"{title[:TITLE_MAX - 12]} ({words})"
            if normalize(name) not in used:
                used.add(normalize(name))
                return name, "alt", words
            n += 1

    for leads in (True, False):
        for r in records:
            title = normalize(r.title)
            for x in r.editions:
                if (x is r.lead) != leads:
                    continue
                before = first.get(title)
                if leads:
                    first.setdefault(title, r)
                # what tells a second record of the title from the first
                comment = kind = year = None
                if before is not None and (leads or r.lead is None):
                    if r.group:
                        comment = _flat(r.group.comment)
                        kind = r.group.kind if r.group.kind in ("Single", "EP") else None
                        kind = kind if not before.group or kind != before.group.kind else None
                    year = str(r.year) if r.year and r.year != before.year else None
                beside = (r.lead.year if r.lead else None) if not leads else before.year if before else None
                own = [("release", x.of_release), ("tag", x.of_tag),
                       ("mark", f"{x.of_tag}, {x.mark}" if x.of_tag and x.mark else x.mark)]
                other = [("kind", kind), ("year of the record", year)]
                name, why, words = called(r.title, (
                    [("plain", ""), ("comment", comment)] + own + other if leads
                    else own + [("comment", comment)] + other)
                    + [("year", str(x.year) if x.year and x.year != beside else None)])
                out.append(Edition(x.held.copies, name, why,
                                   r.group.mbid if r.group else x.card.group if x.card else None,
                                   None if r.group is None else words, x.release, len(r.editions) > 1, card=x.card))
    return out


# ── reading ──────────────────────────────────────────────────────────────────

# The artist an album's id is made with: the first of its primaries by id
_BY_ARTIST = """(SELECT aa.artist_id FROM album_artists aa
                  WHERE aa.album_id = al.id AND aa.role = 'primary' ORDER BY aa.artist_id LIMIT 1)"""

# Its id is known elsewhere: another node gave the row, or the seed picked it
_GIVEN_SQL = (f"({AUTHORED_ELSEWHERE.format(a='al')}"
              " OR EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id))")

_CARDS_SQL = f"""
    SELECT al.id::text AS id, al.title, al.musicbrainz_id::text AS grp, al.mb_match_confidence::text AS tier,
           ar.id::text AS artist, ar.name AS credit,
           {_GIVEN_SQL} AS given
      FROM albums al JOIN artists ar ON ar.id = {_BY_ARTIST}
     WHERE NOT al.loose AND ar.id = ANY(CAST(:artists AS uuid[]))
       AND EXISTS (SELECT 1 FROM album_variants v JOIN owned_files f ON f.album_variant_id = v.id
                    WHERE v.album_id = al.id)
     ORDER BY al.id"""

_COPIES_SQL = """
    SELECT av.id, av.album_id::text AS album, av.raw_title AS tag, av.raw_artist AS credit, av.directory_path AS folder,
           av.edition, av.release_mbid::text AS release, av.positional_bound IS TRUE AS bound,
           f.raw_album AS part, extract(epoch FROM av.absent_since)::float8 AS away,
           min(substring(f.raw_year FROM '\\d{4}'))::int AS year,
           json_agg(json_build_array(coalesce(f.disc_number, 1), f.track_number, t.title,
                                     round(f.duration_seconds), f.recording_mbid, f.track_id, f.disc,
                                     extract(epoch FROM f.absent_since), extract(epoch FROM f.created_at))) AS songs
      FROM album_variants av
      JOIN (SELECT album_variant_id, track_id, disc, disc_number, track_number, duration_seconds, recording_mbid,
                   raw_album, raw_year, absent_since, created_at FROM media_files
            UNION ALL
            SELECT album_variant_id, track_id, disc, disc_number, track_number, duration_seconds, recording_mbid,
                   raw_album, raw_year, NULL, NULL FROM hqp_library_files) f ON f.album_variant_id = av.id
      JOIN tracks t ON t.id = f.track_id
     WHERE av.album_id = ANY(CAST(:albums AS uuid[]))
     GROUP BY av.id, f.raw_album
     ORDER BY av.id, f.raw_album"""

# MusicBrainz's tracklist on a card whose group nobody weighed: the group came
# with it
_SLOTS_SQL = """
    SELECT s.album_id::text AS album, s.disc, s.position, t.title, s.recording_mbid::text AS recording
      FROM album_tracks s JOIN tracks t ON t.id = s.track_id
     WHERE s.album_id = ANY(CAST(:albums AS uuid[]))"""

_GROUPS_SQL = f"""
    SELECT g.gid::text AS mbid, g.name, g.comment, pt.name AS kind,
           ARRAY(SELECT al.title FROM albums al WHERE al.musicbrainz_id = g.gid AND {_GIVEN_SQL}) AS given
      FROM mb_release_group g LEFT JOIN mb_release_group_primary_type pt ON pt.id = g.type
     WHERE g.gid = ANY(CAST(:groups AS uuid[])) AND g.name <> ''"""

_RELEASES_SQL = """
    SELECT g.gid::text AS grp, r.gid::text AS mbid, r.name,
           (SELECT min(d.date_year) FROM (
                SELECT date_year FROM mb_release_country WHERE release = r.id
                UNION ALL SELECT date_year FROM mb_release_unknown_country WHERE release = r.id) d) AS year,
           (SELECT json_agg(json_build_array(m.position, t.position, t.name, t.length / 1000.0, rec.gid))
              FROM mb_medium m JOIN mb_track t ON t.medium = m.id JOIN mb_recording rec ON rec.id = t.recording
             WHERE m.release = r.id) AS songs
      FROM mb_release_group g JOIN mb_release r ON r.release_group = g.id
     WHERE g.gid = ANY(CAST(:groups AS uuid[]))"""

# Another group's release that is these recordings, four fifths of either
_ELSEWHERE_SQL = """
    WITH mine AS (SELECT id FROM mb_recording WHERE gid = ANY(CAST(:recordings AS uuid[]))),
         on_release AS (SELECT DISTINCT m.release FROM mine JOIN mb_track t ON t.recording = mine.id
                                                            JOIN mb_medium m ON m.id = t.medium)
    SELECT 1 FROM on_release o
      JOIN mb_release r ON r.id = o.release
      JOIN mb_release_group g ON g.id = r.release_group AND g.gid <> CAST(:group AS uuid)
      JOIN mb_medium m ON m.release = r.id
      JOIN mb_track t ON t.medium = m.id
     GROUP BY r.id
    HAVING count(DISTINCT t.recording) FILTER (WHERE t.recording IN (SELECT id FROM mine))
           >= :whole * greatest(:songs, count(*))
     LIMIT 1"""


# The other groups of the artists a group is credited to
_BESIDE_SQL = """
    SELECT DISTINCT o.gid::text AS mbid, o.name
      FROM mb_release_group g JOIN mb_artist_credit_name his ON his.artist_credit = g.artist_credit
      JOIN mb_artist_credit_name any_of ON any_of.artist = his.artist
      JOIN mb_release_group o ON o.artist_credit = any_of.artist_credit AND o.id <> g.id
     WHERE g.gid = CAST(:group AS uuid)"""


def _songs(rows, found: Optional[Dict[str, str]] = None) -> List[Song]:
    songs = [Song(disc, number, _title_key(title), float(seconds or 0), recording, *track)
             for disc, number, title, seconds, recording, *track in rows or ()]
    return [s._replace(recording=found.get(s.track, s.recording)) for s in songs] if found else songs


def _groups(db, mbids: Iterable[str]) -> Dict[str, Group]:
    out = {}
    for part in id_batches(sorted(set(mbids))):
        releases = defaultdict(list)
        for r in db.execute(text(_RELEASES_SQL), {"groups": part}).mappings():
            releases[r["grp"]].append(Release(r["mbid"], r["name"], _songs(r["songs"]), r["year"]))
        for g in db.execute(text(_GROUPS_SQL), {"groups": part}).mappings():
            mine = releases[g["mbid"]]
            out[g["mbid"]] = Group(g["mbid"], g["name"], g["comment"], g["kind"],
                                   min((r.year for r in mine if r.year), default=None), mine,
                                   normalize(g["name"]) in map(normalize, g["given"]))
    return out


def _replaced(discs: Dict[Tuple[Optional[str], int], List[Song]]) -> Dict[tuple, tuple]:
    """Of a folder's discs, {an album tag and their files' own number: their
    songs}: those whose files are all gone, each with the disc whose files are
    in their place."""
    out = {}
    for disc, songs in discs.items():
        by = [other for other, its in discs.items() if len({_told(*disc), _told(*other)} - {None}) < 2
              and _in_their_place(songs, its)]
        by = [other for other in by if _told(*other) and _told(*other) == _told(*disc)] or by
        if len(by) == 1:
            out[disc] = by[0]
    return out


def _without_the_replaced(rows: List[dict]) -> Tuple[List[dict], List[Gone]]:
    """A copy's rows (_COPIES_SQL) less the discs others are in the place of,
    and those: a file that is gone gives an album whose files are here no disc
    and no title."""
    discs: Dict[Tuple[Optional[str], int], List[Song]] = defaultdict(list)
    for r in rows:
        for s in r["songs"]:
            discs[r["part"], s.disc].append(s)
    by = _replaced(discs)
    if not by:
        return rows, []
    left = [{**r, "songs": [s for s in r["songs"] if (r["part"], s.disc) not in by]} for r in rows]
    left = [r for r in left if r["songs"]]
    title = tag_left((rows[0]["tag"] or "").strip(), {(tag or "").strip() for tag, _own in by},
                     {r["part"] for r in left})
    return ([{**r, "tag": title} for r in left],
            [Gone(*disc, frozenset(s.said for s in discs[disc]), *other) for disc, other in by.items()])


def _copies(db, albums: Sequence[str], found: Optional[Dict[str, Dict[str, str]]] = None) -> List[Copy]:
    """The albums' copies, their songs with the recordings `found` for them
    ({album: {track: recording}}) over those they have. Two discs of one folder
    are one copy of an album (_merge_album_variants): where the files of two
    tags have the same places, each tag's are a part of it, and a disc of its
    own."""
    out = []
    for _id, rows in groupby(db.execute(text(_COPIES_SQL), {"albums": albums}).mappings(), key=itemgetter("id")):
        rows, gone = _without_the_replaced(
            [{**r, "songs": _songs(r["songs"], (found or {}).get(r["album"]))} for r in rows])
        parts = [Copy(**r) for r in rows]
        copy = r = parts[0]
        if len(parts) > 1:
            copy = Copy(r.id, r.album, r.tag, r.credit, r.folder, [s for p in parts for s in p.songs],
                        min((p.year for p in parts if p.year), default=None), r.edition, r.release, r.bound,
                        away=r.away)
            at: Dict[tuple, Set[str]] = defaultdict(set)
            for s in copy.songs:
                if s.number is not None:
                    at[s.disc, s.number].add(s.title)
            if any(len(titles) > 1 for titles in at.values()):
                copy.parts = parts
                for p in parts:
                    p.tag = (p.part or p.tag).strip()
        copy.gone = gone
        out.append(copy)
    return out


def _slots(db, albums: Sequence[str]) -> Dict[str, Tuple[Song, ...]]:
    rows = defaultdict(list)
    for s in db.execute(text(_SLOTS_SQL), {"albums": albums}).mappings() if albums else ():
        rows[s["album"]].append((s["disc"], s["position"], s["title"], None, s["recording"]))
    return {album: tuple(_songs(its)) for album, its in rows.items()}


def _cards(db, artists: Sequence[str]) -> Tuple[Dict[str, List[Card]], Dict[str, List[Copy]]]:
    """({artist: his cards}, {card: its copies}) of the albums whose id is made
    with one of the artists."""
    cards: Dict[str, List[Card]] = defaultdict(list)
    copies: Dict[str, List[Copy]] = defaultdict(list)
    for part in id_batches(sorted(set(artists))):
        mine = [Card(r["id"], r["title"], r["grp"], r["tier"], r["tier"] == "ai", r["artist"], r["credit"],
                     r["given"])
                for r in db.execute(text(_CARDS_SQL), {"artists": part}).mappings()]
        slots = _slots(db, [c.id for c in mine if c.group and not c.weighed])
        for c in mine:
            c.slots = slots.get(c.id, ())
            cards[c.artist].append(c)
        for albums in id_batches([c.id for c in mine]):
            for v in _copies(db, albums):
                copies[v.album].append(v)
    return cards, copies


def is_of_the_group(db, album: str, group: str) -> bool:
    """An album's songs are the group's, or the tag of a copy of it says which
    edition of the group it is."""
    copies = _copies(db, [album])
    groups = _groups(db, [group])
    if not copies or group not in groups:
        return False
    weights = _weights(db, groups)
    return ((weights.cover(copies, group) or 0) >= _HALF or weights.is_edition(copies, group)) and (
        not weights.of_another_name(copies, group))


def of_another_name(picks: Dict[str, Tuple[str, Dict[str, str]]], copy: Optional[int] = None,
                    tag: Optional[str] = None) -> Set[str]:
    """The albums of `picks` ({album: (the group a tier found for it, the
    recordings it finds for the tracks)}) the group may not name: a deal would
    take it from them again, for what they are called or for their songs. The
    row another node gave of the group is where the deal puts them, and it
    keeps no tier's verdict (identity.AUTHORED_ELSEWHERE): there the songs
    alone say whose they are. `copy` is asked alone, by the `tag` it is to
    have."""
    if not picks or confirm.required():
        return set()
    held: Dict[str, List[Copy]] = defaultdict(list)
    with get_db_context() as db:
        for c in _copies(db, sorted(picks), {album: found for album, (_g, found) in picks.items()}):
            if copy is None or c.id == copy:
                c.tag = tag or c.tag
                held[c.album].append(c)
        weights = _weights(db, _groups(db, {g for g, _found in picks.values()}))
        given = _given_rows(db, picks)
        return {album for album, (g, _found) in picks.items() if held[album] and g in weights.groups and (
            weights.of_another_name(held[album], g)
            or album in given and weights.groups[g].known and weights.leave(held[album], g, given[album]))}


def _given_rows(db, picks: Dict[str, Tuple[str, Dict[str, str]]]) -> Dict[str, Tuple[Song, ...]]:
    """{album: the tracklist of the row another node gave of its artist's
    group}, of the `picks` that have one."""
    rows = {r["album"]: r["given"] for r in db.execute(text(_AUTHORED_SQL), {
        "albums": sorted(picks), "groups": [picks[album][0] for album in sorted(picks)]}).mappings()}
    slots = _slots(db, sorted(set(rows.values())))
    return {album: slots.get(given, ()) for album, given in rows.items()}


def _weights(db, groups: Dict[str, Group]) -> _Weights:
    def elsewhere(recordings: Sequence[str], songs: int, group: str) -> bool:
        return db.execute(text(_ELSEWHERE_SQL), {"recordings": list(recordings), "songs": songs, "group": group,
                                                 "whole": _WHOLE}).first() is not None

    def titled(said: Set[str], group: str) -> Dict[str, Group]:
        rows = db.execute(text(_BESIDE_SQL), {"group": group}).all()
        return _groups(db, [r.mbid for r in rows if any(names_edition(r.name, words) for words in said)])
    return _Weights(groups, elsewhere, _another_version, titled, whole=not confirm.required())


# ── writing ──────────────────────────────────────────────────────────────────

# The artists whose cards are dealt when the files or the albums of these
# changed: an album is dealt with those of the artist its id is made with
_DEALERS_SQL = f"""
    SELECT DISTINCT {_BY_ARTIST}::text AS artist FROM albums al
     WHERE NOT al.loose AND EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)
       AND (CAST(:artists AS uuid[]) IS NULL OR al.id IN (
            SELECT aa.album_id FROM album_artists aa
             WHERE aa.role = 'primary' AND aa.artist_id = ANY(CAST(:artists AS uuid[]))
            UNION
            SELECT v.album_id FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
              JOIN album_variants v ON v.id = f.album_variant_id
             WHERE ta.role = 'primary' AND ta.artist_id = ANY(CAST(:artists AS uuid[]))))"""

# The row another node gave of a group, of the artist an album's id is made
# with: no tier's verdict is written on it
_AUTHORED_SQL = f"""
    SELECT p.album::text AS album, min(al.id::text) AS given
      FROM unnest(CAST(:albums AS uuid[]), CAST(:groups AS uuid[])) AS p(album, grp)
      JOIN albums al ON al.musicbrainz_id = p.grp AND al.id <> p.album
       AND al.mb_match_confidence IS NULL AND {AUTHORED_ELSEWHERE.format(a='al')}
      JOIN albums mine ON mine.id = p.album
     WHERE {_BY_ARTIST} = {_BY_ARTIST.replace('al.id', 'mine.id')}
     GROUP BY p.album"""

# The rows that stand where a card is to go
_STANDING_SQL = f"""
    SELECT al.id::text AS id, al.musicbrainz_id::text AS grp, al.loose, {_BY_ARTIST}::text AS artist,
           EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id) AS held, {_GIVEN_SQL} AS given
      FROM albums al WHERE al.id = ANY(CAST(:ids AS uuid[]))"""


@dataclass(eq=False)
class _Change:
    """An edition as the rows of the database are to say it."""
    edition: Edition
    artist: str
    credit: str
    card: Optional[Card]                                # the row it goes on as; None for a new one
    title: str
    id: str
    group: Optional[str]
    incoming: List[Copy]                                # its copies on other rows
    emptied: List[Card] = field(default_factory=list)   # rows whose songs are mostly its own now, with none left
    discs: Dict[Tuple[Copy, int], Optional[int]] = field(default_factory=dict)      # disc_numbers
    gone: Dict[Tuple[Copy, Gone], Optional[int]] = field(default_factory=dict)      # … of the discs that are gone

    def releases(self) -> Dict[int, str]:
        """The release of each copy that names none, or its former group's."""
        release = self.edition.release if self.edition.several else None
        return {c.id: release.mbid for c in self.edition.copies if release and not c.bound and (
            c.release is None or c in self.incoming)}

    def off(self, part: Copy, own: int) -> bool:
        """A file of that disc of the part is not on the disc it is on."""
        return any(s.said != self.discs[part, own] for s in part.songs if s.disc == own)

    def same_card(self) -> bool:
        return (self.card is not None and not self.incoming and not self.emptied
                and (self.card.id, self.card.title, self.card.group) == (self.id, self.title, self.group))

    def stands(self) -> bool:
        """Nothing of it is to be written. A lone edition's label is read by
        nobody, and stays what it was."""
        return self.same_card() and (self.card.stays or (
            not any(self.off(*disc) for disc in self.discs)
            and all(g.said == {disc} for (_copy, g), disc in self.gone.items())
            and (not self.edition.several or all(c.edition == self.edition.words for c in self.edition.copies))
            and not any(c.release != self.releases().get(c.id, c.release) for c in self.edition.copies)))


def _changes(dealt: List[Edition], cards: Sequence[Card], weights: _Weights, rekeyed: Set[str]) -> List[_Change]:
    """Which row each edition goes on as: of those its copies are on, the one
    most of its songs are on, so that a rating stays with what was rated. A row
    whose id is known elsewhere keeps it, and its name: it is of the edition
    dealt that name, whichever cards the copies are on, else of an edition of
    its group that has copies of it, else a record without a copy. Another card
    that keeps its name letter for letter keeps its id, made with another's
    credit though it be, unless another card is to have that id (`rekeyed`)."""
    by_id = {c.id: c for c in cards}
    artist, credit = cards[0].artist, cards[0].credit

    def its(e: Edition, card: Optional[Card]) -> Tuple[str, str]:
        if e.card is not None and e.card.stays:
            return e.card.id, e.card.title
        if card is not None and (card.given or card.title == e.name and card.id not in rekeyed):
            return card.id, card.title
        return str(album_uuid(e.name, credit)), e.name
    songs: Counter = Counter()
    for i, e in enumerate(dealt):
        for c in e.copies:
            songs[c.album, i] += len(c.songs)
    row_of: Dict[int, Card] = {}
    named = {(normalize(e.name), e.group): i for i, e in enumerate(dealt)}
    for c in cards:
        i = named.get((normalize(c.title), c.group))
        if c.given and i is not None:
            row_of.setdefault(i, c)
    placed = {c.id for c in row_of.values()}
    for album, i in sorted(songs, key=lambda k: (
            -songs[k], str(album_uuid(dealt[k[1]].name, credit)) != k[0], k)):
        if album not in placed and i not in row_of and (
                not by_id[album].given or by_id[album].group == dealt[i].group):
            placed.add(album)
            row_of[i] = by_id[album]
    out = []
    for i, e in enumerate(dealt):
        card = row_of.get(i)
        new, title = its(e, card)
        discs, gone = _with_the_gone(e.copies, disc_numbers(e.copies, e.group, weights))
        out.append(_Change(e, artist, credit, card, title, new, e.group,
                           [c for c in e.copies if card is None or c.album != card.id], discs=discs, gone=gone))
    for album in sorted(a for a in {a for a, _i in songs} - placed if not by_id[a].given):
        most = max((i for a, i in songs if a == album), key=lambda i: (songs[album, i], -i))
        out[most].emptied.append(by_id[album])
    return out


class _Answers:
    """MusicBrainz's word on a node that has no dump: its rows came from other
    nodes and only nominate (canon.confirm). Nothing is asked where the dump
    is."""

    def __init__(self, waiting: Optional[set], st: dict, asks: bool = True):
        self.required, self.waiting, self.st = asks and confirm.required(), waiting, st
        self.cache: dict = {}
        self.target: Dict[str, str] = {}        # a group and the one a merge made of it

    def _missing(self, artist: str, asks) -> bool:
        if not asks.waiting:
            return False
        asks.flush()
        if self.waiting is not None:
            self.waiting.add(artist)
        return True

    def groups(self, artist: str, cards: Sequence[Card], copies: Dict[str, List[Copy]], weights: _Weights) -> bool:
        """The cards whose group MusicBrainz's answers bear out, under its own
        names, with the others of that group: a disc of a set, asked alone, is
        less than half a release. One they do not stays as it is, unless
        nobody weighed the group and its own tracklist is not the copies'.
        False while an answer is missing."""
        if not self.required:
            return True
        from canon.content import _confirmed_group, _variant_fingerprints
        asks = mb_answers.Asks("owned_artist", artist, mb_answers.PRIORITY_OWNED)
        refuted = []
        for c in cards:
            if c.stays or c.group not in weights.groups:
                continue
            said = _confirmed_group(c.id, c.group, artist, _variant_fingerprints(c.id), self.cache, asks)
            if said is False:
                refuted.append(c)
            elif said is not confirm.WAIT:
                self.target[c.group] = said[0]
                answer, group = mb_answers.release_group(said[0]), weights.groups[c.group]
                # NULL: an answer of before the comment was kept (delta 146)
                comment = group.comment if answer["comment"] is None else answer["comment"]
                group.called(answer["title"], comment, answer["primary_type"], _year(answer["first_release_date"]))
                c.weighed = True
        if self._missing(artist, asks):
            return False
        for c in refuted:
            if c.group in self.target:
                continue
            c.refuted = not c.weighed and weights.is_not(copies[c.id], c.group, c.slots)
            c.stays = not c.refuted
            self.st["unconfirmed"] += c.stays
        return True

    def releases(self, artist: str, weights: _Weights) -> Optional[bool]:
        """The releases a deal leaned on, as MusicBrainz has them: whether that
        makes them other than they were, and the cards are to be dealt again.
        None while an answer is missing."""
        if not self.required:
            return False
        asks = mb_answers.Asks("owned_artist", artist, mb_answers.PRIORITY_OWNED)
        asked = weights.leaned_on - weights.sure
        for g, r in sorted(asked):
            answer = confirm.release(r, asks)
            if answer is confirm.WAIT:
                continue
            group = weights.groups[g]
            group.releases = [x for x in group.releases if x.mbid != r]
            if answer.known and (answer.data.get("group") or {}).get("mbid") == self.target.get(g, g):
                group.releases.append(Release(answer.mbid, answer.data["title"], _songs(
                    (t["disc"], t["position"], t["title"], (t["length_ms"] or 0) / 1000, t["recording"])
                    for t in answer.data["tracks"]), _year(answer.data["date"])))
                group.releases.sort(key=lambda x: x.mbid)
            weights.sure |= {(g, r), (g, answer.mbid)}
        weights.forget()
        return None if self._missing(artist, asks) else bool(asked)


def _year(date: Optional[str]) -> Optional[int]:
    return int(date[:4]) if date and date[:4].isdigit() else None


class _Reading:
    """The cards of some artists as the database has them, and how they deal."""

    def __init__(self, db, artists: Sequence[str], take_arriving: bool, answers: _Answers):
        self.db, self.take_arriving, self.answers = db, take_arriving, answers
        self.cards: Dict[str, List[Card]] = {}
        self.copies: Dict[str, List[Copy]] = {}
        self.weights = _weights(db, {})
        self.waits: Dict[str, bool] = {}
        self.read(artists)

    def read(self, artists: Sequence[str]) -> None:
        cards, copies = _cards(self.db, artists)
        self.cards.update({a: cards.get(a, []) for a in artists})
        self.copies.update(copies)
        mine = [c for a in artists for c in self.cards[a]]
        if not self.take_arriving and mine:
            from canon.content import arriving_albums
            arriving = arriving_albums([c.id for c in mine])
            for c in mine:
                c.stays = c.stays or c.id in arriving
        self.weights.groups.update(_groups(self.db, {c.group for c in mine if c.group} - self.weights.groups.keys()))

    def deal(self, artist: str, taken: Set[str], rekeyed: Set[str]) -> Optional[List[_Change]]:
        """None while MusicBrainz's answers are waited for."""
        cards = self.cards[artist]
        if not cards:
            return []
        if artist not in self.waits:
            self.waits[artist] = not self.answers.groups(artist, cards, self.copies, self.weights)
        while not self.waits[artist]:
            self.weights.leaned_on.clear()
            dealt = deal(cards, self.copies, self.weights, cards[0].credit, taken)
            again = self.answers.releases(artist, self.weights)
            if again is False:
                return _changes(dealt, cards, self.weights, rekeyed)
            self.waits[artist] = again is None
        return None

    def answer(self, artist: str) -> Optional[List[_Change]]:
        """What of the artist's cards is to change, all of it, with the cards
        of others that stand where his are to go. A name whose id a record has
        that is not to be moved — another author's, one the canon leaves as it
        is — is not to be had."""
        taken: Dict[str, Set[str]] = {artist: set()}
        rekeyed: Set[str] = set()
        while True:
            changes = []
            for a in taken:
                dealt = self.deal(a, taken[a], rekeyed)
                if dealt is None:
                    return None
                changes += dealt
            due = [c for c in changes if not c.stands()]
            to = {c.id: c for c in due}
            asked = len(rekeyed) + sum(map(len, taken.values()))

            def stands_in_the_way_of(x: _Change, card: Optional[Card]) -> None:
                if card is None or card.given or card.stays or card.id in rekeyed:
                    taken[x.artist].add(x.title)
                else:
                    rekeyed.add(card.id)
            held: Dict[str, _Change] = {}
            for c in changes:
                x = held.setdefault(c.id, c)
                if x is not c:
                    c, x = (c, x) if x.card and x.card.id == x.id else (x, c)
                    stands_in_the_way_of(c, x.card if x.card and x.card.id == x.id else None)
            going = {card.id for c in changes for card in [c.card, *c.emptied] if card}
            for r in self.db.execute(text(_STANDING_SQL), {"ids": sorted(to.keys() - going)}).mappings():
                if r["held"]:
                    his = r["artist"]
                    if his and his not in taken and not r["loose"]:
                        taken[his] = set()
                        if his not in self.cards:
                            self.read([his])
                    stands_in_the_way_of(to[r["id"]], next(
                        (c for c in self.cards.get(his, ()) if c.id == r["id"]), None))
                elif r["given"] and r["grp"] != to[r["id"]].group:
                    taken[to[r["id"]].artist].add(to[r["id"]].title)
            if asked == len(rekeyed) + sum(map(len, taken.values())):
                return due


def _new_row(db, beside: str) -> str:
    """A row for an edition that had none, of the artists of the card its
    copies are on."""
    new = str(uuid4())
    db.execute(text("INSERT INTO albums (id, title) SELECT :new, title FROM albums WHERE id = :a"),
               {"new": new, "a": beside})
    db.execute(text("""INSERT INTO album_artists (album_id, artist_id, role, mbid)
                       SELECT :new, artist_id, role, mbid FROM album_artists WHERE album_id = :a"""),
               {"new": new, "a": beside})
    return new


def _write(db, changes: List[_Change], cards: Iterable[Card]) -> Set[str]:
    """The changes, in the caller's transaction, under the derives' lock, with
    all that follows from which files an album has and which group. Returns the
    artists an album of whose has not the group it had."""
    from canon.album_titles import _YEARS_SQL, _sessions_follow, _ungroup
    from canon.identity import _merge_album_variants, _update_album_uuid, rename_albums
    from canon.occurrence import settle_copies
    from scanner import LOCAL_FILES, FileSink, derive_filetag_genres
    from transliterate import latinize
    sinks = (LOCAL_FILES, FileSink("hqplayer"))
    files = {sink: db.execute(text(f"SELECT id FROM {sink.files_table} WHERE album_variant_id = ANY(:v)"),
                              {"v": [c.id for x in changes for c in x.incoming]}).scalars().all() for sink in sinks}
    left = sorted({c.album for x in changes for c in x.incoming})
    tiers: Dict[str, Optional[str]] = {}        # a group's confidence, where a card of it came by one
    for card in cards:
        if card.group:
            tiers[card.group] = tiers.get(card.group) or card.tier
    regrouped: Set[str] = set()                                     # the artists whose shelf it changes

    # a group that is not the card's goes with all that came with it
    for x in changes:
        for card in [x.card, *x.emptied]:
            if card is not None and card.group is not None and card.group != x.group:
                _ungroup(db, card.id)
                regrouped.add(x.artist)

    # (before a copy of the same folder takes a copy's files in)
    for x, c, p in [(x, c, p) for x in changes for c in x.edition.copies for p in c.parts]:
        for own in p.discs:
            for sink in sinks if x.off(p, own) else ():
                db.execute(text(f"""UPDATE {sink.files_table} SET disc = CAST(:d AS smallint)
                                     WHERE album_variant_id = :v AND (:whole OR raw_album IS NOT DISTINCT FROM :tag)
                                       AND coalesce(disc_number, 1) = :own
                                       AND disc IS DISTINCT FROM CAST(:d AS smallint)"""),
                           {"d": x.discs[p, own], "v": c.id, "whole": p is c, "tag": p.part, "own": own})
    for (c, g), disc in [(k, disc) for x in changes for k, disc in x.gone.items()]:
        db.execute(text("""UPDATE media_files SET disc = CAST(:d AS smallint)
                            WHERE album_variant_id = :v AND raw_album IS NOT DISTINCT FROM :tag
                              AND coalesce(disc_number, 1) = :own AND absent_since IS NOT NULL
                              AND disc IS DISTINCT FROM CAST(:d AS smallint)"""),
                   {"d": disc, "v": c.id, "tag": g.tag, "own": g.own})

    # The copies that move go aside first: a folder may hold copies of two
    # albums that trade them, and what stays behind is no copy they fold into
    rows: Dict[_Change, str] = {}
    aside = {x: _new_row(db, x.incoming[0].album) for x in changes if x.incoming}
    for x, row in aside.items():
        _merge_album_variants(db, row, variant_ids=[c.id for c in x.incoming])
    for x in changes:
        rows[x] = x.card.id if x.card else aside[x]
        if x.card and x in aside:
            _update_album_uuid(db, aside[x], x.card.id)
    for sink in sinks:
        _sessions_follow(db, sink, files[sink], left)
    # what is the owner's on a card no copy is left on: with most of its songs
    for x in changes:
        for card in x.emptied:
            db.execute(text("""DELETE FROM album_tracks f WHERE f.album_id = CAST(:a AS uuid)
                                  AND EXISTS (SELECT 1 FROM album_tracks k WHERE k.album_id = CAST(:b AS uuid))"""),
                       {"a": card.id, "b": rows[x]})
            _update_album_uuid(db, card.id, rows[x])
    for x in changes:
        if x.group is not None:
            # the group and its confidence are one pair, of the card that had it
            db.execute(text("""UPDATE albums SET musicbrainz_id = :g, mb_match_confidence = CAST(:tier AS mb_match_confidence)
                                WHERE id = :a AND musicbrainz_id IS DISTINCT FROM CAST(:g AS uuid)"""),
                       {"g": x.group, "tier": tiers[x.group], "a": rows[x]})
            db.execute(text("""UPDATE album_variants SET edition = CAST(:e AS text)
                                WHERE id = ANY(:v) AND edition IS DISTINCT FROM CAST(:e AS text)"""),
                       {"e": x.edition.words, "v": [c.id for c in x.edition.copies]})
        for c, release in x.releases().items():
            db.execute(text("UPDATE album_variants SET release_mbid = :r WHERE id = :v"), {"r": release, "v": c})

    # Every name is one answer: an id one card takes and another gives up is free
    to = {rows[x]: (x.id, x.title) for x in changes if x.card is None or (x.card.id, x.card.title) != (x.id, x.title)}
    met = rename_albums(db, to)
    # a listed record that gave way took the title of the card it met
    for new, title in to.values():
        if new in met and normalize(title) != normalize(
                db.execute(text("SELECT title FROM albums WHERE id = :a"), {"a": new}).scalar()):
            db.execute(text("UPDATE albums SET title = :t, title_latin = :tl WHERE id = :a"),
                       {"t": title, "tl": latinize(title), "a": new})
    now = sorted({x.id for x in changes})
    moved = [c.id for x in changes for c in x.edition.copies if x.incoming or x.emptied or x.card.group != x.group]
    if moved:
        for sink in sinks:
            db.execute(text(_YEARS_SQL.format(files=sink.files_table)), {"a": now})
        derive_filetag_genres(db, now)
        beside = db.execute(text(_COPIES_BESIDE_SQL.replace("%(v)s", ":v")), {"v": moved}).scalars().all()
        settle_copies(db, beside, complete=True, parted=frozenset(c.id for x in changes for c in x.incoming))
    # an album with no group is asked for one anew, and a record nobody holds
    # is listed among those he lacks
    db.execute(text("""UPDATE artists SET last_album_sync = NULL, last_mb_sync = NULL
                        WHERE id = ANY(CAST(:a AS uuid[]))"""), {"a": sorted(regrouped)})
    with db.connection().connection.cursor() as cur:
        derive_album_genres(cur, now)
    return regrouped


_DEALT_AT_ONCE = 200        # artists


def run(artist_ids: Optional[Iterable[str]] = None, waiting: Optional[set] = None, take_arriving: bool = True,
        dry_run: bool = False) -> dict:
    """Deals the cards of these artists, and of those an album of whose holds
    their files (None: everyone's). `waiting` takes the artists MusicBrainz's
    answers are waited for, whose cards stay as they are; without
    `take_arriving` so does an album whose files are still coming. Each
    artist's cards are one transaction. `groups` in what it returns are those
    the cards hold, confirmed; `failed` the albums whose artist's deal raised;
    `regrouped` the artists an album of whose left its group, and is asked of
    the canon anew."""
    st = {"albums": 0, "renamed": 0, "editions_split": 0, "merged": 0, "left_group": 0, "unconfirmed": 0,
          "failed": [], "groups": set(), "regrouped": set()}
    answers = _Answers(waiting, st)
    ids = None if artist_ids is None else sorted({str(a) for a in artist_ids})
    if ids == []:
        return st
    with get_db_context() as db:
        dealers = _dealers(db, ids)
    for i in range(0, len(dealers), _DEALT_AT_ONCE):
        due = []
        with get_db_context() as db:
            reading = _Reading(db, dealers[i:i + _DEALT_AT_ONCE], take_arriving, answers)
            for artist in dealers[i:i + _DEALT_AT_ONCE]:
                try:
                    changes = reading.answer(artist)
                except Exception as e:
                    db.rollback()
                    _failed(st, artist, reading, e)
                    continue
                if changes is None:
                    continue
                st["groups"].update(c.group for c in reading.cards[artist] if c.group in reading.weights.groups and not c.stays)
                if changes and dry_run:
                    _count(st, changes, "[dry] ")
                elif changes:
                    due.append(artist)
        for artist in due:
            try:
                with get_db_context() as db:
                    lock_credits(db)
                    reading = _Reading(db, [artist], take_arriving, answers)
                    changes = reading.answer(artist)
                    if changes:
                        regrouped = _write(db, changes, [c for cs in reading.cards.values() for c in cs])
                        db.commit()
                        st["regrouped"] |= regrouped
                        _count(st, changes)
            except Exception as e:
                _failed(st, artist, reading, e)
    return st


def _dealers(db, artists: Optional[List[str]]) -> List[str]:
    return sorted(filter(None, db.execute(text(_DEALERS_SQL), {"artists": artists}).scalars()))


def to_be_asked() -> List[str]:
    """The albums a deal would change by this node's own rows, on a node whose
    rows only nominate: what MusicBrainz is worth asking about. An artist
    whose deal raises is the canon's to say."""
    st: dict = {"failed": []}
    out: Set[str] = set()
    answers = _Answers(None, st, asks=False)
    with get_db_context() as db:
        dealers = _dealers(db, None)
        for i in range(0, len(dealers), _DEALT_AT_ONCE):
            reading = _Reading(db, dealers[i:i + _DEALT_AT_ONCE], True, answers)
            for artist in dealers[i:i + _DEALT_AT_ONCE]:
                try:
                    out.update(c.album for x in reading.answer(artist) for c in x.edition.copies)
                except Exception as e:
                    db.rollback()
                    _failed(st, artist, reading, e)
    return sorted(out.union(st["failed"]))


def _failed(st: dict, artist: str, reading: _Reading, e: Exception) -> None:
    st["failed"] += [c.id for c in reading.cards.get(artist, ())]
    logger.error("the cards of artist %s stay as they are: %s", artist, e, exc_info=True)


def _count(st: dict, changes: List[_Change], how: str = "") -> None:
    for x in changes:
        if x.same_card():
            continue
        was = sorted({c.title for c in [x.card, *x.emptied] if c})
        st["albums"] += 1
        st["editions_split"] += x.card is None
        st["merged"] += len(x.emptied)
        st["renamed"] += x.card is not None and x.card.title != x.title
        st["left_group"] += x.group is None and any(c.group for c in [x.card, *x.emptied] if c)
        logger.info("%s%s: %s is the card %r now (%s)", how, x.credit,
                    " and ".join(map(repr, was)) or "a copy of %r" % x.incoming[0].tag, x.title, x.edition.why)
